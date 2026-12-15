"""Parallel multi-chunk HTTP uploader fallback using asyncio + aiohttp."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Callable

import aiohttp

from arialinux.http_server import compute_sha256

DEFAULT_MAX_CHUNK_BYTES = 8 * 1024 * 1024
STREAM_SLICE_BYTES = 256 * 1024

ProgressCallback = Callable[[int, int, int], None]


@dataclass(frozen=True)
class ChunkPlanItem:
    index: int
    offset: int
    size: int


def build_chunk_plan(
    file_size: int,
    parallel_chunks: int = 8,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
) -> tuple[int, list[ChunkPlanItem]]:
    """Split file_size into bounded slices capped by max_chunk_bytes."""
    n = max(1, min(16, int(parallel_chunks)))
    if file_size == 0:
        return 1, [ChunkPlanItem(index=0, offset=0, size=0)]

    chunk_size = max(1, math.ceil(file_size / n))
    if max_chunk_bytes > 0:
        chunk_size = min(chunk_size, int(max_chunk_bytes))
    items: list[ChunkPlanItem] = []
    offset = 0
    idx = 0
    while offset < file_size:
        size = min(chunk_size, file_size - offset)
        items.append(ChunkPlanItem(index=idx, offset=offset, size=size))
        offset += size
        idx += 1
    return chunk_size, items


class ChunkUploader:
    """Uploads a local file in parallel chunks to an AriaHttpServer/LocalTransferServer."""

    def __init__(
        self,
        parallel_chunks: int = 8,
        max_retries: int = 3,
        request_timeout: float = 60.0,
    ) -> None:
        self.parallel_chunks = max(1, min(16, int(parallel_chunks)))
        self.max_retries = max(1, int(max_retries))
        self.request_timeout = request_timeout

    async def upload_file(
        self,
        file_path: Path,
        base_url: str,
        token: str,
        parallel_chunks: int | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> dict[str, object]:
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"upload file not found: {path}")

        n_chunks = max(1, min(16, int(parallel_chunks or self.parallel_chunks)))
        total_size = path.stat().st_size
        sha256 = await asyncio.to_thread(compute_sha256, path)
        chunk_size, plan = build_chunk_plan(total_size, parallel_chunks=n_chunks)

        base = base_url.rstrip("/")
        headers = {"X-Aria-Token": token}
        timeout = aiohttp.ClientTimeout(total=self.request_timeout)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            init_payload = {
                "filename": path.name,
                "total_size": total_size,
                "chunk_size": chunk_size,
                "total_chunks": len(plan),
                "sha256": sha256,
            }
            async with session.post(f"{base}/api/v1/upload/init", json=init_payload, headers=headers) as resp:
                resp.raise_for_status()
                init_data = await resp.json()
            upload_id = str(init_data["upload_id"])

            bytes_sent = 0
            active_workers = 0
            last_report = 0.0
            progress_lock = asyncio.Lock()
            sem = asyncio.Semaphore(n_chunks)

            async def _report_bytes(delta: int, force: bool = False) -> None:
                nonlocal bytes_sent, last_report
                async with progress_lock:
                    bytes_sent = max(0, bytes_sent + delta)
                    if on_progress is not None:
                        now = time.monotonic()
                        if force or (now - last_report >= 0.15) or bytes_sent >= total_size:
                            last_report = now
                            clamped = min(bytes_sent, total_size) if total_size > 0 else 0
                            on_progress(clamped, total_size, active_workers)

            async def _upload_one(item: ChunkPlanItem) -> None:
                nonlocal active_workers
                async with sem:
                    active_workers += 1
                    try:
                        put_headers = {
                            **headers,
                            "X-Chunk-Offset": str(item.offset),
                            "Content-Type": "application/octet-stream",
                            "Content-Length": str(item.size),
                        }
                        url = f"{base}/api/v1/upload/{upload_id}/chunk/{item.index}"
                        last_exc: Exception | None = None
                        for attempt in range(self.max_retries):
                            attempt_sent = 0

                            async def _chunk_stream() -> AsyncIterator[bytes]:
                                nonlocal attempt_sent
                                if item.size == 0:
                                    return
                                with path.open("rb") as fh:
                                    await asyncio.to_thread(fh.seek, item.offset)
                                    remaining = item.size
                                    while remaining > 0:
                                        to_read = min(STREAM_SLICE_BYTES, remaining)
                                        block = await asyncio.to_thread(fh.read, to_read)
                                        if not block:
                                            break
                                        remaining -= len(block)
                                        attempt_sent += len(block)
                                        await _report_bytes(len(block), force=False)
                                        yield block

                            try:
                                async with session.put(url, data=_chunk_stream(), headers=put_headers) as r:
                                    r.raise_for_status()
                                break
                            except Exception as exc:
                                last_exc = exc
                                if attempt_sent > 0:
                                    await _report_bytes(-attempt_sent, force=False)
                                if attempt + 1 < self.max_retries:
                                    await asyncio.sleep(0.2 * (2**attempt))
                        else:
                            assert last_exc is not None
                            raise last_exc
                    finally:
                        active_workers -= 1

            await asyncio.gather(*(_upload_one(item) for item in plan))
            await _report_bytes(0, force=True)

            async with session.post(f"{base}/api/v1/upload/{upload_id}/complete", headers=headers) as resp:
                resp.raise_for_status()
                return dict(await resp.json())

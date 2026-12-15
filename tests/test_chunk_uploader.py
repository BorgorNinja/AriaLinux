"""Tests for ChunkUploader parallel chunked uploads and server reassembly."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import aiohttp
import pytest

from arialinux.chunk_uploader import DEFAULT_MAX_CHUNK_BYTES, ChunkUploader, build_chunk_plan
from arialinux.http_server import AriaHttpServer


def test_build_chunk_plan_caps_large_files_and_splits_small_files() -> None:
    small_chunk, small_plan = build_chunk_plan(1024 * 1024, parallel_chunks=8)
    assert len(small_plan) == 8
    assert small_chunk == 128 * 1024
    assert sum(item.size for item in small_plan) == 1024 * 1024

    large_total = 1536 * 1024 * 1024  # 1.5 GB
    large_chunk, large_plan = build_chunk_plan(large_total, parallel_chunks=8)
    assert large_chunk == DEFAULT_MAX_CHUNK_BYTES
    assert len(large_plan) == large_total // DEFAULT_MAX_CHUNK_BYTES
    assert large_plan[0].offset == 0
    assert large_plan[-1].offset + large_plan[-1].size == large_total
    assert sum(item.size for item in large_plan) == large_total
    for i in range(1, len(large_plan)):
        assert large_plan[i].offset == large_plan[i - 1].offset + large_plan[i - 1].size


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_chunks", [4, 8])
async def test_parallel_chunk_upload_reassembly(tmp_path: Path, parallel_chunks: int) -> None:
    raw = os.urandom(512 * 1024 + 999)
    expected_sha = hashlib.sha256(raw).hexdigest()
    src = tmp_path / f"upload_{parallel_chunks}.dat"
    src.write_bytes(raw)

    download_dir = tmp_path / "recv"
    token = "abcdef0123456789abcdef0123456789"
    completed_events: list[tuple[Path, str, int]] = []
    upload_events: list[tuple[str, str, int, int, bool]] = []

    async def on_complete(dest: Path, sha: str, size: int) -> None:
        completed_events.append((dest, sha, size))

    def on_upload_progress(uid: str, fname: str, recvd: int, total: int, done: bool) -> None:
        upload_events.append((uid, fname, recvd, total, done))

    server = AriaHttpServer(
        device_id="win-recv",
        device_name="RecvPC",
        download_dir=download_dir,
        token=token,
        port=0,
        on_upload_complete=on_complete,
        on_upload_progress=on_upload_progress,
    )
    port = await server.start(host="127.0.0.1")
    progress_updates: list[tuple[int, int]] = []

    try:
        uploader = ChunkUploader(parallel_chunks=parallel_chunks)
        result = await uploader.upload_file(
            src,
            base_url=f"http://127.0.0.1:{port}",
            token=token,
            parallel_chunks=parallel_chunks,
            on_progress=lambda sent, total, _w: progress_updates.append((sent, total)),
        )
        assert result["status"] == "completed"
        assert result["size"] == len(raw)
        assert result["sha256"] == expected_sha

        dest_path = Path(str(result["path"]))
        assert dest_path.is_file()
        assert hashlib.sha256(dest_path.read_bytes()).hexdigest() == expected_sha
        assert len(completed_events) == 1
        assert len(progress_updates) >= 1
        assert max(s for s, _ in progress_updates) == len(raw)
        assert progress_updates[-1] == (len(raw), len(raw))
        assert len(upload_events) >= 2
        assert upload_events[-1][2] == len(raw)
        assert upload_events[-1][3] == len(raw)
        assert upload_events[-1][4] is True
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_multi_wave_streaming_upload_and_sha256(tmp_path: Path) -> None:
    raw = os.urandom(9 * 1024 * 1024 + 321)  # > 8 MB cap -> multiple waves
    expected_sha = hashlib.sha256(raw).hexdigest()
    src = tmp_path / "multi_wave.bin"
    src.write_bytes(raw)

    token = "fedcba9876543210fedcba9876543210"
    server = AriaHttpServer(
        device_id="win-recv",
        device_name="RecvPC",
        download_dir=tmp_path / "recv",
        token=token,
        port=0,
    )
    port = await server.start(host="127.0.0.1")
    progress_updates: list[tuple[int, int]] = []

    try:
        uploader = ChunkUploader(parallel_chunks=2)
        result = await uploader.upload_file(
            src,
            base_url=f"http://127.0.0.1:{port}",
            token=token,
            parallel_chunks=2,
            on_progress=lambda sent, total, _w: progress_updates.append((sent, total)),
        )
        assert result["status"] == "completed"
        assert result["size"] == len(raw)
        assert result["sha256"] == expected_sha
        dest_path = Path(str(result["path"]))
        assert hashlib.sha256(dest_path.read_bytes()).hexdigest() == expected_sha
        assert progress_updates[-1] == (len(raw), len(raw))
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_empty_file_and_auth_rejection(tmp_path: Path) -> None:
    empty_file = tmp_path / "empty.txt"
    empty_file.write_bytes(b"")

    token = "11112222333344445555666677778888"
    server = AriaHttpServer(
        device_id="win-recv",
        device_name="RecvPC",
        download_dir=tmp_path / "recv",
        token=token,
        port=0,
    )
    port = await server.start(host="127.0.0.1")

    try:
        uploader = ChunkUploader(parallel_chunks=4)
        res = await uploader.upload_file(empty_file, f"http://127.0.0.1:{port}", token=token)
        assert res["size"] == 0
        assert Path(str(res["path"])).read_bytes() == b""

        with pytest.raises(aiohttp.ClientResponseError) as exc_info:
            await uploader.upload_file(empty_file, f"http://127.0.0.1:{port}", token="wrong" * 8)
        assert exc_info.value.status == 401
    finally:
        await server.stop()

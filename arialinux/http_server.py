"""Local HTTP/1.1 range server and parallel chunked upload endpoints (port 53318)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import shutil
import socket
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

from arialinux import DEFAULT_HTTP_PORT, PROTOCOL_VERSION

STREAM_BLOCK_SIZE = 1024 * 1024  # 1 MB
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _write_file_at(path: Path, offset: int, data: bytes) -> None:
    with path.open("r+b") as fh:
        fh.seek(offset)
        fh.write(data)


def _create_sparse_file(path: Path, total_size: int) -> None:
    with path.open("wb") as fh:
        if total_size > 0:
            fh.truncate(total_size)


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(STREAM_BLOCK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def sanitize_filename(name: str) -> str:
    base = os.path.basename(name.strip().replace("\\", "/"))
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip(". ")
    return cleaned or f"file_{uuid.uuid4().hex[:8]}"


def unique_destination(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    safe = sanitize_filename(filename)
    candidate = directory / safe
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = directory / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int]:
    """Parse single RFC 7233 byte range into inclusive (start, end) offsets."""
    if file_size <= 0:
        raise ValueError("empty file cannot satisfy byte range")
    match = _RANGE_RE.match(range_header.strip())
    if not match:
        raise ValueError(f"invalid Range header: {range_header!r}")

    start_raw, end_raw = match.groups()
    if not start_raw and not end_raw:
        raise ValueError("empty range bounds")

    if not start_raw:
        suffix_len = int(end_raw)
        if suffix_len <= 0:
            raise ValueError("suffix length must be positive")
        start = max(0, file_size - suffix_len)
        end = file_size - 1
        return start, end

    start = int(start_raw)
    if start >= file_size:
        raise ValueError("range start exceeds file size")

    if not end_raw:
        end = file_size - 1
    else:
        end = min(int(end_raw), file_size - 1)

    if end < start:
        raise ValueError("range end before start")
    return start, end


@dataclass
class StagedFile:
    index: int
    path: Path
    name: str
    size: int
    sha256: str
    served_bytes: int = 0
    active_conns: int = 0
    last_notify: float = 0.0


@dataclass
class StagedTransfer:
    transfer_id: str
    files: list[StagedFile]


@dataclass
class UploadSession:
    upload_id: str
    filename: str
    total_size: int
    chunk_size: int
    total_chunks: int
    expected_sha256: str
    temp_path: Path
    received_chunks: set[int] = field(default_factory=set)
    received_chunk_sizes: dict[int, int] = field(default_factory=dict)
    last_notify: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


OfferCallback = Callable[[dict[str, Any]], Awaitable[bool]]
UploadCompleteCallback = Callable[[Path, str, int], Awaitable[None] | None]
ServeProgressCallback = Callable[[str, int, str, int, int, int, bool], Awaitable[None] | None]
UploadProgressCallback = Callable[[str, str, int, int, bool], Awaitable[None] | None]


class AriaHttpServer:
    """Async HTTP/1.1 range + offer + chunk-upload server."""

    def __init__(
        self,
        device_id: str,
        device_name: str,
        download_dir: Path,
        token: str,
        port: int = DEFAULT_HTTP_PORT,
        require_offer_token: bool = True,
        on_offer: OfferCallback | None = None,
        on_upload_complete: UploadCompleteCallback | None = None,
        on_serve_progress: ServeProgressCallback | None = None,
        on_upload_progress: UploadProgressCallback | None = None,
    ) -> None:
        self.device_id = device_id
        self.device_name = device_name
        self.download_dir = Path(download_dir)
        self.token = token.lower()
        self.port = port
        self.require_offer_token = require_offer_token
        self.on_offer = on_offer
        self.on_upload_complete = on_upload_complete
        self.on_serve_progress = on_serve_progress
        self.on_upload_progress = on_upload_progress

        self._staged: dict[str, StagedTransfer] = {}
        self._uploads: dict[str, UploadSession] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.app = self._build_app()

    def _build_app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_get("/api/v1/info", self.handle_info)
        app.router.add_post("/api/v1/offer", self.handle_offer)
        app.router.add_get("/files/{transfer_id}/{index}", self.handle_file)
        app.router.add_post("/api/v1/upload/init", self.handle_upload_init)
        app.router.add_put("/api/v1/upload/{upload_id}/chunk/{index}", self.handle_upload_chunk)
        app.router.add_post("/api/v1/upload/{upload_id}/complete", self.handle_upload_complete)
        return app

    def stage_files(self, paths: list[Path], transfer_id: str | None = None) -> StagedTransfer:
        tid = transfer_id or secrets.token_hex(8)
        staged_files: list[StagedFile] = []
        for idx, raw_path in enumerate(paths):
            path = Path(raw_path).resolve()
            if not path.is_file():
                raise FileNotFoundError(f"staged file not found: {path}")
            staged_files.append(
                StagedFile(
                    index=idx,
                    path=path,
                    name=path.name,
                    size=path.stat().st_size,
                    sha256=compute_sha256(path),
                )
            )
        transfer = StagedTransfer(transfer_id=tid, files=staged_files)
        self._staged[tid] = transfer
        return transfer

    async def stage_files_async(self, paths: list[Path], transfer_id: str | None = None) -> StagedTransfer:
        tid = transfer_id or secrets.token_hex(8)
        staged_files: list[StagedFile] = []
        for idx, raw_path in enumerate(paths):
            path = Path(raw_path).resolve()
            if not path.is_file():
                raise FileNotFoundError(f"staged file not found: {path}")
            size = path.stat().st_size
            sha256 = await asyncio.to_thread(compute_sha256, path)
            staged_files.append(
                StagedFile(
                    index=idx,
                    path=path,
                    name=path.name,
                    size=size,
                    sha256=sha256,
                )
            )
        transfer = StagedTransfer(transfer_id=tid, files=staged_files)
        self._staged[tid] = transfer
        return transfer

    def _is_authorized(self, request: web.Request) -> bool:
        provided = request.headers.get("X-Aria-Token", "").strip().lower()
        return bool(provided) and secrets.compare_digest(provided, self.token)

    def _require_auth(self, request: web.Request) -> None:
        if not self._is_authorized(request):
            raise web.HTTPUnauthorized(
                text='{"error":"invalid or missing X-Aria-Token"}',
                content_type="application/json",
            )

    async def start(self, host: str = "0.0.0.0") -> int:
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=host, port=self.port)
        await self._site.start()
        sockets = self._site._server.sockets if self._site._server else []
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def handle_info(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "device_id": self.device_id,
                "name": self.device_name,
                "platform": "linux",
                "port": self.port,
                "v": PROTOCOL_VERSION,
            }
        )

    async def handle_offer(self, request: web.Request) -> web.Response:
        if self.require_offer_token:
            self._require_auth(request)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='{"error":"invalid json"}', content_type="application/json")

        if not isinstance(body, dict) or not isinstance(body.get("files"), list):
            raise web.HTTPBadRequest(text='{"error":"missing files manifest"}', content_type="application/json")

        body.setdefault("sender_host", request.remote or "")
        accepted = True
        if self.on_offer is not None:
            accepted = bool(await self.on_offer(body))

        status = 202 if accepted else 403
        return web.json_response(
            {"accepted": accepted, "transfer_id": body.get("transfer_id", "")},
            status=status,
        )

    async def handle_file(self, request: web.Request) -> web.StreamResponse:
        self._require_auth(request)
        tid = request.match_info["transfer_id"]
        try:
            idx = int(request.match_info["index"])
        except ValueError:
            raise web.HTTPBadRequest(text="invalid index")

        transfer = self._staged.get(tid)
        if transfer is None or idx < 0 or idx >= len(transfer.files):
            raise web.HTTPNotFound(text="transfer file not found")

        staged = transfer.files[idx]
        if not staged.path.is_file():
            raise web.HTTPNotFound(text="file missing on disk")

        file_size = staged.path.stat().st_size
        range_header = request.headers.get("Range")

        base_headers = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'attachment; filename="{staged.name}"',
            "X-File-SHA256": staged.sha256,
        }

        if range_header:
            try:
                start, end = parse_byte_range(range_header, file_size)
            except ValueError:
                return web.Response(
                    status=416,
                    headers={
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes */{file_size}",
                    },
                )
            length = end - start + 1
            headers = {
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Content-Length": str(length),
            }
            if request.method == "HEAD":
                return web.Response(status=206, headers=headers)

            resp = web.StreamResponse(status=206, headers=headers)
            resp.content_type = "application/octet-stream"
            await resp.prepare(request)
            await self._serve_stream(request, resp, tid, staged, start, length, file_size)
            return resp

        headers = {**base_headers, "Content-Length": str(file_size)}
        if request.method == "HEAD":
            return web.Response(status=200, headers=headers)

        resp = web.StreamResponse(status=200, headers=headers)
        resp.content_type = "application/octet-stream"
        await resp.prepare(request)
        await self._serve_stream(request, resp, tid, staged, 0, file_size, file_size)
        return resp

    async def _notify_serve_progress(
        self,
        transfer_id: str,
        staged: StagedFile,
        file_size: int,
        done: bool,
        force: bool = False,
    ) -> None:
        if self.on_serve_progress is None:
            return
        now = time.monotonic()
        if not force and (now - staged.last_notify) < 0.15 and staged.served_bytes < file_size:
            return
        staged.last_notify = now
        maybe_coro = self.on_serve_progress(
            transfer_id,
            staged.index,
            staged.name,
            min(staged.served_bytes, file_size) if file_size > 0 else staged.served_bytes,
            file_size,
            staged.active_conns,
            done,
        )
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro

    async def _serve_stream(
        self,
        request: web.Request,
        resp: web.StreamResponse,
        transfer_id: str,
        staged: StagedFile,
        start: int,
        length: int,
        file_size: int,
    ) -> None:
        staged.active_conns += 1
        await self._notify_serve_progress(transfer_id, staged, file_size, done=False, force=True)

        async def _on_chunk_sent(n: int) -> None:
            staged.served_bytes += n
            await self._notify_serve_progress(transfer_id, staged, file_size, done=False, force=False)

        try:
            await self._stream_slice(
                resp,
                staged.path,
                start,
                length,
                request=request,
                on_bytes=_on_chunk_sent,
            )
            await resp.write_eof()
        except (ConnectionResetError, BrokenPipeError):
            # Multi-chunk pullers (aria2) routinely close range connections
            # early; a client disconnect is not a server error.
            pass
        finally:
            staged.active_conns = max(0, staged.active_conns - 1)
            is_done = staged.active_conns == 0 and staged.served_bytes >= file_size
            await self._notify_serve_progress(transfer_id, staged, file_size, done=is_done, force=True)

    @staticmethod
    def _tune_response_transport(request: web.Request | None) -> None:
        if request is None or request.transport is None:
            return
        transport = request.transport
        sock = transport.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
            except OSError:
                pass
        if hasattr(transport, "set_write_buffer_limits"):
            try:
                transport.set_write_buffer_limits(high=4 * 1024 * 1024, low=1024 * 1024)
            except Exception:
                pass

    async def _stream_slice(
        self,
        resp: web.StreamResponse,
        path: Path,
        start: int,
        length: int,
        request: web.Request | None = None,
        on_bytes: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self._tune_response_transport(request)
        remaining = length
        with path.open("rb") as fh:
            await asyncio.to_thread(fh.seek, start)
            while remaining > 0:
                to_read = min(STREAM_BLOCK_SIZE, remaining)
                block = await asyncio.to_thread(fh.read, to_read)
                if not block:
                    break
                await resp.write(block)
                remaining -= len(block)
                if on_bytes is not None:
                    await on_bytes(len(block))

    async def handle_upload_init(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text='{"error":"invalid json"}', content_type="application/json")

        filename = sanitize_filename(str(body.get("filename") or "upload.bin"))
        total_size = int(body.get("total_size", -1))
        chunk_size = int(body.get("chunk_size", 0))
        total_chunks = int(body.get("total_chunks", 0))
        expected_sha256 = str(body.get("sha256") or "").strip().lower()

        if total_size < 0 or chunk_size <= 0 or total_chunks <= 0:
            raise web.HTTPBadRequest(text='{"error":"invalid size or chunk parameters"}', content_type="application/json")

        upload_id = secrets.token_hex(12)
        tmp_dir = self.download_dir / ".arialinux_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        temp_path = tmp_dir / f"{upload_id}.part"
        await asyncio.to_thread(_create_sparse_file, temp_path, total_size)

        session = UploadSession(
            upload_id=upload_id,
            filename=filename,
            total_size=total_size,
            chunk_size=chunk_size,
            total_chunks=total_chunks,
            expected_sha256=expected_sha256,
            temp_path=temp_path,
        )
        self._uploads[upload_id] = session
        await self._notify_upload_progress(session, 0, done=False, force=True)
        return web.json_response({"upload_id": upload_id, "chunk_size": chunk_size})

    async def _notify_upload_progress(
        self,
        session: UploadSession,
        received_bytes: int,
        done: bool,
        force: bool = False,
        filename_override: str | None = None,
    ) -> None:
        if self.on_upload_progress is None:
            return
        now = time.monotonic()
        if not force and (now - session.last_notify) < 0.15 and received_bytes < session.total_size:
            return
        session.last_notify = now
        maybe_coro = self.on_upload_progress(
            session.upload_id,
            filename_override or session.filename,
            min(received_bytes, session.total_size) if session.total_size > 0 else received_bytes,
            session.total_size,
            done,
        )
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro

    async def handle_upload_chunk(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        upload_id = request.match_info["upload_id"]
        try:
            index = int(request.match_info["index"])
        except ValueError:
            raise web.HTTPBadRequest(text='{"error":"invalid chunk index"}', content_type="application/json")

        session = self._uploads.get(upload_id)
        if session is None:
            raise web.HTTPNotFound(text='{"error":"unknown upload_id"}', content_type="application/json")
        if index < 0 or index >= session.total_chunks:
            raise web.HTTPBadRequest(text='{"error":"chunk index out of range"}', content_type="application/json")

        offset_header = request.headers.get("X-Chunk-Offset")
        offset = int(offset_header) if offset_header is not None else index * session.chunk_size
        data = await request.read()

        if offset < 0 or offset + len(data) > session.total_size:
            raise web.HTTPBadRequest(text='{"error":"chunk bounds exceed total_size"}', content_type="application/json")

        async with session.lock:
            await asyncio.to_thread(_write_file_at, session.temp_path, offset, data)
            session.received_chunks.add(index)
            session.received_chunk_sizes[index] = len(data)
            received_bytes = sum(session.received_chunk_sizes.values())
            received_count = len(session.received_chunks)

        await self._notify_upload_progress(
            session,
            received_bytes,
            done=False,
            force=(received_count == session.total_chunks),
        )

        return web.json_response(
            {
                "upload_id": upload_id,
                "index": index,
                "received": received_count,
                "total_chunks": session.total_chunks,
            }
        )

    async def handle_upload_complete(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        upload_id = request.match_info["upload_id"]
        session = self._uploads.get(upload_id)
        if session is None:
            raise web.HTTPNotFound(text='{"error":"unknown upload_id"}', content_type="application/json")

        if len(session.received_chunks) != session.total_chunks:
            missing = sorted(set(range(session.total_chunks)) - session.received_chunks)
            return web.json_response(
                {"error": "missing chunks", "missing": missing[:20]},
                status=409,
            )

        actual_size = session.temp_path.stat().st_size
        if actual_size != session.total_size:
            return web.json_response(
                {"error": "size mismatch", "expected": session.total_size, "actual": actual_size},
                status=400,
            )

        actual_sha256 = await asyncio.to_thread(compute_sha256, session.temp_path)
        if session.expected_sha256 and actual_sha256 != session.expected_sha256:
            return web.json_response(
                {"error": "sha256 mismatch", "expected": session.expected_sha256, "actual": actual_sha256},
                status=400,
            )

        dest = unique_destination(self.download_dir, session.filename)
        await asyncio.to_thread(shutil.move, str(session.temp_path), str(dest))
        del self._uploads[upload_id]

        await self._notify_upload_progress(
            session,
            actual_size,
            done=True,
            force=True,
            filename_override=dest.name,
        )

        if self.on_upload_complete is not None:
            maybe_coro = self.on_upload_complete(dest, actual_sha256, actual_size)
            if asyncio.iscoroutine(maybe_coro):
                await maybe_coro

        return web.json_response(
            {
                "status": "completed",
                "filename": dest.name,
                "path": str(dest),
                "size": actual_size,
                "sha256": actual_sha256,
            }
        )

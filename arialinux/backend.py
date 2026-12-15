"""Async backend coordinator for AriaLinux (no GUI toolkit, no threads).

Ports AriaWin's Qt-coupled ``AsyncBackend`` to plain asyncio so the same
code drives the Textual TUI, the ``arialinux serve`` daemon, and one-shot
CLI commands. All services (HTTP range/chunk server, UDP discovery,
aria2c RPC) run on the caller's event loop.
"""

from __future__ import annotations

import secrets
import uuid
from pathlib import Path
from typing import Any, Callable

import aiohttp

from arialinux.aria2_manager import Aria2Manager, aria2_install_hint
from arialinux.chunk_uploader import ChunkUploader
from arialinux.config import AppConfig, PairedPeer
from arialinux.discovery import DiscoveredPeer, LanDiscoveryService
from arialinux.http_server import AriaHttpServer
from arialinux.qr_pairing import get_local_lan_ip
from arialinux.transfers import SpeedTracker, TransferRow

StatusCallback = Callable[[str], None]
ErrorCallback = Callable[[str, str], None]
PeersCallback = Callable[[list[DiscoveredPeer]], None]


class AsyncBackend:
    def __init__(
        self,
        config: AppConfig,
        on_status: StatusCallback | None = None,
        on_error: ErrorCallback | None = None,
        on_peers_changed: PeersCallback | None = None,
    ) -> None:
        self.config = config
        self._on_status = on_status
        self._on_error = on_error
        self._on_peers_changed = on_peers_changed
        self._serve_rows: dict[str, TransferRow] = {}
        self._upload_rows: dict[str, TransferRow] = {}
        self._incoming_upload_rows: dict[str, TransferRow] = {}
        self._speed_tracker = SpeedTracker()
        self.aria2_ready = False
        self.started = False

        self.aria2 = Aria2Manager(
            download_dir=Path(config.download_dir),
            rpc_port=config.rpc_port,
            rpc_secret=config.rpc_secret,
            default_splits=config.normalized_chunks(),
        )
        self.http_server = AriaHttpServer(
            device_id=config.device_id,
            device_name=config.device_name,
            download_dir=Path(config.download_dir),
            token=config.pairing_token,
            port=config.http_port,
            require_offer_token=not config.allow_lan_offers,
            on_offer=self._handle_incoming_offer,
            on_upload_complete=self._handle_upload_complete,
            on_serve_progress=self._handle_serve_progress,
            on_upload_progress=self._handle_upload_progress,
        )
        self.discovery = LanDiscoveryService(
            device_id=config.device_id,
            device_name=config.device_name,
            http_port=config.http_port,
            discovery_port=config.discovery_port,
            on_peers_changed=lambda peers: self._emit_peers(peers),
            platform="linux",
        )
        self.uploader = ChunkUploader(parallel_chunks=config.normalized_chunks())

    # -- callback helpers ----------------------------------------------------

    def _emit_status(self, message: str) -> None:
        if self._on_status is not None:
            self._on_status(message)

    def _emit_error(self, title: str, message: str) -> None:
        if self._on_error is not None:
            self._on_error(title, message)
        else:
            self._emit_status(f"{title}: {message}")

    def _emit_peers(self, peers: list[DiscoveredPeer]) -> None:
        if self._on_peers_changed is not None:
            self._on_peers_changed(peers)

    @property
    def status_message(self) -> str:
        if self.aria2_ready:
            ext = " (shared)" if self.aria2.is_external else ""
            return (
                f"Ready | HTTP :{self.http_server.port} | UDP :{self.discovery.discovery_port} "
                f"| aria2c active{ext}"
            )
        return f"HTTP :{self.http_server.port} active | aria2c not available"

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        try:
            actual_http = await self.http_server.start()
            self.discovery.http_port = actual_http
            await self.discovery.start()
            for peer in self.config.paired_peer_list():
                self.discovery.register_paired_peer(peer.host, peer.port, peer.token, peer.name)
            self.aria2_ready = await self.aria2.start()
            self._emit_status(self.status_message)
            if not self.aria2_ready:
                self._emit_status(aria2_install_hint().splitlines()[0])
        except Exception as exc:
            self._emit_error("Startup Error", str(exc))
            raise

    async def stop(self) -> None:
        if not self.started:
            return
        self.started = False
        await self.discovery.stop()
        await self.http_server.stop()
        await self.aria2.stop()

    # -- pairing --------------------------------------------------------------

    def pair_with(self, peer: PairedPeer, persist: bool = True) -> DiscoveredPeer:
        registered = self.discovery.register_paired_peer(peer.host, peer.port, peer.token, peer.name)
        if persist:
            self.config.upsert_paired_peer(peer)
            self.config.save()
        self._emit_status(f"Paired with {peer.name or peer.host} ({peer.host}:{peer.port})")
        return registered

    # -- server callbacks ------------------------------------------------------

    async def _handle_upload_complete(self, dest: Path, sha256: str, size: int) -> None:
        self._emit_status(f"Received push upload: {dest.name} ({size} bytes)")

    def _handle_serve_progress(
        self,
        transfer_id: str,
        file_index: int,
        name: str,
        sent_bytes: int,
        total_bytes: int,
        active_conns: int,
        done: bool,
    ) -> None:
        row_id = f"serve_{transfer_id}_{file_index}"
        if done:
            self._speed_tracker.clear(row_id)
            speed_bps = 0
            status = "complete"
        else:
            speed_bps = self._speed_tracker.update(row_id, sent_bytes)
            status = "sending" if (sent_bytes > 0 or active_conns > 0) else "waiting"
        self._serve_rows[row_id] = TransferRow(
            task_id=row_id,
            kind="send",
            name=name,
            status=status,
            total_bytes=total_bytes,
            done_bytes=sent_bytes,
            speed_bps=speed_bps,
            connections=active_conns,
        )

    def _handle_upload_progress(
        self,
        upload_id: str,
        filename: str,
        received_bytes: int,
        total_bytes: int,
        done: bool,
    ) -> None:
        row_id = f"in_{upload_id}"
        if done:
            self._speed_tracker.clear(row_id)
            speed_bps = 0
            status = "complete"
            conns = 0
        else:
            speed_bps = self._speed_tracker.update(row_id, received_bytes)
            status = "receiving"
            conns = 1
        self._incoming_upload_rows[row_id] = TransferRow(
            task_id=row_id,
            kind="receive",
            name=filename,
            status=status,
            total_bytes=total_bytes,
            done_bytes=received_bytes,
            speed_bps=speed_bps,
            connections=conns,
        )

    async def _handle_incoming_offer(self, manifest: dict[str, Any]) -> bool:
        if not self.aria2_ready:
            self._emit_error(
                "aria2c Unavailable",
                "Incoming transfer rejected because aria2c is not running.",
            )
            return False

        transfer_id = str(manifest.get("transfer_id") or "")
        sender_host = str(manifest.get("sender_host") or "")
        sender_port = int(manifest.get("sender_port") or 53318)
        download_token = str(manifest.get("download_token") or "")
        files = manifest.get("files") or []
        if not transfer_id or not sender_host or not files:
            return False

        headers = {"X-Aria-Token": download_token} if download_token else None
        for file_entry in files:
            idx = int(file_entry.get("index", 0))
            name = str(file_entry.get("name") or f"file_{idx}")
            url = f"http://{sender_host}:{sender_port}/files/{transfer_id}/{idx}"
            await self.aria2.add_uri(
                [url],
                out=name,
                dir_path=self.config.download_dir,
                splits=self.config.normalized_chunks(),
                headers=headers,
            )
        sender_name = str(manifest.get("sender_name") or sender_host)
        self._emit_status(f"Queued {len(files)} file(s) from {sender_name} via aria2")
        return True

    # -- transfers --------------------------------------------------------------

    async def refresh_transfers(self) -> list[TransferRow]:
        rows: list[TransferRow] = []
        if self.aria2_ready:
            try:
                tasks = await self.aria2.list_all_tasks()
                for t in tasks:
                    rows.append(
                        TransferRow(
                            task_id=t.gid,
                            kind="aria2",
                            name=t.filename,
                            status=t.status,
                            total_bytes=t.total_length,
                            done_bytes=t.completed_length,
                            speed_bps=t.download_speed,
                            connections=t.connections,
                        )
                    )
            except Exception:
                pass
        rows.extend(self._serve_rows.values())
        rows.extend(self._upload_rows.values())
        rows.extend(self._incoming_upload_rows.values())
        return rows

    async def pause_transfer(self, task_id: str) -> None:
        if self.aria2_ready:
            await self.aria2.pause(task_id)

    async def resume_transfer(self, task_id: str) -> None:
        if self.aria2_ready:
            await self.aria2.unpause(task_id)

    async def remove_transfer(self, task_id: str) -> None:
        removed = False
        for store in (self._serve_rows, self._upload_rows, self._incoming_upload_rows):
            if task_id in store:
                del store[task_id]
                self._speed_tracker.clear(task_id)
                removed = True
        if not removed and self.aria2_ready:
            await self.aria2.remove(task_id)

    async def clear_completed(self) -> None:
        for store in (self._serve_rows, self._upload_rows, self._incoming_upload_rows):
            done_ids = [tid for tid, r in store.items() if r.status in ("complete", "error")]
            for tid in done_ids:
                del store[tid]
                self._speed_tracker.clear(tid)
        if self.aria2_ready:
            try:
                await self.aria2.call("aria2.purgeDownloadResult")
            except Exception:
                pass

    async def add_url_download(self, url: str, chunks: int) -> str:
        if not self.aria2_ready:
            raise RuntimeError(aria2_install_hint())
        gid = await self.aria2.add_uri([url], dir_path=self.config.download_dir, splits=chunks)
        self._emit_status(f"Added download {gid} ({chunks} chunks)")
        return gid

    async def send_offer_to_peer(self, peer: DiscoveredPeer, file_paths: list[Path]) -> None:
        transfer_id = secrets.token_hex(8)
        row_ids: list[str] = []
        for idx, raw_path in enumerate(file_paths):
            p = Path(raw_path).resolve()
            row_id = f"serve_{transfer_id}_{idx}"
            row_ids.append(row_id)
            size = p.stat().st_size if p.is_file() else 0
            self._serve_rows[row_id] = TransferRow(
                task_id=row_id,
                kind="send",
                name=p.name,
                status="hashing",
                total_bytes=size,
                done_bytes=0,
                speed_bps=0,
                connections=0,
            )

        try:
            staged = await self.http_server.stage_files_async(file_paths, transfer_id=transfer_id)
            for f in staged.files:
                row_id = f"serve_{transfer_id}_{f.index}"
                self._serve_rows[row_id] = TransferRow(
                    task_id=row_id,
                    kind="send",
                    name=f.name,
                    status="waiting",
                    total_bytes=f.size,
                    done_bytes=0,
                    speed_bps=0,
                    connections=0,
                )

            lan_ip = get_local_lan_ip()
            manifest = {
                "transfer_id": staged.transfer_id,
                "sender_id": self.config.device_id,
                "sender_name": self.config.device_name,
                "sender_host": lan_ip,
                "sender_port": self.http_server.port,
                "download_token": self.config.pairing_token,
                "files": [
                    {
                        "index": f.index,
                        "name": f.name,
                        "size": f.size,
                        "sha256": f.sha256,
                    }
                    for f in staged.files
                ],
            }
            headers = {"X-Aria-Token": peer.token} if peer.token else {}
            url = f"http://{peer.host}:{peer.port}/api/v1/offer"
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                async with session.post(url, json=manifest, headers=headers) as resp:
                    if resp.status >= 400:
                        text = await resp.text()
                        raise RuntimeError(f"Peer rejected offer ({resp.status}): {text}")
            self._emit_status(f"Sent offer for {len(file_paths)} file(s) to {peer.name}")
        except Exception:
            for row_id in row_ids:
                existing = self._serve_rows.get(row_id)
                if existing is not None:
                    self._serve_rows[row_id] = TransferRow(
                        task_id=existing.task_id,
                        kind=existing.kind,
                        name=existing.name,
                        status="error",
                        total_bytes=existing.total_bytes,
                        done_bytes=existing.done_bytes,
                        speed_bps=0,
                        connections=0,
                    )
            raise

    async def push_upload_to_peer(self, peer: DiscoveredPeer, file_paths: list[Path]) -> None:
        if not peer.token:
            raise RuntimeError("Push upload requires a paired peer token (pair via URI/QR first).")
        base_url = f"http://{peer.host}:{peer.port}"
        chunks = self.config.normalized_chunks()
        for path in file_paths:
            task_id = f"up_{uuid.uuid4().hex[:8]}"
            total_size = path.stat().st_size
            self._upload_rows[task_id] = TransferRow(
                task_id=task_id,
                kind="upload",
                name=path.name,
                status="hashing",
                total_bytes=total_size,
                done_bytes=0,
                speed_bps=0,
                connections=chunks,
            )

            def _progress(sent: int, total: int, workers: int, tid: str = task_id, fname: str = path.name) -> None:
                speed_bps = self._speed_tracker.update(tid, sent)
                self._upload_rows[tid] = TransferRow(
                    task_id=tid,
                    kind="upload",
                    name=fname,
                    status="uploading",
                    total_bytes=total,
                    done_bytes=sent,
                    speed_bps=speed_bps,
                    connections=workers,
                )

            try:
                await self.uploader.upload_file(
                    path,
                    base_url=base_url,
                    token=peer.token,
                    parallel_chunks=chunks,
                    on_progress=_progress,
                )
                self._speed_tracker.clear(task_id)
                self._upload_rows[task_id] = TransferRow(
                    task_id=task_id,
                    kind="upload",
                    name=path.name,
                    status="complete",
                    total_bytes=total_size,
                    done_bytes=total_size,
                    speed_bps=0,
                    connections=chunks,
                )
                self._emit_status(f"Push upload finished: {path.name} -> {peer.name}")
            except Exception as exc:
                self._speed_tracker.clear(task_id)
                prev = self._upload_rows.get(task_id)
                self._upload_rows[task_id] = TransferRow(
                    task_id=task_id,
                    kind="upload",
                    name=path.name,
                    status="error",
                    total_bytes=total_size,
                    done_bytes=prev.done_bytes if prev else 0,
                    speed_bps=0,
                    connections=0,
                )
                raise exc

    def apply_config(self) -> None:
        cfg = self.config
        self.aria2.download_dir = Path(cfg.download_dir)
        self.aria2.default_splits = cfg.normalized_chunks()
        self.http_server.device_name = cfg.device_name
        self.http_server.download_dir = Path(cfg.download_dir)
        self.http_server.require_offer_token = not cfg.allow_lan_offers
        self.discovery.device_name = cfg.device_name
        self.uploader.parallel_chunks = cfg.normalized_chunks()

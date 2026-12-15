"""aria2c subprocess lifecycle and JSON-RPC 2.0 client."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from arialinux import DEFAULT_RPC_PORT


@dataclass
class Aria2TaskStatus:
    gid: str
    status: str
    total_length: int
    completed_length: int
    download_speed: int
    connections: int
    filename: str
    error_message: str = ""

    @property
    def progress(self) -> float:
        if self.total_length <= 0:
            return 0.0
        return min(100.0, (self.completed_length / self.total_length) * 100.0)


def find_aria2_binary() -> str | None:
    """Locate the ``aria2c`` executable: bundled bin/, ~/.local/bin, or PATH."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            meipass = Path(getattr(sys, "_MEIPASS"))
            candidates.extend([meipass / "bin" / "aria2c", meipass / "aria2c"])
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([
            exe_dir / "bin" / "aria2c",
            exe_dir / "_internal" / "bin" / "aria2c",
            exe_dir / "aria2c",
        ])

    repo_root = Path(__file__).resolve().parent.parent
    candidates.extend([
        repo_root / "bin" / "aria2c",
        Path.home() / ".local" / "bin" / "aria2c",
    ])
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    return shutil.which("aria2c")


def aria2_install_hint() -> str:
    return (
        "aria2c not found. Install it with your package manager, e.g.:\n"
        "  Debian/Ubuntu: sudo apt install aria2\n"
        "  Fedora:        sudo dnf install aria2\n"
        "  Arch/CachyOS:  sudo pacman -S aria2\n"
        "  NixOS:         nix-shell -p aria2\n"
        "or drop a static build at ./bin/aria2c"
    )


def build_rpc_payload(
    method: str,
    params: list[Any] | None = None,
    rpc_secret: str = "",
    req_id: str | None = None,
) -> dict[str, Any]:
    rpc_params: list[Any] = []
    if rpc_secret:
        rpc_params.append(f"token:{rpc_secret}")
    if params:
        rpc_params.extend(params)
    return {
        "jsonrpc": "2.0",
        "id": req_id or uuid.uuid4().hex[:12],
        "method": method,
        "params": rpc_params,
    }


def parse_task_status(raw: dict[str, Any]) -> Aria2TaskStatus:
    files = raw.get("files") or []
    name = ""
    if files and isinstance(files[0], dict):
        file_path = str(files[0].get("path") or "")
        if file_path:
            name = os.path.basename(file_path)
        else:
            uris = files[0].get("uris") or []
            if uris and isinstance(uris[0], dict):
                name = str(uris[0].get("uri") or "").split("/")[-1].split("?")[0]
    return Aria2TaskStatus(
        gid=str(raw.get("gid") or ""),
        status=str(raw.get("status") or "unknown"),
        total_length=int(raw.get("totalLength") or 0),
        completed_length=int(raw.get("completedLength") or 0),
        download_speed=int(raw.get("downloadSpeed") or 0),
        connections=int(raw.get("connections") or 0),
        filename=name or str(raw.get("gid") or "download"),
        error_message=str(raw.get("errorMessage") or ""),
    )


class Aria2Error(RuntimeError):
    """Raised when aria2c RPC returns an error or cannot be reached."""


class Aria2Manager:
    """Manages aria2c daemon and communicates over JSON-RPC 2.0."""

    def __init__(
        self,
        download_dir: Path,
        rpc_port: int = DEFAULT_RPC_PORT,
        rpc_secret: str = "",
        default_splits: int = 8,
        rpc_url: str | None = None,
        binary_path: str | None = None,
    ) -> None:
        self.download_dir = Path(download_dir)
        self.rpc_port = rpc_port
        self.rpc_secret = rpc_secret or hashlib.sha256(os.urandom(16)).hexdigest()[:24]
        self.default_splits = max(1, min(16, int(default_splits)))
        self.rpc_url = rpc_url or f"http://127.0.0.1:{rpc_port}/jsonrpc"
        self.binary_path = binary_path
        self._process: subprocess.Popen[bytes] | None = None
        self._session: aiohttp.ClientSession | None = None
        # True when connecting to an aria2c daemon owned by another process
        # (e.g. a second `arialinux` CLI invocation while the TUI is open).
        self.is_external = False

    @property
    def is_process_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=15)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def start(self) -> bool:
        self.download_dir.mkdir(parents=True, exist_ok=True)
        if self.is_process_running or self.is_external:
            return True
        # Reuse an already-running daemon on this RPC port (same secret):
        # lets `arialinux download ...` share the TUI's aria2c.
        try:
            await self.get_version()
            self.is_external = True
            return True
        except Exception:
            pass
        exe = self.binary_path or find_aria2_binary()
        if not exe:
            return False

        splits = str(self.default_splits)
        cmd = [
            exe,
            "--enable-rpc=true",
            "--rpc-listen-all=false",
            f"--rpc-listen-port={self.rpc_port}",
            f"--rpc-secret={self.rpc_secret}",
            f"--dir={self.download_dir}",
            "--continue=true",
            "--min-split-size=1M",
            f"--max-connection-per-server={splits}",
            f"--split={splits}",
            "--file-allocation=none",
            "--auto-file-renaming=true",
            "--disk-cache=64M",
            "--socket-recv-buffer-size=2M",
            "--stream-piece-selector=inorder",
            "--enable-http-keep-alive=true",
            "--summary-interval=0",
            "--quiet=true",
        ]
        self._process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(25):
            if not self.is_process_running:
                return False
            try:
                await self.get_version()
                return True
            except Exception:
                await asyncio.sleep(0.15)
        return self.is_process_running

    async def stop(self) -> None:
        if self.is_external:
            # Owned by another AriaLinux process; leave it running.
            self.is_external = False
            if self._session is not None and not self._session.closed:
                await self._session.close()
            self._session = None
            return
        if self.is_process_running:
            try:
                # The daemon exits mid-response, so don't wait out the full
                # RPC timeout for a reply that may never arrive.
                await asyncio.wait_for(self.call("aria2.shutdown"), timeout=2)
            except Exception:
                pass
            try:
                self._process.wait(timeout=3)
            except Exception:
                self._process.terminate()
                try:
                    self._process.wait(timeout=2)
                except Exception:
                    self._process.kill()
        self._process = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def call(self, method: str, params: list[Any] | None = None) -> Any:
        payload = build_rpc_payload(method, params=params, rpc_secret=self.rpc_secret)
        session = await self._get_session()
        async with session.post(self.rpc_url, json=payload) as resp:
            data = await resp.json()
        if "error" in data and data["error"] is not None:
            err = data["error"]
            raise Aria2Error(f"aria2 RPC error {err.get('code')}: {err.get('message')}")
        return data.get("result")

    async def get_version(self) -> dict[str, Any]:
        return await self.call("aria2.getVersion")

    async def add_uri(
        self,
        uris: list[str],
        out: str | None = None,
        dir_path: str | Path | None = None,
        splits: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        n = max(1, min(16, int(splits if splits is not None else self.default_splits)))
        options: dict[str, Any] = {
            "split": str(n),
            "max-connection-per-server": str(n),
            "min-split-size": "1M",
            "continue": "true",
            "dir": str(dir_path or self.download_dir),
        }
        if out:
            options["out"] = os.path.basename(out)
        if headers:
            options["header"] = [f"{k}: {v}" for k, v in headers.items()]
        result = await self.call("aria2.addUri", [uris, options])
        return str(result)

    async def pause(self, gid: str) -> str:
        return str(await self.call("aria2.pause", [gid]))

    async def unpause(self, gid: str) -> str:
        return str(await self.call("aria2.unpause", [gid]))

    async def remove(self, gid: str) -> str:
        try:
            return str(await self.call("aria2.forceRemove", [gid]))
        except Aria2Error:
            return str(await self.call("aria2.removeDownloadResult", [gid]))

    async def tell_active(self) -> list[Aria2TaskStatus]:
        rows = await self.call("aria2.tellActive") or []
        return [parse_task_status(r) for r in rows]

    async def tell_waiting(self, offset: int = 0, num: int = 100) -> list[Aria2TaskStatus]:
        rows = await self.call("aria2.tellWaiting", [offset, num]) or []
        return [parse_task_status(r) for r in rows]

    async def tell_stopped(self, offset: int = 0, num: int = 100) -> list[Aria2TaskStatus]:
        rows = await self.call("aria2.tellStopped", [offset, num]) or []
        return [parse_task_status(r) for r in rows]

    async def list_all_tasks(self) -> list[Aria2TaskStatus]:
        active, waiting, stopped = await asyncio.gather(
            self.tell_active(),
            self.tell_waiting(0, 100),
            self.tell_stopped(0, 100),
        )
        return [*active, *waiting, *stopped]

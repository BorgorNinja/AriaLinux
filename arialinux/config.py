"""Configuration management for AriaLinux (XDG paths, no GUI deps)."""

from __future__ import annotations

import json
import os
import secrets
import socket
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from arialinux import DEFAULT_DISCOVERY_PORT, DEFAULT_HTTP_PORT, DEFAULT_RPC_PORT


def default_download_dir() -> Path:
    xdg = os.environ.get("XDG_DOWNLOAD_DIR")
    base = Path(xdg).expanduser() if xdg else Path.home() / "Downloads"
    return base / "AriaLinux"


def default_config_path() -> Path:
    override = os.environ.get("ARIALINUX_CONFIG")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "arialinux" / "config.json"


@dataclass
class PairedPeer:
    host: str
    port: int
    token: str
    name: str = ""


@dataclass
class AppConfig:
    device_id: str
    device_name: str
    download_dir: str
    http_port: int = DEFAULT_HTTP_PORT
    discovery_port: int = DEFAULT_DISCOVERY_PORT
    rpc_port: int = DEFAULT_RPC_PORT
    chunk_count: int = 8
    pairing_token: str = ""
    rpc_secret: str = ""
    allow_lan_offers: bool = True
    paired_peers: list[dict] = field(default_factory=list)

    @classmethod
    def create_default(cls) -> "AppConfig":
        return cls(
            device_id=uuid.uuid4().hex[:16],
            device_name=socket.gethostname() or "AriaLinux-PC",
            download_dir=str(default_download_dir()),
            http_port=DEFAULT_HTTP_PORT,
            discovery_port=DEFAULT_DISCOVERY_PORT,
            rpc_port=DEFAULT_RPC_PORT,
            chunk_count=8,
            pairing_token=secrets.token_hex(16),
            rpc_secret=secrets.token_hex(16),
            allow_lan_offers=True,
            paired_peers=[],
        )

    def normalized_chunks(self) -> int:
        return max(1, min(16, int(self.chunk_count)))

    def save(self, path: Path | None = None) -> None:
        target = path or default_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(target)

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        target = path or default_config_path()
        if not target.exists():
            cfg = cls.create_default()
            cfg.save(target)
            return cfg
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            defaults = cls.create_default()
            peers: list[dict] = []
            for item in raw.get("paired_peers") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    peers.append(
                        {
                            "host": str(item.get("host") or ""),
                            "port": int(item.get("port") or DEFAULT_HTTP_PORT),
                            "token": str(item.get("token") or ""),
                            "name": str(item.get("name") or item.get("host") or ""),
                        }
                    )
                except (TypeError, ValueError):
                    continue
            peers = [p for p in peers if p["host"] and p["token"]]
            return cls(
                device_id=str(raw.get("device_id") or defaults.device_id),
                device_name=str(raw.get("device_name") or defaults.device_name),
                download_dir=str(raw.get("download_dir") or defaults.download_dir),
                http_port=int(raw.get("http_port") or DEFAULT_HTTP_PORT),
                discovery_port=int(raw.get("discovery_port") or DEFAULT_DISCOVERY_PORT),
                rpc_port=int(raw.get("rpc_port") or DEFAULT_RPC_PORT),
                chunk_count=max(1, min(16, int(raw.get("chunk_count") or 8))),
                pairing_token=str(raw.get("pairing_token") or defaults.pairing_token),
                rpc_secret=str(raw.get("rpc_secret") or defaults.rpc_secret),
                allow_lan_offers=bool(raw.get("allow_lan_offers", True)),
                paired_peers=peers,
            )
        except Exception:
            cfg = cls.create_default()
            cfg.save(target)
            return cfg

    # -- paired peers (persisted `arialinux pair` results) -------------------

    def upsert_paired_peer(self, peer: PairedPeer) -> None:
        self.paired_peers = [
            p
            for p in self.paired_peers
            if not (p.get("host") == peer.host and int(p.get("port") or 0) == peer.port)
        ]
        self.paired_peers.append(
            {"host": peer.host, "port": peer.port, "token": peer.token, "name": peer.name or peer.host}
        )

    def remove_paired_peer(self, host: str, port: int) -> bool:
        before = len(self.paired_peers)
        self.paired_peers = [
            p for p in self.paired_peers if not (p.get("host") == host and int(p.get("port") or 0) == port)
        ]
        return len(self.paired_peers) != before

    def paired_peer_list(self) -> list[PairedPeer]:
        return [
            PairedPeer(
                host=str(p.get("host") or ""),
                port=int(p.get("port") or DEFAULT_HTTP_PORT),
                token=str(p.get("token") or ""),
                name=str(p.get("name") or p.get("host") or ""),
            )
            for p in self.paired_peers
            if p.get("host") and p.get("token")
        ]

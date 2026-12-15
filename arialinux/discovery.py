"""UDP LAN auto-discovery broadcaster and listener (port 53319)."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from dataclasses import dataclass
from typing import Callable

from arialinux import DEFAULT_DISCOVERY_PORT, DEFAULT_HTTP_PORT, PROTOCOL_VERSION


@dataclass
class DiscoveredPeer:
    device_id: str
    name: str
    platform: str
    host: str
    port: int
    v: int
    last_seen: float
    token: str = ""
    paired: bool = False


def encode_beacon(
    device_id: str,
    name: str,
    platform: str = "linux",
    port: int = DEFAULT_HTTP_PORT,
    v: int = PROTOCOL_VERSION,
) -> bytes:
    payload = {
        "device_id": device_id,
        "name": name,
        "platform": platform,
        "port": int(port),
        "v": int(v),
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def decode_beacon(data: bytes, sender_ip: str, now: float | None = None) -> DiscoveredPeer | None:
    try:
        obj = json.loads(data.decode("utf-8"))
        if not isinstance(obj, dict):
            return None
        device_id = str(obj.get("device_id") or "").strip()
        name = str(obj.get("name") or "").strip()
        platform = str(obj.get("platform") or "unknown").strip()
        port = int(obj.get("port") or 0)
        v = int(obj.get("v") or 0)
        if not device_id or not name or not (1 <= port <= 65535) or v != PROTOCOL_VERSION:
            return None
        return DiscoveredPeer(
            device_id=device_id,
            name=name,
            platform=platform,
            host=sender_ip,
            port=port,
            v=v,
            last_seen=now if now is not None else time.monotonic(),
        )
    except Exception:
        return None


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_packet: Callable[[bytes, tuple[str, int]], None]) -> None:
        self._on_packet = on_packet

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._on_packet(data, addr)


class LanDiscoveryService:
    """Broadcasts UDP beacons every 2s and tracks peers with 10s expiry TTL."""

    def __init__(
        self,
        device_id: str,
        device_name: str,
        http_port: int = DEFAULT_HTTP_PORT,
        discovery_port: int = DEFAULT_DISCOVERY_PORT,
        broadcast_interval: float = 2.0,
        peer_ttl: float = 10.0,
        broadcast_targets: list[str] | None = None,
        on_peers_changed: Callable[[list[DiscoveredPeer]], None] | None = None,
        platform: str = "linux",
    ) -> None:
        self.device_id = device_id
        self.device_name = device_name
        self.platform = platform
        self.http_port = http_port
        self.discovery_port = discovery_port
        self.broadcast_interval = broadcast_interval
        self.peer_ttl = peer_ttl
        self.broadcast_targets = broadcast_targets or ["255.255.255.255"]
        self.on_peers_changed = on_peers_changed

        self._peers: dict[str, DiscoveredPeer] = {}
        self._paired_tokens: dict[str, str] = {}
        self._transport: asyncio.DatagramTransport | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False

    def register_paired_peer(self, host: str, port: int, token: str, name: str) -> DiscoveredPeer:
        key = f"paired:{host}:{port}"
        self._paired_tokens[f"{host}:{port}"] = token
        peer = DiscoveredPeer(
            device_id=key,
            name=name,
            platform="paired",
            host=host,
            port=port,
            v=PROTOCOL_VERSION,
            last_seen=time.monotonic(),
            token=token,
            paired=True,
        )
        # Update matching LAN peer if one already exists on same host:port
        matched = False
        for existing in self._peers.values():
            if existing.host == host and existing.port == port:
                existing.token = token
                existing.paired = True
                matched = True
        if not matched:
            self._peers[key] = peer
        self._notify()
        return peer

    def get_peers(self, now: float | None = None) -> list[DiscoveredPeer]:
        self.prune_expired(now=now)
        return sorted(self._peers.values(), key=lambda p: (not p.paired, p.name.lower(), p.host))

    def prune_expired(self, now: float | None = None) -> bool:
        ts = now if now is not None else time.monotonic()
        expired = [
            key
            for key, peer in self._peers.items()
            if not peer.paired and (ts - peer.last_seen) > self.peer_ttl
        ]
        for key in expired:
            del self._peers[key]
        if expired:
            self._notify()
            return True
        return False

    def handle_packet(self, data: bytes, addr: tuple[str, int], now: float | None = None) -> DiscoveredPeer | None:
        peer = decode_beacon(data, addr[0], now=now)
        if peer is None or peer.device_id == self.device_id:
            return None
        endpoint_key = f"{peer.host}:{peer.port}"
        if endpoint_key in self._paired_tokens:
            peer.token = self._paired_tokens[endpoint_key]
            peer.paired = True
            self._peers.pop(f"paired:{endpoint_key}", None)
        elif peer.device_id in self._peers and self._peers[peer.device_id].paired:
            peer.token = self._peers[peer.device_id].token
            peer.paired = True
        self._peers[peer.device_id] = peer
        self._notify()
        return peer

    def _notify(self) -> None:
        if self.on_peers_changed is not None:
            self.on_peers_changed(self.get_peers())

    async def start(self, bind_host: str = "0.0.0.0") -> int:
        if self._running:
            return self.discovery_port
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind((bind_host, self.discovery_port))
        sock.setblocking(False)

        actual_port = sock.getsockname()[1]
        self.discovery_port = actual_port

        transport, _ = await loop.create_datagram_endpoint(
            lambda: _DiscoveryProtocol(self.handle_packet),
            sock=sock,
        )
        self._transport = transport
        self._running = True
        self._tasks = [
            asyncio.create_task(self._broadcast_loop()),
            asyncio.create_task(self._prune_loop()),
        ]
        return actual_port

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def send_beacon_once(self) -> None:
        if self._transport is None:
            return
        payload = encode_beacon(
            device_id=self.device_id,
            name=self.device_name,
            platform=self.platform,
            port=self.http_port,
        )
        for target in self.broadcast_targets:
            try:
                self._transport.sendto(payload, (target, self.discovery_port))
            except OSError:
                pass

    async def _broadcast_loop(self) -> None:
        while self._running:
            self.send_beacon_once()
            await asyncio.sleep(self.broadcast_interval)

    async def _prune_loop(self) -> None:
        while self._running:
            await asyncio.sleep(min(2.0, self.peer_ttl / 2.0))
            self.prune_expired()

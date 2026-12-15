"""Tests for UDP LAN discovery beacons and QR pairing URI generation/parsing."""

from __future__ import annotations

import asyncio

import pytest

from arialinux.discovery import LanDiscoveryService, decode_beacon, encode_beacon
from arialinux.qr_pairing import build_pairing_uri, parse_pairing_uri, render_qr_terminal


def test_pairing_uri_roundtrip_and_terminal_qr() -> None:
    token = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    uri = build_pairing_uri(
        host="192.168.1.42",
        port=53318,
        token=token,
        name="Rochelle's PC",
        v=1,
    )
    assert uri.startswith("ariashare://pair?")

    parsed = parse_pairing_uri(uri)
    assert parsed.host == "192.168.1.42"
    assert parsed.port == 53318
    assert parsed.token == token
    assert parsed.name == "Rochelle's PC"
    assert parsed.v == 1

    # Terminal QR is optional (needs the `qrcode` extra); when present it
    # must render as block characters, never as a PNG/GUI image.
    rendered = render_qr_terminal(uri)
    if rendered is not None:
        assert "█" in rendered
        assert len(rendered.splitlines()) > 10


@pytest.mark.parametrize(
    "bad_uri",
    [
        "http://pair?host=1.2.3.4&port=53318&token=0123456789abcdef0123456789abcdef&v=1",
        "ariashare://wrong?host=1.2.3.4&port=53318&token=0123456789abcdef0123456789abcdef&v=1",
        "ariashare://pair?host=1.2.3.4&port=99999&token=0123456789abcdef0123456789abcdef&v=1",
        "ariashare://pair?host=1.2.3.4&port=53318&token=short&v=1",
        "ariashare://pair?host=1.2.3.4&port=53318&token=0123456789abcdef0123456789abcdef&v=2",
    ],
)
def test_pairing_uri_validation_rejects_invalid(bad_uri: str) -> None:
    with pytest.raises(ValueError):
        parse_pairing_uri(bad_uri)


@pytest.mark.asyncio
async def test_udp_discovery_beacon_roundtrip_and_ttl() -> None:
    receiver = LanDiscoveryService(
        device_id="linux-1",
        device_name="LinuxHost",
        http_port=53318,
        discovery_port=0,
        broadcast_interval=5.0,
        peer_ttl=10.0,
    )
    port = await receiver.start(bind_host="127.0.0.1")

    sender = LanDiscoveryService(
        device_id="droid-1",
        device_name="Pixel 9",
        http_port=53318,
        discovery_port=port,
        broadcast_interval=0.2,
        peer_ttl=10.0,
        broadcast_targets=["127.0.0.1"],
    )
    # Manually decode/encode verification
    raw_beacon = encode_beacon("droid-1", "Pixel 9", platform="android", port=53318)
    decoded = decode_beacon(raw_beacon, "192.168.1.55", now=100.0)
    assert decoded is not None
    assert decoded.platform == "android"
    assert decoded.host == "192.168.1.55"

    try:
        sender._transport = receiver._transport
        sender.send_beacon_once()
        await asyncio.sleep(0.1)

        peers = receiver.get_peers()
        assert len(peers) == 1
        assert peers[0].device_id == "droid-1"
        assert peers[0].name == "Pixel 9"

        # Self beacon is ignored
        self_beacon = encode_beacon("linux-1", "LinuxHost")
        assert receiver.handle_packet(self_beacon, ("127.0.0.1", port)) is None

        # Expiry after TTL
        future_now = peers[0].last_seen + 11.0
        assert receiver.get_peers(now=future_now) == []
    finally:
        sender._transport = None
        await receiver.stop()

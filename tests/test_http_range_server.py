"""Tests for AriaHttpServer RFC 7233 range streaming, auth, and offer handling."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import aiohttp
import pytest

from arialinux.http_server import AriaHttpServer, parse_byte_range


def test_parse_byte_range_cases() -> None:
    assert parse_byte_range("bytes=0-99", 1000) == (0, 99)
    assert parse_byte_range("bytes=900-", 1000) == (900, 999)
    assert parse_byte_range("bytes=-100", 1000) == (900, 999)
    assert parse_byte_range("bytes=0-5000", 1000) == (0, 999)

    with pytest.raises(ValueError):
        parse_byte_range("bytes=1000-1005", 1000)
    with pytest.raises(ValueError):
        parse_byte_range("bytes=50-10", 1000)
    with pytest.raises(ValueError):
        parse_byte_range("items=0-5", 1000)


@pytest.mark.asyncio
async def test_http_range_server_206_and_sha256(tmp_path: Path) -> None:
    payload = os.urandom(600 * 1024 + 137)  # > 2x 256KB stream blocks
    expected_sha = hashlib.sha256(payload).hexdigest()
    src_file = tmp_path / "sample.bin"
    src_file.write_bytes(payload)

    received_offers: list[dict] = []
    serve_events: list[tuple[str, int, str, int, int, int, bool]] = []

    async def on_offer(manifest: dict) -> bool:
        received_offers.append(manifest)
        return True

    def on_serve_progress(
        tid: str, idx: int, name: str, sent: int, total: int, conns: int, done: bool
    ) -> None:
        serve_events.append((tid, idx, name, sent, total, conns, done))

    token = "0123456789abcdef0123456789abcdef"
    server = AriaHttpServer(
        device_id="win-test-1",
        device_name="TestWin",
        download_dir=tmp_path / "downloads",
        token=token,
        port=0,
        require_offer_token=True,
        on_offer=on_offer,
        on_serve_progress=on_serve_progress,
    )
    staged = await server.stage_files_async([src_file], transfer_id="tx123")
    port = await server.start(host="127.0.0.1")
    base = f"http://127.0.0.1:{port}"

    try:
        async with aiohttp.ClientSession() as session:
            # Device info endpoint
            async with session.get(f"{base}/api/v1/info") as resp:
                assert resp.status == 200
                info = await resp.json()
                assert info["device_id"] == "win-test-1"
                assert info["platform"] == "linux"
                assert info["v"] == 1

            # Missing token rejected
            async with session.get(f"{base}/files/tx123/0") as resp:
                assert resp.status == 401

            headers = {"X-Aria-Token": token}

            # HEAD reports Accept-Ranges and total length
            async with session.head(f"{base}/files/tx123/0", headers=headers) as resp:
                assert resp.status == 200
                assert resp.headers["Accept-Ranges"] == "bytes"
                assert int(resp.headers["Content-Length"]) == len(payload)

            # Multi-range sequential slices reassemble identically
            slice_size = 150 * 1024
            reassembled = bytearray()
            offset = 0
            while offset < len(payload):
                end = min(offset + slice_size - 1, len(payload) - 1)
                async with session.get(
                    f"{base}/files/tx123/0",
                    headers={**headers, "Range": f"bytes={offset}-{end}"},
                ) as resp:
                    assert resp.status == 206
                    assert resp.headers["Accept-Ranges"] == "bytes"
                    assert resp.headers["Content-Range"] == f"bytes {offset}-{end}/{len(payload)}"
                    chunk = await resp.read()
                    assert len(chunk) == (end - offset + 1)
                    reassembled.extend(chunk)
                offset = end + 1

            assert hashlib.sha256(bytes(reassembled)).hexdigest() == expected_sha
            assert len(serve_events) >= 2
            assert serve_events[-1][0] == "tx123"
            assert serve_events[-1][3] == len(payload)
            assert serve_events[-1][4] == len(payload)
            assert serve_events[-1][6] is True

            # Suffix range
            async with session.get(
                f"{base}/files/tx123/0",
                headers={**headers, "Range": "bytes=-64"},
            ) as resp:
                assert resp.status == 206
                tail = await resp.read()
                assert tail == payload[-64:]

            # Out-of-bounds range -> 416
            async with session.get(
                f"{base}/files/tx123/0",
                headers={**headers, "Range": f"bytes={len(payload) + 10}-"},
            ) as resp:
                assert resp.status == 416
                assert resp.headers["Content-Range"] == f"bytes */{len(payload)}"

            # Offer endpoint
            offer_body = {
                "transfer_id": staged.transfer_id,
                "sender_name": "Peer",
                "files": [{"index": 0, "name": "sample.bin", "size": len(payload)}],
            }
            async with session.post(f"{base}/api/v1/offer", json=offer_body, headers=headers) as resp:
                assert resp.status == 202
                data = await resp.json()
                assert data["accepted"] is True
                assert len(received_offers) == 1
    finally:
        await server.stop()

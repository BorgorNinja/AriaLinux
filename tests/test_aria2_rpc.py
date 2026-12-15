"""Tests for Aria2Manager JSON-RPC 2.0 payload formatting and RPC calls."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from arialinux.aria2_manager import Aria2Error, Aria2Manager, build_rpc_payload


def test_build_rpc_payload_with_secret() -> None:
    payload = build_rpc_payload(
        "aria2.addUri",
        params=[["http://example.com/file.zip"], {"split": "8"}],
        rpc_secret="mysecret",
        req_id="req1",
    )
    assert payload == {
        "jsonrpc": "2.0",
        "id": "req1",
        "method": "aria2.addUri",
        "params": ["token:mysecret", ["http://example.com/file.zip"], {"split": "8"}],
    }


@pytest.mark.asyncio
async def test_aria2_rpc_client_against_mock_server(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    async def handle_rpc(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(body)
        method = body["method"]
        req_id = body["id"]

        if method == "aria2.getVersion":
            return web.json_response({"jsonrpc": "2.0", "id": req_id, "result": {"version": "1.37.0"}})
        if method == "aria2.addUri":
            return web.json_response({"jsonrpc": "2.0", "id": req_id, "result": "gid0001"})
        if method == "aria2.tellActive":
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": [
                        {
                            "gid": "gid0001",
                            "status": "active",
                            "totalLength": "1048576",
                            "completedLength": "524288",
                            "downloadSpeed": "262144",
                            "connections": "8",
                            "files": [{"path": "/tmp/movie.mp4"}],
                        }
                    ],
                }
            )
        if method in ("aria2.tellWaiting", "aria2.tellStopped"):
            return web.json_response({"jsonrpc": "2.0", "id": req_id, "result": []})
        if method in ("aria2.pause", "aria2.unpause", "aria2.forceRemove"):
            return web.json_response({"jsonrpc": "2.0", "id": req_id, "result": "gid0001"})
        return web.json_response(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": 1, "message": "unknown method"}}
        )

    app = web.Application()
    app.router.add_post("/jsonrpc", handle_rpc)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    manager = Aria2Manager(
        download_dir=tmp_path,
        rpc_port=port,
        rpc_secret="topsecret",
        default_splits=8,
        rpc_url=f"http://127.0.0.1:{port}/jsonrpc",
    )

    try:
        ver = await manager.get_version()
        assert ver["version"] == "1.37.0"

        gid = await manager.add_uri(
            ["http://192.168.1.50:53318/files/tx1/0"],
            out="movie.mp4",
            splits=12,
            headers={"X-Aria-Token": "abcd"},
        )
        assert gid == "gid0001"

        add_call = next(c for c in calls if c["method"] == "aria2.addUri")
        assert add_call["params"][0] == "token:topsecret"
        opts = add_call["params"][2]
        assert opts["split"] == "12"
        assert opts["max-connection-per-server"] == "12"
        assert opts["out"] == "movie.mp4"
        assert opts["header"] == ["X-Aria-Token: abcd"]

        tasks = await manager.list_all_tasks()
        assert len(tasks) == 1
        assert tasks[0].filename == "movie.mp4"
        assert tasks[0].progress == 50.0
        assert tasks[0].connections == 8

        assert await manager.pause("gid0001") == "gid0001"
        assert await manager.unpause("gid0001") == "gid0001"
        assert await manager.remove("gid0001") == "gid0001"

        with pytest.raises(Aria2Error):
            await manager.call("aria2.nonExistent")
    finally:
        await manager.stop()
        await runner.cleanup()

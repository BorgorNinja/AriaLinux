"""Textual TUI smoke test (skipped when textual is not installed)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("textual")

from textual.widgets import DataTable, Input  # noqa: E402

from arialinux.config import AppConfig  # noqa: E402
from arialinux.tui.app import AriaLinuxApp  # noqa: E402


@pytest.mark.asyncio
async def test_tui_mounts_and_shows_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Deterministic: never spawn a real aria2c from the smoke test.
    import arialinux.aria2_manager as aria2_manager_module

    monkeypatch.setattr(aria2_manager_module, "find_aria2_binary", lambda: None)
    config = AppConfig.create_default()
    config.download_dir = str(tmp_path / "dl")
    config.http_port = 0  # ephemeral
    config.discovery_port = 0  # ephemeral
    config.rpc_port = 16800  # aria2c absent in CI -> reported, not fatal

    app = AriaLinuxApp(config)
    async with app.run_test(size=(110, 35)) as pilot:
        await pilot.pause(1.2)
        assert app.query_one("#peers-table", DataTable) is not None
        assert app.query_one("#transfers-table", DataTable) is not None
        assert app.query_one("#url-input", Input) is not None
        # backend startup finished (or cleanly reported missing aria2c)
        assert app.backend.started is True

        # pressing 'd' focuses the URL box; typing + Enter with a bad URL
        # surfaces a notification instead of crashing.
        await pilot.press("d")
        await pilot.pause(0.2)
        app.query_one("#url-input", Input).value = "not-a-url"
        await pilot.press("enter")
        await pilot.pause(0.3)

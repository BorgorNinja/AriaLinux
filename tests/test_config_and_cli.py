"""Tests for XDG config, persisted pairing, and the terminal CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from arialinux.cli import main
from arialinux.config import AppConfig, PairedPeer
from arialinux.qr_pairing import parse_pairing_uri


def test_config_xdg_path_and_paired_peers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)

    cfg = AppConfig.load()
    expected = tmp_path / "xdg" / "arialinux" / "config.json"
    assert expected.is_file()
    assert cfg.download_dir.endswith("Downloads/AriaLinux") or cfg.download_dir.endswith(
        "/AriaLinux"
    )

    cfg.upsert_paired_peer(PairedPeer("192.168.1.9", 53318, "a" * 32, "Pixel"))
    cfg.upsert_paired_peer(PairedPeer("192.168.1.9", 53318, "b" * 32, "Pixel 2"))
    cfg.save()
    reloaded = AppConfig.load()
    peers = reloaded.paired_peer_list()
    assert len(peers) == 1  # upsert replaces same host:port
    assert peers[0].token == "b" * 32
    assert peers[0].name == "Pixel 2"

    assert reloaded.remove_paired_peer("192.168.1.9", 53318) is True
    assert reloaded.paired_peer_list() == []


def test_cli_help_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "arialinux" in out
    assert "download" in out and "push" in out

    assert main(["--version"]) == 0
    assert "AriaLinux" in capsys.readouterr().out


def test_cli_qr_pair_config_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    config_path = str(tmp_path / "xdg" / "arialinux" / "config.json")

    # qr --uri-only prints our own (parseable) pairing URI
    assert main(["--config", config_path, "qr", "--uri-only"]) == 0
    uri = capsys.readouterr().out.strip().splitlines()[-1]
    info = parse_pairing_uri(uri)
    assert info.port == 53318
    assert len(info.token) == 32

    # pair persists, paired lists it, unpair removes it
    peer_uri = "ariashare://pair?host=192.168.1.77&port=53318&token=" + "c" * 32 + "&name=TestWin&v=1"
    assert main(["--config", config_path, "pair", peer_uri, "--no-check"]) == 0
    assert main(["--config", config_path, "paired"]) == 0
    assert "192.168.1.77" in capsys.readouterr().out

    assert main(["--config", config_path, "unpair", "192.168.1.77"]) == 0
    data = json.loads(Path(config_path).read_text(encoding="utf-8"))
    assert data["paired_peers"] == []

    # invalid pairing URI is a usage error, not a crash
    assert main(["--config", config_path, "pair", "http://nope", "--no-check"]) == 2

    # config set + show
    assert main(["--config", config_path, "config", "set", "device_name=MyBox", "chunks=12"]) == 0
    capsys.readouterr()
    assert main(["--config", config_path, "config", "show"]) == 0
    shown = capsys.readouterr().out
    assert '"device_name": "MyBox"' in shown
    assert '"chunk_count": 12' in shown
    assert "…" in shown  # tokens masked by default

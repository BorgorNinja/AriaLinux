"""Tests that AriaLinux stays a Linux terminal utility: no GUI, no Windows."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

import arialinux
from arialinux.aria2_manager import find_aria2_binary

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE = REPO_ROOT / "arialinux"


def test_version_sync_between_init_and_pyproject() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, re.MULTILINE)
    assert match is not None
    assert match.group(1) == arialinux.__version__


def test_no_gui_or_windows_dependencies() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    for forbidden in ("pyqt", "pyside", "pillow", "ariawin.exe", ".exe"):
        assert forbidden not in pyproject_text

    for path in SOURCE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "PyQt" not in text and "QApplication" not in text, f"GUI import in {path}"
        assert "aria2c.exe" not in text, f"Windows binary reference in {path}"


def test_console_script_not_gui_script() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "[project.scripts]" in pyproject_text
    assert 'arialinux = "arialinux.main:main"' in pyproject_text
    assert "gui-scripts" not in pyproject_text


def test_find_aria2_binary_frozen_linux_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app_dir = tmp_path / "AriaLinux"
    internal_bin = app_dir / "_internal" / "bin"
    internal_bin.mkdir(parents=True)
    exe_path = app_dir / "arialinux"
    exe_path.write_bytes(b"")
    aria_bin = internal_bin / "aria2c"
    aria_bin.write_bytes(b"#!/bin/sh\n")
    aria_bin.chmod(0o755)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_path))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    assert find_aria2_binary() == str(aria_bin)

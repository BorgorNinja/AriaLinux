"""Shared transfer-row model, formatting helpers, and speed tracker.

Extracted from AriaWin's Qt widgets so the TUI, the CLI, and headless
``serve`` mode all render transfers identically. No GUI imports here.
"""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class TransferRow:
    task_id: str
    kind: str  # "aria2", "upload", "send", "receive"
    name: str
    status: str
    total_bytes: int
    done_bytes: int
    speed_bps: int
    connections: int

    @property
    def progress_pct(self) -> float:
        if self.total_bytes > 0:
            return max(0.0, min(100.0, self.done_bytes / self.total_bytes * 100.0))
        return 100.0 if self.status == "complete" else 0.0


def format_bytes(size: int) -> str:
    if size <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(size)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{size} B"


def format_eta(total_bytes: int, done_bytes: int, speed_bps: int) -> str:
    if speed_bps <= 0 or total_bytes <= 0 or done_bytes >= total_bytes:
        return "-"
    secs = max(0, int((total_bytes - done_bytes) / speed_bps))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs // 3600}h {(secs % 3600) // 60:02d}m"


def progress_bar(pct: float, width: int = 18) -> str:
    filled = int(round(max(0.0, min(100.0, pct)) / 100.0 * width))
    return "█" * filled + "░" * (width - filled)


ACTIVE_STATUSES = ("active", "waiting", "hashing", "sending", "uploading", "receiving")


def summarize_rows(rows: list[TransferRow]) -> str:
    active = [r for r in rows if r.status in ACTIVE_STATUSES]
    down = sum(r.speed_bps for r in active if r.kind in ("aria2", "receive"))
    up = sum(r.speed_bps for r in active if r.kind in ("upload", "send"))
    return f"Active: {len(active)}  |  Down: {format_bytes(down)}/s  |  Up: {format_bytes(up)}/s"


class SpeedTracker:
    """Computes rolling bytes/sec from cumulative byte counts."""

    def __init__(self) -> None:
        self._state: dict[str, tuple[float, float, int, int]] = {}

    def update(self, task_id: str, done_bytes: int) -> int:
        now = time.monotonic()
        entry = self._state.get(task_id)
        if entry is None:
            self._state[task_id] = (now, now, done_bytes, 0)
            return 0
        start_ts, last_ts, last_bytes, prev_bps = entry
        dt = now - last_ts
        if dt >= 0.25:
            delta = max(0, done_bytes - last_bytes)
            instant = int(delta / dt)
            bps = instant if prev_bps == 0 else int(0.6 * instant + 0.4 * prev_bps)
            self._state[task_id] = (start_ts, now, done_bytes, bps)
            return bps
        if prev_bps == 0 and done_bytes > 0 and (now - start_ts) >= 0.05:
            return int(done_bytes / (now - start_ts))
        return prev_bps

    def clear(self, task_id: str) -> None:
        self._state.pop(task_id, None)

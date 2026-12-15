"""AriaLinux terminal UI (Textual) - the GUI-free front end.

Layout: header, URL download bar, LAN peers (left), transfers (right),
status line, footer with key bindings. Every action is also available as
a CLI subcommand (``arialinux download|send|push|pair|...``).
"""

from __future__ import annotations

from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    Select,
    Static,
    Switch,
    TextArea,
)

from arialinux import __version__
from arialinux.backend import AsyncBackend
from arialinux.config import AppConfig, PairedPeer
from arialinux.discovery import DiscoveredPeer
from arialinux.qr_pairing import build_pairing_uri, get_local_lan_ip, parse_pairing_uri, render_qr_terminal
from arialinux.transfers import TransferRow, format_bytes, format_eta, progress_bar, summarize_rows


# --------------------------------------------------------------------------- #
# Modals
# --------------------------------------------------------------------------- #


class PairModal(ModalScreen[str | None]):
    """Paste an ``ariashare://pair?...`` URI from another device."""

    DEFAULT_CSS = """
    PairModal { align: center middle; }
    PairModal Vertical { width: 72; height: auto; border: solid $accent; padding: 1 2; background: $surface; }
    PairModal Label { margin-bottom: 1; }
    PairModal #pair-buttons { height: auto; margin-top: 1; }
    """

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Pair via URI - paste the ariashare:// URI from the other device:")
            yield Input(placeholder="ariashare://pair?host=...&port=53318&token=...&name=...&v=1", id="pair-uri")
            with Horizontal(id="pair-buttons"):
                yield Button("Pair", variant="primary", id="pair-do")
                yield Button("Cancel", id="pair-cancel")

    def on_mount(self) -> None:
        self.query_one("#pair-uri", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "pair-do":
            self.dismiss(self.query_one("#pair-uri", Input).value.strip() or None)
        else:
            self.dismiss(None)


class QrModal(ModalScreen[None]):
    """Show this device's pairing QR / URI."""

    DEFAULT_CSS = """
    QrModal { align: center middle; }
    QrModal VerticalScroll { width: 90; height: 90%; border: solid $accent; padding: 1 2; background: $surface; }
    """

    def __init__(self, uri: str) -> None:
        super().__init__()
        self._uri = uri

    def compose(self) -> ComposeResult:
        qr = render_qr_terminal(self._uri)
        body = (qr + "\n\n") if qr else "(install `qrcode` for a terminal QR - paste the URI below instead)\n\n"
        body += "Scan with AriaWin/AriaDroid, or paste this URI into a peer:\n\n" + self._uri
        with VerticalScroll():
            yield Static(body)
            yield Button("Close", variant="primary", id="qr-close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def on_key(self, event) -> None:  # type: ignore[no-untyped-def]
        if event.key == "escape":
            self.dismiss(None)


class FilesModal(ModalScreen[list[str] | None]):
    """Enter file paths (one per line) to send/push."""

    DEFAULT_CSS = """
    FilesModal { align: center middle; }
    FilesModal Vertical { width: 76; height: 70%; border: solid $accent; padding: 1 2; background: $surface; }
    FilesModal TextArea { height: 1fr; margin: 1 0; }
    FilesModal #files-buttons { height: auto; }
    """

    def __init__(self, title: str) -> None:
        super().__init__()
        self._title = title

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"{self._title} - one file path per line (~ expands):")
            yield TextArea(id="files-paths")
            with Horizontal(id="files-buttons"):
                yield Button("OK", variant="primary", id="files-ok")
                yield Button("Cancel", id="files-cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "files-ok":
            text = self.query_one("#files-paths", TextArea).text
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            self.dismiss(lines or None)
        else:
            self.dismiss(None)


class SettingsModal(ModalScreen[dict | None]):
    """Edit device name / download dir / chunks / LAN offers / HTTP port."""

    DEFAULT_CSS = """
    SettingsModal { align: center middle; }
    SettingsModal Vertical { width: 64; height: auto; border: solid $accent; padding: 1 2; background: $surface; }
    SettingsModal Input { margin-bottom: 1; }
    SettingsModal #settings-buttons { height: auto; margin-top: 1; }
    """

    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self._config = config

    def compose(self) -> ComposeResult:
        cfg = self._config
        with Vertical():
            yield Label("Device name:")
            yield Input(value=cfg.device_name, id="set-name")
            yield Label("Download folder:")
            yield Input(value=cfg.download_dir, id="set-dir")
            yield Label("Default chunks (1-16):")
            yield Input(value=str(cfg.normalized_chunks()), id="set-chunks")
            yield Label("HTTP port (takes effect on restart):")
            yield Input(value=str(cfg.http_port), id="set-port")
            yield Label("Allow offers from discovered LAN peers without QR token:")
            yield Switch(value=cfg.allow_lan_offers, id="set-allow")
            with Horizontal(id="settings-buttons"):
                yield Button("Save", variant="primary", id="set-save")
                yield Button("Cancel", id="set-cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "set-save":
            self.dismiss(None)
            return
        try:
            chunks = max(1, min(16, int(self.query_one("#set-chunks", Input).value or "8")))
            port = int(self.query_one("#set-port", Input).value or "53318")
        except ValueError:
            self.app.notify("Chunks and port must be numbers", severity="error")
            return
        self.dismiss(
            {
                "device_name": self.query_one("#set-name", Input).value.strip(),
                "download_dir": self.query_one("#set-dir", Input).value.strip(),
                "chunk_count": chunks,
                "http_port": port,
                "allow_lan_offers": bool(self.query_one("#set-allow", Switch).value),
            }
        )


class HelpModal(ModalScreen[None]):
    DEFAULT_CSS = """
    HelpModal { align: center middle; }
    HelpModal VerticalScroll { width: 84; height: 80%; border: solid $accent; padding: 1 2; background: $surface; }
    """

    TEXT = """AriaLinux keys (Tab moves focus; printable keys work when a table is focused)

  d            Focus URL download box        Enter   Download URL / confirm
  p            Pair via URI                  q       Show my QR pairing URI
  s / Enter    Send offer to selected peer (peer pulls, IDM-style)
  u            Push-upload to selected peer (parallel chunks, paired only)
  F2 or ,      Settings
  space        Pause / resume selected aria2 transfer
  x            Remove / cancel selected transfer
  c            Clear completed transfers
  r            Refresh now
  ?            This help
  Ctrl+C       Quit

CLI equivalents: arialinux download|peers|send|push|pair|qr|tasks|serve ..."""

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(self.TEXT)
            yield Button("Close", variant="primary", id="help-close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)

    def on_key(self, event) -> None:  # type: ignore[no-untyped-def]
        if event.key == "escape":
            self.dismiss(None)


# --------------------------------------------------------------------------- #
# Main app
# --------------------------------------------------------------------------- #


class AriaLinuxApp(App):
    TITLE = "AriaLinux"
    SUB_TITLE = "LAN multi-chunk transfer & aria2 (terminal UI)"

    BINDINGS = [
        Binding("ctrl+c", "quit", "Quit", priority=True),
        Binding("d", "focus_url", "Download URL"),
        Binding("p", "pair", "Pair via URI"),
        Binding("q", "show_qr", "My QR / URI"),
        Binding("s", "send_offer", "Send"),
        Binding("u", "push_upload", "Push"),
        Binding("f2", "settings", "Settings"),
        Binding("comma", "settings", "Settings", show=False),
        Binding("space", "toggle_pause", "Pause/Resume"),
        Binding("x", "remove_selected", "Remove"),
        Binding("c", "clear_completed", "Clear done"),
        Binding("r", "refresh_now", "Refresh"),
        Binding("question_mark", "help", "Help"),
    ]

    DEFAULT_CSS = """
    Screen { layout: vertical; }
    #header { height: 1; padding: 0 1; background: $primary; color: $text; text-style: bold; }
    #urlbar { height: 3; padding: 0 1; }
    #urlbar Input { width: 1fr; }
    #urlbar Select { width: 14; }
    #main { height: 1fr; }
    #peers-box { width: 38; }
    #transfers-box { width: 1fr; }
    #peers-box, #transfers-box { border: solid $primary; padding: 0 1; }
    #summary { height: 1; }
    #status { height: 1; padding: 0 1; background: $boost; }
    .panel-buttons { height: 3; }
    ModalScreen Vertical { height: auto; }
    """

    def __init__(self, config: AppConfig | None = None) -> None:
        super().__init__()
        self.config = config or AppConfig.load()
        self._status_text = "Starting services..."
        self._peers: list[DiscoveredPeer] = []
        self._rows: list[TransferRow] = []
        self.backend = AsyncBackend(
            self.config,
            on_status=lambda msg: setattr(self, "_status_text", msg),
            on_error=lambda title, msg: self.notify(f"{title}: {msg}", severity="error"),
        )

    # -- layout ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static("AriaLinux - starting...", id="header")
        with Horizontal(id="urlbar"):
            yield Input(placeholder="Paste HTTP/HTTPS URL to download in parallel chunks...", id="url-input")
            yield Select(
                [(str(n), n) for n in range(1, 17)],
                value=self.config.normalized_chunks(),
                id="url-chunks",
            )
            yield Button("Download", variant="primary", id="btn-download")
        with Horizontal(id="main"):
            with Vertical(id="peers-box"):
                yield Label("LAN Peers (auto-discovery, UDP 53319)")
                yield DataTable(id="peers-table", cursor_type="row")
                with Horizontal(classes="panel-buttons"):
                    yield Button("Send", id="btn-send")
                    yield Button("Push", id="btn-push")
                    yield Button("Pair", id="btn-pair")
                    yield Button("QR", id="btn-qr")
            with Vertical(id="transfers-box"):
                yield Static("Active: 0  |  Down: 0 B/s  |  Up: 0 B/s", id="summary")
                yield DataTable(id="transfers-table", cursor_type="row")
                with Horizontal(classes="panel-buttons"):
                    yield Button("Pause/Resume", id="btn-pause")
                    yield Button("Remove", id="btn-remove")
                    yield Button("Clear done", id="btn-clear")
                    yield Button("Settings (F2)", id="btn-settings")
        yield Static("Starting services...", id="status")
        yield Footer()

    def on_mount(self) -> None:
        peers = self.query_one("#peers-table", DataTable)
        peers.add_columns("Peer", "Platform", "Address")
        transfers = self.query_one("#transfers-table", DataTable)
        transfers.add_columns("File", "Type", "Status", "Progress", "Speed", "ETA", "Chunks")
        self.run_worker(self._startup(), exclusive=True)
        self.set_interval(0.5, self._refresh)

    async def on_unmount(self) -> None:
        await self.backend.stop()

    # -- backend lifecycle / refresh -------------------------------------------

    async def _startup(self) -> None:
        try:
            await self.backend.start()
        except Exception as exc:  # surfaced via notify + status
            self._status_text = f"Startup error: {exc}"
        self._update_header()
        await self._refresh()

    def _update_header(self) -> None:
        lan_ip = get_local_lan_ip()
        self.query_one("#header", Static).update(
            f"AriaLinux {__version__}  |  {self.config.device_name}  |  "
            f"{lan_ip}:{self.backend.http_server.port}  |  "
            f"{'aria2c active' if self.backend.aria2_ready else 'aria2c NOT FOUND'}"
        )

    async def _refresh(self) -> None:
        if not self.backend.started:
            return
        self.query_one("#status", Static).update(self._status_text)
        self._render_peers(self.backend.discovery.get_peers())
        try:
            rows = await self.backend.refresh_transfers()
        except Exception:
            return
        self._render_rows(rows)

    def _render_peers(self, peers: list[DiscoveredPeer]) -> None:
        self._peers = list(peers)
        table = self.query_one("#peers-table", DataTable)
        cursor = table.cursor_row
        table.clear()
        for peer in self._peers:
            badge = "\u2713 " if peer.paired else ""
            table.add_row(f"{badge}{peer.name}", peer.platform, f"{peer.host}:{peer.port}")
        if self._peers and cursor is not None:
            table.move_cursor(row=min(cursor, len(self._peers) - 1))

    def _render_rows(self, rows: list[TransferRow]) -> None:
        self._rows = list(rows)
        self.query_one("#summary", Static).update(summarize_rows(self._rows))
        table = self.query_one("#transfers-table", DataTable)
        cursor = table.cursor_row
        table.clear()
        for row in self._rows:
            pct = row.progress_pct
            speed = f"{format_bytes(row.speed_bps)}/s" if row.speed_bps > 0 else "-"
            table.add_row(
                row.name,
                row.kind.upper(),
                row.status,
                f"{progress_bar(pct, 14)} {pct:.1f}%",
                speed,
                format_eta(row.total_bytes, row.done_bytes, row.speed_bps),
                str(row.connections),
                key=row.task_id,
            )
        if self._rows and cursor is not None:
            table.move_cursor(row=min(cursor, len(self._rows) - 1))

    # -- selection helpers -------------------------------------------------------

    def _selected_peer(self) -> DiscoveredPeer | None:
        table = self.query_one("#peers-table", DataTable)
        idx = table.cursor_row
        if idx is None or idx < 0 or idx >= len(self._peers):
            return None
        return self._peers[idx]

    def _selected_row(self) -> TransferRow | None:
        table = self.query_one("#transfers-table", DataTable)
        idx = table.cursor_row
        if idx is None or idx < 0 or idx >= len(self._rows):
            return None
        return self._rows[idx]

    # -- actions -----------------------------------------------------------------

    def action_focus_url(self) -> None:
        self.query_one("#url-input", Input).focus()

    def action_refresh_now(self) -> None:
        self.run_worker(self._refresh(), exclusive=True)

    def action_help(self) -> None:
        self.push_screen(HelpModal())

    def action_pair(self) -> None:
        async def _pair(uri: str | None) -> None:
            if not uri:
                return
            try:
                info = parse_pairing_uri(uri)
            except ValueError as exc:
                self.notify(f"Invalid pairing URI: {exc}", severity="error")
                return
            self.backend.pair_with(PairedPeer(info.host, info.port, info.token, info.name), persist=True)
            self.notify(f"Paired with {info.name} ({info.host}:{info.port})")

        self.push_screen(PairModal(), _pair)

    def action_show_qr(self) -> None:
        uri = build_pairing_uri(
            host=get_local_lan_ip(),
            port=self.backend.http_server.port,
            token=self.config.pairing_token,
            name=self.config.device_name,
        )
        self.push_screen(QrModal(uri))

    def _ask_files(self, title: str, peer: DiscoveredPeer, mode: str) -> None:
        async def _done(lines: list[str] | None) -> None:
            if not lines:
                return
            paths = [Path(p).expanduser() for p in lines]
            missing = [str(p) for p in paths if not p.is_file()]
            if missing:
                self.notify(f"Not file(s): {', '.join(missing)}", severity="error")
                return
            try:
                if mode == "send":
                    await self.backend.send_offer_to_peer(peer, paths)
                else:
                    await self.backend.push_upload_to_peer(peer, paths)
                self.notify(f"{'Offer sent' if mode == 'send' else 'Push upload finished'}: {peer.name}")
            except Exception as exc:
                self.notify(f"Transfer failed: {exc}", severity="error")
            await self._refresh()

        self.push_screen(FilesModal(title), _done)

    def action_send_offer(self) -> None:
        peer = self._selected_peer()
        if peer is None:
            self.notify("Select a peer first", severity="warning")
            return
        self._ask_files(f"Send (IDM pull) to {peer.name}", peer, "send")

    def action_push_upload(self) -> None:
        peer = self._selected_peer()
        if peer is None:
            self.notify("Select a peer first", severity="warning")
            return
        self._ask_files(f"Push upload to {peer.name}", peer, "push")

    def action_settings(self) -> None:
        def _apply(values: dict | None) -> None:
            if not values:
                return
            for key, value in values.items():
                if value not in ("", None):
                    setattr(self.config, key, value)
            self.config.save()
            self.backend.apply_config()
            self._update_header()
            self.notify("Settings saved (note: HTTP port change applies on restart)")

        self.push_screen(SettingsModal(self.config), _apply)

    def action_toggle_pause(self) -> None:
        row = self._selected_row()
        if row is None or row.kind != "aria2":
            return

        async def _toggle() -> None:
            if row.status == "paused":
                await self.backend.resume_transfer(row.task_id)
            elif row.status in ("active", "waiting"):
                await self.backend.pause_transfer(row.task_id)
            await self._refresh()

        self.run_worker(_toggle(), exclusive=True)

    def action_remove_selected(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        self.run_worker(self._remove(row.task_id), exclusive=True)

    async def _remove(self, task_id: str) -> None:
        await self.backend.remove_transfer(task_id)
        await self._refresh()

    def action_clear_completed(self) -> None:
        async def _clear() -> None:
            await self.backend.clear_completed()
            await self._refresh()

        self.run_worker(_clear(), exclusive=True)

    # -- widget events --------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "btn-download":
            self._submit_url()
        elif button_id == "btn-send":
            self.action_send_offer()
        elif button_id == "btn-push":
            self.action_push_upload()
        elif button_id == "btn-pair":
            self.action_pair()
        elif button_id == "btn-qr":
            self.action_show_qr()
        elif button_id == "btn-pause":
            self.action_toggle_pause()
        elif button_id == "btn-remove":
            self.action_remove_selected()
        elif button_id == "btn-clear":
            self.action_clear_completed()
        elif button_id == "btn-settings":
            self.action_settings()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "url-input":
            self._submit_url()

    def _submit_url(self) -> None:
        url_input = self.query_one("#url-input", Input)
        url = url_input.value.strip()
        if not url.startswith(("http://", "https://")):
            self.notify("Enter a valid http:// or https:// URL", severity="error")
            return
        chunks = int(self.query_one("#url-chunks", Select).value or self.config.normalized_chunks())
        url_input.value = ""

        async def _add() -> None:
            try:
                gid = await self.backend.add_url_download(url, chunks)
                self.notify(f"Added download {gid} ({chunks} chunks)")
            except Exception as exc:
                self.notify(f"Download failed: {exc}", severity="error")
            await self._refresh()

        self.run_worker(_add(), exclusive=True)


def run_tui(config: AppConfig) -> int:
    AriaLinuxApp(config).run()
    return 0

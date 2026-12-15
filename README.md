# AriaLinux

Linux **terminal** variant of [AriaWin](https://github.com/BorgorNinja/AriaWin): a
TUI/CLI utility (no GUI, no Qt) wrapping `aria2c` with IDM-style multi-chunk
parallel downloads, ShareIt-style LAN peer discovery, QR/URI pairing, and
chunked LAN file transfers. **Wire-compatible with AriaWin and AriaDroid.**

## Features

- **Terminal UI (Textual)** — peers, transfers, URL downloader, pairing QR,
  and settings, all keyboard-driven in any terminal (SSH-friendly). Press `?` in the TUI for keys.
- **Full CLI** — every TUI action is scriptable: `download`, `peers`, `send`,
  `push`, `pair`, `qr`, `tasks`, `pause`/`resume`/`remove`, `info`, `config`.
- **Headless daemon** — `arialinux serve` runs the HTTP/discovery/aria2
  services in the foreground (or under the bundled systemd user unit).
- **IDM-style multi-chunk downloads**: `aria2c` JSON-RPC 2.0 (`-x N -s N -k 1M`, 1–16 chunks).
- **HTTP/1.1 Range server (port 53318)**: `Accept-Ranges: bytes`, RFC 7233 `206`,
  guarded by `X-Aria-Token`; plus chunked-push endpoints
  `POST /api/v1/upload/init`, `PUT /api/v1/upload/<id>/chunk/<index>`,
  `POST /api/v1/upload/<id>/complete`.
- **LAN discovery (UDP 53319)**: beacons protocol-identical to AriaWin/AriaDroid
  except `"platform": "linux"`; 10 s peer TTL.
- **Pairing** — `ariashare://pair?host=<ip>&port=53318&token=<32hex>&name=<device>&v=1`
  printed as a terminal QR (`arialinux qr`) or pasted in the TUI (`p`). Pairs persist in config.
- **XDG config** at `$XDG_CONFIG_HOME/arialinux/config.json` (default `~/.config/arialinux/config.json`, override with `--config` / `ARIALINUX_CONFIG`). Downloads go to `~/Downloads/AriaLinux`.

## Requirements

- Python ≥ 3.11 and `aria2c` on PATH:

```bash
sudo apt install aria2        # Debian/Ubuntu
sudo dnf install aria2        # Fedora
sudo pacman -S aria2          # Arch / CachyOS
nix-shell -p aria2            # NixOS
```

## Setup

```bash
git clone https://github.com/BorgorNinja/AriaLinux.git
cd AriaLinux
python3 -m venv .venv && source .venv/bin/activate
pip install .
arialinux            # TUI
# or: pipx install .  /  arialinux serve  /  arialinux download <url>
```

Optional systemd user service (headless on login):

```bash
mkdir -p ~/.config/systemd/user
cp packaging/arialinux.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now arialinux
```

## Usage

```bash
arialinux                       # TUI (default when attached to a TTY)
arialinux serve                 # headless daemon
arialinux download https://example.com/big.iso -n 16
arialinux peers                 # discovered + paired peers (--json supported)
arialinux send --to 192.168.1.50:53318 ./movie.mkv   # offer; peer pulls multi-chunk
arialinux push --to 192.168.1.50:53318 --token <32hex> ./movie.mkv
arialinux pair 'ariashare://pair?host=...&port=53318&token=...&name=...&v=1'
arialinux qr                    # this device's pairing QR + URI
arialinux tasks                 # aria2 transfer list (shares the TUI's aria2c if running)
arialinux config set chunks=16 device_name=MyBox
arialinux info                  # device/IP/ports/aria2c status
```

CLI `download`/`tasks`/etc. reuse an already-running aria2c daemon on the
configured RPC port (same secret), so they compose with an open TUI or
`serve` instead of fighting over the port.

## TUI keys

`Tab` focus · `d` URL box · `p` pair · `q` my QR · `s` send · `u` push ·
`F2` settings · `space` pause/resume · `x` remove · `c` clear completed ·
`r` refresh · `?` help · `Ctrl+C` quit. (Printable keys act when a table is focused.)

## Tests

```bash
pytest
```

## Differences from AriaWin

|  | AriaWin | AriaLinux |
|---|---|---|
| UI | PyQt6 desktop GUI | Textual TUI + argparse CLI, zero GUI deps |
| Platform string | `"windows"` | `"linux"` |
| aria2c | bundled `aria2c.exe` via PowerShell script | system `aria2c` from PATH/`./bin/aria2c` |
| Config | `~/.ariawin/config.json` | `$XDG_CONFIG_HOME/arialinux/config.json` |
| Downloads | `~/Downloads/AriaWin` | `~/Downloads/AriaLinux` |
| Install | Inno Setup `.exe` | `pip`/`pipx` + optional systemd user unit |
| Protocol/ports | 53318 HTTP · 53319 UDP · `ariashare://` v1 | identical |

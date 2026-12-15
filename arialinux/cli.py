"""Command-line interface for AriaLinux.

Subcommands (run ``arialinux --help`` for the full list)::

    arialinux                     # TUI (interactive terminal UI)
    arialinux serve               # headless daemon (same services, no TUI)
    arialinux download <url>      # aria2 multi-chunk download, waits + progress
    arialinux peers               # list discovered + paired LAN peers
    arialinux send --to H:P f...  # offer files; peer pulls multi-chunk (server held open)
    arialinux push --to H:P f...  # parallel chunked push upload (needs paired token)
    arialinux pair <ariashare://...>
    arialinux qr                  # show pairing QR / URI for this device
    arialinux tasks|pause|resume|remove
    arialinux info|config

Everything here is plain terminal I/O: no GUI toolkit is imported unless
the TUI subcommand runs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal as signal_module
import sys
from dataclasses import asdict
from pathlib import Path

from arialinux import DEFAULT_HTTP_PORT, __version__
from arialinux.aria2_manager import Aria2Manager, aria2_install_hint, find_aria2_binary
from arialinux.backend import AsyncBackend
from arialinux.chunk_uploader import ChunkUploader
from arialinux.config import AppConfig, PairedPeer, default_config_path
from arialinux.discovery import LanDiscoveryService
from arialinux.http_server import AriaHttpServer
from arialinux.qr_pairing import build_pairing_uri, get_local_lan_ip, parse_pairing_uri, render_qr_terminal
from arialinux.transfers import format_bytes, progress_bar


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _load_config(path: str | None) -> AppConfig:
    return AppConfig.load(Path(path).expanduser()) if path else AppConfig.load()


def _parse_target(target: str, default_port: int = DEFAULT_HTTP_PORT) -> tuple[str, int]:
    target = target.strip()
    if target.startswith("[") and "]:" in target:  # [ipv6]:port
        host, _, port = target.rpartition("]:")
        return host.strip("[]"), int(port)
    if ":" in target:
        host, _, port = target.rpartition(":")
        try:
            return host, int(port)
        except ValueError:
            pass
    return target, default_port


def _resolve_peer(config: AppConfig, target: str, token: str | None, name: str | None) -> PairedPeer:
    host, port = _parse_target(target)
    found_name = name or ""
    found_token = token or ""
    for peer in config.paired_peer_list():
        if (peer.host == host and peer.port == port) or peer.name == target or peer.host == target:
            host, port = peer.host, peer.port
            found_token = found_token or peer.token
            found_name = found_name or peer.name
            break
    return PairedPeer(host=host, port=port, token=found_token, name=found_name or host)


def _masked_config(config: AppConfig, show_secrets: bool = False) -> dict:
    data = asdict(config)
    if not show_secrets:
        for key in ("pairing_token", "rpc_secret"):
            value = data.get(key) or ""
            data[key] = (value[:4] + "…") if value else ""
        for peer in data.get("paired_peers") or []:
            token = peer.get("token") or ""
            peer["token"] = (token[:4] + "…") if token else ""
    return data


async def _connect_aria2(config: AppConfig, *, download_dir: str | None = None) -> Aria2Manager:
    manager = Aria2Manager(
        download_dir=Path(download_dir or config.download_dir),
        rpc_port=config.rpc_port,
        rpc_secret=config.rpc_secret,
        default_splits=config.normalized_chunks(),
    )
    if not await manager.start():
        raise RuntimeError(aria2_install_hint())
    return manager


# --------------------------------------------------------------------------- #
# subcommands
# --------------------------------------------------------------------------- #


def _run_tui(config: AppConfig) -> int:
    from arialinux.tui.app import run_tui  # lazy: textual only needed here

    return run_tui(config)


async def _serve(config: AppConfig, timeout: float | None) -> int:
    def _status(msg: str) -> None:
        print(f"[arialinux] {msg}", flush=True)

    backend = AsyncBackend(config, on_status=_status, on_error=lambda t, m: _status(f"{t}: {m}"))
    await backend.start()
    print(
        f"AriaLinux {__version__} serving '{config.device_name}' on "
        f"{get_local_lan_ip()}:{backend.http_server.port} (Ctrl+C to stop)",
        flush=True,
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = []
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal_module, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
                signals.append(sig)
            except (NotImplementedError, RuntimeError):
                pass
    try:
        if timeout:
            await asyncio.wait_for(stop_event.wait(), timeout=timeout)
        else:
            await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError, TimeoutError):
        pass
    finally:
        for sig in signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        await backend.stop()
    return 0


async def _download(config: AppConfig, url: str, chunks: int, dest_dir: str | None, wait: bool, timeout: float | None) -> int:
    if not url.startswith(("http://", "https://")):
        print("error: URL must start with http:// or https://", file=sys.stderr)
        return 2
    manager = await _connect_aria2(config, download_dir=dest_dir)
    try:
        gid = await manager.add_uri([url], dir_path=dest_dir or config.download_dir, splits=chunks)
        print(f"Added {gid} ({chunks} chunks) -> {dest_dir or config.download_dir}")
        if not wait:
            return 0
        elapsed = 0.0
        while True:
            task = next((t for t in await manager.list_all_tasks() if t.gid == gid), None)
            if task is None:
                print("\nerror: download disappeared from aria2", file=sys.stderr)
                return 1
            pct = task.progress
            print(
                f"\r{task.filename[:40]:<40} {progress_bar(pct)} {pct:5.1f}% "
                f"{format_bytes(task.completed_length)}/{format_bytes(task.total_length)} "
                f"{format_bytes(task.download_speed)}/s  ",
                end="",
                flush=True,
            )
            if task.status == "complete":
                print(f"\nDone: {task.filename}")
                return 0
            if task.status == "error":
                print(f"\nerror: {task.error_message or 'download failed'}", file=sys.stderr)
                return 1
            if timeout and elapsed >= timeout:
                print("\nerror: timed out waiting for download", file=sys.stderr)
                return 1
            await asyncio.sleep(0.5)
            elapsed += 0.5
    finally:
        await manager.stop()


async def _peers(config: AppConfig, wait_seconds: float, as_json: bool) -> int:
    service = LanDiscoveryService(
        device_id=config.device_id,
        device_name=config.device_name,
        http_port=config.http_port,
        discovery_port=config.discovery_port,
        platform="linux",
    )
    for peer in config.paired_peer_list():
        service.register_paired_peer(peer.host, peer.port, peer.token, peer.name)
    try:
        await service.start()
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        peers = service.get_peers()
    finally:
        await service.stop()
    if as_json:
        print(json.dumps([asdict(p) for p in peers], indent=2))
    elif not peers:
        print("No peers found. (AriaWin/AriaDroid/AriaLinux devices on this LAN appear automatically.)")
    else:
        for p in peers:
            badge = "PAIRED " if p.paired else "       "
            print(f"{badge} {p.name:<24} {p.platform:<10} {p.host}:{p.port}")
    return 0


async def _tasks(config: AppConfig, as_json: bool) -> int:
    manager = await _connect_aria2(config)
    try:
        tasks = await manager.list_all_tasks()
    finally:
        await manager.stop()
    if as_json:
        print(json.dumps([asdict(t) for t in tasks], indent=2))
    elif not tasks:
        print("No transfers.")
    else:
        for t in tasks:
            print(
                f"{t.gid}  {t.status:<9} {progress_bar(t.progress, 12)} {t.progress:5.1f}% "
                f"{format_bytes(t.download_speed)}/s  {t.filename}"
            )
    return 0


async def _aria2_action(config: AppConfig, action: str, gid: str) -> int:
    manager = await _connect_aria2(config)
    try:
        if action == "pause":
            await manager.pause(gid)
        elif action == "resume":
            await manager.unpause(gid)
        else:
            await manager.remove(gid)
        print(f"{action} ok: {gid}")
        return 0
    finally:
        await manager.stop()


async def _send(config: AppConfig, target: str, token: str | None, hold: float | None, files: list[str]) -> int:
    paths = [Path(f).expanduser() for f in files]
    for p in paths:
        if not p.is_file():
            print(f"error: not a file: {p}", file=sys.stderr)
            return 2
    peer = _resolve_peer(config, target, token, None)

    def _serve_progress(tid, idx, name, sent, total, conns, done):
        print(f"\rserving {name}: {format_bytes(sent)}/{format_bytes(total)}", end="", flush=True)
        if done:
            print()

    server = AriaHttpServer(
        device_id=config.device_id,
        device_name=config.device_name,
        download_dir=Path(config.download_dir),
        token=config.pairing_token,
        port=config.http_port,
        require_offer_token=False,
        on_serve_progress=_serve_progress,
    )
    port = await server.start()
    try:
        staged = await server.stage_files_async(paths)
        manifest = {
            "transfer_id": staged.transfer_id,
            "sender_id": config.device_id,
            "sender_name": config.device_name,
            "sender_host": get_local_lan_ip(),
            "sender_port": port,
            "download_token": config.pairing_token,
            "files": [
                {"index": f.index, "name": f.name, "size": f.size, "sha256": f.sha256} for f in staged.files
            ],
        }
        import aiohttp

        headers = {"X-Aria-Token": peer.token} if peer.token else {}
        url = f"http://{peer.host}:{peer.port}/api/v1/offer"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post(url, json=manifest, headers=headers) as resp:
                if resp.status >= 400:
                    print(f"error: peer rejected offer ({resp.status}): {await resp.text()}", file=sys.stderr)
                    return 1
        print(f"Offer accepted by {peer.host}:{peer.port} for {len(paths)} file(s).")
        if hold is None:
            print("Holding file server open so the peer can pull... Ctrl+C to stop.")
            try:
                await asyncio.Event().wait()
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
        elif hold > 0:
            print(f"Holding file server open for {hold:g}s...")
            await asyncio.sleep(hold)
        return 0
    finally:
        await server.stop()


async def _push(config: AppConfig, target: str, token: str | None, files: list[str]) -> int:
    paths = [Path(f).expanduser() for f in files]
    for p in paths:
        if not p.is_file():
            print(f"error: not a file: {p}", file=sys.stderr)
            return 2
    peer = _resolve_peer(config, target, token, None)
    if not peer.token:
        print("error: push needs a pairing token: `arialinux pair <uri>` first, or pass --token", file=sys.stderr)
        return 2
    uploader = ChunkUploader(parallel_chunks=config.normalized_chunks())
    base_url = f"http://{peer.host}:{peer.port}"
    for path in paths:
        state = {"last": ""}

        def _progress(sent, total, workers, _p=path, _s=state):
            line = f"\r{_p.name[:32]:<32} {format_bytes(sent)}/{format_bytes(total)} ({workers} chunks)  "
            if line != _s["last"]:
                _s["last"] = line
                print(line, end="", flush=True)

        result = await uploader.upload_file(
            path, base_url=base_url, token=peer.token, parallel_chunks=config.normalized_chunks(), on_progress=_progress
        )
        print(f"\nPushed {path.name} -> {peer.name or peer.host} ({result.get('filename')})")
    return 0


async def _pair_check(peer: PairedPeer) -> None:
    import aiohttp

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as session:
            async with session.get(f"http://{peer.host}:{peer.port}/api/v1/info") as resp:
                info = await resp.json()
                print(f"Peer info: {info.get('name')} ({info.get('platform')}) v{info.get('v')}")
    except Exception as exc:
        print(f"(could not reach peer to verify: {exc})")


def _info(config: AppConfig, as_json: bool, show_secrets: bool) -> int:
    data = {
        "name": "AriaLinux",
        "version": __version__,
        "device_name": config.device_name,
        "device_id": config.device_id,
        "lan_ip": get_local_lan_ip(),
        "http_port": config.http_port,
        "discovery_port": config.discovery_port,
        "rpc_port": config.rpc_port,
        "chunk_count": config.normalized_chunks(),
        "download_dir": config.download_dir,
        "allow_lan_offers": config.allow_lan_offers,
        "config_path": str(default_config_path()),
        "aria2c": find_aria2_binary(),
        "paired_peers": len(config.paired_peers),
    }
    if as_json:
        payload = {**data, **(dict(_masked_config(config, show_secrets)) if show_secrets else {})}
        print(json.dumps(payload if show_secrets else data, indent=2))
    else:
        aria2c = data["aria2c"] or "NOT FOUND (see `arialinux info` hints)"
        print(f"AriaLinux {__version__}")
        print(f"  device:   {config.device_name} ({config.device_id})")
        print(f"  address:  {get_local_lan_ip()}:{config.http_port}  (discovery UDP {config.discovery_port})")
        print(f"  downloads:{config.download_dir}")
        print(f"  chunks:   {config.normalized_chunks()}  allow_lan_offers={config.allow_lan_offers}")
        print(f"  config:   {default_config_path()}")
        print(f"  aria2c:   {aria2c}")
        print(f"  paired:   {len(config.paired_peers)} peer(s)")
        if not data["aria2c"]:
            print(aria2_install_hint())
    return 0


def _config_set(config: AppConfig, pairs: list[str]) -> int:
    setters = {
        "device_name": lambda v: setattr(config, "device_name", v),
        "download_dir": lambda v: setattr(config, "download_dir", str(Path(v).expanduser())),
        "http_port": lambda v: setattr(config, "http_port", int(v)),
        "discovery_port": lambda v: setattr(config, "discovery_port", int(v)),
        "rpc_port": lambda v: setattr(config, "rpc_port", int(v)),
        "chunk_count": lambda v: setattr(config, "chunk_count", max(1, min(16, int(v)))),
        "chunks": lambda v: setattr(config, "chunk_count", max(1, min(16, int(v)))),
        "allow_lan_offers": lambda v: setattr(config, "allow_lan_offers", v.lower() in ("1", "true", "yes", "on")),
    }
    for pair in pairs:
        if "=" not in pair:
            print(f"error: expected KEY=VALUE, got {pair!r}", file=sys.stderr)
            return 2
        key, value = pair.split("=", 1)
        setter = setters.get(key.strip())
        if setter is None:
            print(f"error: unknown config key {key!r} (known: {', '.join(sorted(setters))})", file=sys.stderr)
            return 2
        try:
            setter(value.strip())
        except ValueError as exc:
            print(f"error: bad value for {key}: {exc}", file=sys.stderr)
            return 2
    config.save()
    print(f"saved {default_config_path()}")
    return 0


# --------------------------------------------------------------------------- #
# parser / entry point
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arialinux",
        description="AriaLinux - terminal (TUI/CLI) multi-chunk downloader & LAN file transfer (AriaWin-compatible).",
    )
    parser.add_argument("--config", help="Config file path (default: $XDG_CONFIG_HOME/arialinux/config.json)")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("tui", help="Launch the interactive terminal UI (default when attached to a TTY)")

    p = sub.add_parser("serve", help="Run headless: HTTP/discovery/aria2 services in the foreground")
    p.add_argument("--timeout", type=float, help="Exit after N seconds (default: run until Ctrl+C)")

    p = sub.add_parser("download", help="Download a URL with aria2 multi-chunk and show progress")
    p.add_argument("url")
    p.add_argument("-n", "--chunks", type=int, default=None, help="Parallel chunks 1-16 (default from config)")
    p.add_argument("--dir", help="Download directory (default from config)")
    p.add_argument("--no-wait", action="store_true", help="Queue and exit without waiting for completion")
    p.add_argument("--timeout", type=float, help="Give up waiting after N seconds")

    p = sub.add_parser("peers", help="List discovered + paired LAN peers")
    p.add_argument("--wait", type=float, default=5.0, help="Discovery listen window in seconds (default 5)")
    p.add_argument("--json", action="store_true")

    sub.add_parser("tasks", help="List aria2 transfers").add_argument("--json", action="store_true")
    for verb in ("pause", "resume", "remove"):
        sub.add_parser(verb, help=f"{verb.capitalize()} an aria2 transfer by GID").add_argument("gid")

    p = sub.add_parser("send", help="Offer files to a peer (peer pulls multi-chunk via aria2)")
    p.add_argument("--to", required=True, help="Peer host[:port] or paired peer name")
    p.add_argument("--token", help="Peer pairing token (default: persisted paired peer)")
    p.add_argument("--hold", type=float, default=None, help="Keep serving after offer for N seconds (default: until Ctrl+C; 0 = exit immediately)")
    p.add_argument("files", nargs="+")

    p = sub.add_parser("push", help="Push-upload files in parallel chunks (paired peer required)")
    p.add_argument("--to", required=True, help="Peer host[:port] or paired peer name")
    p.add_argument("--token", help="Peer pairing token (default: persisted paired peer)")
    p.add_argument("files", nargs="+")

    p = sub.add_parser("pair", help="Pair with a peer from an ariashare:// URI (persisted in config)")
    p.add_argument("uri")
    p.add_argument("--no-check", action="store_true", help="Skip reachability check against the peer")

    sub.add_parser("paired", help="List persisted paired peers").add_argument("--json", action="store_true")
    p = sub.add_parser("unpair", help="Remove a persisted paired peer")
    p.add_argument("target", help="host[:port] or peer name")

    p = sub.add_parser("qr", help="Show this device's pairing QR (terminal) and URI")
    p.add_argument("--uri-only", action="store_true")

    p = sub.add_parser("info", help="Show device/config/aria2 status")
    p.add_argument("--json", action="store_true")
    p.add_argument("--show-secrets", action="store_true")

    p = sub.add_parser("config", help="Show or edit config")
    p.add_argument("action", choices=["show", "set"])
    p.add_argument("pairs", nargs="*", help="KEY=VALUE pairs for `set`")
    p.add_argument("--show-secrets", action="store_true", help="Reveal tokens in `show`")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"AriaLinux {__version__}")
        return 0

    config = _load_config(getattr(args, "config", None))
    command = args.command or ("tui" if sys.stdin.isatty() and sys.stdout.isatty() else "serve")

    try:
        if command == "tui":
            return _run_tui(config)
        if command == "serve":
            return asyncio.run(_serve(config, args.timeout))
        if command == "download":
            chunks = args.chunks or config.normalized_chunks()
            return asyncio.run(_download(config, args.url, chunks, args.dir, not args.no_wait, args.timeout))
        if command == "peers":
            return asyncio.run(_peers(config, args.wait, args.json))
        if command == "tasks":
            return asyncio.run(_tasks(config, args.json))
        if command in ("pause", "resume", "remove"):
            return asyncio.run(_aria2_action(config, command, args.gid))
        if command == "send":
            return asyncio.run(_send(config, args.to, args.token, args.hold, args.files))
        if command == "push":
            return asyncio.run(_push(config, args.to, args.token, args.files))
        if command == "pair":
            try:
                info = parse_pairing_uri(args.uri)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            peer = PairedPeer(host=info.host, port=info.port, token=info.token, name=info.name)
            config.upsert_paired_peer(peer)
            config.save()
            print(f"Paired with {peer.name} ({peer.host}:{peer.port}) -> saved to {default_config_path()}")
            if not args.no_check:
                asyncio.run(_pair_check(peer))
            return 0
        if command == "paired":
            peers = config.paired_peer_list()
            if args.json:
                print(json.dumps([asdict(p) for p in peers], indent=2))
            elif not peers:
                print("No paired peers. Pair one with: arialinux pair 'ariashare://pair?...'")
            else:
                for p in peers:
                    print(f"{p.name:<24} {p.host}:{p.port}")
            return 0
        if command == "unpair":
            host, port = _parse_target(args.target)
            by_name = next((p for p in config.paired_peer_list() if p.name == args.target), None)
            removed = config.remove_paired_peer(by_name.host if by_name else host, by_name.port if by_name else port)
            if not removed:
                print(f"error: no paired peer matching {args.target!r}", file=sys.stderr)
                return 1
            config.save()
            print(f"Unpaired {args.target}")
            return 0
        if command == "qr":
            uri = build_pairing_uri(
                host=get_local_lan_ip(),
                port=config.http_port,
                token=config.pairing_token,
                name=config.device_name,
            )
            if not args.uri_only:
                rendered = render_qr_terminal(uri)
                if rendered:
                    print(rendered)
            print(uri)
            return 0
        if command == "info":
            return _info(config, args.json, args.show_secrets)
        if command == "config":
            if args.action == "show":
                print(json.dumps(_masked_config(config, args.show_secrets), indent=2, ensure_ascii=False))
                return 0
            if not args.pairs:
                print("usage: arialinux config set KEY=VALUE [KEY=VALUE...]", file=sys.stderr)
                return 2
            return _config_set(config, args.pairs)
    except KeyboardInterrupt:
        return 130
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

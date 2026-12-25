"""Command line: `avilys start`, `avilys list`, `avilys remove`."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

import libtorrent as lt

from . import __version__, config, display, inbox
from .engine import Config, Engine, forget, saved_complete, saved_torrents
from .lock import StateLock


def default_state_dir() -> Path:
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "avilys"
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "avilys"


def kib(value: str) -> int:
    return int(float(value) * 1024)


def proxy(value: str) -> dict:
    """'socks5://[user:password@]host:port', 'http://…' or 'none' -> Config fields."""
    from urllib.parse import unquote, urlsplit

    if value == "none":
        return {"proxy_type": "none", "proxy_host": ""}
    u = urlsplit(value)
    try:
        port = u.port
    except ValueError:
        port = None
    if u.scheme not in ("socks5", "http") or not u.hostname or port is None:
        raise argparse.ArgumentTypeError("expected socks5://host:port, http://host:port or none")
    return {"proxy_type": u.scheme, "proxy_host": u.hostname, "proxy_port": port,
            "proxy_user": unquote(u.username or ""), "proxy_password": unquote(u.password or "")}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="avilys", description="Avilys: a small BitTorrent client on libtorrent.")
    p.add_argument("--version", action="version", version=f"avilys {__version__} (libtorrent {lt.__version__})")
    p.add_argument("--state-dir", type=Path, default=default_state_dir(),
                   help="where resume data lives (default: %(default)s)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("start", help="add torrents/magnets (optional) and run until Ctrl+C")
    s.add_argument("sources", nargs="*", help="magnet links or .torrent files")
    s.add_argument("-d", "--save-path", type=Path, help=f"(default: {Path.home() / 'Downloads'})".replace("%", "%%"))
    s.add_argument("-p", "--port", type=int, default=6881, help="listen port, TCP and UDP (default: %(default)s)")
    s.add_argument("--encryption", choices=["prefer", "require", "disable"],
                   help="(default: the desktop app's setting)")
    for name, what in (("dht", "find peers without trackers"), ("utp", "µTP next to TCP"),
                       ("lsd", "local peer discovery"), ("port-mapping", "UPnP / NAT-PMP")):
        s.add_argument(f"--{name}", action=argparse.BooleanOptionalAction, default=None,
                       help=f"{what} (default: the desktop app's setting)")
    s.add_argument("--allow-local-network", action="store_true",
                   help="allow trackers, peers and web seeds on local addresses")
    s.add_argument("--reuse-existing", action="store_true",
                   help="use the selected folder directly; existing files may be overwritten")
    s.add_argument("--proxy", type=proxy, metavar="URL",
                   help="socks5://[user:password@]host:port, http://… or none "
                        "(default: the desktop app's proxy setting)")
    s.add_argument("--on-finish", metavar="COMMAND",
                   help="run when a download finishes; %%N name, %%F file or folder, %%D its folder, "
                        "%%I info-hash, %%L label (default: the desktop app's setting)")
    s.add_argument("--max-down", type=kib, default=0, metavar="KIB/S")
    s.add_argument("--max-up", type=kib, default=0, metavar="KIB/S")
    s.add_argument("--seed-ratio", type=float, metavar="R",
                   help="stop seeding a torrent once its ratio reaches R (0 = never seed)")
    s.add_argument("--exit-when-done", action="store_true",
                   help="quit once everything is downloaded (and has hit --seed-ratio, if set)")
    s.add_argument("--interval", type=float, default=1.0, help="screen refresh, seconds")

    sub.add_parser("gui", help="open the desktop window (needs: pip install 'avilys[gui]')")
    sub.add_parser("list", help="show saved torrents without starting the client")

    r = sub.add_parser("remove", help="forget a saved torrent (downloaded files are kept)")
    r.add_argument("info_hash", help="info-hash or a unique prefix of at least 6 characters")
    return p


GUI_MISSING = ("avilys: the desktop window needs PySide6 ({error}). Install it with\n"
               "  pip install 'avilys[gui]'   or, if Avilys came from pipx,\n"
               "  pipx inject avilys PySide6-Essentials maxminddb")


def gui_main() -> int:
    """The avilys-gui command: the window, or a clear message without Qt."""
    try:
        from .gui.app import main as window
    except ImportError as e:
        print(GUI_MISSING.format(error=e), file=sys.stderr)
        return 2
    return window()


def cmd_list(state_dir: Path) -> int:
    saved = saved_torrents(state_dir)
    if not saved:
        print("no saved torrents")
    for key, atp in saved:
        name = atp.ti.name() if atp.ti else atp.name or "(metadata pending)"
        print(display.terminal_text(f"{key}  {name}  -> {atp.save_path}"))
    return 0


IN_USE = "avilys: Avilys is already running with {folder}"


def say(text: str) -> None:
    print(display.terminal_text(text), file=sys.stderr)


def cmd_remove(state_dir: Path, prefix: str) -> int:
    if len(prefix) < 6:
        print("give at least 6 characters of the info-hash", file=sys.stderr)
        return 2
    lock = StateLock(state_dir)
    ask = None if lock.acquire() else (lambda key: inbox.ask(state_dir, {"do": "remove", "key": key}))
    try:
        return _remove(state_dir, prefix, ask)
    except inbox.NoAnswer:
        if lock.acquire():  # it has just quit
            return _remove(state_dir, prefix, None)
        say(IN_USE.format(folder=state_dir) + ", and it didn't answer. Remove the torrent there, or quit it first.")
        return 1
    finally:
        lock.release()


def _remove(state_dir: Path, prefix: str, ask) -> int:
    """`ask`: has the Avilys that is running remove it; it would write the
    torrent's resume file again. None if there is none."""
    keys = [k for k, _ in saved_torrents(state_dir) if k.startswith(prefix.lower())]
    if len(keys) != 1:
        print(f"{len(keys)} torrents match {prefix!r}; need exactly one", file=sys.stderr)
        return 1
    if ask is None:
        forget(state_dir, keys[0])
    else:
        reply = ask(keys[0])
        if "error" in reply:
            say(f"avilys: {reply['error']}")
            return 1
    print(f"removed {keys[0]} (files left in place)")
    return 0


def all_done(engine: Engine, seed_ratio: float | None) -> bool:
    if engine.has_pending_file_choices() or engine.is_adding():
        return False
    sts = engine.statuses()
    if not sts:
        return False
    for st in sts:
        if not st.is_finished:
            return False
        if seed_ratio is not None and not (st.flags & lt.torrent_flags.paused):
            return False  # still seeding towards the ratio
    # Finishing can start a move, and the on-finish command runs after it. The
    # event that says so may have come in since the last pump().
    engine.pump()
    return not engine.is_moving()


PROXY_FIELDS = ("proxy_type", "proxy_host", "proxy_port", "proxy_user", "proxy_password", "proxy_peers")


SWITCHES = ("dht", "utp", "lsd", "port_mapping")


def _interrupt(*_):
    raise KeyboardInterrupt


# What `avilys start` can pass on to an Avilys that is already running. The other
# options belong to a whole session, and that one has its own.
PASSED_ON = ("command", "state_dir", "sources", "save_path", "reuse_existing", "exit_when_done", "interval")


def session_options(args) -> list[str]:
    """The options given that a running Avilys can't take over."""
    default = vars(build_parser().parse_args(["start"]))
    return [("--no-" if value is False else "--") + name.replace("_", "-")
            for name, value in vars(args).items() if name not in PASSED_ON and value != default[name]]


def cmd_start(args) -> int:
    lock = StateLock(args.state_dir)
    try:
        if not lock.acquire():
            in_use = IN_USE.format(folder=args.state_dir)
            if not args.sources:
                say(in_use + ". Quit it first, or use another --state-dir.")
                return 1
            options = session_options(args)
            if options:
                say(f"{in_use}, with its own settings, so it can't use {', '.join(options)}. "
                    "Leave that out, quit it first, or use another --state-dir.")
                return 1
            try:
                return hand_over(args)
            except inbox.NoAnswer:
                if not lock.acquire():
                    say(in_use + ", and it didn't answer. Quit it first, or use another --state-dir.")
                    return 1
                # It has just quit: start here. What it did take is saved, and resumes.
                args.sources = args.sources[args.handed_over:]
        return _start(args)
    finally:
        lock.release()


def hand_over(args) -> int:
    """Give the torrents to the Avilys that is running. Raises NoAnswer."""
    keys = []
    args.handed_over = 0
    for src in args.sources:
        source = src.strip()
        if not source.startswith("magnet:"):  # it runs in another folder
            source = str(Path(source).expanduser().resolve())
        reply = inbox.ask(args.state_dir, {
            "do": "add", "source": source, "reuse_existing": args.reuse_existing,
            "save_path": str(args.save_path.expanduser().resolve()) if args.save_path else None})
        if "error" in reply:
            say(f"avilys: {reply['error']}")
            return 2
        args.handed_over += 1
        keys.append(reply["key"])
        print(display.terminal_text(f"added to the running Avilys: {reply['name']}  -> {reply['folder']}"), flush=True)
    return wait_until_done(args.state_dir, keys, args.interval) if args.exit_when_done else 0


def wait_until_done(state_dir: Path, keys: list[str], interval: float) -> int:
    """For --exit-when-done: until the running Avilys has downloaded these."""
    try:
        for key in keys:
            while True:
                try:
                    reply = inbox.ask(state_dir, {"do": "state", "key": key})
                except inbox.NoAnswer:
                    if saved_complete(state_dir, key):
                        break  # it finished, and quit before we asked again
                    say("avilys: the running Avilys quit, or stopped answering, before the download finished")
                    return 1
                if reply.get("error") or reply.get("problem"):
                    say(f"avilys: {reply.get('error') or reply['problem']}")
                    return 1
                if reply["done"]:
                    break
                time.sleep(interval)
    except KeyboardInterrupt:
        say("\navilys: the download goes on in the running Avilys")
        return 130
    print("done")
    return 0


def _start(args) -> int:
    saved = config.load(args.state_dir)
    cfg = Config(
        state_dir=args.state_dir,
        save_path=(args.save_path or Path.home() / "Downloads").expanduser().resolve(),
        listen=f"0.0.0.0:{args.port},[::]:{args.port}",
        interface=saved.interface,
        allow_local_network=args.allow_local_network or saved.allow_local_network,
        blocklist=saved.blocklist,
        **(args.proxy or {k: getattr(saved, k) for k in PROXY_FIELDS}),
        on_finish=saved.on_finish if args.on_finish is None else args.on_finish,
        labels=saved.labels,
        **{k: getattr(saved, k) if getattr(args, k) is None else getattr(args, k) for k in SWITCHES},
        encryption=args.encryption or saved.encryption,
        anonymous=saved.anonymous,
        download_limit=args.max_down,
        upload_limit=args.max_up,
        seed_ratio=args.seed_ratio,
    )
    engine = Engine(cfg)
    resumed = engine.resume_all()
    if resumed:
        engine.log(f"resumed {resumed} torrent(s) from {cfg.state_dir}")
    for src in args.sources:
        try:
            engine.add(src, reuse_existing=args.reuse_existing)
        except (ValueError, RuntimeError, OSError) as e:
            print(display.terminal_text(f"avilys: {e}"), file=sys.stderr)
            return 2

    # Treat SIGTERM like Ctrl+C so resume data is always flushed.
    signal.signal(signal.SIGTERM, _interrupt)
    tty = sys.stdout.isatty()
    last_draw = last_save = 0.0
    try:
        while True:
            engine.pump(0.25)
            engine.serve_requests()
            now = time.monotonic()
            engine.enforce_seed_ratio()
            if now - last_save > 60:  # periodic checkpoint
                engine.save_all()
                last_save = now
            if now - last_draw >= args.interval:
                last_draw = now
                footer = "Ctrl+C to quit"
                if engine.has_pending_file_choices():
                    footer = "Open the desktop app to choose pending files. " + footer
                screen = display.render(engine.statuses(cached=True), engine.events, footer)
                if tty:
                    sys.stdout.write("\x1b[H\x1b[J" + screen + "\n")
                else:
                    sys.stdout.write(screen + "\n\n")
                sys.stdout.flush()
            if args.exit_when_done and all_done(engine, args.seed_ratio):
                break
    except KeyboardInterrupt:
        pass
    print("\nsaving state…", flush=True)
    if engine.is_moving():
        print("waiting for files that are being moved…", flush=True)
    engine.shutdown()
    print(display.render(engine.statuses(), []))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "list":
        return cmd_list(args.state_dir)
    if args.command == "remove":
        return cmd_remove(args.state_dir, args.info_hash)
    if args.command == "gui":
        try:
            from .gui.app import run
        except ImportError as e:
            print(GUI_MISSING.format(error=e), file=sys.stderr)
            return 2
        return run(args.state_dir)
    return cmd_start(args)


if __name__ == "__main__":
    sys.exit(main())

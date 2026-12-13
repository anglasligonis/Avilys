"""Settings saved between runs as JSON in the state dir (used by the GUI)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from .engine import ENCRYPTION, PROXIES, Config, listen_port, parse_time, write_atomically
from .i18n import LANGUAGES

FILE = "settings.json"
SAVED = ("save_path", "listen", "dht", "utp", "lsd", "port_mapping", "encryption",
         "download_limit", "upload_limit", "seed_ratio", "seed_hours", "active_downloads",
         "active_seeds", "watch_dir", "alt_download_limit", "alt_upload_limit", "alt_enabled",
         "alt_schedule", "alt_from", "alt_to", "interface", "allow_local_network", "blocklist", "incomplete_dir",
         "anonymous",
         "theme", "language", "close_to_tray", "confirm_add", "peer_countries", "prevent_sleep",
         "check_updates", "skipped_version", "proxy_type", "proxy_host", "proxy_port", "proxy_user",
         "proxy_password", "proxy_peers", "labels", "on_finish")
PATHS = ("watch_dir", "blocklist", "incomplete_dir")  # optional paths
THEMES = ("system", "light", "dark")
TIMES = ("alt_from", "alt_to")  # "HH:MM"
OPTIONAL_NUMBERS = ("seed_ratio", "seed_hours")  # None = no limit
OPTIONAL_TEXT = ("interface",)


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid(name: str, value, default) -> bool:
    """Does a saved value have the type the setting needs? A file edited by
    hand, or written by another version, must not stop Avilys from starting."""
    if name in PATHS:
        return value is None or (isinstance(value, str) and value != "")
    if name == "save_path":
        return isinstance(value, str) and value != ""
    if name == "labels":  # {"Movies": "/home/me/Movies", "Linux": ""}
        return isinstance(value, dict) and all(
            isinstance(k, str) and k.strip() and isinstance(v, str) for k, v in value.items())
    if name in TIMES:
        return parse_time(value) is not None
    if name in OPTIONAL_NUMBERS:
        return value is None or (_number(value) and value >= 0)
    if name in OPTIONAL_TEXT:
        return value is None or isinstance(value, str)
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    return True


def load(state_dir: Path) -> Config:
    cfg = Config(state_dir=state_dir, save_path=Path.home() / "Downloads")
    try:
        data = json.loads((state_dir / FILE).read_text())
    except (OSError, ValueError):
        return cfg
    if not isinstance(data, dict):
        return cfg
    # Each value that doesn't fit falls back to its default; the rest are kept.
    changes = {k: data[k] for k in SAVED if k in data and _valid(k, data[k], getattr(cfg, k))}
    if "save_path" in changes:
        changes["save_path"] = Path(changes["save_path"])
    for key in PATHS:
        if changes.get(key):
            changes[key] = Path(changes[key])
    if changes.get("encryption") not in ENCRYPTION:
        changes.pop("encryption", None)
    if changes.get("proxy_type") not in PROXIES:
        changes.pop("proxy_type", None)
    if not 1 <= changes.get("proxy_port", 1080) <= 65535:
        changes.pop("proxy_port", None)
    if changes.get("theme") not in THEMES:
        changes.pop("theme", None)
    if changes.get("language") not in ("system", *LANGUAGES):
        changes.pop("language", None)
    if not isinstance(changes.get("allow_local_network"), bool):
        changes.pop("allow_local_network", None)
    try:
        return dataclasses.replace(cfg, **changes)
    except TypeError:
        return cfg


def save(cfg: Config) -> None:
    data = {k: getattr(cfg, k) for k in SAVED}
    data["save_path"] = str(cfg.save_path)
    for key in PATHS:
        data[key] = str(getattr(cfg, key)) if getattr(cfg, key) else None
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    write_atomically(cfg.state_dir / FILE, json.dumps(data, indent=2).encode())


def port_of(listen: str) -> int:
    """'0.0.0.0:6881,[::]:6881' -> 6881"""
    return listen_port(listen)


def listen_on(port: int) -> str:
    return f"0.0.0.0:{port},[::]:{port}"

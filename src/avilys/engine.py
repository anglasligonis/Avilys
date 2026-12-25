"""A thin layer over a libtorrent session: settings, adding torrents,
alert handling and resume data, so torrents survive a restart."""

from __future__ import annotations

import errno
import gzip
import ipaddress
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable, Set
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Any

import libtorrent as lt

from . import __version__, inbox
from .i18n import tr, trn

# name -> (handshake policy, stream encryption level)
ENCRYPTION = {
    "prefer": (lt.enc_policy.pe_enabled, lt.enc_level.both),
    "require": (lt.enc_policy.pe_forced, lt.enc_level.rc4),
    "disable": (lt.enc_policy.pe_disabled, lt.enc_level.plaintext),
}

ALERT_MASK = (
    lt.alert_category.error
    | lt.alert_category.status
    | lt.alert_category.storage
    | lt.alert_category.port_mapping
    | lt.alert_category.file_progress  # file_completed_alert: mark each file as it completes
)

# Windows "Mark of the Web": files from the internet carry this alternate data
# stream, so SmartScreen and Office's Protected View check them before they
# run or open. Browsers add it to every download; so do we.
ZONE_IDENTIFIER = "[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=about:internet\r\n"


def mark_downloaded(path: Path, windows: bool | None = None) -> bool:
    """Mark a downloaded file as coming from the internet (Windows only).
    False if it couldn't be marked, e.g. on a FAT32 or exFAT drive."""
    windows = sys.platform == "win32" if windows is None else windows
    if not windows:
        return False
    try:
        # A queued alert may outlive the file. Opening an alternate stream on
        # a missing file recreates it. Keep the base file open on Windows
        # so it cannot be deleted while we write the stream.
        with path.open("rb"):
            with open(f"{path}:Zone.Identifier", "w", newline="") as f:
                f.write(ZONE_IDENTIFIER)
        return True
    except OSError:
        return False


@dataclass
class Config:
    state_dir: Path
    save_path: Path
    listen: str = "0.0.0.0:6881,[::]:6881"
    dht: bool = True
    utp: bool = True
    tcp: bool = True
    lsd: bool = True  # local service discovery (LAN peers)
    port_mapping: bool = True  # UPnP and NAT-PMP
    encryption: str = "prefer"
    download_limit: int = 0  # bytes/s, 0 = unlimited
    upload_limit: int = 0
    seed_ratio: float | None = None  # stop seeding at this ratio; None = seed forever
    seed_hours: float | None = None  # stop seeding after this long; None = no time limit
    active_downloads: int = 3  # queue: torrents downloading at once (-1 = unlimited)
    active_seeds: int = 5      # queue: torrents seeding at once (-1 = unlimited)
    watch_dir: Path | None = None  # .torrent files dropped here are added automatically
    incomplete_dir: Path | None = None  # unfinished downloads live here, then move to their save folder
    # Alternative ("slow mode") speed limits, on by hand or by a daily schedule
    alt_download_limit: int = 500 * 1024
    alt_upload_limit: int = 100 * 1024
    alt_enabled: bool = False
    alt_schedule: bool = False
    alt_from: str = "08:00"
    alt_to: str = "23:00"
    interface: str | None = None  # bind to this network interface (e.g. a VPN adapter)
    allow_local_network: bool = False  # allow non-public tracker, web seed and peer addresses
    blocklist: Path | None = None  # IP blocklist file (P2P, DAT or CIDR lines; may be .gz)
    anonymous: bool = False  # don't tell peers and trackers which client and version this is
    # Proxy: "none", "socks5" or "http". Trackers always go through it; peers if proxy_peers.
    proxy_type: str = "none"
    proxy_host: str = ""
    proxy_port: int = 1080
    proxy_user: str = ""  # empty: no sign-in
    proxy_password: str = ""
    proxy_peers: bool = True
    # Labels group torrents. Each has a save folder ("" = the usual one): new
    # torrents with the label go there, and labelling a torrent moves it there.
    labels: dict[str, str] = field(default_factory=dict)
    # Run when a download finishes, e.g. 'notify-send "%N"'. See hook_command().
    on_finish: str = ""
    # Desktop-window preferences (the engine ignores these)
    theme: str = "system"  # "system", "light" or "dark"
    language: str = "system"  # "system", or a code from i18n.LANGUAGES ("en", "lt")
    close_to_tray: bool = True
    peer_countries: bool = True  # flags in the Peers tab (monthly db-ip.com download)
    confirm_add: bool = True  # show the add dialog (save folder, files) before adding
    prevent_sleep: bool = True  # keep the computer awake while something is downloading
    check_updates: bool = True  # ask GitHub once a day whether there's a newer release
    skipped_version: str = ""  # "Skip this version": don't mention this one again


# Not exported by the 2.0 Python bindings (peer_info::utp_socket is bit 17).
UTP_SOCKET = 1 << 17

# A connection still being set up: the network connection, or the BitTorrent
# handshake after it. Nothing is known about the other side yet.
PENDING = int(lt.peer_info.connecting) | int(lt.peer_info.handshake)


def peer_counts(st: lt.torrent_status) -> tuple[int, int, int]:
    """(connected seeds, other connected peers, connections still being set up).

    libtorrent's num_peers leaves out connections that are still connecting,
    but counts those in the middle of their handshake, which aren't peers yet
    either: a peer that accepts the connection and never answers stays there
    until it times out. So the peer list is asked for, but only when
    num_peers says someone may be connected."""
    if st.num_peers == 0:
        return 0, 0, st.num_connections
    try:
        peers = st.handle.get_peer_info()
    except RuntimeError:  # removed meanwhile
        return 0, 0, 0
    seeds = others = trying = 0
    for p in peers:
        flags = int(p.flags)
        if flags & PENDING:
            trying += 1
        elif flags & int(lt.peer_info.seed):
            seeds += 1
        else:
            others += 1
    return seeds, others, trying

DHT_NODES_METRIC = lt.find_metric_idx("dht.dht_nodes")
# The start of our peer id ("-LT20F0-"): it names the client and its version.
FINGERPRINT = lt.default_settings().get("peer_fingerprint", "-LT2000-")
INCOMING_METRIC = lt.find_metric_idx("net.has_incoming_connections")
PEERS_METRIC = lt.find_metric_idx("peer.num_peers_connected")

# What the torrent list asks libtorrent for: availability, name and save
# folder, but not the piece bitfields or the torrent file (the Pieces tab asks
# for its own). The bindings don't export query_name (64) or query_save_path (128).
LIST_FLAGS = int(lt.status_flags_t.query_distributed_copies) | 64 | 128

# Our own key in a torrent's resume file: where its files go once it finishes
# (set while they are still in the folder for unfinished downloads).
DEST_KEY = b"avilys-destination"
# A magnet still in its private folder: the folder it goes to once its files are known
PLACE_KEY = b"avilys-place-in"
# Avilys picked the name of the torrent's folder (so may delete it if left empty)
OWN_KEY = b"avilys-own-folder"
CHOOSE_KEY = b"avilys-choose-files"
LABEL_KEY = b"avilys-label"

# Libtorrent uses the same IP filter for resolved trackers, web seeds and peers.
# Include IPv4-mapped and translation prefixes to cover alternate spellings.
LOCAL_NETWORKS = tuple(map(ipaddress.ip_network, (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "224.0.0.0/3", "::/96", "::ffff:0:0/96",
    "64:ff9b::/96", "64:ff9b:1::/48", "2001::/32", "2002::/16",
    "fc00::/7", "fe80::/9", "ff00::/8",
)))


class FileChoice(Enum):
    WAITING = auto()
    READY = auto()
    APPLYING = auto()

# A move that fails is tried again this many times, this many seconds apart:
# on Windows a file can be locked for a moment (an antivirus scanning a
# finished download, or libtorrent still releasing it after a check).
MOVE_TRIES = 4
MOVE_RETRY_AFTER = 3.0

# A .torrent in the watch folder that doesn't read may still be on its way
# there. It counts as broken once it hasn't changed for this many seconds.
WATCH_SETTLE = 30.0

# After this long connected to peers with none connecting to us, say so.
UNREACHABLE_AFTER = 180.0


# With every file, and with every file that isn't skipped
SEEDING_STATES = (lt.torrent_status.states.seeding, lt.torrent_status.states.finished)


def seconds(value) -> float:
    """The bindings return durations as timedelta or as plain seconds."""
    return value.total_seconds() if hasattr(value, "total_seconds") else float(value)


def share_ratio(st: lt.torrent_status) -> float:
    return st.all_time_upload / max(st.total_done, 1)


def is_stopped(st: lt.torrent_status) -> bool:
    """Paused by the user (not merely waiting in the queue)."""
    return bool(st.flags & lt.torrent_flags.paused) and not st.flags & lt.torrent_flags.auto_managed


def has_error(st: lt.torrent_status) -> bool:
    """Has this torrent stopped because of a problem? libtorrent reports that
    in two ways. Most errors put the torrent in an error state. A failed write
    it thinks may pass (a full disk, no permission) instead switches the
    torrent to "upload mode": no error is set, it just stops downloading."""
    return bool(st.errc.value()) or bool(st.flags & lt.torrent_flags.upload_mode)


# Error numbers worth a plain sentence. Windows reports its own codes in the
# "system" category; everything else uses errno.
_DISK_FULL = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
_NO_PERMISSION = {errno.EACCES, errno.EPERM, errno.EROFS}
_MISSING = {errno.ENOENT}
_WIN_DISK_FULL = {112, 39}   # ERROR_DISK_FULL, ERROR_HANDLE_DISK_FULL
_WIN_NO_PERMISSION = {5, 19}  # ERROR_ACCESS_DENIED, ERROR_WRITE_PROTECT
_WIN_MISSING = {2, 3}         # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND


def describe_error(value: int, category: str, message: str, windows: bool | None = None) -> str:
    """A plain sentence for a torrent's error; libtorrent's own text otherwise."""
    windows = sys.platform == "win32" if windows is None else windows
    full: Set[int]
    denied: Set[int]
    missing: Set[int]
    if category == "system" and windows:
        full, denied, missing = _WIN_DISK_FULL, _WIN_NO_PERMISSION, _WIN_MISSING
    elif category in ("system", "generic"):
        full, denied, missing = _DISK_FULL, _NO_PERMISSION, _MISSING
    else:
        full = denied = missing = frozenset[int]()
    if value in full:
        return tr("The disk is full")
    if value in denied:
        return tr("Avilys isn't allowed to write to the save folder")
    if value in missing:
        return tr("Files are missing")
    message = message.strip()
    return message[:1].upper() + message[1:] if message else tr("Error {code}", code=value)


def error_text(st: lt.torrent_status, disk_error: tuple[int, str, str] | None = None) -> str:
    """Why a torrent stopped, or "" if it has no error. `disk_error` is the
    last failed disk operation the engine saw for it: (code, category, message)."""
    if st.errc.value():
        return describe_error(st.errc.value(), st.errc.category().name(), st.errc.message())
    if st.flags & lt.torrent_flags.upload_mode:
        # No error is set in upload mode; the failed write is all we know.
        return describe_error(*disk_error) if disk_error else tr("Couldn't write to the save folder")
    return ""


def listen_port(listen: str) -> int:
    """'0.0.0.0:6881,[::]:6881' -> 6881"""
    try:
        return int(listen.split(",")[0].rsplit(":", 1)[1])
    except (IndexError, ValueError):
        return 6881


def parse_time(text) -> int | None:
    """"HH:MM" -> minutes after midnight, or None if it isn't a time of day."""
    try:
        h, m = (int(x) for x in text.split(":"))
    except (AttributeError, ValueError):
        return None
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


def in_window(start: str, end: str, now: time.struct_time | None = None) -> bool:
    """Is the time of day inside start..end ("HH:MM")? Windows may cross midnight.
    False if either end isn't a time of day."""
    now = now or time.localtime()
    lo, hi = parse_time(start), parse_time(end)
    if lo is None or hi is None:
        return False
    t = now.tm_hour * 60 + now.tm_min
    return lo <= t < hi if lo <= hi else (t >= lo or t < hi)


PROXIES = ("none", "socks5", "http")


def proxy_settings(cfg: Config) -> dict:
    """libtorrent's proxy settings. Names are looked up through the proxy, so
    the local DNS server doesn't see which trackers are used."""
    kind = cfg.proxy_type if cfg.proxy_type in PROXIES and cfg.proxy_host.strip() else "none"
    sign_in = bool(cfg.proxy_user)
    ptype = {"none": lt.proxy_type_t.none,
             "socks5": lt.proxy_type_t.socks5_pw if sign_in else lt.proxy_type_t.socks5,
             "http": lt.proxy_type_t.http_pw if sign_in else lt.proxy_type_t.http}[kind]
    on = kind != "none"
    return {
        "proxy_type": int(ptype),
        "proxy_hostname": cfg.proxy_host.strip() if on else "",
        "proxy_port": cfg.proxy_port if on else 0,
        "proxy_username": cfg.proxy_user if on and sign_in else "",
        "proxy_password": cfg.proxy_password if on and sign_in else "",
        "proxy_hostnames": True,
        "proxy_peer_connections": cfg.proxy_peers,
        "proxy_tracker_connections": True,
    }


def build_settings(cfg: Config, slow: bool = False) -> dict:
    policy, level = ENCRYPTION[cfg.encryption]
    if cfg.interface:  # only this adapter: if it goes down (VPN off), nothing leaks out another way
        listen = f"{cfg.interface}:{listen_port(cfg.listen)}"
    else:
        listen = cfg.listen
    return {
        "user_agent": f"avilys/{__version__} libtorrent/{lt.__version__}",
        # Anonymous mode: libtorrent stops sending the client name to peers and
        # trackers, and uses a new peer id for every connection. The id's
        # fingerprint is ours to drop, leaving an id that names no client.
        "anonymous_mode": cfg.anonymous,
        "peer_fingerprint": "" if cfg.anonymous else FINGERPRINT,
        "listen_interfaces": listen,
        "outgoing_interfaces": cfg.interface or "",
        "alert_mask": int(ALERT_MASK),
        "enable_dht": cfg.dht,
        "enable_lsd": cfg.lsd and cfg.allow_local_network,
        "enable_upnp": cfg.port_mapping,
        "enable_natpmp": cfg.port_mapping,
        "enable_outgoing_utp": cfg.utp,
        "enable_incoming_utp": cfg.utp,
        "enable_outgoing_tcp": cfg.tcp,
        "enable_incoming_tcp": cfg.tcp,
        "apply_ip_filter_to_trackers": True,
        "out_enc_policy": int(policy),
        "in_enc_policy": int(policy),
        "allowed_enc_level": int(level),
        "download_rate_limit": cfg.alt_download_limit if slow else cfg.download_limit,
        "upload_rate_limit": cfg.alt_upload_limit if slow else cfg.upload_limit,
        "active_downloads": cfg.active_downloads,
        "active_seeds": cfg.active_seeds,
        # The overall cap must not be lower than the two limits together.
        "active_limit": -1 if -1 in (cfg.active_downloads, cfg.active_seeds)
        else max(15, cfg.active_downloads + cfg.active_seeds),
        **proxy_settings(cfg),
    }


def _ip(text: str) -> str:
    """Normalise an address; eMule .dat files write 001.002.003.004."""
    text = text.strip()
    if text.count(".") == 3 and ":" not in text:
        text = ".".join(str(int(p)) for p in text.split("."))
    return str(ipaddress.ip_address(text))


def read_blocklist(path: Path) -> list[tuple[str, str]]:
    """Parse an IP blocklist: P2P ("name:1.2.3.0-1.2.3.255"), eMule DAT
    ("1.2.3.0 - 1.2.3.255 , 000 , name"), CIDR ("1.2.3.0/24") or single IPs.
    Gzipped files work too. Unparseable lines are skipped."""
    raw = path.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except (EOFError, zlib.error) as e:  # cut short or damaged: say so, like a file that can't be read
            raise OSError(f"{path.name}: {e}") from None
    ranges = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "//")):
            continue
        try:
            if "," in line:  # DAT: range , level , description
                parts = [p.strip() for p in line.split(",")]
                if len(parts) > 1 and parts[1].isdigit() and int(parts[1]) > 127:
                    continue  # level above 127 means "allowed"
                line = parts[0]
            elif ":" in line and "-" in line.rsplit(":", 1)[1]:  # P2P: name:range
                line = line.rsplit(":", 1)[1]
            if "/" in line:
                net = ipaddress.ip_network(line.strip(), strict=False)
                ranges.append((str(net[0]), str(net[-1])))
            elif "-" in line:
                first, last = sorted((ipaddress.ip_address(_ip(x)) for x in line.split("-", 1)),
                                     key=lambda ip: (ip.version, ip))  # backwards ranges work too
                if first.version != last.version:
                    continue  # one end IPv4, the other IPv6: libtorrent refuses it
                ranges.append((str(first), str(last)))
            else:
                ip = _ip(line)
                ranges.append((ip, ip))
        except ValueError:
            continue
    return ranges


def key_of(handle: lt.torrent_handle) -> str:
    """Stable hex id for a torrent (v1 info-hash, or truncated v2)."""
    return str(handle.info_hashes().get_best())


def parse_source(source: str) -> lt.add_torrent_params:
    """Turn a magnet link or a .torrent path into add_torrent_params."""
    source = source.strip()
    if source.startswith("magnet:"):
        try:
            return lt.parse_magnet_uri(source)
        except RuntimeError as e:
            raise ValueError(tr("not a valid magnet link ({error})", error=e)) from None
    path = Path(source).expanduser()
    if not path.is_file():
        raise ValueError(tr("not a magnet link or a .torrent file: {source}", source=source))
    atp = lt.add_torrent_params()
    try:
        atp.ti = lt.torrent_info(str(path))
    except RuntimeError as e:
        raise ValueError(tr("{name} isn't a valid .torrent file ({error})", name=path.name, error=e)) from None
    return atp


def params_key(atp: lt.add_torrent_params) -> str:
    """The same id as key_of(), before the torrent is added."""
    hashes = atp.ti.info_hashes() if atp.ti is not None else atp.info_hashes
    return str(hashes.get_best())


def params_name(atp: lt.add_torrent_params) -> str:
    if atp.ti is not None:
        return atp.ti.name()
    return atp.name or params_key(atp)


def already_added(atp: lt.add_torrent_params) -> str:
    return tr("“{name}” is already in your list", name=params_name(atp))


# The folders new_download_folder() makes (tempfile names: letters, digits, _)
RESERVED_FOLDER = re.compile(r"Avilys-[0-9a-f]{8}-[a-z0-9_]+")


def remove_if_empty(folders, made=()) -> None:
    """Delete the folders Avilys reserved for a torrent, if nothing is in them:
    its private folders (by their name) and the folders in `made`, which Avilys
    created for a torrent's files. Anything else, including a folder the user
    picked, is left alone."""
    private = [f for f in folders if RESERVED_FOLDER.fullmatch(f.name)]
    for folder in private:  # libtorrent can leave empty folders behind in one it moved files out of
        for inner, _, _ in sorted(os.walk(folder, topdown=False), key=lambda w: -len(w[0])):
            if Path(inner) != folder:
                try:
                    Path(inner).rmdir()  # only if empty
                except OSError:
                    pass
    for folder in [*private, *made]:
        try:
            folder.rmdir()  # fails unless it is empty
        except OSError:
            pass


def content_layout(ti: lt.torrent_info) -> tuple[str, bool]:
    """(the name of what a torrent puts in its save folder, whether that is a
    folder). A single-file torrent's file, or a multi-file torrent's folder."""
    fs = ti.files()
    parts = Path(fs.file_path(0)).parts
    folder = fs.num_files() > 1 or len(parts) > 1
    return (parts[0] if folder else fs.file_path(0)), folder


def numbered(name: str, n: int, folder: bool) -> str:
    """'Album' -> 'Album (2)', 'movie.mkv' -> 'movie (2).mkv'."""
    if n == 1:
        return name
    stem, dot, ext = name.rpartition(".")
    if folder or not dot or not stem:  # no extension, or a name like ".hidden"
        return f"{name} ({n})"
    return f"{stem} ({n}).{ext}"


def renamed_paths(ti: lt.torrent_info, new: str) -> dict[int, str]:
    """File index -> path, for the torrent's content saved under the name `new`."""
    fs = ti.files()
    old, folder = content_layout(ti)
    if not folder:
        return {0: new}
    return {i: new + fs.file_path(i)[len(old):] for i in range(fs.num_files())}


def write_atomically(target: Path, data: bytes, backup: Path | None = None) -> None:
    """Replace `target` with `data` so that a crash or power cut leaves either
    the old file or the new one, never half of one. The data reaches the disk
    (fsync) before the rename. With `backup`, the previous file is kept there.
    Raises OSError; the temporary file is cleaned up."""
    tmp = target.with_suffix(".tmp")
    new = not target.exists()
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if backup is not None and not new:
            os.replace(target, backup)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if new:  # a new name lives in the folder: make that durable too
        sync_folder(target.parent)


def sync_folder(folder: Path) -> None:
    """Flush a folder's entries to disk (POSIX; Windows can't open folders)."""
    if sys.platform == "win32":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# A torrent's resume file, the previous copy kept beside it, and the name a
# file gets once neither can be read (kept for a look, never loaded again).
RESUME, BACKUP, CORRUPT = ".resume", ".resume.bak", ".corrupt"


def resume_files(torrents_dir: Path) -> dict[str, list[Path]]:
    """key -> the files to try, the resume file before its backup. A key with
    only a backup is one whose save was cut off between the two renames."""
    found: dict[str, list[Path]] = {}
    for f in sorted(torrents_dir.glob("*" + RESUME)):
        found.setdefault(f.name[:-len(RESUME)], []).append(f)
    for f in sorted(torrents_dir.glob("*" + BACKUP)):
        found.setdefault(f.name[:-len(BACKUP)], []).append(f)
    return found


def read_resume(files: list[Path]) -> tuple[Path, lt.add_torrent_params, dict]:
    """Load the first of `files` that reads: (file, params, raw entry).
    Raises the last error if none does."""
    error: Exception = ValueError("no resume file")
    for f in files:
        try:
            data = f.read_bytes()
            atp = lt.read_resume_data(data)
            entry = lt.bdecode(data)
            if not isinstance(entry, dict):
                raise ValueError("not a resume file")
            return f, atp, entry
        except (OSError, RuntimeError, ValueError) as e:
            error = e
    raise error


def forget_files(torrents_dir: Path, key: str) -> None:
    """Delete a torrent's resume file and its backup."""
    for suffix in (RESUME, BACKUP):
        (torrents_dir / f"{key}{suffix}").unlink(missing_ok=True)


HOOK_FIELDS = {"%N": "name", "%F": "path", "%D": "folder", "%I": "hash", "%L": "label"}


def hook_command(template: str, values: dict[str, str], windows: bool | None = None) -> list[str]:
    """Split the user's command into arguments, then fill in the placeholders:
    %N name, %F the downloaded file or folder, %D the folder it is in,
    %I info-hash, %L label (%% is a literal %). Values stay whole arguments
    and no shell sees them, so a torrent's name can't run commands of its own.
    Raises ValueError for an unbalanced quote."""
    windows = sys.platform == "win32" if windows is None else windows
    lex = shlex.shlex(template, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    if windows:  # backslashes are path separators there, not escapes
        lex.escape = ""
    args = list(lex)
    pattern = re.compile("%[NFDIL%]")
    return [pattern.sub(lambda m: "%" if m[0] == "%%" else values[HOOK_FIELDS[m[0]]], a) for a in args]


def run_detached(args: list[str], cwd: Path | None = None) -> subprocess.Popen:
    """Start a program without waiting for it, a console or our input."""
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True  # Ctrl+C in our terminal doesn't reach it
    proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **kwargs)
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it when it ends
    return proc


def new_download_folder(parent: Path, key: str) -> Path:
    """Reserve a private directory exclusively, including across Avilys
    processes. Used only for a magnet link until its file list arrives."""
    parent = parent.expanduser().resolve()
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"Avilys-{key[:8]}-", dir=parent))


class Engine:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.torrents_dir = cfg.state_dir / "torrents"
        self.torrents_dir.mkdir(parents=True, exist_ok=True)
        cfg.save_path.mkdir(parents=True, exist_ok=True)
        self.session_file = cfg.state_dir / "session.dat"

        params = lt.session_params()
        if self.session_file.is_file():  # reuse the DHT routing table
            try:
                params = lt.read_session_params(
                    self.session_file.read_bytes(), lt.save_state_flags_t.save_dht_state
                )
            except Exception:
                pass
        params.settings = build_settings(cfg)  # type: ignore[assignment]  # a dict works
        self.ses = lt.session(params)

        self.handles: dict[str, lt.torrent_handle] = {}
        self.events: deque[str] = deque(maxlen=8)
        self.dht_nodes = 0
        self.incoming = False  # a peer has connected to us: the port is reachable
        self._peers_since: float | None = None  # when we first had peers without one connecting in
        self._destinations: dict[str, str] = {}  # key -> save folder to move to when finished
        self.disk_errors: dict[str, tuple[int, str, str]] = {}  # key -> last failed disk operation
        self._error_files: dict[str, str] = {}  # key -> the file that operation was on
        self.slow = self._want_slow()
        self.blocked_ranges = 0
        if self.slow:
            self.ses.apply_settings(build_settings(cfg, True))  # type: ignore[arg-type]
        self.load_blocklist()
        self.port_mapped = False
        self._pending_saves = 0
        self._adding: set[str] = set()   # added, waiting for add_torrent_alert
        self._file_choices: dict[str, FileChoice] = {}
        self._held: set[str] = set()  # paused until their files are chosen (see _wait_for_file_choice)
        self._unplaced: dict[str, Path] = {}  # magnets in a private folder -> the folder they go to
        self._placing: set[str] = set()  # moving out of that private folder now
        self._own: set[str] = set()  # torrents whose folder name Avilys picked
        self._claimed: set[Path] = set()  # names given out in this run, not written yet
        self._moves: dict[str, tuple[Path, int]] = {}  # moving now: target folder, attempts so far
        self._move_retries: dict[str, float] = {}  # failed moves: when to try again (monotonic)
        # watch folder files not added yet -> (size and date, since when, the problem)
        self._watch_waiting: dict[Path, tuple[tuple[int, int], float, str]] = {}
        self._old_resume_names: dict[str, str] = {}  # a v1 magnet can acquire a v2 info hash
        self._unsaved: set[str] = set()  # writing their resume file failed; try again at the next save
        # removed torrents -> (their reserved folders, files still being deleted?)
        self._cleanup: dict[str, tuple[list[Path], list[Path], bool]] = {}  # private, made by us, deleting?
        self.files_ready: list[str] = []  # metadata arrived for these; the UI shows a file picker
        # The latest status of each torrent. libtorrent sends only the ones that
        # changed (state_update_alert), so a quiet torrent costs nothing.
        self._status: dict[str, lt.torrent_status] = {}
        self._fresh: set[str] = set()  # changed by us since the last update: asked directly
        self.labels: dict[str, str] = {}  # key -> its label
        self._hook_after_move: set[str] = set()  # finished; run on_finish once the files arrive
        self.hooks_run: list[list[str]] = []  # on_finish commands started (for tests and the log)
        self.unreadable: list[str] = []  # resume files that couldn't be read at start (renamed *.corrupt)
        self.marker = mark_downloaded  # swappable in tests

    def apply_config(self, cfg: Config) -> None:
        """Change settings while running (save_path affects new torrents)."""
        cfg.save_path.mkdir(parents=True, exist_ok=True)
        reload_filter = (cfg.blocklist != self.cfg.blocklist
                         or cfg.allow_local_network != self.cfg.allow_local_network)
        self.cfg = cfg
        self.slow = self._want_slow()
        if reload_filter:
            self.load_blocklist()
        self.ses.apply_settings(build_settings(cfg, self.slow))  # type: ignore[arg-type]

    # -- slow mode (alternative speed limits) ---------------------------------
    def _want_slow(self) -> bool:
        c = self.cfg
        return c.alt_enabled or (c.alt_schedule and in_window(c.alt_from, c.alt_to))

    def update_speed_mode(self) -> bool:
        """Switch limits when slow mode or its schedule changes. Returns slow."""
        want = self._want_slow()
        if want != self.slow:
            self.slow = want
            self.ses.apply_settings(build_settings(self.cfg, want))  # type: ignore[arg-type]
            self.log(tr("slow mode on") if want else tr("slow mode off"))
        return self.slow

    # -- IP blocklist -----------------------------------------------------------
    def load_blocklist(self) -> int:
        """Set the local-network policy and blocklist. Return the user range count."""
        f = lt.ip_filter()
        if not self.cfg.allow_local_network:
            for network in LOCAL_NETWORKS:
                f.add_rule(str(network[0]), str(network[-1]), 1)  # 1 = blocked
        count = 0
        path = self.cfg.blocklist
        if path:
            try:
                ranges = read_blocklist(Path(path))
            except OSError as e:
                self.log(tr("blocklist: {error}", error=e))
                ranges = []
            for start, end in ranges:
                f.add_rule(start, end, 1)  # 1 = blocked
            count = len(ranges)
            self.log(trn("blocklist: {n} range blocked", "blocklist: {n} ranges blocked", count))
        self.ses.set_ip_filter(f)
        self.blocked_ranges = count
        return count

    # -- trackers ---------------------------------------------------------------
    def add_tracker(self, h: lt.torrent_handle, url: str) -> None:
        url = url.strip()
        if not url.lower().startswith(("http://", "https://", "udp://")):
            raise ValueError(tr("not a tracker address: {url}", url=url))
        tier = max((t["tier"] for t in h.trackers()), default=-1) + 1
        h.add_tracker({"url": url, "tier": tier})
        h.force_reannounce()
        self.save_resume(h)

    def remove_tracker(self, h: lt.torrent_handle, url: str) -> None:
        h.replace_trackers([{"url": t["url"], "tier": t["tier"]}  # type: ignore[misc]  # dicts work
                            for t in h.trackers() if t["url"] != url])
        self.save_resume(h)

    # -- adding ---------------------------------------------------------
    def add(self, source: str, save_path: Path | None = None, *, reuse_existing: bool = False) -> str:
        return self.add_params(parse_source(source), save_path, reuse_existing=reuse_existing)

    def has(self, atp: lt.add_torrent_params) -> bool:
        key = params_key(atp)
        return key in self.handles or key in self._adding

    def add_params(self, atp: lt.add_torrent_params, save_path: Path | None = None,
                   choose_files: bool = False, *, reuse_existing: bool = False, label: str = "") -> str:
        """Add prepared params (maybe with file priorities set). Returns the key.

        choose_files: for a magnet link, download nothing once its file list
        arrives and report it in `files_ready`, so the user can pick files.
        reuse_existing: explicitly permit writes to files under the chosen path.
        label: one of cfg.labels; without a save_path, its folder is used."""
        if self.has(atp):
            raise ValueError(already_added(atp))
        key = params_key(atp)
        if label:
            save_path = save_path or self.label_folder(label)
        parent = Path(save_path or atp.save_path or self.cfg.save_path).expanduser().resolve()
        if reuse_existing:
            parent.mkdir(parents=True, exist_ok=True)
            atp.save_path = str(parent)
        else:
            self._isolate_download(atp, key, parent)
        atp.flags |= lt.torrent_flags.apply_ip_filter
        self._adding.add(key)
        if label:
            self.labels[key] = label
        if choose_files and atp.ti is None:
            self._wait_for_file_choice(atp, key)
        self.ses.async_add_torrent(atp)
        return key

    def _isolate_download(self, atp: lt.add_torrent_params, key: str, parent: Path) -> None:
        """Save into `parent` under the torrent's own name, or "name (2)" if
        that is taken: never into a file or folder that is already there. With
        a folder for unfinished downloads, it downloads there and moves to
        `parent` when finished. A magnet's name isn't known yet: it waits in a
        private folder until its file list arrives (see _place)."""
        parent = parent.expanduser().resolve()
        parent.mkdir(parents=True, exist_ok=True)
        staging = self.cfg.incomplete_dir
        work = staging.expanduser().resolve() if staging else parent
        if work != parent:
            work.mkdir(parents=True, exist_ok=True)
            self._destinations[key] = str(parent)
        if atp.ti is None:
            atp.save_path = str(new_download_folder(work, key))
            self._unplaced[key] = work
            return
        name = self._claim(atp.ti, [work, parent])
        renamed = renamed_paths(atp.ti, name)
        if name != content_layout(atp.ti)[0]:
            atp.renamed_files = renamed
        atp.save_path = str(work)
        self._own.add(key)

    def _claim(self, ti: lt.torrent_info, folders: list[Path]) -> str:
        """A name for the torrent's content that is free in all `folders`;
        for a folder, it is created in the first one so nothing else takes it."""
        name, folder = content_layout(ti)
        for n in range(1, 10_000):
            candidate = numbered(name, n, folder)
            paths = [f / candidate for f in folders]
            if any(p in self._claimed or p.exists() or p.is_symlink() for p in paths):
                continue
            if folder:
                try:
                    paths[0].mkdir()  # fails if something got there first
                except FileExistsError:
                    continue
            self._claimed.add(paths[0])  # the others are checked again when it gets there
            return candidate
        raise OSError(tr("no free name for {name}", name=name))

    def _place(self, h: lt.torrent_handle) -> None:
        """A magnet's file list arrived and its files are still to be chosen:
        move it out of its private folder, under its own name (or a numbered
        one) in the folder it belongs in. Only while nothing is being written:
        renaming and moving files that are being downloaded into fails on
        Windows. Other magnets move out when they finish (see _finished)."""
        key = key_of(h)
        folder = self._unplaced.pop(key, None)
        ti = h.torrent_file()
        if folder is None or ti is None:
            return
        dest = self._destinations.get(key)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            name = self._claim(ti, [folder, *([Path(dest)] if dest else [])])
        except OSError as e:
            self.log(tr("couldn't move files: {error}", error=e))
            return
        self._own.add(key)
        if name != content_layout(ti)[0]:
            for index, path in renamed_paths(ti, name).items():
                h.rename_file(index, path)
        self._placing.add(key)
        self._start_move(h, folder)
        self.save_resume(h)

    def _start_move(self, h: lt.torrent_handle, folder: Path, attempt: int = 1) -> None:
        self._moves[key_of(h)] = (folder, attempt)
        h.move_storage(str(folder), lt.move_flags_t.fail_if_exist)

    def _retry_moves(self, now: float | None = None) -> None:
        """Try failed moves again once their time has come (see MOVE_TRIES)."""
        now = time.monotonic() if now is None else now
        for key, when in list(self._move_retries.items()):
            if when > now:
                continue
            del self._move_retries[key]
            h = self.handles.get(key)
            move = self._moves.get(key)
            if h is None or not h.is_valid() or move is None:
                self._moves.pop(key, None)
                continue
            folder, attempt = move
            self._start_move(h, folder, attempt + 1)

    def is_adding(self) -> bool:
        """Are there torrents that libtorrent hasn't added yet? statuses() lacks them."""
        return bool(self._adding)

    def is_moving(self) -> bool:
        """Are any files on their way to another folder, or waiting to be tried again?"""
        return bool(self._moves)

    def content_path(self, h: lt.torrent_handle) -> Path:
        """The torrent's file, or its folder, as saved on disk."""
        st = h.status()
        ti = h.torrent_file() if st.has_metadata else None
        name = content_layout(ti)[0] if ti is not None else st.name
        return Path(st.save_path) / name

    def _wait_for_file_choice(self, atp: lt.add_torrent_params, key: str) -> None:
        # Set priorities before libtorrent sees the torrent, including when
        # metadata was already saved but the picker was still open.
        atp.flags |= lt.torrent_flags.default_dont_download
        if atp.ti is not None:
            atp.file_priorities = [0] * atp.ti.num_files()
            # With its file list known and nothing chosen, the torrent counts as
            # complete. Connected like that, it hangs up on seeds ("both complete"),
            # and libtorrent doesn't try them again once files are chosen, so a
            # small swarm can stall. It needs no peers until then: hold it.
            atp.flags |= lt.torrent_flags.paused
            atp.flags &= ~lt.torrent_flags.auto_managed
            self._held.add(key)
        self._file_choices[key] = FileChoice.WAITING

    def _report_file_choice(self, key: str) -> None:
        if self._file_choices.get(key) is FileChoice.WAITING:
            self._file_choices[key] = FileChoice.READY
            self.files_ready.append(key)

    def choose_files(self, h: lt.torrent_handle, priorities: list[int]) -> None:
        """Keep the choice pending on disk until libtorrent applies the priorities."""
        key = key_of(h)
        self._file_choices[key] = FileChoice.APPLYING
        h.prioritize_files(priorities)
        if key in self._held:  # libtorrent applies the priorities first, then starts it
            self._held.discard(key)
            h.set_flags(lt.torrent_flags.auto_managed)
            h.resume()
            self.changed(h)

    def _look_for_peers_again(self, h: lt.torrent_handle) -> None:
        """Files were chosen: a torrent that counted as complete has something to
        download again. While complete it hung up on seeds, and libtorrent only
        reconsiders them when its list of peers to try is rebuilt, which the
        change to downloading doesn't do; with no peers to try it then never
        connects at all (libtorrent 2.0). Changing max_failcount rebuilds every
        torrent's list, and changing this torrent's connection limit makes it
        look for peers again. Seeds it hung up on are tried after
        min_reconnect_time (a minute by default)."""
        limit = self.ses.get_settings()["max_failcount"]
        self.ses.apply_settings({"max_failcount": limit + 1})
        self.ses.apply_settings({"max_failcount": limit})
        connections = h.max_connections()
        h.set_max_connections(max(connections - 1, 1) if connections != 1 else 2)
        h.set_max_connections(connections)

    def has_pending_file_choices(self) -> bool:
        return bool(self._file_choices)

    def resume_all(self) -> int:
        """Re-add every torrent saved by a previous run. A resume file that
        can't be read falls back to its backup; if that fails too, both are
        renamed to *.corrupt and the torrent's name is added to `unreadable`."""
        count = 0
        for stem, files in resume_files(self.torrents_dir).items():
            try:
                used, atp, entry = read_resume(files)
            except Exception as e:
                for f in files:
                    try:
                        f.replace(f.with_name(f.name + CORRUPT))
                    except OSError:
                        pass
                self.unreadable.append(files[0].name)
                self.log(tr("skipping corrupt resume file {name}: {error}", name=files[0].name, error=e))
                continue
            if used.name.endswith(BACKUP):
                self.log(tr("restored {name} from its backup", name=params_name(atp)))
            try:
                dest = entry.get(DEST_KEY)
                key = params_key(atp)
                # Old unresolved magnets lack a saved choice. Use a fresh
                # folder and require a choice rather than downloading blindly.
                if CHOOSE_KEY not in entry and atp.ti is None:
                    parent = Path(os.fsdecode(dest) if dest else atp.save_path or self.cfg.save_path)
                    self._isolate_download(atp, key, parent)
                    self._wait_for_file_choice(atp, key)
                else:
                    if not atp.save_path:
                        self._isolate_download(atp, key, self.cfg.save_path)
                    if dest:
                        self._destinations[key] = os.fsdecode(dest)
                    place = entry.get(PLACE_KEY)
                    if isinstance(place, bytes) and place:
                        self._unplaced[key] = Path(os.fsdecode(place))
                    if entry.get(OWN_KEY):
                        self._own.add(key)
                    if entry.get(CHOOSE_KEY):
                        self._wait_for_file_choice(atp, key)
                label = entry.get(LABEL_KEY)
                if isinstance(label, bytes) and label:
                    self.labels[key] = label.decode("utf-8", "replace")
            except Exception as e:
                self.log(tr("skipping corrupt resume file {name}: {error}", name=used.name, error=e))
                continue
            atp.flags |= lt.torrent_flags.apply_ip_filter
            self._adding.add(key)
            if stem != key:
                self._old_resume_names[key] = stem
            elif used.name.endswith(BACKUP):
                self._unsaved.add(key)  # write a fresh resume file at the next save
            self.ses.async_add_torrent(atp)
            count += 1
        return count

    # -- alerts ---------------------------------------------------------
    def log(self, msg: str) -> None:
        self.events.append(f"{time.strftime('%H:%M:%S')} {msg}")

    def pump(self, timeout: float = 0.0) -> None:
        """Wait up to `timeout` seconds for alerts, then handle them all."""
        if timeout:
            self.ses.wait_for_alert(int(timeout * 1000))
        for a in self.ses.pop_alerts():
            try:
                self._handle_alert(a)
            except (RuntimeError, OSError) as err:  # never let one alert drop the rest
                self.log(tr("ignored {what}: {error}", what=type(a).__name__, error=err))
        if self._move_retries:
            self._retry_moves()

    def _handle_alert(self, a: lt.alert) -> None:
        if isinstance(a, lt.add_torrent_alert):
            added_key = params_key(a.params)
            self._adding.discard(added_key)
            if a.error.value():
                self._file_choices.pop(added_key, None)
                self._held.discard(added_key)
                self.labels.pop(added_key, None)
                self._unplaced.pop(added_key, None)
                dest = self._destinations.pop(added_key, None)
                made = []
                if added_key in self._own and a.params.ti is not None:
                    made = [Path(a.params.save_path) / content_layout(a.params.ti)[0]]
                    self._own.discard(added_key)
                remove_if_empty([Path(a.params.save_path), *([Path(dest)] if dest else [])], made)
                self.log(tr("add failed: {error}", error=a.error.message()))
                return
            h = a.handle
            self.handles[added_key] = h
            key = self._refresh_key(h)
            if h.status().has_metadata:
                if key in self._file_choices:  # file list from the last run, nothing chosen: nothing written
                    self._place(h)
                self._report_file_choice(key)
            self.save_resume(h)  # persist right away so it survives a crash
        elif isinstance(a, (lt.metadata_received_alert, lt.torrent_finished_alert)):
            if not a.handle.is_valid():
                return  # removed before we got to this alert
            name = a.handle.status().name
            self.log(tr("metadata received: {name}", name=name) if isinstance(a, lt.metadata_received_alert)
                     else tr("finished, now seeding: {name}", name=name))
            key = self._refresh_key(a.handle)
            if isinstance(a, lt.metadata_received_alert):
                if key in self._file_choices:  # nothing is written before the choice: safe to move now
                    self._place(a.handle)
                self._report_file_choice(key)
            elif key not in self._file_choices:
                self.mark_files(a.handle)  # also covers files that were finished before a restart
                self._finished(a.handle)
            self.save_resume(a.handle)
        elif isinstance(a, lt.file_prio_alert):
            if a.handle.is_valid():
                key = key_of(a.handle)
                if self._file_choices.get(key) is FileChoice.APPLYING:
                    del self._file_choices[key]
                    self._look_for_peers_again(a.handle)
                    if a.handle.status().is_finished:
                        self.mark_files(a.handle)
                        self._finished(a.handle)
                    self.save_resume(a.handle)
        elif isinstance(a, lt.file_completed_alert):
            if a.handle.is_valid():
                self.mark_files(a.handle, [a.index])
        elif isinstance(a, lt.save_resume_data_alert):
            self._pending_saves -= 1
            # Key off the params, not the handle: the handle is already
            # invalid if the torrent was removed while this save was in flight.
            key = str(a.params.info_hashes.get_best())
            if self.handles.get(key) != a.handle:
                return
            entry = lt.write_resume_data(a.params)
            entry[CHOOSE_KEY] = int(key in self._file_choices)
            if key in self._destinations:
                entry[DEST_KEY] = os.fsencode(self._destinations[key])
            if self.labels.get(key):
                entry[LABEL_KEY] = self.labels[key].encode()
            if key in self._unplaced:
                entry[PLACE_KEY] = os.fsencode(self._unplaced[key])
            if key in self._own:
                entry[OWN_KEY] = 1
            data = lt.bencode(entry)
            target = self.torrents_dir / f"{key}{RESUME}"
            if not self._write_atomically(target, data, params_name(a.params),
                                          backup=self.torrents_dir / f"{key}{BACKUP}"):
                self._unsaved.add(key)  # e.g. a full disk: the next save_all() tries again
                return
            self._unsaved.discard(key)
            old_name = self._old_resume_names.pop(key, None)
            if old_name:
                forget_files(self.torrents_dir, old_name)
        elif isinstance(a, lt.state_update_alert):
            for st in a.status:
                key = str(st.info_hashes.get_best())
                # One we changed since asking would show its old state for a moment
                if key in self.handles and key not in self._fresh:
                    self._status[key] = st
        elif isinstance(a, lt.save_resume_data_failed_alert):
            self._pending_saves -= 1
        elif isinstance(a, lt.storage_moved_alert):
            self.log(a.message())
            old = a.old_path() if callable(a.old_path) else a.old_path
            remove_if_empty([Path(old)])  # the folder it came from, e.g. in the one for unfinished downloads
            if a.handle.is_valid():
                key = key_of(a.handle)
                self._moves.pop(key, None)
                if key in self._placing:  # out of its private folder
                    self._placing.discard(key)
                    st = a.handle.status()
                    if st.is_finished and key not in self._file_choices:  # finished before it was placed
                        self._finished(a.handle)
                dest = self._destinations.get(key)
                if dest and Path(a.handle.status().save_path) == Path(dest):
                    del self._destinations[key]  # it has arrived
                if key in self._hook_after_move and key not in self._destinations:
                    self._hook_after_move.discard(key)
                    self._run_on_finish(a.handle)
                self.mark_files(a.handle)  # a move to another drive copies files without the mark
                self.save_resume(a.handle)
        elif isinstance(a, lt.storage_moved_failed_alert):
            key = key_of(a.handle) if a.handle.is_valid() else ""
            move = self._moves.get(key)
            if move is not None and move[1] < MOVE_TRIES:
                self.log(tr("couldn't move files yet, trying again: {error}", error=a.message()))
                self._move_retries[key] = time.monotonic() + MOVE_RETRY_AFTER
                return
            self._moves.pop(key, None)
            self.log(tr("couldn't move files: {error}", error=a.message()))
            if a.handle.is_valid():
                self._placing.discard(key_of(a.handle))
            if a.handle.is_valid() and key_of(a.handle) in self._hook_after_move:
                self._hook_after_move.discard(key_of(a.handle))
                self._run_on_finish(a.handle)  # where the files are, then
        elif isinstance(a, lt.torrent_removed_alert):
            key = str(a.info_hashes.get_best())
            known = self.handles.get(key)
            if known is not None and not known.is_valid():  # not the same torrent added again since
                self.handles.pop(key, None)
                self._status.pop(key, None)
            self._clean_up_folders(key, deleted=False)
        elif isinstance(a, (lt.torrent_deleted_alert, lt.torrent_delete_failed_alert)):
            self._clean_up_folders(str(a.info_hashes.get_best()), deleted=True)
        elif isinstance(a, lt.session_stats_alert):
            values = a.values
            if isinstance(values, dict):
                get = lambda name, idx: values.get(name, 0)  # noqa: E731
            else:
                get = lambda name, idx: values[idx]  # noqa: E731
            self.dht_nodes = int(get("dht.dht_nodes", DHT_NODES_METRIC))
            self._note_connections(bool(get("net.has_incoming_connections", INCOMING_METRIC)),
                                   int(get("peer.num_peers_connected", PEERS_METRIC)))
        elif isinstance(a, lt.file_error_alert):
            self.log(a.message())
            if a.handle.is_valid():  # kept to explain a torrent that stops downloading
                self.disk_errors[key_of(a.handle)] = (
                    a.error.value(), a.error.category().name(), a.error.message())
                self._error_files[key_of(a.handle)] = Path(a.filename()).name
        elif isinstance(
            a,
            (lt.torrent_error_alert, lt.listen_failed_alert,
             lt.fastresume_rejected_alert, lt.portmap_error_alert),
        ):
            self.log(a.message())
        elif isinstance(a, (lt.listen_succeeded_alert, lt.portmap_alert)):
            if isinstance(a, lt.portmap_alert):
                self.port_mapped = True
            self.log(a.message())

    def _write_atomically(self, target: Path, data: bytes, name: str, backup: Path | None = None) -> bool:
        """write_atomically(), logging a failure. Returns whether it worked."""
        try:
            write_atomically(target, data, backup)
            return True
        except OSError as e:
            self.log(tr("couldn't save {name}: {error}", name=name, error=e))
            return False

    def _clean_up_folders(self, key: str, deleted: bool) -> None:
        """A removed torrent is gone from the session (or its files are
        deleted): delete the folders reserved for it if they're empty."""
        folders, made, deleting = self._cleanup.get(key, ([], [], False))
        remove_if_empty(folders, made)
        if deleted or not deleting:
            self._cleanup.pop(key, None)

    def mark_files(self, h: lt.torrent_handle, indexes=None) -> int:
        """Mark this torrent's finished files (or just `indexes`) as downloaded
        from the internet. Returns how many were marked."""
        if sys.platform != "win32" and self.marker is mark_downloaded:
            return 0
        ti = h.torrent_file()
        if ti is None:
            return 0
        fs = ti.files()
        done = h.file_progress()
        save_path = Path(h.status().save_path)
        marked = 0
        for i in range(fs.num_files()) if indexes is None else indexes:
            if fs.file_flags(i) & (lt.file_storage.flag_pad_file | lt.file_storage.flag_symlink):
                continue
            if done[i] == fs.file_size(i) and self.marker(save_path / fs.file_path(i)):
                marked += 1
        return marked

    # -- control --------------------------------------------------------
    def _refresh_key(self, h: lt.torrent_handle) -> str:
        """Keep pending state when magnet metadata supplies a better info hash."""
        key = key_of(h)
        if self.handles.get(key) == h:
            return key
        old = next((saved for saved, handle in self.handles.items() if handle == h), None)
        if old:
            self.handles[key] = self.handles.pop(old)
            self._status.pop(old, None)
            self._old_resume_names[key] = self._old_resume_names.pop(old, old)
            indexes: list[dict[str, Any]] = [self._file_choices, self._destinations, self.labels]
            for index in indexes:
                if old in index:
                    index[key] = index.pop(old)
            if old in self._unplaced:
                self._unplaced[key] = self._unplaced.pop(old)
            if old in self._moves:
                self._moves[key] = self._moves.pop(old)
            if old in self._move_retries:
                self._move_retries[key] = self._move_retries.pop(old)
            for marks in (self._held, self._placing, self._own):
                if old in marks:
                    marks.discard(old)
                    marks.add(key)
        return key

    def save_resume(self, h: lt.torrent_handle) -> None:
        if h.is_valid():
            h.save_resume_data(lt.torrent_handle.save_info_dict)
            self._pending_saves += 1
            self.changed(h)  # whatever is worth saving is worth showing now

    def changed(self, h: lt.torrent_handle) -> None:
        """Show this torrent's new state in the next statuses(), not a tick later."""
        self._status.pop(key_of(h), None)

    def save_all(self) -> None:
        for key, h in self.handles.items():
            if key in self._unsaved or h.need_save_resume_data():
                self.save_resume(h)

    def pause(self, h: lt.torrent_handle) -> None:
        """Pause for good: take it out of the queue so it stays paused."""
        h.unset_flags(lt.torrent_flags.auto_managed)
        h.pause()
        self.save_resume(h)

    stop_seeding = pause

    def resume(self, h: lt.torrent_handle) -> None:
        """Start again; for a torrent stopped by an error, this is "try again"."""
        st = h.status()
        if st.errc.value():
            h.clear_error()
            if st.state in (lt.torrent_status.states.checking_files,
                            lt.torrent_status.states.checking_resume_data):
                h.force_recheck()  # the check itself failed: it has to start over
        if st.flags & lt.torrent_flags.upload_mode:
            h.unset_flags(lt.torrent_flags.upload_mode)  # download again
        self.disk_errors.pop(key_of(h), None)
        self._error_files.pop(key_of(h), None)
        h.set_flags(lt.torrent_flags.auto_managed)  # back under the queue's control
        h.resume()
        self.save_resume(h)

    def remove(self, h: lt.torrent_handle, delete_files: bool = False) -> None:
        """Drop a torrent from the session and forget it; optionally delete its data."""
        key = key_of(h)
        # Its folders go once libtorrent is done with them (and only if empty)
        st = h.status()
        folders = [Path(st.save_path)]
        if key in self._destinations:
            folders.append(Path(self._destinations[key]))
        made = [self.content_path(h)] if key in self._own and key not in self._unplaced else []
        self._cleanup[key] = (folders, made, delete_files)
        self.ses.remove_torrent(h, lt.session.delete_files if delete_files else 0)
        forget_files(self.torrents_dir, key)
        old_name = self._old_resume_names.pop(key, None)
        if old_name:
            forget_files(self.torrents_dir, old_name)
        self.handles.pop(key, None)
        self._status.pop(key, None)
        self._destinations.pop(key, None)
        self._file_choices.pop(key, None)
        self._held.discard(key)
        self._unplaced.pop(key, None)
        self._placing.discard(key)
        self._own.discard(key)
        self._moves.pop(key, None)
        self._move_retries.pop(key, None)
        self.labels.pop(key, None)
        self._hook_after_move.discard(key)
        self.disk_errors.pop(key, None)
        self._error_files.pop(key, None)
        self._unsaved.discard(key)

    def enforce_seed_ratio(self, statuses: list[lt.torrent_status] | None = None) -> None:
        """Stop seeding torrents that reached the ratio or the seeding time.
        One with skipped files seeds what it has: libtorrent calls that
        "finished" rather than "seeding", and the limits apply just the same.
        `statuses`: ones already at hand (e.g. from statuses(cached=True))."""
        ratio, hours = self.cfg.seed_ratio, self.cfg.seed_hours
        if ratio is None and hours is None:
            return
        for st in self.statuses() if statuses is None else statuses:
            h = st.handle
            if st.state not in SEEDING_STATES:
                continue
            if is_stopped(st) or str(st.info_hashes.get_best()) in self._file_choices:
                continue  # with no files chosen yet, a torrent counts as finished too
            if ratio is not None and share_ratio(st) >= ratio:
                self.pause(h)
                self.log(tr("ratio {ratio} reached, stopped: {name}", ratio=ratio, name=st.name))
            elif hours is not None and seconds(st.finished_duration) >= hours * 3600:
                self.pause(h)
                self.log(tr("seeded for {hours} h, stopped: {name}", hours=f"{hours:g}", name=st.name))

    enforce_seeding_limits = enforce_seed_ratio

    def scan_watch_dir(self) -> list[str]:
        """Add every .torrent in the watch folder, then rename it so it is
        picked up only once: .torrent.added, or .torrent.invalid if broken.
        One that may still be being copied (see WATCH_SETTLE), or that can't be
        added for now (its save folder is on a drive that isn't connected), is
        left there and tried again at the next scan. Returns the names added."""
        folder = self.cfg.watch_dir
        if folder is None or not Path(folder).is_dir():
            return []
        added = []
        found = sorted(Path(folder).glob("*.torrent"))
        self._watch_waiting = {f: w for f, w in self._watch_waiting.items() if f in found}
        for f in found:
            try:
                atp = parse_source(str(f))
                if not self.has(atp):
                    self.add_params(atp)
                    added.append(params_name(atp))
                done = f.with_name(f.name + ".added")
            except ValueError as e:
                if self._watch_wait(f) < WATCH_SETTLE:
                    continue
                self.log(tr("watch folder: {error}", error=e))
                done = f.with_name(f.name + ".invalid")
            except OSError as e:  # nothing wrong with the file itself
                self._watch_wait(f, tr("watch folder: {error}", error=e))
                continue
            self._watch_waiting.pop(f, None)
            try:
                f.replace(done)
            except OSError as e:  # e.g. still being written; try again next scan
                self.log(tr("watch folder: can't rename {name}: {error}", name=f.name, error=e))
        return added

    def _watch_wait(self, f: Path, problem: str = "") -> float:
        """Leave a watch folder file for the next scan. Logs `problem` once, not
        at every scan. Returns for how many seconds the file hasn't changed."""
        now = time.monotonic()
        try:
            info = f.stat()
        except OSError:  # gone, or not readable yet
            return 0.0
        state = (info.st_size, info.st_mtime_ns)
        before, since, told = self._watch_waiting.get(f, (state, now, ""))
        if before != state:
            since = now
        if problem and problem != told:
            self.log(problem)
        self._watch_waiting[f] = (state, since, problem or told)
        return now - since

    # -- requests from other commands (see inbox.py) -----------------------------
    def serve_requests(self) -> int:
        """Do what `avilys start` and `avilys remove` ask of the running Avilys."""
        return inbox.serve(self.cfg.state_dir, self._answer)

    def _answer(self, request: dict) -> dict:
        what = request["do"]
        if what == "add":
            atp = parse_source(request["source"])
            folder = Path(request["save_path"] or self.cfg.save_path)
            name = params_name(atp)
            key = self.add_params(atp, folder, reuse_existing=bool(request["reuse_existing"]))
            self.log(tr("added by a command: {name}", name=name))
            return {"key": key, "name": name, "folder": str(folder)}
        key = request["key"]
        h = self._find(key)
        if what == "state" and h is None and key in self._adding:
            return {"done": False, "problem": ""}
        if h is None:
            raise ValueError(tr("this torrent is no longer in the list"))
        st = h.status()
        if what == "remove":
            self.remove(h)
            self.log(tr("removed by a command: {name}", name=st.name))
            return {"name": st.name}
        if what == "state":
            done = st.is_finished and st.state in SEEDING_STATES
            if done:
                self.pump()  # finishing can start a move: hear about it first
                done = key_of(h) not in self._moves and key_of(h) not in self._file_choices
            return {"done": done, "problem": self.error_text(st)}
        raise ValueError(f"unknown request: {what}")

    def _find(self, key: str) -> lt.torrent_handle | None:
        """A torrent by its key, or by the v1 info-hash its magnet link had."""
        if key in self.handles:
            return self.handles[key]
        return next((h for h in self.handles.values() if h.is_valid() and str(h.info_hashes().v1) == key), None)

    # -- per-torrent actions --------------------------------------------------
    def move(self, h: lt.torrent_handle, folder: Path) -> None:
        """Move a torrent's files to another folder (it keeps seeding from there).
        One that is still in the folder for unfinished downloads stays there,
        and goes to `folder` when it finishes."""
        key = key_of(h)
        folder = Path(folder).expanduser().resolve()
        if key in self._destinations and (not h.status().is_finished or key in self._file_choices):
            self._destinations[key] = str(folder)
        elif key in self._unplaced:  # no file list yet: it goes there once it has one
            self._unplaced[key] = folder
        else:
            self._destinations.pop(key, None)
            self._relocate(h, folder)
        self.save_resume(h)

    def _relocate(self, h: lt.torrent_handle, folder: Path) -> None:
        """Move the torrent's files into `folder`, under its name or a numbered
        one if that is taken there. Never over anything already there."""
        ti = h.torrent_file()
        folder.mkdir(parents=True, exist_ok=True)
        if ti is not None:
            current, is_folder = content_layout(ti)
            here = Path(h.status().save_path).resolve()
            if here != folder:
                # The files are renamed where they are, then moved: the name must
                # be free in both folders (apart from the torrent's own files).
                base = h.status().name or current  # the torrent's own name, not "name (2)"
                n = 1
                while True:
                    new = numbered(base, n, is_folder)
                    taken = [p for p in (folder / new, here / new)
                             if p.exists() or p.is_symlink() or p in self._claimed]
                    if not taken or (new == current and taken == [here / new]):
                        break
                    n += 1
                self._claimed.add(folder / new)
                if new != current:
                    for index, path in renamed_paths(ti, new).items():
                        h.rename_file(index, path)
        self._start_move(h, folder)

    # -- labels ---------------------------------------------------------------
    def label_folder(self, label: str) -> Path:
        """Where torrents with this label are saved."""
        folder = self.cfg.labels.get(label)
        return Path(folder).expanduser() if folder else self.cfg.save_path

    def set_label(self, h: lt.torrent_handle, label: str) -> bool:
        """Give a torrent a label ("" for none). If the label has its own folder,
        the torrent's files move there. Returns whether they are moving."""
        key = key_of(h)
        if label:
            self.labels[key] = label
        else:
            self.labels.pop(key, None)
        folder = self.cfg.labels.get(label)
        moving = False
        if folder:
            target = Path(folder).expanduser().resolve()
            here = self.destination(h).resolve()
            moving = target not in (here, here.parent)
        if moving:
            self.move(h, target)
        else:
            self.save_resume(h)
        return moving

    def drop_label(self, label: str) -> None:
        """A label was deleted: its torrents keep their files and lose the label."""
        for key, h in list(self.handles.items()):
            if self.labels.get(key) == label:
                self.labels.pop(key)
                self.save_resume(h)

    def error_text(self, st: lt.torrent_status) -> str:
        """Why this torrent stopped, or "" if nothing is wrong with it."""
        return error_text(st, self.disk_errors.get(str(st.info_hashes.get_best())))

    def error_file(self, st: lt.torrent_status) -> str:
        """The name of the file the problem is with, or "" if not known."""
        key = str(st.info_hashes.get_best())
        h = self.handles.get(key)
        ti = h.torrent_file() if h is not None and st.has_metadata else None
        if st.errc.value() and st.error_file >= 0 and ti is not None:
            fs = ti.files()
            if st.error_file < fs.num_files():
                return Path(fs.file_path(st.error_file)).name
        return self._error_files.get(key, "") if has_error(st) else ""

    def destination(self, h: lt.torrent_handle) -> Path:
        """Where a torrent's files end up: its save folder, the folder it moves
        to when it finishes, or (a magnet without its file list yet) the one it
        goes to once the file list arrives."""
        key = key_of(h)
        if key in self._destinations:
            return Path(self._destinations[key])
        if key in self._unplaced:
            return self._unplaced[key]
        return Path(h.status().save_path)

    def _finished(self, h: lt.torrent_handle) -> None:
        """A download is complete: move it to its folder, then run on_finish.
        Only for data downloaded in this run, not a torrent that was already
        complete when Avilys started or whose files were checked again."""
        key = key_of(h)
        if key in self._placing:
            return  # moving out of its private folder: done once it has
        if key in self._unplaced:  # a magnet that downloaded in its private folder
            dest = self._destinations.pop(key, "")
            target = Path(dest) if dest else self._unplaced[key]
            del self._unplaced[key]
            self._own.add(key)
            try:
                self._relocate(h, target)
                moving = True
            except OSError as e:
                self.log(tr("couldn't move files: {error}", error=e))
                moving = False
            self.save_resume(h)
        else:
            moving = self._move_to_destination(h)
        if not self.cfg.on_finish.strip() or h.status().total_payload_download == 0:
            return
        if moving:
            self._hook_after_move.add(key_of(h))
        else:
            self._run_on_finish(h)

    def _run_on_finish(self, h: lt.torrent_handle) -> None:
        st = h.status()
        folder = Path(st.save_path)
        values = {"name": st.name, "path": str(self.content_path(h)), "folder": str(folder),
                  "hash": key_of(h), "label": self.labels.get(key_of(h), "")}
        try:
            args = hook_command(self.cfg.on_finish, values)
            if not args:
                return
            run_detached(args, cwd=folder if folder.is_dir() else None)
        except (ValueError, OSError) as e:
            self.log(tr("couldn't run the command for finished downloads: {error}", error=e))
            return
        self.hooks_run.append(args)
        self.log(tr("ran {program} for {name}", program=Path(args[0]).name, name=st.name))

    def _move_to_destination(self, h: lt.torrent_handle) -> bool:
        """Returns whether the files are on their way (a storage_moved alert follows)."""
        dest = self._destinations.get(key_of(h))
        if not dest:
            return False
        if Path(h.status().save_path) == Path(dest):
            del self._destinations[key_of(h)]
            return False
        try:
            self._relocate(h, Path(dest))  # storage_moved_alert clears the entry
        except OSError as e:
            self.log(tr("couldn't move files: {error}", error=e))
            return False
        return True

    # -- is the port reachable? ---------------------------------------------------
    def _note_connections(self, incoming: bool, peers: int, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self.incoming = incoming
        if incoming or peers == 0:
            self._peers_since = None
        elif self._peers_since is None:
            self._peers_since = now

    def reachable(self, now: float | None = None) -> bool | None:
        """True once a peer has connected to us from outside; False after a
        few minutes connected to peers without that; None while unknown."""
        if self.incoming:
            return True
        now = time.monotonic() if now is None else now
        if self._peers_since is not None and now - self._peers_since >= UNREACHABLE_AFTER:
            return False
        return None

    def set_sequential(self, h: lt.torrent_handle, on: bool) -> None:
        (h.set_flags if on else h.unset_flags)(lt.torrent_flags.sequential_download)
        self.save_resume(h)

    def set_limits(self, h: lt.torrent_handle, down: int, up: int) -> None:
        """Per-torrent limits in bytes/s; 0 = no limit (the global limits still apply)."""
        h.set_download_limit(down or -1)
        h.set_upload_limit(up or -1)
        self.save_resume(h)

    def request_stats(self) -> None:
        """Ask for a session_stats_alert (updates dht_nodes on the next pump)."""
        self.ses.post_session_stats()

    def statuses(self, cached: bool = False) -> list[lt.torrent_status]:
        """Every torrent's status, asked for now.

        cached: for a view refreshed on a timer, which must call pump() in
        between. Returns what libtorrent last reported, up to a tick old, and
        asks for what changes by the next call (a state_update_alert), so
        torrents that didn't change cost nothing."""
        if not cached:
            return [h.status() for h in self.handles.values() if h.is_valid()]
        out = self._current_statuses()
        self._fresh.clear()
        self.ses.post_torrent_updates(LIST_FLAGS)
        return out

    def _current_statuses(self) -> list[lt.torrent_status]:
        out = []
        for key, h in self.handles.items():
            if not h.is_valid():
                continue
            st = self._status.get(key)
            if st is None or st.handle != h:  # new, re-keyed, or just changed by us
                st = self._status[key] = h.status(LIST_FLAGS)
                self._fresh.add(key)
            out.append(st)
        return out

    def shutdown(self, timeout: float = 10.0, on_move: Callable[[], None] = lambda: None) -> None:
        """Pause, flush resume data for every torrent, save DHT state.

        Files being moved get all the time they need, however long that is: the
        resume file says where they are only once they have arrived, and
        libtorrent wouldn't let the process end before that anyway. Meanwhile
        on_move() is called several times a second. The timeout is for the rest."""
        self.ses.pause()
        self.save_all()
        deadline = time.monotonic() + timeout
        while self.is_moving() or (self._pending_saves > 0 and time.monotonic() < deadline):
            if self.is_moving():
                on_move()
                deadline = time.monotonic() + timeout
            self.pump(0.1)
        # The 2.0 Python bindings have no session_state(); save_state() writes
        # the same bencoded layout that read_session_params() loads.
        state = self.ses.save_state(lt.save_state_flags_t.save_dht_state)
        self._write_atomically(self.session_file, lt.bencode(state), self.session_file.name)


# -- offline helpers (no session needed) --------------------------------
def saved_torrents(state_dir: Path) -> list[tuple[str, lt.add_torrent_params]]:
    out = []
    for stem, files in resume_files(state_dir / "torrents").items():
        try:
            out.append((stem, read_resume(files)[1]))
        except Exception:
            continue
    return out


def saved_complete(state_dir: Path, key: str) -> bool:
    """Was this torrent complete when it was last saved?"""
    for saved, atp in saved_torrents(state_dir):
        if atp.ti is not None and key in (saved, str(atp.ti.info_hashes().v1)):
            return len(atp.have_pieces) == atp.ti.num_pieces() and all(atp.have_pieces)
    return False


def forget(state_dir: Path, prefix: str) -> list[str]:
    """Delete the resume files (and backups) whose info-hash starts with `prefix`."""
    torrents_dir = state_dir / "torrents"
    keys = [k for k in resume_files(torrents_dir) if k.startswith(prefix.lower())]
    for key in keys:
        forget_files(torrents_dir, key)
    return keys

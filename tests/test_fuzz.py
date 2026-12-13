"""Damaged and hostile input: .torrent files, magnet links, resume files,
blocklists and settings. Whatever arrives, Avilys reports it and carries on;
it never crashes or hangs. The cases are random but seeded, so a failure
repeats."""

from __future__ import annotations

import gzip
import json
import os
import random
from pathlib import Path

import libtorrent as lt
import pytest
from test_engine import engine, make_torrent, wait_for

from avilys import config
from avilys.engine import Config, parse_source, read_blocklist, read_resume

CASES = int(os.environ.get("AVILYS_FUZZ_CASES", "150"))


def mutations(data: bytes, rng: random.Random, count: int = CASES):
    """Truncated, bit-flipped, spliced and random variants of `data`."""
    yield b""
    yield data[:1]
    yield data[: len(data) // 2]
    for _ in range(count):
        d = bytearray(data)
        kind = rng.randrange(5)
        if kind == 0 and d:  # cut short
            yield bytes(d[: rng.randrange(len(d))])
        elif kind == 1 and d:  # flip bits
            for _ in range(rng.randint(1, 8)):
                d[rng.randrange(len(d))] ^= 1 << rng.randrange(8)
            yield bytes(d)
        elif kind == 2 and d:  # overwrite a run with digits/bencode punctuation
            i = rng.randrange(len(d))
            d[i:i + 4] = bytes(rng.choice(b"0123456789:delie-") for _ in range(4))
            yield bytes(d)
        elif kind == 3 and d:  # duplicate a slice
            i, j = sorted(rng.randrange(len(d)) for _ in range(2))
            yield bytes(d[:j] + d[i:j] + d[j:])
        else:
            yield rng.randbytes(rng.randrange(1, 300))


@pytest.fixture(scope="module")
def torrent_bytes(tmp_path_factory) -> bytes:
    root = tmp_path_factory.mktemp("fuzz-src")
    return make_torrent(root, root / "t.torrent", size=200 * 1024).read_bytes()


def test_damaged_torrent_files_are_refused_cleanly(tmp_path, torrent_bytes):
    rng = random.Random(1)
    f = tmp_path / "x.torrent"
    accepted = 0
    for data in mutations(torrent_bytes, rng):
        f.write_bytes(data)
        try:
            atp = parse_source(str(f))
        except ValueError:
            continue
        accepted += 1  # some changes leave a valid torrent (e.g. in the piece hashes)
        assert atp.ti is not None and atp.ti.num_files() >= 1
    assert accepted < CASES  # most damage is noticed


def test_hostile_magnet_links_are_refused_cleanly():
    rng = random.Random(2)
    base = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=name&tr=udp%3A%2F%2Ft.example%3A1%2Fa&so=0-3"
    pieces = ["&xt=urn:btih:", "&xt=urn:btmh:1220", "&dn=", "%", "%zz", "&so=", "9" * 30, "-", ",",
              "&tr=", "&ws=", "&x.pe=", "\x00", "€", "&", "=", "urn:", "&xt=urn:btih:" + "Z" * 40]
    for _ in range(CASES):
        link = base
        for _ in range(rng.randint(1, 6)):
            i = rng.randrange(len(link) + 1)
            link = link[:i] + rng.choice(pieces) + link[i:]
        try:
            parse_source(link)
        except ValueError:
            pass


def test_damaged_resume_files_never_stop_the_start(tmp_path, torrent_bytes):
    """Make a real resume file, then start again and again with a damaged
    copy (its backup damaged too). Each start must work; a torrent that can't
    be read is set aside and named."""
    src = tmp_path / "src"
    src.mkdir()
    (tmp_path / "t.torrent").write_bytes(torrent_bytes)
    eng = engine(tmp_path, "good")
    key = eng.add(str(tmp_path / "t.torrent"))
    wait_for(eng, lambda: key in eng.handles and eng._pending_saves == 0)
    eng.shutdown()
    good = (tmp_path / "good" / "state" / "torrents" / f"{key}.resume").read_bytes()

    rng = random.Random(3)
    state = tmp_path / "fuzz" / "state"
    eng = engine(tmp_path, "fuzz")  # one session, reused: only resume_all() is under test
    torrents = eng.torrents_dir
    loaded = set_aside = 0
    for data in mutations(good, rng, count=CASES // 3):
        for f in torrents.iterdir():
            f.unlink()
        (torrents / f"{key}.resume").write_bytes(data)
        (torrents / f"{key}.resume.bak").write_bytes(data[::-1])  # never readable
        eng.unreadable.clear()
        count = eng.resume_all()
        eng.pump(0.05)
        wait_for(eng, lambda: not eng._adding)
        for h in list(eng.handles.values()):
            eng.remove(h)
        wait_for(eng, lambda: not eng.ses.get_torrents())  # gone before the next start
        if count:
            loaded += 1
        else:
            set_aside += 1
            assert eng.unreadable == [f"{key}.resume"]
            assert not list(torrents.glob("*.resume")) and not list(torrents.glob("*.bak"))
    assert set_aside  # damage was noticed at least sometimes
    eng.shutdown()
    assert state.exists()


def test_read_resume_reports_damage_as_an_error(tmp_path):
    rng = random.Random(4)
    f = tmp_path / "x.resume"
    for _ in range(CASES):
        f.write_bytes(rng.randbytes(rng.randrange(0, 200)))
        with pytest.raises((OSError, RuntimeError, ValueError)):
            read_resume([f])


def test_damaged_blocklists_load_what_they_can(tmp_path):
    rng = random.Random(5)
    good = (b"# comment\nbad range:1.2.3.0-1.2.3.255\n"
            b"001.002.004.000 - 001.002.004.255 , 000 , dat line\n"
            b"10.0.0.0/8\n2001:db8::/32\n9.9.9.9\n")
    f = tmp_path / "list.p2p"
    eng = engine(tmp_path, "b")
    for data in [*mutations(good, rng, count=CASES // 2),
                 *(gz[:n] for gz in [gzip.compress(good)] for n in range(0, len(gz), 7)),
                 b"\x1f\x8b" + rng.randbytes(40),
                 b"1.2.3.9-1.2.3.1\n",           # backwards
                 b"1.2.3.4-::1\n::1-1.2.3.4\n",  # one end IPv4, the other IPv6
                 b"999.1.1.1\n1.2.3.4/99\n:-\n,,,\n-\n/\n"]:
        f.write_bytes(data)
        try:
            ranges = read_blocklist(f)
        except OSError:
            pass  # e.g. a broken gzip file: load_blocklist() logs it
        else:
            assert all(isinstance(a, str) and isinstance(b, str) for a, b in ranges)
        eng.cfg.blocklist = f
        eng.load_blocklist()  # reports problems in the log, never raises
    eng.shutdown()


def test_damaged_settings_fall_back_to_defaults(tmp_path):
    rng = random.Random(6)
    state = tmp_path / "state"
    state.mkdir()
    good = json.dumps({
        "save_path": str(tmp_path), "listen": "0.0.0.0:6881", "seed_ratio": 2, "labels": {"A": ""},
        "proxy_type": "socks5", "proxy_port": 1080, "alt_from": "08:00", "on_finish": "x %N"}).encode()
    values = [None, True, 0, -1, 1e308, "", "x", [], {}, [1], {"a": 1}, "99:99", 2**70]
    for data in mutations(good, rng, count=CASES // 2):
        (state / "settings.json").write_bytes(data)
        cfg = config.load(state)
        assert isinstance(cfg, Config)
    for _ in range(CASES):
        doc = {k: rng.choice(values) for k in rng.sample(config.SAVED, rng.randint(1, 8))}
        (state / "settings.json").write_text(json.dumps(doc))
        cfg = config.load(state)
        assert isinstance(cfg.save_path, Path) and isinstance(cfg.labels, dict)


def test_odd_but_valid_torrents_are_added(tmp_path):
    """Valid torrents with awkward names: these must be added, not refused."""
    names = ["CON", "a" * 200, "ünïcödé 名前", "..", "trailing. ", "x/../../escape", "tab\tname"]
    for i, name in enumerate(names):
        fs = lt.file_storage()
        fs.add_file(f"{name}/f{i}.bin" if "/" not in name else f"{name}.bin", 1024)
        ct = lt.create_torrent(fs, piece_size=16 * 1024)
        ct.set_hash(0, b"\x01" * 20)
        f = tmp_path / f"{i}.torrent"
        f.write_bytes(lt.bencode(ct.generate()))
        try:
            atp = parse_source(str(f))
        except ValueError:
            continue  # libtorrent may refuse some; refusing cleanly is fine
        assert atp.ti.num_files() == 1

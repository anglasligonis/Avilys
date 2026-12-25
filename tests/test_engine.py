"""End-to-end tests: two real libtorrent sessions on loopback, one seeding
and one downloading. No internet needed (DHT, LSD and UPnP are off)."""

from __future__ import annotations

import errno
import os
import time
from dataclasses import replace
from pathlib import Path

import libtorrent as lt
import pytest

from avilys import engine as engine_mod
from avilys.engine import UTP_SOCKET, Config, Engine, forget, is_stopped, parse_source, saved_torrents


def make_torrent(src_dir: Path, out: Path, size: int = 3 * 1024 * 1024) -> Path:
    payload = src_dir / "payload.bin"
    payload.write_bytes(os.urandom(size))
    fs = lt.file_storage()
    lt.add_files(fs, str(payload))
    ct = lt.create_torrent(fs, piece_size=64 * 1024)
    lt.set_piece_hashes(ct, str(src_dir))
    out.write_bytes(lt.bencode(ct.generate()))
    return out


def engine(tmp: Path, name: str, **overrides) -> Engine:
    cfg = Config(
        state_dir=tmp / name / "state",
        save_path=tmp / name / "data",
        listen="127.0.0.1:0",
        dht=False,
        lsd=False,
        port_mapping=False,
        **{"allow_local_network": True, **overrides},
    )
    return Engine(cfg)


def wait_for(eng: Engine, cond, timeout: float = 30.0, others=()) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for e in (eng, *others):
            e.pump(0.1)
        if cond():
            return
    from conftest import trace_report

    raise AssertionError(f"timed out; events: {list(eng.events)}\nwhat the engines saw:\n{trace_report()}")


def transfer(tmp: Path, **overrides) -> int:
    """Seed a 3 MiB file to a second session; return the OR of the
    peer_info flags seen on the leecher's connections."""
    seed_dir = tmp / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, tmp / "t.torrent")

    # Throttle the seeder so the connection lives long enough to inspect.
    # Loopback peers are normally exempt from rate limits, so put every
    # address in the global (limited) peer class.
    seeder = engine(tmp, "seeder", upload_limit=1024 * 1024, **overrides)
    everyone = lt.ip_filter()
    everyone.add_rule("0.0.0.0", "255.255.255.255", 1 << seeder.ses.global_peer_class_id)
    seeder.ses.set_peer_class_filter(everyone)
    leecher = engine(tmp, "leecher", **overrides)
    seeder.add(str(tfile), reuse_existing=True)
    leecher.add(str(tfile))
    wait_for(seeder, lambda: seeder.handles and leecher.handles, others=[leecher])
    wait_for(seeder, lambda: seeder.statuses()[0].is_seeding, others=[leecher])

    (lh,) = leecher.handles.values()
    lh.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    seen = 0

    def done() -> bool:
        nonlocal seen
        for p in lh.get_peer_info():
            seen |= int(p.flags)
        return leecher.statuses()[0].is_seeding

    wait_for(leecher, done, others=[seeder])

    got = (Path(lh.status().save_path) / "payload.bin").read_bytes()
    assert got == (seed_dir / "payload.bin").read_bytes()
    assert seeder.statuses()[0].total_payload_upload > 0  # the seeder really seeded
    leecher.shutdown()
    seeder.shutdown()
    return seen


ENCRYPTED = int(lt.peer_info.rc4_encrypted) | int(lt.peer_info.plaintext_encrypted)


def test_download_over_tcp_and_utp(tmp_path):
    transfer(tmp_path)


def test_download_utp_only(tmp_path):
    # TCP is off on both ends, so the transfer can only have used uTP,
    # which also checks our hardcoded UTP_SOCKET bit (the GUI's "Transport").
    assert transfer(tmp_path, tcp=False) & UTP_SOCKET


def test_tcp_only_has_no_utp_flag(tmp_path):
    flags = transfer(tmp_path, utp=False)
    assert flags and not flags & UTP_SOCKET


def test_required_encryption_is_rc4(tmp_path):
    flags = transfer(tmp_path, encryption="require")
    assert flags & int(lt.peer_info.rc4_encrypted)


def test_disabled_encryption_is_plaintext(tmp_path):
    flags = transfer(tmp_path, encryption="disable")
    assert flags and not flags & ENCRYPTED


def test_resume_data_survives_restart(tmp_path):
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=256 * 1024)

    first = engine(tmp_path, "a")
    first.add(str(tfile), reuse_existing=True)
    wait_for(first, lambda: first.handles and first.statuses()[0].is_seeding)
    first.shutdown()
    first = None  # release the session before reopening the same state dir

    saved = saved_torrents(tmp_path / "a" / "state")
    assert len(saved) == 1 and saved[0][1].ti.name() == "payload.bin"

    second = engine(tmp_path, "a")
    assert second.resume_all() == 1
    wait_for(second, lambda: second.handles and second.statuses()[0].is_seeding)
    second.shutdown()

    key = saved[0][0]
    assert forget(tmp_path / "a" / "state", key[:8]) == [key]
    assert saved_torrents(tmp_path / "a" / "state") == []


def test_magnet_is_saved_before_metadata(tmp_path):
    eng = engine(tmp_path, "m")
    ih = "c9e15763f722f23e98a29decdfae341b98d53056"
    eng.add(f"magnet:?xt=urn:btih:{ih}&dn=test")
    wait_for(eng, lambda: (tmp_path / "m" / "state" / "torrents" / f"{ih}.resume").exists())
    eng.shutdown()


def test_bad_source_rejected(tmp_path):
    eng = engine(tmp_path, "x")
    with pytest.raises(ValueError):
        eng.add(str(tmp_path / "missing.torrent"))


def test_alerts_for_removed_torrents_are_harmless(tmp_path):
    """Removing a torrent before its pending alerts are handled must not
    break alert processing (seen when a torrent is removed as it finishes)."""
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=256 * 1024)
    eng = engine(tmp_path, "a")
    eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)
    (h,) = eng.handles.values()
    h.force_recheck()  # queues more alerts for this torrent...
    eng.remove(h)      # ...which arrive after it is gone
    eng.pump(1.0)
    eng.pump(0.5)
    assert eng.handles == {}
    assert list((tmp_path / "a" / "state" / "torrents").glob("*.resume")) == []
    eng.shutdown()


def test_a_failed_resume_save_does_not_stop_other_events(tmp_path, monkeypatch):
    """Writing a resume file can fail (a full disk, say). That must not stop
    the alert loop, which would drop the rest of the alerts and, in terminal
    mode, end Avilys without saving. The save is tried again later."""
    eng = engine(tmp_path, "a")
    state = tmp_path / "a" / "state"
    disk_full = True

    def full_open(path, mode="r", *args, **kwargs):  # resume and session files don't fit
        if disk_full and "w" in mode and Path(path).suffix == ".tmp":
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        return open(path, mode, *args, **kwargs)

    monkeypatch.setattr(engine_mod, "open", full_open, raising=False)
    first = eng.add("magnet:?xt=urn:btih:" + "1" * 40 + "&dn=one")
    second = eng.add("magnet:?xt=urn:btih:" + "2" * 40 + "&dn=two")
    wait_for(eng, lambda: {first, second} <= eng.handles.keys() and eng._pending_saves == 0)
    assert any("couldn't save one" in e for e in eng.events)
    assert list(eng.torrents_dir.iterdir()) == []  # no .resume, and no half-written .tmp

    disk_full = False  # space again: the periodic save catches up
    eng.save_all()
    wait_for(eng, lambda: {f.name for f in eng.torrents_dir.iterdir()}
             == {f"{first}.resume", f"{second}.resume"})

    disk_full = True  # shutting down on a full disk still finishes
    eng.shutdown()
    assert not (state / "session.dat").exists() and not (state / "session.tmp").exists()
    assert any("couldn't save session.dat" in e for e in eng.events)


def test_removing_a_torrent_leaves_no_empty_folders(tmp_path):
    """A magnet waits in a private folder until its file list arrives; a
    multi-file torrent gets a folder Avilys names. Removing the torrent, or
    cancelling a magnet's file picker, deletes those if empty. Folders with
    files, the save folders themselves, and folders the user picked, stay."""
    save, staging = tmp_path / "a" / "data", tmp_path / "unfinished"
    eng = engine(tmp_path, "a", incomplete_dir=staging)
    folders = lambda: sorted(p.name for p in (*save.iterdir(), *staging.iterdir()))  # noqa: E731

    # A magnet that never got its file list
    key = eng.add("magnet:?xt=urn:btih:" + "3" * 40 + "&dn=nothing")
    wait_for(eng, lambda: key in eng.handles)
    assert len(folders()) == 1 and folders()[0].startswith("Avilys-")  # in the unfinished folder
    eng.remove(eng.handles[key])
    wait_for(eng, lambda: folders() == [])

    # A finished download: removed with its files, its folders go too
    src = tmp_path / "src"
    src.mkdir()
    tfile = make_torrent(src, tmp_path / "t.torrent", size=64 * 1024)
    key = eng.add(str(tfile))
    # Started, not just added: a recheck asked for before that is dropped
    wait_for(eng, lambda: key in eng.handles
             and eng.handles[key].status().state == lt.torrent_status.states.downloading
             and not eng.handles[key].status().flags & lt.torrent_flags.paused)
    h = eng.handles[key]
    (Path(h.status().save_path) / "payload.bin").write_bytes((src / "payload.bin").read_bytes())
    h.force_recheck()
    wait_for(eng, lambda: eng.handles[key].status().is_seeding
             and Path(h.status().save_path) == save)  # moved out of the unfinished folder
    assert folders() == ["payload.bin"]
    eng.remove(h, delete_files=True)
    wait_for(eng, lambda: folders() == [])
    assert save.is_dir() and staging.is_dir()  # the save folders themselves, never

    # Removed without deleting files: the files and their folder stay
    other = tmp_path / "src2"
    other.mkdir()
    tfile = make_torrent(other, tmp_path / "t2.torrent", size=64 * 1024)
    key = eng.add(str(tfile))
    wait_for(eng, lambda: key in eng.handles)
    h = eng.handles[key]
    folder = Path(h.status().save_path)
    (folder / "payload.bin").write_bytes((other / "payload.bin").read_bytes())
    eng.remove(h)
    eng.pump(0.5)
    eng.pump(0.5)
    assert (folder / "payload.bin").exists()

    # A folder the user chose stays even when it is empty
    mine = tmp_path / "mine"
    key = eng.add("magnet:?xt=urn:btih:" + "4" * 40 + "&dn=mine", mine, reuse_existing=True)
    wait_for(eng, lambda: key in eng.handles)
    eng.remove(eng.handles[key])
    eng.pump(0.5)
    eng.pump(0.5)
    assert mine.is_dir()
    eng.shutdown()


def seeding_pair(tmp_path, size=2 * 1024 * 1024, files=None):
    """A seeder with a finished torrent and an empty leecher, both on loopback."""
    seed_dir = tmp_path / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    if files:
        folder = seed_dir / "pack"
        folder.mkdir()
        for name, n in files.items():
            (folder / name).write_bytes(os.urandom(n))
        fs = lt.file_storage()
        lt.add_files(fs, str(folder))
        ct = lt.create_torrent(fs)
        lt.set_piece_hashes(ct, str(seed_dir))
        tfile = tmp_path / "t.torrent"
        tfile.write_bytes(lt.bencode(ct.generate()))
    else:
        tfile = make_torrent(seed_dir, tmp_path / "t.torrent", size=size)
    seeder = engine(tmp_path, "seeder")
    leecher = engine(tmp_path, "leecher")
    seeder.add(str(tfile), reuse_existing=True)
    wait_for(seeder, lambda: seeder.handles and seeder.statuses()[0].is_seeding)
    return seeder, leecher, tfile


def test_magnet_waits_for_file_choice(tmp_path):
    seeder, leecher, tfile = seeding_pair(
        tmp_path, files={"keep.bin": 300_000, "skip.bin": 300_000})
    magnet = lt.make_magnet_uri(lt.torrent_info(str(tfile)))
    key = leecher.add_params(lt.parse_magnet_uri(magnet), choose_files=True)
    wait_for(leecher, lambda: leecher.handles, others=[seeder])
    leecher.handles[key].connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(leecher, lambda: key in leecher.files_ready, others=[seeder])

    h = leecher.handles[key]
    assert set(h.get_file_priorities()) == {0}  # nothing downloads until chosen
    fs = h.torrent_file().files()
    keep = next(i for i in range(fs.num_files()) if fs.file_path(i).endswith("keep.bin"))
    leecher.choose_files(h, [4 if i == keep else 0 for i in range(fs.num_files())])
    wait_for(leecher, lambda: leecher.statuses()[0].is_finished, others=[seeder])
    pack = Path(h.status().save_path) / "pack"
    assert (pack / "keep.bin").stat().st_size == 300_000
    skipped = pack / "skip.bin"
    assert not skipped.exists() or skipped.stat().st_size < 300_000 or not any(skipped.read_bytes())
    leecher.shutdown()
    seeder.shutdown()


def test_seeding_time_limit_stops_seeding(tmp_path):
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    eng = engine(tmp_path, "a", seed_hours=1 / 3600)  # one second
    eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)

    def stopped():
        eng.enforce_seeding_limits()
        st = eng.statuses()[0]
        return bool(st.flags & lt.torrent_flags.paused) and not st.flags & lt.torrent_flags.auto_managed

    wait_for(eng, stopped, timeout=15)
    eng.shutdown()


@pytest.mark.parametrize("limit", [{"seed_ratio": 0.0}, {"seed_hours": 1 / 3600}])
def test_seeding_limits_apply_with_skipped_files(tmp_path, limit):
    """libtorrent calls a torrent with skipped files "finished", never "seeding"."""
    seeder, leecher, tfile = seeding_pair(tmp_path, files={"keep.bin": 1_000_000, "skip.bin": 1_000_000})
    leecher.apply_config(replace(leecher.cfg, **limit))
    atp = parse_source(str(tfile))
    fs = atp.ti.files()
    atp.file_priorities = [0 if "skip" in fs.file_path(i) else 4 for i in range(fs.num_files())]
    key = leecher.add_params(atp)
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    h = leecher.handles[key]
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))

    def stopped():
        leecher.enforce_seeding_limits()
        return is_stopped(h.status())

    wait_for(leecher, stopped, others=[seeder])
    st = h.status()
    assert st.is_finished and not st.is_seeding  # it has the chosen file, not the whole torrent
    leecher.shutdown()
    seeder.shutdown()


def test_seeding_limits_leave_a_file_choice_alone(tmp_path):
    """With no files chosen yet a torrent counts as finished; stopping it then
    would keep it from ever downloading."""
    seeder, leecher, tfile = seeding_pair(tmp_path, files={"a.bin": 300_000, "b.bin": 300_000})
    leecher.apply_config(replace(leecher.cfg, seed_ratio=0.0))
    key = leecher.add_params(lt.parse_magnet_uri(lt.make_magnet_uri(lt.torrent_info(str(tfile)))), choose_files=True)
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    h = leecher.handles[key]
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))

    def ready():
        leecher.enforce_seeding_limits(leecher.statuses(cached=True))
        return key in leecher.files_ready

    wait_for(leecher, ready, others=[seeder])
    leecher.enforce_seeding_limits()
    assert not is_stopped(h.status())
    leecher.choose_files(h, [4] * h.torrent_file().num_files())

    def stopped():
        leecher.enforce_seeding_limits(leecher.statuses(cached=True))
        return is_stopped(h.status())

    wait_for(leecher, stopped, others=[seeder])
    assert h.status().is_seeding  # stopped only once it had everything
    leecher.shutdown()
    seeder.shutdown()


def test_queue_limits_reach_libtorrent(tmp_path):
    eng = engine(tmp_path, "q", active_downloads=7, active_seeds=-1)
    s = eng.ses.get_settings()
    assert (s["active_downloads"], s["active_seeds"], s["active_limit"]) == (7, -1, -1)


def test_watch_folder_adds_and_marks_files(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "WATCH_SETTLE", 0.0)
    watch = tmp_path / "watch"
    watch.mkdir()
    (tmp_path / "src").mkdir()
    make_torrent(tmp_path / "src", watch / "good.torrent", size=64 * 1024)
    (watch / "broken.torrent").write_bytes(b"not bencoded")
    eng = engine(tmp_path, "w", watch_dir=watch)
    assert eng.scan_watch_dir() == ["payload.bin"]
    assert sorted(p.name for p in watch.iterdir()) == ["broken.torrent.invalid", "good.torrent.added"]
    assert eng.scan_watch_dir() == []  # each file is picked up once
    wait_for(eng, lambda: eng.handles)
    eng.shutdown()


def test_watch_folder_waits_for_a_file_still_being_copied(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: clock[0])
    watch = tmp_path / "watch"
    watch.mkdir()
    (tmp_path / "src").mkdir()
    data = make_torrent(tmp_path / "src", tmp_path / "t.torrent", size=64 * 1024).read_bytes()
    eng = engine(tmp_path, "w", watch_dir=watch)
    target = watch / "slow.torrent"
    for part in (data[:50], data[:100]):  # it grows: the wait starts over
        target.write_bytes(part)
        assert eng.scan_watch_dir() == []
        clock[0] += engine_mod.WATCH_SETTLE - 1
        assert eng.scan_watch_dir() == []
        assert target.exists()
    target.write_bytes(data)
    assert eng.scan_watch_dir() == ["payload.bin"]
    assert [p.name for p in watch.iterdir()] == ["slow.torrent.added"]

    target.write_bytes(data[:100])  # this one never gets any further
    eng.scan_watch_dir()
    clock[0] += engine_mod.WATCH_SETTLE
    assert eng.scan_watch_dir() == []
    assert sorted(p.name for p in watch.iterdir()) == ["slow.torrent.added", "slow.torrent.invalid"]


def test_watch_folder_keeps_a_torrent_whose_save_folder_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "WATCH_SETTLE", 0.0)
    watch = tmp_path / "watch"
    watch.mkdir()
    (tmp_path / "src").mkdir()
    make_torrent(tmp_path / "src", watch / "good.torrent", size=64 * 1024)
    eng = engine(tmp_path, "w", watch_dir=watch)
    good = eng.cfg
    drive = tmp_path / "drive"
    drive.write_text("a file, so no folder can be made in it")
    eng.cfg = replace(good, save_path=drive / "downloads")
    assert eng.scan_watch_dir() == eng.scan_watch_dir() == []
    assert [p.name for p in watch.iterdir()] == ["good.torrent"]
    assert sum("watch folder" in e for e in eng.events) == 1  # said once, not at every scan
    eng.cfg = good  # the drive is back
    assert eng.scan_watch_dir() == ["payload.bin"]
    wait_for(eng, lambda: eng.handles)
    eng.shutdown()


def test_move_sequential_and_per_torrent_limits(tmp_path):
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    eng = engine(tmp_path, "a")
    eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)
    (h,) = eng.handles.values()

    eng.set_sequential(h, True)
    assert h.flags() & lt.torrent_flags.sequential_download
    eng.set_limits(h, 100 * 1024, 50 * 1024)
    assert (h.download_limit(), h.upload_limit()) == (100 * 1024, 50 * 1024)
    eng.set_limits(h, 0, 0)
    assert h.download_limit() <= 0 and h.upload_limit() <= 0

    target = tmp_path / "elsewhere"
    eng.move(h, target)
    wait_for(eng, lambda: Path(h.status().save_path) == target.resolve())
    assert (Path(h.status().save_path) / "payload.bin").exists()
    assert not (data / "payload.bin").exists()
    eng.shutdown()


def throttle(eng):
    """Rate limits normally skip loopback peers; make them apply."""
    everyone = lt.ip_filter()
    everyone.add_rule("0.0.0.0", "255.255.255.255", 1 << eng.ses.global_peer_class_id)
    eng.ses.set_peer_class_filter(everyone)


def test_unfinished_downloads_use_their_own_folder(tmp_path):
    seed_dir = tmp_path / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, tmp_path / "t.torrent", size=1024 * 1024)
    seeder = engine(tmp_path, "seeder", upload_limit=256 * 1024)
    throttle(seeder)
    seeder.add(str(tfile), reuse_existing=True)
    wait_for(seeder, lambda: seeder.handles and seeder.statuses()[0].is_seeding)

    staging, final, later = tmp_path / "unfinished", tmp_path / "leecher" / "data", tmp_path / "films"
    leecher = engine(tmp_path, "leecher", incomplete_dir=staging)
    key = leecher.add(str(tfile))
    wait_for(leecher, lambda: leecher.handles, others=[seeder])
    h = leecher.handles[key]
    stage = Path(h.status().save_path)
    assert stage == staging.resolve() and leecher.destination(h) == final.resolve()
    # "Move to" on an unfinished download only changes where it will end up
    leecher.move(h, later)
    moved_to = leecher.destination(h)
    assert Path(h.status().save_path) == stage and moved_to == later.resolve()

    # The destination is kept in the resume file, so it survives a restart
    resume = tmp_path / "leecher" / "state" / "torrents" / f"{key}.resume"
    wait_for(leecher, lambda: resume.exists() and b"avilys-destination" in resume.read_bytes())
    leecher.shutdown()
    leecher = None
    leecher = engine(tmp_path, "leecher", incomplete_dir=staging)
    assert leecher.resume_all() == 1
    wait_for(leecher, lambda: leecher.handles, others=[seeder])
    h = leecher.handles[key]
    assert leecher.destination(h) == moved_to

    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(leecher, lambda: (moved_to / "payload.bin").exists() and h.status().save_path == str(moved_to),
             others=[seeder])
    assert (moved_to / "payload.bin").read_bytes() == (seed_dir / "payload.bin").read_bytes()
    assert not (stage / "payload.bin").exists()
    wait_for(leecher, lambda: b"avilys-destination" not in resume.read_bytes())
    leecher.shutdown()
    seeder.shutdown()


def test_finished_files_already_in_the_save_folder_stay_there(tmp_path):
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    eng = engine(tmp_path, "a", incomplete_dir=tmp_path / "unfinished")
    eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)
    assert eng.statuses()[0].save_path == str(data)
    eng.shutdown()


def test_reachable_from_outside(tmp_path):
    eng = engine(tmp_path, "r")
    assert eng.reachable() is None                    # nothing known yet
    eng._note_connections(incoming=False, peers=4, now=1000.0)
    assert eng.reachable(now=1060.0) is None          # give it a few minutes
    assert eng.reachable(now=1000.0 + 181) is False   # peers, but none came to us
    eng._note_connections(incoming=False, peers=0, now=1200.0)
    assert eng.reachable(now=5000.0) is None          # no peers: nothing to judge by
    eng._note_connections(incoming=True, peers=3, now=5000.0)
    assert eng.reachable() is True
    # The real counters replace what we fed in: nobody has connected to this session
    def counted():
        eng.request_stats()
        return eng.incoming is False

    wait_for(eng, counted)
    assert eng.reachable() is None
    eng.shutdown()


def assert_same_file(got: Path, want: Path, piece: int = 64 * 1024) -> None:
    """Compare two files, saying which pieces differ instead of dumping them."""
    a, b = got.read_bytes(), want.read_bytes()
    assert len(a) == len(b), f"{got.name}: {len(a)} bytes, expected {len(b)}"
    bad = [i // piece for i in range(0, len(b), piece) if a[i:i + piece] != b[i:i + piece]]
    empty = [i for i in bad if not any(a[i * piece:(i + 1) * piece])]
    assert not bad, f"{got.name}: pieces {bad} differ (all zeros: {empty})"


def blocked_download(tmp_path, name="e"):
    """A download that can't be written: a folder sits where its file belongs.
    Linux notices when it checks the files, Windows when the first data arrives,
    so a seeder supplies some. Returns the engine, the folder and the seeder."""
    seed_dir = tmp_path / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, tmp_path / "t.torrent", size=256 * 1024)
    seeder = engine(tmp_path, "seeder")
    seeder.add(str(tfile), reuse_existing=True)
    wait_for(seeder, lambda: seeder.handles and seeder.statuses()[0].is_seeding)
    eng = engine(tmp_path, name)
    blocker = eng.cfg.save_path / "payload.bin"
    blocker.mkdir()
    key = eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles, others=[seeder])
    eng.handles[key].connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    return eng, blocker, seeder


def test_error_stops_a_torrent_and_trying_again_recovers(tmp_path):
    from avilys import display
    from avilys.engine import has_error

    eng, blocker, seeder = blocked_download(tmp_path)
    # The status can show the stop a moment before the event naming the file is read
    wait_for(eng, lambda: has_error(eng.statuses()[0]) and eng.error_file(eng.statuses()[0]), others=[seeder])
    st = eng.statuses()[0]
    assert eng.error_text(st) and display.state_name(st) == "error"
    assert eng.error_file(st) == "payload.bin"
    # Linux fails checking the files (an error state: paused). Windows fails
    # writing, which libtorrent answers by quietly not downloading any more.
    assert st.flags & lt.torrent_flags.paused or st.flags & lt.torrent_flags.upload_mode

    blocker.rmdir()  # the user fixes the problem...
    (h,) = eng.handles.values()
    eng.resume(h)    # ...and tries again
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(eng, lambda: h.status().is_seeding, others=[seeder])
    assert eng.error_text(h.status()) == "" and not has_error(h.status())
    eng.shutdown()
    seeder.shutdown()
    assert_same_file(blocker, tmp_path / "seeder" / "data" / "payload.bin")


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full, a file that refuses writes")
def test_write_error_while_downloading_recovers(tmp_path):
    """The other way to fail: the files check out, then writing fails mid-download."""
    from avilys.engine import has_error

    seed_dir = tmp_path / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, tmp_path / "t.torrent", size=512 * 1024)
    seeder = engine(tmp_path, "seeder")
    seeder.add(str(tfile), reuse_existing=True)
    wait_for(seeder, lambda: seeder.handles and seeder.statuses()[0].is_seeding)
    eng = engine(tmp_path, "e")
    target = eng.cfg.save_path / "payload.bin"
    os.symlink("/dev/full", target)
    key = eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles, others=[seeder])
    h = eng.handles[key]
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(eng, lambda: has_error(h.status()), others=[seeder])
    assert h.status().state == lt.torrent_status.states.downloading and eng.error_text(h.status())

    target.unlink()
    eng.resume(h)
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(eng, lambda: h.status().is_seeding, others=[seeder])
    assert target.read_bytes() == (seed_dir / "payload.bin").read_bytes()
    eng.shutdown()
    seeder.shutdown()


def test_failed_write_that_only_stops_the_download_is_an_error_too(tmp_path):
    """A full disk or a folder we may not write to doesn't put the torrent in
    libtorrent's error state: it just stops downloading ("upload mode"). That
    must still show as an error, with the reason, and be retryable."""
    resource = pytest.importorskip("resource")  # not on Windows; the folder test covers it there
    import signal

    from avilys import display
    from avilys.engine import describe_error, error_text, has_error

    seed_dir = tmp_path / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, tmp_path / "t.torrent", size=512 * 1024)
    seeder = engine(tmp_path, "seeder")
    seeder.add(str(tfile), reuse_existing=True)
    wait_for(seeder, lambda: seeder.handles and seeder.statuses()[0].is_seeding)
    eng = engine(tmp_path, "e")
    key = eng.add(str(tfile))
    wait_for(eng, lambda: eng.handles, others=[seeder])
    h = eng.handles[key]

    # Stand in for a full disk: this process may not write files past 64 KiB.
    old_signal = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024, limit[1]))
    try:
        h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
        wait_for(eng, lambda: has_error(h.status()) and key in eng.disk_errors, others=[seeder])
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limit)
        signal.signal(signal.SIGXFSZ, old_signal)
    st = h.status()
    assert display.state_name(st) == "error" and eng.error_text(st)
    # Nearly always the quiet kind. Now and then the size limit trips some other
    # disk operation first and libtorrent sets a real error; both must recover.
    if not st.errc.value():
        assert st.flags & lt.torrent_flags.upload_mode
        assert eng.error_text(st) == describe_error(*eng.disk_errors[key])  # the failed write explains it
        assert "too large" in eng.error_text(st).lower()
        assert error_text(st) == "Couldn't write to the save folder"  # without the reason, e.g. after a restart

    eng.resume(h)
    assert key not in eng.disk_errors
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(eng, lambda: h.status().is_seeding, others=[seeder])
    assert not has_error(h.status())
    assert (Path(h.status().save_path) / "payload.bin").read_bytes() == (seed_dir / "payload.bin").read_bytes()
    eng.shutdown()
    seeder.shutdown()


def test_errors_are_described_plainly():
    import errno

    from avilys.engine import describe_error

    assert describe_error(errno.ENOSPC, "system", "No space left on device", windows=False) == "The disk is full"
    assert describe_error(112, "system", "There is not enough space on the disk", windows=True) == "The disk is full"
    assert describe_error(errno.EACCES, "generic", "Permission denied", windows=True) == \
        "Avilys isn't allowed to write to the save folder"
    assert describe_error(5, "system", "Access is denied", windows=True) == \
        "Avilys isn't allowed to write to the save folder"
    assert describe_error(errno.ENOENT, "system", "No such file or directory", windows=False) == "Files are missing"
    # Windows code 112 means something else elsewhere: don't guess
    assert describe_error(112, "system", "host is down", windows=False) == "Host is down"
    assert describe_error(7, "libtorrent", "", windows=False) == "Error 7"


def what_others_see(tmp_path, name, **overrides):
    """Download from a seeder and announce to a tracker; return the client
    names and peer-id prefixes the seeder saw, and the tracker's User-Agents."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    agents = []

    class Tracker(BaseHTTPRequestHandler):
        def do_GET(self):
            agents.append(self.headers.get("User-Agent"))
            body = lt.bencode({"interval": 1800, "peers": b""})
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    tracker = HTTPServer(("127.0.0.1", 0), Tracker)
    threading.Thread(target=tracker.serve_forever, daemon=True).start()

    root = tmp_path / name
    seed_dir = root / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, root / "t.torrent", size=1024 * 1024)
    seeder = engine(root, "seeder", upload_limit=128 * 1024)
    throttle(seeder)  # slow, so the connection lasts long enough to look at
    seeder.add(str(tfile), reuse_existing=True)
    wait_for(seeder, lambda: seeder.handles and seeder.statuses()[0].is_seeding)
    (sh,) = seeder.handles.values()

    leecher = engine(root, "leecher", **overrides)
    key = leecher.add(str(tfile))
    wait_for(leecher, lambda: leecher.handles, others=[seeder])
    h = leecher.handles[key]
    leecher.add_tracker(h, f"http://127.0.0.1:{tracker.server_address[1]}/announce")
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    clients, ids = set(), set()

    def looked():
        for p in sh.get_peer_info():
            pid = bytes.fromhex(str(p.pid))
            if not any(pid):
                continue  # handshake not finished: no peer id or client name yet
            clients.add(p.client.decode(errors="replace") if isinstance(p.client, bytes) else p.client)
            ids.add(pid[:8])
        return agents and leecher.statuses()[0].is_seeding

    wait_for(leecher, looked, others=[seeder])
    leecher.shutdown()
    seeder.shutdown()
    tracker.shutdown()
    tracker.server_close()
    return clients, ids, agents


def test_anonymous_mode_hides_the_client(tmp_path):
    from avilys.engine import FINGERPRINT

    # Normally peers and trackers are told it's Avilys, and the peer id says libtorrent
    clients, ids, agents = what_others_see(tmp_path, "normal")
    assert any(c.startswith("avilys/") for c in clients)
    assert ids == {FINGERPRINT.encode()}
    assert agents and all(a.startswith("avilys/") for a in agents)

    clients, ids, agents = what_others_see(tmp_path, "anonymous", anonymous=True)
    assert clients and not any("avilys" in c.lower() or "libtorrent" in c.lower() for c in clients)
    assert ids and FINGERPRINT.encode() not in ids
    # libtorrent gives trackers a generic name instead of ours
    assert agents and not any("avilys" in (a or "").lower() or "libtorrent" in (a or "").lower() for a in agents)

    # The switch applies while running
    eng = engine(tmp_path, "live")
    assert not eng.ses.get_settings()["anonymous_mode"]
    eng.apply_config(Config(**{**eng.cfg.__dict__, "anonymous": True}))
    s = eng.ses.get_settings()
    assert s["anonymous_mode"] and s["peer_fingerprint"] == ""
    eng.apply_config(Config(**{**eng.cfg.__dict__, "anonymous": False}))
    s = eng.ses.get_settings()
    assert not s["anonymous_mode"] and s["peer_fingerprint"] == FINGERPRINT
    eng.shutdown()


def test_mark_of_the_web_format(tmp_path):
    from avilys.engine import mark_downloaded

    f = tmp_path / "setup.exe"
    f.write_bytes(b"MZ")
    assert not mark_downloaded(f, windows=False)
    # On Windows this is an alternate data stream of the file; elsewhere the
    # same name is an ordinary file, which is enough to check what is written.
    assert mark_downloaded(f, windows=True)
    with open(f"{f}:Zone.Identifier", newline="") as zone:
        assert zone.read() == "[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=about:internet\r\n"
    assert f.read_bytes() == b"MZ"  # the file itself is untouched


def test_mark_of_the_web_does_not_recreate_a_missing_file(tmp_path):
    from avilys.engine import mark_downloaded

    missing = tmp_path / "deleted.exe"
    assert not mark_downloaded(missing, windows=True)
    assert not missing.exists()
    assert not Path(f"{missing}:Zone.Identifier").exists()


def test_finished_files_are_marked_as_downloaded(tmp_path):
    """Every file of a torrent is marked once complete, so Windows warns before
    a downloaded program runs; files not downloaded are left alone."""
    seeder, leecher, tfile = seeding_pair(tmp_path, files={"song.flac": 300_000, "setup.exe": 200_000,
                                                          "skipped.txt": 100_000})
    marked = []
    leecher.marker = lambda path: marked.append(Path(path).name) or True
    atp = lt.add_torrent_params()
    atp.ti = lt.torrent_info(str(tfile))
    fs = atp.ti.files()
    names = [Path(fs.file_path(i)).name for i in range(fs.num_files())]
    atp.file_priorities = [0 if n == "skipped.txt" else 4 for n in names]
    key = leecher.add_params(atp)
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    h = leecher.handles[key]
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(leecher, lambda: h.status().is_finished and {"song.flac", "setup.exe"} <= set(marked),
             others=[seeder])
    assert "skipped.txt" not in marked and not any(n.startswith(".pad") for n in marked)
    leecher.shutdown()
    seeder.shutdown()


@pytest.mark.skipif(os.name != "nt", reason="Mark of the Web is a Windows (NTFS) feature")
def test_downloads_carry_the_mark_of_the_web_on_windows(tmp_path):
    seeder, leecher, tfile = seeding_pair(tmp_path, size=256 * 1024)
    leecher.add(str(tfile))
    wait_for(leecher, lambda: leecher.handles, others=[seeder])
    (h,) = leecher.handles.values()
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    zone = Path(h.status().save_path) / "payload.bin:Zone.Identifier"
    wait_for(leecher, lambda: h.status().is_seeding and os.path.exists(zone), others=[seeder])
    with open(zone) as f:
        assert "ZoneId=3" in f.read()
    leecher.shutdown()
    seeder.shutdown()


# -- resume files: backups and damaged files -----------------------------------
def _saved_magnet(tmp_path, digit: str = "a"):
    """A session that saved one magnet, shut down. Returns (state dir, key)."""
    eng = engine(tmp_path, "r")
    key = eng.add(f"magnet:?xt=urn:btih:{digit * 40}&dn=kept")
    wait_for(eng, lambda: key in eng.handles and eng._pending_saves == 0)
    eng.save_resume(eng.handles[key])  # a second save: the first becomes the backup
    wait_for(eng, lambda: eng._pending_saves == 0)
    eng.shutdown()
    return tmp_path / "r" / "state", key


def test_a_save_keeps_the_previous_resume_file_as_a_backup(tmp_path):
    state, key = _saved_magnet(tmp_path)
    torrents = state / "torrents"
    assert (torrents / f"{key}.resume").is_file() and (torrents / f"{key}.resume.bak").is_file()
    assert not list(torrents.glob("*.tmp"))
    assert [k for k, _ in saved_torrents(state)] == [key]


def test_a_damaged_resume_file_falls_back_to_its_backup(tmp_path):
    state, key = _saved_magnet(tmp_path)
    (state / "torrents" / f"{key}.resume").write_bytes(b"")  # e.g. a power cut on a lying disk
    eng = engine(tmp_path, "r")
    assert eng.resume_all() == 1 and eng.unreadable == []
    wait_for(eng, lambda: key in eng.handles and eng._pending_saves == 0)
    assert any("restored kept from its backup" in e for e in eng.events)
    eng.save_all()  # it is written afresh
    wait_for(eng, lambda: eng._pending_saves == 0)
    assert lt.read_resume_data((state / "torrents" / f"{key}.resume").read_bytes())
    eng.shutdown()


def test_a_save_cut_off_between_the_renames_is_recovered(tmp_path):
    state, key = _saved_magnet(tmp_path)
    (state / "torrents" / f"{key}.resume").unlink()  # only the backup made it
    eng = engine(tmp_path, "r")
    assert eng.resume_all() == 1
    wait_for(eng, lambda: key in eng.handles)
    eng.shutdown()


def test_unreadable_resume_files_are_set_aside_and_reported(tmp_path):
    state, key = _saved_magnet(tmp_path)
    torrents = state / "torrents"
    for name in (f"{key}.resume", f"{key}.resume.bak"):
        (torrents / name).write_bytes(b"not bencode")
    eng = engine(tmp_path, "r")
    assert eng.resume_all() == 0
    assert eng.unreadable == [f"{key}.resume"]
    assert sorted(f.name for f in torrents.iterdir()) == [f"{key}.resume.bak.corrupt", f"{key}.resume.corrupt"]
    eng.shutdown()
    assert engine(tmp_path, "r").resume_all() == 0  # never tried again


def test_removing_a_torrent_also_deletes_its_backup(tmp_path):
    state, key = _saved_magnet(tmp_path)
    eng = engine(tmp_path, "r")
    eng.resume_all()
    wait_for(eng, lambda: key in eng.handles)
    eng.remove(eng.handles[key])
    assert list((state / "torrents").iterdir()) == []
    eng.shutdown()
    assert engine(tmp_path, "r").resume_all() == 0


def test_forget_deletes_the_backup_too(tmp_path):
    state, key = _saved_magnet(tmp_path)
    assert forget(state, key[:8]) == [key]
    assert list((state / "torrents").iterdir()) == []


def test_cached_statuses_follow_changes(tmp_path):
    """The window's list uses statuses(cached=True): libtorrent reports only
    torrents that changed. Changes made through the engine show at once."""
    eng = engine(tmp_path, "c")
    keys = [eng.add(f"magnet:?xt=urn:btih:{d * 40}&dn=t{d}") for d in "123"]
    wait_for(eng, lambda: set(keys) <= eng.handles.keys())
    first = eng.statuses(cached=True)
    assert sorted(st.name for st in first) == ["t1", "t2", "t3"]
    h = eng.handles[keys[0]]
    eng.pause(h)  # shown paused straight away, not a tick later
    (st,) = [st for st in eng.statuses(cached=True) if st.handle == h]
    assert st.flags & lt.torrent_flags.paused

    h.resume()  # behind the engine's back: arrives with the next update
    def resumed():
        (st,) = [st for st in eng.statuses(cached=True) if st.handle == h]
        return not st.flags & lt.torrent_flags.paused
    wait_for(eng, resumed)

    eng.remove(eng.handles[keys[1]])
    assert len(eng.statuses(cached=True)) == 2
    eng.shutdown()


# -- proxy ----------------------------------------------------------------
class Socks5Proxy:
    """Just enough of a SOCKS5 server (RFC 1928/1929, CONNECT only) to see
    what goes through it. Records each sign-in and destination."""

    def __init__(self, user: str = "", password: str = ""):
        import socket
        import threading

        self.user, self.password = user, password
        self.signed_in: list[tuple[str, str]] = []
        self.connects: list[tuple[str, int]] = []
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self._threading = threading
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.server.close()

    def _serve(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            self._threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    @staticmethod
    def _read(sock, n):
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise OSError("closed")
            data += chunk
        return data

    def _handle(self, client):
        import socket
        import struct

        try:
            _, n = self._read(client, 2)
            methods = self._read(client, n)
            if self.user:
                if 2 not in methods:
                    client.sendall(b"\x05\xff")
                    return
                client.sendall(b"\x05\x02")
                _, ulen = self._read(client, 2)
                user = self._read(client, ulen).decode()
                (plen,) = self._read(client, 1)
                password = self._read(client, plen).decode()
                self.signed_in.append((user, password))
                ok = (user, password) == (self.user, self.password)
                client.sendall(b"\x01\x00" if ok else b"\x01\x01")
                if not ok:
                    return
            else:
                client.sendall(b"\x05\x00")
            _, cmd, _, atyp = self._read(client, 4)
            if atyp == 1:
                host = socket.inet_ntoa(self._read(client, 4))
            elif atyp == 3:
                (n,) = self._read(client, 1)
                host = self._read(client, n).decode()
            else:
                host = socket.inet_ntop(socket.AF_INET6, self._read(client, 16))
            (port,) = struct.unpack("!H", self._read(client, 2))
            if cmd != 1:
                client.sendall(b"\x05\x07\x00\x01" + bytes(6))  # command not supported
                return
            self.connects.append((host, port))
            upstream = socket.create_connection((host, port), timeout=10)
            upstream.settimeout(None)
            client.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", 0))
        except OSError:
            client.close()
            return

        def pipe(a, b):
            try:
                while data := a.recv(65536):
                    b.sendall(data)
            except OSError:
                pass
            finally:
                for s in (a, b):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        self._threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        pipe(upstream, client)


@pytest.mark.parametrize("user", ["", "alice"])
def test_peers_connect_through_a_socks5_proxy(tmp_path, user):
    proxy = Socks5Proxy(user, "s3cret")
    seed_dir = tmp_path / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, tmp_path / "t.torrent", size=256 * 1024)
    seeder = engine(tmp_path, "seeder", utp=False)
    leecher = engine(tmp_path, "leecher", utp=False, proxy_type="socks5", proxy_host="127.0.0.1",
                     proxy_port=proxy.port, proxy_user=user, proxy_password="s3cret")
    seeder.add(str(tfile), reuse_existing=True)
    key = leecher.add(str(tfile))
    wait_for(seeder, lambda: seeder.handles and key in leecher.handles
             and seeder.statuses()[0].is_seeding, others=[leecher])
    port = seeder.ses.listen_port()
    leecher.handles[key].connect_peer(("127.0.0.1", port))
    wait_for(leecher, lambda: leecher.statuses()[0].is_seeding, others=[seeder])
    assert ("127.0.0.1", port) in proxy.connects
    if user:
        assert proxy.signed_in and set(proxy.signed_in) == {("alice", "s3cret")}
    leecher.shutdown()
    seeder.shutdown()
    proxy.close()


def test_proxy_settings_reach_libtorrent(tmp_path):
    from avilys.engine import proxy_settings

    base = Config(state_dir=tmp_path, save_path=tmp_path)
    assert proxy_settings(base)["proxy_type"] == int(lt.proxy_type_t.none)
    # Chosen but no address: no proxy (rather than one libtorrent can't reach)
    assert proxy_settings(Config(state_dir=tmp_path, save_path=tmp_path, proxy_type="http"))["proxy_type"] == 0
    s = proxy_settings(Config(state_dir=tmp_path, save_path=tmp_path, proxy_type="http", proxy_host=" proxy.lan ",
                              proxy_port=3128, proxy_user="me", proxy_password="pw", proxy_peers=False))
    assert s["proxy_type"] == int(lt.proxy_type_t.http_pw) and s["proxy_hostname"] == "proxy.lan"
    assert (s["proxy_port"], s["proxy_username"], s["proxy_password"]) == (3128, "me", "pw")
    assert not s["proxy_peer_connections"] and s["proxy_tracker_connections"] and s["proxy_hostnames"]
    # A password without a user name isn't sent
    s = proxy_settings(Config(state_dir=tmp_path, save_path=tmp_path, proxy_type="socks5",
                              proxy_host="h", proxy_password="pw"))
    assert s["proxy_type"] == int(lt.proxy_type_t.socks5) and s["proxy_password"] == ""


def test_trackers_go_through_the_proxy_by_name(tmp_path):
    """The tracker's name is sent to the proxy, not looked up here, and a
    proxy on this computer works with local addresses blocked (the default)."""
    proxy = Socks5Proxy()
    eng = engine(tmp_path, "t", allow_local_network=False, proxy_type="socks5",
                 proxy_host="127.0.0.1", proxy_port=proxy.port)
    eng.add("magnet:?xt=urn:btih:" + "c" * 40 + "&tr=http%3A%2F%2Ftracker.example%3A6969%2Fannounce")
    wait_for(eng, lambda: ("tracker.example", 6969) in proxy.connects, timeout=15)
    eng.shutdown()
    proxy.close()


# -- labels ---------------------------------------------------------------
def test_labels_pick_the_folder_survive_a_restart_and_move_files(tmp_path):
    movies, linux = tmp_path / "Movies", tmp_path / "Linux"
    data = tmp_path / "src"
    data.mkdir()
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    labels = {"Movies": str(movies), "Linux": str(linux), "Misc": ""}
    eng = engine(tmp_path, "l", labels=labels)
    from avilys.engine import parse_source

    key = eng.add_params(parse_source(str(tfile)), label="Movies")
    magnet = eng.add_params(parse_source("magnet:?xt=urn:btih:" + "d" * 40), label="Misc")
    wait_for(eng, lambda: {key, magnet} <= eng.handles.keys() and eng._pending_saves == 0)
    h = eng.handles[key]
    assert Path(h.status().save_path) == movies.resolve()
    # A magnet waits in a private folder until its file list arrives
    assert Path(eng.handles[magnet].status().save_path).parent == eng.cfg.save_path.resolve()
    eng.shutdown()

    eng = engine(tmp_path, "l", labels=labels)
    eng.resume_all()
    wait_for(eng, lambda: {key, magnet} <= eng.handles.keys())
    assert eng.labels == {key: "Movies", magnet: "Misc"}
    h = eng.handles[key]
    assert not eng.set_label(h, "Movies")  # already there: nothing moves
    assert eng.set_label(h, "Linux")  # its own folder: the files follow
    wait_for(eng, lambda: Path(h.status().save_path) == linux.resolve())
    assert not eng.set_label(h, "")  # no label: the files stay
    assert key not in eng.labels and Path(h.status().save_path) == linux.resolve()
    eng.drop_label("Misc")
    assert eng.labels == {}
    wait_for(eng, lambda: eng._pending_saves == 0)
    eng.shutdown()
    eng = engine(tmp_path, "l", labels=labels)
    eng.resume_all()
    wait_for(eng, lambda: {key, magnet} <= eng.handles.keys())
    assert eng.labels == {}
    eng.shutdown()


# -- on finish ------------------------------------------------------------
def test_on_finish_arguments_are_never_a_shell_command():
    from avilys.engine import hook_command

    values = {"name": 'x"; rm -rf ~; echo "$(id)', "path": "/d/a b/x", "folder": "/d/a b", "hash": "ab12",
              "label": ""}
    assert hook_command('notify-send "Done: %N" %F', values, windows=False) == [
        "notify-send", 'Done: x"; rm -rf ~; echo "$(id)', "/d/a b/x"]
    assert hook_command("tool --hash=%I --label=%L 100%%", values, windows=False) == [
        "tool", "--hash=ab12", "--label=", "100%"]
    # Windows paths keep their backslashes
    assert hook_command(r'"C:\Program Files\tool.exe" %D', values, windows=True) == [
        r"C:\Program Files\tool.exe", "/d/a b"]
    with pytest.raises(ValueError):
        hook_command('unbalanced "quote', values, windows=False)


def test_on_finish_runs_once_files_are_in_place(tmp_path):
    import sys

    out = tmp_path / "ran.txt"
    script = tmp_path / "record.py"
    script.write_text("import sys, pathlib\n"
                      f"pathlib.Path({str(out)!r}).open('a').write(repr(sys.argv[1:]) + '\\n')\n")
    command = f'"{sys.executable}" "{script}" "%N" %F %L'
    seed_dir = tmp_path / "seeder" / "data"
    seed_dir.mkdir(parents=True)
    tfile = make_torrent(seed_dir, tmp_path / "t.torrent", size=128 * 1024)
    seeder = engine(tmp_path, "seeder", on_finish=command)  # already complete: runs nothing
    final = tmp_path / "leecher" / "done"
    leecher = engine(tmp_path, "leecher", on_finish=command, incomplete_dir=tmp_path / "leecher" / "partial",
                     labels={"Linux": str(final)})
    seeder.add(str(tfile), reuse_existing=True)
    from avilys.engine import parse_source
    key = leecher.add_params(parse_source(str(tfile)), label="Linux")
    wait_for(seeder, lambda: seeder.handles and key in leecher.handles
             and seeder.statuses()[0].is_seeding, others=[leecher])
    leecher.handles[key].connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(leecher, lambda: out.exists() and out.read_text().count("\n") == 1, others=[seeder])
    name, path, label = eval(out.read_text())
    assert (name, label) == ("payload.bin", "Linux")
    assert Path(path).parent == final.resolve() and Path(path).is_file()  # moved out of partial/
    assert seeder.hooks_run == []
    leecher.shutdown()
    seeder.shutdown()


# -- where downloads go ----------------------------------------------------
def folder_torrent(root: Path, out: Path, name: str = "Album") -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    for f, n in (("a.bin", 40_000), ("b.bin", 30_000)):
        (folder / f).write_bytes(os.urandom(n))
    fs = lt.file_storage()
    lt.add_files(fs, str(folder))
    ct = lt.create_torrent(fs)
    lt.set_piece_hashes(ct, str(root))
    out.write_bytes(lt.bencode(ct.generate()))
    return out


def test_downloads_get_their_own_name_and_never_a_taken_one(tmp_path):
    """No private folder: a download is saved as itself in the save folder, or
    as "name (2)" etc. if that name is taken. What was there is never touched."""
    src = tmp_path / "src"
    (src / "one").mkdir(parents=True)
    single = make_torrent(src / "one", tmp_path / "one.torrent", size=64 * 1024)
    multi = folder_torrent(src / "multi", tmp_path / "multi.torrent")
    save = tmp_path / "a" / "data"
    save.mkdir(parents=True)
    (save / "payload.bin").write_bytes(b"mine")   # the single file's name is taken
    (save / "Album").mkdir()                       # so is the folder's, by an empty folder
    (save / "Album (2)").write_bytes(b"a file")    # and by a file

    eng = engine(tmp_path, "a")
    k1 = eng.add(str(single))
    k2 = eng.add(str(multi))
    wait_for(eng, lambda: {k1, k2} <= eng.handles.keys())
    p1, p2 = (eng.content_path(eng.handles[k]) for k in (k1, k2))
    assert (p1.parent, p1.name) == (save.resolve(), "payload (2).bin")
    assert (p2.parent, p2.name) == (save.resolve(), "Album (3)") and p2.is_dir()
    # Files go in for real: copy the data in and check it
    (save / "payload (2).bin").write_bytes((src / "one" / "payload.bin").read_bytes())
    for f in ("a.bin", "b.bin"):
        (p2 / f).write_bytes((src / "multi" / "Album" / f).read_bytes())
    for k in (k1, k2):
        eng.handles[k].force_recheck()
    wait_for(eng, lambda: all(eng.handles[k].status().is_seeding for k in (k1, k2)))
    assert (save / "payload.bin").read_bytes() == b"mine"
    assert (save / "Album").is_dir() and not any((save / "Album").iterdir())
    assert (save / "Album (2)").read_bytes() == b"a file"
    assert sorted(p.name for p in save.iterdir()) == ["Album", "Album (2)", "Album (3)", "payload (2).bin",
                                                     "payload.bin"]  # no Avilys-… folders
    eng.shutdown()

    # The chosen names survive a restart (libtorrent keeps renamed files)
    eng = engine(tmp_path, "a")
    assert eng.resume_all() == 2
    wait_for(eng, lambda: {k1, k2} <= eng.handles.keys()
             and all(eng.handles[k].status().is_seeding for k in (k1, k2)))
    assert eng.content_path(eng.handles[k2]).name == "Album (3)"

    # Moving: numbered from the torrent's own name. The files are renamed where
    # they are first, so the name must be free in both folders: not "Album"
    # (taken there) nor "Album (2)" (the user's file here). It keeps "Album (3)".
    there = tmp_path / "there"
    (there / "Album").mkdir(parents=True)
    eng.move(eng.handles[k2], there)
    wait_for(eng, lambda: Path(eng.handles[k2].status().save_path) == there.resolve())
    assert eng.content_path(eng.handles[k2]) == there.resolve() / "Album (3)"
    assert not any((there / "Album").iterdir())
    assert (there / "Album (3)" / "a.bin").exists()
    assert (save / "Album (2)").read_bytes() == b"a file"
    # Free in the new folder but the user's file where it is now: keeps its number
    elsewhere = tmp_path / "elsewhere"
    eng.move(eng.handles[k1], elsewhere)
    wait_for(eng, lambda: Path(eng.handles[k1].status().save_path) == elsewhere.resolve())
    assert eng.content_path(eng.handles[k1]) == elsewhere.resolve() / "payload (2).bin"
    assert (save / "payload.bin").read_bytes() == b"mine"
    # Free in both: its own name back
    third = tmp_path / "third"
    eng.move(eng.handles[k1], third)
    wait_for(eng, lambda: Path(eng.handles[k1].status().save_path) == third.resolve())
    assert eng.content_path(eng.handles[k1]) == third.resolve() / "payload.bin"
    eng.shutdown()


def test_a_magnet_moves_to_its_own_name_when_its_files_are_known(tmp_path):
    seeder, leecher, torrent = seeding_pair(tmp_path, files={"a.bin": 65536, "b.bin": 65536})
    save = leecher.cfg.save_path
    (save / "pack").mkdir()  # its name is taken
    magnet = f"magnet:?xt=urn:btih:{lt.torrent_info(str(torrent)).info_hashes().v1}&dn=pack"
    key = leecher.add(magnet)
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    h = leecher.handles[key]
    assert Path(h.status().save_path).name.startswith("Avilys-")  # private until the file list arrives
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(leecher, lambda: h.status().is_seeding and Path(h.status().save_path) == save.resolve(),
             others=[seeder])
    assert leecher.content_path(h) == save.resolve() / "pack (2)"
    assert (save / "pack (2)" / "a.bin").read_bytes() == (seeder.cfg.save_path / "pack" / "a.bin").read_bytes()
    assert not any((save / "pack").iterdir())
    wait_for(leecher, lambda: sorted(p.name for p in save.iterdir()) == ["pack", "pack (2)"],
             others=[seeder])  # the private folder is gone once the move is handled
    # Moved only once finished: renaming files being downloaded into fails on Windows
    events = list(leecher.events)
    finished = next(i for i, e in enumerate(events) if "finished, now seeding" in e)
    moved = next(i for i, e in enumerate(events) if "moved storage" in e)
    assert finished < moved
    leecher.shutdown()
    seeder.shutdown()


def test_a_magnet_waiting_for_a_file_choice_moves_as_soon_as_its_list_arrives(tmp_path):
    """Nothing is written before files are chosen, so it can take its name at once."""
    seeder, leecher, torrent = seeding_pair(tmp_path, files={"a.bin": 65536, "b.bin": 65536})
    save = leecher.cfg.save_path
    (save / "pack").mkdir()
    magnet = f"magnet:?xt=urn:btih:{lt.torrent_info(str(torrent)).info_hashes().v1}"
    key = leecher.add_params(lt.parse_magnet_uri(magnet), choose_files=True)
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    h = leecher.handles[key]
    h.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(leecher, lambda: bool(leecher.files_ready) and Path(h.status().save_path) == save.resolve(),
             others=[seeder])
    assert leecher.content_path(h) == save.resolve() / "pack (2)"
    wait_for(leecher, lambda: sorted(p.name for p in save.iterdir()) == ["pack", "pack (2)"], others=[seeder])
    leecher.shutdown()
    seeder.shutdown()


def test_removing_leaves_the_folders_avilys_did_not_make(tmp_path):
    src = tmp_path / "src"
    multi = folder_torrent(src, tmp_path / "multi.torrent")
    save = tmp_path / "a" / "data"
    eng = engine(tmp_path, "a")
    key = eng.add(str(multi))
    wait_for(eng, lambda: key in eng.handles)
    made = eng.content_path(eng.handles[key])
    assert made == save.resolve() / "Album" and made.is_dir()
    eng.remove(eng.handles[key])  # nothing downloaded yet: its empty folder goes
    wait_for(eng, lambda: not made.exists())
    assert save.is_dir()  # never the save folder itself

    # Reusing a folder the user already has: it stays, even when empty
    mine = tmp_path / "mine"
    (mine / "Album").mkdir(parents=True)
    key = eng.add(str(multi), mine, reuse_existing=True)
    wait_for(eng, lambda: key in eng.handles)
    eng.remove(eng.handles[key])
    eng.pump(0.5)
    eng.pump(0.5)
    assert (mine / "Album").is_dir()
    eng.shutdown()


def test_a_failed_move_is_tried_again(tmp_path, monkeypatch):
    """On Windows a file can be locked for a moment (an antivirus scanning a
    finished download). A move that fails is tried again a few times."""
    monkeypatch.setattr(engine_mod, "MOVE_RETRY_AFTER", 0.3)
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    eng = engine(tmp_path, "a")
    eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)
    (h,) = eng.handles.values()
    there = tmp_path / "there"
    there.mkdir()
    blocker = there / "payload.bin"
    blocker.write_bytes(b"in the way")  # makes the move fail, as a locked file would
    eng._start_move(h, there)
    wait_for(eng, lambda: any("trying again" in e for e in eng.events))
    blocker.unlink()  # the lock is gone
    wait_for(eng, lambda: Path(h.status().save_path) == there)
    assert (there / "payload.bin").stat().st_size == 64 * 1024
    eng.shutdown()


def delay_first_move(monkeypatch, seconds: float = 0.5) -> None:
    """The first try at any move fails as if the file were locked for a moment."""
    start = Engine._start_move

    def slow_start(self, h, folder, attempt=1):
        if attempt > 1:
            return start(self, h, folder, attempt)
        key = engine_mod.key_of(h)
        self._moves[key] = (folder, attempt)
        self._move_retries[key] = time.monotonic() + seconds

    monkeypatch.setattr(Engine, "_start_move", slow_start)


def test_quitting_waits_for_files_being_moved(tmp_path, monkeypatch):
    """The resume file must say where the files went, or the next start
    looks in the old folder and downloads everything again."""
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    eng = engine(tmp_path, "a")
    eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)
    delay_first_move(monkeypatch)
    there = (tmp_path / "there").resolve()
    (h,) = eng.handles.values()
    eng.move(h, there)
    assert eng._moves  # on its way
    waited = []
    eng.shutdown(timeout=0.01, on_move=lambda: waited.append(1))  # the timeout isn't for moves
    assert waited and not eng.is_moving()
    assert (there / "payload.bin").stat().st_size == 64 * 1024
    ((_, saved),) = saved_torrents(eng.cfg.state_dir)
    assert Path(saved.save_path) == there


def test_exit_when_done_waits_for_a_magnets_files_and_command(tmp_path, monkeypatch):
    """A magnet's files leave their private folder when it finishes, and the
    on-finish command runs after that: terminal mode must not quit before."""
    import signal
    import sys

    from avilys import cli

    seeder, leecher, tfile = seeding_pair(tmp_path, files={"a.bin": 300_000, "b.bin": 100_000})
    leecher.shutdown()
    delay_first_move(monkeypatch)
    out, script = tmp_path / "ran.txt", tmp_path / "record.py"
    script.write_text(f"import sys, pathlib\npathlib.Path({str(out)!r}).write_text(sys.argv[1])\n")
    done, give_up = cli.all_done, time.monotonic() + 40

    def all_done(*args):
        assert time.monotonic() < give_up, "never done"
        return done(*args)

    monkeypatch.setattr(cli, "all_done", all_done)
    state, save = tmp_path / "cli-state", tmp_path / "downloads"
    magnet = lt.make_magnet_uri(lt.torrent_info(str(tfile))) + f"&x.pe=127.0.0.1:{seeder.ses.listen_port()}"
    old = signal.getsignal(signal.SIGTERM)
    try:
        assert cli.main(["--state-dir", str(state), "start", magnet, "-d", str(save), "--port", "0",
                         "--allow-local-network", "--no-dht", "--no-lsd", "--no-port-mapping", "--exit-when-done",
                         "--on-finish", f'"{sys.executable}" "{script}" %F']) == 0
    finally:
        signal.signal(signal.SIGTERM, old)
    assert (save / "pack" / "a.bin").stat().st_size == 300_000
    ((_, saved),) = saved_torrents(state)
    assert Path(saved.save_path) == save.resolve()
    wait_for(seeder, lambda: out.exists() and out.read_text())
    assert Path(out.read_text()) == save.resolve() / "pack"
    seeder.shutdown()


def test_exit_when_done_waits_for_torrents_still_being_added(tmp_path):
    """With an older, finished torrent in the list, a new one that libtorrent
    hasn't added yet must not be overlooked: terminal mode would quit at once."""
    from avilys import cli

    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    eng = engine(tmp_path, "a")
    eng.add(str(make_torrent(data, tmp_path / "old.torrent", size=64 * 1024)), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)
    assert cli.all_done(eng, None)
    eng.add("magnet:?xt=urn:btih:" + "1" * 40)
    assert not cli.all_done(eng, None)
    wait_for(eng, lambda: len(eng.handles) == 2)
    assert not cli.all_done(eng, None)
    eng.shutdown()


def test_a_move_that_keeps_failing_gives_up(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_mod, "MOVE_RETRY_AFTER", 0.1)
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    eng = engine(tmp_path, "a")
    eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles and eng.statuses()[0].is_seeding)
    (h,) = eng.handles.values()
    there = tmp_path / "there"
    there.mkdir()
    (there / "payload.bin").write_bytes(b"stays in the way")
    eng._start_move(h, there)
    wait_for(eng, lambda: any(e.split(" ", 1)[1].startswith("couldn't move files:") for e in eng.events))
    assert sum("trying again" in e for e in eng.events) == engine_mod.MOVE_TRIES - 1
    assert not eng._moves and not eng._move_retries
    assert Path(h.status().save_path) == data.resolve()
    assert (there / "payload.bin").read_bytes() == b"stays in the way"
    eng.shutdown()

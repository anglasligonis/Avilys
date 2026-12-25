"""Regression tests for untrusted torrents, metadata and terminal output."""

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import quote

import libtorrent as lt
import pytest
from test_engine import engine, seeding_pair, wait_for

from avilys import cli, config, display
from avilys.engine import ALERT_MASK, CHOOSE_KEY, Config, build_settings


@pytest.mark.parametrize("staged", [False, True])
def test_download_preserves_an_existing_file(tmp_path, staged):
    seeder, leecher, torrent = seeding_pair(tmp_path)
    existing = leecher.cfg.save_path / "payload.bin"
    existing.write_bytes(b"user data")
    if staged:
        leecher.apply_config(replace(leecher.cfg, incomplete_dir=tmp_path / "unfinished"))
    key = leecher.add(str(torrent))
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    handle = leecher.handles[key]
    destination = leecher.destination(handle)
    assert destination == existing.parent.resolve()  # straight into the save folder...
    assert leecher.content_path(handle).name == "payload (2).bin"  # ...under a name that is free
    if staged:
        # Also protect a file placed at the destination while downloading.
        later = destination / "payload (2).bin"
        later.write_bytes(b"arrived later")
    handle.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    wait_for(leecher, lambda: handle.status().is_seeding and Path(handle.status().save_path) == destination,
             others=[seeder])
    downloaded = leecher.content_path(handle)
    assert downloaded.parent == destination
    assert downloaded.name == ("payload (3).bin" if staged else "payload (2).bin")
    assert downloaded.read_bytes() == (seeder.cfg.save_path / "payload.bin").read_bytes()
    assert existing.read_bytes() == b"user data"
    if staged:
        assert later.read_bytes() == b"arrived later"
    leecher.shutdown()
    seeder.shutdown()


@pytest.mark.parametrize("restart_at", ["before metadata", "after metadata", "legacy resume"])
def test_pending_file_choice_survives_restart(tmp_path, restart_at):
    seeder, leecher, torrent = seeding_pair(tmp_path, files={"keep.bin": 65536, "skip.bin": 65536})
    # A seed dropped while the files weren't chosen is tried again after
    # min_reconnect_time: a minute by default, longer than these tests wait.
    fast = {"min_reconnect_time": 1}
    leecher.ses.apply_settings(fast)
    # A v1-only magnet acquires a v2 hash when it fetches hybrid metadata.
    magnet = f"magnet:?xt=urn:btih:{lt.torrent_info(str(torrent)).info_hashes().v1}"
    key = leecher.add_params(lt.parse_magnet_uri(magnet), choose_files=True)
    peer = ("127.0.0.1", seeder.ses.listen_port())
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    if restart_at == "after metadata":
        leecher.handles[key].connect_peer(peer)
        wait_for(leecher, lambda: bool(leecher.files_ready), others=[seeder])
    leecher.shutdown()
    if restart_at == "legacy resume":
        (resume_file,) = leecher.torrents_dir.glob("*.resume")
        entry = lt.bdecode(resume_file.read_bytes())
        del entry[CHOOSE_KEY]
        resume_file.write_bytes(lt.bencode(entry))
    del leecher

    leecher = engine(tmp_path, "leecher")
    leecher.ses.apply_settings(fast)
    assert leecher.resume_all() == 1
    wait_for(leecher, lambda: bool(leecher.handles), others=[seeder])
    (handle,) = leecher.handles.values()
    handle.connect_peer(peer)
    wait_for(leecher, lambda: bool(leecher.files_ready), others=[seeder])
    assert len(leecher.handles) == 1
    assert set(handle.get_file_priorities()) == {0}
    assert handle.status().total_done == 0
    files = handle.torrent_file().files()
    leecher.choose_files(handle, [4 if files.file_path(i).endswith("keep.bin") else 0
                                  for i in range(files.num_files())])
    wait_for(leecher, lambda: handle.status().is_finished and not leecher.has_pending_file_choices(),
             others=[seeder])
    assert (Path(handle.status().save_path) / "pack" / "keep.bin").exists()
    leecher.shutdown()
    del leecher

    leecher = engine(tmp_path, "leecher")
    assert leecher.resume_all() == 1
    wait_for(leecher, lambda: bool(leecher.handles), others=[seeder])
    assert not leecher.has_pending_file_choices()
    leecher.shutdown()
    seeder.shutdown()


def _keep_only(handle, name):
    files = handle.torrent_file().files()
    return [4 if files.file_path(i).endswith(name) else 0 for i in range(files.num_files())]


def test_seed_dropped_while_choosing_files_is_tried_again(tmp_path):
    """When a magnet's file list arrives with nothing chosen yet, the torrent
    counts as complete and hangs up on the seed that sent it. Once files are
    chosen it must connect to that seed again, not sit there with no peers."""
    seeder, leecher, torrent = seeding_pair(tmp_path, files={"keep.bin": 65536, "skip.bin": 65536})
    leecher.ses.apply_settings({"min_reconnect_time": 1})  # libtorrent's default waits a minute
    magnet = f"magnet:?xt=urn:btih:{lt.torrent_info(str(torrent)).info_hashes().v1}"
    key = leecher.add_params(lt.parse_magnet_uri(magnet), choose_files=True)
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    handle = leecher.handles[key]
    handle.connect_peer(("127.0.0.1", seeder.ses.listen_port()))
    # The file list arrives, and the seed is dropped: both sides look complete
    wait_for(leecher, lambda: bool(leecher.files_ready) and handle.status().is_finished
             and handle.status().num_peers == 0, others=[seeder])
    # libtorrent rebuilds its list of peers to try now and then (at a restart, when
    # a new peer turns up). Done while the torrent counts as complete, the list
    # leaves the seed out; make that happen now rather than by chance.
    limit = leecher.ses.get_settings()["max_failcount"]
    leecher.ses.apply_settings({"max_failcount": limit + 1})
    leecher.ses.apply_settings({"max_failcount": limit})
    leecher.pump(0.2)
    assert handle.status().connect_candidates == 0
    leecher.choose_files(handle, _keep_only(handle, "keep.bin"))
    wait_for(leecher, lambda: handle.status().is_finished and not leecher.has_pending_file_choices()
             and handle.status().total_wanted_done > 0, others=[seeder])
    leecher.shutdown()
    seeder.shutdown()


def test_a_saved_file_choice_waits_without_connecting(tmp_path):
    """After a restart, a torrent whose file list is saved but whose files
    aren't chosen yet stays paused: connected while it counts as complete, it
    would hang up on seeds. Choosing files starts it."""
    seeder, leecher, torrent = seeding_pair(tmp_path, files={"keep.bin": 65536, "skip.bin": 65536})
    magnet = f"magnet:?xt=urn:btih:{lt.torrent_info(str(torrent)).info_hashes().v1}"
    key = leecher.add_params(lt.parse_magnet_uri(magnet), choose_files=True)
    peer = ("127.0.0.1", seeder.ses.listen_port())
    wait_for(leecher, lambda: key in leecher.handles, others=[seeder])
    leecher.handles[key].connect_peer(peer)
    wait_for(leecher, lambda: bool(leecher.files_ready), others=[seeder])
    leecher.shutdown()
    del leecher

    leecher = engine(tmp_path, "leecher")
    assert leecher.resume_all() == 1
    wait_for(leecher, lambda: bool(leecher.files_ready), others=[seeder])
    (handle,) = leecher.handles.values()
    handle.connect_peer(peer)  # as a tracker or a saved peer would
    for _ in range(10):
        leecher.pump(0.1)
        seeder.pump(0.05)
    st = handle.status()
    assert st.flags & lt.torrent_flags.paused and not st.flags & lt.torrent_flags.auto_managed
    assert st.num_peers == 0 and st.num_connections == 0
    leecher.choose_files(handle, _keep_only(handle, "keep.bin"))
    handle.connect_peer(peer)
    wait_for(leecher, lambda: handle.status().is_finished and not leecher.has_pending_file_choices()
             and handle.status().total_wanted_done > 0, others=[seeder])
    assert handle.flags() & lt.torrent_flags.auto_managed
    leecher.shutdown()
    seeder.shutdown()


@pytest.mark.parametrize("redirect", [False, True])
def test_tracker_requests_obey_ip_filter(tmp_path, redirect):
    requests = []

    class Tracker(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if redirect:
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.2:{self.server.server_port}/announce")
                self.end_headers()
                return
            body = lt.bencode({"interval": 120, "peers": b""})
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Tracker) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            tracker = f"http://localhost:{server.server_port}/announce"
            magnet = "magnet:?xt=urn:btih:c9e15763f722f23e98a29decdfae341b98d53056&tr=" + quote(tracker, safe="")
            opts = {}
            if redirect:
                blocklist = tmp_path / "blocklist"
                blocklist.write_text("127.0.0.2\n")
                opts["blocklist"] = blocklist
            blocked = engine(tmp_path, "blocked", allow_local_network=redirect, **opts)
            ip_filter = blocked.ses.get_ip_filter()
            for address in ("127.0.0.1", "10.20.30.40", "169.254.169.254", "::1", "fe80::1", "fd00::1"):
                assert ip_filter.access(address) == (0 if redirect else 1)
            assert ip_filter.access("8.8.8.8") == 0
            blocked.ses.apply_settings({"alert_mask": int(ALERT_MASK | lt.alert_category.tracker)})
            errors = []
            handle_alert = blocked._handle_alert

            def capture(alert):
                if isinstance(alert, lt.tracker_error_alert):
                    errors.append(alert.message())
                handle_alert(alert)

            blocked._handle_alert = capture
            blocked.add(magnet)
            wait_for(blocked, lambda: any("IP filter" in error for error in errors))
            blocked.shutdown()
            if redirect:
                assert len(requests) == 1  # the original request reached the permitted tracker
                return
            assert requests == []

            permitted = engine(tmp_path, "allowed", allow_local_network=True)
            permitted.add(magnet)
            wait_for(permitted, lambda: bool(requests))
            assert requests[0].startswith("/announce?")
            permitted.shutdown()
        finally:
            server.shutdown()
            thread.join()


def test_cli_honors_saved_network_adapter(tmp_path, monkeypatch):
    settings = Config(state_dir=tmp_path / "state", save_path=tmp_path / "data", interface="vpn-device")
    config.save(settings)
    used = []

    def capture(cfg):
        used.append(build_settings(cfg))
        raise SystemExit

    monkeypatch.setattr(cli, "Engine", capture)
    with pytest.raises(SystemExit):
        cli.main(["--state-dir", str(settings.state_dir), "start", "--port", "51413"])
    assert used[0]["listen_interfaces"] == "vpn-device:51413"
    assert used[0]["outgoing_interfaces"] == "vpn-device"


@pytest.mark.parametrize("args, encryption", [([], "require"), (["--encryption", "disable"], "disable")])
def test_cli_honors_saved_anonymous_mode_and_encryption(tmp_path, monkeypatch, args, encryption):
    settings = Config(state_dir=tmp_path / "state", save_path=tmp_path / "data", anonymous=True, encryption="require")
    config.save(settings)
    used = []

    def capture(cfg):
        used.append(cfg)
        raise SystemExit

    monkeypatch.setattr(cli, "Engine", capture)
    with pytest.raises(SystemExit):
        cli.main(["--state-dir", str(settings.state_dir), "start", *args])
    assert used[0].anonymous and build_settings(used[0])["anonymous_mode"]
    assert used[0].encryption == encryption


@pytest.mark.parametrize("name, field", [
    ("dht", "dht"), ("utp", "utp"), ("lsd", "lsd"), ("port-mapping", "port_mapping")])
def test_cli_honors_what_is_switched_off_in_the_window(tmp_path, monkeypatch, name, field):
    state = tmp_path / "state"
    used = []

    def capture(cfg):
        used.append(getattr(cfg, field))
        raise SystemExit

    monkeypatch.setattr(cli, "Engine", capture)
    for saved in (True, False):
        config.save(Config(state_dir=state, save_path=tmp_path / "data", **{field: saved}))
        for option in ([], [f"--{name}"], [f"--no-{name}"]):
            with pytest.raises(SystemExit):
                cli.main(["--state-dir", str(state), "start", *option])
    assert used == [True, True, False, False, True, False]  # an option wins over the saved setting


def test_terminal_escapes_magnet_name_and_events(tmp_path, capsys):
    eng = engine(tmp_path, "terminal")
    raw = "\x1b[31mtest\x9b31m"
    eng.add("magnet:?xt=urn:btih:c9e15763f722f23e98a29decdfae341b98d53056&dn=" + quote(raw))
    wait_for(eng, lambda: bool(eng.statuses()))
    screen = display.render(eng.statuses(), ["line\r\n\x1b[H"])
    assert "\x1b" not in screen and "\x9b" not in screen and "\r" not in screen
    assert r"\x1b[31mtest" in screen and r"line\x0d\x0a\x1b[H" in screen
    eng.shutdown()

    assert cli.cmd_list(eng.cfg.state_dir) == 0
    listed = capsys.readouterr().out
    assert "\x1b" not in listed and "\x9b" not in listed
    assert r"\x1b[31mtest" in listed

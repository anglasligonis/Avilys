"""`avilys start` and `avilys remove` while an Avilys is already running."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import libtorrent as lt
import pytest
from test_engine import delay_first_move, engine, make_torrent, seeding_pair, wait_for

from avilys import cli, inbox
from avilys.engine import saved_complete, saved_torrents
from avilys.lock import StateLock


class Command(threading.Thread):
    """An avilys command, run beside the engine the test keeps going."""

    def __init__(self, state_dir: Path, *args: str):
        super().__init__(daemon=True)
        self.args, self.code = ["--state-dir", str(state_dir), *args], None
        self.start()

    def run(self):
        self.code = cli.main(self.args)

    def finish(self, eng, others=()) -> int:
        def over():
            eng.serve_requests()
            return not self.is_alive()

        wait_for(eng, over, others=others)
        return self.code


@pytest.fixture
def running(tmp_path):
    """An engine that holds its state folder, as the window and terminal mode do."""
    eng = engine(tmp_path, "running")
    lock = StateLock(eng.cfg.state_dir)
    assert lock.acquire()
    yield eng
    lock.release()


def torrent(tmp_path) -> Path:
    (tmp_path / "src").mkdir()
    return make_torrent(tmp_path / "src", tmp_path / "t.torrent", size=64 * 1024)


def test_start_and_remove_reach_the_running_avilys(tmp_path, running, monkeypatch, capsys):
    tfile = torrent(tmp_path)
    state = running.cfg.state_dir
    monkeypatch.setattr(cli, "Engine", lambda cfg: pytest.fail("started a second engine"))
    monkeypatch.chdir(tmp_path)  # the running one may be in any folder
    assert Command(state, "start", tfile.name, "-d", "chosen").finish(running) == 0
    assert "added to the running Avilys: payload.bin" in capsys.readouterr().out
    wait_for(running, lambda: running.handles)
    ((key, h),) = running.handles.items()
    assert Path(h.status().save_path) == (tmp_path / "chosen").resolve()

    assert Command(state, "start", str(tfile)).finish(running) == 2  # said, not ignored
    assert "already in your list" in capsys.readouterr().err

    running.save_all()
    wait_for(running, lambda: saved_torrents(state))
    assert Command(state, "remove", key[:10]).finish(running) == 0
    assert running.handles == {}
    running.shutdown()
    assert saved_torrents(state) == []  # and it stays removed
    assert os.listdir(state / inbox.FOLDER) == []


def test_without_a_folder_the_running_avilys_uses_its_own(tmp_path, running):
    assert Command(running.cfg.state_dir, "start", str(torrent(tmp_path))).finish(running) == 0
    wait_for(running, lambda: running.handles)
    (h,) = running.handles.values()
    assert Path(h.status().save_path) == running.cfg.save_path.resolve()
    running.shutdown()


@pytest.mark.parametrize("options, named", [
    (["--proxy", "socks5://127.0.0.1:1080"], "--proxy"), (["--no-dht"], "--no-dht"),
    (["--encryption", "require"], "--encryption"), (["--seed-ratio", "1", "--exit-when-done"], "--seed-ratio")])
def test_options_the_running_avilys_cannot_use_are_refused(tmp_path, running, capsys, options, named):
    """Dropping them silently could, for one, download without the proxy asked for."""
    assert cli.main(["--state-dir", str(running.cfg.state_dir), "start", str(torrent(tmp_path)), *options]) == 1
    said = capsys.readouterr().err
    assert named in said and "--exit-when-done" not in said
    assert running.serve_requests() == 0
    running.shutdown()


def test_exit_when_done_waits_for_the_running_avilys(tmp_path, monkeypatch):
    seeder, leecher, tfile = seeding_pair(tmp_path, files={"a.bin": 300_000, "b.bin": 100_000})
    delay_first_move(monkeypatch)
    lock = StateLock(leecher.cfg.state_dir)
    assert lock.acquire()
    # A v1-only magnet: its key changes once the v2 info-hash is known
    magnet = (f"magnet:?xt=urn:btih:{lt.torrent_info(str(tfile)).info_hashes().v1}"
              f"&x.pe=127.0.0.1:{seeder.ses.listen_port()}")
    save = tmp_path / "downloads"
    command = Command(leecher.cfg.state_dir, "start", magnet, "-d", str(save), "--exit-when-done", "--interval", "0.1")
    assert command.finish(leecher, others=[seeder]) == 0
    assert (save / "pack" / "a.bin").stat().st_size == 300_000  # downloaded, and moved into place
    ((key, _),) = leecher.handles.items()
    leecher.shutdown()
    lock.release()

    # It may finish and quit before the command asks again: the saved state tells
    assert saved_complete(leecher.cfg.state_dir, key)
    assert cli.wait_until_done(leecher.cfg.state_dir, [key], 0.1) == 0
    assert cli.wait_until_done(leecher.cfg.state_dir, ["0" * 40], 0.1) == 1
    seeder.shutdown()


def test_exit_when_done_reports_a_torrent_that_was_removed(tmp_path, running, capsys):
    command = Command(running.cfg.state_dir, "start", str(torrent(tmp_path)), "--exit-when-done", "--interval", "0.1")

    def added():
        running.serve_requests()
        return running.handles

    wait_for(running, added)
    running.remove(next(iter(running.handles.values())))
    assert command.finish(running) == 1
    assert "no longer in the list" in capsys.readouterr().err
    running.shutdown()


def test_no_answer_withdraws_the_request(tmp_path, running, monkeypatch, capsys):
    monkeypatch.setattr(inbox, "ANSWER_WITHIN", 0.3)
    assert cli.main(["--state-dir", str(running.cfg.state_dir), "start", str(torrent(tmp_path))]) == 1
    assert "didn't answer" in capsys.readouterr().err
    assert running.serve_requests() == 0  # not added later, when nobody expects it
    running.shutdown()


def test_an_avilys_that_quits_is_noticed_at_once(tmp_path):
    before = time.monotonic()
    with pytest.raises(inbox.NoAnswer):
        inbox.ask(tmp_path, {"do": "remove", "key": "0" * 40})
    assert time.monotonic() - before < inbox.ANSWER_WITHIN / 2


def test_broken_and_old_requests_do_no_harm(tmp_path, running):
    folder = running.cfg.state_dir / inbox.FOLDER
    folder.mkdir()
    (folder / "a.request").write_text("{half a reque")
    for name, text in (("b", "[]"), ("c", "{}"), ("d", '{"do": "format", "key": "x"}'),
                       ("e", '{"do": "add", "source": 5, "save_path": null, "reuse_existing": false}')):
        (folder / f"{name}.request").write_text(text)
    old = folder / "old.request"
    old.write_text('{"do": "add"}')
    os.utime(old, (time.time() - 3600,) * 2)
    assert running.serve_requests() == 4
    assert sorted(p.name for p in folder.iterdir()) == ["b.reply", "c.reply", "d.reply", "e.reply"]
    assert all("error" in p.read_text() for p in folder.iterdir())
    running.shutdown()


def test_the_window_takes_requests_and_drops_a_removed_torrent(tmp_path):
    pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
    from test_gui import gui_config, spin

    from avilys.gui.app import MainWindow, make_app

    app = make_app([])
    win = MainWindow(gui_config(tmp_path, confirm_add=True))  # no dialog: nobody may be there to answer it
    state = win.cfg.state_dir
    lock = StateLock(state)
    assert lock.acquire()
    command = Command(state, "start", str(torrent(tmp_path)))
    spin(app, lambda: not command.is_alive() and win.model.rowCount() == 1)
    assert command.code == 0
    win.table.selectRow(0)
    assert win.details.handle is not None
    (key,) = win.engine.handles
    spin(app, lambda: bool(saved_torrents(state)))
    command = Command(state, "remove", key[:10])
    spin(app, lambda: not command.is_alive() and win.model.rowCount() == 0)
    assert command.code == 0 and win.details.handle is None
    win.quit()
    lock.release()


def test_closing_the_window_says_it_waits_for_a_move(tmp_path, monkeypatch):
    pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
    from test_gui import gui_config, spin

    from avilys.gui.app import MainWindow, make_app

    app = make_app([])
    win = MainWindow(gui_config(tmp_path))
    tfile = torrent(tmp_path)
    win.engine.add(str(tfile), tmp_path / "src", reuse_existing=True)
    spin(app, lambda: win.engine.handles and win.engine.statuses()[0].is_seeding)
    delay_first_move(monkeypatch)
    there = (tmp_path / "there").resolve()
    win.engine.move(next(iter(win.engine.handles.values())), there)
    shown, show = [], win._show_moving

    def show_moving():
        show()
        shown.append((win._moving_box.isVisible(), win._moving_box.labelText()))
        win.accept_from_other_launch(["magnet:?xt=urn:btih:" + "0" * 40])  # too late: ignored

    monkeypatch.setattr(win, "_show_moving", show_moving)
    win.quit()
    assert shown and shown[-1] == (True, "Moving files. Avilys closes when they have arrived.")
    assert not win._moving_box.isVisible()
    ((_, saved),) = saved_torrents(win.cfg.state_dir)
    assert Path(saved.save_path) == there

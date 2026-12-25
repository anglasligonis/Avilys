"""Only one Avilys at a time uses a state folder."""

from __future__ import annotations

import errno
import subprocess
import sys

import pytest
from test_engine import engine, make_torrent, wait_for

from avilys import cli, inbox, lock
from avilys.engine import saved_torrents
from avilys.lock import StateLock


def test_only_one_holder_at_a_time(tmp_path):
    first, second = StateLock(tmp_path / "state"), StateLock(tmp_path / "state")
    assert first.acquire() and first.acquire()  # asking again is harmless
    assert not second.acquire()
    assert StateLock(tmp_path / "other").acquire()
    first.release()
    assert second.acquire()
    second.release()
    second.release()


def test_a_crash_leaves_no_lock_behind(tmp_path):
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; from pathlib import Path; from avilys.lock import StateLock;"
        "held = StateLock(Path(sys.argv[1])); print(held.acquire(), flush=True); time.sleep(60)"),
        str(tmp_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "True"
        assert not StateLock(tmp_path).acquire()
    finally:
        holder.kill()
        holder.communicate()
    mine = StateLock(tmp_path)
    assert mine.acquire()
    mine.release()


def test_a_folder_without_locks_still_works(tmp_path, monkeypatch):
    def unsupported(fd):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(lock, "_lock", unsupported)
    mine = StateLock(tmp_path)
    assert mine.acquire()
    mine.release()


def test_terminal_commands_refuse_a_folder_in_use(tmp_path, monkeypatch, capsys):
    data = tmp_path / "a" / "data"
    data.mkdir(parents=True)
    tfile = make_torrent(data, tmp_path / "t.torrent", size=64 * 1024)
    eng = engine(tmp_path, "a")
    key = eng.add(str(tfile), reuse_existing=True)
    wait_for(eng, lambda: eng.handles)
    eng.shutdown()
    state = eng.cfg.state_dir
    monkeypatch.setattr(cli, "Engine", lambda cfg: pytest.fail("started a second engine"))
    monkeypatch.setattr(inbox, "ANSWER_WITHIN", 0.3)  # nobody answers here (test_inbox.py: when someone does)
    running = StateLock(state)
    assert running.acquire()
    for command in (["start"], ["remove", key[:10]]):
        assert cli.main(["--state-dir", str(state), *command]) == 1
        assert "already running" in capsys.readouterr().err
    assert [k for k, _ in saved_torrents(state)] == [key]  # still there
    assert cli.main(["--state-dir", str(state), "list"]) == 0  # only reads

    running.release()
    assert cli.main(["--state-dir", str(state), "remove", key[:10]]) == 0
    assert saved_torrents(state) == []
    assert StateLock(state).acquire()  # and let go of it afterwards


def test_window_says_when_the_folder_is_in_use(tmp_path, monkeypatch):
    pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
    from avilys.gui import app

    said = []
    monkeypatch.setattr(app, "LOCK_WAIT", 0.0)
    monkeypatch.setattr(app.QMessageBox, "warning", lambda parent, title, text: said.append(text))
    monkeypatch.setattr(app, "MainWindow", lambda cfg: pytest.fail("opened a second window"))
    running = StateLock(tmp_path)
    assert running.acquire()
    assert app.run(tmp_path) == 1
    assert len(said) == 1 and "already running" in said[0]
    running.release()

    opened = []
    monkeypatch.setattr(app, "_run_window", lambda *a: opened.append(StateLock(tmp_path).acquire()) or 0)
    assert app.run(tmp_path) == 0
    assert opened == [False]  # the window holds the lock while it is open
    assert StateLock(tmp_path).acquire()

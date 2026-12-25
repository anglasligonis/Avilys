"""Requests from `avilys start` and `avilys remove` to the Avilys that is
already running with the same state folder.

A request is a small JSON file in the folder's inbox; the running Avilys, window
or terminal, answers with another. Files work the same on every system and need
no Qt, and only someone who can already write to the state folder can leave one."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from .lock import StateLock

FOLDER = "inbox"
REQUEST, TAKEN, REPLY = ".request", ".taken", ".reply"
ANSWER_WITHIN = 15.0  # seconds; a window answers once a second
STALE = 60.0  # older files were left by a command that was killed


class NoAnswer(Exception):
    """Nobody took the request: it has been withdrawn, or the other Avilys quit."""


def _write(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)  # so the other side never reads half of it


def ask(state_dir: Path, request: dict, timeout: float | None = None) -> dict:
    """Send a request and wait for the answer, {"error": text} if it was refused."""
    folder = Path(state_dir) / FOLDER
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = uuid.uuid4().hex
    sent, reply = folder / (name + REQUEST), folder / (name + REPLY)
    _write(sent, request)
    deadline = time.monotonic() + (ANSWER_WITHIN if timeout is None else timeout)
    check_running = time.monotonic() + 0.5
    try:
        while True:
            running = True
            if time.monotonic() >= check_running:
                check_running = time.monotonic() + 0.5
                lock = StateLock(state_dir)
                running = not lock.acquire()
                lock.release()
            try:  # after the check above: it may have answered just before it quit
                return json.loads(reply.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # not there yet (or, on Windows, still being put there)
                pass
            if not running or time.monotonic() >= deadline:
                raise NoAnswer
            time.sleep(0.05)
    finally:
        for f in (sent, reply):
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass


def serve(state_dir: Path, answer: Callable[[dict], dict]) -> int:
    """Answer the requests that are waiting. Returns how many there were."""
    folder = Path(state_dir) / FOLDER
    count = 0
    for sent in sorted(folder.glob("*" + REQUEST)):
        taken = sent.with_suffix(TAKEN)
        try:
            if time.time() - sent.stat().st_mtime > STALE:
                sent.unlink()
                continue
            os.replace(sent, taken)
            request = json.loads(taken.read_text(encoding="utf-8"))
            taken.unlink()
        except (OSError, ValueError):  # withdrawn just now, or not a request
            taken.unlink(missing_ok=True)
            continue
        try:
            if not isinstance(request, dict):
                raise ValueError("not a request")
            result = answer(request)
        except Exception as e:  # whatever a request says, it must not stop the running Avilys
            result = {"error": str(e)}
        try:
            _write(sent.with_suffix(REPLY), result)
        except OSError:
            pass  # the command will say it got no answer
        count += 1
    return count

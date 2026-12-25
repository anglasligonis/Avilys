"""One Avilys per state folder.

Two copies running on the same folder overwrite each other's resume files, and
`avilys remove` would be undone by a running copy the next time it saves. The
one that is running holds a lock on a file there. The system drops the lock
when the process ends, however it ends, so a crash never leaves one behind."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

FILE = "lock"
# What the system says when someone else has the lock. Anything else means the
# folder can't do locks (some network drives).
_HELD = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}


def _lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class StateLock:
    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / FILE
        self._fd: int | None = None

    def acquire(self) -> bool:
        """False if another Avilys is using the folder. Where locks don't
        work, there is no way to tell: True, rather than never starting."""
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock(fd)
        except OSError as e:
            if e.errno in _HELD:
                os.close(fd)
                return False
        self._fd = fd
        return True

    def release(self) -> None:
        """The file stays: deleting it could let two others each lock "the" file."""
        if self._fd is not None:
            os.close(self._fd)  # closing it drops the lock
            self._fd = None

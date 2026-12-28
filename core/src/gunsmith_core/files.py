"""C5: atomic writes, durable appends, and an exclusive lock that is taken without waiting."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path


def private_dir(path: str | Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def atomic_write(path: str | Path, data: bytes) -> None:
    """The file holds either the old content or the new, never a part."""
    path = Path(path)
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp_")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    _sync_dir(path.parent)


def _sync_dir(path: Path) -> None:
    if sys.platform == "win32":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Lock:
    """One holder at a time across processes. The system frees it when the holder dies."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> bool:
        """True when this object now holds the lock, False when somebody else does. Never waits."""
        if self._handle is not None:
            return True
        private_dir(self.path.parent)
        handle = open(self.path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is not None:
            self._handle.close()        # closing the only descriptor frees the lock
            self._handle = None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError(f"{self.path.name} is held by another process")
        return self

    def __exit__(self, *_):
        self.release()

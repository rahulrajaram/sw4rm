"""Keep a second process from writing a state file that this one is using."""

from __future__ import annotations

import errno
import logging
import os
import threading
import weakref
from pathlib import Path
from typing import Dict, List, Tuple

try:
    import fcntl
except ImportError:  # Windows, where an open file could not be replaced either
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_Identity = Tuple[int, int]

_Entry = List[int]  # [descriptor that has the lock, owners]

# The locks of this process.
_held: Dict[_Identity, _Entry] = {}
_guard = threading.RLock()  # A finalizer can run while this thread holds it.


def _drop(files: List[Tuple[_Identity, _Entry]]) -> None:
    with _guard:
        while files:
            identity, entry = files.pop()
            if _held.get(identity) is not entry:
                continue  # It was the parent's, before a fork.
            entry[1] -= 1
            if entry[1] == 0:
                del _held[identity]
                os.close(entry[0])


def _forget_after_fork() -> None:
    """The locks belong to the parent. Closing a copy does not release them."""
    for fd, _ in _held.values():
        os.close(fd)
    _held.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_after_fork)


def _identity(stat: os.stat_result) -> _Identity:
    return (stat.st_dev, stat.st_ino)


class FileOwner:
    """Claims the file at ``path`` for this process until this object is gone.

    Several owners in one process share the claim. The operating system ends it
    when the process ends, however that happens. Where files cannot be locked,
    as on Windows and some network file systems, claims always succeed.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        # The file at the path, and during a save also the one that replaces it.
        self._files: List[Tuple[_Identity, _Entry]] = []
        self._release = weakref.finalize(self, _drop, self._files)

    def claim(self) -> None:
        """Claim the file now at the path, if there is one.

        Raises BlockingIOError if another process has claimed it.
        """
        while fcntl is not None:
            with _guard:
                try:
                    found = _identity(os.stat(self._path))
                    if found not in _held:
                        fd = os.open(self._path, os.O_RDONLY)
                        try:
                            found = _identity(os.fstat(fd))
                            if found not in _held:
                                self._lock(fd)
                                _held[found] = [fd, 0]
                                fd = -1
                        finally:
                            if fd >= 0:
                                os.close(fd)
                    self._own(found)
                    self._files[:], others = self._files[-1:], self._files[:-1]
                    _drop(others)
                    # Another process may have replaced it just before the lock.
                    if _identity(os.stat(self._path)) == found:
                        return
                except FileNotFoundError:
                    return

    def claim_new(self, fd: int) -> None:
        """Claim the open file ``fd``, which is about to be moved to the path.

        The file now there stays claimed until the next claim(), because the move
        can fail.
        """
        if fcntl is None:
            return
        with _guard:
            copy = os.dup(fd)
            try:
                self._lock(copy)
            except BaseException:
                os.close(copy)
                raise
            found = _identity(os.fstat(copy))
            _held[found] = [copy, 0]
            self._own(found)

    def _own(self, found: _Identity) -> None:
        entry = _held[found]
        entry[1] += 1
        self._files.append((found, entry))

    def _lock(self, fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BlockingIOError(
                errno.EWOULDBLOCK,
                "Another process is using this file. Give each process its own",
                str(self._path),
            ) from None
        except OSError as exc:
            logger.warning(
                "Cannot lock %s (%s). Make sure that only one process uses it.", self._path, exc
            )


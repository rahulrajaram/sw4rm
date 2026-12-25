"""Keep a second process from writing a state file that this one is using."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import socket
import sys
import threading
import weakref
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

try:
    import fcntl
except ImportError:  # Windows, where an open file could not be replaced either
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_Identity = Tuple[int, int]

# The locks of this process: file or name -> [descriptor that has the lock, owners].
_held: Dict[Union[_Identity, str], List[int]] = {}
_guard = threading.RLock()  # A finalizer can run while this thread holds it.


def _drop(files: List[Union[_Identity, str]]) -> None:
    with _guard:
        while files:
            entry = _held.get(files.pop())
            if entry is None:
                continue
            entry[1] -= 1
            if entry[1] == 0:
                for identity, other in list(_held.items()):
                    if other is entry:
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


def _shared_name(path: Path) -> str:
    """The socket name that the JavaScript SDK takes for this file (fileLock.ts).

    It must stay the same there and here. It belongs to the path, so it remains
    when the file is replaced.
    """
    full = os.path.abspath(path)
    folder = os.stat(os.path.dirname(full))
    key = f"{folder.st_dev}:{folder.st_ino}:".encode() + os.fsencode(os.path.basename(full))
    return "\0sw4rm-" + hashlib.sha256(key).hexdigest()


class FileOwner:
    """Claims the file at ``path`` for this process until this object is gone.

    Several owners in one process share the claim. The operating system ends it
    when the process ends, however that happens. Where files cannot be locked,
    as on Windows and some network file systems, claims always succeed. The other
    SDKs do not see this file lock; on Linux they see the name taken with it.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._files: List[Union[_Identity, str]] = []  # at most one, and its name
        self._release = weakref.finalize(self, _drop, self._files)

    def claim(self) -> None:
        """Claim the file now at the path, if there is one.

        Raises BlockingIOError if another process has claimed it.
        """
        while fcntl is not None:
            with _guard:
                try:
                    found = _identity(os.stat(self._path))
                    if found in self._files and found in _held:
                        return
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
                    # Another process may have replaced it just before the lock.
                    if _identity(os.stat(self._path)) == found:
                        return
                except FileNotFoundError:
                    return

    def claim_new(self, fd: int) -> None:
        """Claim the open file ``fd``, which is about to be moved to the path."""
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
        _held[found][1] += 1
        try:
            name = self._claim_name()
        except BaseException:
            _drop([found])
            raise
        earlier = self._files[:]
        self._files[:] = [found] if name is None else [found, name]
        _drop(earlier)

    def _claim_name(self) -> Optional[str]:
        """Take the name that keeps out the other SDKs, where there is one."""
        if sys.platform != "linux":
            return None
        name = _shared_name(self._path)
        if name not in _held:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                    server.bind(name)
                    server.listen()  # Nobody needs to accept: the name is the lock.
                    _held[name] = [server.detach(), 0]
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    raise self._in_use() from None
                self._warn(exc)
                return None
        _held[name][1] += 1
        return name

    def _lock(self, fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise self._in_use() from None
        except OSError as exc:
            self._warn(exc)

    def _in_use(self) -> BlockingIOError:
        return BlockingIOError(
            errno.EWOULDBLOCK,
            "Another process is using this file. Give each process its own",
            str(self._path),
        )

    def _warn(self, exc: OSError) -> None:
        logger.warning(
            "Cannot lock %s (%s). Make sure that only one process uses it.", self._path, exc
        )

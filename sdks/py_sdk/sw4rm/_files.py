"""Replace a file so that a crash leaves either the old or the new contents."""
from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path
from typing import Optional


def replace_file(path: Path, text: str, *, private: bool = False) -> None:
    """Write ``text`` to a new file in the same directory, then move it over ``path``.

    An existing ``path`` keeps its permissions; with ``private`` only the owner
    can read the result. Everything is on disk before this returns, and a
    failure leaves no temporary file behind.
    """
    if private:
        mode: Optional[int] = 0o600
    else:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            mode = None  # the usual permissions of a new file

    # The name is new, so writers never share a file. Everything goes through
    # the open file, because the name could by then lead somewhere else.
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if mode is not None and os.name != "nt":
                os.fchmod(f.fileno(), mode)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
        _sync_directory(path.parent)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _sync_directory(directory: Path) -> None:
    """Make a rename in ``directory`` survive a power loss."""
    if os.name == "nt":  # Windows cannot open a directory this way.
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append_file(path: Path, text: str, *, create: bool) -> None:
    """Add ``text`` to ``path`` and return once it is on disk.

    With ``create`` the file starts out empty. Without it a missing file raises
    ``FileNotFoundError``. After a crash or an error the file may end partway
    through ``text``.
    """
    flags = os.O_WRONLY | (os.O_CREAT | os.O_TRUNC if create else os.O_APPEND)
    with os.fdopen(os.open(path, flags, 0o666), "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if create:
        _sync_directory(path.parent)

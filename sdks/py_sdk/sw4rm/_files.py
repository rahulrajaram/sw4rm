"""Replace a file so that a crash leaves either the old or the new contents."""
from __future__ import annotations

import os
from pathlib import Path


def replace_file(temp_path: Path, path: Path, text: str) -> None:
    """Write ``text`` to ``temp_path``, then move it over ``path``.

    Both files must be in the same directory. An existing ``temp_path`` keeps
    its permissions. Everything is on disk before this returns, and a failure
    leaves no temporary file behind.
    """
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(text)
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

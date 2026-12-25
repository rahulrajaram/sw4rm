"""Replace a file so that a crash leaves either the old or the new contents."""
from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path
from typing import Callable, Iterable, Optional


def replace_file(
    path: Path,
    text: str,
    *,
    private: bool = False,
    prepare: Optional[Callable[[int], None]] = None,
) -> None:
    """Write ``text`` to a new file in the same directory, then move it over ``path``.

    Only the owner can read a new file. An existing ``path`` keeps its
    permissions, except that ``private`` takes them from everybody else.
    ``prepare`` gets the descriptor of the complete file before the move.
    Everything is on disk before this returns, and a failure leaves no
    temporary file behind.
    """
    mode = 0o600
    if not private:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except FileNotFoundError:
            pass

    # The name is new, so writers never share a file. Everything goes through
    # the open file, because the name could by then lead somewhere else.
    # Only a part of the old name is in it, as names have a limit of 255 bytes.
    temp_path = path.with_name(f".{path.name[:50]}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if os.name != "nt":
                os.fchmod(f.fileno(), mode)
            f.flush()
            os.fsync(f.fileno())
            if prepare is not None:
                prepare(f.fileno())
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

    With ``create`` the file starts out empty, and only the owner can read it
    if it is new. Without it a missing file raises
    ``FileNotFoundError``. After a crash or an error the file may end partway
    through ``text``.
    """
    flags = os.O_WRONLY | (os.O_CREAT | os.O_TRUNC if create else os.O_APPEND)
    with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if create:
        _sync_directory(path.parent)


def set_aside(path: Path, suffixes: Iterable[str]) -> Path:
    """Rename a damaged file, and those named after it, so nothing overwrites them.

    Returns the new name of ``path``.
    """
    kept = path.with_name(f"{path.name}.damaged-{uuid.uuid4().hex}")
    for suffix in ("", *suffixes):
        try:
            os.rename(f"{path}{suffix}", f"{kept}{suffix}")
        except FileNotFoundError:
            pass
    _sync_directory(path.parent)
    return kept

"""Append-only log of activity changes made since the last full save.

The first line names the full save the log extends. Every later line holds one
save: ``{"remove": [message_id, ...], "put": [record, ...]}``, with removals
applied first. A put record keeps its place in the order if it is already there.
The JavaScript and Rust SDKs read and write the same format.

A full save starts a new generation and names the one it follows. A log of that
earlier generation is left over from a crash between the two files, and is
ignored. A log of any other generation belongs to a different full save. The
other SDKs do not name the earlier one, so beside their snapshots it is ignored.
"""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from ._files import append_file

logger = logging.getLogger(__name__)

_VERSION = "1.0"

# Small buffers would otherwise be rewritten every few saves.
_MIN_LIMIT_BYTES = 64 * 1024


def new_generation() -> str:
    """Name for a full save and the log that extends it."""
    return uuid.uuid4().hex


def _line(entry: Dict[str, Any]) -> bytes:
    return json.dumps(entry, separators=(",", ":")).encode("ascii") + b"\n"


def _parse(line: bytes) -> Dict[str, Any]:
    entry = json.loads(line)
    if not isinstance(entry, dict):
        raise ValueError("activity log line must hold an object")
    return entry


class ActivityJournal:
    """Append-only companion of one activity snapshot. Assumes a single writer."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.stop()

    def stop(self) -> None:
        """Refuse appends until the next full save."""
        self._generation: Optional[str] = None
        self._size = 0
        self._limit = 0

    def start(self, generation: str, snapshot_size: int) -> None:
        """Begin an empty log for the full save that was just written."""
        self._generation = generation
        self._size = 0
        # Rewriting everything only after the log has grown as large as the
        # snapshot keeps the average cost of a save proportional to the change.
        self._limit = max(snapshot_size, _MIN_LIMIT_BYTES)

    def append(self, entry: Dict[str, Any]) -> bool:
        """Durably add one save. Returns False if a full save is needed instead."""
        if self._generation is None or self._size >= self._limit:
            return False
        text = _line(entry)
        create = self._size == 0
        if create:
            text = _line({"generation": self._generation, "version": _VERSION}) + text

        # A failed append may leave half a line, which nothing may follow.
        generation, self._generation = self._generation, None
        try:
            append_file(self.path, text.decode("ascii"), create=create)
        except FileNotFoundError:
            return False
        self._generation = generation
        self._size += len(text)
        return True

    def generation_on_disk(self) -> Optional[str]:
        """Name the full save that the saved log extends, or None if none is known."""
        try:
            with open(self.path, "rb") as file:
                return _parse(file.readline().rstrip(b"\n")).get("generation")
        except (FileNotFoundError, ValueError):
            return None

    def replay(
        self,
        generation: Optional[str],
        follows: Optional[str],
        snapshot_size: int,
        names_previous: bool = True,
    ) -> List[Dict[str, Any]]:
        """Return the saves made since full save ``generation``, oldest first.

        ``follows`` is the generation before it. ``names_previous`` is false for
        a snapshot of an SDK that does not store that. An unfinished last line
        belongs to a save that never completed and is dropped. An unreadable
        line, or a log that extends another full save, raises ``ValueError``.
        """
        self.stop()
        if generation is not None:
            self.start(generation, snapshot_size)
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return []

        *lines, unfinished = data.split(b"\n")
        if not lines:
            return []
        header = _parse(lines[0])
        if follows is not None and header.get("generation") == follows != generation:
            return []  # left over from a crash, whatever version wrote it
        if header.get("version") != _VERSION:
            raise ValueError(
                f"activity log has version {header.get('version')!r}, but this SDK reads only "
                f"{_VERSION!r}. A newer SDK may have written it"
            )
        if not isinstance(header.get("generation"), str):
            raise ValueError("activity log has no generation")
        if header["generation"] != generation:
            if len(lines) == 1 or not names_previous:
                return []
            raise ValueError(f"{self.path} holds changes to another snapshot")
        entries = [_parse(line) for line in lines[1:]]
        for entry in entries:
            if not isinstance(entry.get("remove"), list) or not isinstance(entry.get("put"), list):
                raise ValueError("activity log entry requires remove and put lists")
        self._size = len(data)
        if unfinished:
            logger.warning("Dropped an unfinished save at the end of %s", self.path)
            self.stop()
        return entries

    def clear(self) -> None:
        """Delete the log."""
        self.stop()
        self.path.unlink(missing_ok=True)

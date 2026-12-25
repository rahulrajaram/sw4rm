"""Append-only log of activity changes made since the last full save.

The first line names the full save the log extends. Every later line holds one
save: ``{"remove": [message_id, ...], "put": [record, ...]}``, with removals
applied first. A put record keeps its place in the order if it is already there.

A full save starts a new generation, so a log left over from an earlier one no
longer matches and is ignored. That makes a crash between the two files safe.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from ._files import append_file

# Small buffers would otherwise be rewritten every few saves.
_MIN_LIMIT_BYTES = 64 * 1024


def new_generation() -> str:
    """Name for a full save and the log that extends it."""
    return uuid.uuid4().hex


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
        text = json.dumps(entry, separators=(",", ":")) + "\n"
        create = self._size == 0
        if create:
            header = {"generation": self._generation, "version": "1.0"}
            text = json.dumps(header, separators=(",", ":")) + "\n" + text

        # A failed append may leave half a line, which nothing may follow.
        generation, self._generation = self._generation, None
        try:
            append_file(self.path, text, create=create)
        except FileNotFoundError:
            return False
        self._generation = generation
        self._size += len(text.encode("utf-8"))
        return True

    def replay(self, generation: Optional[str], snapshot_size: int) -> List[Dict[str, Any]]:
        """Return the saves made since full save ``generation``, oldest first.

        An unfinished last line belongs to a save that never completed and is
        dropped. Any other unreadable line raises ``ValueError``.
        """
        self.stop()
        if generation is None:
            return []
        self.start(generation, snapshot_size)
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return []

        *lines, unfinished = data.split(b"\n")
        if not lines:
            return []
        header = json.loads(lines[0])
        if not isinstance(header, dict) or "generation" not in header:
            raise ValueError("activity log has no generation")
        if header["generation"] != generation:
            return []
        if header.get("version") != "1.0":
            raise ValueError(f"unsupported activity log version {header.get('version')!r}")
        entries = [json.loads(line) for line in lines[1:]]
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("remove"), list)
                or not isinstance(entry.get("put"), list)
            ):
                raise ValueError("activity log entry requires remove and put lists")
        self._size = len(data)
        if unfinished:
            self.stop()
        return entries

    def clear(self) -> None:
        """Delete the log."""
        self.stop()
        self.path.unlink(missing_ok=True)

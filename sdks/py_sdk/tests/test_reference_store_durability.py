"""The reference stores keep committed messages and tasks through a power loss."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "sdks/py_sdk/reference-services/hive"))
sys.path.insert(0, str(ROOT))

import state_store  # noqa: E402
from a2a_gateway.adapter import SqliteTaskStore  # noqa: E402

FULL = 2  # SQLite's value for synchronous=FULL: sync the log on every commit


def _synchronous(con) -> int:
    try:
        return con.execute("PRAGMA synchronous").fetchone()[0]
    finally:
        con.close()


def test_router_store_syncs_every_commit(tmp_path: Path) -> None:
    assert _synchronous(state_store._connect(tmp_path / "router.sqlite3")) == FULL


def test_gateway_store_syncs_every_commit(tmp_path: Path) -> None:
    assert _synchronous(SqliteTaskStore(str(tmp_path / "tasks.db"))._connect()) == FULL

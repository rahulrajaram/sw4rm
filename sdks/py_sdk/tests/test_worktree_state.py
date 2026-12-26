"""The local worktree state machine (spec 16) and what it stores."""
from __future__ import annotations

import json
import time

import pytest

from sw4rm.worktree_policies import (
    DefaultWorktreePolicy,
    PersistentWorktreeState,
    WorktreePersistence,
)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "worktree.json"


def _state(path, **options) -> PersistentWorktreeState:
    return PersistentWorktreeState(persistence=WorktreePersistence(str(path)), **options)


@pytest.mark.parametrize("content", [
    b"", b"{", b"\xff", b"[]", b"{}", b'{"binding": []}', b'{"binding": {"repo_id": "r"}}',
    b'{"binding": null, "version": "99"}',
    b'{"binding": {"repo_id": "r", "worktree_id": "w", "bound_at": 1, "metadata": 5}}',
])
def test_a_damaged_file_is_reported_and_kept(path, content):
    path.write_bytes(content)
    with pytest.raises(ValueError, match="worktree.json"):
        _state(path)
    assert path.read_bytes() == content


def test_a_binding_that_cannot_be_saved_does_not_count(path, monkeypatch):
    errors = []

    class Policy(DefaultWorktreePolicy):
        def on_bind_error(self, repo_id, worktree_id, error):
            errors.append(str(error))

    state = _state(path, policy=Policy())

    def full_disk(*args):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(state._persistence, "save_binding", full_disk)
        assert state.bind("repo", "home") is False
        assert (state.state, state.current(), errors) == ("BIND_FAILED", None, ["disk full"])
    assert state.bind("repo", "home") is True
    with monkeypatch.context() as broken:
        broken.setattr(state._persistence, "save_binding", full_disk)
        assert state.unbind() is False
        assert state.state == "BOUND_HOME"
    assert _state(path).current().worktree_id == "home"


def test_unbind_reports_the_worktree_that_it_left_if_a_switch_expires_meanwhile(path, monkeypatch):
    left = []

    class Policy(DefaultWorktreePolicy):
        def after_unbind(self, binding):
            left.append(binding.worktree_id)

    state = _state(path, policy=Policy())
    state.bind("repo", "home")
    state.request_switch("repo", "away")
    state.approve_switch(60_000)
    save = state._persistence.save_binding

    def slow_save(binding):
        state.revert_to_home()  # what the timer of the switch calls
        save(binding)

    monkeypatch.setattr(state._persistence, "save_binding", slow_save)
    assert state.unbind() is True
    assert (left, state.state, state.current()) == (["away"], "UNBOUND", None)


def test_unbind_clears_a_failed_bind(path, monkeypatch):
    state = _state(path)
    monkeypatch.setattr(state._policy, "before_bind", lambda *args: 1 / 0)
    assert state.bind("repo", "home") is False
    assert state.state == "BIND_FAILED"
    assert state.unbind() is True
    assert state.state == "UNBOUND"


def test_binding_again_ends_a_switch(path):
    state = _state(path)
    state.bind("repo", "home")
    state.request_switch("repo", "other")
    state.approve_switch(ttl_ms=60_000)
    assert state.bind("repo", "new-home")
    status = state.status()
    assert (status["state"], status["home_worktree_id"]) == ("BOUND_HOME", "new-home")
    assert "switch_ttl_ms" not in status
    assert state._switch_timer is None


def test_a_failed_bind_ends_a_switch(path, monkeypatch):
    """The other worktree must not stay in use past the time that was approved."""
    state = _state(path)
    state.bind("repo", "home")
    state.request_switch("repo", "other")
    state.approve_switch(ttl_ms=60_000)
    monkeypatch.setattr(state._policy, "before_bind", lambda *args: 1 / 0)
    assert state.bind("repo", "third") is False
    assert (state.state, state.current().worktree_id) == ("BIND_FAILED", "home")
    assert "switch_ttl_ms" not in state.status()
    assert state._switch_timer is None


def test_a_restart_ends_a_switch(path):
    state = _state(path)
    state.bind("repo", "home", {"branch": "main"})
    state.request_switch("repo", "other")
    state.approve_switch(ttl_ms=60_000)
    try:
        restarted = _state(path)
        assert (restarted.state, restarted.current().worktree_id) == ("BOUND_HOME", "home")
        assert restarted.current().metadata == {"branch": "main"}
        assert restarted.request_switch("repo", "other")
    finally:
        state.revert_to_home()


def test_a_switch_ends_after_its_time(path):
    state = _state(path)
    state.bind("repo", "home")
    state.request_switch("repo", "other")
    state.approve_switch(ttl_ms=20)
    deadline = time.monotonic() + 30
    while state.state != "BOUND_HOME" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (state.state, state.current().worktree_id) == ("BOUND_HOME", "home")


def test_a_file_from_an_older_release_loads(path):
    path.write_text(json.dumps({
        "binding": {"repo_id": "r", "worktree_id": "w", "bound_at": 1, "metadata": {}},
        "version": "1.0",
    }))
    assert _state(path).status()["state"] == "BOUND_HOME"

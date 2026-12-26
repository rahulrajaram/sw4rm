"""A refused transition has no effect, and its error has both documented forms."""
from __future__ import annotations

import inspect
import json

import pytest

from sw4rm import exceptions
from sw4rm.runtime.agent import Agent, AgentState, StateTransitionError
from sw4rm.state_transitions import _VALID_TRANSITIONS

# method, arguments, the states it is documented to leave, the state it leads to
METHODS = [
    ("start", (), {1}, 2), ("schedule", ("t",), {2}, 3), ("run", (), {3, 5, 6, 8}, 4),
    ("wait", (), {4}, 5), ("wait_resources", (), {4}, 6), ("suspend", (), {4}, 7),
    ("resume", (), {7}, 8), ("complete", (), {4}, 9), ("ready", (), {9}, 2),
    ("fail", ("why",), {1, 4, 6, 7, 11, 12}, 10), ("shutdown", (), {4, 12}, 11),
    ("recover", (), {10}, 12), ("complete_recovery", (), {12}, 2),
    ("fail_recovery", ("why",), {12}, 10),
]


class Recording(Agent):
    def __init__(self):
        super().__init__("a", "A")
        self.hooks = []


for _name, _ in inspect.getmembers(Agent, inspect.isfunction):
    if _name.startswith("on_"):
        setattr(Recording, _name, lambda self, *a, _hook=_name, **k: self.hooks.append(_hook))


@pytest.mark.parametrize("name, args, sources, target", METHODS)
@pytest.mark.parametrize("state", sorted(_VALID_TRANSITIONS))
def test_every_method_in_every_state(name, args, sources, target, state):
    agent = Recording()
    agent._state, agent._current_task_id, agent._failure_reason = state, "old", "before"
    if state in sources:
        getattr(agent, name)(*args)
        assert agent.state == target
        return
    with pytest.raises(StateTransitionError):
        getattr(agent, name)(*args)
    assert (agent.state, agent.current_task_id, agent.failure_reason) == (state, "old", "before")
    assert agent.hooks == []


def test_the_error_has_both_documented_forms():
    with pytest.raises(exceptions.StateTransitionError) as caught:
        Agent("a", "A").schedule("t")
    error = caught.value
    assert isinstance(error, StateTransitionError)
    # state-machines.md
    assert (error.current_state, error.target_state) == (AgentState.INITIALIZING, AgentState.SCHEDULED)
    assert str(error) == "Invalid state transition: INITIALIZING -> SCHEDULED"
    # exceptions.md
    assert (error.current_state, error.requested_state) == ("INITIALIZING", "SCHEDULED")
    assert not error.current_state != "INITIALIZING" and error.current_state != "RUNNING"
    assert not error.current_state != AgentState.INITIALIZING
    assert f"{error.current_state}" == "INITIALIZING"
    assert error.allowed_transitions == ["RUNNABLE", "FAILED"]


def test_the_preemption_message_of_the_readme_reaches_the_safe_point():
    agent = Agent("a", "A")
    payload = b'{"type": "PREEMPT_REQUEST", "reason": "urgent"}'
    agent.on_control({"content_type": "application/json", "payload": payload})
    assert agent.safe_point()


@pytest.mark.parametrize("target, obeys", [("", True), (" ", True), (None, True), ("a", True), ("b", False)])
def test_a_control_message_without_a_target_is_for_everybody(target, obeys):
    agent = Agent("a", "A")
    payload = json.dumps({"type": "PREEMPT_REQUEST", "to": target}).encode()
    agent.on_control({"content_type": "application/json", "payload": payload})
    assert agent.safe_point() is obeys


@pytest.mark.parametrize("payload", [b"[]", b"3", b"null", b'"PREEMPT_REQUEST"', b"{", b"\xff"])
def test_a_control_payload_that_is_no_object_is_ignored(payload):
    agent = Agent("a", "A")
    agent.on_control({"content_type": "application/json", "payload": payload})
    assert not agent.safe_point()

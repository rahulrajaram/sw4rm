"""The Agent class follows the lifecycle in section 8 of the specification."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from sw4rm.runtime.agent import Agent, AgentState, StateTransitionError

SPEC = Path(__file__).resolve().parents[3] / "documentation" / "protocol" / "spec.md"
STATES = {name: value for name, value in vars(AgentState).items() if name.isupper() and value}
STATES.pop("_NAMES")


def _allowed_by_the_spec() -> set[tuple[str, str]]:
    diagram = re.search(
        r"\*\*Agent lifecycle\*\*\s*```mermaid(.*?)```", SPEC.read_text(encoding="utf-8"), re.S
    ).group(1)
    # Section 8.1 also requires COMPLETED to lead to RUNNABLE.
    return {("COMPLETED", "RUNNABLE"), *re.findall(r"([A-Z_]+) --> ([A-Z_]+)", diagram)}


@pytest.mark.skipif(not SPEC.exists(), reason="needs the repository documentation")
def test_transitions_match_the_specification() -> None:
    allowed = set()
    for name, state in STATES.items():
        agent = Agent("a", "A")
        agent._state = state
        allowed |= {(name, other) for other, target in STATES.items() if agent.can_transition_to(target)}
    assert allowed == _allowed_by_the_spec()


def _running(task: str = "t1") -> Agent:
    agent = Agent("a", "A")
    agent.start()
    agent.schedule(task)
    agent.run()
    return agent


def test_a_completed_agent_can_take_another_task() -> None:
    agent = _running()
    agent.on_control({"content_type": "application/json", "payload": b'{"type": "PREEMPT_REQUEST"}'})
    agent.complete()
    assert not agent.is_terminal()
    agent.ready()
    assert not agent.safe_point()  # the request was for the finished task
    agent.schedule("t2")
    agent.run()
    assert (agent.state, agent.current_task_id) == (AgentState.RUNNING, "t2")


def test_only_a_completed_agent_becomes_ready() -> None:
    for agent in (Agent("a", "A"), _running()):
        with pytest.raises(StateTransitionError):
            agent.ready()


@pytest.mark.parametrize("reach", [
    lambda: Agent("a", "A"),
    lambda: _after("wait_resources"),
    lambda: _after("suspend"),
    lambda: _after("shutdown"),
])
def test_a_timeout_can_fail_the_agent(reach) -> None:
    agent = reach()
    agent.fail("timeout")
    assert (agent.state, agent.failure_reason) == (AgentState.FAILED, "timeout")


def _after(step: str) -> Agent:
    agent = _running()
    getattr(agent, step)()
    return agent


def test_a_recovery_can_be_abandoned() -> None:
    agent = _running()
    agent.fail("broken")
    agent.recover()
    agent.shutdown()
    assert agent.state == AgentState.SHUTTING_DOWN


def _request_preemption(agent: Agent) -> None:
    agent.on_control({"content_type": "application/json", "payload": b'{"type": "PREEMPT_REQUEST"}'})


@pytest.mark.parametrize("early", [True, False], ids=["before", "inside"])
def test_a_preemption_request_waits_for_the_outermost_block(early) -> None:
    agent = _running()
    if early:
        _request_preemption(agent)
    with agent.non_preemptible():
        with agent.non_preemptible():
            if not early:
                _request_preemption(agent)
            assert not agent.safe_point()
        assert not agent.safe_point()
    assert agent.safe_point()


def test_a_preemption_request_survives_an_exception_in_the_block() -> None:
    agent = _running()
    with pytest.raises(RuntimeError):
        with agent.non_preemptible():
            _request_preemption(agent)
            raise RuntimeError("broken")
    assert agent.safe_point()


def test_a_block_does_not_invent_a_request() -> None:
    agent = _running()
    with agent.non_preemptible():
        pass
    assert not agent.safe_point()

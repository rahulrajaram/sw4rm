"""The reference scheduler drives both agents from Router messages."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

HIVE_DIR = Path(__file__).resolve().parents[1] / "reference-services" / "hive"
if str(HIVE_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_DIR))

import scheduler_service as svc  # noqa: E402
from sw4rm.protos import common_pb2  # noqa: E402

RUN_PARAMS = [
    {"cmd_argv": ["python3", "api.py"], "confirm": True},
    {"cmd_argv": ["npm", "start"], "confirm": True},
]
PLAN = {
    "frontend": "build the ui",
    "backend": "build the api",
    "commands": {"frontend": {"run_cmd": "npm start"}, "backend": {"run_cmd": "python3 api.py"}},
}


class FakeRouter:
    def __init__(self, messages) -> None:
        self._items = [
            SimpleNamespace(seq=seq, msg=msg) for seq, msg in enumerate(messages, start=1)
        ]
        self.acked: list[int] = []
        self.given_up: list[int] = []
        self.ack_errors: list[Exception] = []
        self.sent: list[tuple[str, str, dict]] = []

    def stream_incoming(self, agent_id):
        return iter(self._items)

    def ack_delivery(self, agent_id, seq, message_id, permanent_failure=False):
        if self.ack_errors:
            raise self.ack_errors.pop()
        (self.given_up if permanent_failure else self.acked).append(seq)

    def send_message(self, envelope):
        command = json.loads(envelope["payload"])
        self.sent.append((command["to"], command["stage"], command["params"]))


def _message(content_type: str, body, producer: str = "user"):
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    return common_pb2.Envelope(
        message_id="m",
        producer_id=producer,
        correlation_id="c1",
        content_type=content_type,
        payload=payload,
    )


def _seed(body):
    return _message(svc._SEED_CONTENT_TYPE, body)


def _command(**body):
    return _message(svc._COMMAND_CONTENT_TYPE, body)


def _report(role: str, stage: str, status: str = "ok"):
    return _message(svc._REPORT_CONTENT_TYPE, {"stage": stage, "status": status}, role)


@pytest.fixture(autouse=True)
def llm_allowed(monkeypatch):
    monkeypatch.setenv("SW4RM_DEMO_ALLOW_LLM", "1")


@pytest.fixture
def run(monkeypatch):
    prompts: list[str] = []

    def _run(*messages, answer=PLAN):
        def fake_llm(prompt):
            prompts.append(prompt)
            if isinstance(answer, Exception):
                raise answer
            return answer, ""

        monkeypatch.setattr(svc, "run_claude_stream_json", fake_llm)
        monkeypatch.setattr(svc, "_transcript_append", lambda event: None)
        router = FakeRouter(messages)
        handler = svc.SchedulerStreamHandler(router, "scheduler")
        handler.run()
        return SimpleNamespace(router=router, sessions=handler.sessions, prompts=prompts)

    return _run


def _stages(result):
    return [(to, stage) for to, stage, _ in result.router.sent]


def test_seed_generates_then_runs_then_completes(run) -> None:
    result = run(
        _seed({"seed": "a todo app"}),
        _report("frontend", "generate"),
        _report("backend", "generate"),
        _report("backend", "run"),
        _report("frontend", "run"),
    )
    assert result.prompts == ["a todo app"]
    assert _stages(result) == [
        ("frontend", "generate"),
        ("backend", "generate"),
        ("backend", "run"),
        ("frontend", "run"),
    ]
    assert [params for _, _, params in result.router.sent[2:]] == RUN_PARAMS
    assert result.sessions["c1"]["done"] is True
    assert result.router.acked == [1, 2, 3, 4, 5]


def test_a_failed_agent_holds_back_the_run_stage(run) -> None:
    result = run(
        _seed({"seed": "x"}),
        _report("frontend", "generate"),
        _report("backend", "generate", status="error"),
    )
    assert ("backend", "run") not in _stages(result)


def test_run_command_goes_through_the_llm(run) -> None:
    result = run(
        _command(
            to="scheduler",
            stage="run",
            params={"commands": {"backend": {"run_cmd": "mine"}}, "prompt": "use uv"},
        )
    )
    assert "mine" in result.prompts[0] and "use uv" in result.prompts[0]
    # The LLM's commands are sent, not the caller's.
    assert [params for _, _, params in result.router.sent] == RUN_PARAMS


@pytest.mark.parametrize(
    "answer", [None, {}, {"commands": "no"}, {"commands": {"backend": {"run_cmd": "python3 api.py"}}}]
)
def test_unusable_run_answer_sends_nothing_and_is_acknowledged(run, answer) -> None:
    result = run(_command(stage="run"), answer=answer)
    assert result.router.sent == []
    assert result.router.acked == [1]


@pytest.mark.parametrize("stage", ["plan", "prompt"])
def test_plan_command_works_like_a_seed(run, stage) -> None:
    result = run(_command(stage=stage, params={"prompt": "an app"}))
    assert result.prompts == ["an app"]
    assert _stages(result) == [("frontend", "generate"), ("backend", "generate")]


@pytest.mark.parametrize("setting", [None, "", "0", "true"])
def test_messages_start_no_llm_call_unless_the_operator_allows_it(run, monkeypatch, caplog, setting) -> None:
    if setting is None:
        monkeypatch.delenv("SW4RM_DEMO_ALLOW_LLM")
    else:
        monkeypatch.setenv("SW4RM_DEMO_ALLOW_LLM", setting)
    result = run(
        _seed({"seed": "x"}), _command(stage="plan", params={"prompt": "x"}), _command(stage="run")
    )
    assert result.prompts == [] and result.router.sent == []
    assert result.router.acked == [1, 2, 3]
    assert caplog.text.count("SW4RM_DEMO_ALLOW_LLM=1") == 3


def test_plain_text_seed_is_used_as_is(run) -> None:
    assert run(_seed(b"plain words")).prompts == ["plain words"]


def test_messages_for_others_are_acknowledged_and_ignored(run) -> None:
    result = run(
        _command(to="frontend", stage="run"),
        _command(stage="plan", params={"seed": "  "}),
        _message("text/plain", b"hello"),
    )
    assert result.prompts == [] and result.router.sent == []
    assert result.router.acked == [1, 2, 3]


def test_failure_leaves_the_message_for_redelivery_and_continues(run) -> None:
    result = run(_seed({"seed": "x"}), _message("text/plain", b"next"), answer=RuntimeError("down"))
    assert result.router.acked == [2]
    assert result.router.given_up == []


def _redeliver(monkeypatch, times: int, llm, ack_errors=()):
    monkeypatch.setattr(svc, "run_claude_stream_json", llm)
    monkeypatch.setattr(svc, "_transcript_append", lambda event: None)
    router = FakeRouter([_seed({"seed": "x"})])
    router.ack_errors = list(ack_errors)
    handler = svc.SchedulerStreamHandler(router, "scheduler")
    for _ in range(times):
        handler.run()
    return router


def test_a_message_that_always_fails_is_given_up(monkeypatch) -> None:
    calls = []

    def llm(prompt):
        calls.append(prompt)
        raise RuntimeError("down")

    router = _redeliver(monkeypatch, svc._MAX_ATTEMPTS, llm)
    assert len(calls) == svc._MAX_ATTEMPTS
    assert router.acked == [] and router.given_up == [1]


def test_a_repeated_delivery_is_acknowledged_but_not_handled_again(monkeypatch) -> None:
    calls = []

    def llm(prompt):
        calls.append(prompt)
        return PLAN, ""

    router = _redeliver(monkeypatch, 2, llm, ack_errors=[RuntimeError("unavailable")])
    assert calls == ["x"]
    assert router.acked == [1]


def test_the_stream_is_reopened_after_an_error(monkeypatch) -> None:
    monkeypatch.setattr(svc, "_RECONNECT_SECONDS", 0)
    stop = threading.Event()
    opened = []

    class Router(FakeRouter):
        def stream_incoming(self, agent_id):
            opened.append(agent_id)
            if len(opened) == 1:
                raise ConnectionError("router restarting")
            stop.set()
            return super().stream_incoming(agent_id)

    router = Router([_message("text/plain", b"hello")])
    svc.SchedulerStreamHandler(router, "scheduler").serve(stop)
    assert router.acked == [1]


@pytest.mark.parametrize("body", [b"null", b"[]", b'"x"', b"7", b"not json"])
@pytest.mark.parametrize("content_type", [svc._REPORT_CONTENT_TYPE, svc._COMMAND_CONTENT_TYPE])
def test_malformed_payload_is_acknowledged(run, content_type, body) -> None:
    result = run(_message(content_type, body, "backend"))
    assert result.router.acked == [1] and result.router.sent == []


def test_seed_that_is_not_text_is_ignored(run) -> None:
    result = run(_seed({"seed": 5}))
    assert result.router.acked == [1] and result.prompts == []


def test_malformed_run_commands_do_not_stop_the_plan(run) -> None:
    plan = {"frontend": "ui", "backend": "api", "commands": {"backend": "cd backend"}}
    result = run(_seed({"seed": "x"}), answer=plan)
    assert _stages(result) == [("frontend", "generate"), ("backend", "generate")]
    assert result.router.acked == [1]


@pytest.mark.parametrize("key", ["prompt", "instructions", "text"])
def test_planner_prompt_aliases_reach_the_agents(run, key) -> None:
    plan = {"frontend": {key: "build the ui"}, "backend": {key: "build the api"}}
    result = run(_seed({"seed": "x"}), answer=plan)
    prompts = [params["prompt"] for _, _, params in result.router.sent]
    assert prompts[0].startswith("build the ui") and prompts[1].startswith("build the api")


UNSAFE = {
    "frontend": {"run_cmd": "cd frontend && python3 -m http.server 5173"},
    "backend": {"run_cmd": "python3 backend/server.py"},
}


def test_rejected_run_command_is_reported_and_neither_is_sent(run, caplog) -> None:
    result = run(_command(stage="run"), answer={"commands": UNSAFE})
    assert result.router.sent == [] and result.router.acked == [1]
    assert "frontend rejected, not sent: shell syntax is not allowed" in caplog.text
    assert "cd frontend &&" in caplog.text


def test_plan_with_a_rejected_run_command_generates_but_does_not_run(run, caplog) -> None:
    result = run(
        _seed({"seed": "x"}),
        _report("frontend", "generate"),
        _report("backend", "generate"),
        answer={**PLAN, "commands": UNSAFE},
    )
    assert _stages(result) == [("frontend", "generate"), ("backend", "generate")]
    assert "frontend rejected, not sent" in caplog.text


def test_run_prompt_examples_are_accepted_when_sent_back(run) -> None:
    prompt = svc._run_prompt({})
    commands = {
        role: {"run_cmd": next(
            line.split("example: ")[1] for line in prompt.splitlines()
            if line.startswith(f"{role.capitalize()} example: ")
        )}
        for role in ("backend", "frontend")
    }
    result = run(_command(stage="run"), answer={"commands": commands})
    assert [params["cmd_argv"] for _, _, params in result.router.sent] == [
        ["python3", "backend/server.py"],
        ["python3", "frontend/server.py"],
    ]

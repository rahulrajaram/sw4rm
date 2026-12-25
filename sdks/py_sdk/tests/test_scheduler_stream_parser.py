"""Regression tests for the reference scheduler's LLM stream parser.

R30 of the review triage: the post-loop reconstruction used to sit inside
the stream loop, so run_claude_stream_json returned (None, "") on the very
first stream line (dead primary path) and could deadlock on a full pipe.
These tests pin the fixed behavior with a fake `claude` process.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

HIVE_DIR = Path(__file__).resolve().parents[1] / "reference-services" / "hive"
if str(HIVE_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_DIR))

import scheduler_service as svc  # noqa: E402


class FakeProcess:
    def __init__(self, lines) -> None:
        self._lines = list(lines)
        self.wait_called = False

    @property
    def stdout(self):
        return iter(self._lines)

    def wait(self):
        self.wait_called = True


def _run(fake, monkeypatch) -> tuple:
    monkeypatch.setattr(svc.subprocess, "Popen", lambda *args, **kw: fake)
    monkeypatch.setattr(svc, "_log", lambda *args: None)
    monkeypatch.setattr(svc, "_transcript_append", lambda *args: None)
    monkeypatch.setattr(svc, "_read_session_id", lambda: None)
    return svc.run_claude_stream_json("build a demo")


def _delta_lines(text: str):
    yield json.dumps({"type": "stream_start"})
    yield json.dumps({
        "type": "content_block_start",
        "content_block": {"type": "text", "text": ""},
    })
    # Split into two deltas so the reconstruction concatenates them.
    half = len(text) // 2
    for frag in (text[:half], text[half:]):
        yield json.dumps({
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": frag},
        })


def test_reconstructed_json_reaches_the_post_loop_path(monkeypatch) -> None:
    """No 'result' event: the post-loop JSON parse must reconstruct the text.

    Before R30 the function returned (None, \"\") on the first event line, so
    the reconstructed document was never returned.
    """
    payload = '{"decision": "approve", "n": 1}'
    fake = FakeProcess(_delta_lines(payload))
    result_obj, full_text = _run(fake, monkeypatch)
    assert fake.wait_called
    assert result_obj == {"decision": "approve", "n": 1}
    assert full_text == payload


def _fake_cli(tmp_path, monkeypatch, body: str) -> None:
    """Put a real `claude` executable in place of the CLI."""
    cli = tmp_path / "claude"
    cli.write_text(f"#!{sys.executable}\nimport json, sys, time\n{body}")
    cli.chmod(0o755)
    monkeypatch.setattr(svc.shutil, "which", lambda name: str(cli))
    monkeypatch.setattr(svc, "_transcript_append", lambda *args: None)
    monkeypatch.setattr(svc, "_session_dir", lambda: tmp_path)
    monkeypatch.setattr(svc, "_SESSION_READY", False)


def test_output_larger_than_the_pipe_does_not_deadlock(monkeypatch, tmp_path) -> None:
    """Waiting for the child before reading its output would hang here."""
    _fake_cli(tmp_path, monkeypatch, (
        "for part in ['{\"report\": \"'] + ['x' * 1000] * 300 + ['\"}']:\n"
        "    print(json.dumps({'type': 'content_block_delta',\n"
        "                      'delta': {'type': 'text_delta', 'text': part}}))\n"
    ))
    started = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real_popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(svc.subprocess, "Popen", popen)
    results = []
    worker = threading.Thread(
        target=lambda: results.append(svc.run_claude_stream_json("ping")), daemon=True
    )
    worker.start()
    worker.join(timeout=30)
    hung = worker.is_alive()
    if hung:
        started[0].kill()
    assert not hung
    assert results[0][0] == {"report": "x" * 300_000}


def test_empty_stream_returns_none_without_nameerror(monkeypatch) -> None:
    """An empty stdout must not raise NameError on the post-loop bind."""
    fake = FakeProcess([])
    result_obj, full_text = _run(fake, monkeypatch)
    assert fake.wait_called
    assert result_obj is None
    assert full_text == ""


def test_session_id_file_is_private_and_atomic(monkeypatch, tmp_path) -> None:
    """The session-id cache lives outside the package tree, is written 0600
    via exclusive creation, and never leaves a temp file behind (R35)."""
    monkeypatch.setattr(svc, "_session_dir", lambda: tmp_path)
    svc._write_session_id("session-abc")
    target = tmp_path / "scheduler_session_id"
    assert target.read_text(encoding="utf-8") == "session-abc"
    assert (target.stat().st_mode & 0o777) == 0o600
    leftovers = [p for p in tmp_path.iterdir() if p.name != "scheduler_session_id"]
    assert leftovers == [], f"temp files left behind: {leftovers}"
    assert svc._read_session_id() == "session-abc"


def test_plan_and_dispatch_generate_shared_path(monkeypatch) -> None:
    """R45: the seed and CONTROL handlers share one plan+dispatch helper."""
    sent = []
    monkeypatch.setattr(svc, "_send", lambda router, agent, mtype, ct, payload, corr: sent.append((ct, payload, corr)))
    monkeypatch.setattr(svc, "_transcript_append", lambda *args: None)
    monkeypatch.setattr(svc, "_log", lambda *args: None)
    monkeypatch.setattr(svc, "_log_error", lambda *args: None)

    result = {
        "frontend": {"prompt": "build the ui", "expected_artifacts": ["frontend/index.html"]},
        "backend": {"prompt": "build the api"},
        "commands": {"frontend": {"run_cmd": "npm start"}, "backend": {"run_cmd": "python3 server.py"}},
    }
    sessions = {}
    ok = svc._plan_and_dispatch_generate(None, "agent-1", "corr-1", result, sessions)
    assert ok is True
    assert len(sent) == 2
    roles = {json.loads(p)["to"] for _, p, _ in sent}
    assert roles == {"frontend", "backend"}
    sess = sessions["corr-1"]
    assert sess["plan"]["frontend"]["prompt"].startswith("build the ui")
    assert "Respond with JSON ONLY" in json.loads(sent[0][1])["params"]["prompt"]
    assert sess["run_argvs"] == {"frontend": ["npm", "start"], "backend": ["python3", "server.py"]}

    bad = svc._plan_and_dispatch_generate(None, "agent-1", "corr-2", {"frontend": {"prompt": "x"}}, sessions)
    assert bad is False
    assert sent[-1][2] == "corr-1"
    assert len([p for _, p, c in sent if c == "corr-2"]) == 0


def test_auth_error_hint_is_logged(monkeypatch) -> None:
    """The auth diagnostic still fires on streamed error text."""
    hints = []
    monkeypatch.setattr(svc, "_log", hints.append)
    monkeypatch.setattr(svc, "_transcript_append", lambda *args: None)
    monkeypatch.setattr(svc, "_read_session_id", lambda: None)
    lines = [
        json.dumps({"type": "content_block_delta",
                    "delta": {"type": "text_delta",
                              "text": "Invalid API key: please log in"}}),
    ]
    fake = FakeProcess(lines)
    monkeypatch.setattr(svc.subprocess, "Popen", lambda *args, **kw: fake)
    result_obj, full_text = svc.run_claude_stream_json("ping")
    assert result_obj is None
    assert "Invalid API key" in full_text
    assert any("Invalid API key" in hint for hint in hints)


def test_child_is_reaped_when_the_result_arrives(monkeypatch, tmp_path) -> None:
    """The answer comes before the CLI exits; the child must not stay behind."""
    cli = tmp_path / "claude"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, time\n"
        "print(json.dumps({'type': 'result', 'result': '{\"ok\": 1}'}), flush=True)\n"
        "time.sleep(60)\n"
    )
    cli.chmod(0o755)
    started = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real_popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(svc.shutil, "which", lambda name: str(cli))
    monkeypatch.setattr(svc.subprocess, "Popen", popen)
    monkeypatch.setattr(svc, "_CLAUDE_EXIT_TIMEOUT_SECONDS", 0.1, raising=False)
    monkeypatch.setattr(svc, "_transcript_append", lambda *args: None)
    monkeypatch.setattr(svc, "_read_session_id", lambda: None)
    try:
        assert svc.run_claude_stream_json("ping") == ({"ok": 1}, '{"ok": 1}')
        assert started[0].returncode is not None
        assert started[0].stdout.closed
    finally:
        started[0].kill()
        started[0].wait()


RESULT = "print(json.dumps({'type': 'result', 'session_id': 'sid-1', 'result': '{\"ok\": 1}'}))\n"


def test_a_successful_call_is_continued_by_the_next(monkeypatch, tmp_path) -> None:
    _fake_cli(tmp_path, monkeypatch, RESULT)
    events = []
    monkeypatch.setattr(svc, "_transcript_append", events.append)
    assert "--resume" not in svc._claude_command("one")
    assert svc.run_claude_stream_json("one")[0] == {"ok": 1}
    assert svc._claude_command("two")[-2:] == ["--resume", "sid-1"]
    assert [(e["event"], e["session_id"]) for e in events] == [("llm_call", "sid-1")]


def test_a_failed_call_is_not_continued(monkeypatch, tmp_path) -> None:
    _fake_cli(tmp_path, monkeypatch, "print('No conversation found')\n")
    svc._write_session_id("sid-1")
    monkeypatch.setattr(svc, "_SESSION_READY", True)
    assert svc.run_claude_stream_json("one") == (None, "")
    assert "--resume" not in svc._claude_command("two")


def test_streamed_answer_keeps_the_session_and_transcript(monkeypatch, tmp_path) -> None:
    """The answer is streamed text, and the result event only names the session."""
    _fake_cli(tmp_path, monkeypatch, (
        "print(json.dumps({'type': 'content_block_delta',\n"
        "                  'delta': {'type': 'text_delta', 'text': '{\"ok\": 1}'}}))\n"
        "print(json.dumps({'type': 'result', 'session_id': 'sid-2'}))\n"
    ))
    events = []
    monkeypatch.setattr(svc, "_transcript_append", events.append)
    assert svc.run_claude_stream_json("one")[0] == {"ok": 1}
    assert svc._read_session_id() == "sid-2"
    assert [e["event"] for e in events] == ["llm_stream_summary", "llm_call"]


@pytest.mark.parametrize("fenced", [
    '```json\n{"a": 1}\n```',
    '```json\n{"a": 1}```',
    '```json {"a": 1}```',
    '```\n{"a": 1}',
    ' {"a": 1} ',
])
def test_code_fence_is_removed(fenced) -> None:
    assert svc._strip_code_fence(fenced) == '{"a": 1}'

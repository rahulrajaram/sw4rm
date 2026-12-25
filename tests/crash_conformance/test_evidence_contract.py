# Copyright 2025 Rahul Rajaram
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Fast regression tests for crash-conformance evidence integrity."""

from __future__ import annotations

from contextlib import contextmanager
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import grpc
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from conformance_contract import (  # noqa: E402
    REQUIRED_SCENARIOS,
    SCHEMA_VERSION,
    inventory_errors,
    result_errors,
    scorecard_errors,
    summarize,
)
from harness import CrashHarness, read_child_line  # noqa: E402
from test_crash_scenarios import _assert_passed  # noqa: E402


def _completed(name: str, returncode: int, *markers: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        [sys.executable, "run_one.py", name],
        returncode,
        "\n".join(markers) + ("\n" if markers else ""),
        "",
    )


# Generous: these limits only stop a hung child from blocking the suite. Starting
# Python can take over a second on a busy machine.
CHILD_TIMEOUT = 30


@contextmanager
def _binary_child(source: str):
    """Run a tiny pipe-writing child with bounded, scoped cleanup."""
    child = subprocess.Popen(
        [sys.executable, "-u", "-c", source],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        bufsize=0,
    )
    try:
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()
        if child.stderr is not None:
            child.stderr.close()


def test_read_child_line_preserves_events_from_one_os_write() -> None:
    source = "import os, time; os.write(1, b'FIRST\\nSECOND\\n'); time.sleep(5)"
    with _binary_child(source) as child:
        assert read_child_line(child, timeout=CHILD_TIMEOUT) == "FIRST"
        assert read_child_line(child, timeout=CHILD_TIMEOUT) == "SECOND"


def test_read_child_line_partial_event_obeys_deadline() -> None:
    source = "import os, time; os.write(1, b'PARTIAL'); time.sleep(60)"
    with _binary_child(source) as child:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="deadline"):
            read_child_line(child, timeout=0.1)
        # Well before the child's own exit, with room for a busy machine.
        assert time.monotonic() - started < CHILD_TIMEOUT / 2


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("import os; os.write(1, b'EOF')", "exited before completing"),
        ("import os, time; os.write(1, b'x' * 8193); time.sleep(5)", "exceeds 8192"),
    ],
)
def test_read_child_line_rejects_eof_and_oversized_events(
    source: str, message: str
) -> None:
    with _binary_child(source) as child:
        with pytest.raises(RuntimeError, match=message):
            read_child_line(child, timeout=CHILD_TIMEOUT)


def test_run_one_exception_has_no_accepted_verdict_and_still_cleans_up() -> None:
    """A raised scenario is a harness error, even if cleanup runs."""
    code = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(HERE)!r})
        import run_one

        class FakeHarness:
            def stop_all(self):
                print("CLEANUP", flush=True)

        def exploding_scenario(_harness):
            raise RuntimeError("injected scenario failure")

        run_one.CrashHarness = FakeHarness
        run_one.SCENARIOS = [("SX", "synthetic invariant", exploding_scenario)]
        sys.argv = ["run_one.py", "SX"]
        run_one.main()
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(HERE.parent.parent),
        capture_output=True,
        text=True,
        timeout=CHILD_TIMEOUT,
        check=False,
    )

    assert completed.returncode != 0
    assert "CLEANUP" in completed.stdout
    assert "RESULT:SX:" not in completed.stdout


def test_harness_cleans_up_only_its_automatic_workdir() -> None:
    harness = CrashHarness()
    workdir = harness.workdir
    try:
        assert workdir.is_dir()
    finally:
        harness.stop_all()
    assert not workdir.exists()


def test_harness_preserves_caller_supplied_workdir(tmp_path: Path) -> None:
    workdir = tmp_path / "caller-workdir"
    harness = CrashHarness(workdir=workdir)
    marker = workdir / "retain.txt"
    marker.write_text("caller-owned")
    harness.stop_all()

    assert workdir.is_dir()
    assert marker.read_text() == "caller-owned"


def test_unexpected_scenario_exception_is_error_row_and_main_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import run_scenarios

    def exploding_scenario(_harness: CrashHarness) -> tuple[str, str]:
        raise RuntimeError("injected scenario failure")

    monkeypatch.setattr(
        run_scenarios,
        "SCENARIOS",
        tuple((name, f"invariant for {name}", exploding_scenario) for name in REQUIRED_SCENARIOS),
    )
    scorecard = tmp_path / "scorecard.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_scenarios.py", "--scorecard", str(scorecard)],
    )

    assert run_scenarios.main() == 1
    payload = json.loads(scorecard.read_text())
    assert payload["summary"] == {"pass": 0, "fail": 0, "error": 6}
    assert {row["status"] for row in payload["results"]} == {"error"}


def test_nonzero_child_with_forged_fail_marker_is_rejected() -> None:
    with pytest.raises(AssertionError, match="harness exited 1"):
        _assert_passed("S1", _completed("S1", 1, "RESULT:S1:fail"))


def test_only_a_pass_verdict_is_accepted() -> None:
    _assert_passed("S1", _completed("S1", 0, "RESULT:S1:pass"))
    with pytest.raises(AssertionError, match="did not hold"):
        _assert_passed("S1", _completed("S1", 0, "RESULT:S1:fail"))


def test_a_router_that_loses_its_messages_fails_the_suite() -> None:
    """The real S2a scenario, with a router whose database is gone after the crash."""
    code = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(HERE)!r})
        import run_one

        class LosesTheDatabase(run_one.CrashHarness):
            def kill9(self, service):
                super().kill9(service)
                for path in self.workdir.glob("router.sqlite3*"):
                    path.unlink()

        run_one.CrashHarness = LosesTheDatabase
        sys.argv = ["run_one.py", "S2a"]
        run_one.main()
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=240, check=False,
    )
    assert "RESULT:S2a:fail" in completed.stdout, completed.stdout + completed.stderr
    with pytest.raises(AssertionError, match="did not hold"):
        _assert_passed("S2a", completed)


def test_the_runner_records_a_failed_invariant_and_exits_with_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import run_scenarios

    def scenario(verdict: str):
        return lambda _harness: (verdict, f"measured {verdict}")

    for failing, code in (("S3", 1), (None, 0)):
        monkeypatch.setattr(run_scenarios, "SCENARIOS", tuple(
            (name, f"invariant for {name}", scenario("fail" if name == failing else "pass"))
            for name in REQUIRED_SCENARIOS))
        scorecard = tmp_path / "scorecard.json"
        monkeypatch.setattr(sys, "argv", ["run_scenarios.py", "--scorecard", str(scorecard)])
        assert run_scenarios.main() == code
        assert json.loads(scorecard.read_text())["summary"]["fail"] == code


@pytest.mark.parametrize(
    ("name", "markers"),
    [
        ("S1", ("RESULT:S1:pass", "RESULT:S1:fail")),
        ("S1", ("RESULT:S1:fail", "RESULT:S1:fail")),
        ("S1", ("RESULT:S2a:pass",)),
        ("S1", ("RESULT:S1:skip",)),
    ],
)
def test_contradictory_duplicate_or_wrong_markers_are_rejected(
    name: str, markers: tuple[str, ...]
) -> None:
    with pytest.raises(AssertionError):
        _assert_passed(name, _completed(name, 0, *markers))


def _result(name: str, status: str = "pass") -> dict[str, object]:
    return {
        "scenario": name,
        "invariant": f"invariant for {name}",
        "status": status,
        "detail": f"measured {status} for {name}",
        "duration_s": 0.01,
    }


def _scorecard(statuses: dict[str, str] | None = None) -> dict[str, object]:
    results = [_result(name, (statuses or {}).get(name, "pass")) for name in REQUIRED_SCENARIOS]
    return {
        "schema_version": SCHEMA_VERSION,
        "results": results,
        "summary": summarize(results),
    }


def test_old_four_green_scorecard_is_incomplete() -> None:
    old_results = [_result(name) for name in ("S1", "S2a", "S2b", "S4")]
    payload = {
        "schema_version": 1,
        "results": old_results,
        "summary": {"pass": 4, "fail": 0},
    }
    errors = scorecard_errors(payload)
    assert "unsupported scorecard schema" in errors
    assert "missing scenario: S3" in errors
    assert "missing scenario: S5" in errors


def test_duplicate_scorecard_scenario_is_rejected() -> None:
    payload = _scorecard()
    payload["results"] = list(payload["results"]) + [_result("S1")]
    payload["summary"] = summarize(payload["results"])

    assert "duplicate scenario: S1" in scorecard_errors(payload)


def test_forged_scorecard_summary_is_rejected() -> None:
    payload = _scorecard()
    payload["summary"] = {"pass": 5, "fail": 1, "error": 0}

    assert "summary does not match results" in scorecard_errors(payload)


def test_measured_failure_is_valid_but_harness_error_is_rejected() -> None:
    measured_failure = _scorecard({"S3": "fail"})
    assert scorecard_errors(measured_failure) == ()

    harness_error = _scorecard({"S3": "error"})
    errors = scorecard_errors(harness_error)
    assert "S3: harness error" in errors


def test_registered_scenario_inventory_matches_acceptance_contract() -> None:
    from run_scenarios import SCENARIOS

    names = tuple(name for name, _invariant, _scenario in SCENARIOS)
    assert inventory_errors(names) == ()


@pytest.mark.parametrize("duration", [-1, float("nan"), float("inf"), True, "1"])
def test_invalid_duration_is_reported(duration: object) -> None:
    assert result_errors({**_result("S1"), "duration_s": duration}) == ("S1: invalid duration",)


def test_integer_duration_beyond_float_range_does_not_raise() -> None:
    assert result_errors({**_result("S1"), "duration_s": 10**400}) == ()


class _StreamError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode):
        super().__init__(code.name)
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code


class _FakeStream:
    """Yields its items, then raises."""

    def __init__(self, items: list, error: grpc.RpcError):
        self._items, self._error = list(items), error

    def __iter__(self):
        return self

    def __next__(self):
        if self._items:
            return self._items.pop(0)
        raise self._error

    def cancel(self) -> None:
        pass


# Items on each stream the scenario opens; the last stream delivers nothing.
_DELIVERIES = {"S2a": ([], []), "S2b": ([], [SimpleNamespace(seq=1, msg="s2b-msg")], [])}


@pytest.mark.parametrize("scenario", _DELIVERIES)
def test_lost_delivery_is_a_measured_fail_but_a_broken_router_is_an_error(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    import run_scenarios

    run = next(fn for name, _, fn in run_scenarios.SCENARIOS if name == scenario)
    monkeypatch.setattr(run_scenarios.grpc, "channel_ready_future", MagicMock())
    router = MagicMock()
    monkeypatch.setattr(run_scenarios, "_router_stub", lambda _port: router)

    def outcome(code: grpc.StatusCode) -> tuple[str, str]:
        router.StreamIncoming.side_effect = [
            _FakeStream(items, _StreamError(code)) for items in _DELIVERIES[scenario]
        ]
        return run(MagicMock(**{"start_router.return_value": 1}))

    assert outcome(grpc.StatusCode.DEADLINE_EXCEEDED)[0] == "fail"
    with pytest.raises(grpc.RpcError):
        outcome(grpc.StatusCode.UNAVAILABLE)


def test_custom_router_database_is_the_one_observed(tmp_path: Path) -> None:
    from run_scenarios import _router_stub
    from sw4rm.protos import router_pb2

    harness = CrashHarness(workdir=tmp_path / "work")
    custom = tmp_path / "custom.sqlite3"
    try:
        stub = _router_stub(harness.start_router(db_path=str(custom)))
        assert harness.router_db == custom
        stream = stub.StreamIncoming(router_pb2.StreamRequest(agent_id="consumer-1"), timeout=30)
        harness.wait_for_router_agent("consumer-1")
        stream.cancel()
    finally:
        harness.stop_all()


def test_custom_room_database_is_reported_and_reused(tmp_path: Path) -> None:
    harness = CrashHarness(workdir=tmp_path / "work")
    custom = tmp_path / "custom.sqlite3"
    try:
        harness.start_room(db_path=str(custom))
        harness.kill9("room")
        harness.start_room()
        assert harness.room_db == custom
        assert custom.exists()
        assert not (harness.workdir / "negotiation_room.sqlite3").exists()
    finally:
        harness.stop_all()

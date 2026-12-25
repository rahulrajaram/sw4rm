"""Pages that describe the same protocol rule must agree with it and with the code."""
import json
from pathlib import Path
import re

import pytest

from sw4rm.content_types import (AGENT_REPORT, SCHEDULER_COMMAND, TOOL_CALL, TOOL_RESULT,
                                 ContentTypeRegistry, register_standard_types)

ROOT = Path(__file__).resolve().parents[2]
PROTOCOL = ROOT / "documentation/protocol"


def read(name):
    return (PROTOCOL / name).read_text()


def edges(text):
    return set(re.findall(r"^\s*([A-Z_]+) --> ([A-Z_]+)", text, re.MULTILINE))


def diagram(name, start, first_state):
    text = read(name)
    diagrams = re.findall(r"```mermaid\nstateDiagram-v2\n(.*?)```", text[text.index(start):], re.DOTALL)
    return edges(next(body for body in diagrams if f"[*] --> {first_state}\n" in body))


def test_the_buffer_page_shows_the_message_states_of_the_specification():
    # RETRYING is in the specification's diagram, but is not a stage that a buffer stores.
    specified = {edge for edge in diagram("spec.md", "**Message lifecycle**", "SENT") if "RETRYING" not in edge}
    assert len(specified) == 7
    assert diagram("activity-buffer.md", "#", "SENT") == specified


def stage_rows(name):
    return dict(re.findall(r"^\| `(RECEIVED|READ|FULFILLED|REJECTED|FAILED|TIMED_OUT)` \| \d \| (.+) \|$",
                           read(name), re.MULTILINE))


def test_the_stage_tables_have_one_meaning_per_stage():
    assert len(stage_rows("acks.md")) == 6
    assert stage_rows("acks.md") == stage_rows("activity-buffer.md")


def json_examples():
    """Every JSON example that looks like a tool or control payload, with its content type."""
    for path in sorted((ROOT / "documentation").rglob("*.md")):
        if "extensions" in path.parts:
            continue
        for match in re.finditer(r"```json\n(.*?)```", path.read_text(), re.DOTALL):
            try:
                payload = json.loads(match.group(1))
            except ValueError:
                continue
            if not isinstance(payload, dict) or "properties" in payload:
                continue
            keys = set(payload)
            kind = (TOOL_RESULT if {"tool_name", "result"} <= keys
                    else TOOL_CALL if keys & {"tool_name", "tool_type", "execution_policy"}
                    else SCHEDULER_COMMAND if keys & {"command", "to"}
                    else AGENT_REPORT if {"stage", "status"} <= keys else None)
            if kind:
                yield pytest.param(kind, payload, id=f"{path.name}:{path.read_text()[:match.start()].count(chr(10)) + 1}")


def test_there_are_payload_examples_to_check():
    assert len(list(json_examples())) >= 4


@pytest.mark.parametrize("content_type, payload", json_examples())
def test_tool_and_control_examples_pass_the_sdk_registry(content_type, payload):
    registry = ContentTypeRegistry()
    register_standard_types(registry)
    assert registry.validate(content_type, json.dumps(payload).encode()), payload
    assert set(payload) <= set(registry.get_schema(content_type)["properties"]), payload


def proto_fields(proto, message):
    body = re.search(rf"message {message} \{{(.*?)\n\}}", (ROOT / "protos" / proto).read_text(), re.DOTALL).group(1)
    return set(re.findall(r"(\w+) = \d+;", body))


def test_human_decision_examples_use_the_proto_fields():
    examples = [set(json.loads(body)) for body in re.findall(r"```json\n(\{.*?\n\})\n```", read("messages.md"), re.DOTALL)]
    invocations = [keys for keys in examples if "reason_type" in keys]
    assert invocations and all(keys <= proto_fields("hitl.proto", "HitlInvocation") for keys in invocations)


# A statement of the specification, a proto or the code, and wording that contradicts it.
# Never add a rule here that only this test states.
CONTRADICTIONS = {
    "spec 7.1: a lower priority number is more urgent": r"higher = more important",
    "spec 11: TIMED_OUT means no RECEIVED in time": r"Processing (?:deadline expired|exceeded deadline)",
    "spec 14: missed heartbeats do not end a registration": r"liveness and registration expiry",
    "spec 17.7: a dependency must be COMPLETED": r"`COMPLETED` or `SKIPPED`",
    "gRPC: a message is at most 4 MiB by default": r"\b(?:16|50) MB\b",
    "registry.proto: there is no call to list agents": r"registry\.list_agents",
    "Python clients raise RPCError": r"No client raises this|call\(tool_name, args, timeout_ms",
    "scheduler_service.py: requests are only recorded": r"scheduling and execution\.|preemption request was queued",
    "registry_service.py: a silent agent stays registered": r"registr\w+ removes? an agent after",
    "router_service.py: an expired message is dropped": r"do not enforce `ttl_ms`",
}


@pytest.mark.parametrize("rule", CONTRADICTIONS)
def test_no_page_contradicts_its_source(rule):
    found = [path.name for path in (ROOT / "documentation").rglob("*.md")
             if re.search(CONTRADICTIONS[rule], path.read_text())]
    assert found == []


def test_the_specification_names_the_real_proto_packages():
    rows = re.findall(r"^\| `(\w+\.proto)` \| `(sw4rm\.\w+)` \|", read("spec.md"), re.MULTILINE)
    assert len(rows) > 10
    for proto, package in rows:
        assert f"package {package};" in (ROOT / "protos" / proto).read_text(), proto


def test_the_weighted_mean_example_is_correct():
    text = read("spec.md")
    example = text[text.index("### D.10"):]
    example = example[:example.index("weighted_mean=") + 40]
    votes = [(float(score), float(weight)) for score, weight in
             re.findall(r"score=([\d.]+),? confidence=([\d.]+)", example)]
    assert votes
    mean = sum(score * weight for score, weight in votes) / sum(weight for _, weight in votes)
    assert float(re.search(r"weighted_mean=([\d.]+)", example)[1]) == pytest.approx(mean, abs=0.0006)


# Services in the protos that no start script or Compose stack runs.
@pytest.mark.parametrize("page", ["activity", "connector", "hitl", "logging", "negotiation", "reasoning",
                                  "scheduler-policy", "tool", "worktree"])
def test_client_pages_without_a_server_say_so_first(page):
    text = (ROOT / f"documentation/clients/{page}.md").read_text()
    assert "**No server included.**" in text[:text.index("\n## ")]


def test_known_deviations_cite_a_section_and_a_source_that_exist():
    page = (ROOT / "documentation/release-status.md").read_text()
    section = page[page.index("## Known deviations"):]
    rows = re.findall(r"^\| ([^|]+) \| (§[^|]+|\[Operational contracts\][^|]+) \| ([^|]+) \| \[[^]]+\]\(\S+/blob/master/(\S+)\) \|$",
                      section[:section.index("\n## ")], re.MULTILINE)
    headings = set(re.findall(r"^#+ (\d+(?:\.\d+)?)\.? ", read("spec.md"), re.MULTILINE))
    assert len(rows) == section[:section.index("\n## ")].count("\n| ") - 1
    for subject, specified, _, source in rows:
        assert (ROOT / source).is_file(), subject
        assert set(re.findall(r"§(\d+(?:\.\d+)?)", specified)) <= headings, subject
    subjects = {row[0] for row in rows}
    assert {"Deduplication", "Heartbeats", "Return from a worktree switch"} <= subjects


def test_example_correlation_ids_are_uuids_as_spec_11_3_requires():
    wrong = [(path.name, value) for path in (ROOT / "documentation").rglob("*.md")
             if path.name != "spec.md" and "extensions" not in path.parts
             for value in re.findall(r'correlation_id"?\s*[:=]\s*"([^"]+)"', path.read_text())
             if value != "..." and not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value)]
    assert wrong == []

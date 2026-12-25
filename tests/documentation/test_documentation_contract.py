from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import shutil
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("check_documentation", ROOT / "scripts/check_documentation.py")
assert SPEC and SPEC.loader
checker = importlib.util.module_from_spec(SPEC)
sys.modules["check_documentation"] = checker
SPEC.loader.exec_module(checker)


PROTO = """syntax = \"proto3\";
message Envelope {
  string message_id = 1;
  uint64 sequence_number = 2;
  repeated string tags = 3;
  map<string, State> states = 4;
}
enum State {
  UNKNOWN = 0;
  READY = 1;
}
"""

CURRENT = """# Current API

[reference](reference.md)

```protobuf
message Envelope {
  string message_id = 1;
  uint64 sequence_number = 2;
}
enum State {
  UNKNOWN = 0;
  READY = 1;
}
```
"""


def make_repo(tmp_path: Path, body: str = CURRENT) -> Path:
    (tmp_path / "protos").mkdir()
    (tmp_path / "documentation").mkdir()
    (tmp_path / "protos/common.proto").write_text(PROTO, encoding="utf-8")
    (tmp_path / "README.md").write_text("[docs](documentation/current.md)\n", encoding="utf-8")
    (tmp_path / "documentation/current.md").write_text(body, encoding="utf-8")
    (tmp_path / "documentation/reference.md").write_text("reference\n", encoding="utf-8")
    for source in ("__init__.py", "envelope.py", "clients/registry.py", "clients/router.py"):
        target = tmp_path / "sdks/py_sdk/sw4rm" / source
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "sdks/py_sdk/sw4rm" / source, target)
    return tmp_path


def kinds(issues: list[object]) -> set[str]:
    return {issue.kind for issue in issues}


def test_current_contract_passes(tmp_path: Path) -> None:
    assert checker.check_documentation(make_repo(tmp_path)) == []


def test_mutated_local_link_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, CURRENT.replace("reference.md", "missing.md"))
    issues = checker.check_documentation(repo)
    assert "link" in kinds(issues)
    assert any("missing.md" in issue.message for issue in issues)


def test_mutated_protobuf_tag_or_type_fails(tmp_path: Path) -> None:
    body = CURRENT.replace("uint64 sequence_number = 2", "string sequence_number = 9")
    issues = checker.check_documentation(make_repo(tmp_path, body))
    assert "protobuf" in kinds(issues)
    assert any("sequence_number" in issue.message for issue in issues)


def test_mutated_protobuf_unknown_field_fails(tmp_path: Path) -> None:
    body = CURRENT.replace("  uint64 sequence_number = 2;", "  uint64 sequence_number = 2;\n  string undocumented = 3;")
    issues = checker.check_documentation(make_repo(tmp_path, body))
    assert any(issue.kind == "protobuf" and "undocumented" in issue.message for issue in issues)


def test_mutated_exactly_once_claim_fails(tmp_path: Path) -> None:
    body = CURRENT + "\nThe idempotency token enables exactly-once delivery.\n"
    issues = checker.check_documentation(make_repo(tmp_path, body))
    assert "claim" in kinds(issues)


def test_negative_token_caveat_is_allowed(tmp_path: Path) -> None:
    body = CURRENT + "\nA token alone does not provide exactly-once external effects.\n"
    assert not [issue for issue in checker.check_documentation(make_repo(tmp_path, body)) if issue.kind == "claim"]


def test_negative_configurable_exactly_once_caveat_is_allowed(tmp_path: Path) -> None:
    body = CURRENT + "\nThe reference router does not implement configurable exactly-once delivery.\n"
    assert not [issue for issue in checker.check_documentation(make_repo(tmp_path, body)) if issue.kind == "claim"]


def test_extension_draft_is_excluded_from_proto_contract(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    draft_dir = repo / "documentation/protocol/extensions"
    draft_dir.mkdir(parents=True)
    (draft_dir / "SW4-007-draft.md").write_text(
        "```protobuf\nmessage Envelope {\n  string message_id = 99;\n}\n```\n",
        encoding="utf-8",
    )
    assert not [issue for issue in checker.check_proto_snippets(repo) if "SW4-007" in str(issue.path)]


def test_illustrative_known_schema_is_allowed(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        """The following is an illustrative custom schema.

```protobuf
message Envelope {
  string message_id = 99;
}
```
""",
    )
    assert not [issue for issue in checker.check_proto_snippets(repo) if issue.kind == "protobuf"]


def test_first_agent_python_unknown_keyword_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "documentation/first-agent.md").write_text(
        "```python\nrouter.send_message(envelope=message, unsupported=True)\n```\n",
        encoding="utf-8",
    )
    issues = checker.check_documentation(repo)
    assert "python" in kinds(issues)


def test_first_agent_python_unknown_first_party_import_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "documentation/first-agent.md").write_text(
        "```python\nfrom sw4rm.clients.missing import Client\n```\n",
        encoding="utf-8",
    )
    issues = checker.check_documentation(repo)
    assert any(issue.kind == "python" and "import" in issue.message for issue in issues)


def snippet_issues(tmp_path: Path, proto: str) -> list[object]:
    repo = make_repo(tmp_path, f"# API\n\n```protobuf\n{proto}\n```\n")
    return checker.check_proto_snippets(repo)


@pytest.mark.parametrize(
    "proto",
    [
        pytest.param("message Envelope {\n  // open {\n  string message_id = 9;\n}", id="open-brace"),
        pytest.param("message Envelope {\n  /* close\n } */\n  string message_id = 9;\n}", id="close-brace"),
        pytest.param("message Envelope {\n  // close }\n  string message_id = 9;\n}", id="line-comment-close"),
        pytest.param("message Envelope { string message_id = 9; }", id="one-line"),
        pytest.param("message Envelope {\n  oneof id {\n    string message_id = 9;\n  }\n}", id="oneof"),
        pytest.param("message Envelope {\n  ...\n  string message_id = 9;\n}", id="elided"),
        pytest.param("message Envelope {\n  string tags = 3;\n}", id="dropped-repeated"),
        pytest.param("message Envelope {\n  repeated string message_id = 1;\n}", id="added-repeated"),
        pytest.param("message Envelope {\n  map<int32, State> states = 4;\n}", id="map-key"),
        pytest.param("enum State {\n  FAKE = 99;\n}", id="unknown-enum-value"),
        pytest.param("enum State {\n  READY = 2;\n}", id="renumbered-enum-value"),
    ],
)
def test_snippet_that_differs_from_the_schema_fails(tmp_path: Path, proto: str) -> None:
    assert len(snippet_issues(tmp_path, proto)) == 1


def test_qualified_types_and_comments_match_the_schema(tmp_path: Path) -> None:
    assert snippet_issues(tmp_path, """message Envelope {
  string message_id = 1;  // open {
  repeated string tags = 3;
  map<string, demo.State> states = 4;
}""") == []


def test_comment_brace_in_canonical_proto_does_not_hide_fields(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    proto = repo / "protos/common.proto"
    proto.write_text(PROTO.replace("  string message_id", "  // }\n  string message_id"), encoding="utf-8")
    assert checker.check_proto_snippets(repo) == []


def test_canonical_protos_parse_like_the_protobuf_compiler(tmp_path: Path) -> None:
    import grpc_tools
    from google.protobuf.descriptor_pb2 import FileDescriptorSet
    from grpc_tools import protoc

    output = tmp_path / "schema.pb"
    protos = sorted((ROOT / "protos").glob("*.proto"))
    include = Path(grpc_tools.__file__).parent / "_proto"
    assert protoc.main(["protoc", f"-I{ROOT / 'protos'}", f"-I{include}",
                        f"--descriptor_set_out={output}", *map(str, protos)]) == 0
    files = {file.name: file for file in FileDescriptorSet.FromString(output.read_bytes()).file}
    for proto in protos:
        messages, enums = checker._proto_declarations(proto.read_text(encoding="utf-8"))
        parsed = {name: {field: tag for field, (_, tag) in fields.items()} for name, fields in messages}
        declared = [nested for message in files[proto.name].message_type
                    for nested in (message, *message.nested_type) if not nested.options.map_entry]
        expected = {message.name: {field.name: field.number for field in message.field} for message in declared}
        assert parsed == expected
        assert dict(enums) == {enum.name: {value.name: value.number for value in enum.value}
                               for enum in files[proto.name].enum_type}


def first_agent_issues(tmp_path: Path, code: str) -> list[str]:
    repo = make_repo(tmp_path)
    (repo / "documentation/first-agent.md").write_text(f"```python\n{code}\n```\n", encoding="utf-8")
    return [issue.message for issue in checker.check_first_agent_python(repo)]


@pytest.mark.parametrize(
    "code",
    [
        "from sw4rm import missing as X",
        "from sw4rm.clients.router import MissingClient",
        "import sw4rm.missing",
        "registry.register(agent={})",
    ],
)
def test_first_agent_python_that_would_not_run_fails(tmp_path: Path, code: str) -> None:
    assert len(first_agent_issues(tmp_path, code)) == 1


def test_first_agent_python_accepts_the_real_sdk_api(tmp_path: Path) -> None:
    assert first_agent_issues(tmp_path, """from sw4rm import envelope
from sw4rm.clients.router import RouterClient
from sw4rm.envelope import build_envelope
registry.register(agent_descriptor={}, timeout=2)
build_envelope(producer_id="p", message_type=1, ttl_ms=5, parent_correlation_id="c")""") == []


def test_checked_call_without_an_sdk_definition_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "sdks/py_sdk/sw4rm/envelope.py").write_text("", encoding="utf-8")
    (repo / "documentation/first-agent.md").write_text("```python\nbuild_envelope()\n```\n", encoding="utf-8")
    assert any("cannot find" in issue.message for issue in checker.check_documentation(repo))


def test_links_to_this_repository_on_github_must_exist(tmp_path):
    (tmp_path / "LICENSE").write_text("text")
    base = "https://github.com/rahulrajaram/sw4rm/blob/master/"
    (tmp_path / "README.md").write_text(f"[ok]({base}LICENSE)\n[dead]({base}GONE.md#part)\n")
    assert [issue.line for issue in checker.check_local_links(tmp_path)] == [2]


def test_the_readme_is_also_the_pypi_page_so_its_links_are_absolute():
    targets = re.findall(r"\]\(([^)]+)\)", (ROOT / "README.md").read_text())
    assert targets and [target for target in targets if not target.startswith("https://")] == []


@pytest.mark.parametrize("line", ["Published packages are 0.6.0.", "0.7.0, currently unpublished", "The development target",
                                  "pip install sw4rm-sdk==0.6.0", "npm install @sw4rm/js-sdk@0.6.0"])
def test_wording_that_a_release_makes_wrong_is_refused(tmp_path, line):
    (tmp_path / "README.md").write_text(f"Fine: pip install sw4rm-sdk\n{line}\n")
    assert [issue.line for issue in checker.check_version_wording(tmp_path)] == [2]


def test_dead_links_in_the_built_site_are_found(tmp_path):
    (tmp_path / "quickstart").mkdir()
    (tmp_path / "quickstart/index.html").write_text('<a href="..">up</a>')
    (tmp_path / "index.html").write_text(
        '<a href="quickstart/">ok</a><a href="https://example.com/x">external</a>\n<a href="quickstart/index/">dead</a>')
    assert [(issue.line, issue.kind) for issue in checker.check_site(tmp_path)] == [(2, "site")]


def test_the_deployment_guide_only_names_settings_that_code_reads():
    guide = (ROOT / "documentation/examples/deployment.md").read_text()
    named = set(re.findall(r"^export (\w+)=|^Environment=(\w+)=|- name: ([A-Z][A-Z0-9_]+)$", guide, re.MULTILINE))
    named = {name for groups in named for name in groups if name} | set(
        re.findall(r"`((?:REFERENCE|SW4RM|ROUTER|REGISTRY|SCHEDULER|A2A|COORDINATION|OTEL)_[A-Z0-9_]+)`", guide))
    sources = [path for folder in ("sdks/py_sdk/sw4rm", "sdks/py_sdk/reference-services", "a2a_gateway")
               for path in (ROOT / folder).rglob("*.py") if "protos" not in path.parts and "tests" not in path.parts]
    code = "\n".join(path.read_text() for path in sources)
    # The services build these three from their own name.
    built = {f"{service}_PORT" for service in ("REGISTRY", "ROUTER", "SCHEDULER")}
    assert built <= named and 'f"{service_name.upper()}_PORT"' in code
    assert sorted(name for name in named - built if name not in code) == []


def test_elixir_modules_named_in_the_documentation_exist():
    defined = set()
    for path in (ROOT / "sdks/ex_sdk/lib").rglob("*.ex"):
        defined |= set(re.findall(r"^\s*defmodule ([\w.]+)", path.read_text(), re.MULTILINE))
    named = {name for path in (ROOT / "documentation").rglob("*.md") if "extensions" not in path.parts
             for name in re.findall(r"\bSw4rm(?:\.[A-Z]\w*)+", path.read_text())}
    assert "Sw4rm.Clients.Router" in named
    # `Sw4rm.Clients.*` names a group of modules.
    assert sorted(name for name in named - defined
                  if not any(module.startswith(f"{name}.") for module in defined)) == []


def test_the_operational_contract_names_the_python_client_without_a_deadline():
    contract = (ROOT / "sdks/docs/OPERATIONAL_CONTRACTS.md").read_text()
    without = {
        path.stem
        for path in (ROOT / "sdks/py_sdk/sw4rm/clients").glob("*.py")
        if "timeout: float | None = None) -> None" in path.read_text()
    }
    assert without == {"hitl"}
    assert "`HitlClient` waits for the person without a limit" in contract


def test_the_operational_contract_does_not_offer_tls():
    contract = (ROOT / "sdks/docs/OPERATIONAL_CONTRACTS.md").read_text()
    assert not re.search(r"ssl_channel_credentials|createSsl|ClientTlsConfig|MUST use TLS|from_shared\(\"https", contract)

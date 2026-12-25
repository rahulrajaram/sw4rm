"""The protocol check lets fixes through and stops unapproved protocol changes."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from check_protocol_changes import (CHARTER, EXTENSIONS, SPEC,  # noqa: E402
                                    accepted_proposals, protocol_changes)

PROTO = "protos/router.proto"
BASE = {
    PROTO: 'syntax = "proto3";\n// Sends.\nmessage Send { string url = 1; }\n',
    SPEC: "Routers MUST reply.\nThe mean is 7.2.\n",
    CHARTER: "Purpose\n",
    f"{EXTENSIONS}/SW4-001-one.md": "**Status:** Candidate\n",
    f"{EXTENSIONS}/SW4-002-two.md": "**Status:** Draft\n",
}


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _commit(root, files, message):
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    _git(root, "add", ".")
    _git(root, "commit", "-m", message)


@pytest.fixture
def repository(tmp_path):
    _git(tmp_path, "init", "-b", "master")
    _git(tmp_path, "config", "user.email", "tests@example.invalid")
    _git(tmp_path, "config", "user.name", "Protocol tests")
    _commit(tmp_path, BASE, "base")
    _git(tmp_path, "checkout", "-b", "work")
    return tmp_path


@pytest.mark.parametrize("path, text", [
    (PROTO, BASE[PROTO].replace("// Sends.", "/* Sends one\n message. */")),
    (PROTO, BASE[PROTO].replace("{ string url = 1; }", "{\n  string url=1 ;\n}")),
    (SPEC, BASE[SPEC].replace("7.2", "7.125")),
    ("sdks/py_sdk/client.py", "timeout = 30\n"),
])
def test_fixes_pass(repository, path, text):
    _commit(repository, {path: text}, "fix")
    assert protocol_changes(repository, "master", "HEAD") == ()


@pytest.mark.parametrize("path, text", [
    (PROTO, BASE[PROTO].replace("string url", "bytes url")),
    ("protos/new.proto", 'syntax = "proto3";\nmessage New {}\n'),
    (SPEC, BASE[SPEC].replace("MUST", "MAY")),
    (SPEC, BASE[SPEC].replace("Routers MUST reply.\n", "")),
    (SPEC, BASE[SPEC] + "Agents MUST wait.\n"),
    (CHARTER, "Another purpose\n"),
])
def test_protocol_changes_are_found(repository, path, text):
    _commit(repository, {path: text}, "docs: Tidy the wording")
    assert protocol_changes(repository, "master", "HEAD")


@pytest.mark.parametrize("before, after", [
    ('option url = "http://a";\n', 'option url = "http://b";\n'),
    ("option url = 'http://a';\n", "option url = 'http://b';\n"),
    ('option text = "a b";\n', 'option text = "a  b";\n'),
])
def test_the_text_of_a_string_counts(repository, before, after):
    _git(repository, "checkout", "master")
    _commit(repository, {PROTO: before}, "option")
    _git(repository, "checkout", "-B", "work")
    _commit(repository, {PROTO: after}, "other text")
    assert protocol_changes(repository, "master", "HEAD")


def test_only_a_proposal_accepted_on_the_base_branch_counts(repository):
    _commit(repository, {
        PROTO: "changed\n",
        f"{EXTENSIONS}/SW4-002-two.md": "**Status:** Stable\n",
        f"{EXTENSIONS}/SW4-003-three.md": "**Status:** Stable\n",
    }, "feat: Accept my own\n\nProtocol-Change: SW4-002\nProtocol-Change: SW4-003")
    assert accepted_proposals(repository, "master", "HEAD") == ()

    _commit(repository, {"notes": "x"}, "feat: Use it\n\nProtocol-Change: SW4-001")
    assert accepted_proposals(repository, "master", "HEAD") == ("SW4-001",)

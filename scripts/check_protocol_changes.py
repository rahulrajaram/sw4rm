"""Fail when a branch changes the protocol without an accepted proposal.

Protocol means the message formats in protos/ and every line of the specification
that states a rule (MUST, SHOULD, MAY and so on). Comments in protos and other text in
the specification may change freely.

A proposal is accepted when its file on the base branch says so: status Candidate or
Stable. A branch therefore cannot accept its own proposal. Name it in a commit message:

    Protocol-Change: SW4-NNN
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = "documentation/protocol/spec.md"
CHARTER = "CHARTER.md"
EXTENSIONS = "documentation/protocol/extensions"
RULE = re.compile(r"\b(MUST|REQUIRED|SHALL|SHOULD|RECOMMENDED|MAY|OPTIONAL)\b")
COMMENT_OR_TOKEN = re.compile(
    r'''//[^\n]*|/\*.*?\*/|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[\w.]+|\S)''', re.DOTALL)
TRAILER = re.compile(r"^Protocol-Change:\s*(SW4-\d{3})\s*$", re.MULTILINE)
ACCEPTED = re.compile(r"^\*\*Status:\*\*\s*(Candidate|Stable)\b", re.MULTILINE)


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True)


def _files(root: Path, ref: str, path: str) -> tuple[str, ...]:
    return tuple(_git(root, "ls-tree", "-r", "--name-only", ref, "--", path).splitlines())


def _text(root: Path, ref: str, path: str) -> str:
    return _git(root, "show", f"{ref}:{path}") if _files(root, ref, path) else ""


def wire_text(proto: str) -> str:
    """The proto source without comments and layout."""
    return " ".join(token for token in COMMENT_OR_TOKEN.findall(proto) if token)


def rules(specification: str) -> Counter[str]:
    lines = (" ".join(line.split()) for line in specification.splitlines())
    return Counter(line for line in lines if RULE.search(line))


def protocol_changes(root: Path, base: str, head: str) -> tuple[str, ...]:
    protos = sorted({*_files(root, base, "protos"), *_files(root, head, "protos")})
    changes = [f"{path}: the message format changed" for path in protos
               if wire_text(_text(root, base, path)) != wire_text(_text(root, head, path))]
    before, after = (rules(_text(root, ref, SPEC)) for ref in (base, head))
    changes += [f"{SPEC}: removed or reworded: {line[:160]}" for line in before - after]
    changes += [f"{SPEC}: added or reworded: {line[:160]}" for line in after - before]
    charter = _text(root, base, CHARTER)
    if charter and charter != _text(root, head, CHARTER):
        changes.append(f"{CHARTER}: changed")
    return tuple(changes)


def accepted_proposals(root: Path, base: str, head: str) -> tuple[str, ...]:
    """Proposals that the branch names and the base branch has accepted."""
    named = set(TRAILER.findall(_git(root, "log", "--format=%B", f"{base}..{head}")))
    files = _files(root, base, EXTENSIONS)
    return tuple(sorted(
        proposal for proposal in named
        if any(path.startswith(f"{EXTENSIONS}/{proposal}-")
               and ACCEPTED.search(_text(root, base, path)) for path in files)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-ref", default="origin/master")
    parser.add_argument("--head-ref", default="HEAD")
    args = parser.parse_args()
    base = _git(ROOT, "merge-base", args.base_ref, args.head_ref).strip()
    changes = protocol_changes(ROOT, base, args.head_ref)
    if not changes:
        print("The protocol is unchanged.")
        return 0
    print(*changes, sep="\n")
    proposals = accepted_proposals(ROOT, base, args.head_ref)
    if proposals:
        print(f"\nAccepted proposal: {', '.join(proposals)}")
        return 0
    print("\nThis changes the protocol, which is the owner's decision. See CHARTER.md and "
          "the protocol change process in CONTRIBUTING.md.")
    return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Print release notes for a release tag: the commits that touched that SDK.

The checkout needs its history and the earlier tags.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
# Tag prefix: (display name, directories whose commits belong in the notes).
SDKS = {
    "py": ("Python", "sdks/py_sdk"),
    "npm": ("JavaScript", "sdks/js_sdk"),
    "rs": ("Rust", "sdks/rust_sdk"),
    "ex": ("Elixir", "sdks/ex_sdk"),
    "cl": ("Common Lisp", "sdks/cl_sdk"),
}
KINDS = ("feat", "fix", "perf", "refactor", "docs", "test", "build", "ci", "chore", "deps")


def git(root: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=root, check=True, text=True,
                          stdout=subprocess.PIPE).stdout


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(map(int, tag.rpartition("-v")[2].split(".")))


def previous_tag(root: Path, tag: str) -> str | None:
    """The highest earlier version of the same SDK."""
    prefix = tag.partition("-v")[0]
    tags = [name for name in git(root, "tag", "--list", f"{prefix}-v*").split()
            if re.fullmatch(r"\w+-v\d+\.\d+\.\d+", name)]
    return max((name for name in tags if version_key(name) < version_key(tag)),
               key=version_key, default=None)


def kind(subject: str) -> str:
    match = re.match(r"(\w+)(\([^)]*\))?!?:", subject.lower())
    return match.group(1) if match and match.group(1) in KINDS else "other"


def notes(root: Path, tag: str) -> str:
    match = re.fullmatch(r"(\w+)-v\d+\.\d+\.\d+", tag)
    if match is None or match.group(1) not in SDKS:
        raise ValueError(f"not a release tag: {tag}")
    name, directory = SDKS[match.group(1)]
    since = previous_tag(root, tag)
    subjects = git(root, "log", "--no-merges", "--format=%s", f"{since}..{tag}" if since else tag,
                   "--", directory, "protos").splitlines()
    lines = [f"# {name} SDK {tag.rpartition('-v')[2]}", "",
             "Read [release status and migration]"
             f"(https://github.com/rahulrajaram/sw4rm/blob/{tag}/documentation/release-status.md)"
             " before you upgrade.", ""]
    if since:
        lines += [f"Changes since {since}:", ""]
    for group in (*KINDS, "other"):
        found = [subject for subject in subjects if kind(subject) == group]
        if found:
            lines += [f"## {group.capitalize()}", "", *(f"- {subject}" for subject in found), ""]
    if not subjects:
        lines += [f"No commits touched {directory} or protos.", ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="release tag, for example py-v1.2.3")
    print(notes(ROOT, parser.parse_args().tag))


if __name__ == "__main__":
    main()

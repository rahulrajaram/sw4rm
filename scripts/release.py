#!/usr/bin/env python3
"""Create, and with --push publish, the release tag of one SDK.

Pushing a tag starts the workflow that publishes that SDK. Nothing is tagged
unless the checkout is clean, all versions agree, and HEAD is on the remote
master branch. Running it again after a tag was pushed changes nothing.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_contract import RELEASE_TAGS, SEMVER, inventory, version_errors  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BRANCH = "refs/heads/master"


class ReleaseError(Exception):
    """The release must not continue."""


def git(root: Path, *arguments: str) -> str:
    result = subprocess.run(["git", *arguments], cwd=root, text=True, capture_output=True)
    if result.returncode:
        raise ReleaseError(f"git {' '.join(arguments)}: {result.stderr.strip()}")
    return result.stdout.strip()


def remote_commit(root: Path, ref: str) -> str | None:
    """The commit a remote ref names, looking through an annotated tag."""
    found = dict(reversed(line.split("\t")) for line in
                 git(root, "ls-remote", "origin", ref, f"{ref}^{{}}").splitlines())
    return found.get(f"{ref}^{{}}") or found.get(ref)


def preflight(root: Path, version: str) -> str:
    """Refuse an unsafe release; return the commit to tag."""
    if re.fullmatch(SEMVER, version) is None:
        raise ReleaseError("Version must be SemVer X.Y.Z")
    rows = inventory(lambda path: (root / path).read_text())
    errors = version_errors(rows)
    if errors or rows[0][1] != version:
        raise ReleaseError(f"The checkout is not {version}: " + ("; ".join(errors) or rows[0][1]))
    if git(root, "status", "--porcelain"):
        raise ReleaseError("The checkout has uncommitted or untracked files")
    head = git(root, "rev-parse", "HEAD")
    if head != remote_commit(root, BRANCH):
        raise ReleaseError("HEAD is not the tip of master on origin")
    for sdk in RELEASE_TAGS:
        tag = f"{sdk}-v{version}"
        for where, commit in (("origin", remote_commit(root, f"refs/tags/{tag}")),
                              ("this checkout", git(root, "tag", "--list", tag)
                               and git(root, "rev-parse", f"{tag}^{{commit}}"))):
            if commit and commit != head:
                raise ReleaseError(f"{tag} already names another commit in {where}. "
                                   "Never move a release tag; see RELEASES.md")
    return head


def ensure_tag(root: Path, tag: str, push: bool) -> bool:
    """Create and optionally push a tag. Return whether it was pushed now."""
    if git(root, "tag", "--list", tag):
        print(f"{tag} exists")
    else:
        git(root, "tag", tag)
        print(f"Created {tag}")
    if not push:
        return False
    if remote_commit(root, f"refs/tags/{tag}"):
        print(f"{tag} is already on origin")
        return False
    git(root, "push", "origin", f"refs/tags/{tag}")
    print(f"Pushed {tag}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk", choices=RELEASE_TAGS)
    parser.add_argument("version", help="SemVer X.Y.Z")
    parser.add_argument("--push", action="store_true", help="push the tag, which publishes the SDK")
    args = parser.parse_args()
    try:
        preflight(ROOT, args.version)
        ensure_tag(ROOT, f"{args.sdk}-v{args.version}", args.push)
    except ReleaseError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

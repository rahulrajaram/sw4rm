#!/usr/bin/env python3
"""Release every SDK, one tag at a time, in the order of RELEASES.md.

With --push, each tag is pushed only after the workflow of the tag before it
has succeeded. A failure stops the release. Run the command again to continue:
tags that are already published are checked, not pushed again. Reading workflow
results needs the GitHub CLI, `gh`. Without --push, it only checks that the
release could start.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release import ROOT, ReleaseError, ensure_tag, preflight  # noqa: E402

# GitHub starts no workflow when more than three tags arrive in one push, so
# the tags must never be pushed together.
WORKFLOWS = {
    "py": "release-python.yml",
    "npm": "release-npm.yml",
    "rs": "release-rust.yml",
    "ex": "release-elixir.yml",
    "cl": "release-notes.yml",
}


def latest_run(root: Path, workflow: str, tag: str) -> dict | None:
    result = subprocess.run(
        ["gh", "run", "list", "--workflow", workflow, "--branch", tag, "--limit", "1",
         "--json", "status,conclusion,url"], cwd=root, text=True, capture_output=True)
    if result.returncode:
        raise ReleaseError(f"Cannot read the {workflow} result: {result.stderr.strip()}")
    runs = json.loads(result.stdout)
    return runs[0] if runs else None


def wait_for_success(root: Path, workflow: str, tag: str, timeout: float, interval: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        run = latest_run(root, workflow, tag)
        if run and run["status"] == "completed":
            if run["conclusion"] != "success":
                raise ReleaseError(f"{tag}: {workflow} ended with {run['conclusion']}: {run['url']}\n"
                                   "No further tag was pushed. See 'If a release stops half-way' in RELEASES.md")
            print(f"{tag}: {workflow} succeeded")
            return
        if time.monotonic() >= deadline:
            raise ReleaseError(f"{tag}: {workflow} has not finished"
                               f" ({run['url'] if run else 'no run found'}). Run this command again later")
        time.sleep(interval)


def release_all(root: Path, version: str, push: bool, timeout: float, interval: float) -> None:
    preflight(root, version)
    if not push:
        print("Ready to release, in this order: "
              + ", ".join(f"{sdk}-v{version}" for sdk in WORKFLOWS))
        return
    try:
        subprocess.run(["gh", "--version"], check=True, stdout=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError) as error:
        raise ReleaseError("--push needs the GitHub CLI, gh, to check each workflow. Without it, "
                           "push one tag at a time with scripts/release.py") from error
    for sdk, workflow in WORKFLOWS.items():
        tag = f"{sdk}-v{version}"
        ensure_tag(root, tag, push=True)
        wait_for_success(root, workflow, tag, timeout, interval)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="SemVer X.Y.Z")
    parser.add_argument("--push", action="store_true", help="push the tags, which publishes the SDKs")
    parser.add_argument("--timeout", type=float, default=3600, help="seconds to wait for each workflow")
    parser.add_argument("--interval", type=float, default=15, help="seconds between checks")
    args = parser.parse_args()
    try:
        release_all(ROOT, args.version, args.push, args.timeout, args.interval)
    except ReleaseError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

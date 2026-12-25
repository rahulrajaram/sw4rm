"""Which run commands the scheduler may send to the demo agents.

The JavaScript and Rust agents check every command against these same rules
(`run_policy.ts` and `run_policy.rs`). The scheduler checks first, so that a bad
command is reported here and not sent. A command is one program with arguments:
no shell syntax, no `cd`, and no path outside the agents' `./generated_app`.
"""

from __future__ import annotations

import re

ALLOWED_PROGRAMS = ("python3", "python", "node", "npm")
_FORBIDDEN = re.compile(r"""[;&|`$<>(){}*"'\n\r\\]""")
_MAX_ARGS = 16
_MAX_ARG_BYTES = 512


def parse_run_command(command: object) -> list[str]:
    """Split a command into its arguments. Raises ValueError if it is not allowed."""
    if not isinstance(command, str) or not command.strip():
        raise ValueError("run command is missing")
    command = command.strip()
    if _FORBIDDEN.search(command):
        raise ValueError("shell syntax is not allowed, only one program with arguments")
    argv = command.split()
    if len(argv) > _MAX_ARGS:
        raise ValueError(f"more than {_MAX_ARGS} arguments")
    for arg in argv:
        _check_argument(arg)
    if argv[0] not in ALLOWED_PROGRAMS:
        raise ValueError(f"program {argv[0]!r} is not one of {', '.join(ALLOWED_PROGRAMS)}")
    if argv[0] == "npm" and not _npm_command_is_allowed(argv[1:]):
        raise ValueError('npm is allowed only as "npm start", "npm test" or "npm run <script>"')
    return argv


def _check_argument(arg: str) -> None:
    if len(arg.encode("utf-8", errors="replace")) > _MAX_ARG_BYTES:
        raise ValueError(f"argument is too long: {arg[:32]}...")
    parts = arg.split("=")  # --flag=value
    if re.match(r"-[^-]", arg):
        parts.append(arg[2:])  # -dvalue
    if any(part.startswith("/") for part in parts):
        raise ValueError(f"absolute path is not allowed: {arg!r}")
    if any(".." in part.split("/") for part in parts):
        raise ValueError(f"'..' is not allowed in a path: {arg!r}")


def _npm_command_is_allowed(args: list[str]) -> bool:
    """npm may only run the project's own scripts: `exec` and `x` run any package."""
    if args[:1] == ["run"]:
        return len(args) > 1 and not args[1].startswith("-")
    return args[:1] in (["start"], ["test"])

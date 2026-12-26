"""Which run commands the scheduler may send to the demo agents.

The JavaScript and Rust agents check every command against these same rules
(`run_policy.ts` and `run_policy.rs`). The scheduler checks first, so that a bad
command is reported here and not sent. A command is an interpreter and a file in
the agents' `./generated_app`, or one of the project's npm scripts: no shell
syntax, no `cd`, no interpreter options and no path outside that directory. Only
the agent can check that the file is really there.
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
        raise ValueError(
            'npm is allowed only as "npm start", "npm test" or "npm run <script>", '
            'with "--" before other arguments'
        )
    # Options such as -c, -m or --require run code that is in no file here.
    if argv[0] != "npm" and (len(argv) < 2 or argv[1].startswith("-")):
        raise ValueError(f"{argv[0]} must be followed by the file to run")
    return argv


def _check_argument(arg: str) -> None:
    if len(arg.encode("utf-8", errors="replace")) > _MAX_ARG_BYTES:
        raise ValueError(f"argument is too long: {arg[:32]!r}...")
    parts = arg.split("=")  # --flag=value
    if re.match(r"-[^-]", arg):
        parts.append(arg[2:])  # -dvalue
    if any(part.startswith("/") for part in parts):
        raise ValueError(f"absolute path is not allowed: {arg!r}")
    if any(".." in part.split("/") for part in parts):
        raise ValueError(f"'..' is not allowed in a path: {arg!r}")


def _npm_command_is_allowed(args: list[str]) -> bool:
    """npm may only run the project's own scripts.

    `exec` and `x` run any package, and options can name another project or
    shell. Options after `--` are for the script.
    """
    command, rest = args[:1], args[1:]
    if command == ["run"]:
        if not rest or rest[0].startswith("-"):
            return False
        rest = rest[1:]
    return command in (["run"], ["start"], ["test"]) and rest[:1] in ([], ["--"])

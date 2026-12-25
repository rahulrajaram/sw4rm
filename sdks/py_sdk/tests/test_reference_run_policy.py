"""The scheduler and the JavaScript agents agree on which commands may run."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
HIVE_DIR = ROOT / "sdks/py_sdk/reference-services/hive"
AGENTS = ROOT / "sdks/js_sdk/reference-services/agents"
if str(HIVE_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_DIR))

import scheduler_service as svc  # noqa: E402
from run_policy import parse_run_command  # noqa: E402

FALLBACKS = [svc._normalize_agent_plan(role, "x")["run_cmd"] for role in ("backend", "frontend")]
TRIGGER = json.loads((AGENTS / "run_trigger.txt").read_text())["params"]["commands"]
ALLOWED = [
    *svc._EXAMPLE_RUN_COMMANDS.values(),
    *FALLBACKS,
    *(command["run_cmd"] for command in TRIGGER.values()),
    "  node  server.js ",
    "npm start",
    "npm test",
    "npm run dev",
    "npm run dev -- --port=5173",
    "python3 a..b --x=1 -p8000",
]
REFUSED = [
    "",
    "   ",
    "cd backend",
    "cd backend && python3 server.py",
    "python3 server.py; ls",
    "python3 -c 'x'",
    "python3",
    "python3 -",
    "python3 -c x",
    "python3 -m http.server 5173",
    "node -e 1",
    "node -p 1",
    "node --eval=1",
    "node --require ./x.js y.js",
    "node --import=./x.js y.js",
    "npm run dev --script-shell=evil",
    "npm start x",
    "python3 $HOME",
    "python3 a\nb",
    "npx serve",
    "bash run.sh",
    "./python3 x",
    "npm",
    "npm exec x",
    "npm run",
    "npm run --prefix=x dev",
    "python3 /etc/x",
    "python3 x.py --directory=/etc",
    "python3 x.py -d/etc",
    "python3 ../x",
    "python3 a/../b",
    "python3 x.py --directory=..",
    "python3 x.py -d../x",
    "python3 x.py --a=b=/etc",
    "python3 " + "a" * 513,
    "python3 " + "a " * 16,
]


def _python_accepts(command: str) -> bool:
    try:
        parse_run_command(command)
        return True
    except ValueError:
        return False


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed(command) -> None:
    assert parse_run_command(command) == command.split()


@pytest.mark.parametrize("command", REFUSED)
def test_refused(command) -> None:
    assert not _python_accepts(command)


@pytest.mark.parametrize("command", [None, 5, ["python3", "x"]])
def test_only_text_is_a_command(command) -> None:
    with pytest.raises(ValueError):
        parse_run_command(command)


def test_same_answers_as_the_javascript_policy() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (
        "const { parseRunCommand } = await import(process.argv[1]);"
        "const commands = JSON.parse(process.argv[2]);"
        "console.log(JSON.stringify(commands.map(c => parseRunCommand(c).ok)));"
    )
    commands = ALLOWED + REFUSED
    done = subprocess.run(
        [node, "--input-type=module", "-e", script,
         (AGENTS / "run_policy.ts").as_uri(), json.dumps(commands)],
        capture_output=True, text=True, timeout=60,
    )
    if "ERR_UNKNOWN_FILE_EXTENSION" in done.stderr:
        pytest.skip("this node cannot load TypeScript")
    assert done.returncode == 0, done.stderr
    assert dict(zip(commands, json.loads(done.stdout))) == {
        command: _python_accepts(command) for command in commands
    }


@pytest.mark.parametrize("role", ["backend", "frontend"])
def test_the_file_of_the_default_run_command_is_requested(role) -> None:
    plan = svc._normalize_agent_plan(role, "x")
    assert parse_run_command(plan["run_cmd"])[1] in plan["expected_artifacts"]

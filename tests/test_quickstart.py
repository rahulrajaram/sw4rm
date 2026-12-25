"""quickstart.sh with stub docker and python3 commands; no containers are started."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Like the real Compose file, refuses to run without the key.
DOCKER = """#!/bin/bash
echo "$* key=$A2A_API_KEY" >> "$DOCKER_LOG"
if [[ -z "$A2A_API_KEY" && ! -f .env ]]; then echo "A2A_API_KEY is missing" >&2; exit 15; fi
if [[ "$2" == ps ]]; then printf '"healthy"\\n"healthy"\\n"healthy"\\n'; fi
exit "${DOCKER_EXIT:-0}"
"""
# Runs one-liners for real but skips the demo, which is read from stdin.
PYTHON = f"""#!/bin/bash
if [[ "$1" == - ]]; then cat > /dev/null; exit 0; fi
exec {sys.executable} "$@"
"""


@pytest.fixture
def quickstart(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", DOCKER), ("python3", PYTHON)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    shutil.copyfile(ROOT / "quickstart.sh", tmp_path / "quickstart.sh")
    log = tmp_path / "docker.log"

    def run(*args, **extra):
        log.write_text("")
        env = {k: v for k, v in os.environ.items() if k != "A2A_API_KEY"}
        env.update(PATH=f"{bin_dir}:{env['PATH']}", DOCKER_LOG=str(log), **extra)
        result = subprocess.run(["bash", str(tmp_path / "quickstart.sh"), *args], env=env,
                                capture_output=True, text=True, timeout=60, check=False)
        return result, log.read_text().splitlines()

    return run


def test_start_generates_a_key_and_prints_it_once(quickstart):
    result, calls = quickstart()
    assert result.returncode == 0, result.stderr
    keys = {call.partition(" key=")[2] for call in calls}
    assert len(keys) == 1
    key = keys.pop()
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    assert result.stdout.count(key) == 1
    assert "Authorization: Bearer $A2A_API_KEY" in result.stdout


def test_start_keeps_and_does_not_print_a_configured_key(quickstart):
    result, calls = quickstart(A2A_API_KEY="my-own-key")
    assert result.returncode == 0, result.stderr
    assert all(call.endswith(" key=my-own-key") for call in calls)
    assert "my-own-key" not in result.stdout


def test_start_leaves_a_key_from_the_env_file_to_compose(quickstart, tmp_path):
    (tmp_path / ".env").write_text("A2A_API_KEY=from-file\n")
    result, calls = quickstart()
    assert result.returncode == 0, result.stderr
    assert all(call.endswith(" key=") for call in calls)


def test_stop_works_without_a_key(quickstart):
    result, calls = quickstart("--stop")
    assert result.returncode == 0, result.stderr
    assert [call.split(" key=")[0] for call in calls] == ["compose down -v"]
    assert "Done." in result.stdout


def test_stop_reports_failure(quickstart):
    result, _ = quickstart("--stop", DOCKER_EXIT="1")
    assert result.returncode == 1
    assert "Done." not in result.stdout
    assert "could not stop" in result.stderr

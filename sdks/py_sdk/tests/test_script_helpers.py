"""Stopping local services must not touch a process that is not one of them."""
from __future__ import annotations

import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "scripts" / "lib.sh"
pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("ps")), reason="needs bash and ps"
)


@pytest.fixture
def start():
    started = []

    def start(code: str, *args: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", code, *args], stdout=subprocess.PIPE, text=True
        )
        started.append(process)
        assert process.stdout.readline() == "ready\n"
        return process

    yield start
    for process in started:
        process.kill()
        process.wait()
        process.stdout.close()


def _stop(pidfile: Path, pattern: str) -> None:
    # A stand-in pkill keeps the test to the pidfile, whatever else is running.
    script = f'set -euo pipefail; pkill() {{ :; }}; source "{LIB}"; ' \
        'kill_from_pidfiles_then_patterns "$1" -- "$2"'
    subprocess.run(["bash", "-c", script, "bash", str(pidfile), pattern], check=True, timeout=30)


SLEEP = "import time; print('ready', flush=True); time.sleep(60)"
IGNORE_TERM = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " + SLEEP


@pytest.mark.parametrize("code, by", [(SLEEP, signal.SIGTERM), (IGNORE_TERM, signal.SIGKILL)])
def test_a_service_is_stopped(tmp_path: Path, start, code, by) -> None:
    name = str(tmp_path / "my_service.py")
    service = start(code, name)
    pidfile = tmp_path / "service.pid"
    pidfile.write_text(f"{service.pid}\n")
    _stop(pidfile, name)
    assert service.wait(timeout=5) == -by
    assert not pidfile.exists()


def test_a_reused_pid_is_left_alone(tmp_path: Path, start) -> None:
    other = start(SLEEP, "something-else")
    pidfile = tmp_path / "service.pid"
    pidfile.write_text(f"{other.pid}\n")
    _stop(pidfile, str(tmp_path / "my_service.py"))
    assert other.poll() is None
    assert not pidfile.exists()

"""The scripts start working services and stop only the processes that they started."""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SDK = Path(__file__).resolve().parents[1]
LIB = SDK / "scripts" / "lib.sh"
SERVICES = SDK / "reference-services"
pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("ps")), reason="needs bash and ps"
)
SLEEP = "import time; print('ready', flush=True); time.sleep(60)"
IGNORE_TERM = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " + SLEEP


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


def _lib(command: str, *args: object) -> int:
    script = f'set -uo pipefail; source "{LIB}"; {command}'
    return subprocess.run(["bash", "-c", script, "bash", *map(str, args)], timeout=60).returncode


@pytest.mark.parametrize("code, by", [(SLEEP, signal.SIGTERM), (IGNORE_TERM, signal.SIGKILL)])
def test_a_recorded_process_is_stopped(tmp_path: Path, start, code, by) -> None:
    service, pidfile = start(code), tmp_path / "service.pid"
    assert _lib('write_pidfile "$1" "$2"', service.pid, pidfile) == 0
    # Reap it at once, as init does for the services: a zombie still has a start time.
    threading.Thread(target=service.wait, daemon=True).start()
    assert _lib('stop_from_pidfile "$1"', pidfile) == 0
    assert service.wait(timeout=5) == -by
    assert not pidfile.exists()


def test_a_process_that_cannot_be_stopped_is_reported_and_stays_recorded(tmp_path, start) -> None:
    service, pidfile = start(SLEEP), tmp_path / "service.pid"
    assert _lib('write_pidfile "$1" "$2"', service.pid, pidfile) == 0
    refuse = "kill() { return 1; }; sleep() { :; }; "
    assert _lib(refuse + 'stop_from_pidfile "$1"', pidfile) == 1
    assert service.poll() is None
    assert pidfile.exists()


@pytest.mark.parametrize("started", ["", "Thu Jan  1 00:00:00 1970"])
def test_a_reused_pid_is_left_alone(tmp_path: Path, start, started) -> None:
    other, pidfile = start(SLEEP), tmp_path / "service.pid"
    pidfile.write_text(f"{other.pid}\n{started}\n")
    assert _lib('stop_from_pidfile "$1"', pidfile) == 1
    assert other.poll() is None
    assert not pidfile.exists()


@pytest.fixture
def scripts(tmp_path):
    """Runs a copy of the two scripts, with ports and files of its own."""
    root = tmp_path / "sdk"
    services = root / "reference-services"
    (root / "scripts").mkdir(parents=True)
    services.mkdir()
    shutil.copy(LIB, root / "scripts")
    for name in ("start_services.sh", "stop_services.sh"):
        shutil.copy(SERVICES / name, services)
        assert os.access(services / name, os.X_OK)
    (services / "hive").symlink_to(SERVICES / "hive")
    (root / "sw4rm").symlink_to(SDK / "sw4rm")
    (services / "bin").mkdir()
    (services / "bin" / "python").symlink_to(sys.executable)
    sockets = [socket.socket() for _ in range(3)]
    for s in sockets:
        s.bind(("127.0.0.1", 0))
    ports = [str(s.getsockname()[1]) for s in sockets]
    for s in sockets:
        s.close()

    def run(name: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        with open(tmp_path / "output", "w+") as output:  # The services keep it open.
            done = subprocess.run(
                [str(services / name), "--local", *args], timeout=100, stdout=output, stderr=output,
                env={**os.environ, "REFERENCE_METRICS_ENABLED": "0", "REGISTRY_PORT": ports[0],
                     "ROUTER_PORT": ports[1], "SCHEDULER_PORT": ports[2],
                     "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}", **env},
            )
            output.seek(0)
            done.stdout = output.read()
        return done

    run.services, run.ports = services, ports
    yield run
    run("stop_services.sh")


def _listening(port: str) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", int(port))) == 0


def test_the_scripts_start_and_stop_their_own_services_only(scripts, start) -> None:
    # Like an editor, or the services of another checkout.
    other = start(SLEEP, "hive/router_service.py")
    done = scripts("start_services.sh", "--no-wait")
    assert done.returncode == 0 and "Started." in done.stdout, done.stdout
    assert all(_listening(port) for port in scripts.ports)
    again = scripts("start_services.sh", "--no-wait")
    assert again.returncode == 1 and "is busy" in again.stdout
    assert scripts("stop_services.sh", ROUTER_PORT="1", REGISTRY_PORT="1", SCHEDULER_PORT="1").returncode == 0
    assert all(_listening(port) for port in scripts.ports)
    assert "Stopped 3 services" in scripts("stop_services.sh").stdout
    assert not any(_listening(port) for port in scripts.ports)
    assert other.poll() is None
    assert "Nothing to stop" in scripts("stop_services.sh").stdout


def test_the_services_start_on_an_ipv6_address(scripts) -> None:
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 here")
    done = scripts("start_services.sh", "--no-wait", REFERENCE_BIND_HOST="::1")
    assert done.returncode == 0 and "Started." in done.stdout, done.stdout


def test_a_service_that_fails_stops_the_start(scripts, tmp_path) -> None:
    (tmp_path / "file").write_text("")
    done = scripts("start_services.sh", "--no-wait", ROUTER_DB_PATH=str(tmp_path / "file" / "db"))
    assert done.returncode == 1
    assert "The router did not start" in done.stdout and "Started." not in done.stdout
    assert not any(_listening(port) for port in scripts.ports)


def test_packages_go_into_the_active_environment_and_the_user_is_told(scripts, tmp_path) -> None:
    """Stand-ins for Python: the first in PATH lacks the packages, and so does the environment."""
    calls = tmp_path / "calls"
    for name in ("system", "env"):
        python = tmp_path / name / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\nexit 1\n')
        python.chmod(0o755)
    env = tmp_path / "env"
    done = scripts(
        "start_services.sh", VIRTUAL_ENV=str(env), PATH=f"{tmp_path}/system/bin:{os.environ['PATH']}"
    )
    assert done.returncode == 1
    assert f"Installing the service requirements into {env}" in done.stdout
    installs = [line for line in calls.read_text().splitlines() if "pip" in line]
    assert installs == ["env -m pip install -q -r requirements.txt"]


def test_a_new_environment_comes_from_python3_if_there_is_one(scripts, tmp_path) -> None:
    """``python`` can be Python 2, which has no venv module."""
    calls = tmp_path / "calls"
    for name in ("python", "python3"):
        stand_in = tmp_path / "bin" / name
        stand_in.parent.mkdir(exist_ok=True)
        stand_in.write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\nexit 1\n')
        stand_in.chmod(0o755)
    path = f"{tmp_path}/bin:{os.environ['PATH']}"
    assert scripts("start_services.sh", VIRTUAL_ENV="", PATH=path).returncode == 1
    [made] = [line for line in calls.read_text().splitlines() if "venv" in line]
    assert made.startswith("python3 -m venv ")

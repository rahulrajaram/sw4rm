"""quickstart.sh with a stub docker command. The demo runs for real, against the
reference registry and router in this process; no containers are started."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading

import grpc
import pytest

from sw4rm.protos import registry_pb2, registry_pb2_grpc, router_pb2, router_pb2_grpc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdks/py_sdk/reference-services/hive"))
import registry_service  # noqa: E402
import router_service  # noqa: E402

# Like the real Compose file, refuses to run without the key. `exec` runs the
# demo with this Python, as the gateway's container does with its own.
DOCKER = f"""#!/bin/bash
echo "$* key=${{A2A_API_KEY:-}}" >> "$DOCKER_LOG"
if [[ -z "${{A2A_API_KEY:-}}" && ! -f .env ]]; then echo "A2A_API_KEY is missing" >&2; exit 15; fi
if [[ "$2" == "${{DOCKER_FAIL:-}}" ]]; then exit 1; fi
if [[ "$2" == exec ]]; then exec {sys.executable} -; fi
"""
# Stands for the real start and stop scripts of the reference services.
SERVICES = "sdks/py_sdk/reference-services"
SCRIPT = """#!/bin/bash
echo "$(basename "$0") $* python=$(command -v python)" >> "$DOCKER_LOG"
exit "${SCRIPT_EXIT:-0}"
"""


def _serve(add, servicer) -> tuple[grpc.Server, str]:
    server = grpc.server(router_service.futures.ThreadPoolExecutor(max_workers=8))
    add(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    return server, f"127.0.0.1:{port}"


@pytest.fixture
def services(tmp_path):
    """Real reference services. Yields the settings that point the demo at them."""
    registry = registry_service.RegistryServiceImpl(db_path=str(tmp_path / "registry.sqlite3"))
    router = router_service.RouterServiceImpl(db_path=str(tmp_path / "router.sqlite3"))
    servers = [_serve(registry_pb2_grpc.add_RegistryServiceServicer_to_server, registry),
               _serve(router_pb2_grpc.add_RouterServiceServicer_to_server, router)]
    yield {"REGISTRY_ADDR": servers[0][1], "ROUTER_ADDR": servers[1][1]}
    for server, _ in servers:
        server.stop(0).wait()
    router._sweeper_stop.set()


@pytest.fixture
def quickstart(tmp_path):
    """Runs a copy of the script beside a stub docker and stub service scripts."""
    bin_dir, folder = tmp_path / "bin", tmp_path / "repo"
    (folder / SERVICES).mkdir(parents=True)
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(DOCKER)
    (bin_dir / "docker").chmod(0o755)
    for name in ("start_services.sh", "stop_services.sh"):
        (folder / SERVICES / name).write_text(SCRIPT)
    shutil.copyfile(ROOT / "quickstart.sh", folder / "quickstart.sh")
    log = tmp_path / "docker.log"

    def run(*args, **extra):
        log.write_text("")
        env = {k: v for k, v in os.environ.items()
               if k not in ("A2A_API_KEY", "VIRTUAL_ENV", "REGISTRY_ADDR", "ROUTER_ADDR",
                            "REGISTRY_PORT", "ROUTER_PORT", "SCHEDULER_PORT")}
        env.update(PATH=f"{bin_dir}:{env['PATH']}", DOCKER_LOG=str(log),
                   PYTHONPATH=str(ROOT / "sdks/py_sdk"), **extra)
        result = subprocess.run(["bash", str(folder / "quickstart.sh"), *args], env=env,
                                capture_output=True, text=True, timeout=180, check=False)
        return result, log.read_text().splitlines()

    return run


def _commands(calls: list[str]) -> list[str]:
    return [call.split(" key=")[0] for call in calls]


def test_the_demo_works_and_can_be_repeated(quickstart, services):
    for _ in range(2):
        result, _ = quickstart(**services)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "demo-reviewer received: Please review parse_config()." in result.stdout
        assert "complete" in result.stdout


@pytest.mark.parametrize("args", [(), ("--local",)])
def test_a_failing_demo_makes_the_script_fail(quickstart, services, tmp_path, args):
    # The router's address leads to the registry, which has no such calls.
    port = services["REGISTRY_ADDR"].rpartition(":")[2]
    result, _ = quickstart(*args, **{**services, "ROUTER_ADDR": services["REGISTRY_ADDR"]},
                           REGISTRY_PORT=port, ROUTER_PORT=port, VIRTUAL_ENV=sys.prefix)
    assert result.returncode != 0
    assert "UNIMPLEMENTED" in result.stderr
    assert "the demo failed" in result.stderr
    assert "complete" not in result.stdout
    assert "Traceback" not in result.stderr


class _Refuse(registry_pb2_grpc.RegistryServiceServicer):
    def RegisterAgent(self, request, context):
        return registry_pb2.RegisterAgentResponse(accepted=False, reason="full")


def test_an_answer_that_refuses_is_a_failure(quickstart, services):
    server, address = _serve(registry_pb2_grpc.add_RegistryServiceServicer_to_server, _Refuse())
    try:
        result, _ = quickstart(**{**services, "REGISTRY_ADDR": address})
    finally:
        server.stop(0).wait()
    assert result.returncode != 0
    assert "demo-writer was not registered: full" in result.stderr


class _Lose(router_pb2_grpc.RouterServiceServicer):
    def SendMessage(self, request, context):
        return router_pb2.SendMessageResponse(accepted=True, reason="queued")

    def StreamIncoming(self, request, context):
        yield from ()


def test_a_message_that_never_arrives_is_a_failure(quickstart, services):
    server, address = _serve(router_pb2_grpc.add_RouterServiceServicer_to_server, _Lose())
    try:
        result, _ = quickstart(**{**services, "ROUTER_ADDR": address})
    finally:
        server.stop(0).wait()
    assert result.returncode != 0
    assert "did not arrive" in result.stderr


def test_a_missing_service_is_named(quickstart, services):
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))  # Reserved, but nothing listens.
        address = "127.0.0.1:%d" % unused.getsockname()[1]
        result, _ = quickstart(**{**services, "REGISTRY_ADDR": address})
    assert result.returncode != 0
    assert f"the Registry at {address} did not answer" in result.stderr


def test_start_generates_a_key_and_prints_it_once(quickstart, services):
    result, calls = quickstart(**services)
    assert result.returncode == 0, result.stderr
    keys = {call.partition(" key=")[2] for call in calls}
    assert len(keys) == 1
    key = keys.pop()
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    assert result.stdout.count(key) == 1
    assert "Authorization: Bearer $A2A_API_KEY" in result.stdout


def test_start_waits_for_healthy_services_and_runs_the_demo_in_the_container(quickstart, services):
    result, calls = quickstart(**services)
    assert result.returncode == 0, result.stderr
    up, demo = _commands(calls)
    assert up.startswith("compose up --build -d --wait")
    assert demo == "compose exec -T a2a-gateway python -"
    assert "demo-reviewer received" in result.stdout


def test_unhealthy_services_stop_the_script(quickstart, services):
    result, calls = quickstart(DOCKER_FAIL="up", **services)
    assert result.returncode == 1
    assert "did not become healthy" in result.stderr
    assert not any(" exec " in call for call in calls)


def test_start_keeps_and_does_not_print_a_configured_key(quickstart, services):
    result, calls = quickstart(A2A_API_KEY="my-own-key", **services)
    assert result.returncode == 0, result.stderr
    assert all(call.endswith(" key=my-own-key") for call in calls)
    assert "my-own-key" not in result.stdout


def test_start_leaves_a_key_from_the_env_file_to_compose(quickstart, services, tmp_path):
    (tmp_path / "repo/.env").write_text("A2A_API_KEY=from-file\n")
    result, calls = quickstart(**services)
    assert result.returncode == 0, result.stderr
    assert all(call.endswith(" key=") for call in calls)


def test_local_mode_uses_the_active_environment(quickstart, services):
    ports = {f"{name}_PORT": services[f"{name}_ADDR"].rpartition(":")[2]
             for name in ("REGISTRY", "ROUTER")}
    result, calls = quickstart("--local", VIRTUAL_ENV=sys.prefix, **ports)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "demo-reviewer received" in result.stdout
    assert calls == [f"start_services.sh --local --no-wait python={sys.prefix}/bin/python"]


def test_local_services_that_do_not_start_stop_the_script(quickstart):
    result, _ = quickstart("--local", VIRTUAL_ENV=sys.prefix, SCRIPT_EXIT="1")
    assert result.returncode == 1
    assert "the services did not start" in result.stderr
    assert "Running the demo" not in result.stdout


def test_stop_keeps_the_volumes_and_works_without_a_key(quickstart):
    result, calls = quickstart("--stop")
    assert result.returncode == 0, result.stderr
    assert _commands(calls) == ["compose down"]
    assert "Stored data is kept" in result.stdout


def test_stop_also_stops_local_services(quickstart, tmp_path):
    (tmp_path / "repo" / SERVICES / ".router-50051.pid").write_text("1")
    result, calls = quickstart("--stop")
    assert result.returncode == 0, result.stderr
    assert calls[0].startswith("stop_services.sh --local")


@pytest.mark.skipif(sys.platform != "linux", reason="needs the process start times in /proc")
def test_stop_finds_local_services_on_other_ports(quickstart, tmp_path):
    services = tmp_path / "repo" / SERVICES
    shutil.copyfile(ROOT / SERVICES / "stop_services.sh", services / "stop_services.sh")
    (services.parent / "scripts").mkdir()
    shutil.copyfile(ROOT / "sdks/py_sdk/scripts/lib.sh", services.parent / "scripts/lib.sh")
    with subprocess.Popen(["sleep", "60"]) as service:
        try:
            pidfile = services / ".router-50999.pid"
            subprocess.run(["bash", "-c", '. "$0"; write_pidfile "$1" "$2"',
                            services.parent / "scripts/lib.sh", str(service.pid), pidfile], check=True)
            threading.Thread(target=service.wait).start()  # A zombie would look alive.
            result, _ = quickstart("--stop")
            assert result.returncode == 0, result.stderr
            assert service.wait(5) != 0 and not pidfile.exists()
        finally:
            service.kill()


def test_a_broken_environment_does_not_fall_back_to_the_system_python(quickstart, tmp_path):
    result, calls = quickstart("--local", VIRTUAL_ENV=str(tmp_path / "gone"))
    assert (result.returncode, calls) == (1, [])
    assert "has no bin/python" in result.stderr


def test_reset_says_what_it_deletes_and_deletes_it(quickstart):
    result, calls = quickstart("--reset")
    assert result.returncode == 0, result.stderr
    assert _commands(calls) == ["compose down -v"]
    for name in ("registry-data", "router-data", "scheduler-data", "deletes"):
        assert name in result.stdout.partition("Done.")[0]


@pytest.mark.parametrize("option", ["--stop", "--reset"])
def test_stop_and_reset_report_failure(quickstart, option):
    result, _ = quickstart(option, DOCKER_FAIL="down")
    assert result.returncode == 1
    assert "Done." not in result.stdout
    assert "could not" in result.stderr


@pytest.mark.parametrize("args", [("--rest",), ("--stop", "--local")])
def test_unknown_options_do_nothing(quickstart, args):
    result, calls = quickstart(*args)
    assert (result.returncode, calls) == (2, [])
    assert "Usage:" in result.stderr


def test_help_describes_every_option(quickstart):
    result, _ = quickstart("--help")
    for option in ("--local", "--stop", "--reset"):
        assert option in result.stdout

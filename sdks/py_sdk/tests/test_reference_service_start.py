"""How the reference services start, listen and protect themselves."""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import grpc
import pytest

SERVICES = Path(__file__).resolve().parents[1] / "reference-services"
HIVE_DIR = SERVICES / "hive"
if str(HIVE_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_DIR))

from reference_auth_middleware import issue_reference_token  # noqa: E402
from sw4rm.protos import (  # noqa: E402
    common_pb2,
    handoff_pb2,
    handoff_pb2_grpc,
    registry_pb2,
    registry_pb2_grpc,
    router_pb2,
    router_pb2_grpc,
)

TIMEOUT = 30
SECRET = "0123456789abcdef0123456789abcdef"
COMMANDS = {
    "registry": ("REGISTRY_PORT", [str(HIVE_DIR / "registry_service.py")]),
    "router": ("ROUTER_PORT", [str(HIVE_DIR / "router_service.py")]),
    "scheduler": ("SCHEDULER_PORT", [str(HIVE_DIR / "scheduler_service.py")]),
    "coordination": ("COORDINATION_PORT", ["-m", "coordination.server"]),
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Service:
    """One service in a process of its own. `log` has its output so far."""

    def __init__(self, name: str, db_dir: Path, **env: str):
        variable, args = COMMANDS[name]
        self.port = env.get(variable) or free_port()
        kept = ("PATH", "HOME", "LD_LIBRARY_PATH")
        settings = {
            **{key: os.environ[key] for key in kept if key in os.environ},
            "PYTHONPATH": str(SERVICES.parent),
            "REFERENCE_SERVICE_DB_DIR": str(db_dir),
            "SW4RM_NEGOTIATION_ROOM_DB": str(db_dir / "rooms.sqlite3"),
            "REFERENCE_METRICS_ENABLED": "0",
            "REFERENCE_LOG_FORMAT": "plain",
            # Nothing listens there: the scheduler must not find a real router.
            "ROUTER_PORT": "1",
            "REGISTRY_PORT": "1",
            variable: str(self.port),
            **env,
        }
        self.process = subprocess.Popen(
            [sys.executable, *args], cwd=SERVICES, env=settings,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.log = ""
        self._changed = threading.Condition()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for line in self.process.stdout:
            with self._changed:
                self.log += line
                self._changed.notify_all()
        with self._changed:
            self._changed.notify_all()

    def wait_for(self, text: str) -> "Service":
        with self._changed:
            self._changed.wait_for(
                lambda: re.search(text, self.log) or not self._reader.is_alive(), timeout=60
            )
            assert re.search(text, self.log), self.log
        return self

    def channel(self) -> grpc.Channel:
        return grpc.insecure_channel(f"127.0.0.1:{self.port}")

    def exit_status(self) -> int:
        status = self.process.wait(timeout=60)
        self._reader.join(timeout=10)
        return status


@pytest.fixture
def start(tmp_path):
    running = []

    def start(name, started=True, db_dir=tmp_path, **env):
        service = Service(name, db_dir, **env)
        running.append(service)
        return service.wait_for("(?i)(service|server) started") if started else service

    yield start
    for service in running:
        service.process.kill()
        service.process.wait()
        service._reader.join(timeout=10)
        service.process.stdout.close()


@pytest.mark.parametrize("name", COMMANDS)
def test_a_service_listens_on_this_machine_only_and_refuses_a_shared_port(start, name):
    service = start(name)
    assert f"Listening on 127.0.0.1:{service.port}" in service.log

    variable = COMMANDS[name][0]
    second = start(name, started=False, **{variable: str(service.port)})
    assert second.exit_status() == 1
    assert f"cannot listen on 127.0.0.1:{service.port}" in second.log and variable in second.log
    assert "Traceback" not in second.log

    service.process.send_signal(signal.SIGTERM)
    assert service.exit_status() == 0


def test_one_setting_opens_the_service_and_its_metrics(start):
    pytest.importorskip("prometheus_client")
    metrics_port = str(free_port())
    service = start(
        "registry", REFERENCE_BIND_HOST="0.0.0.0", REFERENCE_METRICS_ENABLED="1",
        REFERENCE_METRICS_PORT=metrics_port,
    )
    assert f"Listening on 0.0.0.0:{service.port}" in service.log
    # It holds every address, so nobody else can listen on one of them.
    with socket.socket() as other, pytest.raises(OSError):
        other.bind(("127.0.0.2", int(metrics_port)))


def test_a_taken_metrics_port_is_reported_and_the_service_works(start):
    pytest.importorskip("prometheus_client")
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        service = start("registry", REFERENCE_METRICS_ENABLED="1", REGISTRY_METRICS_PORT=str(port))
        assert f"No metrics: cannot listen on 127.0.0.1:{port}" in service.log
        with service.channel() as channel:
            grpc.channel_ready_future(channel).result(timeout=TIMEOUT)


def test_missing_prometheus_client_is_reported(monkeypatch, caplog):
    import reference_metrics

    monkeypatch.setattr(reference_metrics, "start_http_server", None)
    assert reference_metrics.build_reference_metrics_interceptor("router", metrics_enabled=True)
    assert "No metrics: the Python package prometheus-client is not installed" in caplog.text


def common_agent(agent_id: str) -> registry_pb2.AgentDescriptor:
    return registry_pb2.AgentDescriptor(agent_id=agent_id, name=agent_id)


@pytest.mark.skipif(not hasattr(os, "getuid") or os.getuid() == 0, reason="root may write anywhere")
@pytest.mark.parametrize("journal", ["DELETE", "WAL"])
def test_files_of_another_user_stop_the_start_with_the_fix(start, tmp_path, journal):
    # Like a volume of the 0.6.0 images, which ran as root: readable, not writable.
    file = tmp_path / "router.sqlite3"
    con = sqlite3.connect(file)
    con.execute(f"PRAGMA journal_mode={journal}")
    con.execute("CREATE TABLE kept (x)")
    con.close()
    file.chmod(0o444)
    tmp_path.chmod(0o555)
    try:
        service = start("router", started=False)
        assert service.exit_status() == 1
    finally:
        tmp_path.chmod(0o755)
    assert f"chown -R {os.getuid()}:{os.getgid()} {tmp_path}" in service.log
    assert "Traceback" not in service.log
    file.chmod(0o644)
    con = sqlite3.connect(file)
    assert con.execute("SELECT name FROM sqlite_master").fetchall() == [("kept",)]
    con.close()


@pytest.mark.parametrize("env, message", [
    ({"REGISTRY_PORT": "abc"}, "REGISTRY_PORT must be a whole number, 1 to 65535, not 'abc'"),
    ({"REGISTRY_PORT": "99999"}, "REGISTRY_PORT must be"),
    ({"REFERENCE_SHUTDOWN_GRACE_SECONDS": "nan"}, "REFERENCE_SHUTDOWN_GRACE_SECONDS must be"),
    ({"REFERENCE_CONFIG_FILE": "/does/not/exist.json"}, "cannot read REFERENCE_CONFIG_FILE"),
    ({"REFERENCE_AUTH_ENABLED": "enabled"}, "REFERENCE_AUTH_ENABLED must be 1 or 0"),
    ({"REFERENCE_AUTH_ENABLED": "1"}, "REFERENCE_AUTH_JWT_SECRET is not set"),
    ({"REFERENCE_AUTH_ENABLED": "1", "REFERENCE_AUTH_JWT_SECRET": "x"}, "shorter than 32 bytes"),
    (
        {"REFERENCE_AUTH_ENABLED": "yes", "REFERENCE_AUTH_JWT_SECRET": SECRET,
         "REFERENCE_AUTH_POLICY_PATH": "/does/not/exist.json"},
        "cannot read REFERENCE_AUTH_POLICY_PATH",
    ),
])
def test_bad_settings_stop_the_start_and_are_named(start, env, message):
    service = start("registry", started=False, **env)
    assert service.exit_status() == 1
    assert message in service.log and "Traceback" not in service.log
    assert SECRET not in service.log


def test_true_is_not_a_number_in_the_config_file(start, tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"global": {"shutdown_grace_seconds": False}}))
    service = start("registry", started=False, REFERENCE_CONFIG_FILE=str(config))
    assert service.exit_status() == 1
    assert "'shutdown_grace_seconds' in REFERENCE_CONFIG_FILE must be a number" in service.log


def test_a_file_that_is_no_database_stops_the_start_and_is_named(start, tmp_path):
    for file in ("router.sqlite3", "registry.sqlite3", "scheduler.sqlite3"):
        (tmp_path / file).write_bytes(b"not a database " * 100)
    service = start("router", started=False)
    assert service.exit_status() == 1
    assert "cannot use" in service.log and "Traceback" not in service.log, service.log


def bearer(agent_id: str, secret: str = SECRET):
    return (("authorization", f"Bearer {issue_reference_token(agent_id, secret)}"),)


def refusal(call, request, metadata=()):
    with pytest.raises(grpc.RpcError) as error:
        answer = call(request, timeout=TIMEOUT, metadata=metadata)
        if hasattr(answer, "__next__"):
            next(answer)
    return error.value.code()


def test_authentication_covers_every_service(start):
    env = {"REFERENCE_AUTH_ENABLED": "1", "REFERENCE_AUTH_JWT_SECRET": SECRET}
    router, coordination = start("router", **env), start("coordination", **env)
    denied, unknown = grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.UNAUTHENTICATED
    with router.channel() as channel:
        # Probes have no token.
        assert channel.unary_unary("/grpc.health.v1.Health/Check")(b"", timeout=TIMEOUT) == b"\x08\x01"
        stub = router_pb2_grpc.RouterServiceStub(channel)
        stream = router_pb2.StreamRequest(agent_id="a")
        message = router_pb2.SendMessageRequest(msg=common_pb2.Envelope(message_id="m", producer_id="a"))
        for metadata in ((), bearer("a", "y" * 32), (("authorization", "Bearer a.b.c"),)):
            assert refusal(stub.StreamIncoming, stream, metadata) == unknown
            assert refusal(stub.SendMessage, message, metadata) == unknown
        assert refusal(stub.StreamIncoming, stream, bearer("b")) == denied
        assert stub.SendMessage(message, timeout=TIMEOUT, metadata=bearer("a")).reason
    with coordination.channel() as channel:
        stub = handoff_pb2_grpc.HandoffServiceStub(channel)
        request = handoff_pb2.HandoffRequest(request_id="r", from_agent="a", to_agent="b")
        assert refusal(stub.RequestHandoff, request) == unknown
        assert refusal(stub.RequestHandoff, request, bearer("b")) == denied
        stub.RequestHandoff(request, timeout=TIMEOUT, metadata=bearer("a"))
        accept = handoff_pb2.HandoffResponse(request_id="r", accepted=True, accepting_agent="b")
        assert refusal(stub.AcceptHandoff, accept, bearer("a")) == denied
        stub.AcceptHandoff(accept, timeout=TIMEOUT, metadata=bearer("b"))


def test_only_the_agents_of_a_handoff_or_an_admin_end_it(start):
    coordination = start("coordination", REFERENCE_AUTH_ENABLED="1", REFERENCE_AUTH_JWT_SECRET=SECRET)
    denied = grpc.StatusCode.PERMISSION_DENIED
    with coordination.channel() as channel:
        stub = handoff_pb2_grpc.HandoffServiceStub(channel)

        def request(name):
            stub.RequestHandoff(
                handoff_pb2.HandoffRequest(request_id=name, from_agent="a", to_agent="b"),
                timeout=TIMEOUT, metadata=bearer("a"),
            )

        def ended(name, status):
            return handoff_pb2.CompleteHandoffRequest(request_id=name, status=status)

        for agent in ("a", "b", "scheduler"):
            request(agent)
            expire = ended(agent, handoff_pb2.EXPIRED)
            assert refusal(stub.CompleteHandoff, expire, bearer("stranger")) == denied
            accept = handoff_pb2.HandoffResponse(request_id=agent, accepting_agent="b")
            stub.AcceptHandoff(accept, timeout=TIMEOUT, metadata=bearer("b"))
            complete = ended(agent, handoff_pb2.COMPLETED)
            assert refusal(stub.CompleteHandoff, complete, bearer("stranger")) == denied
            assert stub.CompleteHandoff(complete, timeout=TIMEOUT, metadata=bearer(agent)).success

        request("r")
        for name in ("", "b"):  # The field is optional, and naming the target does not help.
            reject = handoff_pb2.HandoffResponse(request_id="r", accepting_agent=name)
            assert refusal(stub.RejectHandoff, reject, bearer("stranger")) == denied
        stub.RejectHandoff(
            handoff_pb2.HandoffResponse(request_id="r"), timeout=TIMEOUT, metadata=bearer("b"))


def test_a_silent_agent_stays_registered_and_is_reported(start):
    service = start(
        "registry", REFERENCE_REGISTRY_HEARTBEAT_TIMEOUT_SECONDS="0.2",
        REFERENCE_REGISTRY_CLEANUP_INTERVAL_SECONDS="0.1",
    )
    with service.channel() as channel:
        stub = registry_pb2_grpc.RegistryServiceStub(channel)
        stub.RegisterAgent(registry_pb2.RegisterAgentRequest(agent=common_agent("quiet")), timeout=TIMEOUT)
        service.wait_for("Agent 'quiet' is unavailable")
        assert stub.Heartbeat(registry_pb2.HeartbeatRequest(agent_id="quiet"), timeout=TIMEOUT).ok
        service.wait_for("Agent 'quiet' is available again")
        assert not stub.Heartbeat(registry_pb2.HeartbeatRequest(agent_id="other"), timeout=TIMEOUT).ok
        assert stub.DeregisterAgent(
            registry_pb2.DeregisterAgentRequest(agent_id="quiet"), timeout=TIMEOUT
        ).ok

"""The Helm chart renders what its README says, with settings the services read."""
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

import pytest

yaml = pytest.importorskip("yaml")
ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "sdks/py_sdk/reference-services"
CHART = SERVICES / "helm/sw4rm-reference-services"
IMAGE = "alpine/helm"
REPOSITORIES = [f"services.{name}.repository=example.invalid/{name}" for name in ("registry", "router", "scheduler")]


def _helm_command():
    if shutil.which("helm"):
        return ["helm"], str(CHART)
    if shutil.which("docker") and subprocess.run(["docker", "image", "inspect", IMAGE],
                                                 capture_output=True).returncode == 0:
        return ["docker", "run", "--rm", "--pull", "never", "--network", "none",
                "-v", f"{CHART}:/chart:ro", IMAGE], "/chart"
    pytest.skip("needs helm")


def helm(action, settings):
    command, chart = _helm_command()
    names = ["demo"] if action == "template" else []
    sets = [part for setting in settings for part in ("--set", setting)]
    return subprocess.run([*command, action, *names, chart, *sets], text=True, capture_output=True)


def render(*settings):
    result = helm("template", [*REPOSITORIES, *settings])
    assert result.returncode == 0, result.stderr
    documents = [document for document in yaml.safe_load_all(result.stdout) if document]
    return {(d["kind"], d["metadata"]["name"].rpartition("-")[2]): d for d in documents}


def pod(resources, name):
    return resources["Deployment", name]["spec"]["template"]["spec"]


def environment(resources, name):
    return {item["name"]: item["value"] for item in pod(resources, name)["containers"][0]["env"]}


def test_lint_passes_with_the_required_images():
    result = helm("lint", REPOSITORIES)
    assert result.returncode == 0, result.stdout + result.stderr


def test_an_image_must_be_named_and_its_tag_is_this_version():
    missing = helm("template", REPOSITORIES[1:])
    assert missing.returncode and "services.registry.repository is required" in missing.stderr
    version = yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"]
    assert pod(render(), "router")["containers"][0]["image"] == f"example.invalid/router:{version}"
    assert pod(render("image.tag=mine"), "router")["containers"][0]["image"] == "example.invalid/router:mine"


def test_state_is_on_a_volume_that_the_service_user_can_write():
    resources = render()
    for name in ("registry", "router", "scheduler"):
        spec = pod(resources, name)
        claim = spec["volumes"][0]["persistentVolumeClaim"]["claimName"]
        assert resources["PersistentVolumeClaim", name]["metadata"]["name"] == claim
        assert spec["containers"][0]["volumeMounts"][0]["mountPath"] == \
            environment(resources, name)["REFERENCE_SERVICE_DB_DIR"]
        assert spec["securityContext"]["fsGroup"] == 10001
        assert resources["Deployment", name]["spec"]["strategy"] == {"type": "Recreate"}
    off = render("persistence.enabled=false")
    assert pod(off, "router")["volumes"][0]["emptyDir"] == {}
    assert not [key for key in off if key[0] == "PersistentVolumeClaim"]


@pytest.mark.parametrize("count", [0, 2])
def test_any_other_number_of_replicas_is_refused(count):
    result = helm("template", [*REPOSITORIES, f"services.router.replicas={count}"])
    assert result.returncode and "only one replica" in result.stderr


def test_an_empty_environment_is_allowed():
    assert "ROUTER_PORT" in environment(render("env=null", "services.router.env=null"), "router")


def test_a_service_without_a_metrics_port_is_valid():
    resources = render("services.router.metricsPort=null")
    assert [port["name"] for port in pod(resources, "router")["containers"][0]["ports"]] == ["grpc"]
    assert [port["name"] for port in resources["Service", "router"]["spec"]["ports"]] == ["grpc"]
    assert "REFERENCE_METRICS_PORT" not in environment(resources, "router")
    assert len(resources["Service", "registry"]["spec"]["ports"]) == 2


def test_every_other_value_changes_the_result():
    resources = render("imagePullSecrets[0].name=pull", "image.pullPolicy=Always", "service.type=NodePort",
                       "persistence.size=5Gi", "persistence.storageClass=fast",
                       "env[0].name=EVERY", "env[0].value=1",
                       "services.router.env[0].name=ONLY", "services.router.env[0].value=2",
                       "services.router.resources.limits.cpu=1", "services.router.port=6001",
                       "services.router.metricsPort=6002", "services.scheduler.enabled=true",
                       "podSecurityContext.fsGroup=7", "nameOverride=other")
    router = pod(resources, "router")
    container = router["containers"][0]
    assert router["imagePullSecrets"] == [{"name": "pull"}] and router["securityContext"]["fsGroup"] == 7
    assert container["imagePullPolicy"] == "Always" and container["resources"] == {"limits": {"cpu": 1}}
    assert environment(resources, "registry")["EVERY"] == "1" and "ONLY" not in environment(resources, "registry")
    assert environment(resources, "router")["ONLY"] == "2"
    assert environment(resources, "scheduler")["ROUTER_PORT"] == "6001"
    assert environment(resources, "scheduler")["ROUTER_HOST"] == "demo-other-router"
    service = resources["Service", "router"]["spec"]
    assert service["type"] == "NodePort" and [port["port"] for port in service["ports"]] == [6001, 6002]
    claim = resources["PersistentVolumeClaim", "router"]["spec"]
    assert claim["storageClassName"] == "fast" and claim["resources"]["requests"]["storage"] == "5Gi"
    assert ("Deployment", "scheduler") not in render("services.scheduler.enabled=false")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.parametrize("name", ["registry", "router"])
def test_the_service_obeys_the_rendered_environment(name, tmp_path):
    # Without this package the services start, but open no metrics port.
    assert importlib.util.find_spec("prometheus_client"), \
        "install sdks/py_sdk/reference-services/requirements.txt"
    port, metrics = free_port(), free_port()
    rendered = environment(render(f"services.{name}.port={port}", f"services.{name}.metricsPort={metrics}"), name)
    # Only the mount point differs from the pod; loopback keeps the test private.
    rendered |= {"REFERENCE_SERVICE_DB_DIR": str(tmp_path), "REFERENCE_BIND_HOST": "127.0.0.1",
                 "REFERENCE_METRICS_HOST": "127.0.0.1"}
    process = subprocess.Popen([sys.executable, f"hive/{name}_service.py"], cwd=SERVICES,
                               env={**os.environ, **rendered}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for wanted in (port, metrics):
            for _ in range(80):
                try:
                    socket.create_connection(("127.0.0.1", wanted), 1).close()
                    break
                except OSError:
                    assert process.poll() is None, "the service ended"
                    time.sleep(0.25)
            else:
                pytest.fail(f"nothing listens on {wanted}")
        assert (tmp_path / f"{name}.sqlite3").is_file()
    finally:
        process.terminate()
        process.wait(20)

import re
from pathlib import Path

import pytest

from sw4rm.config import Endpoints, SW4RMConfig, from_env
from sw4rm import constants as C


def test_from_env_overrides(monkeypatch):
    monkeypatch.setenv("AGENT_ID", "aid")
    monkeypatch.setenv("AGENT_NAME", "aname")
    monkeypatch.setenv(C.ENV_ROUTER_ADDR, "rtr:1234")
    monkeypatch.setenv(C.ENV_REGISTRY_ADDR, "reg:5678")
    cfg = from_env()
    assert cfg.agent_id == "aid" and cfg.name == "aname"
    assert cfg.endpoints.router_addr == "rtr:1234"
    assert cfg.endpoints.registry_addr == "reg:5678"


def test_default_addresses_are_grpc_targets(monkeypatch):
    monkeypatch.delenv(C.ENV_ROUTER_ADDR, raising=False)
    monkeypatch.delenv(C.ENV_REGISTRY_ADDR, raising=False)
    addresses = [*vars(Endpoints()).values(), SW4RMConfig().router_addr, SW4RMConfig().registry_addr]
    assert all(re.fullmatch(r"localhost:\d+", address) for address in addresses), addresses


@pytest.mark.parametrize("given, used", [
    ("http://rtr:1234", "rtr:1234"),
    ("HTTP://rtr:1234/", "rtr:1234"),
    ("rtr:1234", "rtr:1234"),
    ("unix:/run/rtr.sock", "unix:/run/rtr.sock"),
    ("https://rtr:1234", "https://rtr:1234"),  # never turned into plaintext
])
def test_only_an_http_prefix_is_removed(monkeypatch, given, used):
    assert Endpoints(tool_addr=given).tool_addr == used
    assert SW4RMConfig.from_dict({"router_addr": given}).router_addr == used
    monkeypatch.setenv(C.ENV_ROUTER_ADDR, given)
    assert from_env().endpoints.router_addr == used
    assert C.get_default_router_addr() == used


def test_documented_ports_match_the_defaults(monkeypatch):
    monkeypatch.delenv(C.ENV_ROUTER_ADDR, raising=False)
    monkeypatch.delenv(C.ENV_REGISTRY_ADDR, raising=False)
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    documented = {
        *re.findall(r"localhost:(\d+)\"\)  # (\w+) service port", readme),
        *re.findall(r"nc -zv localhost (\d+)  # (\w+)", readme),
    }
    assert len(documented) >= 7
    for port, service in documented:
        assert getattr(Endpoints(), f"{service.lower()}_addr") == f"localhost:{port}"

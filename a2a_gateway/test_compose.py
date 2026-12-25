"""The Compose gateway must be reachable through its published port, with auth."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from a2a_gateway import server as server_module

COMPOSE_FILE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


def _compose_config(**extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("A2A_")}
    return subprocess.run(
        ["docker", "compose", "--env-file", os.devnull, "-f", str(COMPOSE_FILE),
         "config", "--format", "json"],
        env={**env, **extra}, capture_output=True, text=True, timeout=60, check=False,
    )


def _has_compose() -> bool:
    return shutil.which("docker") is not None and subprocess.run(
        ["docker", "compose", "version"], capture_output=True, timeout=60, check=False,
    ).returncode == 0


@unittest.skipUnless(_has_compose(), "docker compose is not installed")
class ComposeGatewayTests(unittest.TestCase):
    def test_missing_key_stops_compose(self):
        for extra in ({}, {"A2A_API_KEY": ""}):
            result = _compose_config(**extra)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("set A2A_API_KEY", result.stderr)

    def test_gateway_starts_on_all_interfaces_with_the_key(self):
        result = _compose_config(A2A_API_KEY="compose-key")
        self.assertEqual(result.returncode, 0, result.stderr)
        environment = json.loads(result.stdout)["services"]["a2a-gateway"]["environment"]
        with mock.patch.dict("os.environ", environment, clear=True):
            tokens = server_module.load_auth_tokens()
        self.assertEqual(tokens, {"compose-key": server_module.DEFAULT_PRODUCER_ID})
        server = server_module.start_http_server(
            mock.Mock(), port=0, host=environment["A2A_HTTP_HOST"], auth_tokens=tokens,
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(server.server_address[0], "0.0.0.0")


if __name__ == "__main__":
    unittest.main()

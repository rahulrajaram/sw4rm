"""The scheduler can start a program while its gRPC connections work."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SDK = Path(__file__).resolve().parents[1]

SCRIPT = """
import subprocess, threading
from concurrent import futures
import scheduler_service
import grpc

class Echo(grpc.GenericRpcHandler):
    def service(self, details):
        return grpc.unary_unary_rpc_method_handler(lambda request, context: request)

done = threading.Event()

def work():
    while not done.is_set():
        server = grpc.server(futures.ThreadPoolExecutor(2), handlers=(Echo(),))
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            for _ in range(20):
                channel.unary_unary("/test/Echo")(b"x", timeout=30)
        server.stop(0)

threads = [threading.Thread(target=work) for _ in range(4)]
for thread in threads:
    thread.start()
codes = [subprocess.run(["true"], stderr=subprocess.DEVNULL).returncode for _ in range(150)]
done.set()
for thread in threads:
    thread.join()
print(sum(code != 0 for code in codes))
"""


@pytest.mark.skipif(sys.version_info >= (3, 10), reason="subprocess runs no fork handlers here")
def test_a_program_starts_while_grpc_is_busy():
    environment = {key: value for key, value in os.environ.items() if key != "GRPC_ENABLE_FORK_SUPPORT"}
    environment["PYTHONPATH"] = os.pathsep.join([str(SDK), str(SDK / "reference-services" / "hive")])
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT], env=environment, capture_output=True, text=True, timeout=120
    )
    assert (result.stdout.strip(), result.returncode) == ("0", 0), result.stderr[-2000:]

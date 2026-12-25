#!/usr/bin/env python3
"""How the reference services start and listen."""

from __future__ import annotations

import logging
import os
from typing import Callable, Optional

import grpc

LOGGER = logging.getLogger(__name__)

DEFAULT_BIND_HOST = "127.0.0.1"

# Without this option gRPC lets a second process listen on the same port, and
# clients then reach one or the other.
SERVER_OPTIONS = (("grpc.so_reuseport", 0),)


class ServiceStartError(ValueError):
    """The service cannot start. The message says why and what to change."""


def bind_host() -> str:
    """The address on which services and their metrics listen."""
    return os.getenv("REFERENCE_BIND_HOST", "").strip() or DEFAULT_BIND_HOST


def listen(server: grpc.Server, port: int, setting: str) -> int:
    """Let a server listen on the configured address. `setting` names the port's variable."""
    host = bind_host()
    address = f"[{host}]:{port}" if ":" in host and not host.startswith("[") else f"{host}:{port}"
    try:
        bound = server.add_insecure_port(address)
    except RuntimeError:
        bound = 0
    if not bound:
        raise ServiceStartError(
            f"cannot listen on {address}. If another process uses the port, stop it or set "
            f"{setting} to another port. Otherwise check REFERENCE_BIND_HOST."
        )
    LOGGER.info("Listening on %s", address)
    return bound


def run(serve: Callable[[], Optional[int]]) -> int:
    """Run a service and return its exit status."""
    try:
        return serve() or 0
    except ServiceStartError as error:
        logging.error("Not started: %s", error)
        return 1

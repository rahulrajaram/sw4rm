#!/usr/bin/env python3
"""
Minimal Registry Service Implementation for SW4RM Protocol
Provides basic agent registration, heartbeat, and deregistration functionality.
"""

import logging
import os
import signal
import sys
import threading
import time
from concurrent import futures
from pathlib import Path
from typing import Dict, Optional, Set

import grpc

# Import the generated protobuf modules
# Prefer stubs from the installed SDK; fallback to local generated stubs
try:
    from sw4rm.protos import registry_pb2, registry_pb2_grpc, common_pb2
except Exception:  # SDK not installed; use local generated stubs
    import registry_pb2, registry_pb2_grpc, common_pb2

from state_store import RegistryStateStore
from reference_auth_middleware import build_auth_interceptors
from reference_logging import configure_reference_service_logging
from reference_config import (
    ReferenceServiceConfig,
    ReferenceServiceConfigWatcher,
    load_reference_service_config,
    start_reference_service_config_watcher,
)
from health_service import add_reference_health_service
from graceful_shutdown import ReferenceServiceShutdownCoordinator
from service_runtime import SERVER_OPTIONS, listen, run


_DEFAULT_DB_DIR = str(Path.cwd() / ".reference_services_state")


def _default_db_path(env_var: str, filename: str) -> str:
    explicit = os.getenv(env_var)
    if explicit:
        return explicit
    return str(Path(_DEFAULT_DB_DIR) / filename)


class RegistryServiceImpl(registry_pb2_grpc.RegistryServiceServicer):
    """Simple registry service with optional SQLite persistence."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        heartbeat_timeout_seconds: int = 300,
        cleanup_interval_seconds: int = 60,
        shutdown_manager: Optional[ReferenceServiceShutdownCoordinator] = None,
        config_watcher: Optional[ReferenceServiceConfigWatcher] = None,
    ):
        self._config_watcher = config_watcher
        base_config = (
            config_watcher.config
            if config_watcher is not None
            else load_reference_service_config("registry")
        )

        self.db_path = db_path or base_config.registry_db_path
        self.state = RegistryStateStore(self.db_path)
        self.agents: Dict[str, Dict] = dict(self.state.load_agents())
        # When each agent was last heard of, on a clock that never jumps. After a
        # restart every agent has the full time to report.
        self._last_heard: Dict[str, float] = {agent_id: time.monotonic() for agent_id in self.agents}
        self._unavailable: Set[str] = set()
        self.lock = threading.RLock()
        self._heartbeat_timeout_seconds = heartbeat_timeout_seconds
        self._cleanup_interval_seconds = cleanup_interval_seconds
        self._apply_runtime_config(base_config)
        self._shutdown_manager = (
            shutdown_manager
            or ReferenceServiceShutdownCoordinator(
                "registry-service",
                grace_period_seconds=base_config.shutdown_grace_seconds,
            )
        )
        self._heartbeat_thread = threading.Thread(target=self._watch_heartbeats, daemon=True)
        self._heartbeat_thread.start()

        logging.info("Registry service initialized")

    def _apply_runtime_config(self, config: ReferenceServiceConfig) -> None:
        heartbeat_timeout = max(0.0, config.registry_heartbeat_timeout_seconds)
        cleanup_interval = max(0.1, config.registry_cleanup_interval_seconds)
        self._heartbeat_timeout_seconds = heartbeat_timeout
        self._cleanup_interval_seconds = cleanup_interval

    def _refresh_runtime_config(self) -> None:
        if self._config_watcher is None:
            return
        self._apply_runtime_config(self._config_watcher.config)

    def RegisterAgent(self, request, context):
        """Register a new agent."""
        if self._shutdown_manager.is_draining:
            return registry_pb2.RegisterAgentResponse(
                accepted=False,
                reason="Registry service is shutting down",
            )

        self._refresh_runtime_config()
        with self._shutdown_manager.track_request("RegisterAgent"):
            agent = request.agent
            agent_id = agent.agent_id
            if not agent_id:
                logging.warning("Refused to register an agent without an ID")
                return registry_pb2.RegisterAgentResponse(
                    accepted=False,
                    reason="VALIDATION_ERROR: agent_id is empty",
                )

            now = time.time()
            with self.lock:
                if agent_id in self.agents:
                    logging.warning(f"Agent {agent_id[:256]!r} already registered, updating")

                record = {
                    "agent_id": agent_id,
                    "name": agent.name,
                    "description": agent.description,
                    "capabilities": list(agent.capabilities),
                    "communication_class": int(agent.communication_class),
                    "modalities_supported": list(agent.modalities_supported),
                    "reasoning_connectors": list(agent.reasoning_connectors),
                    "registered_at": now,
                    "last_heartbeat": now,
                    "state": int(request.agent.state) if hasattr(agent, "state") else 0,
                    "health": {},
                }

                # Store first: a failed write must leave memory unchanged.
                self.state.save_agent(
                    agent_id,
                    record,
                    registered_at=now,
                    last_heartbeat=now,
                )
                self.agents[agent_id] = record
                self._heard_from(agent_id)

                logging.info(f"Registered agent: {agent_id[:256]!r} ({agent.name[:256]!r})")

                return registry_pb2.RegisterAgentResponse(
                    accepted=True,
                    reason=f"Agent {agent_id} registered successfully",
                )

    def Heartbeat(self, request, context):
        """Process agent heartbeat."""
        if self._shutdown_manager.is_draining:
            return registry_pb2.HeartbeatResponse(ok=False)

        self._refresh_runtime_config()
        with self._shutdown_manager.track_request("Heartbeat"):
            agent_id = request.agent_id
            state = request.state
            health = dict(request.health)

            with self.lock:
                if agent_id not in self.agents:
                    logging.warning(f"Heartbeat from unregistered agent: {agent_id[:256]!r}. It must register again.")
                    return registry_pb2.HeartbeatResponse(ok=False)

                now = time.time()
                info = self.agents[agent_id]
                existing_health = info.get("health")
                if not isinstance(existing_health, dict):
                    existing_health = {}
                info = {
                    **info,
                    "state": state,
                    "health": {**existing_health, **health},
                    "last_heartbeat": now,
                }
                self.state.save_agent(
                    agent_id,
                    info,
                    registered_at=float(info.get("registered_at", now)),
                    last_heartbeat=now,
                )
                self.agents[agent_id] = info
                self._heard_from(agent_id)

                logging.debug(f"Heartbeat from {agent_id[:256]!r}, state: {state}")
                return registry_pb2.HeartbeatResponse(ok=True)

    def DeregisterAgent(self, request, context):
        """Deregister an agent."""
        if self._shutdown_manager.is_draining:
            return registry_pb2.DeregisterAgentResponse(ok=False)

        self._refresh_runtime_config()
        with self._shutdown_manager.track_request("DeregisterAgent"):
            agent_id = request.agent_id
            reason = request.reason

            with self.lock:
                if agent_id in self.agents:
                    self.state.delete_agent(agent_id)
                    del self.agents[agent_id]
                    self._last_heard.pop(agent_id, None)
                    self._unavailable.discard(agent_id)

                    logging.info(f"Deregistered agent: {agent_id[:256]!r}, reason: {reason[:256]!r}")
                    return registry_pb2.DeregisterAgentResponse(ok=True)
                else:
                    logging.warning(f"Attempted to deregister unknown agent: {agent_id[:256]!r}")
                    return registry_pb2.DeregisterAgentResponse(ok=False)

    def _heard_from(self, agent_id: str) -> None:
        self._last_heard[agent_id] = time.monotonic()
        if agent_id in self._unavailable:
            self._unavailable.discard(agent_id)
            logging.info(f"Agent {agent_id[:256]!r} is available again")

    def _watch_heartbeats(self):
        """Report agents that stop sending heartbeats. Only DeregisterAgent removes one (spec 14)."""
        while not self._shutdown_manager.is_draining:
            time.sleep(self._cleanup_interval_seconds)  # also after a round that failed
            try:
                self._report_silent_agents()
            except Exception as error:
                logging.error(f"Error in the heartbeat watch: {str(error)[:512]!r}")

    def _report_silent_agents(self):
        self._refresh_runtime_config()
        with self.lock:
            oldest = time.monotonic() - self._heartbeat_timeout_seconds
            silent = {a for a, heard in self._last_heard.items() if heard < oldest}
            for agent_id in sorted(silent - self._unavailable):
                logging.warning(
                    f"Agent {agent_id[:256]!r} is unavailable: no heartbeat for more than "
                    f"{self._heartbeat_timeout_seconds:g} s. It stays registered."
                )
            self._unavailable |= silent

    def get_registered_agents(self):
        """Get list of currently registered agents (for debugging)."""
        with self.lock:
            return dict(self.agents)


def serve():
    """Start the registry service."""
    configure_reference_service_logging(
        service_name="registry-service",
        level=os.getenv("REFERENCE_LOG_LEVEL", "INFO"),
    )
    config_watcher = start_reference_service_config_watcher("registry")
    config = config_watcher.config

    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=10),
        interceptors=list(build_auth_interceptors(service_name="registry")),
        options=SERVER_OPTIONS,
    )
    # First, so that a second copy stops before it touches the state.
    listen(server, config.registry_port, "REGISTRY_PORT")

    registry_service = RegistryServiceImpl(
        config_watcher=config_watcher,
        db_path=config.registry_db_path,
        heartbeat_timeout_seconds=config.registry_heartbeat_timeout_seconds,
        cleanup_interval_seconds=config.registry_cleanup_interval_seconds,
        shutdown_manager=ReferenceServiceShutdownCoordinator(
            "registry-service",
            grace_period_seconds=config.shutdown_grace_seconds,
        ),
    )
    registry_pb2_grpc.add_RegistryServiceServicer_to_server(registry_service, server)
    try:
        registry_service_name = registry_pb2.DESCRIPTOR.services_by_name[
            "RegistryService"
        ].full_name
    except Exception:
        registry_service_name = "sw4rm.registry.RegistryService"
    add_reference_health_service(server, service_names=(registry_service_name,))

    server.start()
    logging.info("Registry service started")

    # Handle graceful shutdown
    def signal_handler(signum, frame):
        logging.info(f"Received signal {signum}, shutting down...")
        agents = registry_service.get_registered_agents()
        logging.info(f"Final state: {len(agents)} registered agents")
        for agent_id, info in agents.items():
            logging.info(f"  - {agent_id[:256]!r}: {str(info.get('name', 'Unknown'))[:256]!r}")
        registry_service._shutdown_manager.stop_server(
            server,
            logger=logging.getLogger("registry.service"),
            pre_stop_hook=lambda: logging.info("Registry service entering graceful drain mode"),
        )

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Keep server running
    try:
        server.wait_for_termination()
    except KeyboardInterrupt:
        logging.info("Shutting down...")
        registry_service._shutdown_manager.stop_server(
            server,
            logger=logging.getLogger("registry.service"),
            pre_stop_hook=lambda: logging.info("Registry service entering graceful drain mode"),
        )
    finally:
        config_watcher.close()


if __name__ == '__main__':
    sys.exit(run(serve))

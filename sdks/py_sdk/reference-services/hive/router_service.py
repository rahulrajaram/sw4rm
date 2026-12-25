#!/usr/bin/env python3
"""
Minimal Router Service Implementation for SW4RM Protocol
Provides basic message routing and streaming functionality.
"""

import logging
import os
import signal
import sys
import threading
import time
import uuid
from concurrent import futures
from pathlib import Path
from typing import Dict, List, Optional

import grpc
from google.protobuf.message import DecodeError

# Import the generated protobuf modules
# Prefer stubs from the installed SDK; fallback to local generated stubs
try:
    from sw4rm.protos import router_pb2, router_pb2_grpc, common_pb2
except Exception:  # SDK not installed; use local generated stubs
    import router_pb2, router_pb2_grpc, common_pb2

from state_store import RouterStateStore
from reference_auth_middleware import build_auth_interceptors
from reference_logging import configure_reference_service_logging
from reference_config import (
    ReferenceServiceConfig,
    ReferenceServiceConfigWatcher,
    load_reference_service_config,
    start_reference_service_config_watcher,
)
from health_service import add_reference_health_service
from graceful_shutdown import (
    ReferenceServiceShutdownCoordinator,
)


_DEFAULT_DB_DIR = str(Path.cwd() / ".reference_services_state")


# Worker threads kept for calls other than StreamIncoming
_UNARY_WORKERS = 10


def _default_db_path(env_var: str, filename: str) -> str:
    explicit = os.getenv(env_var)
    if explicit:
        return explicit
    return str(Path(_DEFAULT_DB_DIR) / filename)


class RouterServiceImpl(router_pb2_grpc.RouterServiceServicer):
    """Persistent router service implementation."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        max_queue_size: Optional[int] = None,
        shutdown_manager: Optional[ReferenceServiceShutdownCoordinator] = None,
        config_watcher: Optional[ReferenceServiceConfigWatcher] = None,
        max_streams: Optional[int] = None,
    ):
        """Create the service.

        `max_queue_size` and `max_streams` override the configuration. Every
        open stream occupies a server thread, so the server's thread pool must
        be larger than `max_streams`; `build_server` takes care of that.
        """
        self._config_watcher = config_watcher
        base_config = (
            config_watcher.config
            if config_watcher is not None
            else load_reference_service_config("router")
        )

        self._fixed_max_queue_size = max_queue_size
        self.max_streams = max(
            1, base_config.router_max_streams if max_streams is None else int(max_streams)
        )
        self.db_path = db_path or base_config.router_db_path
        self._state_store = RouterStateStore(self.db_path)
        self._shutdown_manager = (
            shutdown_manager
            or ReferenceServiceShutdownCoordinator(
                "router-service",
                grace_period_seconds=base_config.shutdown_grace_seconds,
            )
        )

        self._apply_runtime_config(base_config)
        # Queued messages live only in the state store. This event per agent
        # tells its stream that the store may have a pending message. Set and
        # clear it with the lock held.
        self._message_ready: Dict[str, threading.Event] = {}
        self.active_streams: Dict[str, List] = {}
        self.message_log: List[Dict] = []
        self.lock = threading.RLock()

        # Consumer-ACK delivery contract (at-least-once with redelivery):
        # rows are marked in-flight before they are yielded to a consumer and
        # released only on AckDelivery; a lease sweeper redelivers rows whose
        # consumer never acknowledged. Consumers that never ack fall back
        # to lease-based redelivery and must dedupe consumer-side.
        self.delivery_lease_seconds = float(
            os.getenv("SW4RM_DELIVERY_LEASE_SECONDS", "30")
        )
        self._sweeper_stop = threading.Event()
        self._sweeper_thread: Optional[threading.Thread] = None

        self._restore_state()
        self._start_lease_sweeper()
        logging.info("Router service initialized")

    def _start_lease_sweeper(self) -> None:
        """Background sweeper: redeliver in-flight rows whose ack lease expired."""
        if self._sweeper_thread is not None:
            return

        def _sweep_loop() -> None:
            while not self._sweeper_stop.wait(timeout=1.0):
                try:
                    self._sweep_expired_leases()
                except Exception:  # pragma: no cover - sweeper must not die
                    logging.exception("Delivery lease sweep failed")

        self._sweeper_thread = threading.Thread(
            target=_sweep_loop, name="router-lease-sweeper", daemon=True
        )
        self._sweeper_thread.start()

    def _sweep_expired_leases(self) -> int:
        """Return expired in-flight rows to pending and wake waiting streams.

        Every agent with pending rows is woken, not only those just expired, so
        rows changed by another process are picked up too.
        """
        with self.lock:
            expired = self._state_store.expire_in_flight(self.delivery_lease_seconds)
            for agent_id in self._state_store.pending_counts():
                self._ensure_agent_queue(agent_id)
                self._message_ready[agent_id].set()
        if expired:
            logging.info(
                f"Redelivering {expired} message(s): ack lease of "
                f"{self.delivery_lease_seconds}s expired"
            )
        return expired

    def _apply_runtime_config(self, config: ReferenceServiceConfig) -> None:
        limit = self._fixed_max_queue_size
        self.max_queue_size = max(1, int(config.router_max_queue_size if limit is None else limit))

    def _refresh_runtime_config(self) -> None:
        if self._config_watcher is None:
            return
        self._apply_runtime_config(self._config_watcher.config)

    def _restore_state(self) -> None:
        # The streams of the previous process are gone, so what they had
        # received but not acknowledged is delivered again.
        self._state_store.recover_in_flight()
        for agent_id in self._state_store.list_agents():
            self._ensure_agent_queue(agent_id)

        # message log is reconstructed from durable rows for status introspection
        for entry in self._state_store.load_message_log():
            envelope = common_pb2.Envelope()
            try:
                envelope.ParseFromString(entry.get("envelope_blob", b""))
            except Exception:
                continue
            self.message_log.append(
                {
                    "message_id": entry.get("message_id", ""),
                    "producer_id": entry.get("producer_id", ""),
                    "message_type": int(getattr(envelope, "message_type", 0)),
                    "content_type": entry.get("content_type", ""),
                    "payload_size": entry.get("payload_size", 0),
                    "timestamp": entry.get("timestamp", 0),
                    "correlation_id": entry.get("correlation_id", ""),
                    "sequence_number": entry.get("sequence_number", 0),
                }
            )

    def _ensure_agent_queue(self, agent_id: str) -> None:
        if agent_id not in self._message_ready:
            self._state_store.ensure_agent(agent_id)
            ready = threading.Event()
            ready.set()  # the store may already hold messages for it
            self._message_ready[agent_id] = ready

    def SendMessage(self, request, context):
        """Route a message to its destination."""
        if self._shutdown_manager.is_draining:
            return router_pb2.SendMessageResponse(
                accepted=False,
                reason="Router service is shutting down",
            )

        self._refresh_runtime_config()
        envelope = request.msg
        message_id = envelope.message_id or str(uuid.uuid4())
        producer_id = envelope.producer_id
        envelope.message_id = message_id
        payload_size = len(envelope.payload)

        with self._shutdown_manager.track_request("SendMessage"):
            with self.lock:
                is_ack = envelope.message_type == common_pb2.MessageType.ACKNOWLEDGEMENT
                recipients = [] if is_ack else [
                    agent_id for agent_id in self._message_ready if agent_id != producer_id
                ]
                queued = self._state_store.accept_message(
                    envelope, payload_size, recipients, self.max_queue_size
                )
                self.message_log.append(
                    {
                        "message_id": message_id,
                        "producer_id": producer_id,
                        "message_type": envelope.message_type,
                        "content_type": envelope.content_type,
                        "payload_size": payload_size,
                        "timestamp": time.time(),
                        "correlation_id": envelope.correlation_id,
                        "sequence_number": envelope.sequence_number,
                    }
                )

                if is_ack:
                    logging.info(f"Received ACK message {message_id} from {producer_id}")
                    return router_pb2.SendMessageResponse(accepted=True, reason="ACK message accepted")

                for agent_id in queued:
                    self._message_ready[agent_id].set()
                for agent_id in recipients:
                    if agent_id not in queued:
                        logging.warning(f"Queue full for agent {agent_id}, dropping message")

                if queued:
                    logging.info(f"Message {message_id} delivered to {len(queued)} agents")
                    return router_pb2.SendMessageResponse(
                        accepted=True,
                        reason=f"Message delivered to {len(queued)} recipients",
                    )
                logging.warning(f"No recipients found for message {message_id}")
                return router_pb2.SendMessageResponse(
                    accepted=False,
                    reason="No recipients available",
                )

    def AckDelivery(self, request, context):
        """Consumer acknowledged delivery: release the pending row."""
        outcome = request.outcome
        if not request.agent_id or request.seq <= 0 or outcome not in (
            router_pb2.DELIVERY_ACK_OUTCOME_DELIVERED,
            router_pb2.DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE,
        ):
            return router_pb2.DeliveryAckResponse(recorded=False)
        with self.lock:
            recorded = self._state_store.ack_delivery(int(request.seq), request.agent_id)
        if not recorded:
            logging.debug(
                f"Delivery ack for unknown seq={request.seq} agent={request.agent_id} "
                "(already acked or expired for redelivery)"
            )
        elif outcome == router_pb2.DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE:
            logging.warning(
                f"Consumer {request.agent_id} reported permanent failure for seq={request.seq}; "
                "row released (no retry)"
            )
        else:
            logging.info(
                f"Delivery acked: seq={request.seq} agent={request.agent_id} "
                f"message={request.message_id or '-'}"
            )
        return router_pb2.DeliveryAckResponse(recorded=recorded)

    def _claim_next(self, agent_id: str) -> Optional[router_pb2.StreamItem]:
        """Take the agent's oldest pending message, now in-flight, if there is one."""
        with self.lock:
            while True:
                claimed = self._state_store.claim_next(agent_id)
                if claimed is None:
                    self._message_ready[agent_id].clear()
                    return None
                seq, blob = claimed
                try:
                    return router_pb2.StreamItem(
                        msg=common_pb2.Envelope.FromString(blob), seq=seq
                    )
                except DecodeError:
                    logging.error(f"Discarding unreadable message seq={seq} for {agent_id}")
                    self._state_store.discard_message(seq)

    def _stream_queue(self, agent_id: str, context):
        """Yield messages until the consumer leaves or shutdown has drained them."""
        ready = self._message_ready[agent_id]
        while context.is_active():
            # The timeout is only for noticing a departed consumer or a shutdown.
            if not ready.wait(timeout=1.0):
                if self._shutdown_manager.is_draining:
                    return
                continue
            if not context.is_active():
                return
            item = self._claim_next(agent_id)
            if item is not None:
                yield item
                logging.debug(
                    f"Streamed message seq={item.seq} to {agent_id} (in-flight, awaiting ack)"
                )

    def StreamIncoming(self, request, context):
        """Stream incoming messages for a specific agent."""
        agent_id = request.agent_id

        if self._shutdown_manager.is_draining:
            return

        logging.info(f"Starting message stream for agent: {agent_id}")

        with self._shutdown_manager.track_request("StreamIncoming"):
            with self.lock:
                if sum(map(len, self.active_streams.values())) >= self.max_streams:
                    logging.warning(f"Refused a stream for {agent_id}: {self.max_streams} are open")
                    context.abort(
                        grpc.StatusCode.RESOURCE_EXHAUSTED,
                        f"The router already serves its limit of {self.max_streams} streams",
                    )
                self._ensure_agent_queue(agent_id)
                # This stream replaces the agent's previous one: deliver again
                # what that one received but never acknowledged.
                self._state_store.reset_in_flight(agent_id)
                self._message_ready[agent_id].set()
                self.active_streams.setdefault(agent_id, []).append(context)
            try:
                # Notice a departed consumer at once, to free its thread.
                context.add_callback(self._message_ready[agent_id].set)
                yield from self._stream_queue(agent_id, context)
            except Exception as e:
                logging.error(f"Error streaming to {agent_id}: {e}")
            finally:
                with self.lock:
                    if context in self.active_streams.get(agent_id, []):
                        self.active_streams[agent_id].remove(context)
                logging.info(f"Stream ended for agent: {agent_id}")

    def get_status(self):
        """Get router status (for debugging)."""
        with self.lock:
            waiting = self._state_store.pending_counts()
            return {
                "active_agents": list(self._message_ready),
                "total_messages": len(self.message_log),
                "active_streams": {
                    agent_id: len(streams)
                    for agent_id, streams in self.active_streams.items()
                },
                "queue_sizes": {
                    agent_id: waiting.get(agent_id, 0) for agent_id in self._message_ready
                },
            }

    def get_recent_messages(self, limit=10):
        """Get recent messages (for debugging)."""
        with self.lock:
            return self.message_log[-limit:]


def build_server(router_service: RouterServiceImpl) -> grpc.Server:
    """A server whose open streams always leave threads for the other calls."""
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=router_service.max_streams + _UNARY_WORKERS),
        interceptors=list(build_auth_interceptors(service_name="router")),
    )
    router_pb2_grpc.add_RouterServiceServicer_to_server(router_service, server)
    return server


def serve():
    """Start the router service."""
    config_watcher = start_reference_service_config_watcher("router")
    config = config_watcher.config

    configure_reference_service_logging(
        service_name="router-service",
        level=os.getenv("REFERENCE_LOG_LEVEL", "INFO"),
    )

    router_service = RouterServiceImpl(
        config_watcher=config_watcher,
        db_path=config.router_db_path,
        shutdown_manager=ReferenceServiceShutdownCoordinator(
            "router-service",
            grace_period_seconds=config.shutdown_grace_seconds,
        ),
    )
    server = build_server(router_service)
    try:
        router_service_name = router_pb2.DESCRIPTOR.services_by_name["RouterService"].full_name
    except Exception:
        router_service_name = "sw4rm.router.RouterService"
    add_reference_health_service(server, service_names=(router_service_name,))

    # Listen on configurable port (default 50051)
    port = int(config.router_port)
    listen_addr = f'0.0.0.0:{port}'
    bound_port = server.add_insecure_port(listen_addr)
    if bound_port == 0:
        raise RuntimeError(f"Failed to bind Router service to {listen_addr}. Is the port in use?")

    # Start server
    server.start()
    logging.info(f"Router service started on {listen_addr}")

    # Handle graceful shutdown
    def signal_handler(signum, frame):
        logging.info(f"Received signal {signum}, shutting down...")
        try:
            logging.info(f"Final state: {router_service.get_status()}")
        except Exception:  # a busy database must not stop the shutdown
            logging.exception("Could not read the final router state")
        recent_messages = router_service.get_recent_messages(5)
        for msg in recent_messages:
            logging.info(f"  Recent message: {msg['message_id']} from {msg['producer_id']}")
        router_service._shutdown_manager.stop_server(
            server,
            logger=logging.getLogger("router.service"),
            pre_stop_hook=lambda: logging.info("Router service entering graceful drain mode"),
        )

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Keep server running
    try:
        server.wait_for_termination()
    except KeyboardInterrupt:
        logging.info("Shutting down...")
        router_service._shutdown_manager.stop_server(
            server,
            logger=logging.getLogger("router.service"),
            pre_stop_hook=lambda: logging.info("Router service entering graceful drain mode"),
        )
    finally:
        config_watcher.close()
        router_service._sweeper_stop.set()


if __name__ == '__main__':
    serve()

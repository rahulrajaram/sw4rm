#!/usr/bin/env python3
"""
Minimal Router Service Implementation for SW4RM Protocol
Provides basic message routing and streaming functionality.
"""

import json
import logging
import os
import signal
import sys
import threading
import uuid
from concurrent import futures
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import grpc
from google.protobuf.message import DecodeError

# Import the generated protobuf modules
# Prefer stubs from the installed SDK; fallback to local generated stubs
try:
    from sw4rm.protos import router_pb2, router_pb2_grpc, common_pb2
except Exception:  # SDK not installed; use local generated stubs
    import router_pb2, router_pb2_grpc, common_pb2

from state_store import LoggedMessage, RouterStateStore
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
from service_runtime import SERVER_OPTIONS, listen, run

# A gRPC client refuses larger items by default. Its stream then breaks, and
# breaks again on every reconnection, so later messages never arrive.
_MAX_ITEM_BYTES = 4 * 1024 * 1024
_MAX_SEQ = 2**63 - 1


_DEFAULT_DB_DIR = str(Path.cwd() / ".reference_services_state")


# Worker threads kept for calls other than StreamIncoming
_UNARY_WORKERS = 10

# The producer ID of the notices that the router itself sends
ROUTER_ID = "router"


def _default_db_path(env_var: str, filename: str) -> str:
    explicit = os.getenv(env_var)
    if explicit:
        return explicit
    return str(Path(_DEFAULT_DB_DIR) / filename)


def _acknowledged_message_id(envelope) -> str:
    """The message ID that an ACK envelope, in JSON or protobuf, is about."""
    payload = envelope.payload
    if "json" in envelope.content_type.lower() or payload.startswith(b"{"):
        try:
            ack = json.loads(payload)
        except ValueError:  # also covers bad UTF-8
            return ""
        if not isinstance(ack, dict):
            return ""
        message_id = ack.get("ack_for_message_id") or ack.get("ackForMessageId")
        return message_id if isinstance(message_id, str) else ""
    try:
        return common_pb2.Ack.FromString(payload).ack_for_message_id
    except DecodeError:
        return ""


def _expiry_notice(message: LoggedMessage) -> common_pb2.Envelope:
    """The FAILED ACK for a message that nobody received within its ttl_ms."""
    payload = json.dumps(
        {
            "ack_for_message_id": message.message_id,
            "ack_stage": int(common_pb2.FAILED),
            "error_code": int(common_pb2.TTL_EXPIRED),
            "note": "ttl_expired",
        }
    ).encode("utf-8")
    notice = common_pb2.Envelope(
        message_id=str(uuid.uuid4()),
        producer_id=ROUTER_ID,
        correlation_id=message.correlation_id,
        message_type=common_pb2.ACKNOWLEDGEMENT,
        content_type="application/json",
        content_length=len(payload),
        payload=payload,
    )
    notice.timestamp.GetCurrentTime()
    return notice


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
        logging.info(f"Router service initialized (state in {self.db_path})")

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
            dropped, _notified = self._state_store.expire_messages(
                _expiry_notice, self.max_queue_size
            )
            for agent_id in self._state_store.pending_counts():
                self._ensure_agent_queue(agent_id)
                self._message_ready[agent_id].set()
        for copy in expired:
            logging.warning(
                f"Redelivering message {copy.message_id[:256]!r} (seq={copy.seq}) "
                f"to {copy.agent_id[:256]!r}: "
                f"not acknowledged within the lease of {self.delivery_lease_seconds}s"
            )
        for copy in dropped:
            logging.warning(
                f"Dropped message {copy.message_id[:256]!r} (seq={copy.seq}) "
                f"for {copy.agent_id[:256]!r}: ttl_expired"
            )
        return len(expired)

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

    def _ensure_agent_queue(self, agent_id: str) -> None:
        if agent_id not in self._message_ready:
            self._state_store.ensure_agent(agent_id)
            ready = threading.Event()
            ready.set()  # the store may already hold messages for it
            self._message_ready[agent_id] = ready

    def _find_ack_recipient(self, envelope) -> Tuple[str, str]:
        """The producer an ACK goes to, or "" and the reason why there is none."""
        message_id = _acknowledged_message_id(envelope)
        if not message_id:
            return "", "VALIDATION_ERROR: the ACK payload has no ack_for_message_id"
        message = self._state_store.find_message(message_id)
        if message is None:
            return "", f"NO_ROUTE: the ACK is for an unknown message ID {message_id!r}"
        if message.message_type == common_pb2.ACKNOWLEDGEMENT:
            return "", f"VALIDATION_ERROR: message {message_id!r} is itself an ACK"
        if message.producer_id not in self._message_ready:
            return "", (
                f"NO_ROUTE: the producer {message.producer_id!r} of message "
                f"{message_id!r} has never opened a stream"
            )
        return message.producer_id, ""

    def SendMessage(self, request, context):
        """Route a message to its destination."""
        if self._shutdown_manager.is_draining:
            return router_pb2.SendMessageResponse(
                accepted=False,
                reason="Router service is shutting down",
            )

        self._refresh_runtime_config()
        envelope = request.msg
        producer_id = envelope.producer_id
        if not producer_id:
            return self._refuse(envelope, "VALIDATION_ERROR: producer_id is empty")
        if not envelope.message_id:
            envelope.message_id = str(uuid.uuid4())
        message_id = envelope.message_id
        if router_pb2.StreamItem(msg=envelope, seq=_MAX_SEQ).ByteSize() > _MAX_ITEM_BYTES:
            return self._refuse(
                envelope, f"OVERSIZE_PAYLOAD: the message is over {_MAX_ITEM_BYTES} bytes"
            )

        with self._shutdown_manager.track_request("SendMessage"), self.lock:
            if envelope.message_type == common_pb2.ACKNOWLEDGEMENT:
                producer, reason = self._find_ack_recipient(envelope)
                if not producer:
                    return self._refuse(envelope, reason)
                recipients = [producer]
            else:
                recipients = [agent_id for agent_id in self._message_ready if agent_id != producer_id]
                if not recipients:
                    return self._refuse(envelope, "NO_ROUTE: No recipients available")

            queued = self._state_store.accept_message(
                envelope, len(envelope.payload), recipients, self.max_queue_size
            )
            for agent_id in queued:
                self._message_ready[agent_id].set()

        full = [agent_id for agent_id in recipients if agent_id not in queued]
        for agent_id in full:
            logging.warning(
                f"Queue full for {agent_id[:256]!r}: message {message_id[:256]!r} not queued for it"
            )
        if not queued:
            return self._refuse(
                envelope, f"BUFFER_FULL: the queues of all {len(full)} recipients are full"
            )
        reason = f"Message queued for {len(queued)} recipients"
        if full:
            reason += f"; skipped {len(full)} recipients with full queues"
        logging.info(f"Message {message_id[:256]!r} from {producer_id[:256]!r}: {reason}")
        return router_pb2.SendMessageResponse(accepted=True, reason=reason)

    @staticmethod
    def _refuse(envelope, reason: str) -> router_pb2.SendMessageResponse:
        logging.warning(
            f"Refused message {envelope.message_id[:256]!r} from {envelope.producer_id[:256]!r}: "
            f"{reason[:1024]}"  # quotes IDs already
        )
        return router_pb2.SendMessageResponse(accepted=False, reason=reason)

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
                f"Delivery ack for unknown seq={request.seq} agent={request.agent_id[:256]!r} "
                "(already acked or expired for redelivery)"
            )
        elif outcome == router_pb2.DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE:
            logging.warning(
                f"Consumer {request.agent_id[:256]!r} reported permanent failure for seq={request.seq}; "
                "row released (no retry)"
            )
        else:
            logging.info(
                f"Delivery acked: seq={request.seq} agent={request.agent_id[:256]!r} "
                f"message={request.message_id[:256]!r}"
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
                    item = router_pb2.StreamItem(
                        msg=common_pb2.Envelope.FromString(blob), seq=seq
                    )
                    if item.ByteSize() <= _MAX_ITEM_BYTES:
                        return item
                    problem = "oversized"  # stored by a version that did not check
                except DecodeError:
                    problem = "unreadable"
                logging.error(f"Discarding {problem} message seq={seq} for {agent_id[:256]!r}")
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
                    f"Streamed message seq={item.seq} to {agent_id[:256]!r} (in-flight, awaiting ack)"
                )

    def StreamIncoming(self, request, context):
        """Stream incoming messages for a specific agent."""
        agent_id = request.agent_id

        if self._shutdown_manager.is_draining:
            return

        if not agent_id:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "agent_id is empty")

        logging.info(f"Starting message stream for agent: {agent_id[:256]!r}")

        with self._shutdown_manager.track_request("StreamIncoming"):
            with self.lock:
                if sum(map(len, self.active_streams.values())) >= self.max_streams:
                    logging.warning(
                        f"Refused a stream for {agent_id[:256]!r}: {self.max_streams} are open"
                    )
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
                # Tells the client that messages are queued for it from now on.
                context.send_initial_metadata(())
                yield from self._stream_queue(agent_id, context)
            except Exception as e:
                logging.error(f"Error streaming to {agent_id[:256]!r}: {str(e)[:512]!r}")
            finally:
                with self.lock:
                    if context in self.active_streams.get(agent_id, []):
                        self.active_streams[agent_id].remove(context)
                logging.info(f"Stream ended for agent: {agent_id[:256]!r}")

    def get_status(self):
        """Get router status (for debugging)."""
        with self.lock:
            waiting = self._state_store.pending_counts()
            return {
                "active_agents": list(self._message_ready),
                "total_messages": self._state_store.count_logged(),
                "active_streams": {
                    agent_id: len(streams) for agent_id, streams in self.active_streams.items()
                },
                "queue_sizes": {agent_id: waiting.get(agent_id, 0) for agent_id in self._message_ready},
            }

    def get_recent_messages(self, limit=10):
        """The newest accepted messages, oldest first (for debugging)."""
        return [
            {key: value for key, value in entry.items() if key != "envelope_blob"}
            for entry in self._state_store.load_message_log(limit)
        ]


def _new_server(max_streams: int) -> grpc.Server:
    """A server whose open streams always leave threads for the other calls."""
    return grpc.server(
        futures.ThreadPoolExecutor(max_workers=max_streams + _UNARY_WORKERS),
        interceptors=list(build_auth_interceptors(service_name="router")),
        options=SERVER_OPTIONS,
    )


def build_server(router_service: RouterServiceImpl) -> grpc.Server:
    """A server for a router service that already exists."""
    server = _new_server(router_service.max_streams)
    router_pb2_grpc.add_RouterServiceServicer_to_server(router_service, server)
    return server


def serve():
    """Start the router service."""
    configure_reference_service_logging(
        service_name="router-service",
        level=os.getenv("REFERENCE_LOG_LEVEL", "INFO"),
    )
    config_watcher = start_reference_service_config_watcher("router")
    config = config_watcher.config

    server = _new_server(config.router_max_streams)
    # First, so that a second copy stops before it touches the queues.
    listen(server, config.router_port, "ROUTER_PORT")

    router_service = RouterServiceImpl(
        config_watcher=config_watcher,
        db_path=config.router_db_path,
        max_streams=config.router_max_streams,
        shutdown_manager=ReferenceServiceShutdownCoordinator(
            "router-service",
            grace_period_seconds=config.shutdown_grace_seconds,
        ),
    )
    router_pb2_grpc.add_RouterServiceServicer_to_server(router_service, server)
    try:
        router_service_name = router_pb2.DESCRIPTOR.services_by_name["RouterService"].full_name
    except Exception:
        router_service_name = "sw4rm.router.RouterService"
    add_reference_health_service(server, service_names=(router_service_name,))

    server.start()
    logging.info("Router service started")

    # Handle graceful shutdown
    def signal_handler(signum, frame):
        logging.info(f"Received signal {signum}, shutting down...")
        try:
            logging.info(f"Final state: {router_service.get_status()}")
            for msg in router_service.get_recent_messages(5):
                logging.info(
                    f"  Recent message: {msg['message_id'][:256]!r} from {msg['producer_id'][:256]!r}"
                )
        except Exception:  # a busy database must not stop the shutdown
            logging.exception("Could not read the final router state")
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
    sys.exit(run(serve))

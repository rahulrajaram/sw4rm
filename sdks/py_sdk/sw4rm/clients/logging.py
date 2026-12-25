from __future__ import annotations

from typing import Any

from sw4rm.clients._grpc import STUBS_MISSING, load_stub


class LoggingClient:
    """Client for the SW4RM Logging Service.

    Provides centralized log ingestion for agent activities. Log events are
    structured with correlation IDs for tracing across distributed agent
    interactions.

    Attributes:
        _channel: gRPC channel for service communication
        _stub: Generated gRPC stub for LoggingService
    """

    def __init__(self, channel: Any, timeout: float = 30.0) -> None:
        self._channel = channel
        self._pb2, self._stub = load_stub(channel, "logging", "LoggingService", timeout)

    def ingest(self, event: Any) -> Any:
        """Ingest a log event into the logging service.

        Args:
            event: A ``LogEvent`` message, or a dict with ``LogEvent``
                fields (``ts`` — a ``google.protobuf.Timestamp``,
                ``correlation_id``, ``agent_id``, ``event_type``,
                ``level`` — INFO|WARN|ERROR, ``details_json``).

        Returns:
            IngestResponse with the acknowledgment (``ok``).
        """
        self._require()
        if not isinstance(event, self._pb2.LogEvent):
            event = self._pb2.LogEvent(**event)
        return self._stub.Ingest(event)

    def _require(self) -> None:
        if not self._stub:
            raise RuntimeError(STUBS_MISSING)

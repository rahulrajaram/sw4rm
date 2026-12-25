from __future__ import annotations

from typing import Any

from . import tracing


def _grpc_required():
    raise RuntimeError("grpc is required for interceptors. Install grpcio.")


try:
    import grpc  # type: ignore
except Exception:  # pragma: no cover - optional import
    grpc = None  # type: ignore


# grpc.intercept_channel accepts only subclasses of its own interceptor types.
_CLIENT_INTERCEPTORS: tuple[type, ...] = () if grpc is None else (
    grpc.UnaryUnaryClientInterceptor,
    grpc.UnaryStreamClientInterceptor,
    grpc.StreamUnaryClientInterceptor,
    grpc.StreamStreamClientInterceptor,
)


class _MetadataInterceptor(*_CLIENT_INTERCEPTORS):  # type: ignore[misc]
    """Adds metadata to every kind of call. Subclasses say which."""

    def _metadata(self) -> list[tuple[str, str]]:
        raise NotImplementedError

    def _intercept(self, continuation, details, request):  # type: ignore
        return continuation(
            _ClientCallDetails(
                method=details.method,
                timeout=details.timeout,
                metadata=(*(details.metadata or ()), *self._metadata()),
                credentials=details.credentials,
                wait_for_ready=getattr(details, "wait_for_ready", None),
                compression=getattr(details, "compression", None),
            ),
            request,
        )

    def intercept_unary_unary(self, continuation, client_call_details, request):  # type: ignore
        return self._intercept(continuation, client_call_details, request)

    def intercept_unary_stream(self, continuation, client_call_details, request):  # type: ignore
        return self._intercept(continuation, client_call_details, request)

    def intercept_stream_unary(self, continuation, client_call_details, request_iterator):  # type: ignore
        return self._intercept(continuation, client_call_details, request_iterator)

    def intercept_stream_stream(self, continuation, client_call_details, request_iterator):  # type: ignore
        return self._intercept(continuation, client_call_details, request_iterator)


class CorrelationIdClientInterceptor(_MetadataInterceptor):
    """Adds correlation-id and user-agent metadata to outgoing calls.

    gRPC replaces the user agent of a call with that of its channel, so
    ``user_agent`` takes effect only through :func:`channel_with_interceptors`.
    """

    def __init__(self, *, correlation_id: str | None = None, user_agent: str | None = None) -> None:
        if grpc is None:
            _grpc_required()
        self._correlation_id = correlation_id
        self._user_agent = user_agent or "sw4rm-protocol-sdk/0.1"

    def _metadata(self) -> list[tuple[str, str]]:
        metadata = [("user-agent", self._user_agent)]
        if self._correlation_id:
            metadata.insert(0, ("x-correlation-id", self._correlation_id))
        return metadata


class TracingClientInterceptor(_MetadataInterceptor):
    """Injects distributed trace context into outgoing gRPC metadata."""

    def _metadata(self) -> list[tuple[str, str]]:
        current_trace = tracing.get_current_trace()
        if current_trace is None:
            return []
        return list(tracing.trace_context_to_metadata(current_trace).items())


class _ClientCallDetails(object if grpc is None else grpc.ClientCallDetails):  # type: ignore
    def __init__(self, method, timeout, metadata, credentials, wait_for_ready, compression):
        self.method = method
        self.timeout = timeout
        self.metadata = metadata
        self.credentials = credentials
        self.wait_for_ready = wait_for_ready
        self.compression = compression


def channel_with_interceptors(target: str, *interceptors: Any, secure: bool = False) -> Any:
    """Create a channel with the provided client interceptors attached.

    Example:
        ch = channel_with_interceptors(
            "localhost:50051",
            CorrelationIdClientInterceptor(correlation_id="abc-123"),
        )

    ``target`` can have an ``http://`` prefix, or ``https://`` with ``secure``.
    Raises ValueError if the prefix and ``secure`` disagree.
    """
    if grpc is None:
        _grpc_required()
    scheme, separator, rest = target.partition("://")
    if separator and scheme.lower() in ("http", "https"):
        if secure != (scheme.lower() == "https"):
            raise ValueError(f"{target!r} does not match secure={secure}")
        target = rest.rstrip("/")
    options = [
        ("grpc.primary_user_agent", interceptor._user_agent)
        for interceptor in interceptors
        if isinstance(interceptor, CorrelationIdClientInterceptor)
    ]
    base = (
        grpc.secure_channel(target, grpc.ssl_channel_credentials(), options=options)
        if secure
        else grpc.insecure_channel(target, options=options)
    )
    if not interceptors:
        return base
    return grpc.intercept_channel(base, *interceptors)

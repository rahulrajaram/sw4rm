"""What the gRPC clients share: a deadline for each unary call, and typed errors."""
from __future__ import annotations

import logging
from importlib import import_module
from typing import Any, Callable

import grpc

from sw4rm import constants as C
from sw4rm.exceptions import RPCError, SW4RMError, TimeoutError as OperationTimeoutError

logger = logging.getLogger("sw4rm.clients")

STUBS_MISSING = (
    "Protobuf stubs not generated. Reinstall sw4rm-sdk, "
    "or run `make protos` in a source checkout."
)

_ERROR_CODES = {
    "INVALID_ARGUMENT": C.VALIDATION_ERROR,
    "DEADLINE_EXCEEDED": C.ACK_TIMEOUT,
    "PERMISSION_DENIED": C.PERMISSION_DENIED,
    "UNAUTHENTICATED": C.PERMISSION_DENIED,
    "INTERNAL": C.INTERNAL_ERROR,
}


def load_stub(channel: Any, module: str, service: str, timeout: float | None) -> tuple[Any, Any]:
    """Return the messages and the stub of a service, or (None, None) without them."""
    try:
        import_module("sw4rm.protos")
        messages = import_module(f"sw4rm.protos.{module}_pb2")
        services = import_module(f"sw4rm.protos.{module}_pb2_grpc")
        return messages, getattr(services, f"{service}Stub")(_Channel(channel, timeout))
    except Exception as error:
        logger.warning("Cannot load the generated code of %s: %s", service, error)
        return None, None


class _Details(str):
    """``details`` is text in RPCError and a method in grpc.RpcError. This is both."""

    def __call__(self) -> str:
        return str(self)


class _CallError(RPCError, grpc.RpcError):
    """A failed call, for ``except RPCError`` and for ``except grpc.RpcError``.

    The methods of the gRPC error, such as ``code()``, work on it too.
    """

    def __init__(self, path: str, error: Any) -> None:
        status = error.code().name
        details = _Details(error.details() or "")
        code = _ERROR_CODES.get(status)
        if status == "RESOURCE_EXHAUSTED" and "message larger than max" in details:
            code = C.OVERSIZE_PAYLOAD
        # RPCError's own constructor does not pass on what TimeoutError needs.
        SW4RMError.__init__(self, f"{path} failed", C.NO_ROUTE if code is None else code)
        self.status_code = status
        self.details = details
        self._error = error

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._error, name)


class _DeadlineError(_CallError, OperationTimeoutError):
    """The deadline of a call passed. The server may still have done the work."""

    def __init__(self, path: str, error: Any, timeout: float | None) -> None:
        super().__init__(path, error)
        self.operation = path
        self.timeout_ms = int((timeout or 0) * 1000)


# The text of an error starts with its class name.
_CallError.__name__ = _CallError.__qualname__ = "RPCError"
_DeadlineError.__name__ = _DeadlineError.__qualname__ = "TimeoutError"


def _typed(path: str, error: grpc.RpcError, timeout: float | None) -> Exception:
    if not callable(getattr(error, "code", None)):
        return error
    if error.code() is grpc.StatusCode.DEADLINE_EXCEEDED:
        return _DeadlineError(path, error, timeout)
    return _CallError(path, error)


class _Channel:
    """The two kinds of call that SW4RM services have, on top of a real channel."""

    def __init__(self, channel: Any, timeout: float | None) -> None:
        self._channel = channel
        self._timeout = timeout

    def unary_unary(self, path: str, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        method = self._channel.unary_unary(path, *args, **kwargs)

        def call(request: Any, timeout: float | None = None, **options: Any) -> Any:
            timeout = timeout or self._timeout
            try:
                return method(request, timeout=timeout, **options)
            except grpc.RpcError as error:
                raise _typed(path, error, timeout) from error

        return call

    def unary_stream(self, path: str, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        method = self._channel.unary_stream(path, *args, **kwargs)

        def call(request: Any, timeout: float | None = None, **options: Any) -> _Stream:
            return _Stream(path, method(request, timeout=timeout, **options), timeout)

        return call


def _incomplete(path: str) -> RPCError:
    return RPCError(
        f"{path} returned an incomplete result",
        "UNKNOWN",
        "the stream ended without a final frame",
        C.INTERNAL_ERROR,
    )


# Streams whose last item says that it is the last (spec 18.6).
_IS_LAST: dict[str, Callable[[Any], bool]] = {
    "/sw4rm.tool.ToolService/CallStream": lambda frame: frame.final,
}


class _Stream:
    """The iterator of a server stream. ``cancel()`` and the like work as in gRPC."""

    def __init__(self, path: str, stream: Any, timeout: float | None) -> None:
        self._path = path
        self._stream = stream
        self._timeout = timeout
        self._is_last = _IS_LAST.get(path)

    def __iter__(self) -> "_Stream":
        return self

    def __next__(self) -> Any:
        try:
            item = next(self._stream)
        except StopIteration:
            if self._is_last is not None:
                raise _incomplete(self._path) from None
            raise
        except grpc.RpcError as error:
            raise _typed(self._path, error, self._timeout) from error
        if self._is_last is not None and self._is_last(item):
            self._is_last = None
        return item

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._stream, name)

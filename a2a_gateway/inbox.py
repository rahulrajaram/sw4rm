"""Receives what SW4RM agents send back to the gateway: ACKs and replies."""

import json
import logging
import threading
import time
from typing import Any, Callable, NamedTuple

import grpc
from google.protobuf.message import DecodeError

from sw4rm.clients.router import RouterClient
from sw4rm.protos import common_pb2

logger = logging.getLogger("a2a-gateway")

# A sender does not wait longer than this for the stream to open. Routers of
# 0.6.0 announce it only with the first message.
SUBSCRIBE_WAIT_S = 5.0

MAX_RETRY_DELAY_S = 5.0


class AppAck(NamedTuple):
    message_id: str
    stage: int
    error_code: int
    note: str


def _enum_number(enum, value: Any) -> int | None:
    """An enum value given as a number or as a name."""
    if isinstance(value, str) and value in enum.keys():
        return enum.Value(value)
    if isinstance(value, int) and not isinstance(value, bool) and value in enum.values():
        return value
    return None


def parse_ack(envelope: Any) -> AppAck | None:
    """Read an ACK payload, JSON or a protobuf Ack. None if it is neither."""
    payload = bytes(envelope.payload)
    if "protobuf" in envelope.content_type.lower():
        try:
            ack = common_pb2.Ack.FromString(payload)
        except DecodeError:
            return None
        fields = {"ack_for_message_id": ack.ack_for_message_id, "ack_stage": ack.ack_stage,
                  "error_code": ack.error_code, "note": ack.note}
    else:
        try:
            fields = json.loads(payload)
        except (ValueError, RecursionError):
            return None
    if not isinstance(fields, dict):
        return None
    message_id, note = fields.get("ack_for_message_id"), fields.get("note")
    stage = _enum_number(common_pb2.AckStage, fields.get("ack_stage"))
    if not isinstance(message_id, str) or not message_id or not stage:
        return None
    error_code = _enum_number(common_pb2.ErrorCode, fields.get("error_code") or 0)
    return AppAck(message_id, stage, error_code or 0, note if isinstance(note, str) else "")


class RouterInbox:
    """One router stream for each producer ID that the gateway sends as.

    Agents address ACKs and replies to the producer. ``handle`` gets every
    received envelope; the delivery is acknowledged once it returns.
    """

    def __init__(self, channel: grpc.Channel, producer_ids: list[str],
                 handle: Callable[[Any], None]) -> None:
        self._channel = channel
        self._client = RouterClient(channel)
        self._handle = handle
        self._stopped = threading.Event()
        self._connected = False
        self._streams: dict[str, Any] = {}
        self._broken: set[str] = set()
        # When the last attempt to open a stream began, and whether it is over.
        self._tried = dict.fromkeys(producer_ids, time.monotonic())
        self._settled = {producer_id: threading.Event() for producer_id in producer_ids}
        self._retry = {producer_id: threading.Event() for producer_id in producer_ids}
        self._lock = threading.Lock()
        self._threads = [
            threading.Thread(target=self._receive, args=(producer_id,), daemon=True,
                             name=f"a2a-inbox-{producer_id}")
            for producer_id in self._settled
        ]

    def start(self) -> None:
        self._channel.subscribe(self._on_connectivity, try_to_connect=True)
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self._channel.unsubscribe(self._on_connectivity)
        for stream in list(self._streams.values()):
            stream.cancel()
        for retry in self._retry.values():
            retry.set()
        for thread in self._threads:
            thread.join(5)

    def _on_connectivity(self, state: grpc.ChannelConnectivity) -> None:
        self._connected = state is grpc.ChannelConnectivity.READY

    def healthy(self) -> bool:
        """The router is connected and no stream has failed since."""
        return self._connected and not self._broken

    def wait_subscribed(self, producer_id: str) -> None:
        """Give a new stream time to open, so that no early ACK is missed.

        A broken stream is tried again at once. This returns when that fails.
        """
        settled = self._settled.get(producer_id)
        if settled is None:
            return
        with self._lock:
            if producer_id in self._broken:
                self._tried[producer_id] = time.monotonic()
                settled.clear()
                self._retry[producer_id].set()
        settled.wait(max(0.0, self._tried[producer_id] + SUBSCRIBE_WAIT_S - time.monotonic()))

    def _receive(self, producer_id: str) -> None:
        delay = 0.1
        while not self._stopped.is_set():
            self._tried[producer_id] = time.monotonic()
            stream = self._client.stream_incoming(producer_id)
            self._streams[producer_id] = stream
            if self._stopped.is_set():
                stream.cancel()
            try:
                stream.initial_metadata()  # Returns early if the call fails.
                if not stream.done():
                    self._open(producer_id)
                for item in stream:
                    self._open(producer_id)
                    delay = 0.1
                    self._deliver(producer_id, item)
                problem = "the router closed it"
            except grpc.RpcError as error:
                problem = f"{error.code().name}: {error.details()}"
            if self._stopped.is_set():
                return
            with self._lock:
                self._broken.add(producer_id)
                self._settled[producer_id].set()
            logger.warning("The router stream for %s ended (%s); trying again",
                           producer_id, " ".join(problem.split()))
            self._retry[producer_id].wait(delay)
            self._retry[producer_id].clear()
            delay = min(delay * 2, MAX_RETRY_DELAY_S)

    def _open(self, producer_id: str) -> None:
        with self._lock:
            self._broken.discard(producer_id)
            self._settled[producer_id].set()

    def _deliver(self, producer_id: str, item: Any) -> None:
        try:
            self._handle(item.msg)
        except Exception:  # Not acknowledged, so the router delivers it again.
            logger.exception("Could not process a message for %s", producer_id)
            return
        self._client.ack_delivery(producer_id, item.seq, item.msg.message_id)

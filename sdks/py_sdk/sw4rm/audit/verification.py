# Copyright 2025 Rahul Rajaram
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Create and check audit proofs.

Every SDK builds a proof over the same bytes, so one written by one SDK can be
checked by another. ``documentation/clients/audit-proofs.md`` defines the format.
"""

import hashlib
import hmac
import uuid
from typing import Any, List, Mapping, Optional, Union

from .. import constants as C
from .types import AuditProof

SIMPLE_HASH = "simple_hash"
HMAC_SHA256 = "hmac_sha256"

# Every envelope field that travels on the wire, in proof order, except
# timestamp and payload, which follow. ``state`` is left out because it changes
# while the message is being handled.
_FIELDS = (
    ("message_id", str),
    ("idempotency_token", str),
    ("producer_id", str),
    ("correlation_id", str),
    ("parent_correlation_id", str),
    ("sequence_number", int),
    ("retry_count", int),
    ("message_type", int),
    ("content_type", str),
    ("content_length", int),
    ("repo_id", str),
    ("worktree_id", str),
    ("hlc_timestamp", str),
    ("ttl_ms", int),
)
# Received envelopes may carry the MessageType name instead of its number.
_MESSAGE_TYPES = {
    name: getattr(C, name)
    for name in (
        "MESSAGE_TYPE_UNSPECIFIED",
        "CONTROL",
        "DATA",
        "HEARTBEAT",
        "NOTIFICATION",
        "ACKNOWLEDGEMENT",
        "HITL_INVOCATION",
        "WORKTREE_CONTROL",
        "NEGOTIATION",
        "TOOL_CALL",
        "TOOL_RESULT",
        "TOOL_ERROR",
    )
}
_KNOWN = {name for name, _ in _FIELDS} | {"timestamp", "payload"}
_NOT_COVERED = {"state", "audit_proof", "audit_policy_id", "effective_policy_id"}


def _frame(*parts: Union[str, bytes]) -> bytes:
    """Join parts with their lengths, so that no two part lists look the same."""
    framed = []
    for part in parts:
        data = part.encode("utf-8") if isinstance(part, str) else part
        framed += [len(data).to_bytes(8, "big"), data]
    return b"".join(framed)


def _envelope_digest(envelope: Any) -> bytes:
    if isinstance(envelope, Mapping):
        unknown = set(envelope) - _KNOWN - _NOT_COVERED
        if unknown:
            raise ValueError(f"an audit proof cannot cover envelope fields {sorted(unknown)}")
        get = envelope.get
        timestamp = envelope.get("timestamp")
    else:  # protobuf message
        def get(name: str) -> Any:
            return getattr(envelope, name)

        timestamp = envelope.timestamp if envelope.HasField("timestamp") else None

    parts: List[Union[str, bytes]] = ["sw4rm-envelope-v1"]
    for name, kind in _FIELDS:
        value = get(name)
        if name == "message_type" and isinstance(value, str) and not value.isdigit():
            if value not in _MESSAGE_TYPES:
                raise ValueError(f"unknown message type {value!r}")
            value = _MESSAGE_TYPES[value]
        parts.append(str(int(value or 0)) if kind is int else (value or ""))
    if timestamp is None:
        parts += ["", ""]
    elif isinstance(timestamp, Mapping):
        parts += [str(int(timestamp.get(unit, 0))) for unit in ("seconds", "nanos")]
    else:
        parts += [str(timestamp.seconds), str(timestamp.nanos)]
    payload = get("payload")
    parts.append(b"" if payload is None else payload)
    return hashlib.sha256(_frame(*parts)).digest()


def compute_envelope_hash(envelope: Any) -> str:
    """Hash the wire fields of an envelope, except its delivery ``state``.

    Args:
        envelope: Envelope dict or protobuf ``Envelope``

    Returns:
        Hex-encoded SHA-256 hash

    Raises:
        ValueError: If the message type name is unknown, or the dict has a field
            that is not part of an envelope, because leaving it out silently
            would give false assurance
    """
    return _envelope_digest(envelope).hex()


def _require_key(key: bytes) -> bytes:
    """Refuse a missing key, which would otherwise mean an unkeyed proof."""
    if not key:
        raise ValueError("a keyed audit proof needs a key that is not empty")
    return key


def _proof_data(envelope: Any, proof: AuditProof, key: Optional[bytes]) -> bytes:
    message = _frame(
        "sw4rm-audit-proof-v1",
        _envelope_digest(envelope),
        proof.proof_id,
        proof.actor_id,
        proof.action,
        proof.created_at,
    )
    if key is None:
        return hashlib.sha256(message).digest()
    return hmac.new(key, message, hashlib.sha256).digest()


def _create(envelope: Any, actor_id: str, action: str, key: Optional[bytes]) -> AuditProof:
    from ..envelope import now_hlc_stub

    proof = AuditProof(
        proof_id=str(uuid.uuid4()),
        proof_type=SIMPLE_HASH if key is None else HMAC_SHA256,
        proof_data=b"",
        created_at=now_hlc_stub(),
        actor_id=actor_id,
        action=action,
    )
    proof.proof_data = _proof_data(envelope, proof, key)
    return proof


def create_simple_proof(envelope: Any, actor_id: str, action: str = "") -> AuditProof:
    """Record that ``actor_id`` performed ``action`` on this exact envelope.

    The proof is a plain hash. It shows that the envelope, actor, action or time
    was changed by accident or mixed up, but anyone who can change them can also
    make a new proof. Use :func:`create_keyed_proof` to prevent that.
    """
    return _create(envelope, actor_id, action, None)


def create_keyed_proof(
    envelope: Any, actor_id: str, action: str = "", *, key: bytes
) -> AuditProof:
    """Like :func:`create_simple_proof`, but only holders of ``key`` can make one.

    Every holder can, so a shared key does not show which of them did. Use a
    random key of at least 32 bytes.
    """
    return _create(envelope, actor_id, action, _require_key(key))


def verify_audit_proof(envelope: Any, proof: AuditProof) -> bool:
    """Check that a simple proof matches this envelope and its own details.

    A no-op proof proves nothing and is rejected. So is a keyed proof, which
    needs :func:`verify_keyed_proof`.
    """
    return proof.proof_type == SIMPLE_HASH and hmac.compare_digest(
        proof.proof_data, _proof_data(envelope, proof, None)
    )


def verify_keyed_proof(envelope: Any, proof: AuditProof, *, key: bytes) -> bool:
    """Check that a holder of ``key`` made this proof for this envelope.

    A simple proof is rejected, so nobody can swap one in for a keyed proof.
    """
    key = _require_key(key)
    return proof.proof_type == HMAC_SHA256 and hmac.compare_digest(
        proof.proof_data, _proof_data(envelope, proof, key)
    )

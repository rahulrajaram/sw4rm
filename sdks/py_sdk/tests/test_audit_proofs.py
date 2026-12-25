"""An audit proof is valid only for the exact envelope, actor and action it names."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from sw4rm import constants as C
from sw4rm.audit import (
    AuditProof,
    InMemoryAuditor,
    NoOpAuditor,
    compute_envelope_hash,
    create_keyed_proof,
    create_simple_proof,
    verify_audit_proof,
    verify_keyed_proof,
)
from sw4rm.envelope import build_envelope
from sw4rm.protos import common_pb2

KEY = b"k" * 32
VECTORS = json.loads(
    (Path(__file__).resolve().parents[3] / "tests/conformance_vectors/audit_proof_vectors.json")
    .read_text(encoding="utf-8")
)["vectors"]
CHANGES = {
    "message_id": "x", "idempotency_token": "x", "producer_id": "x", "correlation_id": "x",
    "parent_correlation_id": "x", "sequence_number": 99, "retry_count": 99, "message_type": 9,
    "content_type": "x", "content_length": 99, "repo_id": "x", "worktree_id": "x",
    "hlc_timestamp": "x", "ttl_ms": 99, "timestamp": None, "payload": b"x",
}


@pytest.fixture
def envelope() -> dict:
    return build_envelope(
        producer_id="agent-1", message_type=C.DATA, payload=b"\x00\xffwork", sequence_number=2**60
    )


@pytest.fixture(params=["simple", "keyed"])
def kind(request):
    """``(create, verify)`` for one kind of proof."""
    if request.param == "simple":
        return create_simple_proof, verify_audit_proof
    return (
        lambda *args: create_keyed_proof(*args, key=KEY),
        lambda *args: verify_keyed_proof(*args, key=KEY),
    )


@pytest.mark.parametrize("vector", VECTORS, ids=lambda v: v["id"])
def test_proofs_match_every_other_sdk(vector) -> None:
    envelope = dict(vector["envelope"])
    envelope["payload"] = bytes.fromhex(envelope.pop("payload_hex", ""))
    assert compute_envelope_hash(envelope) == vector["envelope_sha256"]
    key = bytes.fromhex(vector["key_hex"])
    details = {name: vector[name] for name in ("proof_id", "actor_id", "action", "created_at")}
    simple = AuditProof(
        proof_type="simple_hash", proof_data=bytes.fromhex(vector["simple_hash"]), **details
    )
    keyed = AuditProof(
        proof_type="hmac_sha256", proof_data=bytes.fromhex(vector["hmac_sha256"]), **details
    )
    assert verify_audit_proof(envelope, simple)
    assert verify_keyed_proof(envelope, keyed, key=key)


def test_the_changes_below_cover_every_wire_field() -> None:
    wire = {field.name for field in common_pb2.Envelope.DESCRIPTOR.fields}
    assert set(CHANGES) == wire - {"state"}


@pytest.mark.parametrize("field", CHANGES)
def test_changing_any_wire_field_breaks_the_proof(kind, envelope, field) -> None:
    create, verify = kind
    proof = create(envelope, "agent-1", "send")
    assert verify(envelope, proof)
    assert not verify({**envelope, field: CHANGES[field]}, proof)


@pytest.mark.parametrize("field", ["state", "audit_proof", "audit_policy_id", "effective_policy_id"])
def test_delivery_state_and_local_notes_can_change(kind, envelope, field) -> None:
    create, verify = kind
    proof = create(envelope, "agent-1", "send")
    assert verify({**envelope, field: C.FULFILLED_ENVELOPE if field == "state" else b"x"}, proof)


@pytest.mark.parametrize("field", ["proof_id", "actor_id", "action", "created_at"])
def test_changing_the_proof_details_breaks_it(kind, envelope, field) -> None:
    create, verify = kind
    assert not verify(envelope, replace(create(envelope, "agent-1", "send"), **{field: "x"}))


@pytest.mark.parametrize("data", [b"", b"\x01" * 32, None])
def test_made_up_or_cut_proof_data_is_rejected(kind, envelope, data) -> None:
    create, verify = kind
    proof = create(envelope, "agent-1", "send")
    assert not verify(envelope, replace(proof, proof_data=proof.proof_data[:-1] if data is None else data))


def test_each_check_accepts_only_its_own_kind(envelope) -> None:
    simple = create_simple_proof(envelope, "agent-1")
    keyed = create_keyed_proof(envelope, "agent-1", key=KEY)
    noop = NoOpAuditor().create_proof(envelope, "send")
    for other in (keyed, noop, replace(simple, proof_type="unknown")):
        assert not verify_audit_proof(envelope, other)
        assert not InMemoryAuditor().verify_proof(envelope, other)
    for other in (simple, noop, create_keyed_proof(envelope, "agent-1", key=b"other")):
        assert not verify_keyed_proof(envelope, other, key=KEY)
        assert not InMemoryAuditor(key=KEY).verify_proof(envelope, other)
    assert NoOpAuditor().verify_proof(envelope, noop)


def test_an_auditor_refuses_an_empty_key() -> None:
    with pytest.raises(ValueError):
        InMemoryAuditor(key=b"")


@pytest.mark.parametrize("key", [b"", None])
def test_a_keyed_proof_needs_a_key(envelope, key) -> None:
    with pytest.raises(ValueError):
        create_keyed_proof(envelope, "agent-1", key=key)
    # Anyone can make this one: it has the unkeyed hash and a keyed label.
    forged = replace(create_simple_proof(envelope, "agent-1"), proof_type="hmac_sha256")
    for proof in (create_keyed_proof(envelope, "agent-1", key=KEY), forged):
        with pytest.raises(ValueError):
            verify_keyed_proof(envelope, proof, key=key)


@pytest.mark.parametrize("key", [None, KEY])
def test_auditor_names_its_own_agent_and_covers_the_action(envelope, key) -> None:
    auditor = InMemoryAuditor(actor_id="agent-2", key=key)
    proof = auditor.create_proof(envelope, "receive")
    assert (proof.actor_id, proof.action) == ("agent-2", "receive")
    assert proof.proof_type == ("simple_hash" if key is None else "hmac_sha256")
    assert auditor.record(envelope, "receive", proof).actor_id == "agent-2"
    assert auditor.verify_proof(envelope, proof)
    assert not auditor.verify_proof(envelope, replace(proof, action="reject"))
    assert InMemoryAuditor(key=key).create_proof(envelope, "send").actor_id == "agent-1"


def test_an_empty_actor_is_not_replaced_by_the_producer(envelope) -> None:
    auditor = InMemoryAuditor(actor_id="")
    assert auditor.create_proof(envelope, "receive").actor_id == ""
    assert auditor.record(envelope, "receive").actor_id == ""


def test_a_message_type_name_means_its_number(envelope) -> None:
    for name, number in common_pb2.MessageType.items():
        assert compute_envelope_hash({**envelope, "message_type": name}) == compute_envelope_hash(
            {**envelope, "message_type": number}
        )


@pytest.mark.parametrize("name", ["UNSUPPORTED_MESSAGE_TYPE", "FAILED", "os", "data", ""])
def test_any_other_message_type_name_is_an_error(envelope, name) -> None:
    with pytest.raises(ValueError, match="message type"):
        compute_envelope_hash({**envelope, "message_type": name})


def test_the_receiver_of_a_message_can_check_its_proof(kind, envelope) -> None:
    create, verify = kind
    proof = create(envelope, "agent-1", "send")
    fields = {f.name for f in common_pb2.Envelope.DESCRIPTOR.fields}
    sent = common_pb2.Envelope(**{name: value for name, value in envelope.items() if name in fields})
    received = common_pb2.Envelope.FromString(sent.SerializeToString())
    assert verify(received, proof)
    received.payload += b"!"
    assert not verify(received, proof)


def test_a_missing_timestamp_survives_the_wire() -> None:
    received = common_pb2.Envelope(message_id="m1", producer_id="p", message_type=C.DATA)
    same = {"message_id": "m1", "producer_id": "p", "message_type": "DATA"}
    assert compute_envelope_hash(received) == compute_envelope_hash(same)


def test_a_field_the_proof_cannot_cover_is_an_error(envelope) -> None:
    with pytest.raises(ValueError, match="note"):
        create_simple_proof({**envelope, "note": "please check me"}, "agent-1")

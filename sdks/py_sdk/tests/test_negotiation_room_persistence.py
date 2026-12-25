"""NegotiationRoom durability tests (campaign crash-conformance S1 family).

Invariants:
- S1: a proposal plus the votes accepted before a process kill survive the
  kill; after restart, vote submission continues and the decision is
  computed from surviving votes — never from a silently empty room.
- Write-through: an RPC that returned success has its row on disk.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
from pathlib import Path

import pytest

grpc = pytest.importorskip("grpc")

# Only the parent directory, as coordination/server.py does.
sys.path.insert(0, str(Path(__file__).parent.parent / "reference-services"))

from sw4rm.protos import negotiation_room_pb2  # noqa: E402
from coordination.negotiation_room_state_store import NegotiationRoomStateStore  # noqa: E402


def _db(tmp_path: Path) -> str:
    return str(tmp_path / "negotiation_room.sqlite3")


def _make_room(tmp_path: Path):
    from coordination.negotiation_room_service import NegotiationRoomServiceImpl

    return NegotiationRoomServiceImpl(db_path=_db(tmp_path))


def _proposal(artifact_id: str):
    return negotiation_room_pb2.NegotiationProposal(
        artifact_id=artifact_id,
        negotiation_room_id="room-1",
        producer_id="producer-1",
    )


def _vote(artifact_id: str, critic_id: str, score: float = 8.0, confidence: float = 0.9):
    return negotiation_room_pb2.NegotiationVote(
        artifact_id=artifact_id,
        critic_id=critic_id,
        score=score,
        confidence=confidence,
    )


class _Ctx:
    """Minimal ServicerContext stand-in that records gRPC errors."""

    def __init__(self):
        self.code = None
        self.details = None

    def set_code(self, code):
        self.code = code

    def set_details(self, details):
        self.details = details

    def add_callback(self, callback):
        return True


def test_s1_state_survives_kill_mid_vote_collection(tmp_path: Path) -> None:
    room = _make_room(tmp_path)
    ctx = _Ctx()

    resp = room.SubmitProposal(
        negotiation_room_pb2.SubmitProposalRequest(proposal=_proposal("art-1")), ctx
    )
    assert resp.artifact_id == "art-1"

    # Two critics vote before the "kill".
    for critic in ("critic-1", "critic-2"):
        r = room.SubmitVote(
            negotiation_room_pb2.SubmitVoteRequest(
                vote=_vote("art-1", critic)
            ),
            ctx,
        )
        assert r.artifact_id == "art-1"

    del room  # SIGKILL equivalent: nothing flushed explicitly, WAL committed

    # New process: state replays from the store.
    room2 = _make_room(tmp_path)
    ctx2 = _Ctx()

    # The proposal is visible.
    got = room2.get_proposal("art-1")
    assert got is not None and got.artifact_id == "art-1"

    # Both pre-kill votes survived.
    votes = room2.GetVotes(
        negotiation_room_pb2.GetVotesRequest(artifact_id="art-1"), ctx2
    )
    assert {v.critic_id for v in votes.votes} == {"critic-1", "critic-2"}

    # The pre-kill duplicate-vote guard still holds across restart.
    room2.SubmitVote(
        negotiation_room_pb2.SubmitVoteRequest(vote=_vote("art-1", "critic-1")),
        ctx2,
    )
    assert ctx2.code == grpc.StatusCode.ALREADY_EXISTS

    # A third critic votes post-restart; decision work continues normally.
    ctx3 = _Ctx()
    r = room2.SubmitVote(
        negotiation_room_pb2.SubmitVoteRequest(vote=_vote("art-1", "critic-3")),
        ctx3,
    )
    assert r.artifact_id == "art-1" and ctx3.code is None

    # Decision storage works on the replayed state.
    assert room2.store_decision(
        negotiation_room_pb2.NegotiationDecision(
            artifact_id="art-1",
            outcome=negotiation_room_pb2.APPROVED,
        )
    )
    d = room2.GetDecision(
        negotiation_room_pb2.GetDecisionRequest(artifact_id="art-1"), _Ctx()
    )
    assert d.decision.outcome == negotiation_room_pb2.APPROVED


def test_write_through_rows_are_on_disk_after_rpc_returns(tmp_path: Path) -> None:
    """The store file holds rows immediately after successful RPCs."""
    room = _make_room(tmp_path)
    room.SubmitProposal(
        negotiation_room_pb2.SubmitProposalRequest(proposal=_proposal("art-2")), _Ctx()
    )
    room.SubmitVote(
        negotiation_room_pb2.SubmitVoteRequest(vote=_vote("art-2", "critic-9")), _Ctx()
    )

    store = NegotiationRoomStateStore(_db(tmp_path))
    assert "art-2" in store.load_proposals()
    votes = store.load_votes()
    assert [c for c, _ in votes.get("art-2", [])] == ["critic-9"]
    assert store.load_decisions() == {}


def test_clear_all_clears_persistence(tmp_path: Path) -> None:
    room = _make_room(tmp_path)
    room.SubmitProposal(
        negotiation_room_pb2.SubmitProposalRequest(proposal=_proposal("art-3")), _Ctx()
    )
    room.clear_all()
    store = NegotiationRoomStateStore(_db(tmp_path))
    assert store.load_proposals() == {}
    assert store.load_votes() == {}


def _decision(artifact_id: str):
    return negotiation_room_pb2.NegotiationDecision(
        artifact_id=artifact_id, outcome=negotiation_room_pb2.APPROVED
    )


def test_replayed_undecided_proposal_can_be_waited_for(tmp_path: Path) -> None:
    _make_room(tmp_path).SubmitProposal(
        negotiation_room_pb2.SubmitProposalRequest(proposal=_proposal("art-4")), _Ctx()
    )
    room = _make_room(tmp_path)

    decide = threading.Timer(0.2, room.store_decision, (_decision("art-4"),))
    decide.start()
    ctx = _Ctx()
    response = room.WaitForDecision(
        negotiation_room_pb2.WaitForDecisionRequest(artifact_id="art-4", timeout_seconds=10), ctx
    )
    decide.join()
    assert ctx.code is None
    assert response.decision.outcome == negotiation_room_pb2.APPROVED


def test_failed_write_can_be_retried(tmp_path: Path, monkeypatch) -> None:
    """A write that failed leaves nothing in memory, so the retry succeeds."""
    room = _make_room(tmp_path)
    steps = [
        ("upsert_proposal", lambda ctx: room.SubmitProposal(
            negotiation_room_pb2.SubmitProposalRequest(proposal=_proposal("art-5")), ctx)),
        ("insert_vote", lambda ctx: room.SubmitVote(
            negotiation_room_pb2.SubmitVoteRequest(vote=_vote("art-5", "critic-1")), ctx)),
        ("upsert_decision", lambda ctx: room.store_decision(_decision("art-5"))),
    ]

    def disk_full(*args):
        raise sqlite3.OperationalError("disk full")

    for write, call in steps:
        with monkeypatch.context() as patch:
            patch.setattr(room._state_store, write, disk_full)
            with pytest.raises(sqlite3.OperationalError):
                call(_Ctx())
        ctx = _Ctx()
        assert call(ctx)
        assert ctx.code is None


@pytest.mark.parametrize("field", ["score", "confidence"])
def test_vote_that_is_not_a_number_is_refused(tmp_path: Path, field: str) -> None:
    room = _make_room(tmp_path)
    room.SubmitProposal(
        negotiation_room_pb2.SubmitProposalRequest(proposal=_proposal("art-6")), _Ctx()
    )
    ctx = _Ctx()
    vote = _vote("art-6", "critic-1", **{field: float("nan")})
    room.SubmitVote(negotiation_room_pb2.SubmitVoteRequest(vote=vote), ctx)
    assert ctx.code == grpc.StatusCode.INVALID_ARGUMENT

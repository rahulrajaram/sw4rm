"""Tests for A2A-to-SW4RM adapter."""
import base64
import json
import os
import sqlite3
from pathlib import Path

import grpc
import pytest
from unittest.mock import MagicMock

import sw4rm
from sw4rm.clients.router import RouterClient
from sw4rm.clients.scheduler import SchedulerClient
from sw4rm.protos import common_pb2, router_pb2, scheduler_pb2

from a2a_gateway.agent_card import agent_descriptor_to_card, make_gateway_card
from a2a_gateway.adapter import (
    A2AToSW4RMAdapter,
    SqliteTaskStore,
    TaskState,
    TaskStore,
    TaskStoreFull,
    a2a_message_to_sw4rm_envelope,
    sw4rm_envelope_to_a2a_message,
    sw4rm_agent_state_to_a2a_task_state,
)
from a2a_gateway.server import A2AHTTPHandler, _dispatch, make_http_handler


class _Stub:
    """Answers one RPC and keeps the real protobuf requests it was sent."""

    def __init__(self, **responses):
        self.requests = []
        for method, response in responses.items():
            setattr(self, method, lambda request, response=response, **_: (
                self.requests.append(request) or response))


def _router(accepted=True, reason=""):
    """The real SDK client, so every envelope must fit the canonical proto."""
    client = RouterClient(grpc.insecure_channel("localhost:1"))
    client._stub = _Stub(SendMessage=router_pb2.SendMessageResponse(accepted=accepted, reason=reason))
    return client


def _scheduler(enqueued=True):
    client = SchedulerClient(grpc.insecure_channel("localhost:1"))
    client._stub = _Stub(SubmitTask=scheduler_pb2.SubmitTaskResponse(accepted=True),
                         RequestPreemption=scheduler_pb2.PreemptResponse(enqueued=enqueued))
    return client


class TestAgentCard:
    """Tests for A2A Agent Card generation."""

    def test_descriptor_to_card_basic(self):
        descriptor = {
            "agent_id": "code-writer",
            "name": "Code Writer Agent",
            "description": "Writes Python code",
            "capabilities": ["code-generation", "refactoring"],
        }
        card = agent_descriptor_to_card(descriptor)

        assert card["name"] == "Code Writer Agent"
        assert card["description"] == "Writes Python code"
        assert card["version"] == sw4rm.__version__
        # Nothing that no test proves may be claimed.
        assert "protocolVersion" not in card
        assert not any(card["capabilities"].values())
        assert card["capabilities"]["streaming"] is False
        assert len(card["skills"]) == 2
        assert card["skills"][0]["tags"] == ["code-generation"]

    def test_descriptor_to_card_defaults(self):
        card = agent_descriptor_to_card({"agent_id": "minimal"})

        assert card["name"] == "minimal"
        assert "SW4RM agent" in card["description"]
        assert "text/plain" in card["supportedContentTypes"]

    def test_descriptor_to_card_modalities(self):
        descriptor = {
            "agent_id": "media",
            "modalities_supported": ["image/png", "text/html"],
        }
        card = agent_descriptor_to_card(descriptor)

        assert card["supportedContentTypes"] == ["image/png", "text/html"]

    def test_gateway_card(self):
        card = make_gateway_card(gateway_url="http://myhost:9999")

        assert card["name"] == "SW4RM Gateway"
        assert "http://myhost:9999" in card["url"]
        assert card["capabilities"]["streaming"] is False

    def test_gateway_card_with_agents(self):
        agents = [
            {"agent_id": "a1", "name": "Agent One", "capabilities": ["chat"]},
            {"agent_id": "a2", "name": "Agent Two", "capabilities": ["code"]},
        ]
        card = make_gateway_card(agents=agents)

        assert len(card["skills"]) == 2
        assert card["skills"][0]["name"] == "Agent One"


class TestMessageTranslation:
    """Tests for A2A Message <-> SW4RM Envelope translation."""

    def test_message_to_envelope(self):
        message = {
            "role": "user",
            "parts": [{"text": {"text": "Write a hello world program"}}],
            "message_id": "msg-123",
            "metadata": {"sw4rm.sender": "user-42"},
        }

        envelope = a2a_message_to_sw4rm_envelope(
            message=message,
            target_agent_id="code-writer",
            task_id="task-456",
        )

        client = _router()
        client.send_message(envelope)
        wire = client._stub.requests[0].msg
        assert wire.message_id
        assert wire.producer_id == "a2a-gateway"
        assert wire.message_type == common_pb2.DATA
        assert wire.correlation_id == wire.idempotency_token == "task-456"
        assert wire.content_type == "application/json"
        assert wire.content_length == len(wire.payload)

        payload = json.loads(wire.payload)
        assert payload["to"] == "code-writer"
        assert payload["a2a_task_id"] == "task-456"
        assert payload["role"] == "user"
        assert len(payload["parts"]) == 1

    def test_message_to_envelope_default_sender(self):
        message = {"role": "user", "parts": []}
        envelope = a2a_message_to_sw4rm_envelope(message, "agent-x", "t1")

        assert envelope["producer_id"] == "a2a-gateway"

    def test_message_to_envelope_ignores_caller_sender_metadata(self):
        message = {
            "role": "user",
            "parts": [],
            "metadata": {"sw4rm.sender": "spoofed-identity"},
        }
        envelope = a2a_message_to_sw4rm_envelope(message, "agent-x", "t1")
        assert envelope["producer_id"] == "a2a-gateway"

        envelope = a2a_message_to_sw4rm_envelope(
            message, "agent-x", "t1", producer_id="authenticated-caller"
        )
        assert envelope["producer_id"] == "authenticated-caller"

    def test_envelope_to_message_json(self):
        payload = json.dumps({
            "a2a_task_id": "task-1",
            "parts": [{"text": {"text": "Result: 42"}}],
        }).encode()

        envelope = {
            "producer_id": "code-writer",
            "message_id": "env-789",
            "correlation_id": "task-1",
            "message_type": 2,
            "payload": payload,
        }

        message = sw4rm_envelope_to_a2a_message(envelope)

        assert message["role"] == "agent"
        assert message["task_id"] == "task-1"
        assert len(message["parts"]) == 1
        assert message["metadata"]["sw4rm.producer_id"] == "code-writer"

    def test_envelope_to_message_binary(self):
        envelope = {
            "producer_id": "binary-agent",
            "payload": b"\x89PNG\r\n\x1a\n",
            "message_type": 2,
        }

        message = sw4rm_envelope_to_a2a_message(envelope)

        assert message["role"] == "agent"
        assert len(message["parts"]) == 1
        # Binary content should be wrapped as file part, readable from JSON
        content = json.loads(json.dumps(message))["parts"][0]["file"]["bytes"]
        assert base64.b64decode(content) == envelope["payload"]

    @pytest.mark.parametrize("payload", [b"[1]", b"text", b"3", b'{"parts": "x"}', b'{"parts": [1]}'])
    def test_envelope_to_message_other_text(self, payload):
        message = sw4rm_envelope_to_a2a_message({"payload": payload})
        assert message["parts"] == [{"text": {"text": payload.decode()}}]


class TestTaskStore:
    """Tests for in-memory task store."""

    def test_create_and_get(self):
        store = TaskStore()
        task = store.create_task("agent-1", {"role": "user", "parts": []})

        assert task["id"]
        assert task["status"]["state"] == TaskState.SUBMITTED
        assert task["metadata"]["sw4rm.target_agent"] == "agent-1"

        fetched = store.get_task(task["id"])
        assert fetched == task

    def test_update_state(self):
        store = TaskStore()
        task = store.create_task("agent-1", {"role": "user", "parts": []})

        store.update_state(task["id"], TaskState.WORKING)
        updated = store.get_task(task["id"])
        assert updated["status"]["state"] == TaskState.WORKING

    def test_add_artifact(self):
        store = TaskStore()
        task = store.create_task("agent-1", {"role": "user", "parts": []})

        artifact = {"artifact_id": "art-1", "name": "result.py"}
        store.add_artifact(task["id"], artifact)

        updated = store.get_task(task["id"])
        assert len(updated["artifacts"]) == 1

    def test_get_nonexistent(self):
        store = TaskStore()
        assert store.get_task("nonexistent") is None

    def test_list_tasks(self):
        store = TaskStore()
        store.create_task("a1", {"role": "user"}, context_id="ctx-1")
        store.create_task("a2", {"role": "user"}, context_id="ctx-1")
        store.create_task("a3", {"role": "user"}, context_id="ctx-2")

        all_tasks = store.list_tasks()
        assert len(all_tasks) == 3

        ctx1_tasks = store.list_tasks(context_id="ctx-1")
        assert len(ctx1_tasks) == 2


    def test_a_full_store_drops_the_oldest_finished_task_only(self):
        store = TaskStore(max_tasks=3)
        running, first, second = (store.create_task("a", {}) for _ in range(3))
        with pytest.raises(TaskStoreFull):
            store.create_task("a", {})
        for task in (first, second):
            store.update_state(task["id"], TaskState.COMPLETED)
        added = store.create_task("a", {})
        assert [t["id"] for t in store.list_tasks()] == [running["id"], second["id"], added["id"]]

    def test_the_store_is_bounded_in_bytes(self):
        store = TaskStore(max_bytes=100_000)
        for _ in range(100):
            task = store.create_task("a", {"parts": [{"text": {"text": "x" * 5000}}]})
            store.add_artifact(task["id"], {"parts": "y" * 5000})
            store.update_state(task["id"], TaskState.COMPLETED)
        assert len(store.list_tasks()) > 1
        used = sum(len(json.dumps(t)) for t in store.list_tasks())
        assert store._bytes == used <= 101_000  # A state change always fits.
        with pytest.raises(TaskStoreFull):
            store.add_artifact(task["id"], {"parts": "z" * 100_000})


    def test_a_change_that_fails_drops_no_finished_task(self):
        store = TaskStore(max_bytes=2000)
        task = store.create_task("a", {})
        store.update_state(task["id"], TaskState.COMPLETED)
        with pytest.raises(TaskStoreFull):
            store.create_task("a", {"parts": "x" * 5000})
        assert store.add_artifact("unknown", {"parts": "x" * 1900}) is None
        assert store.get_task(task["id"])


class TestStateMapping:
    """Tests for SW4RM AgentState → A2A TaskState mapping."""

    def test_running_maps_to_working(self):
        assert sw4rm_agent_state_to_a2a_task_state(4) == TaskState.WORKING

    def test_completed_maps_to_completed(self):
        assert sw4rm_agent_state_to_a2a_task_state(9) == TaskState.COMPLETED

    def test_failed_maps_to_failed(self):
        assert sw4rm_agent_state_to_a2a_task_state(10) == TaskState.FAILED

    def test_waiting_maps_to_input_required(self):
        assert sw4rm_agent_state_to_a2a_task_state(5) == TaskState.INPUT_REQUIRED

    def test_shutting_down_maps_to_canceled(self):
        assert sw4rm_agent_state_to_a2a_task_state(11) == TaskState.CANCELED

    def test_unknown_maps_to_working(self):
        assert sw4rm_agent_state_to_a2a_task_state(999) == TaskState.WORKING


class TestAdapter:
    """Tests for A2AToSW4RMAdapter end-to-end."""

    def test_send_message_creates_task(self):
        router = _router()
        adapter = A2AToSW4RMAdapter(router_client=router)

        message = {
            "role": "user",
            "parts": [{"text": {"text": "Hello"}}],
        }
        task = adapter.send_message(message, target_agent_id="agent-1")

        assert task["id"]
        assert task["status"]["state"] == TaskState.SUBMITTED
        assert len(router._stub.requests) == 1

    def test_send_message_rejected_by_the_router_fails(self):
        scheduler = _scheduler()
        adapter = A2AToSW4RMAdapter(
            router_client=_router(accepted=False, reason="No recipients available"),
            scheduler_client=scheduler,
        )
        task = adapter.send_message({"parts": []}, target_agent_id="agent-1")

        assert task["status"]["state"] == TaskState.FAILED
        assert "No recipients available" in json.dumps(task["status"]["message"])
        assert scheduler._stub.requests == []  # nothing to schedule

    def test_send_message_handles_routing_failure(self):
        mock_router = MagicMock()
        mock_router.send_message.side_effect = Exception("connection refused")
        adapter = A2AToSW4RMAdapter(router_client=mock_router)

        message = {"role": "user", "parts": []}
        task = adapter.send_message(message, target_agent_id="dead-agent")

        assert task["status"]["state"] == TaskState.FAILED

    def test_get_task(self):
        adapter = A2AToSW4RMAdapter()
        message = {"role": "user", "parts": []}
        task = adapter.send_message(message, target_agent_id="agent-1")

        fetched = adapter.get_task(task["id"])
        assert fetched["id"] == task["id"]

    def test_cancel_task(self):
        scheduler = _scheduler()
        adapter = A2AToSW4RMAdapter(scheduler_client=scheduler)

        message = {"role": "user", "parts": []}
        task = adapter.send_message(message, target_agent_id="agent-1")

        # Only the agent knows whether it stopped.
        asked = adapter.cancel_task(task["id"])
        assert asked["status"]["state"] == TaskState.SUBMITTED
        assert "has not confirmed" in json.dumps(asked["status"]["message"])
        submitted, preempted = scheduler._stub.requests
        assert (submitted.agent_id, submitted.task_id) == ("agent-1", task["id"])
        assert (preempted.agent_id, preempted.task_id) == ("agent-1", task["id"])

    def test_cancel_refused_by_the_scheduler_keeps_the_state(self):
        adapter = A2AToSW4RMAdapter(scheduler_client=_scheduler(enqueued=False))
        task = adapter.send_message({"parts": []}, target_agent_id="agent-1")

        result = adapter.cancel_task(task["id"])
        assert result["status"]["state"] == TaskState.SUBMITTED
        assert "Cancel failed" in json.dumps(result["status"]["message"])

    def test_cancel_leaves_a_finished_task_alone(self):
        adapter = A2AToSW4RMAdapter(router_client=_router(accepted=False))
        task = adapter.send_message({"parts": []}, target_agent_id="agent-1")

        assert adapter.cancel_task(task["id"])["status"]["state"] == TaskState.FAILED

    def test_cancel_nonexistent_task(self):
        adapter = A2AToSW4RMAdapter()
        assert adapter.cancel_task("nonexistent") is None

    def test_get_agent_card_gateway(self):
        adapter = A2AToSW4RMAdapter(gateway_url="http://test:1234")
        card = adapter.get_agent_card()

        assert card["name"] == "SW4RM Gateway"
        assert "http://test:1234" in card["url"]


class TestSqliteTaskStore:
    """Tests for SQLite-backed task store."""

    def _make_store(self, tmp_path):
        db_path = os.path.join(tmp_path, "test_tasks.db")
        return SqliteTaskStore(db_path=db_path), db_path

    def test_a_new_file_is_private(self, tmp_path):
        _, path = self._make_store(tmp_path)
        assert os.stat(path).st_mode & 0o777 == 0o600

    @pytest.mark.parametrize("damage", ["corrupt", "read-only"])
    def test_a_message_that_cannot_be_stored_is_not_sent(self, tmp_path, damage):
        store, path = self._make_store(tmp_path)
        router = _router()
        adapter = A2AToSW4RMAdapter(router_client=router, task_store=store)
        if damage == "corrupt":
            Path(path).write_bytes(b"not a database" * 100)
        else:
            store._connect = lambda: sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        with pytest.raises(sqlite3.Error):
            adapter.send_message({"parts": []}, target_agent_id="agent-1")
        assert router._stub.requests == []
        if damage == "corrupt":
            assert Path(path).read_bytes().startswith(b"not a database")

    def test_create_and_get(self, tmp_path):
        store, _ = self._make_store(tmp_path)
        task = store.create_task("agent-1", {"role": "user", "parts": []})

        assert task["id"]
        assert task["status"]["state"] == TaskState.SUBMITTED
        assert task["metadata"]["sw4rm.target_agent"] == "agent-1"

        fetched = store.get_task(task["id"])
        assert fetched["id"] == task["id"]
        assert fetched["status"]["state"] == TaskState.SUBMITTED

    def test_persistence_across_instances(self, tmp_path):
        store1, db_path = self._make_store(tmp_path)
        task = store1.create_task("agent-1", {"role": "user", "parts": []})
        task_id = task["id"]

        # Create a new store instance pointing to the same DB
        store2 = SqliteTaskStore(db_path=db_path)
        fetched = store2.get_task(task_id)
        assert fetched is not None
        assert fetched["id"] == task_id

    def test_update_state(self, tmp_path):
        store, _ = self._make_store(tmp_path)
        task = store.create_task("agent-1", {"role": "user", "parts": []})

        updated = store.update_state(task["id"], TaskState.WORKING)
        assert updated["status"]["state"] == TaskState.WORKING

        # Verify persistence
        fetched = store.get_task(task["id"])
        assert fetched["status"]["state"] == TaskState.WORKING

    def test_update_state_nonexistent(self, tmp_path):
        store, _ = self._make_store(tmp_path)
        assert store.update_state("no-such-task", TaskState.WORKING) is None

    def test_list_by_context(self, tmp_path):
        store, _ = self._make_store(tmp_path)
        store.create_task("a1", {"role": "user"}, context_id="ctx-1")
        store.create_task("a2", {"role": "user"}, context_id="ctx-1")
        store.create_task("a3", {"role": "user"}, context_id="ctx-2")

        all_tasks = store.list_tasks()
        assert len(all_tasks) == 3

        ctx1_tasks = store.list_tasks(context_id="ctx-1")
        assert len(ctx1_tasks) == 2

    def test_add_artifact(self, tmp_path):
        store, _ = self._make_store(tmp_path)
        task = store.create_task("agent-1", {"role": "user", "parts": []})

        artifact = {"artifact_id": "art-1", "name": "result.py"}
        updated = store.add_artifact(task["id"], artifact)
        assert len(updated["artifacts"]) == 1
        assert updated["artifacts"][0]["artifact_id"] == "art-1"

    def test_add_artifact_nonexistent(self, tmp_path):
        store, _ = self._make_store(tmp_path)
        assert store.add_artifact("no-such-task", {"id": "x"}) is None

    def test_get_nonexistent(self, tmp_path):
        store, _ = self._make_store(tmp_path)
        assert store.get_task("nonexistent") is None


class TestJSONRPC:
    """Tests for JSON-RPC 2.0 dispatch logic."""

    def _make_adapter(self):
        return A2AToSW4RMAdapter(gateway_url="http://test:8080")

    def test_get_agent_card(self):
        adapter = self._make_adapter()
        result = _dispatch(adapter, "GetAgentCard", {})
        assert result["name"] == "SW4RM Gateway"

    def test_send_message(self):
        adapter = self._make_adapter()
        params = {
            "message": {
                "role": "user",
                "parts": [{"text": {"text": "hello"}}],
                "metadata": {"sw4rm.target_agent": "agent-1"},
            }
        }
        result = _dispatch(adapter, "SendMessage", params)
        assert "task" in result
        assert result["task"]["id"]

    def test_send_message_missing_target(self):
        adapter = self._make_adapter()
        params = {"message": {"role": "user", "parts": []}}
        result = _dispatch(adapter, "SendMessage", params)
        assert "error" in result

    def test_get_task(self):
        adapter = self._make_adapter()
        # Create a task first
        msg = {
            "role": "user",
            "parts": [],
            "metadata": {"sw4rm.target_agent": "a1"},
        }
        task = adapter.send_message(msg, target_agent_id="a1")

        result = _dispatch(adapter, "GetTask", {"task_id": task["id"]})
        assert "task" in result
        assert result["task"]["id"] == task["id"]

    def test_get_task_not_found(self):
        adapter = self._make_adapter()
        result = _dispatch(adapter, "GetTask", {"task_id": "no-such-id"})
        assert "error" in result

    def test_cancel_task(self):
        adapter = self._make_adapter()
        msg = {
            "role": "user",
            "parts": [],
            "metadata": {"sw4rm.target_agent": "a1"},
        }
        task = adapter.send_message(msg, target_agent_id="a1")

        result = _dispatch(adapter, "CancelTask", {"task_id": task["id"]})
        assert "task" in result
        assert result["task"]["status"]["state"] == TaskState.SUBMITTED
        assert "no scheduler" in json.dumps(result["task"]["status"]["message"])

    def test_method_not_found(self):
        adapter = self._make_adapter()
        result = _dispatch(adapter, "NonExistentMethod", {})
        assert result is None

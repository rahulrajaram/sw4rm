from __future__ import annotations

from typing import Any

from sw4rm.clients._grpc import STUBS_MISSING, load_stub


class ActivityClient:
    """Client for ActivityService to append/list artifacts."""

    def __init__(self, channel: Any, timeout: float = 30.0) -> None:
        self._channel = channel
        self._pb2, self._stub = load_stub(channel, "activity", "ActivityService", timeout)

    def _require(self) -> None:
        if not self._stub:
            raise RuntimeError(STUBS_MISSING)

    def append_artifact(self, negotiation_id: str, kind: str, version: str, content_type: str, content: bytes, created_at: str) -> Any:
        self._require()
        artifact = self._pb2.Artifact(
            negotiation_id=negotiation_id,
            kind=kind,
            version=version,
            content_type=content_type,
            content=content,
            created_at=created_at,
        )
        req = self._pb2.AppendArtifactRequest(artifact=artifact)
        return self._stub.AppendArtifact(req)

    def list_artifacts(self, negotiation_id: str, kind: str | None = None) -> Any:
        self._require()
        req = self._pb2.ListArtifactsRequest(negotiation_id=negotiation_id, kind=kind or "")
        return self._stub.ListArtifacts(req)


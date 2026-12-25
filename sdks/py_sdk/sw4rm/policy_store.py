"""Policy storage and retrieval abstractions.

This module provides a storage layer for managing EffectivePolicy instances,
supporting both in-memory and persistent storage backends.

Policy snapshots are immutable once stored. Each policy is versioned using
timestamp-based UUIDs to ensure uniqueness and provide chronological ordering.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Protocol, Optional
from urllib.parse import quote

from sw4rm._files import replace_file
from sw4rm.policy_types import EffectivePolicy

_MAX_NAME_BYTES = 200  # of a new file. File systems allow 255.
_LOOKS_HASHED = re.compile(r"-[0-9a-f]{64}\.json$")


def generate_policy_version() -> str:
    """Generate a unique version identifier for a policy.

    Uses a combination of timestamp and UUID to ensure uniqueness
    and provide some chronological ordering.

    Returns:
        A version string in the format: {timestamp_ms}_{uuid}
    """
    timestamp_ms = int(time.time() * 1000)
    unique_id = str(uuid.uuid4())
    return f"{timestamp_ms}_{unique_id}"


class PolicyStore(Protocol):
    """Protocol defining the interface for policy storage backends.

    All policy storage implementations must support these operations.
    Policies are immutable once stored - saving a policy with the same
    policy_id but different version creates a new snapshot in the history.
    """

    def get_policy(self, policy_id: str) -> EffectivePolicy:
        """Retrieve the latest version of a policy by ID.

        Args:
            policy_id: Unique identifier for the policy.

        Returns:
            The most recent version of the policy.

        Raises:
            KeyError: If no policy with the given ID exists.
        """
        ...

    def save_policy(self, policy: EffectivePolicy) -> str:
        """Save a policy snapshot and return its policy_id.

        If the policy has no version set, a new version is generated.
        The policy snapshot is immutable once saved.

        Args:
            policy: The policy to save.

        Returns:
            The policy_id of the saved policy.
        """
        ...

    def list_policies(self, prefix: str = "") -> list[str]:
        """List all policy IDs, optionally filtered by prefix.

        Args:
            prefix: Optional prefix to filter policy IDs.

        Returns:
            List of policy IDs matching the prefix.
        """
        ...

    def get_policy_history(self, policy_id: str) -> list[EffectivePolicy]:
        """Retrieve the complete version history for a policy.

        Returns policies in chronological order (oldest to newest).

        Args:
            policy_id: Unique identifier for the policy.

        Returns:
            List of all versions of the policy.

        Raises:
            KeyError: If no policy with the given ID exists.
        """
        ...


class PolicyStoreABC(ABC):
    """Abstract base class for policy storage backends.

    Provides the same interface as PolicyStore Protocol but as an ABC
    for implementations that prefer inheritance over structural typing.
    """

    @abstractmethod
    def get_policy(self, policy_id: str) -> EffectivePolicy:
        """Retrieve the latest version of a policy by ID."""
        pass

    @abstractmethod
    def save_policy(self, policy: EffectivePolicy) -> str:
        """Save a policy snapshot and return its policy_id."""
        pass

    @abstractmethod
    def list_policies(self, prefix: str = "") -> list[str]:
        """List all policy IDs, optionally filtered by prefix."""
        pass

    @abstractmethod
    def get_policy_history(self, policy_id: str) -> list[EffectivePolicy]:
        """Retrieve the complete version history for a policy."""
        pass


def _copy(policy: EffectivePolicy) -> EffectivePolicy:
    """Return a copy that shares nothing with ``policy``, so neither can change the other."""
    return EffectivePolicy.from_dict(copy.deepcopy(policy.to_dict()))


class InMemoryPolicyStore(PolicyStoreABC):
    """In-memory implementation of PolicyStore.

    Stores policies in memory with full version history. Data is lost
    when the process terminates. Suitable for testing and transient usage.

    Thread-safety: This implementation is NOT thread-safe. Use external
    synchronization if accessed from multiple threads.
    """

    def __init__(self) -> None:
        """Initialize an empty in-memory policy store."""
        # Maps policy_id -> list of EffectivePolicy (chronological order)
        self._policies: dict[str, list[EffectivePolicy]] = {}

    def get_policy(self, policy_id: str) -> EffectivePolicy:
        """Retrieve the latest version of a policy by ID.

        Args:
            policy_id: Unique identifier for the policy.

        Returns:
            The most recent version of the policy.

        Raises:
            KeyError: If no policy with the given ID exists.
        """
        if policy_id not in self._policies:
            raise KeyError(f"Policy not found: {policy_id}")
        return _copy(self._policies[policy_id][-1])

    def save_policy(self, policy: EffectivePolicy) -> str:
        """Save a policy snapshot and return its policy_id.

        If the policy has no version set or has version "1.0" (default),
        a new version is generated. The policy is deep-copied to ensure
        immutability.

        Args:
            policy: The policy to save.

        Returns:
            The policy_id of the saved policy.
        """
        # Generate version if not set or if using default
        if not policy.version or policy.version == "1.0":
            policy.version = generate_policy_version()

        # Ensure policy_id is set
        if not policy.policy_id:
            policy.policy_id = f"policy_{str(uuid.uuid4())}"

        snapshot = _copy(policy)

        # Store in history
        if policy.policy_id not in self._policies:
            self._policies[policy.policy_id] = []
        self._policies[policy.policy_id].append(snapshot)

        return policy.policy_id

    def list_policies(self, prefix: str = "") -> list[str]:
        """List all policy IDs, optionally filtered by prefix.

        Args:
            prefix: Optional prefix to filter policy IDs.

        Returns:
            List of policy IDs matching the prefix, sorted alphabetically.
        """
        if prefix:
            return sorted([pid for pid in self._policies.keys() if pid.startswith(prefix)])
        return sorted(self._policies.keys())

    def get_policy_history(self, policy_id: str) -> list[EffectivePolicy]:
        """Retrieve the complete version history for a policy.

        Returns policies in chronological order (oldest to newest).

        Args:
            policy_id: Unique identifier for the policy.

        Returns:
            List of all versions of the policy.

        Raises:
            KeyError: If no policy with the given ID exists.
        """
        if policy_id not in self._policies:
            raise KeyError(f"Policy not found: {policy_id}")
        return [_copy(policy) for policy in self._policies[policy_id]]


def _read_policy_file(path: Path) -> Optional[dict]:
    """Return the contents of a policy file, or None if there is no such file.

    A damaged file is an error: treating it as empty would erase it on the next
    save.
    """
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(content)
    except ValueError as exc:
        raise ValueError(f"Policy file is damaged: {path}: {exc}") from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("policy_id"), str)
        or not isinstance(data.get("versions"), list)
        or not all(isinstance(version, dict) for version in data["versions"])
    ):
        raise ValueError(f"Policy file is damaged: {path}: not a policy history")
    return data


class JSONFilePolicyStore(PolicyStoreABC):
    """File-based implementation of PolicyStore using JSON.

    Persists policies to disk as JSON files with full version history.
    Each policy is stored in a separate file named {policy_id}.json, with
    "_" for each slash. If that name is taken or too long, it has a hash instead.

    Storage format:
        {
            "policy_id": "...",
            "versions": [
                {policy dict},
                {policy dict},
                ...
            ]
        }

    Thread-safety: This implementation is NOT thread-safe. Use external
    synchronization if accessed from multiple threads.

    Attributes:
        storage_dir: Directory where policy JSON files are stored.
    """

    def __init__(self, storage_dir: str | Path) -> None:
        """Initialize a JSON file-based policy store.

        Creates the storage directory if it doesn't exist.

        Args:
            storage_dir: Directory to store policy JSON files.
        """
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)

    def _get_policy_file(self, policy_id: str) -> Path:
        """Return the file that holds a policy, or that a new policy should use.

        IDs that differ can share the plain name, for example "a/b" and "a_b".
        The first one keeps it, and the others get a name with a hash.
        """
        digest = hashlib.sha256(policy_id.encode("utf-8")).hexdigest()
        hashed = self.storage_dir / f"{quote(policy_id, safe='')[:100]}-{digest}.json"
        name = policy_id.replace("/", "_").replace("\\", "_") + ".json"
        size = len(os.fsencode(name))
        if "\0" in name or size > 255:
            return hashed
        plain = self.storage_dir / name
        stored = _read_policy_file(plain)
        if stored is not None and stored["policy_id"] == policy_id:
            return plain
        # New files avoid these names, but older releases used them.
        if stored is not None or size > _MAX_NAME_BYTES or _LOOKS_HASHED.search(name):
            return hashed
        other = _read_policy_file(hashed)
        return hashed if other is not None and other["policy_id"] == policy_id else plain

    def _read(self, policy_id: str) -> Optional[dict]:
        """Return the contents of a policy's file, or None if there is none."""
        data = _read_policy_file(self._get_policy_file(policy_id))
        return data if data is not None and data["policy_id"] == policy_id else None

    def get_policy(self, policy_id: str) -> EffectivePolicy:
        """Retrieve the latest version of a policy by ID.

        Args:
            policy_id: Unique identifier for the policy.

        Returns:
            The most recent version of the policy.

        Raises:
            KeyError: If no policy with the given ID exists.
            ValueError: If the policy file is damaged.
        """
        data = self._read(policy_id)
        if data is None:
            raise KeyError(f"Policy not found: {policy_id}")

        versions = data["versions"]
        if not versions:
            raise KeyError(f"Policy has no versions: {policy_id}")

        return EffectivePolicy.from_dict(versions[-1])

    def save_policy(self, policy: EffectivePolicy) -> str:
        """Save a policy snapshot and return its policy_id.

        If the policy has no version set or has version "1.0" (default),
        a new version is generated. The policy is appended to the version
        history in the JSON file.

        Args:
            policy: The policy to save.

        Returns:
            The policy_id of the saved policy.

        Raises:
            ValueError: If the existing policy file is damaged or belongs to another
                policy. It is left as it is.
        """
        # Generate version if not set or if using default
        if not policy.version or policy.version == "1.0":
            policy.version = generate_policy_version()

        # Ensure policy_id is set
        if not policy.policy_id:
            policy.policy_id = f"policy_{str(uuid.uuid4())}"

        # Load existing versions or create new structure
        policy_file = self._get_policy_file(policy.policy_id)
        stored = _read_policy_file(policy_file)
        if stored is not None and stored["policy_id"] != policy.policy_id:
            raise ValueError(f"{policy_file} belongs to the policy {stored['policy_id']!r}")
        versions = stored["versions"] if stored is not None else []

        # Append new version
        versions.append(policy.to_dict())

        # Write back to file
        data = {
            "policy_id": policy.policy_id,
            "versions": versions
        }

        replace_file(
            policy_file,
            json.dumps(data, indent=2, ensure_ascii=False),
        )

        return policy.policy_id

    def list_policies(self, prefix: str = "") -> list[str]:
        """List all policy IDs, optionally filtered by prefix.

        Args:
            prefix: Optional prefix to filter policy IDs.

        Returns:
            List of policy IDs matching the prefix, sorted alphabetically.

        Raises:
            ValueError: If a policy file is damaged.
        """
        policy_ids = []

        for file_path in self.storage_dir.glob("*.json"):
            data = _read_policy_file(file_path)
            # The file may have been deleted since the directory was listed.
            if data is not None and data["policy_id"].startswith(prefix):
                policy_ids.append(data["policy_id"])

        return sorted(policy_ids)

    def get_policy_history(self, policy_id: str) -> list[EffectivePolicy]:
        """Retrieve the complete version history for a policy.

        Returns policies in chronological order (oldest to newest).

        Args:
            policy_id: Unique identifier for the policy.

        Returns:
            List of all versions of the policy.

        Raises:
            KeyError: If no policy with the given ID exists.
            ValueError: If the policy file is damaged.
        """
        data = self._read(policy_id)
        if data is None:
            raise KeyError(f"Policy not found: {policy_id}")

        versions = data["versions"]
        return [EffectivePolicy.from_dict(v) for v in versions]

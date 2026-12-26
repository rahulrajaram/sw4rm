"""Worktree binding data structures and policy interfaces.

This module provides the core data structures and interfaces for worktree
binding management. It does NOT include policy implementations - those
should be provided by specialized implementations as needed.

Includes TTL enforcement for BOUND_NON_HOME state per spec section 16.
When an agent is bound to a non-home worktree via approve_switch(),
a timer automatically reverts the binding to the home worktree after
the TTL expires.
"""

from __future__ import annotations

import json
import logging
import threading
import time as _time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, Optional, Any, Protocol, Callable
from enum import Enum

from sw4rm._files import replace_file

logger = logging.getLogger(__name__)


class BindingAction(Enum):
    """Actions that can be taken on worktree bindings."""
    BIND = "bind"
    UNBIND = "unbind"
    SWITCH = "switch"


@dataclass
class WorktreeBinding:
    """Represents a binding to a specific worktree."""
    repo_id: str
    worktree_id: str
    bound_at: int  # timestamp when binding was created
    metadata: Optional[Dict[str, Any]] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> WorktreeBinding:
        """Create from dictionary."""
        return cls(**data)


class WorktreePolicyHook(Protocol):
    """Protocol interface for worktree policy hooks.
    
    Implementations can provide custom policy logic by implementing
    this protocol. All methods are optional - provide only the hooks
    you need for your specific policy requirements.
    """

    def before_bind(self, repo_id: str, worktree_id: str, current_binding: Optional[WorktreeBinding]) -> bool:
        """Called before binding to a worktree.
        
        Args:
            repo_id: Repository identifier
            worktree_id: Worktree identifier
            current_binding: Current binding if any
            
        Returns:
            True to allow binding, False to reject
        """
        ...

    def after_bind(self, binding: WorktreeBinding) -> None:
        """Called after successful binding.
        
        Args:
            binding: The newly created binding
        """
        ...

    def before_unbind(self, binding: WorktreeBinding) -> bool:
        """Called before unbinding.
        
        Args:
            binding: The binding being removed
            
        Returns:
            True to allow unbinding, False to reject
        """
        ...

    def after_unbind(self, former_binding: WorktreeBinding) -> None:
        """Called after successful unbinding.
        
        Args:
            former_binding: The binding that was removed
        """
        ...

    def on_bind_error(self, repo_id: str, worktree_id: str, error: Exception) -> None:
        """Called when binding fails.

        Args:
            repo_id: Repository identifier that failed to bind
            worktree_id: Worktree identifier that failed to bind
            error: The exception that occurred
        """
        ...


class DefaultWorktreePolicy:
    """Default no-op policy that allows all operations."""

    def before_bind(self, repo_id: str, worktree_id: str, current_binding: Optional[WorktreeBinding]) -> bool:
        """Allow all bindings."""
        return True

    def after_bind(self, binding: WorktreeBinding) -> None:
        """No-op after bind."""
        pass

    def before_unbind(self, binding: WorktreeBinding) -> bool:
        """Allow all unbindings."""
        return True

    def after_unbind(self, former_binding: WorktreeBinding) -> None:
        """No-op after unbind."""
        pass

    def on_bind_error(self, repo_id: str, worktree_id: str, error: Exception) -> None:
        """No-op on error."""
        pass


class WorktreePersistence:
    """JSON file-based persistence for worktree bindings."""

    def __init__(self, file_path: str = "sw4rm_worktree.json"):
        self.file_path = Path(file_path)

    def save_binding(self, binding: Optional[WorktreeBinding]) -> None:
        """Save current binding to file."""
        data = {
            "binding": binding.to_dict() if binding else None,
            "version": "1.0"
        }
        
        replace_file(self.file_path, json.dumps(data, indent=2))

    def load_binding(self) -> Optional[WorktreeBinding]:
        """Load binding from file.

        Raises ValueError if the file is damaged. Treating it as empty would
        erase it on the next save.
        """
        try:
            content = self.file_path.read_bytes()
        except FileNotFoundError:
            return None

        try:
            data = json.loads(content)
            if data.get("version", "1.0") != "1.0":
                raise ValueError(f"unknown version {data['version']!r}")
            binding = data["binding"]
            if binding is None:
                return None
            loaded = WorktreeBinding.from_dict(binding)
            if not isinstance(loaded.metadata, dict):
                raise ValueError("metadata is not an object")
            return loaded
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"Worktree file is damaged: {self.file_path}: {exc!r}") from exc

    def clear(self) -> None:
        """Remove the persistence file."""
        if self.file_path.exists():
            self.file_path.unlink()


class PersistentWorktreeState:
    """Worktree state with persistent storage, policy hooks, and TTL enforcement.

    Supports the full spec section 16 worktree state machine including:
    - UNBOUND -> BOUND_HOME (via bind)
    - BOUND_HOME -> SWITCH_PENDING (via request_switch)
    - SWITCH_PENDING -> BOUND_NON_HOME (via approve_switch, with TTL)
    - SWITCH_PENDING -> BOUND_HOME (via reject_switch)
    - BOUND_NON_HOME -> BOUND_HOME (via revert_to_home or TTL expiry)
    - Any -> UNBOUND (via unbind)

    When approve_switch is called with a TTL, a background timer automatically
    reverts the agent to its home worktree when the TTL expires, matching the
    JS SDK behavior.

    Only the home binding is stored. After a restart the agent is back at home,
    so a restart never extends a switch.
    """

    def __init__(
        self,
        *,
        persistence: Optional[WorktreePersistence] = None,
        policy: Optional[WorktreePolicyHook] = None
    ):
        self._persistence = persistence or WorktreePersistence()
        self._policy = policy or DefaultWorktreePolicy()
        self._binding: Optional[WorktreeBinding] = None

        # TTL enforcement for BOUND_NON_HOME (spec section 16)
        self._home_binding: Optional[WorktreeBinding] = None
        self._switch_ttl_ms: Optional[int] = None
        self._switch_timer: Optional[threading.Timer] = None
        self._state: str = "UNBOUND"

        # Load existing binding on initialization
        self._load_from_persistence()

    def _load_from_persistence(self) -> None:
        """Load the home binding. Raises ValueError if the file is damaged."""
        self._binding = self._persistence.load_binding()
        if self._binding:
            self._home_binding = self._copy(self._binding)
            self._set_state("BOUND_HOME")

    @staticmethod
    def _copy(binding: WorktreeBinding) -> WorktreeBinding:
        return WorktreeBinding(
            repo_id=binding.repo_id,
            worktree_id=binding.worktree_id,
            bound_at=binding.bound_at,
            metadata=dict(binding.metadata or {}),
        )

    def _set_state(self, state: str) -> None:
        logger.info("[Worktree] %s -> %s (%s)", self._state, state, self._binding)
        self._state = state

    def bind(self, repo_id: str, worktree_id: str, metadata: Optional[Dict[str, Any]] = None) -> bool:
        """Bind to a worktree with policy validation (UNBOUND -> BOUND_HOME).

        Args:
            repo_id: Repository identifier to bind to.
            worktree_id: Worktree identifier to bind to (becomes home worktree).
            metadata: Optional metadata to attach to the binding.

        Returns:
            True if binding succeeded. False if the policy rejected it or it
            failed, for example because it could not be saved. A failure also
            goes to the policy's on_bind_error.
        """
        try:
            # Call before_bind hook
            if not self._policy.before_bind(repo_id, worktree_id, self._binding):
                return False

            # Create new binding
            new_binding = WorktreeBinding(
                repo_id=repo_id,
                worktree_id=worktree_id,
                bound_at=int(_time.time()),
                metadata=metadata or {}
            )

            self._persistence.save_binding(new_binding)
            self._clear_switch_timer()
            self._switch_ttl_ms = None
            self._binding = new_binding
            self._home_binding = self._copy(new_binding)
            self._set_state("BOUND_HOME")

            # Call after_bind hook
            self._policy.after_bind(new_binding)

            return True

        except Exception as e:
            logger.warning("[Worktree] Failed to bind to %s/%s: %s", repo_id, worktree_id, e)
            self.revert_to_home()  # The time limit of a switch no longer applies below.
            self._set_state("BIND_FAILED")
            self._policy.on_bind_error(repo_id, worktree_id, e)
            return False

    def unbind(self) -> bool:
        """Unbind from current worktree with policy validation (Any -> UNBOUND).

        Returns False if the policy refuses or the change could not be saved.
        """
        if not self._binding:
            self._set_state("UNBOUND")
            return True

        try:
            # Call before_unbind hook
            if not self._policy.before_unbind(self._binding):
                return False

            former_binding = self._binding  # a switch can expire during the save
            self._persistence.save_binding(None)
            self._clear_switch_timer()
            self._binding = None
            self._home_binding = None
            self._set_state("UNBOUND")
            self._switch_ttl_ms = None

            # Call after_unbind hook
            self._policy.after_unbind(former_binding)

            return True

        except Exception as e:
            logger.warning("[Worktree] Failed to unbind: %s", e)
            return False

    def switch(self, repo_id: str, worktree_id: str, metadata: Optional[Dict[str, Any]] = None) -> bool:
        """Switch to a different worktree (unbind then bind)."""
        # Unbind first if bound
        if self._binding and not self.unbind():
            return False

        # Then bind to new worktree
        return self.bind(repo_id, worktree_id, metadata)

    def request_switch(self, target_repo_id: str, target_worktree_id: str) -> bool:
        """Request switch to a non-home worktree (BOUND_HOME -> SWITCH_PENDING).

        Requires approval via approve_switch() or rejection via reject_switch()
        before taking effect.

        Args:
            target_repo_id: Repository identifier to switch to.
            target_worktree_id: Worktree identifier to switch to.

        Returns:
            True if the request was accepted, False otherwise.
        """
        if self._state != "BOUND_HOME":
            return False
        self._pending_repo_id = target_repo_id
        self._pending_worktree_id = target_worktree_id
        self._set_state("SWITCH_PENDING")
        return True

    def approve_switch(self, ttl_ms: int = 300_000) -> bool:
        """Approve a pending switch (SWITCH_PENDING -> BOUND_NON_HOME).

        Sets up a TTL timer that automatically reverts the agent to its home
        worktree when the TTL expires, matching the JS SDK behavior per
        spec section 16.

        Args:
            ttl_ms: Time-to-live in milliseconds before auto-reverting to
                    BOUND_HOME. Defaults to 300000 (5 minutes).

        Returns:
            True if the approval succeeded, False if not in SWITCH_PENDING state.
        """
        if self._state != "SWITCH_PENDING":
            return False

        # Bind to the pending target
        pending_repo = getattr(self, "_pending_repo_id", "")
        pending_wt = getattr(self, "_pending_worktree_id", "")
        self._binding = WorktreeBinding(
            repo_id=pending_repo,
            worktree_id=pending_wt,
            bound_at=int(_time.time()),
        )
        self._set_state("BOUND_NON_HOME")
        self._switch_ttl_ms = ttl_ms

        # Set up TTL auto-revert timer
        self._clear_switch_timer()
        if ttl_ms > 0:
            self._switch_timer = threading.Timer(
                ttl_ms / 1000.0,
                self.revert_to_home,
            )
            self._switch_timer.daemon = True
            self._switch_timer.start()

        return True

    def reject_switch(self) -> bool:
        """Reject a pending switch (SWITCH_PENDING -> BOUND_HOME).

        Returns the agent to its home worktree binding.

        Returns:
            True if the rejection succeeded, False if not in SWITCH_PENDING state.
        """
        if self._state != "SWITCH_PENDING":
            return False

        # Restore home binding
        if self._home_binding:
            self._binding = self._home_binding
        self._set_state("BOUND_HOME")
        return True

    def revert_to_home(self) -> None:
        """Revert from non-home to home worktree (BOUND_NON_HOME -> BOUND_HOME).

        Called automatically when TTL expires, or can be invoked manually.
        """
        self._clear_switch_timer()
        if self._state == "BOUND_NON_HOME" and self._home_binding:
            self._binding = self._home_binding
            self._set_state("BOUND_HOME")
            self._switch_ttl_ms = None

    def _clear_switch_timer(self) -> None:
        """Cancel any pending TTL auto-revert timer."""
        if self._switch_timer is not None:
            self._switch_timer.cancel()
            self._switch_timer = None

    @property
    def state(self) -> str:
        """Get the current worktree state machine state.

        Returns:
            One of: UNBOUND, BOUND_HOME, SWITCH_PENDING, BOUND_NON_HOME, BIND_FAILED.
        """
        return self._state

    def current(self) -> Optional[WorktreeBinding]:
        """Get current binding."""
        return self._binding

    def is_bound(self) -> bool:
        """Check if currently bound to a worktree."""
        return self._binding is not None

    def status(self) -> Dict[str, Any]:
        """Get detailed status information."""
        if not self._binding:
            return {"bound": False, "state": self._state}

        result: Dict[str, Any] = {
            "bound": True,
            "state": self._state,
            "repo_id": self._binding.repo_id,
            "worktree_id": self._binding.worktree_id,
            "bound_at": self._binding.bound_at,
            "metadata": self._binding.metadata,
        }
        if self._home_binding:
            result["home_repo_id"] = self._home_binding.repo_id
            result["home_worktree_id"] = self._home_binding.worktree_id
        if self._switch_ttl_ms is not None:
            result["switch_ttl_ms"] = self._switch_ttl_ms
        return result

    def clear(self) -> None:
        """Clear binding and persistent storage."""
        self._clear_switch_timer()
        self._binding = None
        self._home_binding = None
        self._set_state("UNBOUND")
        self._switch_ttl_ms = None
        self._persistence.clear()

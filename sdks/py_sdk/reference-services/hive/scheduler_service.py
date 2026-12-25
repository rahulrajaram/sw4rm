#!/usr/bin/env python3

"""
Minimal, stateless Scheduler Service for the Python reference stack.

- Binds a gRPC server on 0.0.0.0:50053 for liveness/health (no API used here).
- Registers as agent_id "scheduler" with Registry and opens a Router stream.
- On receiving a seed message (MessageType.DATA, content_type
  "application/vnd.sw4rm.scheduler.seed+json;v=1"), invokes `claude -p "<prompt>"
  --output-format stream-json --verbose`, parses the result into a minimal plan
  shape {"frontend": str|obj, "backend": str|obj}, normalizes to prompts and
  dispatches CONTROL generate commands to agents.
- On receiving a CONTROL run trigger addressed to the scheduler
  (content_type "application/vnd.sw4rm.scheduler.command+json;v=1", stage="run"),
  it does not read or persist any plan. Instead, it accepts inline
  {params: {plan: {...}}} or {params: {commands: {...}}} to compute run commands
  and fans them out to agents. If absent, it falls back to safe defaults.
"""

import json
import os
import signal
import subprocess
import tempfile
from concurrent import futures
from dataclasses import dataclass, field
from typing import Any, Optional
import traceback
import time
import threading

import grpc
import shutil
import logging

try:
    from sw4rm.protos import common_pb2, scheduler_pb2, scheduler_pb2_grpc
except Exception:
    # Fallback numeric constants if stubs not available
    class _C:
        CONTROL = 1
        DATA = 2
        NOTIFICATION = 4

    class common_pb2:
        MessageType = type("MessageType", (), {"CONTROL": _C.CONTROL, "DATA": _C.DATA, "NOTIFICATION": _C.NOTIFICATION})

    scheduler_pb2 = None
    scheduler_pb2_grpc = None
from pathlib import Path
from collections import Counter

from state_store import SchedulerStateStore
from reference_auth_middleware import build_auth_interceptors
from reference_logging import configure_reference_service_logging, request_logging_context
from health_service import add_reference_health_service
from reference_config import (
    ReferenceServiceConfig,
    ReferenceServiceConfigWatcher,
    load_reference_service_config,
    start_reference_service_config_watcher,
)
from graceful_shutdown import (
    ReferenceServiceShutdownCoordinator,
)

_DEFAULT_DB_DIR = os.getenv(
    "REFERENCE_SERVICE_DB_DIR",
    str(Path.cwd() / ".reference_services_state"),
)
_CONFIG_WATCHER: Optional[ReferenceServiceConfigWatcher] = None

from sw4rm.clients.registry import RegistryClient
from sw4rm.clients.router import RouterClient
from sw4rm.envelope import build_envelope

# Track whether we've established a session in this process
_SESSION_READY: bool = False

# How long `claude` may take to exit after it has given its answer
_CLAUDE_EXIT_TIMEOUT_SECONDS = 5.0

_REPORT_CONTENT_TYPE = "application/vnd.sw4rm.agent.report+json;v=1"
_COMMAND_CONTENT_TYPE = "application/vnd.sw4rm.scheduler.command+json;v=1"
_SEED_CONTENT_TYPE = "application/vnd.sw4rm.scheduler.seed+json;v=1"


def _default_db_path(env_var: str, filename: str) -> str:
    explicit = os.getenv(env_var)
    if explicit:
        return explicit
    return str(Path(_DEFAULT_DB_DIR) / filename)


def _active_config() -> "ReferenceServiceConfig":
    if _CONFIG_WATCHER is not None:
        return _CONFIG_WATCHER.config
    return load_reference_service_config("scheduler")


def _log(msg: str) -> None:
    logging.info(msg)

def _log_success(msg: str) -> None:
    logging.info(msg)

def _log_error(msg: str) -> None:
    logging.error(msg)


def _router_channel() -> grpc.Channel:
    cfg = _active_config()
    host = cfg.router_host or os.getenv("ROUTER_HOST", "localhost")
    port = int(cfg.router_port or int(os.getenv("ROUTER_PORT", "50051")))
    return grpc.insecure_channel(f"{host}:{port}")


def _registry_channel() -> grpc.Channel:
    cfg = _active_config()
    host = cfg.registry_host or os.getenv("REGISTRY_HOST", "localhost")
    port = int(cfg.registry_port or int(os.getenv("REGISTRY_PORT", "50052")))
    return grpc.insecure_channel(f"{host}:{port}")


def _transcript_path() -> Path:
    # Write transcript alongside the demo assets
    base = Path(__file__).parent / "client_server_llm"
    base.mkdir(parents=True, exist_ok=True)
    return base / "transcript.json"


# removed per-cleanup: avoid writing raw stream jsonl logs


def _normalize_agent_plan(role: str, plan: object) -> Optional[dict]:
    """Coerce planner output into normalized dict with prompt/run_cmd/expected_artifacts.

    Accepts legacy shape where `plan` is a string prompt.
    Fills defaults for run_cmd and expected_artifacts when missing.
    Returns None if no usable prompt is present.
    """
    defaults = {
        "backend": {
            "expected_artifacts": ["backend/server.py"],
            "run_cmd": "cd backend && python3 server.py",
        },
        "frontend": {
            "expected_artifacts": ["frontend/index.html", "frontend/index.js"],
            "run_cmd": "cd frontend && python3 -m http.server 5173",
        },
    }
    d = defaults.get(role, {})
    if isinstance(plan, str):
        prompt = plan.strip()
        if not prompt:
            return None
        return {
            "prompt": prompt,
            "expected_artifacts": d.get("expected_artifacts", []),
            "run_cmd": d.get("run_cmd", ""),
        }
    if isinstance(plan, dict):
        prompt = plan.get("prompt") or plan.get("instructions") or plan.get("text")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        out = dict(plan)
        out.setdefault("expected_artifacts", d.get("expected_artifacts", []))
        out.setdefault("run_cmd", d.get("run_cmd", ""))
        return out
    return None


# Shared footer for generate prompts (R45): both the legacy seed path and the
# CONTROL plan/prompt path append this verbatim when dispatching generate.
_GENERATE_FOOTER = (
    "\n\nRespond with JSON ONLY, no prose or fences. Schema: "
    '{"schema_version":1,"files":[{"path":string,"encoding":"base64","content_b64":string,"executable":boolean}]}. '
    "Paths are relative to your generated app root. Encode all file contents in base64. "
    "If you are the backend, implement CORS for browser access: add Access-Control-Allow-Origin: * and related headers on responses and handle OPTIONS preflight with 204."
)


def _plan_and_dispatch_generate(
    router: Any,
    agent_id: str,
    corr: Optional[str],
    result: dict,
    sessions: dict,
) -> bool:
    """Normalize a planner result and fan out generate commands to both agents.

    Shared by the legacy seed handler and the CONTROL plan/prompt handler
    (R45): both feed an LLM result through the same plan validation (both
    roles must yield a plan dict), ambient run-command capture, prompt footer,
    and generate dispatch.  Returns False when the result is not a usable
    plan so callers can continue without dispatching.
    """
    plan_front = _normalize_agent_plan("frontend", result.get("frontend"))
    plan_back = _normalize_agent_plan("backend", result.get("backend"))
    if not isinstance(plan_front, dict) or not isinstance(plan_back, dict):
        _log_error(
            "[scheduler] planner result missing required prompt(s) for "
            f"frontend/backend. Got keys: {list(result.keys())}"
        )
        try:
            _log(json.dumps(result)[:400])
        except Exception:
            pass
        return False

    sess = sessions.setdefault(corr, _new_session())
    sess["plan"] = {"frontend": plan_front, "backend": plan_back}

    # Optional run commands from the planner result.
    backend_cmd, frontend_cmd = _planner_run_commands(result) or ("", "")
    if backend_cmd and frontend_cmd:
        sess["run_cmds"] = {"backend": backend_cmd, "frontend": frontend_cmd}

    for role, plan in (("frontend", plan_front), ("backend", plan_back)):
        prompt = plan.get("prompt", "") + _GENERATE_FOOTER
        cmd = json.dumps({
            "schema_version": 1,
            "to": role,
            "stage": "generate",
            "params": {
                "prompt": prompt,
                "expected_artifacts": plan.get("expected_artifacts"),
            },
        }).encode("utf-8")
        _send(router, agent_id, common_pb2.MessageType.CONTROL, _COMMAND_CONTENT_TYPE, cmd, corr)
        _transcript_append({"event": "command", "corr": corr, "to": role, "stage": "generate"})
    _log("[scheduler] dispatched generate commands to frontend/backend agents")
    return True


def _transcript_append(event: dict) -> None:
    try:
        p = _transcript_path()
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
    except Exception:
        pass


def _start_heartbeats(registry: RegistryClient, agent_id: str) -> None:
    def _hb():
        while True:
            try:
                registry.heartbeat(agent_id=agent_id, state=0, health={"service": "scheduler"})
            except Exception:
                pass
            time.sleep(30)
    t = threading.Thread(target=_hb, daemon=True)
    t.start()


def _session_dir() -> Path:
    """Per-user cache directory for the scheduler session id.

    Kept outside the package tree (R35): the reference services should never
    write state into the checkout, and the directory is 0700 so other users
    cannot walk it.
    """
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    directory = Path(base) / "sw4rm"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def _session_file() -> Path:
    return _session_dir() / "scheduler_session_id"


def _read_session_id() -> Optional[str]:
    try:
        p = _session_file()
        if p.exists():
            return p.read_text(encoding="utf-8").strip() or None
    except Exception:
        pass
    return None


def _write_session_id(session_id: str) -> None:
    try:
        p = _session_file()
        # Exclusive creation (mkstemp = O_CREAT|O_EXCL) with 0600, then an
        # atomic rename: the session id cache cannot be redirected through a
        # pre-planted symlink and never exposes readable plaintext (R35).
        fd, tmp = tempfile.mkstemp(
            dir=str(p.parent), prefix=".scheduler_session_id.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(session_id)
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:
        pass


def _extract_first_json_object(text: str) -> Optional[dict]:
    """Best-effort extraction of the first balanced JSON object from text."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(text)):
        c = text[i]
        if c == "{" :
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i+1])
                except Exception:
                    return None
    return None


@dataclass
class _ClaudeStream:
    """What the scheduler has read so far from one `claude` stream-json run."""

    text: list[str] = field(default_factory=list)
    raw_sample: list[str] = field(default_factory=list)
    type_counts: Counter = field(default_factory=Counter)
    session_id: Optional[str] = None
    last_result_text: str = ""

    def feed(self, line: str) -> Optional[tuple[dict, str]]:
        """Read one line. Returns the final answer once a usable result arrives."""
        line = line.strip()
        if not line:
            return None
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(event, dict):
            return None
        kind = str(event.get("type"))
        self.type_counts[kind] += 1
        if len(self.raw_sample) < 20:
            self.raw_sample.append(line)
        if kind == "result":
            return self._result(event)
        self.text.extend(_event_text(kind, event))
        return None

    def _result(self, event: dict) -> Optional[tuple[dict, str]]:
        if isinstance(event.get("session_id"), str):
            self.session_id = event["session_id"]
        result = event.get("result")
        if isinstance(result, dict):
            return result, json.dumps(result)
        if not isinstance(result, str):
            return None
        text = _strip_code_fence(result)
        self.last_result_text = text
        try:
            parsed = json.loads(text)
        except Exception:
            embedded = _extract_first_json_object(text)
            if isinstance(embedded, dict):
                return embedded, text
            return {"text": result}, result
        return (parsed, text) if isinstance(parsed, dict) else None


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = "\n".join(text.splitlines()[1:])
        if text.rstrip().endswith("```"):
            text = "\n".join(text.splitlines()[:-1])
    return text


def _event_text(kind: str, event: dict) -> list[str]:
    """Text carried by one stream event, in any of the shapes the CLI emits."""
    if kind == "message_delta":
        delta = event.get("delta")
        found = [delta.get("partial_json")] if isinstance(delta, dict) else []
        return [text for text in found if isinstance(text, str)]

    found = []
    block_key, block_type = _TEXT_BLOCKS.get(kind, ("", ""))
    block = event.get(block_key)
    if isinstance(block, dict) and block.get("type") == block_type:
        found.append(block.get("text", ""))
    # e.g., {"message": {"content": [{"type":"text","text":"..."}]}}
    message = event.get("message") or event.get("response")
    content = message.get("content") if isinstance(message, dict) else None
    for item in content if isinstance(content, list) else []:
        if isinstance(item, dict) and item.get("type") in ("text", "output_text"):
            found.append(item.get("text") or item.get("output_text"))
    return [text for text in found if isinstance(text, str)]


_TEXT_BLOCKS = {
    "content_block_delta": ("delta", "text_delta"),
    "content_block_start": ("content_block", "text"),
}


def _claude_command(prompt: str) -> list[str]:
    cli_path = shutil.which("claude") or "claude"
    cmd = [cli_path, "-p", prompt, "--output-format", "stream-json", "--verbose"]
    # Only pass a session id after the first successful call in this process
    sid = _read_session_id()
    passing_sid = bool(sid and _SESSION_READY)
    if passing_sid:
        cmd += ["--session-id", sid]
    _log(f"LLM invoke: cli={cli_path} pass_sid={passing_sid} sid={sid or '-'}")
    return cmd


def _reap(proc: subprocess.Popen) -> None:
    """Collect a child whose answer we already have, so it never stays a zombie."""
    proc.stdout.close()
    try:
        proc.wait(timeout=_CLAUDE_EXIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_claude_stream_json(prompt: str) -> tuple[Optional[dict], str]:
    """Run `claude` CLI and reconstruct text from stream-json events.

    We expect the CLI to emit JSONL events. A `result` event is the answer.
    Without one, we join the streamed text and parse that as JSON.
    """
    _log(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} claude prompt (first 400):\n{prompt[:400]}")
    try:
        proc = subprocess.Popen(
            _claude_command(prompt),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        _log_error("claude CLI not found on PATH. Please install and authenticate it.")
        return None, ""

    assert proc.stdout is not None
    stream = _ClaudeStream()
    for line in proc.stdout:
        answer = stream.feed(line)
        if answer is not None:
            _reap(proc)
            return answer
    # Wait only after the pipe is drained: waiting earlier can deadlock once
    # the pipe buffer fills (R30).
    proc.wait()
    return _answer_from_streamed_text(prompt, stream)


def _answer_from_streamed_text(
    prompt: str, stream: _ClaudeStream
) -> tuple[Optional[dict], str]:
    global _SESSION_READY
    full_text = "".join(stream.text).strip()
    summary = {
        "event": "llm_stream_summary",
        "agent": "scheduler",
        "ts": time.strftime('%Y-%m-%dT%H:%M:%S'),
        "saw_result": stream.type_counts["result"] > 0,
        "type_counts": dict(stream.type_counts),
        "full_text_len": len(full_text),
    }
    if not full_text:
        if stream.raw_sample:
            _log("No reconstructed text; raw stream sample:")
            for line in stream.raw_sample:
                _log(line)
        _transcript_append(summary)
        return None, ""

    if "Invalid API key" in full_text:
        _log("Claude CLI reports Invalid API key. Run `claude login` or fix auth.")
    try:
        parsed = json.loads(full_text)
        if isinstance(parsed, dict):
            return parsed, full_text
    except Exception:
        _log("JSON parse failed on reconstructed text; trying fallback extraction…")
        traceback.print_exc()
    obj = _extract_first_json_object(full_text)
    if obj is None:
        _log("Fallback JSON object extraction failed. Text excerpt (first 400 chars):")
        _log(full_text[:400])
    _transcript_append({**summary, "full_text_excerpt": full_text[:400]})

    if stream.session_id:
        _write_session_id(stream.session_id)
        _SESSION_READY = True
    session_id = stream.session_id or _read_session_id() or ""
    excerpt = (stream.last_result_text or full_text)[:400]
    _log(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} claude session={session_id or '-'}, result_excerpt (first 400):\n{excerpt}")
    _transcript_append({
        "event": "llm_call",
        "agent": "scheduler",
        "ts": time.strftime('%Y-%m-%dT%H:%M:%S'),
        "session_id": session_id,
        "prompt_excerpt": prompt[:800],
        "result_excerpt": excerpt,
    })
    return obj, full_text


def _send(router: RouterClient, producer_id: str, message_type: int, content_type: str, payload: bytes, corr: Optional[str] = None):
    env = build_envelope(
        producer_id=producer_id,
        message_type=message_type,
        content_type=content_type,
        payload=payload,
        correlation_id=corr,
    )
    return router.send_message(env)


def _looks_like_port_in_use(logs: str) -> bool:
    if not isinstance(logs, str):
        return False
    s = logs.lower()
    patterns = [
        "address already in use",
        "eaddrinuse",
        "errno 98",
        "[errno 98]",
        "oserror",
    ]
    return any(pat in s for pat in patterns)


# Scheduler does not choose ports; backend self-selects and reports.


# =============================================================================
# gRPC SCHEDULER SERVICE IMPLEMENTATION
# =============================================================================

class SchedulerServiceImpl:
    """Implementation of SchedulerService gRPC RPCs.

    Provides task scheduling, preemption, and activity buffer management.
    """

    def __init__(
        self,
        db_path: Optional[str] = None,
        shutdown_manager: Optional[ReferenceServiceShutdownCoordinator] = None,
        config_watcher: Optional[ReferenceServiceConfigWatcher] = None,
    ):
        self._config_watcher = config_watcher
        base_config = (
            config_watcher.config
            if config_watcher is not None
            else load_reference_service_config("scheduler")
        )
        self.db_path = db_path or base_config.scheduler_db_path
        self.state = SchedulerStateStore(self.db_path)
        self.tasks: dict[str, dict] = {}
        self.activity: dict[str, list] = {}
        self._shutdown_manager = (
            shutdown_manager
            or ReferenceServiceShutdownCoordinator(
                "scheduler-service",
                grace_period_seconds=base_config.shutdown_grace_seconds,
            )
        )
        self._restore_state()
        self.lock = threading.RLock()
        logging.info("Scheduler service initialized")

    def _restore_state(self) -> None:
        tasks, activity = self.state.load_state()
        self.tasks = tasks

        self.activity = {}
        for agent_id, entries in activity.items():
            self.activity[agent_id] = [
                self._activity_from_record(record) for record in entries
            ]

    @staticmethod
    def _activity_from_record(record: dict) -> "scheduler_pb2.ActivityEntry":
        return scheduler_pb2.ActivityEntry(
            task_id=record.get("task_id", ""),
            repo_id=record.get("repo_id", ""),
            worktree_id=record.get("worktree_id", ""),
            branch=record.get("branch", ""),
            description=record.get("description", ""),
            timestamp=record.get("timestamp", ""),
        )

    def SubmitTask(self, request, context):
        """Submit a task for scheduling."""
        if self._shutdown_manager.is_draining:
            return scheduler_pb2.SubmitTaskResponse(
                accepted=False,
                reason="Scheduler service is shutting down",
            )

        with self._shutdown_manager.track_request("SubmitTask"):
            with self.lock:
                task_id = request.task_id or f"task-{len(self.tasks)}"
                task_record = {
                    "agent_id": request.agent_id,
                    "task_id": task_id,
                    "priority": request.priority,
                    "scope": request.scope,
                    "content_type": request.content_type,
                    "params": request.params,
                    "status": "pending",
                    "submitted_at": time.time(),
                }
                self.tasks[task_id] = task_record
                self.state.save_task(task_id, task_record)

                # Record activity
                if request.agent_id not in self.activity:
                    self.activity[request.agent_id] = []
                activity_entry = scheduler_pb2.ActivityEntry(
                    task_id=task_id,
                    description=f"Task submitted: {request.scope or 'default'}",
                    timestamp=time.strftime('%Y-%m-%dT%H:%M:%SZ'),
                )
                self.activity[request.agent_id].append(activity_entry)
                self.state.append_activity(request.agent_id, {
                    "task_id": task_id,
                    "repo_id": "",
                    "worktree_id": "",
                    "branch": "",
                    "description": activity_entry.description,
                    "timestamp": activity_entry.timestamp,
                })

                logging.info(f"Task {task_id} submitted for agent {request.agent_id}")
                return scheduler_pb2.SubmitTaskResponse(
                    accepted=True,
                    reason=f"Task {task_id} accepted",
                )

    def RequestPreemption(self, request, context):
        """Request preemption of a running task."""
        if self._shutdown_manager.is_draining:
            return scheduler_pb2.PreemptResponse(enqueued=False)

        with self._shutdown_manager.track_request("RequestPreemption"):
            with self.lock:
                task_id = request.task_id
                if task_id in self.tasks:
                    self.tasks[task_id]["status"] = "preempted"
                    self.tasks[task_id]["preempt_reason"] = request.reason
                    self.state.update_task_status(task_id, "preempted", request.reason)
                    logging.info(f"Task {task_id} marked for preemption: {request.reason}")
                    return scheduler_pb2.PreemptResponse(enqueued=True)
                else:
                    logging.warning(f"Preemption requested for unknown task: {task_id}")
                    return scheduler_pb2.PreemptResponse(enqueued=False)

    def ShutdownAgent(self, request, context):
        """Request graceful shutdown of an agent."""
        if self._shutdown_manager.is_draining:
            return scheduler_pb2.ShutdownAgentResponse(ok=False)

        with self._shutdown_manager.track_request("ShutdownAgent"):
            agent_id = request.agent_id
            grace_seconds = request.grace_period.seconds if request.grace_period else 30
            logging.info(f"Shutdown requested for agent {agent_id} (grace: {grace_seconds}s)")

            # In a real implementation, this would signal the agent
            # For now, just acknowledge the request
            return scheduler_pb2.ShutdownAgentResponse(ok=True)


    def PollActivityBuffer(self, request, context):
        """Poll activity buffer for an agent."""
        if self._shutdown_manager.is_draining:
            return scheduler_pb2.PollActivityBufferResponse(entries=[])
        with self._shutdown_manager.track_request("PollActivityBuffer"):
            with self.lock:
                entries = self.activity.get(request.agent_id, [])
                logging.debug(f"Polled {len(entries)} entries for agent {request.agent_id}")
                return scheduler_pb2.PollActivityBufferResponse(entries=entries)

    def PurgeActivity(self, request, context):
        """Purge activity entries for an agent."""
        if self._shutdown_manager.is_draining:
            return scheduler_pb2.PurgeActivityResponse(purged=0)

        with self._shutdown_manager.track_request("PurgeActivity"):
            with self.lock:
                agent_id = request.agent_id
                task_ids = set(request.task_ids)

                if agent_id not in self.activity:
                    return scheduler_pb2.PurgeActivityResponse(purged=0)

                purged = self.state.clear_activity(agent_id, task_ids)
                if task_ids:
                    self.activity[agent_id] = [
                        e for e in self.activity[agent_id]
                        if e.task_id not in task_ids
                    ]
                else:
                    self.activity[agent_id] = []
                logging.info(f"Purged {purged} entries for agent {agent_id}")
                return scheduler_pb2.PurgeActivityResponse(purged=purged)


def _new_session() -> dict:
    return {
        "generate_ok": {"frontend": False, "backend": False},
        "run_ok": {"frontend": False, "backend": False},
        "done": False,
    }


def _planner_run_commands(result: dict) -> Optional[tuple[str, str]]:
    """The (backend, frontend) run commands in an LLM result; empty when absent.

    Returns None when the result has no commands object at all.
    """
    commands = result.get("commands") or result.get("run_commands") or result.get("run_cmds")
    if not isinstance(commands, dict):
        return None
    backend, frontend = (
        str((commands.get(role) or {}).get("run_cmd") or "") for role in ("backend", "frontend")
    )
    return backend, frontend


def _decode_json(payload: bytes, fallback: Any) -> Any:
    try:
        return json.loads(payload.decode("utf-8", errors="replace"))
    except Exception:
        return fallback


def _run_prompt(params: object) -> str:
    """Ask the LLM for run commands, passing on any suggestions from the caller."""
    lines = [
        "You are the Scheduler. Output run commands for two agents.",
        "Respond JSON ONLY, no prose/fences, as {\"commands\":{",
        "  \"backend\":{\"run_cmd\":string},",
        "  \"frontend\":{\"run_cmd\":string}}}",
        "Constraints: backend must run on port 8000; frontend serves static files on 5173.",
        "Execution cwd is ./generated_app. Use 'cd backend' and 'cd frontend' (do NOT include generated_app in paths).",
    ]
    if not isinstance(params, dict):
        return "\n".join(lines)
    suggested = params.get("commands")
    if isinstance(suggested, dict):
        try:
            commands = {
                role: {"run_cmd": (suggested.get(role) or {}).get("run_cmd")}
                for role in ("backend", "frontend")
            }
            if any(command["run_cmd"] for command in commands.values()):
                encoded = json.dumps(commands)
                lines += ["Suggested commands (may confirm or adjust):", encoded]
        except Exception:
            pass
    freeform = params.get("prompt")
    if isinstance(freeform, str) and freeform.strip():
        lines += ["User guidance:", freeform.strip()]
    return "\n".join(lines)


class SchedulerStreamHandler:
    """Drives the demo from the messages the Router delivers to the scheduler."""

    def __init__(self, router: RouterClient, agent_id: str) -> None:
        self._router = router
        self._agent_id = agent_id
        # In-memory progress per correlation id; see _new_session().
        self.sessions: dict[str, dict] = {}

    def run(self) -> None:
        for item in self._router.stream_incoming(self._agent_id):
            # Returning means the message was used or deliberately ignored, so
            # it is acknowledged. An exception leaves it for redelivery.
            try:
                self.handle(item.msg)
                self._router.ack_delivery(self._agent_id, item.seq, item.msg.message_id)
            except Exception as e:
                _log_error(f"[scheduler] stream error: {e}")

    def handle(self, msg: "common_pb2.Envelope") -> None:
        payload = getattr(msg, "payload", b"") or b""
        corr = getattr(msg, "correlation_id", None)
        if corr:
            self.sessions.setdefault(corr, _new_session())
        with request_logging_context(
            request=msg,
            method_name="StreamIncoming",
            fallback_correlation_id=corr,
        ):
            content_type = getattr(msg, "content_type", "")
            if content_type == _REPORT_CONTENT_TYPE:
                self._on_report(getattr(msg, "producer_id", ""), payload, corr)
            elif content_type == _COMMAND_CONTENT_TYPE:
                self._on_command(payload, corr)
            elif content_type == _SEED_CONTENT_TYPE:
                self._on_seed(payload, corr)

    def _on_report(self, from_id: str, payload: bytes, corr: Optional[str]) -> None:
        report = _decode_json(
            payload, {"stage": "?", "status": "error", "logs": "<invalid json>"}
        )
        stage = report.get("stage")
        status = report.get("status")
        files = report.get("files")
        files_n = len(files) if isinstance(files, list) else None
        port = report.get("port")
        extra = ""
        if from_id == "backend" and stage == "run_probe" and isinstance(port, (int, float, str)):
            extra = f" port={port}"
        log = _log if status == "ok" else _log_error
        log(f"report from {from_id} corr={corr} stage={stage} status={status} files={files_n}{extra}")
        _transcript_append({
            "event": "report",
            "from": from_id,
            "corr": corr,
            "stage": stage,
            "status": status,
            "files": files_n,
        })
        session = self.sessions.get(corr)
        if session is not None and not session["done"] and from_id in ("frontend", "backend"):
            self._advance(session, from_id, stage, status == "ok", corr)

    def _advance(self, session: dict, role: str, stage: object, ok: bool, corr: Optional[str]) -> None:
        """Record one agent's progress and start the next stage once both are ready."""
        if stage == "generate":
            session["generate_ok"][role] = ok
            commands = session.get("run_cmds")
            if all(session["generate_ok"].values()) and commands:
                self._dispatch_run(commands["backend"], commands["frontend"], corr)
                _log(f"dispatched run to frontend/backend corr={corr} (from LLM plan)")
        elif stage == "run":
            session["run_ok"][role] = ok
            if all(session["run_ok"].values()):
                session["done"] = True
                _transcript_append({"event": "success_run", "corr": corr})
                _log_success(f"completed session: both agents running (corr={corr})")

    def _on_command(self, payload: bytes, corr: Optional[str]) -> None:
        command = _decode_json(payload, {})
        if not isinstance(command, dict) or command.get("to") not in (None, "scheduler"):
            return
        params = command.get("params") or {}
        stage = command.get("stage")
        if stage == "run":
            self._run_via_llm(params, corr)
        elif stage in ("plan", "prompt"):
            seed = (params.get("seed") or params.get("prompt")) if isinstance(params, dict) else ""
            if not isinstance(seed, str) or not seed.strip():
                _log("scheduler CONTROL prompt missing seed/prompt text; ignoring")
                return
            _log(f"[scheduler] received prompt ({len(seed)} bytes)")
            self._plan_from_seed(seed, corr)

    def _on_seed(self, payload: bytes, corr: Optional[str]) -> None:
        # Expect JSON payload {"seed": string}; anything else is the seed itself.
        try:
            seed = json.loads(payload.decode("utf-8", errors="replace")).get("seed", "")
        except Exception:
            seed = payload.decode("utf-8", errors="replace")
        _log(f"[scheduler] received seed ({len(seed)} bytes)")
        self._plan_from_seed(seed, corr)

    def _plan_from_seed(self, seed: str, corr: Optional[str]) -> None:
        _transcript_append({"event": "seed", "len": len(seed)})
        result, full_text = run_claude_stream_json(seed)
        if not isinstance(result, dict):
            _log_error("[scheduler] invalid result from claude: not a dict. Excerpt of text:")
            if full_text:
                _log(full_text[:400])
            return
        _plan_and_dispatch_generate(self._router, self._agent_id, corr, result, self.sessions)

    def _run_via_llm(self, params: object, corr: Optional[str]) -> None:
        """Run commands always go through the LLM; the caller's input is guidance."""
        result, _ = run_claude_stream_json(_run_prompt(params))
        if not isinstance(result, dict):
            _log_error("run LLM did not return a JSON object; aborting run dispatch")
            return
        commands = _planner_run_commands(result)
        if commands is None:
            _log_error("run LLM response missing 'commands' object; aborting run dispatch")
            return
        backend, frontend = commands
        if not backend or not frontend:
            _log_error("run LLM response missing backend/frontend run_cmd; aborting run dispatch")
            return
        self._dispatch_run(backend, frontend, corr)
        _log_success("dispatched run (via LLM) to frontend/backend")
        _log(f"run cmds: backend='{backend}', frontend='{frontend}'")

    def _dispatch_run(self, backend: str, frontend: str, corr: Optional[str]) -> None:
        for role, cmd in (("backend", backend), ("frontend", frontend)):
            payload = json.dumps(
                {"schema_version": 1, "to": role, "stage": "run", "params": {"cmd": cmd}}
            ).encode("utf-8")
            _send(
                self._router,
                self._agent_id,
                common_pb2.MessageType.CONTROL,
                _COMMAND_CONTENT_TYPE,
                payload,
                corr,
            )


def main() -> int:
    # Bind gRPC server with scheduler service
    config_watcher = start_reference_service_config_watcher("scheduler")
    config = config_watcher.config
    global _CONFIG_WATCHER
    _CONFIG_WATCHER = config_watcher
    configure_reference_service_logging(
        service_name="scheduler-service",
        level=os.getenv("REFERENCE_LOG_LEVEL", "INFO"),
    )
    port = int(config.scheduler_port)
    scheduler_shutdown_manager = ReferenceServiceShutdownCoordinator(
        "scheduler-service",
        grace_period_seconds=config.shutdown_grace_seconds,
    )
    grpc_server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=4),
        interceptors=list(build_auth_interceptors(service_name="scheduler")),
    )

    # Register SchedulerService if protos available
    if scheduler_pb2_grpc is not None:
        scheduler_impl = SchedulerServiceImpl(
            db_path=config.scheduler_db_path,
            shutdown_manager=scheduler_shutdown_manager,
            config_watcher=config_watcher,
        )
        scheduler_pb2_grpc.add_SchedulerServiceServicer_to_server(
            scheduler_impl, grpc_server
        )
        logging.info(f"Scheduler gRPC service registered on port {port}")
    try:
        scheduler_service_name = scheduler_pb2.DESCRIPTOR.services_by_name[
            "SchedulerService"
        ].full_name
    except Exception:
        scheduler_service_name = "sw4rm.scheduler.SchedulerService"
    add_reference_health_service(grpc_server, service_names=(scheduler_service_name,))

    grpc_server.add_insecure_port(f"0.0.0.0:{port}")
    grpc_server.start()

    # Register and open Router stream
    router = RouterClient(_router_channel())
    registry = RegistryClient(_registry_channel())
    agent_id = "scheduler"

    try:
        registry.register({
            "agent_id": agent_id,
            "name": "Scheduler",
            "description": "LLM-driven scheduler demo",
            "capabilities": ["planning", "fanout"],
            "communication_class": 0,
        })
    except Exception:
        pass
    _start_heartbeats(registry, agent_id)

    handler = SchedulerStreamHandler(router, agent_id)
    threading.Thread(target=handler.run, daemon=True).start()

    def signal_handler(signum, frame):
        logging.info(f"Received signal {signum}, shutting down...")
        scheduler_shutdown_manager.stop_server(
            grpc_server,
            logger=logging.getLogger("scheduler.service"),
            pre_stop_hook=lambda: logging.info("Scheduler service entering graceful drain mode"),
        )

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        grpc_server.wait_for_termination()
    except KeyboardInterrupt:
        logging.info("Shutting down...")
        scheduler_shutdown_manager.stop_server(
            grpc_server,
            logger=logging.getLogger("scheduler.service"),
            pre_stop_hook=lambda: logging.info("Scheduler service entering graceful drain mode"),
        )
    finally:
        config_watcher.close()
        if _CONFIG_WATCHER is config_watcher:
            _CONFIG_WATCHER = None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

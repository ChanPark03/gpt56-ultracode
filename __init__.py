"""Hermes-native dynamic Ultracode workflow plugin."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import runtime as _runtime
else:  # direct test/import probe; Hermes loads the package branch above
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import runtime as _runtime

WorkflowError = _runtime.WorkflowError
adopt_assistant_completion = _runtime.adopt_assistant_completion
block_current_node = _runtime.block_current_node
complete_current_node = _runtime.complete_current_node
control_workflow = _runtime.control_workflow
create_workflow = _runtime.create_workflow
enforce_token_budget = _runtime.enforce_token_budget
health = _runtime.health
leaf_context = _runtime.leaf_context
lifecycle_observe = _runtime.lifecycle_observe
list_saved_workflows = _runtime.list_saved_workflows
list_workflows = _runtime.list_workflows
load_workflow = _runtime.load_workflow
pre_tool_call = _runtime.pre_tool_call
post_tool_call = _runtime.post_tool_call
preview_workflow = _runtime.preview_workflow
reconcile = _runtime.reconcile
reconcile_all = _runtime.reconcile_all
reconcile_all_boards = _runtime.reconcile_all_boards
record_api_usage = _runtime.record_api_usage
record_session_usage = _runtime.record_session_usage
save_workflow = _runtime.save_workflow
start_workflow = _runtime.start_workflow
status_workflow = _runtime.status_workflow
workflow_events = _runtime.workflow_events
wait_for_workflow = _runtime.wait_for_workflow
watch_handoff = _runtime.watch_handoff
TERMINAL_RETURN_PATH = _runtime.TERMINAL_RETURN_PATH


CONDITION_SCHEMA = {
    "type": "object",
    "properties": {
        "node": {"type": "string"},
        "field": {"type": "string"},
        "equals": {},
        "in": {"type": "array"},
        "exists": {"type": "boolean"},
    },
    "required": ["node", "field"],
    "additionalProperties": False,
}
WORKSPACE_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["scratch", "dir", "worktree"]},
        "path": {"type": "string"},
    },
    "required": ["kind"],
    "additionalProperties": False,
}
AGENT_PROPERTIES = {
    "profile": {"type": "string"},
    "mode": {"type": "string", "enum": ["read", "write", "review", "synthesize"]},
    "prompt": {"type": "string"},
    "skills": {"type": "array", "items": {"type": "string"}},
    "tools": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
    "workspace": WORKSPACE_SCHEMA,
    "max_runtime_seconds": {"type": "integer", "minimum": 1, "maximum": (1 << 63) - 1},
    "max_retries": {"type": "integer", "minimum": 0},
    "max_tokens": {"type": "integer", "minimum": 1},
    "max_context_chars": {"type": "integer", "minimum": 1},
    "outputs": {"type": "array", "items": {"type": "string"}, "minItems": 1, "uniqueItems": True},
    "goal_mode": {"type": "boolean"},
    "goal_max_turns": {"type": "integer", "minimum": 1},
    "approval": {"type": "string", "enum": ["none", "required"]},
    "risk": {"type": "string"},
    "approval_scope": {"type": "string"},
}


def _agent_spec(*, task: bool) -> dict[str, Any]:
    properties = dict(AGENT_PROPERTIES)
    required = ["profile", "mode", "prompt", "max_runtime_seconds", "outputs"]
    if task:
        properties.update(
            {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["task"]},
                "needs": {"type": "array", "items": {"type": "string"}},
                "when": CONDITION_SCHEMA,
            }
        )
        required += ["id", "kind"]
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


ITEMS_SCHEMA = {
    "type": "object",
    "properties": {"node": {"type": "string"}, "field": {"type": "string"}},
    "required": ["node", "field"],
    "additionalProperties": False,
}
LOOP_SPEC = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "kind": {"type": "string", "enum": ["loop"]},
        "needs": {"type": "array", "items": {"type": "string"}},
        "max_iterations": {"type": "integer", "minimum": 1},
        "progress_key": {"type": "string"},
        "progress_artifacts": {
            "type": "array",
            "items": {"type": "string"},
            "uniqueItems": True,
        },
        "until": {
            "type": "object",
            "properties": {"field": {"type": "string"}, "equals": {}},
            "required": ["field", "equals"],
            "additionalProperties": False,
        },
        "check": _agent_spec(task=False),
        "fix": _agent_spec(task=False),
        "when": CONDITION_SCHEMA,
    },
    "required": ["id", "kind", "max_iterations", "progress_key", "until", "check", "fix"],
    "additionalProperties": False,
}
MAP_SPEC = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "kind": {"type": "string", "enum": ["map"]},
        "needs": {"type": "array", "items": {"type": "string"}},
        "items": ITEMS_SCHEMA,
        "max_items": {"type": "integer", "minimum": 1},
        "failure_policy": {"type": "string", "enum": ["fail_fast", "continue"]},
        "task": _agent_spec(task=False),
        "when": CONDITION_SCHEMA,
    },
    "required": ["id", "kind", "needs", "items", "max_items", "task"],
    "additionalProperties": False,
}
PIPELINE_SPEC = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "kind": {"type": "string", "enum": ["pipeline"]},
        "needs": {"type": "array", "items": {"type": "string"}},
        "items": ITEMS_SCHEMA,
        "max_items": {"type": "integer", "minimum": 1},
        "failure_policy": {"type": "string", "enum": ["fail_fast", "continue"]},
        "stages": {"type": "array", "items": _agent_spec(task=False), "minItems": 1},
        "when": CONDITION_SCHEMA,
    },
    "required": ["id", "kind", "needs", "items", "max_items", "stages"],
    "additionalProperties": False,
}
WORKFLOW_SPEC_SCHEMA = {
    "type": "object",
    "properties": {
        "schema": {"type": "string", "enum": [_runtime.SCHEMA_VERSION]},
        "name": {"type": "string"},
        "request": {"type": "string"},
        "size_guideline": {
            "type": "string",
            "enum": ["unrestricted", "small", "medium", "large"],
        },
        "inputs": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": ["string", "integer", "number", "boolean", "array", "object"]},
                    "required": {"type": "boolean"},
                    "default": {},
                },
                "required": ["type"],
                "additionalProperties": False,
            },
        },
        "budget": {
            "type": "object",
            "properties": {
                "max_physical_nodes": {"type": "integer", "minimum": 1},
                "max_active": {"type": "integer", "minimum": 1},
                "max_elapsed_seconds": {"type": "integer", "minimum": 1},
            },
            "required": ["max_physical_nodes", "max_active", "max_elapsed_seconds"],
            "additionalProperties": False,
        },
        "return": {
            "type": "object",
            "properties": {
                "node": {"type": "string"},
                "field": {"type": "string"},
            },
            "required": ["node", "field"],
            "additionalProperties": False,
        },
        "nodes": {
            "type": "array",
            "items": {"oneOf": [_agent_spec(task=True), LOOP_SPEC, MAP_SPEC, PIPELINE_SPEC]},
            "minItems": 1,
        },
    },
    "required": ["schema", "name", "request", "budget", "nodes"],
    "additionalProperties": False,
}

WORKFLOW_SCHEMA = {
    "name": "ultracode_workflow",
    "description": "Create and control a finite profile-bound workflow on Hermes Kanban.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "preview", "save", "load", "list_saved", "start", "create",
                    "list", "events", "health", "status", "pause", "stop",
                    "resume", "restart", "cancel", "approve", "reconcile", "watch",
                ],
            },
            "spec": WORKFLOW_SPEC_SCHEMA,
            "workflow_id": {"type": "string"},
            "node_id": {"type": "string"},
            "task_id": {"type": "string"},
            "saved_name": {"type": "string"},
            "saved_scope": {"type": "string", "enum": ["project", "personal"]},
            "approval_token": {"type": "string"},
            "arguments": {},
            "approval_scope": {"type": "string"},
            "reason": {"type": "string"},
            "board": {"type": "string"},
            "path": {"type": "string", "enum": [TERMINAL_RETURN_PATH]},
            "after_event_id": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

NODE_SCHEMA = {
    "name": "ultracode_node",
    "description": "Complete or block the current Ultracode-managed physical node with a run fence.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["complete", "block"]},
            "verdict": {"type": "string"},
            "summary": {"type": "string"},
            "outputs": {"type": "object", "additionalProperties": True},
            "artifacts": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
            "kind": {
                "type": "string",
                "enum": ["dependency", "needs_input", "capability", "transient"],
            },
            "board": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def _required(args: dict[str, Any], key: str) -> Any:
    value = args.get(key)
    if value is None or value == "":
        raise WorkflowError(f"{key} is required")
    return value


def workflow_handler(args: dict[str, Any], **_: Any) -> str:
    from tools.registry import tool_error, tool_result

    try:
        action = args["action"]
        board = args.get("board")
        if action == "preview":
            spec = args.get("spec")
            if spec is None:
                spec = load_workflow(
                    _required(args, "saved_name"), scope=args.get("saved_scope")
                )["spec"]
            result = preview_workflow(
                spec,
                arguments=args["arguments"] if "arguments" in args else _runtime.ARGUMENTS_UNSET,
            )
        elif action == "save":
            result = save_workflow(
                _required(args, "saved_name"),
                _required(args, "spec"),
                scope=args.get("saved_scope") or "personal",
            )
        elif action == "load":
            result = load_workflow(
                _required(args, "saved_name"), scope=args.get("saved_scope")
            )
        elif action == "list_saved":
            result = list_saved_workflows(scope=args.get("saved_scope"))
        elif action in {"start", "create"}:
            result = start_workflow(
                args.get("spec"),
                saved_name=args.get("saved_name"),
                saved_scope=args.get("saved_scope"),
                approval_token=_required(args, "approval_token"),
                arguments=args["arguments"] if "arguments" in args else _runtime.ARGUMENTS_UNSET,
                board=board,
            )
        elif action == "list":
            result = list_workflows(board=board, limit=args.get("limit", 50))
        elif action == "events":
            result = workflow_events(
                _required(args, "workflow_id"),
                after_id=args.get("after_event_id", 0),
                limit=args.get("limit", 100),
                board=board,
            )
        elif action == "health":
            result = health(board=board)
        elif action == "status":
            result = status_workflow(_required(args, "workflow_id"), board=board)
            path = args.get("path")
            if path is not None:
                if path != TERMINAL_RETURN_PATH:
                    raise WorkflowError(f"unsupported status path: {path}")
                terminal_result = result.get("terminal_result")
                if not isinstance(terminal_result, dict) or "return_value" not in terminal_result:
                    raise WorkflowError("workflow terminal return value is unavailable")
                result = {
                    "workflow_id": result["workflow_id"],
                    "path": path,
                    "value": terminal_result["return_value"],
                }
        elif action == "watch":
            result = watch_handoff(_required(args, "workflow_id"), board=board)
        elif action == "reconcile":
            workflow_id = args.get("workflow_id")
            result = reconcile(workflow_id, board=board) if workflow_id else reconcile_all(board=board)
        else:
            result = control_workflow(
                _required(args, "workflow_id"),
                action,
                node_id=args.get("node_id"),
                task_id=args.get("task_id"),
                approval_scope=args.get("approval_scope"),
                reason=args.get("reason"),
                board=board,
            )
        return tool_result(result)
    except Exception as exc:  # plugin trust boundary: return errors to the model
        return tool_error(str(exc))


def node_handler(args: dict[str, Any], **context: Any) -> str:
    from tools.registry import tool_error, tool_result

    try:
        action = args["action"]
        board = args.get("board")
        if action == "complete":
            result = complete_current_node(
                {
                    "verdict": _required(args, "verdict"),
                    "summary": _required(args, "summary"),
                    "outputs": _required(args, "outputs"),
                    "artifacts": args.get("artifacts", []),
                },
                task_id=context.get("task_id"),
                board=board,
            )
        elif action == "block":
            result = block_current_node(
                {"reason": _required(args, "reason"), "kind": _required(args, "kind")},
                task_id=context.get("task_id"),
                board=board,
            )
        else:
            raise WorkflowError("node action must be complete or block")
        return tool_result(result)
    except Exception as exc:  # plugin trust boundary: return errors to the model
        return tool_error(str(exc))


def command_handler(raw: str = "") -> str:
    try:
        raw = (raw or "").strip()
        if not raw:
            return "Usage: /ultracode preview <json> | start <approval_token> <json> | status|pause|stop|resume|restart|cancel <workflow_id> | health|list"
        if raw.startswith("preview "):
            return workflow_handler({"action": "preview", "spec": json.loads(raw[8:].strip())})
        if raw.startswith("start ") or raw.startswith("create "):
            _, token, encoded = raw.split(" ", 2)
            return workflow_handler({"action": "start", "approval_token": token, "spec": json.loads(encoded)})
        parts = shlex.split(raw)
        action = parts[0]
        if action in {"health", "list", "list_saved"} and len(parts) == 1:
            return workflow_handler({"action": action})
        if action == "reconcile":
            return workflow_handler({"action": action, **({"workflow_id": parts[1]} if len(parts) > 1 else {})})
        if action == "approve" and len(parts) == 4:
            return workflow_handler(
                {
                    "action": action,
                    "workflow_id": parts[1],
                    "node_id": parts[2],
                    "approval_scope": parts[3],
                }
            )
        if action in {"status", "pause", "stop", "resume", "restart", "cancel"} and len(parts) >= 2:
            payload = {"action": action, "workflow_id": parts[1]}
            if action == "cancel" and len(parts) > 2:
                payload["reason"] = " ".join(parts[2:])
            elif action == "stop" and len(parts) == 3:
                payload["node_id"] = parts[2]
            elif action == "restart" and len(parts) == 3:
                payload["task_id"] = parts[2]
            return workflow_handler(payload)
        raise WorkflowError("invalid /ultracode command")
    except Exception as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


def _watch_cli(args: Any) -> int:
    try:
        result = wait_for_workflow(
            args.workflow_id,
            board=args.board,
            interval_seconds=args.interval_seconds,
            timeout_seconds=args.timeout_seconds,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


def _setup_cli(parser: Any) -> None:
    parser.set_defaults(func=lambda _args: (parser.print_help(), 0)[1])
    commands = parser.add_subparsers(dest="ultracode_command")
    watch = commands.add_parser("watch", help="Wait for one workflow wake-up event")
    watch.add_argument("workflow_id")
    watch.add_argument("--board")
    watch.add_argument("--interval-seconds", type=float, default=1.0)
    watch.add_argument("--timeout-seconds", type=float)
    watch.set_defaults(func=_watch_cli)


def _configure_worker_runtime() -> None:
    root = Path(__file__).resolve().parent
    wrapper_dir = root / "runtime-assets/bin/gpt56-codex"
    wrapper = wrapper_dir / "codex"
    template = root / "runtime-assets/codex-ultracode-home"
    if not wrapper.is_file():
        return
    if "HERMES_GPT56_REAL_CODEX" not in os.environ:
        real_codex = shutil.which("codex")
        if real_codex and Path(real_codex).resolve() != wrapper.resolve():
            os.environ["HERMES_GPT56_REAL_CODEX"] = real_codex
    os.environ.setdefault("HERMES_GPT56_CODEX_HOME", str(template))
    hermes_home = Path(
        os.environ.get("HERMES_HOME") or Path.home() / ".hermes"
    ).expanduser()
    if hermes_home.parent.name == "profiles":
        hermes_home = hermes_home.parent.parent
    run_root = os.environ.setdefault(
        "HERMES_GPT56_RUN_ROOT", str(hermes_home / "runtime/gpt56-ultracode/runs")
    )
    os.environ.setdefault("HERMES_GPT56_AUTH_SOURCE", str(Path(run_root).parent / "auth.json"))
    path = os.environ.get("PATH", "")
    entries = [
        entry
        for entry in (path.split(os.pathsep) if path else [])
        if entry != str(wrapper_dir)
    ]
    os.environ["PATH"] = os.pathsep.join([str(wrapper_dir), *entries])


def _pre_llm_call(**kwargs: Any) -> dict[str, Any] | str | None:
    reconcile_all_boards()
    return leaf_context(**kwargs)


def register(ctx) -> None:
    current_health = health()
    if not current_health["ok"]:
        raise RuntimeError("gpt56-ultracode requires the Hermes Kanban plugin API")
    worker_profile = getattr(ctx, "profile_name", "default") in _runtime.PROFILE_MODES
    if worker_profile:
        _configure_worker_runtime()
        ctx.register_tool(
            "ultracode_node",
            "ultracode",
            NODE_SCHEMA,
            node_handler,
            description=NODE_SCHEMA["description"],
            emoji="🔒",
        )
    else:
        ctx.register_tool(
            "ultracode_workflow",
            "ultracode",
            WORKFLOW_SCHEMA,
            workflow_handler,
            description=WORKFLOW_SCHEMA["description"],
            emoji="🧭",
        )
        ctx.register_command("ultracode", command_handler, description="Control Ultracode workflows")
        ctx.register_command(
            "gpt56-dynamyicworkflow",
            command_handler,
            description="Compatibility alias for /ultracode",
        )
        if callable(getattr(ctx, "register_cli_command", None)):
            ctx.register_cli_command(
                "ultracode",
                help="Control Ultracode workflows",
                setup_fn=_setup_cli,
            )
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("pre_llm_call", leaf_context if worker_profile else _pre_llm_call)
    ctx.register_hook("post_api_request", record_api_usage)
    ctx.register_hook("post_llm_call", adopt_assistant_completion)
    ctx.register_hook("on_session_end", record_session_usage)
    ctx.register_hook("kanban_task_completed", lifecycle_observe)
    ctx.register_hook("kanban_task_blocked", lifecycle_observe)
    if not worker_profile:
        skill = Path(__file__).resolve().parent / "skills/gpt56-ultracode/SKILL.md"
        if skill.is_file() and callable(getattr(ctx, "register_skill", None)):
            ctx.register_skill("gpt56-ultracode", skill)

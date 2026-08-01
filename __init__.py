"""Hermes-native finite Ultracode workflow plugin."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import runtime as _runtime
else:  # direct test/import probe; Hermes loads the package branch above
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import runtime as _runtime

WorkflowError = _runtime.WorkflowError
block_current_node = _runtime.block_current_node
complete_current_node = _runtime.complete_current_node
control_workflow = _runtime.control_workflow
create_workflow = _runtime.create_workflow
lifecycle_observe = _runtime.lifecycle_observe
pre_tool_call = _runtime.pre_tool_call
reconcile = _runtime.reconcile
reconcile_all = _runtime.reconcile_all
status_workflow = _runtime.status_workflow

WORKFLOW_SCHEMA = {
    "name": "ultracode_workflow",
    "description": "Create and control a finite profile-bound workflow on Hermes Kanban.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "status", "pause", "resume", "cancel", "approve", "reconcile"],
            },
            "spec": {"type": "object"},
            "workflow_id": {"type": "string"},
            "node_id": {"type": "string"},
            "approval_scope": {"type": "string"},
            "reason": {"type": "string"},
            "board": {"type": "string"},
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


def workflow_handler(args: dict[str, Any]) -> str:
    from tools.registry import tool_error, tool_result

    try:
        action = args["action"]
        board = args.get("board")
        if action == "create":
            result = create_workflow(_required(args, "spec"), board=board)
        elif action == "status":
            result = status_workflow(_required(args, "workflow_id"), board=board)
        elif action == "reconcile":
            workflow_id = args.get("workflow_id")
            result = reconcile(workflow_id, board=board) if workflow_id else reconcile_all(board=board)
        else:
            result = control_workflow(
                _required(args, "workflow_id"),
                action,
                node_id=args.get("node_id"),
                approval_scope=args.get("approval_scope"),
                reason=args.get("reason"),
                board=board,
            )
        return tool_result(result)
    except Exception as exc:  # plugin trust boundary: return errors to the model
        return tool_error(str(exc))


def node_handler(args: dict[str, Any]) -> str:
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
                board=board,
            )
        elif action == "block":
            result = block_current_node(
                {"reason": _required(args, "reason"), "kind": _required(args, "kind")},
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
            return "Usage: /ultracode create <json> | status|pause|resume|cancel <workflow_id> | approve <workflow_id> <node_id> <scope> | reconcile [workflow_id]"
        if raw.startswith("create "):
            return workflow_handler({"action": "create", "spec": json.loads(raw[7:].strip())})
        parts = shlex.split(raw)
        action = parts[0]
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
        if action in {"status", "pause", "resume", "cancel"} and len(parts) >= 2:
            payload = {"action": action, "workflow_id": parts[1]}
            if action == "cancel" and len(parts) > 2:
                payload["reason"] = " ".join(parts[2:])
            return workflow_handler(payload)
        raise WorkflowError("invalid /ultracode command")
    except Exception as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


def register(ctx) -> None:
    ctx.register_tool(
        "ultracode_workflow",
        "ultracode",
        WORKFLOW_SCHEMA,
        workflow_handler,
        description=WORKFLOW_SCHEMA["description"],
        emoji="🧭",
    )
    ctx.register_tool(
        "ultracode_node",
        "ultracode",
        NODE_SCHEMA,
        node_handler,
        description=NODE_SCHEMA["description"],
        emoji="🔒",
    )
    ctx.register_command("ultracode", command_handler, description="Control Ultracode workflows")
    ctx.register_skill(
        "gpt56-ultracode",
        Path(__file__).parent / "skills" / "gpt56-ultracode" / "SKILL.md",
    )
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("kanban_task_claimed", lifecycle_observe)
    ctx.register_hook("kanban_task_completed", lifecycle_observe)
    ctx.register_hook("kanban_task_blocked", lifecycle_observe)

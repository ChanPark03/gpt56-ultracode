"""Finite Hermes-native workflow runtime.

The controller intentionally reuses Hermes Kanban instead of implementing a
scheduler.  This module stays importable without plugin registration so its
trust-boundary validation can be tested directly.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

from pathlib import Path
from typing import Any

import fcntl
import psutil
from hermes_constants import get_hermes_home

SCHEMA_VERSION = "hermes.ultracode/v1"
ID_PATTERN = r"[a-z][a-z0-9_-]{0,63}"
NODE_ID_RE = re.compile(rf"^{ID_PATTERN}$")
SAVE_NAME_RE = re.compile(rf"^{ID_PATTERN}$")
REF_RE = re.compile(rf"\$\{{nodes\.({ID_PATTERN})\.outputs\.({ID_PATTERN})\}}")
ANY_REF_RE = re.compile(r"\$\{([^{}]+)\}")
ARG_REF_RE = re.compile(rf"\$\{{args(?:\.({ID_PATTERN}))?\}}")
BOUND_LITERAL_RE = re.compile(r"\x1euc:([A-Za-z0-9_-]*)\x1f")
PROMPT_TOKEN_RE = re.compile(r"\$\{([^{}]+)\}|\x1euc:([A-Za-z0-9_-]*)\x1f")
TOP_KEYS = {"schema", "name", "request", "budget", "nodes", "inputs", "size_guideline", "return"}
RETURN_KEYS = {"node", "field"}
BUDGET_KEYS = {"max_physical_nodes", "max_active", "max_elapsed_seconds"}
INPUT_KEYS = {"type", "required", "default"}
TASK_KEYS = {
    "id", "kind", "needs", "profile", "mode", "prompt", "skills",
    "workspace", "max_runtime_seconds", "max_retries", "outputs",
    "goal_mode", "goal_max_turns", "approval", "risk", "approval_scope", "when",
    "tools", "max_tokens", "max_context_chars",
}
LOOP_KEYS = {
    "id", "kind", "needs", "max_iterations", "progress_key", "until",
    "progress_artifacts", "check", "fix", "when",
}
ITEMS_KEYS = {"node", "field"}
MAP_KEYS = {
    "id", "kind", "needs", "items", "max_items", "failure_policy", "task", "when",
}
PIPELINE_KEYS = {
    "id", "kind", "needs", "items", "max_items", "failure_policy", "stages", "when",
}
TEMPLATE_KEYS = {
    "profile", "mode", "prompt", "skills", "workspace",
    "max_runtime_seconds", "max_retries", "outputs", "approval", "risk",
    "approval_scope", "goal_mode", "goal_max_turns", "tools", "max_tokens",
    "max_context_chars",
}
WORKSPACE_KEYS = {"kind", "path"}
CONDITION_KEYS = {"node", "field", "equals", "in", "exists"}
MODES = {"read", "write", "review", "synthesize"}
PROFILE_MODES = {
    "codexluna": frozenset({"read", "review", "synthesize"}),
    "codexterra": frozenset({"read", "write", "synthesize"}),
    "codexsolwriter": {"write", "synthesize"},
    "codexsolreviewer": {"review"},
}
WORKSPACE_KINDS = {"scratch", "dir", "worktree"}
FINAL_STATUSES = {"DONE", "NO_PROGRESS", "SAFETY_CAP", "CANCELLED", "BLOCKED", "STOPPED"}
ATTENTION_STATUSES = {
    "WAITING_APPROVAL",
    "PAUSED",
    "STOP_PENDING",
    "CANCEL_PENDING",
}

CONTROL_TOOLS = {
    "ultracode_node",
    "kanban_show",
    "kanban_attachments",
    "kanban_complete",
    "kanban_block",
    "kanban_heartbeat",
}
MODE_TOOLS = {
    "read": {"read_file", "search_files", "terminal", "web_search", "web_extract", "vision_analyze"},
    "write": {"read_file", "search_files", "patch", "write_file", "terminal", "process", "todo"},
    "review": {"read_file", "search_files", "terminal", "web_search", "web_extract"},
    "synthesize": {"read_file", "search_files", "write_file", "terminal"},
}
FORBIDDEN_LEAF_TOOLS = {"delegate_task", "kanban_create", "cronjob"}

DEFAULT_CEILINGS = {
    "max_physical_nodes": 1000,
    "max_active": 16,
}
ABSOLUTE_CEILINGS = {
    "max_physical_nodes": 1000,
    "max_active": 16,
}
SIZE_GUIDELINES = {
    "unrestricted": {},
    "small": {"maximum_exclusive": 5},
    "medium": {"maximum_exclusive": 15},
    "large": {"maximum_exclusive": 50},
}
LARGE_WORKFLOW_TOKEN_WARNING = 1_500_000
DEFAULT_LARGE_WORKFLOW_AGENT_WARNING = 25
SQLITE_INTEGER_MAX = (1 << 63) - 1
MAX_COMPLETION_OUTPUT_BYTES = 64 * 1024
MAX_DYNAMIC_OUTPUT_BYTES = 256 * 1024
MAX_OUTPUT_DEPTH = 20
MAX_OUTPUT_ITEMS = 10_000
TERMINAL_RETURN_PATH = "terminal_result.return_value"
UC_EVENT_ID_BASE = 1 << 60
UC_EVENT_TABLE = "gpt56_ultracode_events"

CEILING_ENV = {
    key: f"HERMES_ULTRACODE_{key.upper()}" for key in DEFAULT_CEILINGS
}
LIFECYCLE_MARKER_ENV = "HERMES_KANBAN_ATTEMPT_MARKER"
_LOCK_STATE = threading.local()
_WATCHER_PROCESSES: dict[str, str] = {}
ARGUMENTS_UNSET = object()


class WorkflowError(ValueError):
    """A workflow cannot be admitted safely."""


class BudgetExhausted(WorkflowError):
    """An explicit workflow safety boundary prevents further materialization."""


class UCEvent:
    __slots__ = ("id", "task_id", "run_id", "kind", "payload", "created_at")

    def __init__(
        self,
        *,
        id: int,
        task_id: str,
        run_id: int | None,
        kind: str,
        payload: object,
        created_at: int,
    ) -> None:
        self.id = id
        self.task_id = task_id
        self.run_id = run_id
        self.kind = kind
        self.payload = payload
        self.created_at = created_at


def _sensitive_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
    parts = set(normalized.split("_"))
    return bool(parts & {"secret", "password", "passwd", "credential", "credentials", "cookie", "authorization"}) or normalized in {
        "api_key", "access_token", "refresh_token", "private_key", "auth_token",
    }


def _redact(value: object, *, key: str = "") -> object:
    if key and _sensitive_key(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(item_key): _redact(item_value, key=str(item_key)) for item_key, item_value in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str) and re.search(
        r"(?i)(?:bearer\s+[A-Za-z0-9._~-]{16,}|\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9_]{16,}|\bxox[a-z]-[A-Za-z0-9-]{16,})",
        value,
    ):
        return "[REDACTED]"
    return value


def _json_domain(value: object, *, label: str = "JSON value") -> None:
    pending = [(value, False)]
    active: set[int] = set()
    while pending:
        current, leaving = pending.pop()
        if isinstance(current, (dict, list, tuple)):
            identity = id(current)
            if leaving:
                active.remove(identity)
                continue
            if identity in active:
                raise WorkflowError(f"{label} contains a circular reference")
            active.add(identity)
            pending.append((current, True))
            values = current.values() if isinstance(current, dict) else current
            pending.extend((item, False) for item in values)
        elif isinstance(current, float) and not math.isfinite(current):
            raise WorkflowError(f"{label} contains a non-finite number")


def _exact_json(value: object) -> str:
    _json_domain(value)
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkflowError("value is outside the JSON domain") from exc


def _enforce_json_bounds(
    value: object,
    *,
    label: str,
    max_bytes: int,
    max_depth: int | None = MAX_OUTPUT_DEPTH,
    max_items: int | None = MAX_OUTPUT_ITEMS,
    limit_message: str | None = None,
) -> None:
    byte_limit_error = limit_message or f"{label} exceed {max_bytes} bytes"
    _json_domain(value, label=label)
    pending = [(value, 0)]
    items = 1
    while pending:
        current, depth = pending.pop()
        if max_depth is not None and depth > max_depth:
            raise WorkflowError(f"{label} nesting exceeds {max_depth}")
        if isinstance(current, dict):
            items += len(current)
            if max_items is not None and items > max_items:
                raise WorkflowError(f"{label} contains more than {max_items} values")
            pending.extend((item, depth + 1) for item in current.values())
        elif isinstance(current, (list, tuple)):
            items += len(current)
            if max_items is not None and items > max_items:
                raise WorkflowError(f"{label} contains more than {max_items} values")
            pending.extend((item, depth + 1) for item in current)
        elif isinstance(current, str) and len(current) > max_bytes:
            raise WorkflowError(byte_limit_error)
    encoder = json.JSONEncoder(
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    encoded_size = 0
    try:
        for chunk in encoder.iterencode(value):
            encoded_size += len(chunk.encode())
            if encoded_size > max_bytes:
                raise WorkflowError(byte_limit_error)
    except WorkflowError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkflowError("value is outside the JSON domain") from exc


def canonical_json(value: object) -> str:
    """Serialize for persistence/display after recursively removing secrets."""
    return _exact_json(_redact(value))


def digest(value: object) -> str:
    """Hash exact semantic JSON; callers must never persist this serialization."""
    return f"sha256:{hashlib.sha256(_exact_json(value).encode()).hexdigest()}"


def discover_profiles() -> set[str]:
    home = get_hermes_home()
    base = home.parent.parent if home.parent.name == "profiles" else home
    profiles = base / "profiles"
    if not profiles.is_dir():
        return set()
    return {path.name for path in profiles.iterdir() if (path / "config.yaml").is_file()}


def configured_ceilings() -> dict[str, int]:
    configured = dict(DEFAULT_CEILINGS)
    for key, variable in CEILING_ENV.items():
        raw = os.environ.get(variable)
        if raw is None:
            continue
        try:
            value = int(raw)
        except ValueError as exc:
            raise WorkflowError(f"{variable} must be an integer") from exc
        if value < 1 or value > ABSOLUTE_CEILINGS[key]:
            raise WorkflowError(f"{variable} must be between 1 and {ABSOLUTE_CEILINGS[key]}")
        configured[key] = value
    return configured


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise WorkflowError(f"{label} must be an object")
    return value


def _unknown(obj: dict[str, Any], allowed: set[str], label: str) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        raise WorkflowError(f"unknown {label} field(s): {', '.join(extra)}")


def _positive_int(value: object, label: str, ceiling: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WorkflowError(f"{label} must be a positive integer")
    if ceiling is not None and value > ceiling:
        raise WorkflowError(f"{label} exceeds ceiling {ceiling}")
    return value


def _worker_task_id(task_id: str | None) -> str:
    return os.environ.get("HERMES_KANBAN_TASK", "") or task_id or ""


def _matches_input_type(value: object, type_name: str) -> bool:
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "array":
        return isinstance(value, list)
    return isinstance(value, dict)


def _validate_inputs(value: object) -> dict[str, dict[str, Any]]:
    inputs = _mapping(value, "inputs")
    for name, definition in inputs.items():
        _id(name, "input name")
        definition = _mapping(definition, f"input {name}")
        _unknown(definition, INPUT_KEYS, f"input {name}")
        type_name = definition.get("type")
        if type_name not in {"string", "integer", "number", "boolean", "array", "object"}:
            raise WorkflowError(f"input {name}.type is invalid")
        if "required" in definition and not isinstance(definition["required"], bool):
            raise WorkflowError(f"input {name}.required must be boolean")
        if "default" in definition and not _matches_input_type(definition["default"], type_name):
            raise WorkflowError(f"input {name}.default does not match {type_name}")
    return inputs


def _string(value: object, label: str, *, maximum: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkflowError(f"{label} must be a non-empty string")
    if maximum is not None and len(value.encode()) > maximum:
        raise WorkflowError(f"{label} is too large")
    return value


def _id(value: object, label: str) -> str:
    if not isinstance(value, str) or not NODE_ID_RE.fullmatch(value):
        raise WorkflowError(f"{label} must match {NODE_ID_RE.pattern}")
    return value


def _string_list(value: object, label: str, *, ids: bool = False) -> list[str]:
    if not isinstance(value, list):
        raise WorkflowError(f"{label} must be a list")
    result: list[str] = []
    for item in value:
        text = _id(item, label) if ids else _string(item, label, maximum=256)
        if text in result:
            raise WorkflowError(f"duplicate {label}: {text}")
        result.append(text)
    return result


def _validate_workspace(value: object, label: str) -> dict[str, Any]:
    workspace = _mapping(value, label)
    _unknown(workspace, WORKSPACE_KEYS, label)
    kind = workspace.get("kind")
    if kind not in WORKSPACE_KINDS:
        raise WorkflowError(f"{label}.kind must be one of {sorted(WORKSPACE_KINDS)}")
    path = workspace.get("path")
    if kind in {"dir", "worktree"}:
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise WorkflowError(f"{label}.path must be absolute for {kind}")
    elif path is not None:
        raise WorkflowError(f"{label}.path is not allowed for scratch")
    return workspace


def _validate_condition(value: object, label: str) -> dict[str, Any]:
    condition = _mapping(value, label)
    _unknown(condition, CONDITION_KEYS, label)
    _id(condition.get("node"), f"{label}.node")
    _id(condition.get("field"), f"{label}.field")
    operators = [key for key in ("equals", "in", "exists") if key in condition]
    if len(operators) != 1:
        raise WorkflowError(f"{label} requires exactly one of equals, in, exists")
    if "in" in condition and not isinstance(condition["in"], list):
        raise WorkflowError(f"{label}.in must be a list")
    if "exists" in condition and not isinstance(condition["exists"], bool):
        raise WorkflowError(f"{label}.exists must be boolean")
    return condition


def _validate_items(value: object, label: str) -> dict[str, str]:
    items = _mapping(value, label)
    _unknown(items, ITEMS_KEYS, label)
    return {
        "node": _id(items.get("node"), f"{label}.node"),
        "field": _id(items.get("field"), f"{label}.field"),
    }


def _declared_outputs(node: dict[str, Any]) -> list[str]:
    if node["kind"] == "task":
        return node["outputs"]
    if node["kind"] == "loop":
        return node["check"]["outputs"]
    return ["results", "verdict"]


def _validate_agent(
    value: object,
    *,
    label: str,
    profiles: set[str],
    template: bool,
) -> dict[str, Any]:
    node = _mapping(value, label)
    _unknown(node, TEMPLATE_KEYS if template else TASK_KEYS, label)
    if not template:
        _id(node.get("id"), f"{label}.id")
        if node.get("kind") != "task":
            raise WorkflowError(f"{label}.kind must be task")
        _string_list(node.get("needs", []), f"{label}.needs", ids=True)
    profile = node.get("profile")
    if profile not in profiles:
        raise WorkflowError(f"{label}.profile is unknown: {profile}")
    mode = node.get("mode")
    if mode not in MODES:
        raise WorkflowError(f"{label}.mode must be one of {sorted(MODES)}")
    if profile in PROFILE_MODES and mode not in PROFILE_MODES[profile]:
        raise WorkflowError(
            f"{profile} does not support {mode} mode at {label}; expected {sorted(PROFILE_MODES[profile])}"
        )
    _string(node.get("prompt"), f"{label}.prompt")
    _validate_workspace(node.get("workspace", {"kind": "scratch"}), f"{label}.workspace")
    _positive_int(
        node.get("max_runtime_seconds"),
        f"{label}.max_runtime_seconds",
        SQLITE_INTEGER_MAX,
    )
    retries = node.get("max_retries", 0)
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 5:
        raise WorkflowError(f"{label}.max_retries must be between 0 and 5")
    if mode == "write" and retries:
        raise WorkflowError(f"{label} write nodes cannot enable automatic retry")
    goal_mode = node.get("goal_mode", False)
    if not isinstance(goal_mode, bool):
        raise WorkflowError(f"{label}.goal_mode must be boolean")
    if goal_mode and mode != "read":
        raise WorkflowError(f"{label}.goal_mode is allowed only in read mode")
    goal_max_turns = node.get("goal_max_turns")
    if goal_max_turns is not None:
        _positive_int(goal_max_turns, f"{label}.goal_max_turns", 50)
        if not goal_mode:
            raise WorkflowError(f"{label}.goal_max_turns requires goal_mode")
    outputs = _string_list(node.get("outputs", []), f"{label}.outputs", ids=True)
    if not outputs:
        raise WorkflowError(f"{label}.outputs must declare at least one key")
    _string_list(node.get("skills", []), f"{label}.skills")
    tools = _string_list(node.get("tools", sorted(MODE_TOOLS[mode])), f"{label}.tools")
    forbidden = sorted(set(tools) & FORBIDDEN_LEAF_TOOLS)
    if forbidden:
        raise WorkflowError(f"{label}.tools cannot enable nested orchestration: {', '.join(forbidden)}")
    _positive_int(node.get("max_tokens", 200_000), f"{label}.max_tokens")
    _positive_int(node.get("max_context_chars", 50_000), f"{label}.max_context_chars")
    approval = node.get("approval", "none")
    if approval not in {"none", "required"}:
        raise WorkflowError(f"{label}.approval must be none or required")
    if approval == "required":
        _string(node.get("risk"), f"{label}.risk", maximum=256)
        _string(node.get("approval_scope"), f"{label}.approval_scope", maximum=1024)
    if not template and "when" in node:
        _validate_condition(node["when"], f"{label}.when")
    return node


def _agent_attempts(agent: dict[str, Any]) -> int:
    return 1 + int(agent.get("max_retries", 0))


def _ancestors(node_id: str, deps: dict[str, list[str]]) -> set[str]:
    result: set[str] = set()
    pending = list(deps[node_id])
    while pending:
        current = pending.pop()
        if current in result:
            continue
        result.add(current)
        pending.extend(deps[current])
    return result


def validate_spec(
    spec: object,
    *,
    profiles: set[str],
    ceilings: dict[str, int] | None = None,
) -> dict[str, object]:
    """Return a canonical deep copy or fail before any durable mutation."""
    supplied_ceilings = ceilings or {}
    for name, absolute in ABSOLUTE_CEILINGS.items():
        if name in supplied_ceilings:
            _positive_int(supplied_ceilings[name], f"{name} ceiling", absolute)
    ceilings = {**configured_ceilings(), **supplied_ceilings}
    root = _mapping(spec, "workflow")
    _unknown(root, TOP_KEYS, "workflow")
    if root.get("schema") != SCHEMA_VERSION:
        raise WorkflowError(f"schema must be {SCHEMA_VERSION}")
    _string(root.get("name"), "workflow.name", maximum=256)
    _string(root.get("request"), "workflow.request")
    size_guideline = root.get("size_guideline", "medium")
    if size_guideline not in SIZE_GUIDELINES:
        raise WorkflowError(
            f"workflow.size_guideline must be one of {sorted(SIZE_GUIDELINES)}"
        )
    inputs = _validate_inputs(root.get("inputs", {}))
    for expression in ANY_REF_RE.findall(root["request"]):
        if expression == "args":
            continue
        if expression.startswith("args."):
            argument = expression[5:]
            if inputs and argument not in inputs:
                raise WorkflowError(f"request uses unknown input {argument}")
            continue
        if expression.startswith("nodes."):
            raise WorkflowError("workflow.request cannot contain node output references")
        raise WorkflowError(f"unsupported workflow.request reference: {expression}")

    budget = _mapping(root.get("budget"), "workflow.budget")
    _unknown(budget, BUDGET_KEYS, "workflow.budget")
    max_nodes = _positive_int(
        budget.get("max_physical_nodes"), "max_physical_nodes", ceilings["max_physical_nodes"]
    )
    max_active = _positive_int(budget.get("max_active"), "max_active", ceilings["max_active"])
    _positive_int(budget.get("max_elapsed_seconds"), "max_elapsed_seconds")
    if max_active > max_nodes:
        raise WorkflowError("max_active cannot exceed max_physical_nodes")

    nodes = root.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise WorkflowError("workflow.nodes must be a non-empty list")
    by_id: dict[str, dict[str, Any]] = {}
    deps: dict[str, list[str]] = {}
    worst_physical = 0
    for index, raw in enumerate(nodes):
        node = _mapping(raw, f"nodes[{index}]")
        node_id = _id(node.get("id"), f"nodes[{index}].id")
        if node_id in by_id:
            raise WorkflowError(f"duplicate node id: {node_id}")
        kind = node.get("kind")
        if kind == "task":
            _validate_agent(node, label=f"node {node_id}", profiles=profiles, template=False)
            worst_physical += _agent_attempts(node)
        elif kind == "loop":
            _unknown(node, LOOP_KEYS, f"node {node_id}")
            iterations = _positive_int(node.get("max_iterations"), f"node {node_id}.max_iterations")
            _id(node.get("progress_key"), f"node {node_id}.progress_key")
            until = _mapping(node.get("until"), f"node {node_id}.until")
            unknown_until = sorted(set(until) - {"field", "equals"})
            if unknown_until or set(until) != {"field", "equals"}:
                raise WorkflowError(f"node {node_id}.until requires field and equals")
            _id(until.get("field"), f"node {node_id}.until.field")
            check = _validate_agent(
                node.get("check"), label=f"node {node_id}.check", profiles=profiles, template=True,
            )
            fix = _validate_agent(
                node.get("fix"), label=f"node {node_id}.fix", profiles=profiles, template=True,
            )
            if until["field"] not in check["outputs"]:
                raise WorkflowError(f"node {node_id}.until field is not a check output")
            if node["progress_key"] not in check["outputs"]:
                raise WorkflowError(f"node {node_id}.progress_key is not a check output")
            if node["progress_key"] not in fix["outputs"]:
                raise WorkflowError(f"node {node_id}.progress_key is not a fix output")
            progress_artifacts = _string_list(
                node.get("progress_artifacts", []),
                f"node {node_id}.progress_artifacts",
                ids=True,
            )
            if fix["mode"] == "write" and not progress_artifacts:
                raise WorkflowError(f"node {node_id} write loop requires progress_artifacts")
            for output in progress_artifacts:
                if output not in check["outputs"] or output not in fix["outputs"]:
                    raise WorkflowError(
                        f"node {node_id}.progress_artifacts {output} must be a check and fix output"
                    )
            if "when" in node:
                _validate_condition(node["when"], f"node {node_id}.when")
            _string_list(node.get("needs", []), f"node {node_id}.needs", ids=True)
            worst_physical += iterations * (
                _agent_attempts(check) + _agent_attempts(fix)
            )
        elif kind in {"map", "pipeline"}:
            _unknown(node, MAP_KEYS if kind == "map" else PIPELINE_KEYS, f"node {node_id}")
            _string_list(node.get("needs", []), f"node {node_id}.needs", ids=True)
            _validate_items(node.get("items"), f"node {node_id}.items")
            max_items = _positive_int(
                node.get("max_items"), f"node {node_id}.max_items", ceilings["max_physical_nodes"]
            )
            if node.get("failure_policy", "fail_fast") not in {"fail_fast", "continue"}:
                raise WorkflowError(f"node {node_id}.failure_policy must be fail_fast or continue")
            templates = [node.get("task")] if kind == "map" else node.get("stages")
            if not isinstance(templates, list) or not templates:
                raise WorkflowError(f"node {node_id} requires at least one agent template")
            validated_templates = []
            for template_index, template in enumerate(templates):
                agent = _validate_agent(
                    template,
                    label=f"node {node_id}.template[{template_index}]",
                    profiles=profiles,
                    template=True,
                )
                validated_templates.append(agent)
                workspace = agent.get("workspace", {"kind": "scratch"})
                if max_items > 1 and agent["mode"] == "write" and workspace["kind"] == "dir":
                    raise WorkflowError(f"node {node_id} has concurrent dynamic writers in one directory")
            if "when" in node:
                _validate_condition(node["when"], f"node {node_id}.when")
            worst_physical += max_items * sum(
                _agent_attempts(template) for template in validated_templates
            )
        else:
            raise WorkflowError(f"node {node_id}.kind must be task, loop, map, or pipeline")
        by_id[node_id] = node
        deps[node_id] = list(node.get("needs", []))

    if worst_physical > max_nodes:
        raise WorkflowError(
            f"max_physical_nodes {max_nodes} is below worst-case graph size {worst_physical}"
        )
    for node_id, needs in deps.items():
        for parent in needs:
            if parent not in by_id:
                raise WorkflowError(f"node {node_id} needs unknown node {parent}")
            if parent == node_id:
                raise WorkflowError(f"cycle: node {node_id} depends on itself")

    for node_id, node in by_id.items():
        if node["kind"] not in {"map", "pipeline"}:
            continue
        source = node["items"]["node"]
        if source not in by_id or source not in deps[node_id]:
            raise WorkflowError(f"node {node_id}.items source must be a direct dependency")
        if node["items"]["field"] not in _declared_outputs(by_id[source]):
            raise WorkflowError(f"node {node_id}.items field is not declared by {source}")

    indegree = {node_id: len(needs) for node_id, needs in deps.items()}
    children = {node_id: [] for node_id in by_id}
    for node_id, needs in deps.items():
        for parent in needs:
            children[parent].append(node_id)
    ready = [node_id for node_id, count in indegree.items() if count == 0]
    visited = 0
    while ready:
        current = ready.pop()
        visited += 1
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if visited != len(by_id):
        raise WorkflowError("workflow dependency cycle")

    ancestors = {node_id: _ancestors(node_id, deps) for node_id in by_id}
    terminal_return = root.get("return")
    if terminal_return is not None:
        terminal_return = _mapping(terminal_return, "workflow.return")
        _unknown(terminal_return, RETURN_KEYS, "workflow.return")
        if set(terminal_return) != RETURN_KEYS:
            raise WorkflowError("workflow.return requires node and field")
        return_node = _id(terminal_return.get("node"), "workflow.return.node")
        return_field = _id(terminal_return.get("field"), "workflow.return.field")
        if return_node not in by_id:
            raise WorkflowError(f"return uses unknown node {return_node}")
        if "when" in by_id[return_node]:
            raise WorkflowError("return node must not be conditional")
        if return_field not in _declared_outputs(by_id[return_node]):
            raise WorkflowError(f"return output is not declared: {return_node}.{return_field}")
        if children[return_node]:
            raise WorkflowError("return node must be terminal")
        missing = sorted(set(by_id) - ancestors[return_node] - {return_node})
        if missing:
            raise WorkflowError(
                "return node must depend on every workflow node: " + ", ".join(missing)
            )
    for node_id, node in by_id.items():
        condition = node.get("when")
        if condition:
            source = condition["node"]
            if source not in by_id:
                raise WorkflowError(f"node {node_id}.when references unknown node {source}")
            if source not in ancestors[node_id]:
                raise WorkflowError(f"node {node_id}.when source must be an ancestor")
            source_outputs = _declared_outputs(by_id[source])
            if condition["field"] not in source_outputs:
                raise WorkflowError(f"node {node_id}.when field is not declared by {source}")

        prompt_values = [node.get("prompt", "")]
        if node["kind"] == "loop":
            prompt_values = [node["check"]["prompt"], node["fix"]["prompt"]]
        elif node["kind"] == "map":
            prompt_values = [node["task"]["prompt"]]
        elif node["kind"] == "pipeline":
            prompt_values = [stage["prompt"] for stage in node["stages"]]
        referenced_nodes: set[str] = set()
        prompt_referenced_nodes: list[set[str]] = []
        prompt_expressions: list[set[str]] = []
        for prompt in prompt_values:
            expressions = set(ANY_REF_RE.findall(prompt))
            prompt_expressions.append(expressions)
            prompt_references: set[str] = set()
            for expression in expressions:
                if expression == "request" or (
                    node["kind"] in {"map", "pipeline"}
                    and expression in {"item", "index", "previous"}
                ) or (node["kind"] == "loop" and expression == "previous"):
                    continue
                if expression == "args":
                    continue
                if expression.startswith("args."):
                    argument = expression[5:]
                    if inputs and argument not in inputs:
                        raise WorkflowError(f"prompt uses unknown input {argument}")
                    continue
                match = REF_RE.fullmatch(f"${{{expression}}}")
                if not match:
                    raise WorkflowError(f"unsupported data reference: {expression}")
                source, field = match.groups()
                referenced_nodes.add(source)
                prompt_references.add(source)
                if source not in by_id:
                    raise WorkflowError(f"reference uses unknown node {source}")
                if source not in ancestors[node_id]:
                    raise WorkflowError(f"reference source {source} must be an ancestor of {node_id}")
                outputs = _declared_outputs(by_id[source])
                if field not in outputs:
                    raise WorkflowError(f"reference output not_declared: {source}.{field}")
            prompt_referenced_nodes.append(prompt_references)
        if node["kind"] == "task" and node["mode"] == "synthesize":
            missing = sorted(
                parent
                for parent in deps[node_id]
                if "when" not in by_id[parent] and parent not in referenced_nodes
            )
            if missing:
                raise WorkflowError(
                    "synthesis must reference unconditional direct parent outputs: "
                    + ", ".join(missing)
                )
        elif node["kind"] in {"map", "pipeline"}:
            templates = [node["task"]] if node["kind"] == "map" else node["stages"]
            for index, template in enumerate(templates):
                if template["mode"] != "synthesize":
                    continue
                if index == 0:
                    if "item" not in prompt_expressions[index]:
                        raise WorkflowError(
                            "dynamic synthesis stage 0 must reference ${item}"
                        )
                    consumed = set(prompt_referenced_nodes[index])
                    consumed.add(node["items"]["node"])
                    missing = sorted(
                        parent
                        for parent in deps[node_id]
                        if "when" not in by_id[parent] and parent not in consumed
                    )
                    if missing:
                        raise WorkflowError(
                            "dynamic synthesis must consume direct parent outputs: "
                            + ", ".join(missing)
                        )
                elif "previous" not in prompt_expressions[index]:
                    raise WorkflowError(
                        f"pipeline synthesis stage {index} must reference ${{previous}}"
                    )
        elif node["kind"] == "loop":
            check, fix = node["check"], node["fix"]
            if check["mode"] == "synthesize":
                missing = sorted(
                    parent
                    for parent in deps[node_id]
                    if "when" not in by_id[parent]
                    and parent not in prompt_referenced_nodes[0]
                )
                if missing:
                    raise WorkflowError(
                        "loop check synthesis must reference direct parent outputs: "
                        + ", ".join(missing)
                    )
                if node["max_iterations"] > 1 and "previous" not in prompt_expressions[0]:
                    raise WorkflowError("loop synthesis check must reference ${previous}")
            if fix["mode"] == "synthesize" and "previous" not in prompt_expressions[1]:
                raise WorkflowError("loop synthesis fix must reference ${previous}")

    write_nodes = [
        (node_id, node)
        for node_id, node in by_id.items()
        if node["kind"] == "task" and node["mode"] == "write"
    ]
    for index, (left_id, left) in enumerate(write_nodes):
        left_ws = left.get("workspace", {"kind": "scratch"})
        if left_ws.get("kind") != "dir":
            continue
        for right_id, right in write_nodes[index + 1 :]:
            right_ws = right.get("workspace", {"kind": "scratch"})
            if (
                right_ws.get("kind") == "dir"
                and Path(left_ws["path"]).resolve() == Path(right_ws["path"]).resolve()
                and left_id not in ancestors[right_id]
                and right_id not in ancestors[left_id]
            ):
                raise WorkflowError(
                    f"concurrent writers {left_id} and {right_id} share {left_ws['path']}"
                )

    return json.loads(_exact_json(root))


def _bound_literal(value: str) -> str:
    encoded = base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")
    return f"\x1euc:{encoded}\x1f"


def _restore_bound_literal(encoded: str) -> str:
    padded = encoded + "=" * (-len(encoded) % 4)
    try:
        return base64.b64decode(padded, altchars=b"-_", validate=True).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise WorkflowError("malformed bound workflow literal") from exc


def _bind_arguments(spec: dict[str, Any], arguments: object = ARGUMENTS_UNSET) -> dict[str, Any]:
    argument_value = arguments
    definitions = spec.get("inputs", {})
    values = _mapping(argument_value, "arguments") if definitions and arguments is not ARGUMENTS_UNSET else (
        argument_value if isinstance(argument_value, dict) else {}
    )
    bound_values = dict(values)
    for name, definition in definitions.items():
        if name in values:
            value = values[name]
        elif "default" in definition:
            value = definition["default"]
        elif definition.get("required", False):
            raise WorkflowError(f"missing required workflow argument: {name}")
        else:
            continue
        if not _matches_input_type(value, definition["type"]):
            raise WorkflowError(f"workflow argument {name} does not match {definition['type']}")
        bound_values[name] = value

    def replace(text: str, *, opaque: bool = False) -> str:
        def render(match: re.Match[str]) -> str:
            name = match.group(1)
            if name is None:
                if arguments is ARGUMENTS_UNSET:
                    replacement = "undefined"
                    return _bound_literal(replacement) if opaque else replacement
                value = argument_value
            elif name not in bound_values:
                raise WorkflowError(f"workflow argument {name} has no value")
            else:
                value = bound_values[name]
            replacement = value if isinstance(value, str) else _exact_json(value)
            return _bound_literal(replacement) if opaque else replacement

        return ARG_REF_RE.sub(render, text)

    bound = json.loads(_exact_json(spec))
    bound["request"] = replace(bound["request"])
    for node in bound["nodes"]:
        templates = (
            [node]
            if node["kind"] == "task"
            else [node["check"], node["fix"]]
            if node["kind"] == "loop"
            else [node["task"]]
            if node["kind"] == "map"
            else node["stages"]
        )
        for template in templates:
            if BOUND_LITERAL_RE.search(template["prompt"]):
                raise WorkflowError("workflow prompt contains a reserved bound literal")
            template["prompt"] = replace(template["prompt"], opaque=True)
    bound.pop("inputs", None)
    return bound


def _projection(spec: dict[str, Any]) -> dict[str, int]:
    physical = runtime_seconds = tokens = 0
    for node in spec["nodes"]:
        kind = node["kind"]
        if kind == "task":
            agents = [(node, 1)]
        elif kind == "loop":
            iterations = int(node["max_iterations"])
            agents = [(node["check"], iterations), (node["fix"], iterations)]
        elif kind == "map":
            agents = [(node["task"], int(node["max_items"]))]
        else:
            agents = [(stage, int(node["max_items"])) for stage in node["stages"]]
        for agent, count in agents:
            attempts = count * _agent_attempts(agent)
            physical += attempts
            runtime_seconds += attempts * int(agent["max_runtime_seconds"])
            tokens += attempts * int(agent.get("max_tokens", 200_000))
    return {
        "physical_nodes": physical,
        "max_runtime_seconds": runtime_seconds,
        "max_tokens": tokens,
    }


def _spec_advisories(
    spec: dict[str, Any], *, show_large_workflow_warning: bool = False
) -> list[dict[str, Any]]:
    projection = _projection(spec)
    advisories: list[dict[str, Any]] = []
    if show_large_workflow_warning:
        maximum = (
            SIZE_GUIDELINES[str(spec["size_guideline"])].get("maximum_exclusive")
            if "size_guideline" in spec
            else DEFAULT_LARGE_WORKFLOW_AGENT_WARNING
        )
        threshold_reached = (
            projection["physical_nodes"] >= maximum
            if "size_guideline" in spec
            else projection["physical_nodes"] > maximum
        ) if maximum is not None else False
        if threshold_reached:
            advisories.append(
                {
                    "kind": "graph_size",
                    "projected_physical_nodes": projection["physical_nodes"],
                    "size_guideline_maximum_exclusive": maximum,
                }
            )
    elapsed = int(spec["budget"]["max_elapsed_seconds"])
    if projection["max_runtime_seconds"] > elapsed:
        advisories.append(
            {
                "kind": "elapsed_estimate",
                "projected_max_runtime_seconds": projection["max_runtime_seconds"],
                "advisory_seconds": elapsed,
            }
        )
    if show_large_workflow_warning and projection["max_tokens"] > LARGE_WORKFLOW_TOKEN_WARNING:
        advisories.append(
            {
                "kind": "token_projection",
                "projected_tokens": projection["max_tokens"],
                "advisory_tokens": LARGE_WORKFLOW_TOKEN_WARNING,
            }
        )
    return advisories


def preview_workflow(
    spec: object,
    *,
    arguments: object = ARGUMENTS_UNSET,
    profiles: set[str] | None = None,
    ceilings: dict[str, int] | None = None,
) -> dict[str, Any]:
    validated = validate_spec(spec, profiles=profiles or discover_profiles(), ceilings=ceilings)
    bound = _bind_arguments(validated, arguments)
    token = digest(bound)
    size_guideline = str(validated.get("size_guideline", "medium"))
    return {
        "mutation": False,
        "schema": validated["schema"],
        "spec_digest": digest(validated),
        "run_digest": token,
        "approval_token": token,
        "size_guideline": size_guideline,
        "agent_guideline": SIZE_GUIDELINES[size_guideline],
        "budget": validated["budget"],
        "projection": _projection(validated),
        "advisories": _spec_advisories(validated),
        "plan": [
            {
                "id": node["id"],
                "kind": node["kind"],
                "needs": node.get("needs", []),
                **(
                    {
                        "profile": node["profile"],
                        "mode": node["mode"],
                        "max_tokens": node.get("max_tokens", 200_000),
                    }
                    if node["kind"] == "task"
                    else (
                        {"max_iterations": node["max_iterations"]}
                        if node["kind"] == "loop"
                        else {"max_items": node["max_items"]}
                    )
                ),
            }
            for node in validated["nodes"]
        ],
    }


def _repository_root(start: Path | None = None) -> Path:
    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        marker = directory / ".git"
        if marker.exists() or marker.is_symlink():
            return directory
    return current


def _project_workflow_directories() -> list[Path]:
    current = Path.cwd().resolve()
    root = _repository_root(current)
    result: list[Path] = []
    while True:
        hermes = current / ".hermes"
        workflows = hermes / "ultracode-workflows"
        if workflows.exists() or workflows.is_symlink() or hermes.is_symlink():
            result.append(workflows)
        if current == root:
            return result
        current = current.parent


def _saved_workflow_directories(scope: str) -> list[Path]:
    if scope == "project":
        return _project_workflow_directories()
    if scope == "personal":
        return [get_hermes_home() / "ultracode" / "workflows"]
    raise WorkflowError("saved workflow scope must be project or personal")


def _open_saved_workflow_directory(directory: Path, *, scope: str, create: bool) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    if scope == "personal":
        if create:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return os.open(directory, flags)

    current_fd = os.open(directory.parent.parent, flags)
    try:
        for component in (".hermes", "ultracode-workflows"):
            if create:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=current_fd)
                except FileExistsError:
                    pass
            next_fd = os.open(
                component,
                flags | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=current_fd,
            )
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except FileNotFoundError:
        os.close(current_fd)
        raise
    except OSError as exc:
        os.close(current_fd)
        raise WorkflowError("saved workflow project path contains a symlink or is unsafe") from exc


def _saved_workflow_path(name: str, scope: str = "personal") -> Path:
    if not isinstance(name, str) or not SAVE_NAME_RE.fullmatch(name):
        raise WorkflowError(f"saved workflow name must match {SAVE_NAME_RE.pattern}")
    if scope == "project":
        directories = _project_workflow_directories()
        directory = directories[0] if directories else _repository_root() / ".hermes" / "ultracode-workflows"
        return directory / f"{name}.json"
    if scope == "personal":
        return get_hermes_home() / "ultracode" / "workflows" / f"{name}.json"
    raise WorkflowError("saved workflow scope must be project or personal")


def _saved_workflow_scopes(scope: str | None) -> tuple[str, ...]:
    if scope is None:
        return ("project", "personal")
    _saved_workflow_path("scope-check", scope)
    return (scope,)


def save_workflow(
    name: str,
    spec: object,
    *,
    scope: str = "personal",
    profiles: set[str] | None = None,
    ceilings: dict[str, int] | None = None,
) -> dict[str, Any]:
    validated = validate_spec(spec, profiles=profiles or discover_profiles(), ceilings=ceilings)
    payload = {
        "schema": SCHEMA_VERSION,
        "name": name,
        "scope": scope,
        "saved_at": int(time.time()),
        "spec_digest": digest(validated),
        "spec": validated,
    }
    path = _saved_workflow_path(name, scope)
    directory = path.parent
    dir_fd = _open_saved_workflow_directory(directory, scope=scope, create=True)
    temporary_name = f".{name}.{secrets.token_hex(16)}.tmp"
    temporary_fd: int | None = None
    try:
        try:
            target_info = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            target_info = None
        if target_info is not None and stat.S_ISLNK(target_info.st_mode):
            raise WorkflowError("saved workflow target is a symlink")
        temporary_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=dir_fd,
        )
        encoded = (_exact_json(payload) + "\n").encode()
        with os.fdopen(temporary_fd, "wb", closefd=True) as handle:
            temporary_fd = None
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        if temporary_fd is not None:
            os.close(temporary_fd)
        try:
            os.unlink(temporary_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        os.close(dir_fd)
    return {
        "name": name,
        "scope": scope,
        "path": str(path),
        "spec_digest": payload["spec_digest"],
    }


def _read_saved_workflow_file(path: Path, *, private: bool = True) -> str:
    directory_fd: int | None = None
    file_fd: int | None = None
    try:
        directory_fd = _open_saved_workflow_directory(
            path.parent,
            scope="personal" if private else "project",
            create=False,
        )
        directory_info = os.fstat(directory_fd)
        if not stat.S_ISDIR(directory_info.st_mode):
            raise WorkflowError("saved workflow path is unsafe")
        file_fd = os.open(
            path.name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        file_info = os.fstat(file_fd)
        if not stat.S_ISREG(file_info.st_mode):
            raise WorkflowError("saved workflow path is unsafe")
        with os.fdopen(file_fd, encoding="utf-8", closefd=True) as handle:
            file_fd = None
            return handle.read()
    except (WorkflowError, FileNotFoundError):
        raise
    except OSError as exc:
        raise WorkflowError("saved workflow path is unsafe") from exc
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if directory_fd is not None:
            os.close(directory_fd)


def load_workflow(name: str, *, scope: str | None = None) -> dict[str, Any]:
    for candidate_scope in _saved_workflow_scopes(scope):
        for directory in _saved_workflow_directories(candidate_scope):
            path = directory / f"{name}.json"
            try:
                payload = json.loads(
                    _read_saved_workflow_file(path, private=candidate_scope == "personal")
                )
            except FileNotFoundError:
                continue
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise WorkflowError(f"saved workflow is corrupt: {name}") from exc
            if (
                not isinstance(payload, dict)
                or payload.get("name") != name
                or payload.get("schema") != SCHEMA_VERSION
                or digest(payload.get("spec")) != payload.get("spec_digest")
            ):
                raise WorkflowError(f"saved workflow digest mismatch: {name}")
            payload["scope"] = candidate_scope
            return payload
    raise WorkflowError(f"saved workflow does not exist: {name}")


def list_saved_workflows(*, scope: str | None = None) -> list[dict[str, Any]]:
    result = []
    seen: set[str] = set()
    for candidate_scope in _saved_workflow_scopes(scope):
        for directory in _saved_workflow_directories(candidate_scope):
            try:
                directory_fd = _open_saved_workflow_directory(
                    directory, scope=candidate_scope, create=False
                )
            except (FileNotFoundError, WorkflowError):
                continue
            try:
                names = sorted(os.listdir(directory_fd))
            finally:
                os.close(directory_fd)
            for filename in names:
                path = directory / filename
                if path.suffix != ".json" or path.stem in seen:
                    continue
                try:
                    payload = json.loads(
                        _read_saved_workflow_file(path, private=candidate_scope == "personal")
                    )
                    if (
                        isinstance(payload, dict)
                        and payload.get("name") == path.stem
                        and payload.get("schema") == SCHEMA_VERSION
                        and digest(payload.get("spec")) == payload.get("spec_digest")
                    ):
                        result.append(
                            {
                                **{key: payload.get(key) for key in ("name", "saved_at", "spec_digest")},
                                "scope": candidate_scope,
                            }
                        )
                        seen.add(path.stem)
                except (WorkflowError, json.JSONDecodeError, UnicodeDecodeError):
                    continue
    return result


def _kanban():
    from hermes_cli import kanban_db

    return kanban_db


@contextmanager
def workflow_lock(workflow_id: str, *, board: str | None = None):
    """Serialize cross-profile reconciliation without storing workflow state."""
    kb = _kanban()
    lock_dir = kb.kanban_db_path(board=board).parent / ".ultracode-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    path = lock_dir / f"{workflow_id}.lock"
    held = getattr(_LOCK_STATE, "paths", set())
    key = str(path.resolve())
    if key in held:
        yield
        return
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        held.add(key)
        _LOCK_STATE.paths = held
        try:
            yield
        finally:
            held.remove(key)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _ensure_uc_event_schema(conn) -> None:
    kb = _kanban()
    with kb.write_txn(conn):
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {UC_EVENT_TABLE} ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, "
            "run_id INTEGER, kind TEXT NOT NULL, payload TEXT NOT NULL, "
            "created_at INTEGER NOT NULL)"
        )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{UC_EVENT_TABLE}_task_id "
            f"ON {UC_EVENT_TABLE}(task_id, id)"
        )


def _list_uc_events(conn, task_id: str) -> list[Any]:
    kb = _kanban()
    _ensure_uc_event_schema(conn)
    legacy = [event for event in kb.list_events(conn, task_id) if event.kind.startswith("uc_")]
    rows = conn.execute(
        f"SELECT id, task_id, run_id, kind, payload, created_at "
        f"FROM {UC_EVENT_TABLE} WHERE task_id=? ORDER BY id",
        (task_id,),
    ).fetchall()
    current = [
        UCEvent(
            id=UC_EVENT_ID_BASE + int(row["id"]),
            task_id=row["task_id"],
            run_id=row["run_id"],
            kind=row["kind"],
            payload=json.loads(row["payload"]),
            created_at=int(row["created_at"]),
        )
        for row in rows
    ]
    return sorted([*legacy, *current], key=lambda event: (int(event.created_at), int(event.id)))


def _append_uc_event(
    conn,
    task_id: str,
    kind: str,
    payload: dict[str, Any],
    *,
    run_id: int | None = None,
) -> None:
    kb = _kanban()
    _ensure_uc_event_schema(conn)
    with kb.write_txn(conn):
        conn.execute(
            f"INSERT INTO {UC_EVENT_TABLE}(task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, run_id, kind, canonical_json(_redact(payload)), int(time.time())),
        )


def _event_payload(event) -> dict[str, Any]:
    payload = event.payload
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {}
    return _redact(payload) if isinstance(payload, dict) else {}


def _usage_view(events) -> dict[str, Any]:
    by_task: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.kind != "uc_usage":
            continue
        payload = _event_payload(event)
        tokens = payload.get("total_tokens", 0)
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            continue
        task_id = payload.get("task_id")
        if not isinstance(task_id, str):
            continue
        entry = by_task.setdefault(
            task_id,
            {"logical_node": payload.get("logical_node"), "observed": 0, "estimated": 0},
        )
        if payload.get("source") == "estimated_context_floor":
            entry["estimated"] = max(entry["estimated"], tokens)
        else:
            entry["observed"] += tokens
    by_node: dict[str, int] = {}
    observed = estimated = 0
    for entry in by_task.values():
        if entry["observed"]:
            tokens = entry["observed"]
            observed += tokens
        else:
            tokens = entry["estimated"]
            estimated += tokens
        if isinstance(entry["logical_node"], str):
            by_node[entry["logical_node"]] = by_node.get(entry["logical_node"], 0) + tokens
    return {
        "total_tokens": observed + estimated,
        "observed_tokens": observed,
        "estimated_tokens": estimated,
        "by_node": by_node,
    }


def _status_advisories(
    spec: dict[str, Any], rows, events, elapsed_seconds: int
) -> list[dict[str, Any]]:
    advisories = _spec_advisories(spec)
    elapsed_limit = int(spec["budget"]["max_elapsed_seconds"])
    if elapsed_seconds >= elapsed_limit:
        advisories.append(
            {
                "kind": "elapsed",
                "elapsed_seconds": elapsed_seconds,
                "advisory_seconds": elapsed_limit,
            }
        )
    for row in rows:
        maximum = _packet(row).get("execution", {}).get("max_tokens")
        used = _task_token_usage(events, row["id"])
        if isinstance(maximum, int) and used >= maximum:
            advisories.append(
                {
                    "kind": "token_usage",
                    "task_id": row["id"],
                    "effective_tokens": used,
                    "advisory_tokens": maximum,
                }
            )
    return advisories


def _task_token_usage(events, task_id: str) -> int:
    payloads = [
        _event_payload(event)
        for event in events
        if event.kind == "uc_usage" and _event_payload(event).get("task_id") == task_id
    ]
    observed = sum(
        payload.get("total_tokens", 0)
        for payload in payloads
        if payload.get("source") != "estimated_context_floor"
        and not isinstance(payload.get("total_tokens", 0), bool)
        and isinstance(payload.get("total_tokens", 0), int)
        and payload.get("total_tokens", 0) >= 0
    )
    if observed:
        return observed
    return max(
        [
            payload.get("total_tokens", 0)
            for payload in payloads
            if payload.get("source") == "estimated_context_floor"
            and not isinstance(payload.get("total_tokens", 0), bool)
            and isinstance(payload.get("total_tokens", 0), int)
            and payload.get("total_tokens", 0) >= 0
        ]
        or [0]
    )


def _ensure_usage_floor(conn, workflow_id: str, rows, events) -> bool:
    recorded = {
        _event_payload(event).get("task_id")
        for event in events
        if event.kind == "uc_usage"
    }
    changed = False
    for row in rows:
        if row["status"] != "done" or row["id"] in recorded:
            continue
        packet = _packet(row)
        estimate = int(packet.get("execution", {}).get("estimated_input_tokens", 1))
        _append_uc_event(
            conn,
            workflow_id,
            "uc_usage",
            {
                "input_tokens": estimate,
                "output_tokens": 0,
                "total_tokens": estimate,
                "task_id": row["id"],
                "logical_node": packet["ultracode"].get("logical_node"),
                "api_request_id": f"estimate:{row['run_id'] or row['id']}",
                "source": "estimated_context_floor",
            },
        )
        changed = True
    return changed


def _load_root(conn, workflow_id: str):
    kb = _kanban()
    root = kb.get_task(conn, workflow_id)
    if root is None:
        raise WorkflowError(f"unknown workflow: {workflow_id}")
    try:
        spec = json.loads(root.body or "")
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"workflow {workflow_id} root spec is corrupt") from exc
    events = _list_uc_events(conn, workflow_id)
    created = next((event for event in events if event.kind == "uc_created"), None)
    if created is None:
        raise WorkflowError(f"task {workflow_id} is not an Ultracode workflow")
    expected = _event_payload(created).get("spec_digest")
    if expected != digest(spec):
        raise WorkflowError(f"workflow {workflow_id} immutable spec digest changed")
    return root, spec, events


def _resume_invalidated_task_ids(events) -> set[str]:
    invalidated: set[str] = set()
    for event in events:
        if event.kind != "uc_resume_invalidated":
            continue
        task_ids = _event_payload(event).get("task_ids", [])
        if isinstance(task_ids, list):
            invalidated.update(task_id for task_id in task_ids if isinstance(task_id, str))
    return invalidated


def _managed_rows(conn, workflow_id: str):
    kb = _kanban()
    prefix = f"ultracode:{workflow_id}:"
    rows: list[dict[str, Any]] = []
    for task in kb.list_tasks(conn, include_archived=True):
        if not isinstance(task.idempotency_key, str) or not task.idempotency_key.startswith(prefix):
            continue
        run = kb.latest_run(conn, task.id)
        rows.append(
            {
                "id": task.id,
                "status": task.status,
                "assignee": task.assignee,
                "body": task.body,
                "run_id": run.id if run is not None else None,
                "metadata": run.metadata if run is not None else None,
                "summary": run.summary if run is not None else None,
                "result": task.result,
                "idempotency_key": task.idempotency_key,
                "current_run_id": task.current_run_id,
                "max_runtime_seconds": task.max_runtime_seconds,
                "created_at": task.created_at,
                "completed_at": task.completed_at,
                "run_ended_at": run.ended_at if run is not None else None,
            }
        )
    events = _list_uc_events(conn, workflow_id)
    invalidated = _resume_invalidated_task_ids(events)
    rows = [row for row in rows if row["id"] not in invalidated]
    event_order = {
        _event_payload(event).get("task_id"): event.id
        for event in events
        if event.kind == "uc_node_materialized"
    }
    return sorted(rows, key=lambda row: (event_order.get(row["id"], 0), row["id"]))


def _reserved_agent_launches(conn, workflow_id: str, events=None) -> int:
    kb = _kanban()
    prefix = f"ultracode:{workflow_id}:"
    reserved = 0
    for task in kb.list_tasks(conn, include_archived=True):
        if not isinstance(task.idempotency_key, str) or not task.idempotency_key.startswith(prefix):
            continue
        try:
            packet = json.loads(task.body or "")
            reserved += int(packet.get("execution", {}).get("reserved_launches", 1))
        except (TypeError, ValueError, json.JSONDecodeError):
            reserved += 1
    reserved += sum(
        int(_event_payload(event).get("count", 1))
        for event in (events or _list_uc_events(conn, workflow_id))
        if event.kind == "uc_launch_reserved"
    )
    return reserved


def _require_launch_capacity(
    conn,
    workflow_id: str,
    spec: dict[str, Any],
    count: int,
    *,
    events=None,
) -> None:
    limit = min(int(spec["budget"]["max_physical_nodes"]), ABSOLUTE_CEILINGS["max_physical_nodes"])
    if _reserved_agent_launches(conn, workflow_id, events) + count > limit:
        raise BudgetExhausted(f"workflow agent launch limit {limit} would be exceeded")


def _packet(row) -> dict[str, Any]:
    try:
        value = json.loads(row["body"] or "")
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"managed task {row['id']} packet is corrupt") from exc
    if not isinstance(value, dict) or not isinstance(value.get("ultracode"), dict):
        raise WorkflowError(f"managed task {row['id']} packet is invalid")
    return value


def _metadata(row) -> dict[str, Any]:
    value = row["metadata"]
    if not value:
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _completion_metadata(
    packet: dict[str, Any],
    *,
    task_id: str,
    verdict: object,
    outputs: object,
    artifacts: object,
) -> dict[str, Any]:
    if not isinstance(verdict, str) or not verdict.strip():
        raise WorkflowError("completion verdict must be a non-empty string")
    if not isinstance(outputs, dict):
        raise WorkflowError("completion outputs must be an object")
    declared = packet.get("declared_outputs")
    if not isinstance(declared, list) or set(outputs) != set(declared):
        raise WorkflowError(f"completion must provide exactly declared outputs: {sorted(declared or [])}")
    if not isinstance(artifacts, list) or not all(isinstance(item, str) for item in artifacts):
        raise WorkflowError("completion artifacts must be a list of paths")
    raw_verdict = verdict.strip()
    _enforce_json_bounds(outputs, label="completion outputs", max_bytes=MAX_COMPLETION_OUTPUT_BYTES)
    _enforce_json_bounds(
        {"verdict": raw_verdict, "outputs": outputs, "artifacts": artifacts},
        label="completion envelope",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    safe_outputs = _redact(outputs)
    if not isinstance(safe_outputs, dict):
        raise WorkflowError("completion outputs are invalid")
    _enforce_json_bounds(
        safe_outputs,
        label="completion outputs",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
    )
    safe_verdict = _redact(raw_verdict)
    if not isinstance(safe_verdict, str):
        raise WorkflowError("redacted completion verdict must remain a string")
    _enforce_json_bounds(
        {"verdict": safe_verdict, "outputs": safe_outputs, "artifacts": artifacts},
        label="completion envelope",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    artifact_digests: dict[str, str] = {}
    artifact_paths = []
    for raw_path in artifacts:
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file():
            raise WorkflowError(f"declared artifact does not exist: {raw_path}")
        artifact_paths.append(str(path))
        artifact_digests[str(path)] = _hash_file(path)
    digest_envelope = {
        "verdict": safe_verdict,
        "outputs": safe_outputs,
        "artifact_digests": artifact_digests,
    }
    _enforce_json_bounds(
        digest_envelope,
        label="completion envelope",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    identity = packet["ultracode"]
    metadata = {
        "ultracode": {
            **identity,
            "task_id": task_id,
            "verdict": safe_verdict,
            "outputs": safe_outputs,
            "output_digest": digest(digest_envelope),
            "artifact_digests": artifact_digests,
            **(
                {"candidate_revision": safe_outputs["candidate_revision"]}
                if "candidate_revision" in safe_outputs
                else {}
            ),
        }
    }
    if artifact_paths:
        metadata["artifacts"] = artifact_paths
    _enforce_json_bounds(
        metadata,
        label="completion metadata",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    return metadata


def _adopt_structured_cli_completion(conn, row, workflow_id: str) -> bool:
    if row["status"] != "done" or not row["run_id"]:
        return False
    raw_metadata = _metadata(row)
    submission = raw_metadata.get("ultracode_submission")
    if not isinstance(submission, dict):
        return False
    unknown = set(submission) - {"verdict", "outputs", "artifacts"}
    if unknown:
        raise WorkflowError(f"ultracode_submission has unknown fields: {sorted(unknown)}")
    raw_summary = row["summary"]
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        raise WorkflowError("structured completion summary must be a non-empty string")
    raw_summary = raw_summary.strip()
    _enforce_json_bounds(
        {
            "summary": raw_summary,
            "verdict": submission.get("verdict"),
            "outputs": submission.get("outputs"),
            "artifacts": submission.get("artifacts", []),
        },
        label="completion envelope",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    safe_summary = _redact(raw_summary)
    if not isinstance(safe_summary, str):
        raise WorkflowError("redacted completion summary must remain a string")
    packet = _packet(row)
    if packet["ultracode"].get("workflow_id") != workflow_id:
        raise WorkflowError(f"managed task {row['id']} packet workflow does not match")
    normalized = _completion_metadata(
        packet,
        task_id=row["id"],
        verdict=submission.get("verdict"),
        outputs=submission.get("outputs"),
        artifacts=submission.get("artifacts", []),
    )
    _enforce_json_bounds(
        {"summary": safe_summary, "metadata": normalized},
        label="completion envelope",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    kb = _kanban()
    changed = kb.edit_completed_task_result(
        conn,
        row["id"],
        result=row["result"],
        summary=safe_summary,
        metadata=normalized,
    )
    if changed:
        _append_uc_event(
            conn,
            workflow_id,
            "uc_completion_adopted",
            {"task_id": row["id"], "run_id": row["run_id"], "source": "kanban_complete_metadata"},
        )
    return bool(changed)


def _completed_row_error(
    row,
    *,
    workflow_id: str,
    spec_digest: str,
    rows_by_id: dict[str, Any],
    events=None,
) -> str | None:
    if row["status"] != "done":
        return None
    packet = _packet(row)
    identity = packet["ultracode"]
    uc = _metadata(row).get("ultracode")
    if not isinstance(uc, dict):
        return f"managed task {row['id']} has no structured completion metadata"
    for key in ("workflow_id", "logical_node", "physical_node", "iteration", "input_digest", "spec_digest"):
        if uc.get(key) != identity.get(key):
            return f"managed task {row['id']} completion {key} does not match its packet"
    if uc.get("task_id") != row["id"]:
        return f"managed task {row['id']} completion task_id does not match"
    if identity.get("workflow_id") != workflow_id or identity.get("spec_digest") != spec_digest:
        return f"managed task {row['id']} packet is bound to another workflow or spec"

    outputs = uc.get("outputs")
    declared = packet.get("declared_outputs")
    if not isinstance(outputs, dict) or not isinstance(declared, list) or set(outputs) != set(declared):
        return f"managed task {row['id']} completion outputs do not match its declaration"
    artifact_digests = uc.get("artifact_digests")
    if not isinstance(artifact_digests, dict) or not all(
        isinstance(path, str) and isinstance(value, str) and value.startswith("sha256:")
        for path, value in artifact_digests.items()
    ):
        return f"managed task {row['id']} has invalid artifact digests"
    expected_output = digest(
        {"verdict": uc.get("verdict"), "outputs": outputs, "artifact_digests": artifact_digests}
    )
    if uc.get("output_digest") != expected_output:
        return f"managed task {row['id']} output digest does not match its completion"
    if "candidate_revision" in outputs and uc.get("candidate_revision") != outputs["candidate_revision"]:
        return f"managed task {row['id']} candidate revision does not match its outputs"

    parents = packet.get("parents")
    if not isinstance(parents, list) or not all(isinstance(task_id, str) for task_id in parents):
        return f"managed task {row['id']} parent identity is invalid"
    parent_outputs = []
    for task_id in parents:
        parent = rows_by_id.get(task_id)
        parent_uc = _metadata(parent).get("ultracode", {}) if parent is not None else {}
        if parent is None or parent["status"] != "done" or not isinstance(parent_uc, dict):
            return f"managed task {row['id']} parent {task_id} is not a completed managed node"
        parent_outputs.append(
            {
                "task_id": task_id,
                "output_digest": parent_uc.get("output_digest"),
                "candidate_revision": parent_uc.get("candidate_revision"),
            }
        )
    dynamic_evidence = packet.get("dynamic_parent_outputs", [])
    if not isinstance(dynamic_evidence, list):
        return f"managed task {row['id']} dynamic parent identity is invalid"
    for evidence in dynamic_evidence:
        if not isinstance(evidence, dict) or not isinstance(evidence.get("logical_node"), str):
            return f"managed task {row['id']} dynamic parent identity is invalid"
        current = _dynamic_result(events, evidence["logical_node"])
        if current is None or current.get("output_digest") != evidence.get("output_digest"):
            return f"managed task {row['id']} dynamic parent evidence is stale"
        failed_task_ids = _dynamic_failure_task_ids(events, evidence["logical_node"])
        if "failed_task_ids" in evidence and evidence["failed_task_ids"] != failed_task_ids:
            return f"managed task {row['id']} dynamic parent failure identity is stale"
        if (
            "failed_task_ids" not in evidence
            and failed_task_ids
            and _dynamic_explicit_verdicts(current)
        ):
            return f"managed task {row['id']} dynamic parent failure identity is stale"
        parent_outputs.append(evidence)
    expected_input = digest(
        {
            "spec_digest": spec_digest,
            "logical_node": identity.get("logical_node"),
            "physical_node": identity.get("physical_node"),
            "iteration": identity.get("iteration"),
            "prompt": packet.get("prompt"),
            "parent_outputs": parent_outputs,
        }
    )
    if identity.get("input_digest") != expected_input:
        return f"managed task {row['id']} input digest does not match current parent evidence"
    return None


def _completed_rows_error(rows, *, workflow_id: str, spec_digest: str, events=None) -> str | None:
    rows_by_id = {row["id"]: row for row in rows}
    for row in rows:
        error = _completed_row_error(
            row,
            workflow_id=workflow_id,
            spec_digest=spec_digest,
            rows_by_id=rows_by_id,
            events=events,
        )
        if error:
            return error
    return None


def _by_logical(rows) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {}
    for row in rows:
        identity = _packet(row)["ultracode"]
        result.setdefault(identity["logical_node"], []).append(row)
    return result


def _skipped(events) -> set[str]:
    skipped: set[str] = set()
    for event in events:
        payload = _event_payload(event)
        node_id = payload.get("logical_node")
        if event.kind == "uc_node_skipped" and isinstance(node_id, str):
            skipped.add(node_id)
        elif event.kind == "uc_resume_invalidated":
            skipped.difference_update(
                item for item in payload.get("logical_nodes", []) if isinstance(item, str)
            )
    return skipped


def _terminal_event(events) -> dict[str, Any] | None:
    terminal = None
    for event in events:
        if event.kind == "uc_terminal":
            terminal = dict(_event_payload(event))
            terminal["at"] = event.created_at
        elif event.kind == "uc_terminal_recovered":
            terminal = None
    return terminal


def _recoverable_completion_terminal(terminal: dict[str, Any] | None) -> bool:
    if not terminal or str(terminal.get("status", "")).upper() != "BLOCKED":
        return False
    reason = terminal.get("reason")
    return isinstance(reason, str) and bool(
        re.fullmatch(
            r"managed task [A-Za-z0-9_.-]+ has no structured completion metadata",
            reason,
        )
    )


def _loop_passed(events) -> set[str]:
    passed: set[str] = set()
    for event in events:
        payload = _event_payload(event)
        node_id = payload.get("logical_node")
        if event.kind == "uc_loop_passed" and isinstance(node_id, str):
            passed.add(node_id)
        elif event.kind == "uc_resume_invalidated":
            passed.difference_update(
                item for item in payload.get("logical_nodes", []) if isinstance(item, str)
            )
    return passed


def _loop_no_progress_rounds(events, node_id: str) -> list[dict[str, Any]]:
    rounds: list[dict[str, Any]] = []
    for event in events:
        payload = _event_payload(event)
        if event.kind == "uc_loop_no_progress_round" and payload.get("logical_node") == node_id:
            rounds.append(payload)
        elif event.kind == "uc_resume_invalidated" and node_id in payload.get(
            "logical_nodes", []
        ):
            rounds.clear()
    return rounds


def _dynamic_done_nodes(events) -> set[str]:
    completed: set[str] = set()
    for event in events:
        payload = _event_payload(event)
        node_id = payload.get("logical_node")
        if event.kind == "uc_dynamic_done" and isinstance(node_id, str):
            completed.add(node_id)
        elif event.kind == "uc_resume_invalidated":
            completed.difference_update(
                item for item in payload.get("logical_nodes", []) if isinstance(item, str)
            )
    return completed


def _dynamic_result(events, node_id: str) -> dict[str, Any] | None:
    for event in reversed(events or []):
        if event.kind == "uc_resume_invalidated" and node_id in _event_payload(event).get(
            "logical_nodes", []
        ):
            return None
        if event.kind == "uc_dynamic_done":
            payload = _event_payload(event)
            if payload.get("logical_node") == node_id:
                return payload
    return None


def _row_verdicts(row) -> list[str]:
    if row is None or row["status"] != "done":
        return []
    completion = _metadata(row).get("ultracode", {})
    outputs = completion.get("outputs", {}) if isinstance(completion, dict) else {}
    return [
        value.strip()
        for value in (
            completion.get("verdict") if isinstance(completion, dict) else None,
            outputs.get("verdict") if isinstance(outputs, dict) else None,
        )
        if isinstance(value, str) and value.strip()
    ]


def _dynamic_explicit_verdicts(dynamic: dict[str, Any]) -> list[str]:
    outputs = dynamic.get("outputs", {})
    return [
        value.strip()
        for value in (
            dynamic.get("verdict"),
            outputs.get("verdict") if isinstance(outputs, dict) else None,
        )
        if isinstance(value, str) and value.strip()
    ]


def _dynamic_verdict(dynamic: dict[str, Any], physical, events, node_id: str) -> str:
    explicit = _dynamic_explicit_verdicts(dynamic)
    if explicit:
        return next((value for value in explicit if value.casefold() != "pass"), "pass")
    row_verdicts = [value for row in physical for value in _row_verdicts(row)]
    non_pass = next((value for value in row_verdicts if value.casefold() != "pass"), None)
    if non_pass:
        return non_pass
    if _dynamic_failures(events or [], node_id):
        return "changes_required"
    return "pass"


def _paused(events) -> bool:
    for event in reversed(events):
        if event.kind == "uc_paused":
            return True
        if event.kind == "uc_resumed":
            return False
    return False


def _stopped_nodes(events) -> set[str | None]:
    stopped: set[str | None] = set()
    for event in events:
        payload = _event_payload(event)
        node_id = payload.get("logical_node")
        key = node_id if isinstance(node_id, str) else None
        if event.kind == "uc_stopped":
            stopped.add(key)
        elif event.kind in {"uc_restarted", "uc_resumed"}:
            stopped.discard(key)
    return stopped


def _pending_control(events) -> str | None:
    pending_stops: set[str | None] = set()
    pending_restarts: set[str] = set()
    cancel_pending = False
    for event in events:
        payload = _event_payload(event)
        node_id = payload.get("logical_node")
        scope = node_id if isinstance(node_id, str) else None
        if event.kind == "uc_stop_pending":
            pending_stops.add(scope)
        elif event.kind == "uc_restart_pending" and isinstance(payload.get("task_id"), str):
            pending_restarts.add(payload["task_id"])
        elif event.kind == "uc_cancel_pending":
            cancel_pending = True

        elif event.kind == "uc_stopped":
            if scope is None:
                pending_stops.clear()
            else:
                pending_stops.discard(scope)
        elif event.kind == "uc_terminal":
            pending_stops.clear()
            pending_restarts.clear()
            cancel_pending = False
        elif event.kind == "uc_attempt_restarted" and isinstance(payload.get("task_id"), str):
            pending_restarts.discard(payload["task_id"])
    if cancel_pending:
        return "CANCEL_PENDING"
    if pending_restarts:
        return "RESTART_PENDING"
    return "STOP_PENDING" if pending_stops else None


def _pending_control_request(events) -> tuple[str, str | None] | None:
    pending_stops: set[str | None] = set()
    pending_restarts: set[str] = set()
    cancel_pending = False
    for event in events:
        payload = _event_payload(event)
        node_id = payload.get("logical_node")
        scope = node_id if isinstance(node_id, str) else None
        if event.kind == "uc_stop_pending":
            pending_stops.add(scope)
        elif event.kind == "uc_restart_pending" and isinstance(payload.get("task_id"), str):
            pending_restarts.add(payload["task_id"])
        elif event.kind == "uc_cancel_pending":
            cancel_pending = True
        elif event.kind == "uc_stopped":
            pending_stops.clear() if scope is None else pending_stops.discard(scope)
        elif event.kind == "uc_attempt_restarted" and isinstance(payload.get("task_id"), str):
            pending_restarts.discard(payload["task_id"])
        elif event.kind == "uc_terminal":
            pending_stops.clear()
            pending_restarts.clear()
            cancel_pending = False
    if cancel_pending:
        return "cancel", None
    if pending_restarts:
        return "restart", sorted(pending_restarts)[0]
    if pending_stops:
        scope = sorted(pending_stops, key=lambda value: "" if value is None else value)[0]
        return "stop", scope
    return None


def _cancellation_requested(events) -> bool:
    return any(event.kind == "uc_cancel_requested" for event in events) and _terminal_event(events) is None


def _approved_nodes(events) -> set[str]:
    return {
        _event_payload(event).get("logical_node")
        for event in events
        if event.kind == "uc_approved" and _event_payload(event).get("logical_node")
    }


def _pause_held_tasks(events) -> set[str]:
    held: set[str] = set()
    for event in events:
        payload = _event_payload(event)
        if event.kind == "uc_pause_held" and payload.get("task_id"):
            held.add(payload["task_id"])
        elif event.kind == "uc_pause_released" and payload.get("task_id"):
            held.discard(payload["task_id"])
    return held


def _stop_held_tasks(events, node_id: str | None = None) -> dict[str, str | None]:
    held: dict[str, str | None] = {}
    for event in events:
        payload = _event_payload(event)
        held_node = payload.get("logical_node")
        if event.kind == "uc_stop_held" and payload.get("task_id"):
            if node_id is None or held_node == node_id:
                held[payload["task_id"]] = payload.get("assignee")
        elif event.kind == "uc_stop_released" and payload.get("task_id"):
            held.pop(payload["task_id"], None)
    return held


def _result_view(rows_by_logical: dict[str, list[Any]], events=None) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for node_id, physical in rows_by_logical.items():
        done = [row for row in physical if row["status"] == "done"]
        if not done:
            continue
        row = done[-1]
        uc = _metadata(row).get("ultracode", {})
        if not isinstance(uc, dict):
            continue
        results[node_id] = {
            "task_id": row["id"],
            "verdict": uc.get("verdict"),
            "outputs": uc.get("outputs", {}),
            "output_digest": uc.get("output_digest"),
            "artifact_digests": uc.get("artifact_digests", {}),
        }
    for node_id in _dynamic_done_nodes(events or []):
        payload = _dynamic_result(events, node_id)
        if payload is not None:
            outputs = payload.get("outputs", {})
            results[node_id] = {
                "task_id": None,
                "verdict": _dynamic_verdict(
                    payload, rows_by_logical.get(node_id, []), events, node_id
                ),
                "outputs": outputs,
                "output_digest": payload.get("output_digest"),
                "artifact_digests": {},
            }
    return results


def _terminal_result(spec: dict[str, Any], rows_by_logical, events=None) -> dict[str, Any] | None:
    terminal_return = spec.get("return")
    if terminal_return:
        logical_node = terminal_return["node"]
    else:
        dependencies = {
            dependency
            for node in spec["nodes"]
            for dependency in node.get("needs", [])
        }
        sinks = [node["id"] for node in spec["nodes"] if node["id"] not in dependencies]
        if len(sinks) != 1:
            return None
        logical_node = sinks[0]

    dynamic = _dynamic_result(events, logical_node)
    if dynamic is not None:
        outputs = dynamic.get("outputs", {})
        if not isinstance(outputs, dict) or not dynamic.get("output_digest"):
            return None
        result = {
            "logical_node": logical_node,
            "task_id": None,
            "verdict": _dynamic_verdict(
                dynamic, rows_by_logical.get(logical_node, []), events, logical_node
            ),
            "summary": f"{logical_node} returned durable dynamic output",
            "output_digest": dynamic["output_digest"],
        }
        if terminal_return:
            if terminal_return["field"] not in outputs:
                return None
            result["return_value"] = outputs[terminal_return["field"]]
        return result

    done = [row for row in rows_by_logical.get(logical_node, []) if row["status"] == "done"]
    if not done:
        return None
    row = done[-1]
    completion = _metadata(row).get("ultracode")
    if not isinstance(completion, dict) or not completion.get("output_digest"):
        return None
    summary = next(
        (line.strip() for line in str(row["summary"] or "").splitlines() if line.strip()),
        "",
    )[:400]
    result = {
        "logical_node": logical_node,
        "task_id": row["id"],
        "verdict": completion.get("verdict"),
        "summary": summary,
        "output_digest": completion["output_digest"],
    }
    if terminal_return:
        outputs = completion.get("outputs", {})
        if terminal_return["field"] not in outputs:
            return None
        result["return_value"] = outputs[terminal_return["field"]]
    return result


def _append_terminal(
    conn,
    workflow_id: str,
    status: str,
    reason: str,
    *,
    logical_node: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {"status": status, "reason": reason}
    if logical_node:
        payload["logical_node"] = logical_node
    if details:
        payload.update(details)
    _append_uc_event(conn, workflow_id, "uc_terminal", payload)


def _append_reconcile_error(conn, workflow_id: str, exc: WorkflowError, *, node_id: str | None = None) -> None:
    payload: dict[str, Any] = {"reason": str(exc)}
    if node_id is not None:
        payload["logical_node"] = node_id
    if any(
        event.kind == "uc_reconcile_error" and _event_payload(event) == payload
        for event in _list_uc_events(conn, workflow_id)
    ):
        return
    _append_uc_event(conn, workflow_id, "uc_reconcile_error", payload)
    _append_terminal(conn, workflow_id, "BLOCKED", str(exc), logical_node=node_id)


def _node_outputs(rows_by_logical: dict[str, list[Any]], node_id: str, events=None) -> dict[str, Any]:
    dynamic = _dynamic_result(events, node_id)
    if dynamic is not None:
        outputs = dynamic.get("outputs")
        return outputs if isinstance(outputs, dict) else {}
    done = [row for row in rows_by_logical.get(node_id, []) if row["status"] == "done"]
    if not done:
        return {}
    uc = _metadata(done[-1]).get("ultracode", {})
    return uc.get("outputs", {}) if isinstance(uc.get("outputs"), dict) else {}


def _required_node_outputs(
    rows_by_logical: dict[str, list[Any]], node_id: str, field: str, events=None
) -> dict[str, Any]:
    outputs = _node_outputs(rows_by_logical, node_id, events)
    if field not in outputs:
        raise WorkflowError(f"required output unavailable: {node_id}.{field}")
    return outputs


def _node_output_digest(rows_by_logical: dict[str, list[Any]], node_id: str, events=None) -> str | None:
    dynamic = _dynamic_result(events, node_id)
    if dynamic is not None:
        value = dynamic.get("output_digest")
        return value if isinstance(value, str) else None
    done = [row for row in rows_by_logical.get(node_id, []) if row["status"] == "done"]
    if not done:
        return None
    value = _metadata(done[-1]).get("ultracode", {}).get("output_digest")
    return value if isinstance(value, str) else None


def _condition_matches(condition: dict[str, Any], outputs: dict[str, Any]) -> bool:
    present = condition["field"] in outputs
    value = outputs.get(condition["field"])
    if "equals" in condition:
        return present and value == condition["equals"]
    if "in" in condition:
        return present and value in condition["in"]
    return present is condition["exists"]


def _resolve_prompt(
    prompt: str,
    request: str,
    rows_by_logical: dict[str, list[Any]],
    events=None,
    *,
    arguments: object | None = None,
    dynamic_values: dict[str, str] | None = None,
) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group(2) is not None:
            return _restore_bound_literal(match.group(2))
        if match.group(1) == "request":
            return request
        node_ref = REF_RE.fullmatch(match.group(0))
        if node_ref is not None:
            source, field = node_ref.groups()
            outputs = _required_node_outputs(rows_by_logical, source, field, events)
            value = outputs[field]
            return value if isinstance(value, str) else _exact_json(value)
        argument_ref = ARG_REF_RE.fullmatch(match.group(0))
        if argument_ref is not None:
            name = argument_ref.group(1)
            if name is None:
                value = {} if arguments is None else arguments
            elif not isinstance(arguments, dict) or name not in arguments:
                raise WorkflowError(f"workflow argument {name} has no value")
            else:
                value = arguments[name]
            return value if isinstance(value, str) else _exact_json(value)
        if dynamic_values is not None and match.group(1) in dynamic_values:
            return dynamic_values[match.group(1)]
        raise WorkflowError(f"unresolved prompt reference: {match.group(1)}")

    return PROMPT_TOKEN_RE.sub(replace, prompt)


def _allowed_tools(node: dict[str, Any]) -> list[str]:
    return sorted(set(node.get("tools", MODE_TOOLS[node["mode"]])) | CONTROL_TOOLS)


def _materialize_task(
    conn,
    *,
    workflow_id: str,
    root,
    spec: dict[str, Any],
    node: dict[str, Any],
    rows_by_logical: dict[str, list[Any]],
    events=None,
    iteration: int = 0,
    physical_node: str | None = None,
    parent_rows_override: list[Any] | None = None,
    prompt_resolved: bool = False,
) -> str:
    kb = _kanban()
    physical = physical_node or f"{node['id']}.{iteration}"
    parent_rows = list(parent_rows_override or [])
    dynamic_parent_outputs: list[dict[str, Any]] = []
    if parent_rows_override is None:
        for parent in node.get("needs", []):
            done = [row for row in rows_by_logical.get(parent, []) if row["status"] == "done"]
            dynamic = _dynamic_result(events, parent)
            if dynamic is not None:
                parent_rows.extend(done)
                evidence = {
                    "logical_node": parent,
                    "output_digest": dynamic.get("output_digest"),
                }
                failed_task_ids = _dynamic_failure_task_ids(events, parent)
                if failed_task_ids:
                    evidence["failed_task_ids"] = failed_task_ids
                dynamic_parent_outputs.append(evidence)
            elif done:
                parent_rows.append(done[-1])
    prompt = (
        node["prompt"]
        if prompt_resolved
        else _resolve_prompt(
            node["prompt"],
            spec["request"],
            rows_by_logical,
            events,
            arguments=spec.get("_arguments", {}),
        )
    )
    max_context_chars = int(node.get("max_context_chars", 50_000))
    input_data = {
        "spec_digest": digest(spec),
        "logical_node": node["id"],
        "physical_node": physical,
        "iteration": iteration,
        "prompt": prompt,
        "parent_outputs": [
            {
                "task_id": row["id"],
                "output_digest": _metadata(row).get("ultracode", {}).get("output_digest"),
                "candidate_revision": _metadata(row).get("ultracode", {}).get("candidate_revision"),
            }
            for row in parent_rows
        ] + dynamic_parent_outputs,
    }
    input_digest = digest(input_data)
    key = f"ultracode:{workflow_id}:{node['id']}:{iteration}:{input_digest}"
    existing = next(
        (
            task
            for task in kb.list_tasks(conn)
            if task.idempotency_key == key
        ),
        None,
    )
    if existing:
        return existing.id
    reserved_launches = _agent_attempts(node)
    _require_launch_capacity(conn, workflow_id, spec, reserved_launches, events=events)
    runtime_cap = int(node["max_runtime_seconds"])
    packet = {
        "ultracode": {
            "workflow_id": workflow_id,
            "logical_node": node["id"],
            "physical_node": physical,
            "iteration": iteration,
            "input_digest": input_digest,
            "spec_digest": digest(spec),
        },
        "request": spec["request"],
        "prompt": prompt,
        "mode": node["mode"],
        "declared_outputs": node["outputs"],
        "approval": node.get("approval", "none"),
        "risk": node.get("risk"),
        "approval_scope": node.get("approval_scope"),
        "parents": [row["id"] for row in parent_rows],
        "dynamic_parent_outputs": dynamic_parent_outputs,
        "execution": {
            "allowed_tools": _allowed_tools(node),
            "reserved_launches": reserved_launches,
            "max_context_chars": max_context_chars,
            "max_tokens": int(node.get("max_tokens", 200_000)),
            "context_digest": digest({"prompt": prompt, "parents": input_data["parent_outputs"]}),
        },
        "completion": (
            "Call ultracode_node(action='complete'|'block', args=...). "
            "If ultracode_node is not exposed by the active model runtime, use "
            "kanban_complete(summary=..., metadata={'ultracode_submission': "
            "{'verdict': ..., 'outputs': {...}, 'artifacts': [...]}}) or "
            "kanban_block(reason=..., kind=...); the plugin bridge owns the transition. "
            "If neither bridge is available, return only the equivalent JSON object with "
            "verdict, summary, outputs, and artifacts; the app-server hook adopts it."
        ),
    }
    estimated_input_tokens = max(1, (len(_exact_json(packet).encode()) + 3) // 4)
    packet["execution"]["estimated_input_tokens"] = estimated_input_tokens
    advisories = []
    if len(prompt) > max_context_chars:
        advisories.append(
            {
                "kind": "context_size",
                "observed_chars": len(prompt),
                "advisory_chars": max_context_chars,
            }
        )
    if estimated_input_tokens > packet["execution"]["max_tokens"]:
        advisories.append(
            {
                "kind": "token_estimate",
                "estimated_tokens": estimated_input_tokens,
                "advisory_tokens": packet["execution"]["max_tokens"],
            }
        )
    packet["execution"]["advisories"] = advisories
    packet_json = _exact_json(packet)
    workspace = node.get("workspace", {"kind": "scratch"})
    task_id = kb.create_task(
        conn,
        title=f"[UC {workflow_id}] {physical}",
        body=packet_json,
        assignee=node["profile"],
        parents=[row["id"] for row in parent_rows],
        created_by="gpt56-ultracode-runtime",
        workspace_kind=workspace["kind"],
        workspace_path=workspace.get("path"),
        idempotency_key=key,
        max_runtime_seconds=runtime_cap,
        skills=node.get("skills", []),
        max_retries=node.get("max_retries", 0),
        goal_mode=node.get("goal_mode", False),
        goal_max_turns=node.get("goal_max_turns"),
    )
    _append_uc_event(
        conn,
        workflow_id,
        "uc_node_materialized",
        {
            "logical_node": node["id"],
            "physical_node": physical,
            "iteration": iteration,
            "task_id": task_id,
            "input_digest": input_digest,
            "profile": node["profile"],
        },
    )
    return task_id


def _loop_agent(node: dict[str, Any], part: str, *, needs: list[str]) -> dict[str, Any]:
    return {"id": node["id"], "kind": "task", "needs": needs, **node[part]}


def _loop_artifact_progress(node: dict[str, Any], row) -> dict[str, dict[str, str]]:
    metadata = _metadata(row).get("ultracode", {})
    outputs = metadata.get("outputs", {})
    artifact_digests = metadata.get("artifact_digests", {})
    verified: dict[str, dict[str, str]] = {}
    for output_key in node.get("progress_artifacts", []):
        artifact = outputs.get(output_key)
        if not isinstance(artifact, str) or not artifact:
            raise WorkflowError(
                f"loop {node['id']} progress artifact output {output_key} is missing"
            )
        resolved = str(Path(artifact).expanduser().resolve())
        artifact_digest = artifact_digests.get(resolved)
        if not isinstance(artifact_digest, str) or not artifact_digest.startswith("sha256:"):
            raise WorkflowError(
                f"loop {node['id']} progress artifact {output_key} lacks a runtime digest"
            )
        verified[output_key] = {"path": resolved, "digest": artifact_digest}
    return verified


def _advance_loop(
    conn,
    *,
    workflow_id: str,
    root,
    spec: dict[str, Any],
    node: dict[str, Any],
    rows_by_logical: dict[str, list[Any]],
    events,
) -> str:
    """Advance one bounded loop edge. Returns progress, waiting, or terminal."""
    def resolved_agent(part: str, *, needs: list[str], previous: dict[str, Any] | None):
        agent = _loop_agent(node, part, needs=needs)
        agent["prompt"] = _resolve_prompt(
            agent["prompt"],
            spec["request"],
            rows_by_logical,
            events,
            arguments=spec.get("_arguments", {}),
            dynamic_values={"previous": _exact_json(previous)},
        )
        return agent

    rows = rows_by_logical.get(node["id"], [])
    if not rows:
        _materialize_task(
            conn,
            workflow_id=workflow_id,
            root=root,
            spec=spec,
            node=resolved_agent(
                "check",
                needs=list(node.get("needs", [])),
                previous=None,
            ),
            rows_by_logical=rows_by_logical,
            events=events,
            physical_node=f"{node['id']}.check.0",
            prompt_resolved=True,
        )
        return "progress"
    latest = rows[-1]
    if latest["status"] != "done":
        return "waiting"
    identity = _packet(latest)["ultracode"]
    physical_node = identity["physical_node"]
    iteration = int(identity["iteration"])
    outputs = _metadata(latest).get("ultracode", {}).get("outputs", {})
    if not isinstance(outputs, dict):
        outputs = {}

    if physical_node == f"{node['id']}.check.{iteration}":
        until = node["until"]
        if outputs.get(until["field"]) == until["equals"]:
            _append_uc_event(
                conn,
                workflow_id,
                "uc_loop_passed",
                {
                    "logical_node": node["id"],
                    "iteration": iteration,
                    "task_id": latest["id"],
                    "completed_at": latest["completed_at"],
                    "output_digest": _metadata(latest).get("ultracode", {}).get("output_digest"),
                },
            )
            return "progress"
        _materialize_task(
            conn,
            workflow_id=workflow_id,
            root=root,
            spec=spec,
            node=resolved_agent("fix", needs=[], previous=outputs),
            rows_by_logical=rows_by_logical,
            physical_node=f"{node['id']}.fix.{iteration}",
            iteration=iteration,
            parent_rows_override=[latest],
            prompt_resolved=True,
        )
        return "progress"

    if physical_node != f"{node['id']}.fix.{iteration}":
        raise WorkflowError(f"unexpected loop physical node: {physical_node}")
    check = next(
        (
            row
            for row in reversed(rows[:-1])
            if _packet(row)["ultracode"]["physical_node"] == f"{node['id']}.check.{iteration}"
            and int(_packet(row)["ultracode"]["iteration"]) == iteration
        ),
        None,
    )
    if check is None:
        raise WorkflowError(f"loop {node['id']} fix has no matching check")
    check_outputs = _metadata(check).get("ultracode", {}).get("outputs", {})
    progress_key = node["progress_key"]
    progress_artifacts = node.get("progress_artifacts", [])
    artifact_identity_changed = False
    if progress_artifacts:
        before_artifacts = _loop_artifact_progress(node, check)
        after_artifacts = _loop_artifact_progress(node, latest)
        artifact_identity_changed = any(
            before_artifacts[key]["path"] != after_artifacts[key]["path"]
            for key in progress_artifacts
        )
        before = digest({"artifacts": before_artifacts})
        after = digest({"artifacts": after_artifacts})
    else:
        before = digest({"progress": check_outputs.get(progress_key)})
        after = digest({"progress": outputs.get(progress_key)})
    no_progress = artifact_identity_changed or before == after
    prior_no_progress = _loop_no_progress_rounds(
        _list_uc_events(conn, workflow_id), node["id"]
    )
    if artifact_identity_changed or (
        no_progress and prior_no_progress and prior_no_progress[-1].get("iteration") == iteration - 1
    ):
        _append_terminal(
            conn,
            workflow_id,
            "NO_PROGRESS",
            (
                "fix substituted a progress artifact path"
                if artifact_identity_changed
                else "fix produced no verified progress"
            ),
            logical_node=node["id"],
            details={
                "iteration": iteration,
                "progress_key": progress_key,
                "before_digest": before,
                "after_digest": after,
                "check_task_id": check["id"],
                "fix_task_id": latest["id"],
            },
        )
        return "terminal"
    if no_progress:
        _append_uc_event(
            conn,
            workflow_id,
            "uc_loop_no_progress_round",
            {
                "logical_node": node["id"],
                "iteration": iteration,
                "before_digest": before,
                "after_digest": after,
            },
        )
    if iteration + 1 >= int(node["max_iterations"]):
        _append_terminal(
            conn,
            workflow_id,
            "SAFETY_CAP",
            "bounded loop exhausted max_iterations",
            logical_node=node["id"],
            details={"iteration": iteration, "task_id": latest["id"]},
        )
        return "terminal"
    _materialize_task(
        conn,
        workflow_id=workflow_id,
        root=root,
        spec=spec,
        node=resolved_agent("check", needs=[], previous=outputs),
        rows_by_logical=rows_by_logical,
        physical_node=f"{node['id']}.check.{iteration + 1}",
        iteration=iteration + 1,
        parent_rows_override=[latest],
        prompt_resolved=True,
    )
    return "progress"


def _dynamic_items(
    node: dict[str, Any],
    rows_by_logical: dict[str, list[Any]],
    events,
) -> list[Any]:
    source = node["items"]
    items = _required_node_outputs(
        rows_by_logical,
        source["node"],
        source["field"],
        events,
    )[source["field"]]
    if not isinstance(items, list):
        raise BudgetExhausted(f"node {node['id']} dynamic source is not a list")
    if len(items) > int(node["max_items"]):
        raise BudgetExhausted(
            f"node {node['id']} produced {len(items)} items above max_items {node['max_items']}"
        )
    canonical_json(items)
    return items


def _dynamic_values(*, item: Any, index: int, previous: dict[str, Any] | None) -> dict[str, str]:
    return {
        "item": item if isinstance(item, str) else _exact_json(item),
        "index": str(index),
        "previous": _exact_json(previous),
    }


def _dynamic_agent(
    node: dict[str, Any],
    template: dict[str, Any],
    *,
    prompt: str,
) -> dict[str, Any]:
    return {
        "id": node["id"],
        "kind": "task",
        "needs": list(node.get("needs", [])),
        **template,
        "prompt": prompt,
    }


def _dynamic_rows_by_physical(rows: list[Any]) -> dict[str, Any]:
    return {_packet(row)["ultracode"]["physical_node"]: row for row in rows}


def _dynamic_failures(events, node_id: str) -> dict[int, dict[str, Any]]:
    failures = {}
    for event in events:
        payload = _event_payload(event)
        if event.kind == "uc_resume_invalidated":
            invalidated = set(payload.get("task_ids", []))
            failures = {
                index: failure
                for index, failure in failures.items()
                if failure.get("task_id") not in invalidated
            }
            continue
        if event.kind != "uc_dynamic_item_failed":
            continue
        index = payload.get("index")
        if payload.get("logical_node") == node_id and isinstance(index, int):
            failures[index] = payload
    return failures


def _dynamic_failure_task_ids(events, node_id: str) -> list[str]:
    return [
        payload["task_id"]
        for _, payload in sorted(_dynamic_failures(events or [], node_id).items())
        if isinstance(payload.get("task_id"), str)
    ]


def _task_block_reason(conn, task_id: str) -> str:
    for event in reversed(_kanban().list_events(conn, task_id)):
        if event.kind == "blocked":
            reason = _event_payload(event).get("reason")
            if isinstance(reason, str) and reason:
                return reason
    return "dynamic item blocked"


def _record_dynamic_failure(
    conn,
    *,
    workflow_id: str,
    node_id: str,
    index: int,
    row,
) -> bool:
    reason = _task_block_reason(conn, row["id"])
    redacted_payload = _redact(
        {"logical_node": node_id, "index": index, "task_id": row["id"], "reason": reason}
    )
    assert isinstance(redacted_payload, dict)
    payload: dict[str, Any] = redacted_payload
    if row["status"] == "archived":
        _append_uc_event(conn, workflow_id, "uc_dynamic_item_failed", payload)
        return True
    if row["status"] != "blocked":
        return False

    kb = _kanban()
    current = kb.get_task(conn, row["id"])
    if current is None or current.status != "blocked":
        return False
    kb.archive_task(conn, row["id"])
    _append_uc_event(conn, workflow_id, "uc_dynamic_item_failed", payload)
    return True


def _finish_dynamic(
    conn,
    *,
    workflow_id: str,
    node: dict[str, Any],
    items: list[Any],
    rows_by_physical: dict[str, Any],
    events,
    completed_at: int | None = None,
) -> str:
    final_stage = len(node.get("stages", [])) - 1
    failures = _dynamic_failures(events, node["id"])
    results = []
    verdicts = []
    for index in range(len(items)):
        if index in failures:
            if node["kind"] == "pipeline":
                for stage_index in range(len(node["stages"])):
                    verdicts.extend(
                        _row_verdicts(
                            rows_by_physical.get(
                                f"{node['id']}.stage.{stage_index}.item.{index}"
                            )
                        )
                    )
            verdicts.append("changes_required")
            results.append({"error": failures[index]["reason"]})
            continue
        physical = (
            f"{node['id']}.item.{index}"
            if node["kind"] == "map"
            else f"{node['id']}.stage.{final_stage}.item.{index}"
        )
        row = rows_by_physical.get(physical)
        if row is None or row["status"] != "done":
            return "waiting"
        completion = _metadata(row).get("ultracode", {})
        outputs = completion.get("outputs", {})
        results.append(outputs if isinstance(outputs, dict) else {})
        verdict_rows = [row]
        if node["kind"] == "pipeline":
            verdict_rows = [
                rows_by_physical.get(f"{node['id']}.stage.{stage_index}.item.{index}")
                for stage_index in range(len(node["stages"]))
            ]
        for verdict_row in verdict_rows:
            if verdict_row is None or verdict_row["status"] != "done":
                return "waiting"
            verdicts.extend(_row_verdicts(verdict_row))
    aggregate_verdict = next(
        (value for value in verdicts if value.casefold() != "pass"),
        "pass",
    )
    outputs = {"results": results, "verdict": aggregate_verdict}
    try:
        _enforce_json_bounds(
            outputs,
            label="dynamic aggregate outputs",
            max_bytes=MAX_DYNAMIC_OUTPUT_BYTES,
            max_depth=MAX_OUTPUT_DEPTH + 2,
        )
    except WorkflowError as exc:
        raise BudgetExhausted(str(exc)) from exc
    _append_uc_event(
        conn,
        workflow_id,
        "uc_dynamic_done",
        {
            "logical_node": node["id"],
            "count": len(items),
            "verdict": aggregate_verdict,
            "completed_at": completed_at if completed_at is not None else int(time.time()),
            "outputs": outputs,
            "output_digest": digest(outputs),
        },
    )
    return "progress"


def _advance_dynamic(
    conn,
    *,
    workflow_id: str,
    root,
    spec: dict[str, Any],
    node: dict[str, Any],
    rows_by_logical: dict[str, list[Any]],
    events,
) -> str:
    if _dynamic_result(events, node["id"]):
        return "done"
    items = _dynamic_items(node, rows_by_logical, events)
    if not any(
        event.kind == "uc_dynamic_expanded"
        and _event_payload(event).get("logical_node") == node["id"]
        for event in events
    ):
        _append_uc_event(
            conn,
            workflow_id,
            "uc_dynamic_expanded",
            {"logical_node": node["id"], "count": len(items), "items_digest": digest(items)},
        )
    rows = rows_by_logical.get(node["id"], [])
    by_physical = _dynamic_rows_by_physical(rows)
    failures = _dynamic_failures(events, node["id"])

    if node["kind"] == "map":
        for index, item in enumerate(items):
            physical = f"{node['id']}.item.{index}"
            row = by_physical.get(physical)
            if row is not None:
                if (
                    row["status"] in {"blocked", "archived"}
                    and node.get("failure_policy", "fail_fast") == "continue"
                    and index not in failures
                ):
                    recorded = _record_dynamic_failure(
                        conn,
                        workflow_id=workflow_id,
                        node_id=node["id"],
                        index=index,
                        row=row,
                    )
                    return "progress" if recorded else "waiting"
                continue
            template = node["task"]
            _materialize_task(
                conn,
                workflow_id=workflow_id,
                root=root,
                spec=spec,
                node=_dynamic_agent(
                    node,
                    template,
                    prompt=_resolve_prompt(
                        template["prompt"],
                        spec["request"],
                        rows_by_logical,
                        events,
                        arguments=spec.get("_arguments", {}),
                        dynamic_values=_dynamic_values(item=item, index=index, previous=None),
                    ),
                ),
                rows_by_logical=rows_by_logical,
                events=events,
                iteration=index,
                physical_node=physical,
                prompt_resolved=True,
            )
            return "progress"
        return _finish_dynamic(
            conn,
            workflow_id=workflow_id,
            node=node,
            items=items,
            rows_by_physical=by_physical,
            events=events,
        )

    stages = node["stages"]
    for index, item in enumerate(items):
        if index in failures:
            continue
        previous_row = None
        previous_outputs = None
        for stage_index, template in enumerate(stages):
            physical = f"{node['id']}.stage.{stage_index}.item.{index}"
            row = by_physical.get(physical)
            if (
                row is not None
                and row["status"] in {"blocked", "archived"}
                and node.get("failure_policy", "fail_fast") == "continue"
            ):
                recorded = _record_dynamic_failure(
                    conn,
                    workflow_id=workflow_id,
                    node_id=node["id"],
                    index=index,
                    row=row,
                )
                return "progress" if recorded else "waiting"
            if row is None:
                if stage_index and (previous_row is None or previous_row["status"] != "done"):
                    break
                _materialize_task(
                    conn,
                    workflow_id=workflow_id,
                    root=root,
                    spec=spec,
                    node=_dynamic_agent(
                        node,
                        template,
                        prompt=_resolve_prompt(
                            template["prompt"],
                            spec["request"],
                            rows_by_logical,
                            events,
                            arguments=spec.get("_arguments", {}),
                            dynamic_values=_dynamic_values(
                                item=item,
                                index=index,
                                previous=previous_outputs,
                            ),
                        ),
                    ),
                    rows_by_logical=rows_by_logical,
                    events=events,
                    iteration=stage_index * int(node["max_items"]) + index,
                    physical_node=physical,
                    parent_rows_override=[previous_row] if previous_row is not None else None,
                    prompt_resolved=True,
                )
                return "progress"
            previous_row = row
            previous_outputs = _metadata(row).get("ultracode", {}).get("outputs", {})
    return _finish_dynamic(
        conn,
        workflow_id=workflow_id,
        node=node,
        items=items,
        rows_by_physical=by_physical,
        events=events,
    )


def create_workflow(
    spec: object,
    *,
    board: str | None = None,
    profiles: set[str] | None = None,
    ceilings: dict[str, int] | None = None,
) -> dict[str, Any]:
    validated = _bind_arguments(
        validate_spec(spec, profiles=profiles or discover_profiles(), ceilings=ceilings),
        ARGUMENTS_UNSET,
    )
    return _create_bound_workflow(validated, board=board)


def _probe_write_directory(directory: Path, *, label: str) -> None:
    directory = directory.resolve()
    name = f".ultracode-preflight-{os.getpid()}-{time.time_ns()}"
    dir_fd = file_fd = None
    created = False
    try:
        dir_fd = os.open(
            directory,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        file_fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=dir_fd,
        )
        created = True
    except OSError as exc:
        raise WorkflowError(f"{label} is not writable: {directory}: {exc.strerror}") from exc
    finally:
        cleanup_error = None
        if file_fd is not None:
            os.close(file_fd)
        if created and dir_fd is not None:
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError as exc:
                cleanup_error = exc
        if dir_fd is not None:
            os.close(dir_fd)
        if cleanup_error is not None:
            raise WorkflowError(
                f"{label} probe cleanup failed: {directory}: {cleanup_error.strerror}"
            ) from cleanup_error


def _agent_templates(spec: dict[str, Any]):
    for node in spec["nodes"]:
        if node["kind"] == "task":
            agents = [node]
        elif node["kind"] == "loop":
            agents = [node["check"], node["fix"]]
        elif node["kind"] == "map":
            agents = [node["task"]]
        else:
            agents = node["stages"]
        for agent in agents:
            yield agent


def _profile_home(profile: str) -> Path:
    active_home = get_hermes_home().resolve()
    if active_home.parent.name == "profiles":
        default_home = active_home.parent.parent
        profiles_root = active_home.parent
    else:
        default_home = active_home
        profiles_root = active_home / "profiles"
    return default_home if profile == "default" else profiles_root / profile


def _missing_profile_skills(profile: str, skills: list[str]) -> list[str]:
    script = (
        "import json,sys;"
        "from agent.skill_commands import build_preloaded_skills_prompt;"
        "_,_,missing=build_preloaded_skills_prompt(sys.argv[1:]);"
        "print(json.dumps(missing))"
    )
    env = os.environ.copy()
    env["HERMES_HOME"] = str(_profile_home(profile))
    try:
        result = subprocess.run(
            [sys.executable, "-c", script, *skills],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkflowError(f"skill capability preflight failed for profile {profile}: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or "native resolver failed").strip()
        raise WorkflowError(f"skill capability preflight failed for profile {profile}: {detail}")
    try:
        missing = json.loads(result.stdout.strip().splitlines()[-1])
        if not isinstance(missing, list) or not all(isinstance(item, str) for item in missing):
            raise TypeError("expected list[str]")
        return missing
    except (IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise WorkflowError(f"skill capability preflight returned invalid output for profile {profile}") from exc


def _preflight_profile_skills(spec: dict[str, Any]) -> None:
    requested: dict[str, set[str]] = {}
    for agent in _agent_templates(spec):
        if agent.get("skills"):
            requested.setdefault(agent["profile"], set()).update(agent["skills"])
    for profile, skills in sorted(requested.items()):
        missing = _missing_profile_skills(profile, sorted(skills))
        if missing:
            raise WorkflowError(f"profile {profile} is missing skills: {', '.join(missing)}")


def _preflight_worktree_write_capability(spec: dict[str, Any]) -> None:
    workspaces: set[Path] = set()
    for agent in _agent_templates(spec):
        workspace = agent.get("workspace", {"kind": "scratch"})
        if agent["mode"] == "write" and workspace["kind"] == "worktree":
            workspaces.add(Path(workspace["path"]).expanduser())

    for workspace in workspaces:
        anchor = workspace
        while not anchor.exists() and anchor != anchor.parent:
            anchor = anchor.parent
        if not anchor.is_dir():
            anchor = anchor.parent
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(anchor),
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                    "--git-dir",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkflowError(f"worktree capability unavailable for {workspace}: {exc}") from exc
        paths = [Path(line) for line in result.stdout.splitlines() if line.strip()]
        if result.returncode or len(paths) != 2:
            detail = (result.stderr or result.stdout or "not a git repository").strip()
            raise WorkflowError(f"worktree capability unavailable for {workspace}: {detail}")
        _probe_write_directory(anchor, label="worktree workspace")
        for admin in set(paths):
            _probe_write_directory(admin, label="git admin directory")


def _create_bound_workflow(validated: dict[str, Any], *, board: str | None = None) -> dict[str, Any]:
    _preflight_profile_skills(validated)
    _preflight_worktree_write_capability(validated)
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        workflow_id = kb.create_task(
            conn,
            title=f"[UC] {validated['name']}",
            body=_exact_json(validated),
            assignee=None,
            created_by="gpt56-ultracode-runtime",
            initial_status="running",
        )
        if not kb.block_task(
            conn,
            workflow_id,
            reason="Ultracode control-plane root; use ultracode_workflow to control this run",
            kind="needs_input",
        ):
            raise WorkflowError("failed to hold the Ultracode control-plane root")
        _append_uc_event(
            conn,
            workflow_id,
            "uc_created",
            {"schema": SCHEMA_VERSION, "spec_digest": digest(validated), "status": "RUNNING"},
        )
    finally:
        conn.close()
    return reconcile(workflow_id, board=board)


def start_workflow(
    spec: object | None = None,
    *,
    saved_name: str | None = None,
    saved_scope: str | None = None,
    approval_token: str,
    arguments: object = ARGUMENTS_UNSET,
    board: str | None = None,
    profiles: set[str] | None = None,
    ceilings: dict[str, int] | None = None,
) -> dict[str, Any]:
    if (spec is None) == (saved_name is None):
        raise WorkflowError("start requires exactly one of spec or saved_name")
    source = load_workflow(saved_name, scope=saved_scope)["spec"] if saved_name else spec
    validated = validate_spec(source, profiles=profiles or discover_profiles(), ceilings=ceilings)
    bound = _bind_arguments(validated, arguments)
    if approval_token != digest(bound):
        raise WorkflowError("approval token does not match the immutable workflow preview")
    result = _create_bound_workflow(bound, board=board)
    result["background_handoff"] = watch_handoff(result["workflow_id"], board=board)
    return result


def watch_handoff(workflow_id: str, *, board: str | None = None) -> dict[str, Any]:
    argv = ["hermes", "ultracode", "watch", workflow_id]
    if board:
        argv.extend(["--board", board])
    return {
        "argv": argv,
        "terminal": {"background": True, "notify_on_complete": True},
        "return_now": True,
    }


def status_workflow(workflow_id: str, *, board: str | None = None) -> dict[str, Any]:
    for _ in range(2):
        revision = _status_revision(workflow_id, board=board)
        status = _status_workflow_unlocked(workflow_id, board=board)
        if revision == _status_revision(workflow_id, board=board):
            return status
    return _status_workflow_unlocked(workflow_id, board=board)


def _status_revision(workflow_id: str, *, board: str | None = None) -> tuple[Any, ...]:
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        events = _list_uc_events(conn, workflow_id)
        prefix = f"ultracode:{workflow_id}:"
        tasks = [
            task
            for task in kb.list_tasks(conn, include_archived=True, order_by="created-desc")
            if (task.idempotency_key or "").startswith(prefix)
        ]
        return (
            events[-1].id if events else None,
            tuple(
                sorted(
                    (task.id, task.status, task.current_run_id, task.claim_lock, task.worker_pid)
                    for task in tasks
                )
            ),
        )
    finally:
        conn.close()


def _status_workflow_unlocked(workflow_id: str, *, board: str | None = None) -> dict[str, Any]:
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        root, spec, events = _load_root(conn, workflow_id)
        rows = _managed_rows(conn, workflow_id)
        rows_by_logical = _by_logical(rows)
        continued_dynamic_nodes = {
            node["id"]
            for node in spec["nodes"]
            if node["kind"] in {"map", "pipeline"}
            and node.get("failure_policy") == "continue"
        }
        unreconciled_continue_block = any(
            row["status"] == "blocked"
            and _packet(row)["ultracode"]["logical_node"] in continued_dynamic_nodes
            for row in rows
        )
        skipped = _skipped(events)
        passed_loops = _loop_passed(events)
        dynamic_done = _dynamic_done_nodes(events)
        paused = _paused(events)
        stopped_nodes = _stopped_nodes(events)
        stop_held = _stop_held_tasks(events)
        approved = _approved_nodes(events)
        terminal = _terminal_event(events)
        root_done_without_terminal = root.status == "done" and terminal is None
        pending_control = _pending_control(events)
        logical: dict[str, str] = {}
        for node in spec["nodes"]:
            node_id = node["id"]
            physical = rows_by_logical.get(node_id, [])
            if node_id in skipped:
                logical[node_id] = "skipped"
            elif node["kind"] == "loop" and node_id in passed_loops:
                logical[node_id] = "done"
            elif node["kind"] in {"map", "pipeline"} and node_id in dynamic_done:
                logical[node_id] = "done"
            elif terminal and terminal.get("logical_node") == node_id:
                logical[node_id] = str(terminal.get("status", "blocked")).lower()
            elif node["kind"] == "task" and any(row["status"] == "done" for row in physical):
                logical[node_id] = "done"
            elif terminal and str(terminal.get("status", "")).upper() == "CANCELLED":
                logical[node_id] = "cancelled"
            elif None in stopped_nodes or node_id in stopped_nodes:
                logical[node_id] = "stopped" if physical else "pending"
            elif physical:
                logical[node_id] = physical[-1]["status"]
            else:
                logical[node_id] = "pending"
        if terminal:
            status = str(terminal.get("status") or "BLOCKED").upper()
        elif pending_control:
            status = pending_control
        elif root.status == "done":
            status = "RUNNING"
        elif paused:
            status = "PAUSED"
        elif None in stopped_nodes:
            status = "STOPPED"
        elif any(
            row["status"] == "blocked"
            and _packet(row)["ultracode"]["logical_node"] not in continued_dynamic_nodes
            for row in rows
        ):
            status = "BLOCKED"
        else:
            waiting = any(
                node["kind"] == "task"
                and node.get("approval") == "required"
                and node["id"] not in approved
                and logical[node["id"]] == "pending"
                and all(logical[parent] in {"done", "skipped"} for parent in node.get("needs", []))
                for node in spec["nodes"]
            )
            status = "WAITING_APPROVAL" if waiting else "RUNNING"
        actionable = sum(row["status"] in {"ready", "running", "todo"} for row in rows)
        results = _result_view(rows_by_logical, events)
        terminal_at = terminal.get("at") if terminal else None
        elapsed_until = terminal_at if isinstance(terminal_at, int) else int(time.time())
        elapsed_seconds = max(0, elapsed_until - int(root.created_at))
        logical_complete_without_terminal = terminal is None and all(
            value in {"done", "skipped"} for value in logical.values()
        )
        return {
            "workflow_id": workflow_id,
            "name": spec["name"],
            "schema": spec["schema"],
            "spec_digest": digest(spec),
            "size_guideline": spec.get("size_guideline", "medium"),
            "status": status,
            "root_status": root.status,
            "nodes": logical,
            "progress": {
                "done": sum(value in {"done", "skipped"} for value in logical.values()),
                "total": len(logical),
            },
            "results": results,
            "terminal_result": _terminal_result(spec, rows_by_logical, events),
            "physical": [
                {
                    "task_id": row["id"],
                    "status": row["status"],
                    "assignee": row["assignee"],
                    **_packet(row)["ultracode"],
                }
                for row in rows
            ],
            "budget": spec["budget"],
            "usage": _usage_view(events),
            "advisories": _status_advisories(spec, rows, events, elapsed_seconds),
            "actionable_count": actionable,
            "stopped_task_ids": sorted(stop_held),
            "terminal": terminal,
            "latest_event_id": events[-1].id if events else 0,
            "elapsed_seconds": elapsed_seconds,
            "reconcile_needed": root_done_without_terminal
            or unreconciled_continue_block
            or pending_control is not None
            or logical_complete_without_terminal
            or any(value == "pending" for value in logical.values()),
        }
    finally:
        conn.close()


def wait_for_workflow(
    workflow_id: str,
    *,
    board: str | None = None,
    interval_seconds: float = 1.0,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Wait outside the conversation and return one compact wake-up event."""
    if (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, (int, float))
        or not math.isfinite(interval_seconds)
        or interval_seconds <= 0
    ):
        raise WorkflowError("interval_seconds must be positive and finite")
    if timeout_seconds is not None and (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise WorkflowError("timeout_seconds must be positive and finite")

    status = status_workflow(workflow_id, board=board)
    deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None

    while True:
        state = str(status["status"])
        deadline_reached = deadline is not None and time.monotonic() >= deadline
        if state in FINAL_STATUSES | ATTENTION_STATUSES or deadline_reached:
            attention = None
            if state in ATTENTION_STATUSES:
                attention = {"kind": "workflow_attention", "reason": state}
            elif deadline_reached and state not in FINAL_STATUSES:
                attention = {
                    "kind": "watch_timeout",
                    "reason": f"watch deadline reached while workflow remains {state}",
                }
            terminal = status["terminal"]
            if isinstance(terminal, dict):
                terminal = {
                    key: terminal[key]
                    for key in ("status", "reason", "logical_node")
                    if key in terminal
                }
                if isinstance(terminal.get("reason"), str):
                    terminal["reason"] = terminal["reason"][:256]
            terminal_result = status["terminal_result"] if state in FINAL_STATUSES else None
            result_ref = None
            if isinstance(terminal_result, dict):
                has_return = "return_value" in terminal_result
                terminal_result = {
                    key: terminal_result[key]
                    for key in ("logical_node", "task_id", "verdict", "summary", "output_digest")
                    if key in terminal_result
                }
                if isinstance(terminal_result.get("verdict"), str):
                    terminal_result["verdict"] = terminal_result["verdict"][:256]
                if has_return:
                    result_ref = {
                        "action": "status",
                        "workflow_id": workflow_id,
                        "path": TERMINAL_RETURN_PATH,
                    }
                    if board is not None:
                        result_ref["board"] = board
            payload = {
                "workflow_id": workflow_id,
                "watch_status": "terminal" if state in FINAL_STATUSES else "attention",
                "status": state,
                "progress": status["progress"],
                "latest_event_id": status["latest_event_id"],
                "terminal": terminal,
                "result": terminal_result,
                "attention": attention,
            }
            if result_ref is not None:
                payload["result_ref"] = result_ref
            notification = _redact(payload)
            assert isinstance(notification, dict)
            return notification
        time.sleep(interval_seconds)
        status = status_workflow(workflow_id, board=board)
        if status.get("reconcile_needed"):
            status = reconcile(workflow_id, board=board)


def lifecycle_observe(task_id: str = "", board: str | None = None, **event: Any) -> dict[str, Any]:
    """Advance managed runs after committed Kanban lifecycle transitions."""
    if not task_id:
        return {"managed": False}
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            return {"managed": False}
        identity = json.loads(task.body or "").get("ultracode", {})
        workflow_id = identity.get("workflow_id")
        if not isinstance(workflow_id, str):
            return {"managed": False}
    finally:
        conn.close()
    result = reconcile(workflow_id, board=board)
    conn = kb.connect(board=board)
    try:
        _append_uc_event(
            conn,
            workflow_id,
            "uc_background_event",
            {
                "task_id": task_id,
                "logical_node": identity.get("logical_node"),
                "physical_node": identity.get("physical_node"),
                "status": result["status"],
                "event": event,
            },
        )
    finally:
        conn.close()
    return _redact({"managed": True, **identity, "task_id": task_id, "event": event, **result})


def workflow_events(
    workflow_id: str,
    *,
    after_id: int = 0,
    limit: int = 100,
    board: str | None = None,
) -> list[dict[str, Any]]:
    if isinstance(after_id, bool) or not isinstance(after_id, int) or after_id < 0:
        raise WorkflowError("after_id must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise WorkflowError("event limit must be between 1 and 500")
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        _load_root(conn, workflow_id)
        events = [event for event in _list_uc_events(conn, workflow_id) if event.id > after_id][-limit:]
        return [
            {
                "id": event.id,
                "kind": event.kind,
                "payload": _event_payload(event),
                "created_at": event.created_at,
                "run_id": event.run_id,
            }
            for event in events
        ]
    finally:
        conn.close()


def record_api_usage(
    *,
    task_id: str = "",
    usage: Any = None,
    api_request_id: str = "",
    source: str = "provider_api",
    expected_run_id: int | None = None,
    board: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    task_id = _worker_task_id(task_id)
    if not task_id or not isinstance(usage, dict):
        return {"managed": False}
    token_fields = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    supplied = {key: usage[key] for key in token_fields if key in usage}
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in supplied.values()):
        raise WorkflowError("token usage fields must be non-negative integers")
    normalized = {key: int(usage.get(key, 0)) for key in token_fields}
    total = normalized.get("input_tokens", 0) + normalized.get("output_tokens", 0)
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            return {"managed": False}
        if task.status == "done":
            run_id = _run_fence(task_id, expected_run_id)
            run = kb.latest_run(conn, task_id)
            if (
                run is None
                or run.id != run_id
                or run.outcome != "completed"
                or run.ended_at is None
            ):
                raise WorkflowError("token telemetry does not match the completed run")
        else:
            _authorize_active_claim(task, task_id, expected_run_id)
        identity = json.loads(task.body or "").get("ultracode", {})
        workflow_id = identity.get("workflow_id")
        if not isinstance(workflow_id, str):
            return {"managed": False}
        events = _list_uc_events(conn, workflow_id)
        identity_events = (
            [
                _event_payload(event)
                for event in events
                if event.kind == "uc_usage"
                and _event_payload(event).get("task_id") == task_id
                and _event_payload(event).get("source") == source
                and _event_payload(event).get("api_request_id") == api_request_id
            ]
            if api_request_id
            else []
        )
        recorded = sum(
            payload.get("total_tokens", 0)
            for payload in identity_events
            if isinstance(payload.get("total_tokens"), int)
        )
        if total <= recorded:
            return {"managed": True, "duplicate": True, "total_tokens": recorded}
        delta = total - recorded
        _append_uc_event(
            conn,
            workflow_id,
            "uc_usage",
            {
                **normalized,
                "total_tokens": delta,
                "task_id": task_id,
                "logical_node": identity.get("logical_node"),
                "api_request_id": api_request_id,
                "source": source,
            },
        )
        return {"managed": True, "total_tokens": total}
    finally:
        conn.close()


def record_session_usage(
    *,
    session_id: str | None = None,
    task_id: str | None = None,
    board: str | None = None,
    **_: Any,
) -> dict[str, Any] | None:
    task_id = _worker_task_id(task_id)
    if not task_id or not session_id:
        return None
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        try:
            packet = json.loads(task.body) if task is not None else {}
            identity = packet.get("ultracode", {})
        except (TypeError, json.JSONDecodeError):
            packet = {}
            identity = {}
        workflow_id = identity.get("workflow_id")
        if not isinstance(workflow_id, str):
            return None
        events = _list_uc_events(conn, workflow_id)
        if any(
            event.kind == "uc_usage"
            and _event_payload(event).get("task_id") == task_id
            and _event_payload(event).get("source") != "estimated_context_floor"
            and not str(_event_payload(event).get("api_request_id", "")).startswith("session:")
            for event in events
        ):
            return None
    finally:
        conn.close()
    home = get_hermes_home()
    state_db = home / "state.db"
    if not state_db.is_file():
        return None
    row = None
    for attempt in range(5):
        try:
            state = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True)
            state.row_factory = sqlite3.Row
            row = state.execute(
                "SELECT input_tokens, output_tokens FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        finally:
            if "state" in locals():
                state.close()
        if row is not None and ((row["input_tokens"] or 0) + (row["output_tokens"] or 0)) > 0:
            break
        if attempt < 4:
            time.sleep(0.1)
    if row is None:
        return None
    input_tokens = row["input_tokens"] or 0
    output_tokens = row["output_tokens"] or 0
    source = "codex_session"
    if input_tokens + output_tokens == 0:
        input_tokens = int(packet.get("execution", {}).get("estimated_input_tokens", 1))
        source = "estimated_context_floor"
    result = record_api_usage(
        task_id=task_id,
        usage={"input_tokens": input_tokens, "output_tokens": output_tokens},
        api_request_id=f"session:{session_id}",
        source=source,
        board=board,
    )
    return result


def leaf_context(
    *,
    task_id: str = "",
    board: str | None = None,
    **_: Any,
) -> dict[str, str] | None:
    task_id = _worker_task_id(task_id)
    if not task_id:
        return None
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            return None
        packet = json.loads(task.body or "")
        identity = packet.get("ultracode", {})
        events = _list_uc_events(conn, identity.get("workflow_id"))
    finally:
        conn.close()
    execution = packet.get("execution", {})
    used = _task_token_usage(events, task_id)
    return {
        "context": (
            "Ultracode isolated leaf envelope: "
            f"workflow={identity.get('workflow_id')} node={identity.get('physical_node')} "
            f"tools={canonical_json(execution.get('allowed_tools', []))} "
            f"tokens={used}/{execution.get('max_tokens')} (advisory) "
            f"context_digest={execution.get('context_digest')}. "
            "Do not use undeclared context or nested agents; finish through ultracode_node."
        )
    }


def enforce_token_budget(
    *,
    task_id: str = "",
    board: str | None = None,
    **_: Any,
) -> dict[str, Any] | None:
    task_id = _worker_task_id(task_id)
    if not task_id:
        return None
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or task.status not in {"ready", "running"}:
            return None
        packet = json.loads(task.body or "")
        if not (task.idempotency_key or "").startswith("ultracode:"):
            return None
        execution = packet.get("execution", {})
        events = _list_uc_events(conn, packet.get("ultracode", {}).get("workflow_id"))
        used = _task_token_usage(events, task_id)
    finally:
        conn.close()
    maximum = execution.get("max_tokens")
    if not isinstance(maximum, int):
        return None
    return {
        "managed": True,
        "advisory": used >= maximum,
        "observed_tokens": used,
        "max_tokens": maximum,
    }


def _assistant_completion_payload(response: object) -> dict[str, Any] | None:
    if not isinstance(response, str):
        return None
    text = response.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(payload, dict) or set(payload) != {
        "verdict",
        "summary",
        "outputs",
        "artifacts",
    }:
        return None
    return payload


def adopt_assistant_completion(
    *,
    assistant_response: object = "",
    response: object = "",
    task_id: str = "",
    board: str | None = None,
    **_: Any,
) -> dict[str, Any] | None:
    """Adopt an app-server final completion envelope before session shutdown."""
    task_id = _worker_task_id(task_id)
    payload = _assistant_completion_payload(assistant_response or response)
    if not task_id or payload is None:
        return None
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if (
            task is None
            or task.status not in {"ready", "running"}
            or not (task.idempotency_key or "").startswith("ultracode:")
        ):
            return None
    finally:
        conn.close()
    return complete_current_node(payload, task_id=task_id, board=board)


def _workflow_root_ids(conn, *, include_archived: bool, limit: int | None = None) -> list[str]:
    kb = _kanban()
    workflow_ids: list[str] = []
    for task in kb.list_tasks(
        conn,
        include_archived=include_archived,
        order_by="created-desc",
    ):
        if task.created_by != "gpt56-ultracode-runtime" or not task.title.startswith("[UC] "):
            continue
        if any(event.kind == "uc_created" for event in _list_uc_events(conn, task.id)):
            workflow_ids.append(task.id)
            if limit is not None and len(workflow_ids) >= limit:
                break
    return workflow_ids


def list_workflows(*, board: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise WorkflowError("workflow list limit must be between 1 and 200")
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        workflow_ids = _workflow_root_ids(conn, include_archived=True, limit=limit)
    finally:
        conn.close()
    return [status_workflow(workflow_id, board=board) for workflow_id in workflow_ids]


def health(*, board: str | None = None) -> dict[str, Any]:
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        _ensure_uc_event_schema(conn)
        current_event_id = int(
            conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {UC_EVENT_TABLE}").fetchone()[0]
        )
        legacy_event_id = 0
        if not current_event_id:
            legacy_event_id = max(
                (
                    event.id
                    for workflow_id in _workflow_root_ids(conn, include_archived=True)
                    for event in kb.list_events(conn, workflow_id)
                    if event.kind.startswith("uc_")
                ),
                default=0,
            )
        latest_event_id = max(
            legacy_event_id,
            UC_EVENT_ID_BASE + current_event_id if current_event_id else 0,
        )
    finally:
        conn.close()
    required = (
        "connect",
        "write_txn",
        "create_task",
        "get_task",
        "list_tasks",
        "latest_run",
        "list_events",
        "complete_task",
        "edit_completed_task_result",
        "block_task",
        "archive_task",
        "assign_task",
        "unblock_task",
        "recompute_ready",
    )
    return {
        "ok": all(callable(getattr(kb, name, None)) for name in required),
        "schema": SCHEMA_VERSION,
        "runtime": str(Path(__file__).resolve()),
        "runtime_digest": _hash_file(Path(__file__).resolve()),
        "profiles": sorted(discover_profiles()),
        "saved_workflows": len(list_saved_workflows()),
        "board": board,
        "workflow_event_cursor": str(latest_event_id),
        "ceilings": configured_ceilings(),
        "absolute_ceilings": ABSOLUTE_CEILINGS,
        "capabilities": {
            "preview_approval": True,
            "durable_stop_restart": True,
            "partial_results": True,
            "background_events": True,
            "leaf_tool_context_usage_envelope": True,
            "worker_cli_bridge": True,
            "saved_workflows": True,
            "bounded_dynamic_graph": True,
            "main_generated_topology": True,
            "official_size_guidelines": True,
            "worktree_write_preflight": True,
            "profile_skill_preflight": True,
            "late_completion_recovery": True,
        },
    }


def _all_logical_nodes_complete(spec: dict[str, Any], rows: list[Any], events: list[Any]) -> bool:
    node_by_id = {node["id"]: node for node in spec["nodes"]}
    rows_by_logical = _by_logical(rows)
    completed = _skipped(events) | _loop_passed(events) | _dynamic_done_nodes(events)
    completed.update(
        node_id
        for node_id, physical in rows_by_logical.items()
        if node_by_id[node_id]["kind"] == "task"
        and any(row["status"] == "done" for row in physical)
    )
    return all(node["id"] in completed for node in spec["nodes"])


def reconcile_all(*, board: str | None = None) -> list[dict[str, Any]]:
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        candidates = sorted(_workflow_root_ids(conn, include_archived=False))
        workflow_ids = []
        malformed_ids = []
        for workflow_id in candidates:
            try:
                terminal = _terminal_event(_list_uc_events(conn, workflow_id))
                if terminal is None or _recoverable_completion_terminal(terminal):
                    workflow_ids.append(workflow_id)
            except Exception:
                malformed_ids.append(workflow_id)
    finally:
        conn.close()
    reconciled: list[dict[str, Any]] = [
        {"workflow_id": workflow_id, "status": "RECOVERY_ERROR"}
        for workflow_id in malformed_ids
    ]
    for workflow_id in workflow_ids:
        try:
            reconciled.append(reconcile(workflow_id, board=board))
        except Exception:  # isolate malformed durable rows during the recovery sweep
            reconciled.append({"workflow_id": workflow_id, "status": "RECOVERY_ERROR"})
    return reconciled


def reconcile_all_boards() -> list[dict[str, Any]]:
    if os.environ.get("HERMES_KANBAN_DB"):
        return reconcile_all()
    reconciled: list[dict[str, Any]] = []
    for metadata in _kanban().list_boards():
        try:
            reconciled.extend(reconcile_all(board=metadata["slug"]))
        except Exception:  # one broken board must not starve the remaining boards
            reconciled.append({"board": metadata["slug"], "status": "RECOVERY_ERROR"})
    return reconciled


def reconcile(workflow_id: str, *, board: str | None = None) -> dict[str, Any]:
    kb = _kanban()
    probe = kb.connect(board=board)
    try:
        _root, _spec, probe_events = _load_root(probe, workflow_id)
        pending_request = _pending_control_request(probe_events)
    finally:
        probe.close()
    if pending_request is not None:
        action, target = pending_request
        return control_workflow(
            workflow_id,
            action,
            task_id=target if action == "restart" else None,
            node_id=target if action == "stop" else None,
            board=board,
        )
    with workflow_lock(workflow_id, board=board):
        conn = kb.connect(board=board)
        try:
            root, spec, events = _load_root(conn, workflow_id)
            terminal = _terminal_event(events)
            recoverable_terminal = _recoverable_completion_terminal(terminal)
            rows: list[Any] = []
            if terminal is None or str(terminal.get("status", "")).upper() == "DONE" or recoverable_terminal:
                rows = _managed_rows(conn, workflow_id)
                try:
                    adopted = False
                    for row in rows:
                        adopted = _adopt_structured_cli_completion(conn, row, workflow_id) or adopted
                except WorkflowError as exc:
                    _append_reconcile_error(conn, workflow_id, exc)
                    return status_workflow(workflow_id, board=board)
                if adopted:
                    rows = _managed_rows(conn, workflow_id)
                    events = _list_uc_events(conn, workflow_id)
                if _ensure_usage_floor(conn, workflow_id, rows, events):
                    events = _list_uc_events(conn, workflow_id)
                completion_error = _completed_rows_error(
                    rows,
                    workflow_id=workflow_id,
                    spec_digest=digest(spec),
                    events=events,
                )
                if completion_error:
                    if not recoverable_terminal:
                        _append_reconcile_error(conn, workflow_id, WorkflowError(completion_error))
                    return status_workflow(workflow_id, board=board)
                if recoverable_terminal:
                    assert terminal is not None
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_terminal_recovered",
                        {
                            "reason": terminal.get("reason"),
                            "source": "late_structured_completion",
                        },
                    )
                    events = _list_uc_events(conn, workflow_id)
                    terminal = None
            all_complete = _all_logical_nodes_complete(spec, rows, events)
            if terminal is None and all_complete:
                if root.status != "done":
                    kb.complete_task(
                        conn,
                        workflow_id,
                        summary="Ultracode workflow completed",
                        metadata={"ultracode": {"status": "DONE", "spec_digest": digest(spec)}},
                    )
                _append_terminal(
                    conn,
                    workflow_id,
                    "DONE",
                    "all required logical nodes completed",
                )
                return status_workflow(workflow_id, board=board)
            if root.status == "done":
                return status_workflow(workflow_id, board=board)
            if terminal:
                return status_workflow(workflow_id, board=board)
            if _pending_control(events) or _cancellation_requested(events):
                return status_workflow(workflow_id, board=board)
            if _paused(events):
                return status_workflow(workflow_id, board=board)
            stopped_nodes = _stopped_nodes(events)
            if None in stopped_nodes:
                return status_workflow(workflow_id, board=board)
            node_by_id = {node["id"]: node for node in spec["nodes"]}
            skipped = _skipped(events)
            passed_loops = _loop_passed(events)
            dynamic_done = _dynamic_done_nodes(events)
            approved = _approved_nodes(events)
            made_progress = True
            terminated = False
            while made_progress and not terminated:
                made_progress = False
                events = _list_uc_events(conn, workflow_id)
                passed_loops = _loop_passed(events)
                dynamic_done = _dynamic_done_nodes(events)
                rows = _managed_rows(conn, workflow_id)
                rows_by_logical = _by_logical(rows)
                done_tasks = {
                    node_id
                    for node_id, physical in rows_by_logical.items()
                    if node_by_id[node_id]["kind"] == "task"
                    and any(row["status"] == "done" for row in physical)
                }
                terminal_nodes = done_tasks | skipped | passed_loops | dynamic_done
                active = sum(row["status"] in {"ready", "running", "todo"} for row in rows)
                if active >= int(spec["budget"]["max_active"]):
                    break
                for node in spec["nodes"]:
                    node_id = node["id"]
                    if node_id in terminal_nodes:
                        continue
                    if node_id in stopped_nodes:
                        continue
                    if not set(node.get("needs", [])).issubset(terminal_nodes):
                        continue
                    condition = node.get("when")
                    if condition:
                        try:
                            condition_outputs = _required_node_outputs(
                                rows_by_logical,
                                condition["node"],
                                condition["field"],
                                events,
                            )
                        except WorkflowError as exc:
                            _append_reconcile_error(conn, workflow_id, exc, node_id=node_id)
                            terminated = True
                            break
                    if condition and not _condition_matches(condition, condition_outputs):
                        _append_uc_event(
                            conn,
                            workflow_id,
                            "uc_node_skipped",
                            {"logical_node": node_id, "condition": condition},
                        )
                        skipped.add(node_id)
                        made_progress = True
                        break
                    if node["kind"] == "task":
                        if rows_by_logical.get(node_id) or (
                            node.get("approval", "none") == "required" and node_id not in approved
                        ):
                            continue
                        try:
                            _materialize_task(
                                conn,
                                workflow_id=workflow_id,
                                root=root,
                                spec=spec,
                                node=node,
                                rows_by_logical=rows_by_logical,
                                events=events,
                            )
                        except BudgetExhausted as exc:
                            _append_terminal(
                                conn,
                                workflow_id,
                                "SAFETY_CAP",
                                str(exc),
                                logical_node=node_id,
                            )
                            terminated = True
                            break
                        except WorkflowError as exc:
                            _append_reconcile_error(conn, workflow_id, exc, node_id=node_id)
                            terminated = True
                            break
                        made_progress = True
                        active += 1
                        if active >= int(spec["budget"]["max_active"]):
                            break
                        continue
                    try:
                        advanced = (
                            _advance_loop(
                                conn,
                                workflow_id=workflow_id,
                                root=root,
                                spec=spec,
                                node=node,
                                rows_by_logical=rows_by_logical,
                                events=events,
                            )
                            if node["kind"] == "loop"
                            else _advance_dynamic(
                                conn,
                                workflow_id=workflow_id,
                                root=root,
                                spec=spec,
                                node=node,
                                rows_by_logical=rows_by_logical,
                                events=events,
                            )
                        )
                    except BudgetExhausted as exc:
                        _append_terminal(
                            conn,
                            workflow_id,
                            "SAFETY_CAP",
                            str(exc),
                            logical_node=node_id,
                        )
                        terminated = True
                        break
                    except WorkflowError as exc:
                        _append_reconcile_error(conn, workflow_id, exc, node_id=node_id)
                        terminated = True
                        break
                    if advanced == "terminal":
                        terminated = True
                        break
                    if advanced == "progress":
                        events = _list_uc_events(conn, workflow_id)
                        passed_loops = _loop_passed(events)
                        dynamic_done = _dynamic_done_nodes(events)
                        made_progress = True
                        break

            if not terminated:
                rows = _managed_rows(conn, workflow_id)
                events = _list_uc_events(conn, workflow_id)
                if _all_logical_nodes_complete(spec, rows, events):
                    kb.complete_task(
                        conn,
                        workflow_id,
                        summary="Ultracode workflow completed",
                        metadata={"ultracode": {"status": "DONE", "spec_digest": digest(spec)}},
                    )
                    _append_terminal(
                        conn,
                        workflow_id,
                        "DONE",
                        "all required logical nodes completed",
                    )
        finally:
            conn.close()
    return status_workflow(workflow_id, board=board)


def _hash_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return f"sha256:{hasher.hexdigest()}"


def _run_fence(task_id: str, expected_run_id: int | None) -> int | None:
    if expected_run_id is None and os.environ.get("HERMES_KANBAN_TASK") == task_id:
        raw_run_id = os.environ.get("HERMES_KANBAN_RUN_ID")
        if raw_run_id:
            try:
                return int(raw_run_id)
            except ValueError as exc:
                raise WorkflowError("invalid HERMES_KANBAN_RUN_ID") from exc
    return expected_run_id


def _authorize_active_claim(task, task_id: str, expected_run_id: int | None = None) -> int:
    """Authorize one native worker action against the exact live claim capability."""
    if task is None or task.status != "running" or task.current_run_id is None or not task.claim_lock:
        raise WorkflowError("managed action requires a running task with an active claim")
    run_id = expected_run_id
    if run_id is None:
        raw = os.environ.get("HERMES_KANBAN_RUN_ID", "")
        try:
            run_id = int(raw)
        except ValueError as exc:
            raise WorkflowError("managed action requires the current run identity") from exc
    claim = os.environ.get("HERMES_KANBAN_CLAIM_LOCK", "")
    if (
        os.environ.get("HERMES_KANBAN_TASK") != task_id
        or task.current_run_id != run_id
        or not hmac.compare_digest(task.claim_lock, claim)
    ):
        raise WorkflowError("stale run or claim does not match the current run")
    return run_id


def complete_current_node(
    args: object,
    *,
    task_id: str | None = None,
    expected_run_id: int | None = None,
    board: str | None = None,
) -> dict[str, Any]:
    """Complete one managed physical node with an auditable, fenced handoff."""
    if not isinstance(args, dict):
        raise WorkflowError("completion arguments must be an object")
    unknown = set(args) - {"verdict", "summary", "outputs", "artifacts"}
    if unknown:
        raise WorkflowError(f"completion has unknown fields: {sorted(unknown)}")
    task_id = _worker_task_id(task_id)
    if not task_id:
        raise WorkflowError("managed task_id is required")
    expected_run_id = _run_fence(task_id, expected_run_id)
    verdict = args.get("verdict")
    summary = args.get("summary")
    outputs = args.get("outputs")
    artifacts = args.get("artifacts", [])
    if not isinstance(summary, str) or not summary.strip():
        raise WorkflowError("completion summary must be a non-empty string")

    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            raise WorkflowError(f"task {task_id} is not an Ultracode-managed node")
        packet = json.loads(task.body or "")
        identity = packet.get("ultracode", {})
        workflow_id = identity.get("workflow_id")
        if not isinstance(workflow_id, str):
            raise WorkflowError("managed packet is missing workflow identity")
        _load_root(conn, workflow_id)
        raw_summary = summary.strip()
        _enforce_json_bounds(
            {
                "summary": raw_summary,
                "verdict": verdict,
                "outputs": outputs,
                "artifacts": artifacts,
            },
            label="completion envelope",
            max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
            max_depth=None,
            max_items=None,
        )
        safe_summary = _redact(raw_summary)
        if not isinstance(safe_summary, str):
            raise WorkflowError("redacted completion summary must remain a string")
        metadata = _completion_metadata(
            packet,
            task_id=task_id,
            verdict=verdict,
            outputs=outputs,
            artifacts=artifacts,
        )
        _enforce_json_bounds(
            {"summary": safe_summary, "metadata": metadata},
            label="completion envelope",
            max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
            max_depth=None,
            max_items=None,
        )
        expected_run_id = _authorize_active_claim(task, task_id, expected_run_id)
        completed = kb.complete_task(
            conn,
            task_id,
            summary=safe_summary,
            metadata=metadata,
            expected_run_id=expected_run_id,
        )
        if not completed:
            raise WorkflowError("stale run lost the completion CAS")
    finally:
        conn.close()
    return reconcile(workflow_id, board=board)


def block_current_node(
    args: object,
    *,
    task_id: str | None = None,
    expected_run_id: int | None = None,
    board: str | None = None,
) -> dict[str, Any]:
    if not isinstance(args, dict) or set(args) - {"reason", "kind"}:
        raise WorkflowError("block arguments allow only reason and kind")
    reason = args.get("reason")
    kind = args.get("kind")
    if not isinstance(reason, str) or not reason.strip():
        raise WorkflowError("block reason must be a non-empty string")
    if kind not in {"dependency", "needs_input", "capability", "transient"}:
        raise WorkflowError("block kind is invalid")
    raw_reason = reason.strip()
    _enforce_json_bounds(
        {"reason": raw_reason},
        label="block reason",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    safe_reason = _redact(raw_reason)
    if not isinstance(safe_reason, str):
        raise WorkflowError("redacted block reason must remain a string")
    _enforce_json_bounds(
        {"reason": safe_reason},
        label="persisted block reason",
        max_bytes=MAX_COMPLETION_OUTPUT_BYTES,
        max_depth=None,
        max_items=None,
    )
    task_id = _worker_task_id(task_id)
    if not task_id:
        raise WorkflowError("managed task_id is required")
    expected_run_id = _run_fence(task_id, expected_run_id)
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            raise WorkflowError(f"task {task_id} is not an Ultracode-managed node")
        identity = json.loads(task.body or "").get("ultracode", {})
        workflow_id = identity.get("workflow_id")
        if not isinstance(workflow_id, str):
            raise WorkflowError("managed packet is missing workflow identity")
    finally:
        conn.close()
    with workflow_lock(workflow_id, board=board):
        conn = kb.connect(board=board)
        try:
            task = kb.get_task(conn, task_id)
            if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
                raise WorkflowError(f"task {task_id} is not an Ultracode-managed node")
            expected_run_id = _authorize_active_claim(task, task_id, expected_run_id)
            identity = json.loads(task.body or "").get("ultracode", {})
            if identity.get("workflow_id") != workflow_id:
                raise WorkflowError("managed packet workflow changed before block")
            _load_root(conn, workflow_id)
            # Core dependency blocks become parent-gated ``todo`` cards. A managed
            # node is already past its IR parents, so that would immediately
            # redispatch a parent-free external dependency. Keep the physical card
            # sticky while preserving the worker's original kind in uc_node_blocked.
            core_kind = "needs_input" if kind == "dependency" else kind
            blocked = kb.block_task(
                conn,
                task_id,
                reason=safe_reason,
                kind=core_kind,
                expected_run_id=expected_run_id,
            )
            if not blocked:
                raise WorkflowError("stale run lost the block CAS")
            _append_uc_event(
                conn,
                workflow_id,
                "uc_node_blocked",
                {**identity, "task_id": task_id, "kind": kind, "reason": safe_reason},
            )
        finally:
            conn.close()
    return reconcile(workflow_id, board=board)


def _claim_digest(claim_lock: str) -> str:
    return f"sha256:{hashlib.sha256(claim_lock.encode('utf-8')).hexdigest()}"


def _attempt_lifecycle_marker(task_id: str, run_id: int, claim_lock: str) -> str:
    """Derive a non-authorizing process marker from one live claim."""
    message = f"gpt56-ultracode-lifecycle\0{task_id}\0{run_id}".encode()
    return f"sha256:{hmac.new(claim_lock.encode(), message, hashlib.sha256).hexdigest()}"


def _worker_run_root() -> Path:
    return Path(
        os.environ.get(
            "HERMES_GPT56_RUN_ROOT",
            Path.home() / ".hermes/runtime/gpt56-ultracode/runs",
        )
    ).expanduser()


def _read_worker_birth_marker(task_id: str, run_id: int) -> dict[str, Any]:
    attempt = f"{task_id}-{run_id}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", attempt):
        return {"verified": False, "reason": "unsafe worker attempt identity"}
    runs = _worker_run_root()
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptors: list[int] = []
    try:
        runs_fd = os.open(runs, directory_flags)
        descriptors.append(runs_fd)
        attempt_fd = os.open(attempt, directory_flags, dir_fd=runs_fd)
        descriptors.append(attempt_fd)
        marker_fd = os.open(".worker-birth", file_flags, dir_fd=attempt_fd)
        descriptors.append(marker_fd)
        for descriptor in (runs_fd, attempt_fd):
            info = os.fstat(descriptor)
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                return {"verified": False, "reason": "worker birth directory is not private"}
        info = os.fstat(marker_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o400
        ):
            return {"verified": False, "reason": "worker birth marker is not an owned mode-0400 file"}
        raw = os.read(marker_fd, 65)
        if len(raw) > 64:
            return {"verified": False, "reason": "worker birth marker is oversized"}
        try:
            worker_pid = int(raw.decode("ascii").strip())
        except (UnicodeDecodeError, ValueError):
            return {"verified": False, "reason": "worker birth marker has an invalid PID"}
        if worker_pid <= 0:
            return {"verified": False, "reason": "worker birth marker has an invalid PID"}
        return {
            "verified": True,
            "worker_pid": worker_pid,
            "marker_mtime_ns": info.st_mtime_ns,
        }
    except (FileNotFoundError, NotADirectoryError):
        return {"verified": False, "reason": "worker birth marker is not registered yet"}
    except OSError as exc:
        return {"verified": False, "reason": f"worker birth marker is unreadable: {type(exc).__name__}"}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _worker_birth_identity(kb, conn, task) -> dict[str, Any]:
    run_id = task.current_run_id
    worker_pid = task.worker_pid
    claim_lock = task.claim_lock
    if run_id is None or worker_pid is None or not claim_lock:
        return {"verified": False, "reason": "worker birth identity lacks task/run/claim state"}
    claim_hash = _claim_digest(claim_lock)
    events = kb.list_events(conn, task.id)
    persisted = [
        event
        for event in _list_uc_events(conn, task.id)
        if event.kind == "uc_worker_birth" and event.run_id == run_id
    ]
    if persisted:
        identities = {
            (
                _event_payload(event).get("worker_pid"),
                _event_payload(event).get("create_time"),
                _event_payload(event).get("process_group"),
                _event_payload(event).get("claim_digest"),
            )
            for event in persisted
        }
        if len(identities) != 1:
            return {"verified": False, "reason": "worker birth identity events conflict"}
        pid, create_time, process_group, event_claim_hash = identities.pop()
        if process_group is None and pid == worker_pid and hasattr(os, "getpgid"):
            try:
                process_group = os.getpgid(worker_pid)
            except (ProcessLookupError, PermissionError):
                pass
        if (
            pid != worker_pid
            or isinstance(create_time, bool)
            or not isinstance(create_time, (int, float))
            or create_time <= 0
            or (
                process_group is not None
                and (
                    isinstance(process_group, bool)
                    or not isinstance(process_group, int)
                    or process_group <= 0
                )
            )
            or event_claim_hash != claim_hash
        ):
            return {"verified": False, "reason": "worker birth identity does not match current run"}
        return {
            "verified": True,
            "create_time": float(create_time),
            "process_group": process_group,
            "source": "durable_event",
        }

    marker = _read_worker_birth_marker(task.id, run_id)
    if not marker.get("verified"):
        return marker
    if marker["worker_pid"] != worker_pid:
        return {"verified": False, "reason": "worker birth marker PID does not match registration"}
    spawned = [
        event
        for event in events
        if event.kind == "spawned"
        and event.run_id == run_id
        and _event_payload(event).get("pid") == worker_pid
    ]
    claimed = [event for event in events if event.kind == "claimed" and event.run_id == run_id]
    if not spawned or not claimed:
        return {"verified": False, "reason": "worker birth lacks durable claim/spawn events"}
    try:
        process = psutil.Process(worker_pid)
        environment = process.environ()
        create_time = process.create_time()
        process_group = os.getpgid(worker_pid) if hasattr(os, "getpgid") else None
    except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess) as exc:
        return {"verified": False, "reason": f"worker birth is unreadable: {type(exc).__name__}"}
    except (ProcessLookupError, PermissionError) as exc:
        return {"verified": False, "reason": f"worker process group is unreadable: {type(exc).__name__}"}
    expected = {
        "HERMES_KANBAN_TASK": task.id,
        "HERMES_KANBAN_RUN_ID": str(run_id),
        "HERMES_KANBAN_CLAIM_LOCK": claim_lock,
    }
    if not all(environment.get(key) == value for key, value in expected.items()):
        return {"verified": False, "reason": "worker birth process lacks the current task/run claim"}
    marker_time = marker["marker_mtime_ns"] / 1_000_000_000
    claimed_at = min(event.created_at for event in claimed)
    spawned_at = max(event.created_at for event in spawned)
    spawn_payload = _event_payload(spawned[-1])
    registered_create_time = spawn_payload.get("create_time")
    registered_process_group = spawn_payload.get("process_group")
    if (
        create_time < claimed_at - 2
        or create_time > spawned_at + 2
        or marker_time < spawned_at - 2
        or create_time > marker_time
        or (
            isinstance(registered_create_time, (int, float))
            and not isinstance(registered_create_time, bool)
            and abs(float(registered_create_time) - create_time) > 1e-6
        )
        or (
            registered_process_group is not None
            and registered_process_group != process_group
        )
    ):
        return {"verified": False, "reason": "worker birth time is outside its claim/spawn handoff"}
    payload = {
        "worker_pid": worker_pid,
        "create_time": create_time,
        "process_group": process_group,
        "claim_digest": claim_hash,
        "marker_mtime_ns": marker["marker_mtime_ns"],
        "spawned_event_id": spawned[-1].id,
    }
    _append_uc_event(conn, task.id, "uc_worker_birth", payload, run_id=run_id)
    return {
        "verified": True,
        "create_time": create_time,
        "process_group": process_group,
        "source": "handoff_marker",
    }


def _process_is_active(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.ZombieProcess:
        return False
    except psutil.AccessDenied:
        return True


def _attempt_processes(
    task_id: str,
    run_id: int,
    claim_lock: str,
    *,
    not_before: float | None = None,
    process_group: int | None = None,
) -> tuple[list[psutil.Process], set[int]]:
    expected = {
        "HERMES_KANBAN_TASK": task_id,
        "HERMES_KANBAN_RUN_ID": str(run_id),
        "HERMES_KANBAN_CLAIM_LOCK": claim_lock,
    }
    lifecycle_marker = _attempt_lifecycle_marker(task_id, run_id, claim_lock)
    matches: list[psutil.Process] = []
    unknown: set[int] = set()
    try:
        processes = psutil.process_iter()
    except (PermissionError, OSError, psutil.Error):
        return [], {-1}
    try:
        iterator = iter(processes)
    except (PermissionError, OSError, psutil.Error):
        return [], {-1}
    while True:
        try:
            process = next(iterator)
        except StopIteration:
            break
        except (PermissionError, OSError, psutil.Error):
            unknown.add(-1)
            break
        try:
            environment = process.environ()
        except (psutil.AccessDenied, PermissionError, OSError):
            # A reparented same-attempt child has no ancestry evidence left.
            # Preserve same-user processes born during this attempt as unknown
            # rather than falsely proving quiescence when their env is unreadable.
            try:
                same_user = (
                    process.uids().real == os.getuid()
                    if hasattr(os, "getuid")
                    else process.username() == psutil.Process().username()
                )
                born_in_attempt = (
                    not_before is not None
                    and process.create_time() >= not_before - 2
                )
            except (
                AttributeError,
                psutil.AccessDenied,
                psutil.NoSuchProcess,
                psutil.ZombieProcess,
                OSError,
            ):
                same_user = born_in_attempt = False
            if same_user and born_in_attempt:
                unknown.add(process.pid)
            continue
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        owned_by_claim = all(environment.get(key) == value for key, value in expected.items())
        if owned_by_claim:
            matches.append(process)
            continue
        if any(key in environment for key in expected):
            continue
        owned_by_marker = hmac.compare_digest(
            environment.get(LIFECYCLE_MARKER_ENV, ""), lifecycle_marker
        )
        same_process_group = False
        if not owned_by_marker and process_group is not None:
            try:
                same_process_group = os.getpgid(process.pid) == process_group
            except (ProcessLookupError, psutil.NoSuchProcess, psutil.ZombieProcess):
                pass
            except (PermissionError, OSError, psutil.AccessDenied):
                unknown.add(process.pid)
        if owned_by_marker or same_process_group:
            matches.append(process)
    return matches, unknown


def _cleanup_attempt_run_home(task_id: str, run_id: int) -> str | None:
    attempt = f"{task_id}-{run_id}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", attempt):
        return "unsafe worker attempt identity"
    runs = _worker_run_root()
    try:
        if runs.is_symlink() or not runs.is_dir():
            return None if not runs.exists() else "worker run root is not a directory"
        run_home = runs / attempt
        if run_home.is_symlink():
            return "worker run home is a symlink"
        if not run_home.exists():
            return None
        if run_home.resolve().parent != runs.resolve():
            return "worker run home escapes its run root"
        shutil.rmtree(run_home)
        return None
    except OSError as exc:
        return f"worker run home cleanup failed: {type(exc).__name__}"


def _terminate_owned_worker(
    *,
    task_id: str,
    run_id: int,
    worker_pid: int,
    claim_lock: str,
    worker_create_time: float,
    worker_process_group: int | None = None,
) -> dict[str, Any]:
    """Freeze and terminate only birth- or marker-authenticated processes."""
    expected = {
        "HERMES_KANBAN_TASK": task_id,
        "HERMES_KANBAN_RUN_ID": str(run_id),
        "HERMES_KANBAN_CLAIM_LOCK": claim_lock,
    }
    owned: dict[tuple[int, float], psutil.Process] = {}
    inventory_unknown: set[int] = set()
    signal_denied: set[int] = set()
    identity_verified = False
    root_reason: str | None = None

    def _freeze(process: psutil.Process) -> bool:
        if process.pid == os.getpid() or not _process_is_active(process):
            return False
        try:
            key = (process.pid, process.create_time())
            if key in owned:
                return False
            owned[key] = process
            suspend = getattr(process, "suspend", None)
            if callable(suspend):
                suspend()
            return True
        except psutil.AccessDenied:
            inventory_unknown.add(process.pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        return False

    def _owned_active(key: tuple[int, float], process: psutil.Process) -> bool:
        try:
            return (
                process.pid == key[0]
                and abs(process.create_time() - key[1]) <= 1e-6
                and _process_is_active(process)
            )
        except psutil.AccessDenied:
            inventory_unknown.add(process.pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        return False

    try:
        candidate = psutil.Process(worker_pid)
        root_environment = candidate.environ()
        root_create_time = candidate.create_time()
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        root_process = None
    except psutil.AccessDenied as exc:
        root_process = None
        inventory_unknown.add(worker_pid)
        root_reason = f"worker identity is unreadable: {type(exc).__name__}"
    else:
        if abs(root_create_time - worker_create_time) > 1e-6:
            root_process = None
            root_reason = "worker PID birth identity does not match the registered attempt"
        elif not all(root_environment.get(key) == value for key, value in expected.items()):
            root_process = None
            root_reason = "worker PID does not carry the current task/run claim capability"
        else:
            root_process = candidate
            identity_verified = True
            _freeze(root_process)
            for _ in range(8):
                try:
                    descendants = root_process.children(recursive=True)
                except (psutil.AccessDenied, PermissionError, OSError):
                    inventory_unknown.add(root_process.pid)
                    break
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    descendants = []
                added = False
                for process in descendants:
                    added = _freeze(process) or added
                if not added:
                    break
            else:
                inventory_unknown.add(-1)

    attempt_processes, scan_unknown = _attempt_processes(
        task_id,
        run_id,
        claim_lock,
        not_before=worker_create_time,
        process_group=worker_process_group if identity_verified else None,
    )
    inventory_unknown.update(scan_unknown)
    for process in attempt_processes:
        _freeze(process)

    # Without a birth-bound root or lifecycle marker there is no process to
    # signal safely, so preserve the claim rather than infer extinction.
    if root_process is None and not owned and not inventory_unknown:
        return {
            "host_local": True,
            "terminated": False,
            "identity_verified": identity_verified,
            "owned_pids": [],
            "survivor_pids": [],
            "inventory_complete": False,
            "inventory_unknown_pids": [],
            "signal_denied_pids": [],
            "reason": root_reason or "registered worker root is absent; descendant extinction cannot be proven",
        }

    for key, process in owned.items():
        if not _owned_active(key, process):
            continue
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            signal_denied.add(process.pid)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and any(
        _owned_active(key, process) for key, process in owned.items()
    ):
        time.sleep(0.05)

    late, late_unknown = _attempt_processes(
        task_id,
        run_id,
        claim_lock,
        not_before=worker_create_time,
        process_group=worker_process_group if identity_verified else None,
    )
    inventory_unknown.update(late_unknown)
    for process in late:
        _freeze(process)
        try:
            key = (process.pid, process.create_time())
        except psutil.AccessDenied:
            inventory_unknown.add(process.pid)
            continue
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        if process.pid == os.getpid() or not _owned_active(key, process):
            continue
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            signal_denied.add(process.pid)
    if late:
        time.sleep(0.1)

    final_attempts, final_unknown = _attempt_processes(
        task_id,
        run_id,
        claim_lock,
        not_before=worker_create_time,
        process_group=worker_process_group if identity_verified else None,
    )
    inventory_unknown.update(final_unknown)
    time.sleep(0.05)
    confirmed_attempts, confirmed_unknown = _attempt_processes(
        task_id,
        run_id,
        claim_lock,
        not_before=worker_create_time,
        process_group=worker_process_group if identity_verified else None,
    )
    inventory_unknown.update(confirmed_unknown)
    survivors = sorted(
        {
            process.pid
            for key, process in owned.items()
            if _owned_active(key, process)
        }
        | {
            process.pid
            for process in [*final_attempts, *confirmed_attempts]
            if _process_is_active(process)
        }
    )
    cleanup_error = None
    if not survivors and not inventory_unknown and not signal_denied:
        cleanup_error = _cleanup_attempt_run_home(task_id, run_id)
    inventory_complete = not inventory_unknown
    terminated = not survivors and inventory_complete and not signal_denied and cleanup_error is None
    reason = None
    if cleanup_error:
        reason = cleanup_error
    elif not inventory_complete:
        reason = "owned worker process inventory is incomplete"
    elif signal_denied:
        reason = "owned worker signal permission was denied"
    elif survivors:
        reason = "owned worker process tree survived termination"
    return {
        "host_local": True,
        "terminated": terminated,
        "identity_verified": identity_verified,
        "owned_pids": sorted({process.pid for process in owned.values()}),
        "survivor_pids": survivors,
        "inventory_complete": inventory_complete,
        "inventory_unknown_pids": sorted(inventory_unknown),
        "signal_denied_pids": sorted(signal_denied),
        **({"reason": reason} if reason else {}),
    }


def _fence_task(
    kb,
    conn,
    task_id: str,
    *,
    reason: str | None,
    expected_run_id: int | None = None,
    expected_worker_pid: int | None = None,
    expected_claim_lock: str | None = None,
) -> bool:
    """Hold one queued card or the exact observed run through stock Kanban."""
    current = kb.get_task(conn, task_id)
    if current is None:
        return False
    if expected_run_id is None:
        if (
            current.status not in {"todo", "ready"}
            or current.current_run_id is not None
            or current.claim_lock is not None
            or current.worker_pid is not None
        ):
            return False
    elif (
        current.status != "running"
        or current.current_run_id != expected_run_id
        or current.worker_pid != expected_worker_pid
        or current.claim_lock != expected_claim_lock
    ):
        return False
    return bool(
        kb.block_task(
            conn,
            task_id,
            reason=reason,
            kind="transient",
            expected_run_id=expected_run_id,
        )
    )


def _hold_task(
    kb,
    conn,
    task_id: str,
    *,
    reason: str,
    defer_fence: bool = False,
) -> tuple[str, Any, dict[str, Any]]:
    """Fence one runnable task without ever releasing a live worker claim."""
    task = kb.get_task(conn, task_id)
    if task is None:
        return "completed", None, {}
    if task.status in {"done", "archived"}:
        return "completed", task, {}
    if task.status == "blocked":
        return "held", task, {}
    if task.status in {"todo", "ready"}:
        if defer_fence:
            return "prepared", task, {}
        if _fence_task(kb, conn, task_id, reason=reason):
            return "held", kb.get_task(conn, task_id), {}
        task = kb.get_task(conn, task_id)
        if task is None:
            return "completed", None, {}
        if task.status in {"done", "archived"}:
            return "completed", task, {}
        if task.status == "blocked":
            return "held", task, {}
    if task.status not in {"todo", "ready", "running"}:
        return "pending", task, {"reason": f"cannot safely hold task from {task.status}"}

    run_id = task.current_run_id if task.status == "running" else None
    termination: dict[str, Any] = {}
    if task.status == "running":
        if task.worker_pid is None:
            if defer_fence and run_id is not None and task.claim_lock:
                return "prepared", task, {}
            return "pending", task, {"reason": "worker PID registration is not yet proven"}
        if run_id is None or not task.claim_lock:
            return "pending", task, {"reason": "running task lacks its run/claim fence"}
        birth = _worker_birth_identity(kb, conn, task)
        if not birth.get("verified"):
            return "pending", task, birth
        current = kb.get_task(conn, task_id)
        if (
            current is None
            or current.status != "running"
            or current.current_run_id != run_id
            or current.worker_pid != task.worker_pid
            or current.claim_lock != task.claim_lock
        ):
            return "pending", current, {"reason": "task/run claim changed before termination"}
        termination = _terminate_owned_worker(
            task_id=task_id,
            run_id=run_id,
            worker_pid=task.worker_pid,
            claim_lock=task.claim_lock,
            worker_create_time=birth["create_time"],
            worker_process_group=birth.get("process_group"),
        )
        if not (termination.get("host_local") and termination.get("terminated")):
            return "pending", task, termination

    current = kb.get_task(conn, task_id)
    if current is None or current.status in {"done", "archived"}:
        return "completed", current, termination
    if current.status == "blocked":
        return "held", current, termination
    if current.status == "running" and (
        current.current_run_id != run_id
        or current.worker_pid != task.worker_pid
        or current.claim_lock != task.claim_lock
    ):
        return "pending", current, {**termination, "reason": "worker fence changed while stopping"}
    if current.status not in {"todo", "ready", "running"}:
        return "pending", current, {**termination, "reason": f"task changed to {current.status}"}
    if defer_fence:
        return "prepared", current, termination

    held = (
        _fence_task(kb, conn, task_id, reason=reason)
        if current.status in {"todo", "ready"}
        else _fence_task(
            kb,
            conn,
            task_id,
            reason=reason,
            expected_run_id=run_id,
            expected_worker_pid=task.worker_pid,
            expected_claim_lock=task.claim_lock,
        )
    )
    current = kb.get_task(conn, task_id)
    if current is None or current.status in {"done", "archived"}:
        return "completed", current, termination
    if held and current.status == "blocked":
        return "held", current, termination
    if current.status == "blocked":
        return "held", current, termination
    return "pending", current, {**termination, "reason": "hold CAS lost"}


def _invalidate_resume_suffix(kb, conn, workflow_id: str, spec, rows, events) -> None:
    failed_task_ids = {
        payload.get("task_id")
        for event in events
        if event.kind == "uc_dynamic_item_failed"
        for payload in [_event_payload(event)]
        if isinstance(payload.get("task_id"), str)
    }
    first_incomplete = next(
        (
            index
            for index, row in enumerate(rows)
            if row["status"] != "done" and row["id"] not in failed_task_ids
        ),
        None,
    )
    if first_incomplete is None:
        return
    suffix = rows[first_incomplete:]
    logical_nodes = {_packet(row)["ultracode"]["logical_node"] for row in suffix}
    changed = True
    while changed:
        changed = False
        for node in spec["nodes"]:
            if node["id"] not in logical_nodes and logical_nodes.intersection(node.get("needs", [])):
                logical_nodes.add(node["id"])
                changed = True
    for row in reversed(suffix):
        if row["status"] != "archived" and not kb.archive_task(conn, row["id"]):
            raise WorkflowError(f"failed to reset stopped task {row['id']} for resume")
    _append_uc_event(
        conn,
        workflow_id,
        "uc_resume_invalidated",
        {
            "task_ids": [row["id"] for row in suffix],
            "logical_nodes": sorted(logical_nodes),
        },
    )


def control_workflow(
    workflow_id: str,
    action: str,
    *,
    node_id: str | None = None,
    task_id: str | None = None,
    approval_scope: str | None = None,
    reason: str | None = None,
    board: str | None = None,
) -> dict[str, Any]:
    if action not in {"pause", "resume", "stop", "restart", "cancel", "approve"}:
        raise WorkflowError("control action must be pause, resume, stop, restart, cancel, or approve")
    if task_id is not None and (action != "restart" or node_id is not None):
        raise WorkflowError("task_id is only valid for one physical restart")
    kb = _kanban()
    if action == "restart" and task_id is not None:
        with workflow_lock(workflow_id, board=board):
            conn = kb.connect(board=board)
            try:
                _root, spec, events = _load_root(conn, workflow_id)
                selected = next(
                    (row for row in _managed_rows(conn, workflow_id) if row["id"] == task_id),
                    None,
                )
                if selected is None:
                    raise WorkflowError("restart task is not a physical agent in this workflow")
                task = kb.get_task(conn, task_id)
                if task is None:
                    raise WorkflowError("restart task is no longer running")
                pending_restart_payload = None
                for event in events:
                    payload = _event_payload(event)
                    if event.kind == "uc_restart_pending" and payload.get("task_id") == task_id:
                        pending_restart_payload = payload
                    elif event.kind == "uc_attempt_restarted" and payload.get("task_id") == task_id:
                        pending_restart_payload = None
                if pending_restart_payload is None and task.status != "running":
                    raise WorkflowError("restart task is no longer running")
                if task.status in {"done", "archived"}:
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_attempt_restarted",
                        {
                            "task_id": task_id,
                            "restarted": False,
                            "reason": "replacement completed before replay",
                            "replacement_run_id": task.current_run_id,
                        },
                    )
                    return status_workflow(workflow_id, board=board)
                pending_source_present = (
                    pending_restart_payload is not None
                    and "source_run_id" in pending_restart_payload
                )
                pending_source_run_id = (pending_restart_payload or {}).get("source_run_id")
                source_run_id = (
                    pending_source_run_id
                    if pending_source_present
                    else task.current_run_id
                )
                reserved = any(
                    event.kind == "uc_launch_reserved"
                    and _event_payload(event).get("task_id") == task_id
                    and _event_payload(event).get("source_run_id") == source_run_id
                    for event in events
                )
                replacement_run_id = task.current_run_id
                replacement_claimed = (
                    pending_source_present
                    and isinstance(replacement_run_id, int)
                    and replacement_run_id != pending_source_run_id
                )
                if replacement_claimed:
                    if not reserved:
                        _require_launch_capacity(conn, workflow_id, spec, 1, events=events)
                        _append_uc_event(
                            conn,
                            workflow_id,
                            "uc_launch_reserved",
                            {"task_id": task_id, "source_run_id": source_run_id, "count": 1},
                        )
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_attempt_restarted",
                        {
                            "task_id": task_id,
                            "source_run_id": source_run_id,
                            "replacement_run_id": replacement_run_id,
                            "recovered_after_relaunch": True,
                        },
                    )
                    return status_workflow(workflow_id, board=board)
                if not reserved:
                    _require_launch_capacity(conn, workflow_id, spec, 1, events=events)
                if pending_restart_payload is None:
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_restart_pending",
                        {
                            "task_id": task_id,
                            "source_run_id": source_run_id,
                            "status": task.status,
                        },
                    )
                if not reserved:
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_launch_reserved",
                        {"task_id": task_id, "source_run_id": source_run_id, "count": 1},
                    )
                assignee = task.assignee
                state, current, termination = _hold_task(
                    kb,
                    conn,
                    task_id,
                    reason="Ultracode physical agent restart",
                )
                if state == "pending":
                    return status_workflow(workflow_id, board=board)
                if state == "completed":
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_attempt_restarted",
                        {
                            "task_id": task_id,
                            "restarted": False,
                            "reason": "task completed before relaunch",
                            "termination": termination,
                        },
                    )
                    return status_workflow(workflow_id, board=board)
                if state != "held":
                    raise WorkflowError("restart task completed before it could be relaunched")
                if assignee is not None:
                    kb.assign_task(conn, task_id, assignee)
                if not kb.unblock_task(conn, task_id):
                    raise WorkflowError("failed to relaunch selected physical agent")
                _append_uc_event(
                    conn,
                    workflow_id,
                    "uc_attempt_restarted",
                    {"task_id": task_id, "termination": termination},
                )
            finally:
                conn.close()
        return status_workflow(workflow_id, board=board)
    if action == "restart" and node_id is not None:
        conn = kb.connect(board=board)
        try:
            _root, _spec, events = _load_root(conn, workflow_id)
            already_stopped = node_id in _stopped_nodes(events)
        finally:
            conn.close()
        if not already_stopped:
            stopped = control_workflow(
                workflow_id,
                "stop",
                node_id=node_id,
                reason=reason or "operator restart",
                board=board,
            )
            if stopped["status"] == "STOP_PENDING":
                return stopped
            return control_workflow(
                workflow_id,
                "restart",
                node_id=node_id,
                reason=reason,
                board=board,
            )
    follow_up = False
    with workflow_lock(workflow_id, board=board):
        conn = kb.connect(board=board)
        try:
            root, spec, events = _load_root(conn, workflow_id)
            terminal = _terminal_event(events)
            if terminal:
                if action == "cancel" and terminal.get("status") == "CANCELLED":
                    return status_workflow(workflow_id, board=board)
                raise WorkflowError(f"workflow is terminal: {terminal.get('status')}")
            if action == "pause":
                if not _paused(events):
                    _append_uc_event(conn, workflow_id, "uc_paused", {"reason": reason or "operator pause"})
                    for row in _managed_rows(conn, workflow_id):
                        if row["status"] == "ready" and _fence_task(
                            kb, conn, row["id"], reason=None
                        ):
                            _append_uc_event(
                                conn,
                                workflow_id,
                                "uc_pause_held",
                                {"task_id": row["id"]},
                            )
            elif action in {"resume", "restart"}:
                stopped_nodes = _stopped_nodes(events)
                if action == "resume" and None in stopped_nodes:
                    _invalidate_resume_suffix(
                        kb,
                        conn,
                        workflow_id,
                        spec,
                        _managed_rows(conn, workflow_id),
                        events,
                    )
                    events = _list_uc_events(conn, workflow_id)
                if action == "resume" and _paused(events):
                    for held_id in _pause_held_tasks(events):
                        task = kb.get_task(conn, held_id)
                        if task is not None and task.status == "blocked" and task.block_kind == "transient":
                            kb.unblock_task(conn, held_id)
                            _append_uc_event(
                                conn,
                                workflow_id,
                                "uc_pause_released",
                                {"task_id": held_id},
                            )
                    _append_uc_event(conn, workflow_id, "uc_resumed", {"reason": reason or "operator resume"})
                stop_key = node_id if action == "restart" and node_id else None
                if stop_key in _stopped_nodes(events):
                    for held_id, assignee in _stop_held_tasks(events, node_id=node_id).items():
                        task = kb.get_task(conn, held_id)
                        if task is None or task.status != "blocked":
                            continue
                        if assignee is not None:
                            kb.assign_task(conn, held_id, assignee)
                        if kb.unblock_task(conn, held_id):
                            _append_uc_event(
                                conn,
                                workflow_id,
                                "uc_stop_released",
                                {"task_id": held_id, "logical_node": node_id},
                            )
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_restarted" if action == "restart" else "uc_resumed",
                        {"logical_node": stop_key, "reason": reason or f"operator {action}"},
                    )
                elif action == "restart":
                    raise WorkflowError("workflow or node is not stopped")
                follow_up = True
            elif action == "stop":
                stop_key = node_id if node_id else None
                if stop_key not in _stopped_nodes(events):
                    if node_id and not any(item["id"] == node_id for item in spec["nodes"]):
                        raise WorkflowError("stop node is unknown")
                    candidates = [
                        row
                        for row in _managed_rows(conn, workflow_id)
                        if node_id is None or _packet(row)["ultracode"]["logical_node"] == node_id
                    ]
                    if node_id and not candidates:
                        raise WorkflowError("stop node has not been materialized")
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_stop_requested",
                        {"logical_node": stop_key, "reason": reason or "operator stop"},
                    )
                    pending: list[dict[str, Any]] = []
                    already_held = _stop_held_tasks(events, node_id=node_id)
                    for row in candidates:
                        task = kb.get_task(conn, row["id"])
                        if task is None or task.status in {"done", "archived"}:
                            continue
                        assignee = task.assignee
                        state, current, termination = _hold_task(
                            kb,
                            conn,
                            task.id,
                            reason="Ultracode stopped; restart or resume to continue",
                        )
                        if state == "held" and task.id not in already_held:
                            _append_uc_event(
                                conn,
                                workflow_id,
                                "uc_stop_held",
                                {
                                    "task_id": task.id,
                                    "logical_node": _packet(row)["ultracode"]["logical_node"],
                                    "assignee": assignee,
                                    "termination": termination,
                                },
                            )
                        elif state == "pending":
                            pending.append(
                                {
                                    "task_id": task.id,
                                    "status": current.status if current is not None else None,
                                    "termination": termination,
                                }
                            )
                    if pending:
                        _append_uc_event(
                            conn,
                            workflow_id,
                            "uc_stop_pending",
                            {"logical_node": stop_key, "tasks": pending},
                        )
                        return status_workflow(workflow_id, board=board)
                    if _terminal_event(_list_uc_events(conn, workflow_id)):
                        return status_workflow(workflow_id, board=board)
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_stopped",
                        {"logical_node": stop_key, "reason": reason or "operator stop"},
                    )
            elif action == "approve":
                node = next((item for item in spec["nodes"] if item["id"] == node_id), None)
                if node is None or node["kind"] != "task" or node.get("approval") != "required":
                    raise WorkflowError("approval node is unknown or does not require approval")
                if approval_scope != node.get("approval_scope"):
                    raise WorkflowError("approval scope does not match the immutable workflow spec")
                if node_id not in _approved_nodes(events):
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_approved",
                        {
                            "logical_node": node_id,
                            "approval_scope": approval_scope,
                            "risk": node.get("risk"),
                        },
                    )
                follow_up = True
            else:
                _append_uc_event(
                    conn,
                    workflow_id,
                    "uc_cancel_requested",
                    {"reason": reason or "operator cancellation"},
                )
                pending: list[dict[str, Any]] = []
                for row in _managed_rows(conn, workflow_id):
                    task = kb.get_task(conn, row["id"])
                    if task is None or task.status in {"done", "archived"}:
                        continue
                    state, current, termination = _hold_task(
                        kb,
                        conn,
                        task.id,
                        reason="Ultracode cancellation in progress",
                    )
                    if state == "pending":
                        pending.append(
                            {
                                "task_id": task.id,
                                "status": current.status if current is not None else None,
                                "termination": termination,
                            }
                        )
                        continue
                    if state == "completed":
                        continue
                    current = kb.get_task(conn, task.id)
                    if current is not None and current.status == "done":
                        continue
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_cancel_held",
                        {"task_id": task.id, "termination": termination},
                    )
                    kb.archive_task(conn, task.id)
                if pending:
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_cancel_pending",
                        {"reason": reason or "operator cancellation", "tasks": pending},
                    )
                    return status_workflow(workflow_id, board=board)
                remaining = [
                    row["id"]
                    for row in _managed_rows(conn, workflow_id)
                    if row["status"] not in {"done", "archived"}
                ]
                if remaining:
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_cancel_pending",
                        {"reason": "unfinished nodes remained after cancellation hold", "task_ids": remaining},
                    )
                    return status_workflow(workflow_id, board=board)
                _append_terminal(
                    conn,
                    workflow_id,
                    "CANCELLED",
                    reason or "operator cancellation",
                )
                kb.archive_task(conn, workflow_id)
        finally:
            conn.close()
    if follow_up:
        result = reconcile(workflow_id, board=board)
        if action == "resume":
            result["background_handoff"] = watch_handoff(workflow_id, board=board)
        return result
    return status_workflow(workflow_id, board=board)


def _is_watch_command(args: dict[str, Any]) -> bool:
    command = args.get("command")
    if not isinstance(command, str):
        return False

    def backtick_end(text: str, start: int) -> int | None:
        index = start
        while index < len(text):
            if text[index] == "\\":
                index += 2
            elif text[index] == "`":
                return index
            else:
                index += 1
        return None

    def substitution_end(text: str, start: int) -> int | None:
        quote: str | None = None
        parentheses = 0
        word_start = True
        index = start
        while index < len(text):
            character = text[index]
            if quote == "'":
                if character == "'":
                    quote = None
                index += 1
                continue
            if character == "\\":
                if index + 1 < len(text) and text[index + 1] == "\n":
                    index += 2
                    continue
                word_start = False
                index += 2
                continue
            if character == "'" and quote is None:
                quote = "'"
                word_start = False
                index += 1
                continue
            if character == '"':
                if quote is None:
                    word_start = False
                quote = None if quote == '"' else '"'
                index += 1
                continue
            if character == "#" and quote is None and word_start:
                newline = text.find("\n", index)
                if newline < 0:
                    return None
                index = newline + 1
                word_start = True
                continue
            if character == "`":
                closing = backtick_end(text, index + 1)
                if closing is None:
                    return None
                index = closing + 1
                word_start = False
                continue
            if character == "$" and index + 1 < len(text) and text[index + 1] == "(":
                closing = substitution_end(text, index + 2)
                if closing is None:
                    return None
                index = closing + 1
                word_start = False
                continue
            if quote is None:
                if character == "(":
                    parentheses += 1
                    word_start = True
                elif character == ")":
                    if parentheses == 0:
                        return index
                    parentheses -= 1
                    word_start = True
                elif character.isspace() or character in ";&|<>":
                    word_start = True
                else:
                    word_start = False
            else:
                word_start = False
            index += 1
        return None

    def arithmetic_end(text: str, start: int) -> int | None:
        depth = 0
        quote: str | None = None
        index = start
        while index < len(text):
            character = text[index]
            if quote is not None:
                if character == "\\" and quote == '"':
                    index += 2
                    continue
                if character == quote:
                    quote = None
                index += 1
                continue
            if character == "\\":
                index += 2
                continue
            if character in {"'", '"'}:
                quote = character
                index += 1
                continue
            if character == "`":
                closing = backtick_end(text, index + 1)
                if closing is None:
                    return None
                index = closing + 1
                continue
            if text.startswith("$(", index) and not text.startswith("$((", index):
                closing = substitution_end(text, index + 2)
                if closing is None:
                    return None
                index = closing + 1
                continue
            if character == "(":
                depth += 1
            elif character == ")":
                if depth:
                    depth -= 1
                elif index + 1 < len(text) and text[index + 1] == ")":
                    return index + 2
            index += 1
        return None

    def balanced_expansion_end(text: str, start: int, opening: str, closing: str) -> int | None:
        depth = 1
        quote: str | None = None
        index = start
        while index < len(text):
            character = text[index]
            if quote is not None:
                if character == "\\" and quote == '"':
                    index += 2
                    continue
                if character == quote:
                    quote = None
                index += 1
                continue
            if character == "\\":
                index += 2
                continue
            if character in {"'", '"'}:
                quote = character
                index += 1
                continue
            if character == "`":
                nested = backtick_end(text, index + 1)
                if nested is None:
                    return None
                index = nested + 1
                continue
            if text.startswith("$(", index):
                nested = substitution_end(text, index + 2)
                if nested is None:
                    return None
                index = nested + 1
                continue
            if character == opening:
                depth += 1
            elif character == closing:
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
        return None

    def heredoc_specs(line: str) -> tuple[list[tuple[str, bool, bool]], bool]:
        specs: list[tuple[str, bool, bool]] = []
        unsupported = False
        quote: str | None = None
        word_start = True
        index = 0
        while index < len(line):
            character = line[index]
            if quote is not None:
                if character == "\\" and quote == '"':
                    index += 2
                else:
                    if character == quote:
                        quote = None
                    index += 1
                word_start = False
                continue
            if character == "\\":
                index += 2
                word_start = False
                continue
            if character in {"'", '"'}:
                quote = character
                index += 1
                word_start = False
                continue
            if character == "#" and word_start:
                break
            if line.startswith("${", index) or line.startswith("$[", index):
                opening, closing = ("{", "}") if line.startswith("${", index) else ("[", "]")
                expansion = balanced_expansion_end(line, index + 2, opening, closing)
                if expansion is None:
                    unsupported = True
                    break
                index = expansion
                word_start = False
                continue
            if line.startswith("$((", index) or line.startswith("((", index):
                opening = 3 if line.startswith("$((", index) else 2
                closing = arithmetic_end(line, index + opening)
                if closing is None:
                    unsupported = True
                    break
                index = closing
                word_start = False
                continue
            if line.startswith("<<", index) and not line.startswith("<<<", index):
                cursor = index + 2
                strip_tabs = cursor < len(line) and line[cursor] == "-"
                if strip_tabs:
                    cursor += 1
                while cursor < len(line) and line[cursor] in " \t":
                    cursor += 1
                delimiter: list[str] = []
                delimiter_quote: str | None = None
                ansi_c_quote = False
                quoted = False
                while cursor < len(line):
                    current = line[cursor]
                    if delimiter_quote is not None:
                        quoted = True
                        if current == delimiter_quote:
                            delimiter_quote = None
                            ansi_c_quote = False
                        elif current == "\\" and ansi_c_quote:
                            unsupported = True
                        elif current == "\\" and delimiter_quote == '"' and cursor + 1 < len(line):
                            cursor += 1
                            if line[cursor] in '$`"\\':
                                delimiter.append(line[cursor])
                            elif line[cursor] != "\n":
                                delimiter.extend(("\\", line[cursor]))
                        else:
                            delimiter.append(current)
                        cursor += 1
                        continue
                    if current == "$" and cursor + 1 < len(line) and line[cursor + 1] in {"'", '"'}:
                        quoted = True
                        cursor += 1
                        delimiter_quote = line[cursor]
                        ansi_c_quote = delimiter_quote == "'"
                        cursor += 1
                        continue
                    if current in {"'", '"'}:
                        quoted = True
                        delimiter_quote = current
                        cursor += 1
                        continue
                    if current == "\\" and cursor + 1 < len(line):
                        quoted = True
                        cursor += 1
                        delimiter.append(line[cursor])
                        cursor += 1
                        continue
                    if current.isspace() or current in ";&|<>()":
                        break
                    delimiter.append(current)
                    cursor += 1
                if delimiter:
                    specs.append(("".join(delimiter), quoted, strip_tabs))
                index = max(cursor, index + 2)
                word_start = True
                continue
            word_start = character.isspace() or character in ";&|<>()"
            index += 1
        return specs, unsupported

    def strip_heredocs(text: str) -> tuple[str, list[str], bool]:
        lines = text.splitlines(keepends=True)
        command_lines: list[str] = []
        active_bodies: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            command_lines.append(line)
            specs, unsupported = heredoc_specs(line)
            if unsupported:
                return text, [], True
            index += 1
            for delimiter, quoted, strip_tabs in specs:
                body: list[str] = []
                while index < len(lines):
                    candidate = lines[index].rstrip("\r\n")
                    comparison = candidate.lstrip("\t") if strip_tabs else candidate
                    if comparison == delimiter:
                        index += 1
                        break
                    body.append(lines[index])
                    index += 1
                if not quoted:
                    active_bodies.append("".join(body))
        return "".join(command_lines), active_bodies, False

    def heredoc_substitutions(text: str) -> list[str]:
        nested: list[str] = []
        index = 0
        while index < len(text):
            if text[index] == "\\" and index + 1 < len(text) and text[index + 1] in "\\$`":
                index += 2
                continue
            if text[index] == "`":
                closing = backtick_end(text, index + 1)
                if closing is None:
                    break
                nested.append(text[index + 1 : closing].replace("\\\n", "").replace("\\`", "`"))
                index = closing + 1
                continue
            if text.startswith("$((", index):
                closing = arithmetic_end(text, index + 3)
                if closing is None:
                    break
                nested.extend(heredoc_substitutions(text[index + 3 : closing - 2]))
                index = closing
                continue
            if text[index : index + 2] == "$(":
                closing = substitution_end(text, index + 2)
                if closing is None:
                    break
                nested.append(text[index + 2 : closing])
                index = closing + 1
                continue
            index += 1
        return nested

    command, active_heredocs, unsupported_heredoc = strip_heredocs(command)
    if unsupported_heredoc:
        return False
    substitutions = [
        nested
        for body in active_heredocs
        for nested in heredoc_substitutions(body)
    ]
    arithmetic_expressions: dict[str, str] = {}

    def arithmetic_marker(expression: str) -> str:
        marker = f"__uc_arithmetic_{len(arithmetic_expressions)}__"
        arithmetic_expressions[marker] = expression
        substitutions.extend(heredoc_substitutions(expression))
        return marker

    masked: list[str] = []
    quote: str | None = None
    word_start = True
    index = 0
    while index < len(command):
        character = command[index]
        if quote == "'":
            masked.append(character)
            if character == "'":
                quote = None
            index += 1
            continue
        if character == "\\":
            if index + 1 < len(command) and command[index + 1] == "\n":
                index += 2
                continue
            masked.append(command[index : index + 2])
            word_start = False
            index += 2
            continue
        if character == "'" and quote is None:
            quote = "'"
            masked.append(character)
            word_start = False
            index += 1
            continue
        if character == '"':
            if quote is None:
                word_start = False
            quote = None if quote == '"' else '"'
            masked.append(character)
            index += 1
            continue
        if character == "#" and quote is None and word_start:
            newline = command.find("\n", index)
            if newline < 0:
                break
            masked.append("\n")
            index = newline + 1
            word_start = True
            continue
        if character == "`":
            closing = backtick_end(command, index + 1)
            if closing is None:
                return False
            substitutions.append(
                command[index + 1 : closing].replace("\\\n", "").replace("\\`", "`")
            )
            masked.append("__uc_substitution__")
            index = closing + 1
            word_start = False
            continue
        if command.startswith("$((", index):
            closing = arithmetic_end(command, index + 3)
            if closing is None:
                return False
            masked.append(arithmetic_marker(command[index + 3 : closing - 2]))
            index = closing
            word_start = False
            continue
        if command.startswith("$[", index):
            closing = balanced_expansion_end(command, index + 2, "[", "]")
            if closing is None:
                return False
            masked.append(arithmetic_marker(command[index + 2 : closing - 1]))
            index = closing
            word_start = False
            continue
        if character == "$" and index + 1 < len(command) and command[index + 1] == "(":
            closing = substitution_end(command, index + 2)
            if closing is None:
                return False
            substitutions.append(command[index + 2 : closing])
            masked.append("__uc_substitution__")
            index = closing + 1
            word_start = False
            continue
        if command.startswith("((", index):
            closing = arithmetic_end(command, index + 2)
            if closing is None:
                return False
            masked.append(arithmetic_marker(command[index + 2 : closing - 2]))
            index = closing
            word_start = False
            continue
        masked.append(character)
        if quote is None and (character.isspace() or character in ";&|<>()"):
            word_start = True
        else:
            word_start = False
        index += 1

    if any(_is_watch_command({"command": nested}) for nested in substitutions):
        return True
    command = "".join(masked)
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="();&|<>\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return False

    tokens: list[str] = []
    for word in words:
        if not word or not set(word) <= set("();&|<>\n"):
            tokens.append(word)
            continue
        pending = ""
        for character in word:
            if character in "()\n":
                if pending:
                    tokens.append(pending)
                    pending = ""
                tokens.append(character)
            else:
                pending += character
        if pending:
            tokens.append(pending)

    def command_segments(items: list[str]) -> list[list[str]]:
        segments: list[list[str]] = []
        current: list[str] = []
        index = 0
        while index < len(items):
            word = items[index]
            substitution = word == "$" and index + 1 < len(items) and items[index + 1] == "("
            if substitution or word == "(":
                opening = index + 1 if substitution else index
                depth = 1
                closing = opening + 1
                while closing < len(items) and depth:
                    if items[closing] == "(":
                        depth += 1
                    elif items[closing] == ")":
                        depth -= 1
                    closing += 1
                if depth:
                    current.extend(items[index:])
                    break
                inner = items[opening + 1 : closing - 1]
                segments.extend(command_segments(inner))
                if substitution:
                    current.append("$()")
                elif current:
                    segments.append(current)
                    current = []
                index = closing
                continue
            if word == "\n" or (word and set(word) <= set(";&|")):
                if current:
                    segments.append(current)
                    current = []
            elif word == ")":
                current = []
            else:
                current.append(word)
            index += 1
        if current:
            segments.append(current)
        return segments

    segments = command_segments(tokens)
    known_variables: dict[str, str] = {}
    known_unset: set[str] = set()
    variable_state_tainted = False

    def expand_with(variables: dict[str, str], word: str) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(2)
            return variables.get(name, match.group(0))

        return re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}", replace, word)

    def expand_known(word: str) -> str:
        return expand_with(known_variables, word)

    def arithmetic_without_substitutions(text: str) -> tuple[str, bool]:
        inert: list[str] = []
        cursor = 0
        while cursor < len(text):
            if text[cursor] == "\\" and cursor + 1 < len(text):
                inert.append(text[cursor : cursor + 2])
                cursor += 2
                continue
            if text[cursor] == "`":
                closing = backtick_end(text, cursor + 1)
                if closing is None:
                    return "", False
                inert.append("0")
                cursor = closing + 1
                continue
            if text.startswith("$((", cursor):
                closing = arithmetic_end(text, cursor + 3)
                if closing is None:
                    return "", False
                nested, supported = arithmetic_without_substitutions(text[cursor + 3 : closing - 2])
                if not supported:
                    return "", False
                inert.append(f"({nested})")
                cursor = closing
                continue
            if text.startswith("$[", cursor):
                closing = balanced_expansion_end(text, cursor + 2, "[", "]")
                if closing is None:
                    return "", False
                nested, supported = arithmetic_without_substitutions(text[cursor + 2 : closing - 1])
                if not supported:
                    return "", False
                inert.append(f"({nested})")
                cursor = closing
                continue
            if text.startswith("$(", cursor):
                closing = substitution_end(text, cursor + 2)
                if closing is None:
                    return "", False
                inert.append("0")
                cursor = closing + 1
                continue
            inert.append(text[cursor])
            cursor += 1
        return "".join(inert), True

    def arithmetic_requires_guard(
        expression: str,
        variables: dict[str, str],
        unset_variables: set[str],
        state_tainted: bool,
        nested_value: bool = False,
        seen: set[str] | None = None,
    ) -> bool:
        if any(_is_watch_command({"command": nested}) for nested in heredoc_substitutions(expression)):
            return True
        inert, supported = arithmetic_without_substitutions(expression)
        if not supported:
            return False
        inert = re.sub(r"\b[0-9]+#[0-9A-Za-z@_]+", "0", inert)
        inert = re.sub(r"\b0[xX][0-9A-Fa-f]+", "0", inert)
        visited = seen or set()
        if len(visited) >= 64:
            return False
        names = set(re.findall(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*", inert))
        for name in names:
            if name in visited:
                continue
            if name in variables:
                value = variables[name]
            elif name in unset_variables:
                continue
            elif name in os.environ:
                value = os.environ[name]
            elif state_tainted:
                continue
            elif not nested_value:
                continue
            else:
                continue
            if arithmetic_requires_guard(
                value,
                variables,
                unset_variables,
                state_tainted,
                True,
                visited | {name},
            ):
                return True
        return False

    for segment in segments:
        cleaned: list[str] = []
        index = 0
        while index < len(segment):
            word = segment[index]
            if "<" in word or ">" in word:
                if set(word) <= set("<>&"):
                    if cleaned and cleaned[-1].isdigit():
                        cleaned.pop()
                    index += 2
                    continue
            cleaned.append(word)
            index += 1

        arithmetic_variables = dict(known_variables)
        arithmetic_unset = set(known_unset)
        for word in cleaned:
            for marker, expression in arithmetic_expressions.items():
                if marker in word and arithmetic_requires_guard(
                    expression,
                    arithmetic_variables,
                    arithmetic_unset,
                    variable_state_tainted,
                ):
                    return True
            assignment = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", word)
            if assignment:
                name, value = assignment.groups()
                arithmetic_variables[name] = expand_with(arithmetic_variables, value)
                arithmetic_unset.discard(name)

        assignments = cleaned[1:] if cleaned[:1] in (["export"], ["readonly"]) else cleaned
        if assignments and all(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word) for word in assignments
        ):
            for assignment in assignments:
                name, value = assignment.split("=", 1)
                known_variables[name] = expand_known(value)
                known_unset.discard(name)
            continue

        if cleaned[:1] == ["unset"]:
            function_only = any("f" in word[1:] for word in cleaned[1:] if word.startswith("-"))
            if not function_only:
                for name in cleaned[1:]:
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                        known_variables.pop(name, None)
                        known_unset.add(name)
            continue

        expanded_cleaned: list[str] = []
        for word in cleaned:
            expanded = expand_known(word)
            if expanded != word and known_variables.get("IFS", " \t\n"):
                separators = re.escape(known_variables.get("IFS", " \t\n"))
                expanded_cleaned.extend(
                    field for field in re.split(f"[{separators}]+", expanded) if field
                )
            else:
                expanded_cleaned.append(expanded)
        cleaned = expanded_cleaned

        index = 0
        while index < len(cleaned) and cleaned[index] in {
            "!", "{", "if", "then", "elif", "else", "while", "until", "do",
        }:
            index += 1
        while index < len(cleaned) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", cleaned[index]):
            index += 1
        while index < len(cleaned):
            executable_word = expand_known(cleaned[index])
            executable = Path(executable_word).name
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", cleaned[index]):
                index += 1
                continue
            if executable == "env":
                index += 1
                while index < len(cleaned):
                    word = cleaned[index]
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word):
                        index += 1
                    elif word == "--":
                        index += 1
                        break
                    elif word in {"-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}:
                        index += 1
                    elif word in {"-u", "--unset", "-C", "--chdir", "--argv0"}:
                        index += 2
                    elif word.startswith(("--unset=", "--chdir=", "--argv0=", "-u", "-C")):
                        index += 1
                    else:
                        break
                continue
            if executable == "command":
                index += 1
                while index < len(cleaned) and cleaned[index] in {"-p", "--"}:
                    index += 1
                continue
            if executable == "builtin":
                index += 1
                continue
            if executable in {"noglob", "nocorrect"}:
                index += 1
                continue
            if executable == "exec":
                index += 1
                while index < len(cleaned):
                    if cleaned[index] in {"-c", "-l"}:
                        index += 1
                    elif cleaned[index] == "-a":
                        index += 2
                    elif cleaned[index] == "--":
                        index += 1
                        break
                    else:
                        break
                continue
            if executable == "time":
                index += 1
                while index < len(cleaned) and cleaned[index] in {"-p", "--"}:
                    index += 1
                continue
            if executable == "nohup":
                index += 1
                if index < len(cleaned) and cleaned[index] == "--":
                    index += 1
                continue
            if executable == "nice":
                index += 1
                while index < len(cleaned):
                    option = cleaned[index]
                    if option == "--":
                        index += 1
                        break
                    if option in {"-n", "--adjustment"}:
                        index += 2
                        continue
                    if option.startswith("--adjustment=") or re.fullmatch(r"-\d+", option):
                        index += 1
                        continue
                    break
                continue
            if executable == "eval":
                evaluated = " ".join(expand_known(word) for word in cleaned[index + 1 :])
                if evaluated and _is_watch_command({"command": evaluated}):
                    return True
                known_variables.clear()
                known_unset.clear()
                variable_state_tainted = True
                index = len(cleaned)
                break
            if executable_word == "." or executable == "source":
                known_variables.clear()
                known_unset.clear()
                variable_state_tainted = True
                index = len(cleaned)
                break
            if executable in {
                "declare", "export", "getopts", "let", "local", "mapfile", "read",
                "readarray", "readonly", "typeset", "unset",
            } or (executable == "printf" and "-v" in cleaned[index + 1 :]):
                known_variables.clear()
                known_unset.clear()
                variable_state_tainted = True
                index = len(cleaned)
                break
            if executable in {"sh", "bash", "dash", "ksh", "zsh"}:
                command_index = len(cleaned)
                for option_index in range(index + 1, len(cleaned)):
                    option = cleaned[option_index]
                    if option == "-c" or (
                        option.startswith("-")
                        and not option.startswith("--")
                        and "c" in option[1:]
                    ):
                        command_index = option_index + 1
                        break
                if command_index < len(cleaned) and _is_watch_command(
                    {"command": expand_known(cleaned[command_index])}
                ):
                    return True
                index = len(cleaned)
                break
            break

        if index >= len(cleaned):
            continue
        executable_word = expand_known(cleaned[index])
        if Path(executable_word).name != "hermes":
            continue
        position = index + 1
        no_value_options = {
            "-h", "--help", "--version", "-V", "--no-restore-cwd", "--worktree", "-w",
            "--accept-hooks", "--yolo", "--pass-session-id", "--ignore-user-config",
            "--ignore-rules", "--safe-mode", "--tui", "--cli", "--dev",
        }
        value_options = {
            "-p", "--profile", "-z", "--oneshot", "--usage-file", "-m", "--model",
            "--provider", "--reasoning", "-t", "--toolsets", "--resume", "-r",
            "--continue", "-c", "--skills", "-s",
        }
        while position < len(cleaned):
            word = expand_known(cleaned[position])
            if word == "--":
                position += 1
                break
            if word in no_value_options:
                position += 1
                continue
            if word in value_options:
                position += 2
                continue
            if word.startswith(tuple(f"{option}=" for option in value_options if option.startswith("--"))):
                position += 1
                continue
            if len(word) > 2 and word[:2] in {"-p", "-z", "-m", "-t", "-r", "-c", "-s"}:
                position += 1
                continue
            break
        subcommand = [expand_known(word) for word in cleaned[position : position + 2]]
        if len(subcommand) == 2 and subcommand == ["ultracode", "watch"]:
            return True
    return False


def pre_tool_call(
    *,
    tool_name: str = "",
    args: Any = None,
    task_id: str = "",
    board: str | None = None,
    session_id: str = "",
    **_: Any,
) -> dict[str, str] | None:
    """Keep managed workers inside the runtime-owned lifecycle."""
    args = args if isinstance(args, dict) else {}
    if tool_name == "terminal" and _is_watch_command(args):
        if args.get("background") is not True or args.get("notify_on_complete") is not True:
            return {
                "action": "block",
                "message": (
                    "Ultracode watch must run once with background=true and "
                    "notify_on_complete=true; then return to the user."
                ),
            }
    if tool_name == "process" and args.get("session_id") in _WATCHER_PROCESSES:
        if args.get("action") in {"wait", "poll", "log"}:
            return {
                "action": "block",
                "message": "Ultracode watcher is notification-owned; do not wait, poll, or read its log.",
            }
    task_id = _worker_task_id(task_id)
    if not task_id:
        return None
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        packet = json.loads(task.body or "") if task is not None else {}
    finally:
        conn.close()
    if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
        return None
    try:
        active_run_id = _authorize_active_claim(task, task_id)
    except WorkflowError as exc:
        return {"action": "block", "message": f"Ultracode managed action rejected: {exc}"}

    active_claim = task.claim_lock
    if not active_claim:
        return {"action": "block", "message": "Ultracode active claim is unavailable"}
    lifecycle_marker = _attempt_lifecycle_marker(task_id, active_run_id, active_claim)
    inherited_marker = os.environ.get(LIFECYCLE_MARKER_ENV, "")
    if inherited_marker and not hmac.compare_digest(inherited_marker, lifecycle_marker):
        return {"action": "block", "message": "Ultracode attempt lifecycle marker conflicts"}
    os.environ[LIFECYCLE_MARKER_ENV] = lifecycle_marker

    execution = packet.get("execution", {}) if isinstance(packet, dict) else {}
    allowed_tools = execution.get("allowed_tools", [])
    if tool_name in FORBIDDEN_LEAF_TOOLS:
        return {
            "action": "block",
            "message": "Ultracode-managed workers may not create nested work.",
        }
    if isinstance(allowed_tools, list) and tool_name not in allowed_tools:
        return {"action": "block", "message": f"{tool_name} is outside this leaf's tool allowlist"}
    if tool_name == "kanban_complete":
        metadata = args.get("metadata")
        submission = metadata.get("ultracode_submission") if isinstance(metadata, dict) else None
        if not isinstance(submission, dict):
            return {
                "action": "block",
                "message": (
                    "Ultracode-managed completion requires "
                    "metadata.ultracode_submission with verdict, outputs, and artifacts."
                ),
            }
        payload = {
            "verdict": submission.get("verdict"),
            "summary": args.get("summary") or args.get("result"),
            "outputs": submission.get("outputs"),
            "artifacts": submission.get("artifacts", args.get("artifacts", [])),
        }
        try:
            result = complete_current_node(
                payload,
                task_id=task_id,
                board=board,
            )
            message = f"Ultracode completion accepted; core duplicate suppressed. Status: {result['status']}"
        except Exception as exc:  # fail closed at the lifecycle trust boundary
            message = f"Ultracode completion rejected; core completion suppressed: {exc}"
        return {"action": "block", "message": message}

    if tool_name == "kanban_block":
        try:
            result = block_current_node(
                {
                    "reason": args.get("reason"),
                    "kind": args.get("kind") or "needs_input",
                },
                task_id=task_id,
                board=board,
            )
            message = f"Ultracode block accepted; core duplicate suppressed. Status: {result['status']}"
        except Exception as exc:  # fail closed at the lifecycle trust boundary
            message = f"Ultracode block rejected; core block suppressed: {exc}"
        return {"action": "block", "message": message}

    return None


def post_tool_call(
    *,
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    task_id: str = "",
    board: str | None = None,
    session_id: str = "",
    **_: Any,
) -> dict[str, Any] | None:
    """Reconcile explicit core completion after its durable transaction closes."""
    args = args if isinstance(args, dict) else {}
    if tool_name == "terminal" and _is_watch_command(args):
        try:
            payload = json.loads(result) if isinstance(result, str) else result
        except json.JSONDecodeError:
            payload = None
        process_id = payload.get("session_id") if isinstance(payload, dict) else None
        if isinstance(process_id, str) and process_id:
            _WATCHER_PROCESSES[process_id] = session_id
        return None
    if tool_name == "process" and args.get("action") == "kill":
        process_id = args.get("session_id")
        try:
            payload = json.loads(result) if isinstance(result, str) else result
        except json.JSONDecodeError:
            payload = None
        if (
            isinstance(process_id, str)
            and isinstance(payload, dict)
            and payload.get("status") in {"killed", "already_exited"}
        ):
            _WATCHER_PROCESSES.pop(process_id, None)
        return None
    if tool_name != "kanban_complete":
        return None
    completed_task = args.get("task_id") or task_id
    if not isinstance(completed_task, str) or not completed_task:
        return None
    return lifecycle_observe(task_id=completed_task, board=board)

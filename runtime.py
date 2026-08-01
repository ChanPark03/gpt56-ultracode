"""Finite Hermes-native workflow runtime.

The controller intentionally reuses Hermes Kanban instead of implementing a
scheduler.  This module stays importable without plugin registration so its
trust-boundary validation can be tested directly.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import fcntl

SCHEMA_VERSION = "hermes.ultracode/v1"
NODE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
REF_RE = re.compile(r"\$\{nodes\.([a-z][a-z0-9_-]{0,63})\.outputs\.([a-z][a-z0-9_-]{0,63})\}")
ANY_REF_RE = re.compile(r"\$\{([^}]+)\}")
TOP_KEYS = {"schema", "name", "request", "budget", "nodes"}
BUDGET_KEYS = {"max_physical_nodes", "max_active", "max_elapsed_seconds"}
TASK_KEYS = {
    "id", "kind", "needs", "profile", "mode", "prompt", "skills",
    "workspace", "max_runtime_seconds", "max_retries", "outputs",
    "approval", "risk", "approval_scope", "when",
}
LOOP_KEYS = {
    "id", "kind", "needs", "max_iterations", "progress_key", "until",
    "check", "fix", "when",
}
TEMPLATE_KEYS = {
    "profile", "mode", "prompt", "skills", "workspace",
    "max_runtime_seconds", "max_retries", "outputs", "approval", "risk",
    "approval_scope",
}
WORKSPACE_KEYS = {"kind", "path"}
CONDITION_KEYS = {"node", "field", "equals", "in", "exists"}
MODES = {"read", "write", "review", "synthesize"}
WORKSPACE_KINDS = {"scratch", "dir", "worktree"}

DEFAULT_CEILINGS = {
    "max_physical_nodes": 32,
    "max_active": 8,
    "max_loop_iterations": 3,
    "max_node_runtime_seconds": 3600,
    "max_workflow_elapsed_seconds": 7200,
}


class WorkflowError(ValueError):
    """A workflow cannot be admitted safely."""


class BudgetExhausted(WorkflowError):
    """A finite workflow budget prevents further materialization."""


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value: object) -> str:
    return f"sha256:{hashlib.sha256(canonical_json(value).encode()).hexdigest()}"


def discover_profiles() -> set[str]:
    home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser().resolve()
    base = home.parent.parent if home.parent.name == "profiles" else home
    profiles = base / "profiles"
    if not profiles.is_dir():
        return set()
    return {path.name for path in profiles.iterdir() if (path / "config.yaml").is_file()}


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise WorkflowError(f"{label} must be an object")
    return value


def _unknown(obj: dict[str, Any], allowed: set[str], label: str) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        raise WorkflowError(f"unknown {label} field(s): {', '.join(extra)}")


def _positive_int(value: object, label: str, ceiling: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WorkflowError(f"{label} must be a positive integer")
    if value > ceiling:
        raise WorkflowError(f"{label} exceeds ceiling {ceiling}")
    return value


def _string(value: object, label: str, *, maximum: int = 20_000) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkflowError(f"{label} must be a non-empty string")
    if len(value.encode()) > maximum:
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


def _validate_agent(
    value: object,
    *,
    label: str,
    profiles: set[str],
    ceilings: dict[str, int],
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
    if profile == "codexsolreviewer" and mode == "write":
        raise WorkflowError("reviewer profile cannot use write mode")
    _string(node.get("prompt"), f"{label}.prompt")
    _validate_workspace(node.get("workspace", {"kind": "scratch"}), f"{label}.workspace")
    _positive_int(
        node.get("max_runtime_seconds"),
        f"{label}.max_runtime_seconds",
        ceilings["max_node_runtime_seconds"],
    )
    retries = node.get("max_retries", 0)
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 5:
        raise WorkflowError(f"{label}.max_retries must be between 0 and 5")
    if mode == "write" and retries:
        raise WorkflowError(f"{label} write nodes cannot enable automatic retry")
    outputs = _string_list(node.get("outputs", []), f"{label}.outputs", ids=True)
    if not outputs:
        raise WorkflowError(f"{label}.outputs must declare at least one key")
    _string_list(node.get("skills", []), f"{label}.skills")
    approval = node.get("approval", "none")
    if approval not in {"none", "required"}:
        raise WorkflowError(f"{label}.approval must be none or required")
    if approval == "required":
        _string(node.get("risk"), f"{label}.risk", maximum=256)
        _string(node.get("approval_scope"), f"{label}.approval_scope", maximum=1024)
    if not template and "when" in node:
        _validate_condition(node["when"], f"{label}.when")
    return node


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
    ceilings = {**DEFAULT_CEILINGS, **(ceilings or {})}
    root = _mapping(spec, "workflow")
    _unknown(root, TOP_KEYS, "workflow")
    if root.get("schema") != SCHEMA_VERSION:
        raise WorkflowError(f"schema must be {SCHEMA_VERSION}")
    _string(root.get("name"), "workflow.name", maximum=256)
    _string(root.get("request"), "workflow.request")

    budget = _mapping(root.get("budget"), "workflow.budget")
    _unknown(budget, BUDGET_KEYS, "workflow.budget")
    max_nodes = _positive_int(
        budget.get("max_physical_nodes"), "max_physical_nodes", ceilings["max_physical_nodes"]
    )
    max_active = _positive_int(budget.get("max_active"), "max_active", ceilings["max_active"])
    _positive_int(
        budget.get("max_elapsed_seconds"),
        "max_elapsed_seconds",
        ceilings["max_workflow_elapsed_seconds"],
    )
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
            _validate_agent(node, label=f"node {node_id}", profiles=profiles, ceilings=ceilings, template=False)
            worst_physical += 1
        elif kind == "loop":
            _unknown(node, LOOP_KEYS, f"node {node_id}")
            iterations = _positive_int(
                node.get("max_iterations"),
                f"node {node_id}.max_iterations",
                ceilings["max_loop_iterations"],
            )
            _id(node.get("progress_key"), f"node {node_id}.progress_key")
            until = _mapping(node.get("until"), f"node {node_id}.until")
            unknown_until = sorted(set(until) - {"field", "equals"})
            if unknown_until or set(until) != {"field", "equals"}:
                raise WorkflowError(f"node {node_id}.until requires field and equals")
            _id(until.get("field"), f"node {node_id}.until.field")
            check = _validate_agent(
                node.get("check"), label=f"node {node_id}.check", profiles=profiles,
                ceilings=ceilings, template=True,
            )
            fix = _validate_agent(
                node.get("fix"), label=f"node {node_id}.fix", profiles=profiles,
                ceilings=ceilings, template=True,
            )
            if until["field"] not in check["outputs"]:
                raise WorkflowError(f"node {node_id}.until field is not a check output")
            if node["progress_key"] not in fix["outputs"]:
                raise WorkflowError(f"node {node_id}.progress_key is not a fix output")
            if "when" in node:
                _validate_condition(node["when"], f"node {node_id}.when")
            _string_list(node.get("needs", []), f"node {node_id}.needs", ids=True)
            worst_physical += iterations * 2 - 1
        else:
            raise WorkflowError(f"node {node_id}.kind must be task or loop")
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

    for node_id, node in by_id.items():
        condition = node.get("when")
        if condition:
            source = condition["node"]
            if source not in by_id:
                raise WorkflowError(f"node {node_id}.when references unknown node {source}")
            source_outputs = (
                by_id[source]["outputs"] if by_id[source]["kind"] == "task"
                else by_id[source]["check"]["outputs"]
            )
            if condition["field"] not in source_outputs:
                raise WorkflowError(f"node {node_id}.when field is not declared by {source}")

        prompt_values = [node.get("prompt", "")]
        if node["kind"] == "loop":
            prompt_values = [node["check"]["prompt"], node["fix"]["prompt"]]
        for prompt in prompt_values:
            for expression in ANY_REF_RE.findall(prompt):
                if expression == "request":
                    continue
                match = re.fullmatch(
                    r"nodes\.([a-z][a-z0-9_-]{0,63})\.outputs\.([a-z][a-z0-9_-]{0,63})",
                    expression,
                )
                if not match:
                    raise WorkflowError(f"unsupported data reference: {expression}")
                source, field = match.groups()
                if source not in by_id:
                    raise WorkflowError(f"reference uses unknown node {source}")
                outputs = (
                    by_id[source]["outputs"] if by_id[source]["kind"] == "task"
                    else by_id[source]["check"]["outputs"]
                )
                if field not in outputs:
                    raise WorkflowError(f"reference output not_declared: {source}.{field}")

    write_nodes = [
        (node_id, node)
        for node_id, node in by_id.items()
        if node["kind"] == "task" and node["mode"] == "write"
    ]
    ancestors = {node_id: _ancestors(node_id, deps) for node_id in by_id}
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

    return json.loads(canonical_json(root))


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
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _append_uc_event(conn, task_id: str, kind: str, payload: dict[str, Any]) -> None:
    kb = _kanban()
    required = {
        "tasks": {"id", "status", "body", "idempotency_key"},
        "task_runs": {"id", "task_id", "metadata", "status"},
        "task_events": {"id", "task_id", "kind", "payload"},
    }
    for table, columns in required.items():
        actual = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing = columns - actual
        if missing:
            raise WorkflowError(f"Kanban schema drift in {table}: missing {sorted(missing)}")
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, kind, payload)


def _event_payload(event) -> dict[str, Any]:
    payload = event.payload
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {}
    return payload if isinstance(payload, dict) else {}


def _load_root(conn, workflow_id: str):
    kb = _kanban()
    root = kb.get_task(conn, workflow_id)
    if root is None:
        raise WorkflowError(f"unknown workflow: {workflow_id}")
    try:
        spec = json.loads(root.body or "")
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"workflow {workflow_id} root spec is corrupt") from exc
    events = kb.list_events(conn, workflow_id)
    created = next((event for event in events if event.kind == "uc_created"), None)
    if created is None:
        raise WorkflowError(f"task {workflow_id} is not an Ultracode workflow")
    expected = _event_payload(created).get("spec_digest")
    if expected != digest(spec):
        raise WorkflowError(f"workflow {workflow_id} immutable spec digest changed")
    return root, spec, events


def _managed_rows(conn, workflow_id: str):
    rows = conn.execute(
        # ponytail: bounded to <=32 cards; replace with a window query only if
        # workflow ceilings grow enough for this correlated lookup to matter.
        "SELECT t.id, t.status, t.assignee, t.body, r.metadata AS metadata, "
        "t.idempotency_key, t.current_run_id, t.max_runtime_seconds, t.created_at "
        "FROM tasks t LEFT JOIN task_runs r ON r.id = ("
        "SELECT MAX(r2.id) FROM task_runs r2 WHERE r2.task_id=t.id) "
        "WHERE t.idempotency_key LIKE ?",
        (f"ultracode:{workflow_id}:%",),
    ).fetchall()
    kb = _kanban()
    event_order = {
        _event_payload(event).get("task_id"): event.id
        for event in kb.list_events(conn, workflow_id)
        if event.kind == "uc_node_materialized"
    }
    return sorted(rows, key=lambda row: (event_order.get(row["id"], 0), row["id"]))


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


def _completed_row_error(
    row,
    *,
    workflow_id: str,
    spec_digest: str,
    rows_by_id: dict[str, Any],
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


def _completed_rows_error(rows, *, workflow_id: str, spec_digest: str) -> str | None:
    rows_by_id = {row["id"]: row for row in rows}
    for row in rows:
        error = _completed_row_error(
            row,
            workflow_id=workflow_id,
            spec_digest=spec_digest,
            rows_by_id=rows_by_id,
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
    return {
        _event_payload(event).get("logical_node")
        for event in events
        if event.kind == "uc_node_skipped" and _event_payload(event).get("logical_node")
    }


def _terminal_event(events) -> dict[str, Any] | None:
    for event in reversed(events):
        if event.kind == "uc_terminal":
            return _event_payload(event)
    return None


def _loop_passed(events) -> set[str]:
    return {
        _event_payload(event).get("logical_node")
        for event in events
        if event.kind == "uc_loop_passed" and _event_payload(event).get("logical_node")
    }


def _paused(events) -> bool:
    for event in reversed(events):
        if event.kind == "uc_paused":
            return True
        if event.kind == "uc_resumed":
            return False
    return False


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


def _node_outputs(rows_by_logical: dict[str, list[Any]], node_id: str) -> dict[str, Any]:
    done = [row for row in rows_by_logical.get(node_id, []) if row["status"] == "done"]
    if not done:
        return {}
    uc = _metadata(done[-1]).get("ultracode", {})
    return uc.get("outputs", {}) if isinstance(uc.get("outputs"), dict) else {}


def _node_output_digest(rows_by_logical: dict[str, list[Any]], node_id: str) -> str | None:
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


def _resolve_prompt(prompt: str, request: str, rows_by_logical: dict[str, list[Any]]) -> str:
    resolved = prompt.replace("${request}", request)

    def replace(match: re.Match[str]) -> str:
        value = _node_outputs(rows_by_logical, match.group(1)).get(match.group(2))
        return value if isinstance(value, str) else canonical_json(value)

    return REF_RE.sub(replace, resolved)


def _materialize_task(
    conn,
    *,
    workflow_id: str,
    root,
    spec: dict[str, Any],
    node: dict[str, Any],
    rows_by_logical: dict[str, list[Any]],
    iteration: int = 0,
    physical_node: str | None = None,
    parent_rows_override: list[Any] | None = None,
) -> str:
    kb = _kanban()
    physical = physical_node or f"{node['id']}.{iteration}"
    parent_rows = list(parent_rows_override or [])
    if parent_rows_override is None:
        for parent in node.get("needs", []):
            done = [row for row in rows_by_logical.get(parent, []) if row["status"] == "done"]
            if done:
                parent_rows.append(done[-1])
    prompt = _resolve_prompt(node["prompt"], spec["request"], rows_by_logical)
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
        ],
    }
    input_digest = digest(input_data)
    key = f"ultracode:{workflow_id}:{node['id']}:{iteration}:{input_digest}"
    existing = conn.execute(
        "SELECT id FROM tasks WHERE idempotency_key=? AND status!='archived' ORDER BY created_at DESC LIMIT 1",
        (key,),
    ).fetchone()
    if existing:
        return existing["id"]
    elapsed = max(0, int(time.time()) - int(root.created_at))
    remaining = int(spec["budget"]["max_elapsed_seconds"]) - elapsed
    if remaining <= 0:
        raise BudgetExhausted("workflow elapsed budget exhausted")
    runtime_cap = min(int(node["max_runtime_seconds"]), remaining)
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
        "completion": (
            "Call ultracode_node(action='complete'|'block', args=...). "
            "If ultracode_node is not exposed by the active model runtime, use "
            "kanban_complete(summary=..., metadata={'ultracode_submission': "
            "{'verdict': ..., 'outputs': {...}, 'artifacts': [...]}}) or "
            "kanban_block(reason=..., kind=...); the plugin bridge owns the transition."
        ),
    }
    workspace = node.get("workspace", {"kind": "scratch"})
    task_id = kb.create_task(
        conn,
        title=f"[UC {workflow_id}] {physical}",
        body=canonical_json(packet),
        assignee=node["profile"],
        parents=[row["id"] for row in parent_rows],
        created_by="gpt56-ultracode-runtime",
        workspace_kind=workspace["kind"],
        workspace_path=workspace.get("path"),
        idempotency_key=key,
        max_runtime_seconds=runtime_cap,
        skills=node.get("skills", []),
        max_retries=node.get("max_retries", 0),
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


def _advance_loop(
    conn,
    *,
    workflow_id: str,
    root,
    spec: dict[str, Any],
    node: dict[str, Any],
    rows_by_logical: dict[str, list[Any]],
) -> str:
    """Advance one bounded loop edge. Returns progress, waiting, or terminal."""
    rows = rows_by_logical.get(node["id"], [])
    if not rows:
        _materialize_task(
            conn,
            workflow_id=workflow_id,
            root=root,
            spec=spec,
            node=_loop_agent(node, "check", needs=list(node.get("needs", []))),
            rows_by_logical=rows_by_logical,
            physical_node=f"{node['id']}.check.0",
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
                    "output_digest": _metadata(latest).get("ultracode", {}).get("output_digest"),
                },
            )
            return "progress"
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
            node=_loop_agent(node, "fix", needs=[]),
            rows_by_logical=rows_by_logical,
            physical_node=f"{node['id']}.fix.{iteration}",
            iteration=iteration,
            parent_rows_override=[latest],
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
    before = digest({"progress": check_outputs.get(progress_key)})
    after = digest({"progress": outputs.get(progress_key)})
    if before == after:
        _append_terminal(
            conn,
            workflow_id,
            "NO_PROGRESS",
            "fix produced no verified progress",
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
    _materialize_task(
        conn,
        workflow_id=workflow_id,
        root=root,
        spec=spec,
        node=_loop_agent(node, "check", needs=[]),
        rows_by_logical=rows_by_logical,
        physical_node=f"{node['id']}.check.{iteration + 1}",
        iteration=iteration + 1,
        parent_rows_override=[latest],
    )
    return "progress"


def create_workflow(
    spec: object,
    *,
    board: str | None = None,
    profiles: set[str] | None = None,
    ceilings: dict[str, int] | None = None,
) -> dict[str, Any]:
    kb = _kanban()
    validated = validate_spec(spec, profiles=profiles or discover_profiles(), ceilings=ceilings)
    conn = kb.connect(board=board)
    try:
        workflow_id = kb.create_task(
            conn,
            title=f"[UC] {validated['name']}",
            body=canonical_json(validated),
            assignee=None,
            created_by="gpt56-ultracode-runtime",
            initial_status="blocked",
        )
        _append_uc_event(
            conn,
            workflow_id,
            "uc_created",
            {"schema": SCHEMA_VERSION, "spec_digest": digest(validated), "status": "RUNNING"},
        )
    finally:
        conn.close()
    return reconcile(workflow_id, board=board)


def status_workflow(workflow_id: str, *, board: str | None = None) -> dict[str, Any]:
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        root, spec, events = _load_root(conn, workflow_id)
        rows = _managed_rows(conn, workflow_id)
        rows_by_logical = _by_logical(rows)
        skipped = _skipped(events)
        passed_loops = _loop_passed(events)
        paused = _paused(events)
        approved = _approved_nodes(events)
        terminal = _terminal_event(events)
        logical: dict[str, str] = {}
        for node in spec["nodes"]:
            node_id = node["id"]
            physical = rows_by_logical.get(node_id, [])
            if node_id in skipped:
                logical[node_id] = "skipped"
            elif node["kind"] == "loop" and node_id in passed_loops:
                logical[node_id] = "done"
            elif terminal and terminal.get("logical_node") == node_id:
                logical[node_id] = str(terminal.get("status", "blocked")).lower()
            elif node["kind"] == "task" and any(row["status"] == "done" for row in physical):
                logical[node_id] = "done"
            elif physical:
                logical[node_id] = physical[-1]["status"]
            else:
                logical[node_id] = "pending"
        if terminal:
            status = str(terminal.get("status") or "BLOCKED").upper()
        elif root.status == "done":
            status = "DONE"
        elif paused:
            status = "PAUSED"
        elif any(row["status"] == "blocked" for row in rows):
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
        return {
            "workflow_id": workflow_id,
            "schema": spec["schema"],
            "spec_digest": digest(spec),
            "status": status,
            "nodes": logical,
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
            "actionable_count": actionable,
            "reconcile_needed": any(value == "pending" for value in logical.values()),
        }
    finally:
        conn.close()


def lifecycle_observe(task_id: str = "", board: str | None = None, **event: Any) -> dict[str, Any]:
    """Read-only lifecycle identity probe safe to call inside core transactions."""
    if not task_id:
        return {"managed": False}
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            return {"managed": False}
        identity = json.loads(task.body or "").get("ultracode", {})
        return {"managed": True, **identity, "task_id": task_id, "event": event}
    finally:
        conn.close()


def reconcile_all(*, board: str | None = None) -> list[dict[str, Any]]:
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        workflow_ids = [
            row["task_id"]
            for row in conn.execute(
                "SELECT DISTINCT e.task_id FROM task_events e "
                "JOIN tasks t ON t.id=e.task_id "
                "WHERE e.kind='uc_created' AND t.status NOT IN ('done','archived') "
                "ORDER BY e.task_id"
            ).fetchall()
        ]
    finally:
        conn.close()
    return [reconcile(workflow_id, board=board) for workflow_id in workflow_ids]


def reconcile(workflow_id: str, *, board: str | None = None) -> dict[str, Any]:
    kb = _kanban()
    with workflow_lock(workflow_id, board=board):
        conn = kb.connect(board=board)
        try:
            root, spec, events = _load_root(conn, workflow_id)
            terminal = _terminal_event(events)
            if terminal is None or str(terminal.get("status", "")).upper() == "DONE":
                rows = _managed_rows(conn, workflow_id)
                completion_error = _completed_rows_error(
                    rows,
                    workflow_id=workflow_id,
                    spec_digest=digest(spec),
                )
                if completion_error:
                    _append_uc_event(
                        conn,
                        workflow_id,
                        "uc_reconcile_error",
                        {"reason": completion_error},
                    )
                    _append_terminal(conn, workflow_id, "BLOCKED", completion_error)
                    return status_workflow(workflow_id, board=board)
            if root.status == "done" or terminal:
                return status_workflow(workflow_id, board=board)
            if _paused(events):
                return status_workflow(workflow_id, board=board)
            node_by_id = {node["id"]: node for node in spec["nodes"]}
            skipped = _skipped(events)
            passed_loops = _loop_passed(events)
            approved = _approved_nodes(events)
            made_progress = True
            terminated = False
            while made_progress and not terminated:
                made_progress = False
                rows = _managed_rows(conn, workflow_id)
                rows_by_logical = _by_logical(rows)
                done_tasks = {
                    node_id
                    for node_id, physical in rows_by_logical.items()
                    if node_by_id[node_id]["kind"] == "task"
                    and any(row["status"] == "done" for row in physical)
                }
                terminal_nodes = done_tasks | skipped | passed_loops
                active = sum(row["status"] in {"ready", "running", "todo"} for row in rows)
                if active >= int(spec["budget"]["max_active"]):
                    break
                for node in spec["nodes"]:
                    node_id = node["id"]
                    if node_id in terminal_nodes:
                        continue
                    if not set(node.get("needs", [])).issubset(terminal_nodes):
                        continue
                    condition = node.get("when")
                    if condition and not _condition_matches(
                        condition, _node_outputs(rows_by_logical, condition["node"])
                    ):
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
                        made_progress = True
                        active += 1
                        if active >= int(spec["budget"]["max_active"]):
                            break
                        continue
                    try:
                        advanced = _advance_loop(
                            conn,
                            workflow_id=workflow_id,
                            root=root,
                            spec=spec,
                            node=node,
                            rows_by_logical=rows_by_logical,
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
                    if advanced == "terminal":
                        terminated = True
                        break
                    if advanced == "progress":
                        events = kb.list_events(conn, workflow_id)
                        passed_loops = _loop_passed(events)
                        made_progress = True
                        break

            if not terminated:
                rows = _managed_rows(conn, workflow_id)
                rows_by_logical = _by_logical(rows)
                events = kb.list_events(conn, workflow_id)
                passed_loops = _loop_passed(events)
                done_tasks = {
                    node_id
                    for node_id, physical in rows_by_logical.items()
                    if node_by_id[node_id]["kind"] == "task"
                    and any(row["status"] == "done" for row in physical)
                }
                if all(node["id"] in done_tasks | skipped | passed_loops for node in spec["nodes"]):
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
    task_id = task_id or os.environ.get("HERMES_KANBAN_TASK")
    if not task_id:
        raise WorkflowError("managed task_id is required")
    expected_run_id = _run_fence(task_id, expected_run_id)
    verdict = args.get("verdict")
    summary = args.get("summary")
    outputs = args.get("outputs")
    artifacts = args.get("artifacts", [])
    if not isinstance(verdict, str) or not verdict.strip():
        raise WorkflowError("completion verdict must be a non-empty string")
    if not isinstance(summary, str) or not summary.strip():
        raise WorkflowError("completion summary must be a non-empty string")
    if not isinstance(outputs, dict):
        raise WorkflowError("completion outputs must be an object")
    if not isinstance(artifacts, list) or not all(isinstance(item, str) for item in artifacts):
        raise WorkflowError("completion artifacts must be a list of paths")

    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            raise WorkflowError(f"task {task_id} is not an Ultracode-managed node")
        if task.status not in {"ready", "running"}:
            raise WorkflowError(f"managed node is already terminal or blocked: {task.status}")
        packet = json.loads(task.body or "")
        identity = packet.get("ultracode", {})
        workflow_id = identity.get("workflow_id")
        if not isinstance(workflow_id, str):
            raise WorkflowError("managed packet is missing workflow identity")
        _load_root(conn, workflow_id)
        declared = packet.get("declared_outputs")
        if not isinstance(declared, list) or set(outputs) != set(declared):
            raise WorkflowError(
                f"completion must provide exactly declared outputs: {sorted(declared or [])}"
            )
        if task.status == "running":
            if expected_run_id is None:
                raise WorkflowError("running node is missing its run fence")
            if task.current_run_id != expected_run_id:
                raise WorkflowError("stale run cannot complete the current node")
        elif expected_run_id is not None:
            raise WorkflowError("stale run cannot complete an unclaimed node")
        artifact_digests: dict[str, str] = {}
        for raw_path in artifacts:
            path = Path(raw_path).expanduser().resolve()
            if not path.is_file():
                raise WorkflowError(f"declared artifact does not exist: {raw_path}")
            artifact_digests[str(path)] = _hash_file(path)
        output_digest = digest(
            {"verdict": verdict, "outputs": outputs, "artifact_digests": artifact_digests}
        )
        metadata = {
            "ultracode": {
                **identity,
                "task_id": task_id,
                "verdict": verdict,
                "outputs": outputs,
                "output_digest": output_digest,
                "artifact_digests": artifact_digests,
                **(
                    {"candidate_revision": outputs["candidate_revision"]}
                    if "candidate_revision" in outputs
                    else {}
                ),
            }
        }
        if artifacts:
            metadata["artifacts"] = [str(Path(path).expanduser().resolve()) for path in artifacts]
        completed = kb.complete_task(
            conn,
            task_id,
            summary=summary.strip(),
            metadata=metadata,
            expected_run_id=expected_run_id if task.status == "running" else None,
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
    task_id = task_id or os.environ.get("HERMES_KANBAN_TASK")
    if not task_id:
        raise WorkflowError("managed task_id is required")
    expected_run_id = _run_fence(task_id, expected_run_id)
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            raise WorkflowError(f"task {task_id} is not an Ultracode-managed node")
        if task.status not in {"ready", "running"}:
            raise WorkflowError(f"managed node cannot block from {task.status}")
        if task.status == "running" and task.current_run_id != expected_run_id:
            raise WorkflowError("stale run cannot block the current node")
        if task.status == "ready" and expected_run_id is not None:
            raise WorkflowError("stale run cannot block an unclaimed node")
        identity = json.loads(task.body or "").get("ultracode", {})
        workflow_id = identity.get("workflow_id")
        if not isinstance(workflow_id, str):
            raise WorkflowError("managed packet is missing workflow identity")
        _load_root(conn, workflow_id)
        blocked = kb.block_task(
            conn,
            task_id,
            reason=reason.strip(),
            kind=kind,
            expected_run_id=expected_run_id if task.status == "running" else None,
        )
        if not blocked:
            raise WorkflowError("stale run lost the block CAS")
        _append_uc_event(
            conn,
            workflow_id,
            "uc_node_blocked",
            {**identity, "task_id": task_id, "kind": kind, "reason": reason.strip()},
        )
    finally:
        conn.close()
    return status_workflow(workflow_id, board=board)


def control_workflow(
    workflow_id: str,
    action: str,
    *,
    node_id: str | None = None,
    approval_scope: str | None = None,
    reason: str | None = None,
    board: str | None = None,
) -> dict[str, Any]:
    if action not in {"pause", "resume", "cancel", "approve"}:
        raise WorkflowError("control action must be pause, resume, cancel, or approve")
    kb = _kanban()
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
                        if row["status"] == "ready" and kb.block_task(
                            conn, row["id"], reason=None, kind="transient"
                        ):
                            _append_uc_event(
                                conn,
                                workflow_id,
                                "uc_pause_held",
                                {"task_id": row["id"]},
                            )
            elif action == "resume":
                if _paused(events):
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
                follow_up = True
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
                for row in _managed_rows(conn, workflow_id):
                    task = kb.get_task(conn, row["id"])
                    if task is None or task.status == "archived":
                        continue
                    if task.status == "running" and task.worker_pid:
                        termination = kb._terminate_reclaimed_worker(task.worker_pid, task.claim_lock)
                        if not termination.get("host_local") or not termination.get("terminated"):
                            _append_terminal(
                                conn,
                                workflow_id,
                                "BLOCKED",
                                "cancel could not prove worker termination",
                                details={"task_id": task.id, "termination": termination},
                            )
                            return status_workflow(workflow_id, board=board)
                    kb._cleanup_worker_tmux(conn, task.id)
                    kb.archive_task(conn, task.id)
                _append_terminal(
                    conn,
                    workflow_id,
                    "CANCELLED",
                    reason or "operator cancellation",
                )
        finally:
            conn.close()
    if follow_up:
        return reconcile(workflow_id, board=board)
    return status_workflow(workflow_id, board=board)


def pre_tool_call(
    *,
    tool_name: str = "",
    args: Any = None,
    task_id: str = "",
    board: str | None = None,
    **_: Any,
) -> dict[str, str] | None:
    """Keep managed workers inside the runtime-owned lifecycle."""
    task_id = task_id or os.environ.get("HERMES_KANBAN_TASK", "")
    if not task_id:
        return None
    kb = _kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
    finally:
        conn.close()
    if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
        return None

    args = args if isinstance(args, dict) else {}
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

    if tool_name in {"kanban_create", "delegate_task", "cronjob"}:
        return {
            "action": "block",
            "message": "Ultracode-managed workers may not create nested work.",
        }
    return None

"""Authenticated Desktop API for Ultracode workflow run views."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

_RUNTIME_PATH = Path(__file__).resolve().parents[1] / "runtime.py"
_MODULE_NAME = "gpt56_ultracode_dashboard_runtime"
_runtime = sys.modules.get(_MODULE_NAME)
if _runtime is None:
    _spec = importlib.util.spec_from_file_location(_MODULE_NAME, _RUNTIME_PATH)
    if _spec is None or _spec.loader is None:
        raise RuntimeError(f"cannot load Ultracode runtime at {_RUNTIME_PATH}")
    _runtime = importlib.util.module_from_spec(_spec)
    sys.modules[_MODULE_NAME] = _runtime
    _spec.loader.exec_module(_runtime)

router = APIRouter()


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except _runtime.WorkflowError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/health")
def health(board: str | None = None):
    return _call(_runtime.health, board=board)


@router.get("/workflows")
def workflows(board: str | None = None, limit: int = Query(50, ge=1, le=200)):
    return _call(_runtime.list_workflows, board=board, limit=limit)


@router.get("/workflows/{workflow_id}")
def workflow(workflow_id: str, board: str | None = None):
    return _call(_runtime.status_workflow, workflow_id, board=board)


@router.get("/workflows/{workflow_id}/events")
def events(
    workflow_id: str,
    board: str | None = None,
    after_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    return _call(
        _runtime.workflow_events,
        workflow_id,
        board=board,
        after_id=after_id,
        limit=limit,
    )


@router.post("/workflows/{workflow_id}/control")
def control(workflow_id: str, payload: dict[str, Any] = Body(...), board: str | None = None):
    action = payload.get("action")
    if action not in {"pause", "stop", "resume", "restart", "cancel", "approve"}:
        raise HTTPException(status_code=400, detail="invalid control action")
    allowed = {
        "pause": {"action", "reason"},
        "stop": {"action", "node_id", "reason"},
        "resume": {"action", "reason"},
        "restart": {"action", "node_id", "task_id", "reason"},
        "cancel": {"action", "reason"},
        "approve": {"action", "node_id", "approval_scope"},
    }[action]
    extra = sorted(set(payload) - allowed)
    if extra:
        raise HTTPException(status_code=400, detail=f"unknown control field(s): {', '.join(extra)}")
    if action == "approve" and not isinstance(payload.get("node_id"), str):
        raise HTTPException(status_code=400, detail="approve requires node_id")
    return _call(
        _runtime.control_workflow,
        workflow_id,
        action,
        node_id=payload.get("node_id"),
        task_id=payload.get("task_id"),
        approval_scope=payload.get("approval_scope"),
        reason=payload.get("reason"),
        board=board,
    )

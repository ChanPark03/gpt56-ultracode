#!/usr/bin/env python3
"""Minimal terminal bridge for Codex app-server Kanban leaves.

The app-server worker does not always expose Hermes plugin/Kanban tools. This
bridge reuses the plugin's fenced node transitions instead of duplicating them.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import runtime  # noqa: E402


class WorkerCliError(RuntimeError):
    pass


def _identity() -> tuple[str, int, str, str | None]:
    task_id = os.environ.get("HERMES_KANBAN_TASK", "").strip()
    raw_run_id = os.environ.get("HERMES_KANBAN_RUN_ID", "").strip()
    claim_lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK", "").strip()
    if not task_id or not raw_run_id or not claim_lock:
        raise WorkerCliError(
            "HERMES_KANBAN_TASK, HERMES_KANBAN_RUN_ID, and "
            "HERMES_KANBAN_CLAIM_LOCK are required"
        )
    try:
        run_id = int(raw_run_id)
    except ValueError as exc:
        raise WorkerCliError("HERMES_KANBAN_RUN_ID must be an integer") from exc
    return task_id, run_id, claim_lock, os.environ.get("HERMES_KANBAN_BOARD")


def _authorized_task():
    task_id, run_id, claim_lock, board = _identity()
    kb = runtime._kanban()
    conn = kb.connect(board=board)
    try:
        task = kb.get_task(conn, task_id)
        if task is None or not (task.idempotency_key or "").startswith("ultracode:"):
            raise WorkerCliError("task is not an Ultracode-managed node")
        if task.status != "running" or int(task.current_run_id or 0) != run_id:
            raise WorkerCliError("task is not the current running generation")
        if not task.claim_lock or task.claim_lock != claim_lock:
            raise WorkerCliError("task claim capability does not match the current generation")
        return task, run_id, board
    finally:
        conn.close()


def _payload(raw: str | None) -> dict[str, Any]:
    text = raw if raw is not None else sys.stdin.read(1_000_001)
    if len(text) > 1_000_000:
        raise WorkerCliError("payload exceeds 1,000,000 characters")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkerCliError(f"payload is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise WorkerCliError("payload must be a JSON object")
    return value


def _codex_rollout_usage() -> tuple[dict[str, int], str] | None:
    home = os.environ.get("CODEX_HOME")
    if not home:
        return None
    sessions = Path(home).expanduser() / "sessions"
    try:
        rollouts = max(sessions.glob("**/*.jsonl"), key=lambda path: path.stat().st_mtime_ns)
    except (ValueError, OSError):
        return None
    latest = None
    try:
        with rollouts.open(errors="ignore") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = event.get("payload") if isinstance(event, dict) else None
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                info = payload.get("info")
                usage = info.get("total_token_usage") if isinstance(info, dict) else None
                if isinstance(usage, dict):
                    latest = usage
    except OSError:
        return None
    if latest is None:
        return None
    fields = {
        "input_tokens": latest.get("input_tokens", 0),
        "output_tokens": latest.get("output_tokens", 0),
        "cache_read_tokens": latest.get("cached_input_tokens", 0),
        "cache_write_tokens": latest.get("cache_write_input_tokens", 0),
    }
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in fields.values()):
        return None
    return fields, f"codex-rollout:{rollouts.stem}"


def _record_codex_usage(task_id: str, board: str | None, run_id: int) -> None:
    observed = _codex_rollout_usage()
    if observed is None:
        return
    usage, request_id = observed
    runtime.record_api_usage(
        task_id=task_id,
        usage=usage,
        api_request_id=request_id,
        source="codex_rollout",
        expected_run_id=run_id,
        board=board,
    )


def show() -> dict[str, Any]:
    task, run_id, _ = _authorized_task()
    packet = json.loads(task.body or "")
    if not isinstance(packet, dict):
        raise WorkerCliError("managed task packet is invalid")
    return {
        "task_id": task.id,
        "run_id": run_id,
        "status": task.status,
        "packet": packet,
    }


def complete(raw: str | None) -> dict[str, Any]:
    task, run_id, board = _authorized_task()
    result = runtime.complete_current_node(
        _payload(raw),
        task_id=task.id,
        expected_run_id=run_id,
        board=board,
    )
    try:
        _record_codex_usage(task.id, board, run_id)
    except Exception as exc:  # telemetry must never invalidate accepted completion
        return {**result, "telemetry_warning": type(exc).__name__}
    workflow_id = result.get("workflow_id")
    return (
        runtime.status_workflow(workflow_id, board=board)
        if isinstance(workflow_id, str)
        else result
    )


def block(raw: str | None) -> dict[str, Any]:
    task, run_id, board = _authorized_task()
    _record_codex_usage(task.id, board, run_id)
    return runtime.block_current_node(
        _payload(raw),
        task_id=task.id,
        expected_run_id=run_id,
        board=board,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("show", "complete", "block"))
    parser.add_argument("--payload", help="JSON object; stdin is used when omitted")
    args = parser.parse_args()
    try:
        result = show() if args.action == "show" else globals()[args.action](args.payload)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, "result": result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

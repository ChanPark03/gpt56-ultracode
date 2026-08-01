from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
PROFILES = {"codexluna", "codexterra", "codexsolwriter", "codexsolreviewer"}
CEILINGS = {
    "max_physical_nodes": 32,
    "max_active": 8,
    "max_loop_iterations": 3,
    "max_node_runtime_seconds": 3600,
    "max_workflow_elapsed_seconds": 7200,
}


def runtime_module():
    path = PLUGIN / "runtime.py"
    assert path.exists(), "runtime.py missing"
    spec = importlib.util.spec_from_file_location("gpt56_ultracode_runtime", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def task(node_id: str, *, needs=None, mode="read", profile="codexluna", path="/tmp/uc"):
    return {
        "id": node_id,
        "kind": "task",
        "needs": list(needs or []),
        "profile": profile,
        "mode": mode,
        "prompt": f"Run {node_id}",
        "workspace": {"kind": "dir", "path": path},
        "max_runtime_seconds": 60,
        "max_retries": 0 if mode == "write" else 1,
        "outputs": ["value", "verdict", "candidate_revision"],
        "approval": "none",
    }


def valid_spec(nodes=None):
    return {
        "schema": "hermes.ultracode/v1",
        "name": "test",
        "request": "exercise the runtime",
        "budget": {
            "max_physical_nodes": 12,
            "max_active": 3,
            "max_elapsed_seconds": 600,
        },
        "nodes": list(nodes or [task("inspect")]),
    }


def validate(spec):
    return runtime_module().validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)


def test_validate_accepts_minimal_dag():
    assert validate(valid_spec())["schema"] == "hermes.ultracode/v1"


def test_validate_rejects_unknown_top_level_field():
    spec = valid_spec()
    spec["surprise"] = True
    with pytest.raises(ValueError, match="unknown.*surprise"):
        validate(spec)


def test_validate_rejects_cycle():
    with pytest.raises(ValueError, match="cycle"):
        validate(valid_spec([task("a", needs=["b"]), task("b", needs=["a"])]))


def test_validate_rejects_unbounded_loop():
    loop = {
        "id": "quality",
        "kind": "loop",
        "needs": [],
        "progress_key": "candidate_revision",
        "until": {"field": "verdict", "equals": "pass"},
        "check": task("check"),
        "fix": task("fix", mode="write", profile="codexterra"),
    }
    with pytest.raises(ValueError, match="max_iterations"):
        validate(valid_spec([loop]))


def test_validate_rejects_unknown_output_reference():
    first = task("first")
    second = task("second", needs=["first"])
    second["prompt"] = "Use ${nodes.first.outputs.not_declared}"
    with pytest.raises(ValueError, match="not_declared"):
        validate(valid_spec([first, second]))


def test_validate_rejects_parallel_shared_directory_writers():
    nodes = [
        task("a", mode="write", profile="codexterra", path="/tmp/shared"),
        task("b", mode="write", profile="codexsolwriter", path="/tmp/shared"),
    ]
    with pytest.raises(ValueError, match="concurrent writers"):
        validate(valid_spec(nodes))


def test_validate_rejects_read_only_reviewer_as_writer():
    with pytest.raises(ValueError, match="reviewer.*write"):
        validate(valid_spec([task("bad", mode="write", profile="codexsolreviewer")]))


def test_validate_rejects_budget_above_ceiling():
    spec = valid_spec()
    spec["budget"]["max_active"] = 9
    with pytest.raises(ValueError, match="max_active"):
        validate(spec)


def test_validate_rejects_automatic_retry_for_write_nodes():
    node = task("write", mode="write", profile="codexterra")
    node["max_retries"] = 1
    with pytest.raises(ValueError, match="write.*retry"):
        validate(valid_spec([node]))


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "ultracode-test")
    return "ultracode-test"


def create(spec, board):
    return runtime_module().create_workflow(
        spec, board=board, profiles=PROFILES, ceilings=CEILINGS
    )


def physical_rows(board, workflow_id):
    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        return conn.execute(
            "SELECT t.id, t.status, t.assignee, t.body, r.metadata AS metadata, "
            "t.idempotency_key FROM tasks t LEFT JOIN task_runs r ON r.id=("
            "SELECT MAX(r2.id) FROM task_runs r2 WHERE r2.task_id=t.id) "
            "WHERE t.idempotency_key LIKE ? ORDER BY t.rowid",
            (f"ultracode:{workflow_id}:%",),
        ).fetchall()
    finally:
        conn.close()


def finish(board, row, outputs, verdict="pass"):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    packet = json.loads(row["body"])
    identity = packet["ultracode"]
    artifact_digests = {}
    metadata = {
        "ultracode": {
            **identity,
            "task_id": row["id"],
            "verdict": verdict,
            "outputs": outputs,
            "artifact_digests": artifact_digests,
            "output_digest": runtime.digest(
                {"verdict": verdict, "outputs": outputs, "artifact_digests": artifact_digests}
            ),
            **(
                {"candidate_revision": outputs["candidate_revision"]}
                if "candidate_revision" in outputs
                else {}
            ),
        }
    }
    conn = kb.connect(board=board)
    try:
        kb.complete_task(conn, row["id"], summary="fixture completion", metadata=metadata)
    finally:
        conn.close()


def claim(board, row):
    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"], claimer="ultracode-test")
        assert claimed is not None
        return claimed
    finally:
        conn.close()


def test_create_root_is_blocked_unassigned_and_immutable(board):
    from hermes_cli import kanban_db as kb

    original = valid_spec()
    result = create(original, board)
    conn = kb.connect(board=board)
    try:
        root = kb.get_task(conn, result["workflow_id"])
        assert root.status == "blocked"
        assert root.assignee is None
        assert json.loads(root.body) == original
        events = kb.list_events(conn, root.id)
        assert [event.kind for event in events].count("uc_created") == 1
    finally:
        conn.close()


def test_status_is_read_only(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    conn = kb.connect(board=board)
    try:
        before = tuple(
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("tasks", "task_runs", "task_events", "task_links")
        )
    finally:
        conn.close()
    status = runtime_module().status_workflow(workflow_id, board=board)
    conn = kb.connect(board=board)
    try:
        after = tuple(
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("tasks", "task_runs", "task_events", "task_links")
        )
    finally:
        conn.close()
    assert before == after
    assert status["workflow_id"] == workflow_id


def test_independent_nodes_materialize_in_parallel(board):
    result = create(valid_spec([task("a"), task("b")]), board)
    rows = physical_rows(board, result["workflow_id"])
    assert {(json.loads(row["body"])["ultracode"]["logical_node"], row["status"]) for row in rows} == {
        ("a", "ready"),
        ("b", "ready"),
    }


def test_pipeline_waits_then_materializes_once(board):
    spec = valid_spec([task("first"), task("second", needs=["first"])])
    workflow_id = create(spec, board)["workflow_id"]
    rows = physical_rows(board, workflow_id)
    assert [json.loads(row["body"])["ultracode"]["logical_node"] for row in rows] == ["first"]
    finish(board, rows[0], {"value": "one", "verdict": "pass", "candidate_revision": "r1"})
    runtime_module().reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)
    assert sorted(json.loads(row["body"])["ultracode"]["logical_node"] for row in rows) == ["first", "second"]
    runtime_module().reconcile(workflow_id, board=board)
    assert len(physical_rows(board, workflow_id)) == 2


def test_fan_in_has_every_physical_parent(board):
    from hermes_cli import kanban_db as kb

    spec = valid_spec([task("a"), task("b"), task("reduce", needs=["a", "b"], profile="codexterra", mode="synthesize")])
    workflow_id = create(spec, board)["workflow_id"]
    roots = physical_rows(board, workflow_id)
    for index, row in enumerate(roots):
        finish(board, row, {"value": index, "verdict": "pass", "candidate_revision": f"r{index}"})
    runtime_module().reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)
    reducer = next(row for row in rows if json.loads(row["body"])["ultracode"]["logical_node"] == "reduce")
    conn = kb.connect(board=board)
    try:
        assert set(kb.parent_ids(conn, reducer["id"])) == {row["id"] for row in roots}
    finally:
        conn.close()


def test_false_condition_is_skipped_and_finishes(board):
    source = task("source")
    gated = task("gated", needs=["source"])
    gated["when"] = {"node": "source", "field": "verdict", "equals": "go"}
    workflow_id = create(valid_spec([source, gated]), board)["workflow_id"]
    source_row = physical_rows(board, workflow_id)[0]
    finish(board, source_row, {"value": "x", "verdict": "stop", "candidate_revision": "r1"})
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "DONE"
    assert len(physical_rows(board, workflow_id)) == 1


def test_structured_completion_persists_run_handoff_and_reconciles(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec([task("first"), task("second", needs=["first"])]), board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    claimed = claim(board, first)
    result = runtime_module().complete_current_node(
        {
            "verdict": "pass",
            "summary": "first complete",
            "outputs": {"value": "one", "verdict": "pass", "candidate_revision": "rev-1"},
            "artifacts": [],
        },
        task_id=first["id"],
        expected_run_id=claimed.current_run_id,
        board=board,
    )
    assert result["status"] == "RUNNING"
    rows = physical_rows(board, workflow_id)
    assert [json.loads(row["body"])["ultracode"]["logical_node"] for row in rows] == ["first", "second"]
    conn = kb.connect(board=board)
    try:
        run = kb.latest_run(conn, first["id"])
        handoff = run.metadata["ultracode"]
        assert handoff["workflow_id"] == workflow_id
        assert handoff["input_digest"].startswith("sha256:")
        assert handoff["output_digest"].startswith("sha256:")
        assert handoff["outputs"] == {"value": "one", "verdict": "pass", "candidate_revision": "rev-1"}
        assert handoff["candidate_revision"] == "rev-1"
    finally:
        conn.close()


def test_completion_rejects_missing_or_undeclared_outputs(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    runtime = runtime_module()
    with pytest.raises(runtime.WorkflowError, match="declared outputs"):
        runtime.complete_current_node(
            {"verdict": "pass", "summary": "bad", "outputs": {"verdict": "pass", "extra": 1}},
            task_id=row["id"],
            board=board,
        )
    assert physical_rows(board, workflow_id)[0]["status"] == "ready"


def test_reconcile_rejects_forged_completed_run_metadata(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec([task("first"), task("second", needs=["first"])]), board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    finish(board, first, {"value": "one", "verdict": "pass", "candidate_revision": "r1"})
    conn = kb.connect(board=board)
    try:
        run = kb.latest_run(conn, first["id"])
        forged = run.metadata
        forged["ultracode"]["input_digest"] = "sha256:forged"
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE task_runs SET metadata=? WHERE id=?",
                (runtime_module().canonical_json(forged), run.id),
            )
    finally:
        conn.close()
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "BLOCKED"
    assert len(physical_rows(board, workflow_id)) == 1


def test_stale_run_cannot_complete_reclaimed_task(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    old = claim(board, row)
    conn = kb.connect(board=board)
    try:
        assert kb.block_task(conn, row["id"], reason="retry", expected_run_id=old.current_run_id)
        assert kb.unblock_task(conn, row["id"])
        new = kb.claim_task(conn, row["id"], claimer="ultracode-test-2")
        assert new is not None and new.current_run_id != old.current_run_id
    finally:
        conn.close()
    runtime = runtime_module()
    with pytest.raises(runtime.WorkflowError, match="stale run"):
        runtime.complete_current_node(
            {
                "verdict": "pass",
                "summary": "late",
                "outputs": {"value": "late", "verdict": "pass", "candidate_revision": "late"},
            },
            task_id=row["id"],
            expected_run_id=old.current_run_id,
            board=board,
        )
    assert physical_rows(board, workflow_id)[0]["status"] == "running"


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        (
            "kanban_complete",
            {
                "summary": "late bridge completion",
                "metadata": {
                    "ultracode_submission": {
                        "verdict": "pass",
                        "outputs": {
                            "value": "late",
                            "verdict": "pass",
                            "candidate_revision": "late",
                        },
                        "artifacts": [],
                    }
                },
            },
        ),
        ("kanban_block", {"reason": "late bridge block", "kind": "transient"}),
    ],
)
def test_app_server_bridge_rejects_stale_worker_generation(
    board, monkeypatch, tool_name, args
):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    old = claim(board, row)
    conn = kb.connect(board=board)
    try:
        assert kb.block_task(conn, row["id"], reason="retry", expected_run_id=old.current_run_id)
        assert kb.unblock_task(conn, row["id"])
        new = kb.claim_task(conn, row["id"], claimer="ultracode-test-2")
        assert new is not None and new.current_run_id != old.current_run_id
    finally:
        conn.close()

    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(old.current_run_id))
    directive = runtime_module().pre_tool_call(
        tool_name=tool_name,
        args=args,
        task_id=row["id"],
        board=board,
    )
    assert directive and directive["action"] == "block"
    assert "rejected" in directive["message"] and "stale run" in directive["message"]
    assert physical_rows(board, workflow_id)[0]["status"] == "running"


def agent_template(*, profile, mode, outputs):
    return {
        "profile": profile,
        "mode": mode,
        "prompt": "Act on ${request}",
        "workspace": {"kind": "dir", "path": "/tmp/uc-loop"},
        "max_runtime_seconds": 60,
        "max_retries": 0,
        "outputs": outputs,
        "approval": "none",
    }


def loop_node(max_iterations=2):
    return {
        "id": "quality",
        "kind": "loop",
        "needs": [],
        "max_iterations": max_iterations,
        "progress_key": "candidate_revision",
        "until": {"field": "verdict", "equals": "pass"},
        "check": agent_template(
            profile="codexsolreviewer",
            mode="review",
            outputs=["verdict", "candidate_revision"],
        ),
        "fix": agent_template(
            profile="codexterra",
            mode="write",
            outputs=["candidate_revision"],
        ),
    }


def physical_names(board, workflow_id):
    return [
        (json.loads(row["body"])["ultracode"]["physical_node"], json.loads(row["body"])["ultracode"]["iteration"])
        for row in physical_rows(board, workflow_id)
    ]


def test_loop_materializes_check_fix_check_and_passes(board):
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    assert physical_names(board, workflow_id) == [("quality.check.0", 0)]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(board, check0, {"verdict": "fail", "candidate_revision": "r0"}, verdict="fail")
    runtime_module().reconcile(workflow_id, board=board)
    assert physical_names(board, workflow_id) == [("quality.check.0", 0), ("quality.fix.0", 0)]
    fix0 = physical_rows(board, workflow_id)[-1]
    finish(board, fix0, {"candidate_revision": "r1"})
    runtime_module().reconcile(workflow_id, board=board)
    assert physical_names(board, workflow_id)[-1] == ("quality.check.1", 1)
    check1 = physical_rows(board, workflow_id)[-1]
    finish(board, check1, {"verdict": "pass", "candidate_revision": "r1"})
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "DONE"
    assert result["nodes"]["quality"] == "done"


def test_loop_stops_on_verified_no_progress(board):
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(board, check0, {"verdict": "fail", "candidate_revision": "same"}, verdict="fail")
    runtime_module().reconcile(workflow_id, board=board)
    fix0 = physical_rows(board, workflow_id)[-1]
    finish(board, fix0, {"candidate_revision": "same"})
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "NO_PROGRESS"
    assert len(physical_rows(board, workflow_id)) == 2


def test_loop_stops_at_iteration_safety_cap(board):
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(board, check0, {"verdict": "fail", "candidate_revision": "r0"}, verdict="fail")
    runtime_module().reconcile(workflow_id, board=board)
    fix0 = physical_rows(board, workflow_id)[-1]
    finish(board, fix0, {"candidate_revision": "r1"})
    runtime_module().reconcile(workflow_id, board=board)
    check1 = physical_rows(board, workflow_id)[-1]
    finish(board, check1, {"verdict": "fail", "candidate_revision": "r1"}, verdict="fail")
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "SAFETY_CAP"
    assert len(physical_rows(board, workflow_id)) == 3


def test_pause_allows_inflight_completion_but_blocks_new_dispatch_until_resume(board):
    spec = valid_spec([task("a"), task("b")])
    spec["budget"]["max_active"] = 1
    workflow_id = create(spec, board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    claimed = claim(board, first)
    paused = runtime_module().control_workflow(workflow_id, "pause", board=board)
    assert paused["status"] == "PAUSED"
    result = runtime_module().complete_current_node(
        {
            "verdict": "pass",
            "summary": "a done while paused",
            "outputs": {"value": "a", "verdict": "pass", "candidate_revision": "r1"},
        },
        task_id=first["id"],
        expected_run_id=claimed.current_run_id,
        board=board,
    )
    assert result["status"] == "PAUSED"
    assert len(physical_rows(board, workflow_id)) == 1
    resumed = runtime_module().control_workflow(workflow_id, "resume", board=board)
    assert resumed["workflow_id"] == workflow_id
    assert resumed["status"] == "RUNNING"
    assert len(physical_rows(board, workflow_id)) == 2


def test_pause_holds_ready_cards_without_consuming_attempts(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec([task("a"), task("b")]), board)["workflow_id"]
    ids = [row["id"] for row in physical_rows(board, workflow_id)]
    paused = runtime_module().control_workflow(workflow_id, "pause", board=board)
    assert paused["status"] == "PAUSED"
    assert {row["status"] for row in physical_rows(board, workflow_id)} == {"blocked"}
    conn = kb.connect(board=board)
    try:
        attempts = conn.execute(
            f"SELECT COUNT(*) FROM task_runs WHERE task_id IN ({','.join('?' for _ in ids)})",
            ids,
        ).fetchone()[0]
    finally:
        conn.close()
    assert attempts == 0
    runtime_module().control_workflow(workflow_id, "resume", board=board)
    assert {row["status"] for row in physical_rows(board, workflow_id)} == {"ready"}


def test_cancel_archives_every_managed_card_and_leaves_no_actionable_work(board):
    workflow_id = create(valid_spec([task("a"), task("b")]), board)["workflow_id"]
    result = runtime_module().control_workflow(workflow_id, "cancel", reason="operator stop", board=board)
    assert result["status"] == "CANCELLED"
    rows = physical_rows(board, workflow_id)
    assert rows and {row["status"] for row in rows} == {"archived"}
    assert result["actionable_count"] == 0


def test_required_approval_is_scope_bound_before_dispatch(board):
    risky = task("publish", mode="write", profile="codexterra")
    risky.update(
        approval="required",
        risk="external publication",
        approval_scope="publish:staging",
    )
    workflow_id = create(valid_spec([risky]), board)["workflow_id"]
    runtime = runtime_module()
    assert runtime.status_workflow(workflow_id, board=board)["status"] == "WAITING_APPROVAL"
    assert physical_rows(board, workflow_id) == []
    with pytest.raises(runtime.WorkflowError, match="approval scope"):
        runtime.control_workflow(
            workflow_id,
            "approve",
            node_id="publish",
            approval_scope="publish:production",
            board=board,
        )
    approved = runtime.control_workflow(
        workflow_id,
        "approve",
        node_id="publish",
        approval_scope="publish:staging",
        board=board,
    )
    assert approved["status"] == "RUNNING"
    assert len(physical_rows(board, workflow_id)) == 1


def test_elapsed_budget_becomes_durable_safety_cap(board):
    from hermes_cli import kanban_db as kb

    spec = valid_spec([task("first"), task("second", needs=["first"])])
    spec["budget"]["max_elapsed_seconds"] = 10
    workflow_id = create(spec, board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    finish(board, first, {"value": "one", "verdict": "pass", "candidate_revision": "r1"})
    conn = kb.connect(board=board)
    try:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET created_at=0 WHERE id=?", (workflow_id,))
    finally:
        conn.close()
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "SAFETY_CAP"
    assert len(physical_rows(board, workflow_id)) == 1


def test_reconcile_after_materialize_event_loss_does_not_duplicate_card(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    original = physical_rows(board, workflow_id)[0]["id"]
    conn = kb.connect(board=board)
    try:
        with kb.write_txn(conn):
            conn.execute(
                "DELETE FROM task_events WHERE task_id=? AND kind='uc_node_materialized'",
                (workflow_id,),
            )
    finally:
        conn.close()
    for _ in range(3):
        runtime_module().reconcile(workflow_id, board=board)
    assert [row["id"] for row in physical_rows(board, workflow_id)] == [original]


def test_structured_block_uses_run_fence_and_surfaces_blocked(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    result = runtime_module().block_current_node(
        {"reason": "missing fixture", "kind": "needs_input"},
        task_id=row["id"],
        expected_run_id=claimed.current_run_id,
        board=board,
    )
    assert result["status"] == "BLOCKED"
    assert physical_rows(board, workflow_id)[0]["status"] == "blocked"


def test_pre_tool_guard_only_applies_to_managed_tasks(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    task_id = physical_rows(board, workflow_id)[0]["id"]
    runtime = runtime_module()
    assert runtime.pre_tool_call(tool_name="kanban_complete", args={}, task_id="t_missing", board=board) is None
    assert runtime.pre_tool_call(tool_name="read_file", args={}, task_id=task_id, board=board) is None
    for tool_name in ("kanban_create", "delegate_task", "cronjob"):
        directive = runtime.pre_tool_call(tool_name=tool_name, args={}, task_id=task_id, board=board)
        assert directive["action"] == "block"
        assert "nested work" in directive["message"]

    directive = runtime.pre_tool_call(
        tool_name="kanban_complete", args={}, task_id=task_id, board=board
    )
    assert directive["action"] == "block"
    assert "metadata.ultracode_submission" in directive["message"]


def test_codex_app_server_completion_bridge_uses_runtime_transition(board, monkeypatch):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    directive = runtime_module().pre_tool_call(
        tool_name="kanban_complete",
        args={
            "summary": "bridge canary",
            "metadata": {
                "ultracode_submission": {
                    "verdict": "pass",
                    "outputs": {
                        "value": "ok",
                        "verdict": "pass",
                        "candidate_revision": "r1",
                    },
                    "artifacts": [],
                }
            },
        },
        task_id=row["id"],
        board=board,
    )
    assert directive["action"] == "block"
    assert "accepted" in directive["message"]
    assert physical_rows(board, workflow_id)[0]["status"] == "done"
    assert runtime_module().status_workflow(workflow_id, board=board)["status"] == "DONE"


def test_codex_app_server_block_bridge_uses_runtime_transition(board, monkeypatch):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    directive = runtime_module().pre_tool_call(
        tool_name="kanban_block",
        args={"reason": "missing canary input", "kind": "needs_input"},
        task_id=row["id"],
        board=board,
    )
    assert directive["action"] == "block"
    assert "accepted" in directive["message"]
    assert runtime_module().status_workflow(workflow_id, board=board)["status"] == "BLOCKED"


def test_plugin_registers_controller_node_commands_and_lifecycle_hooks():
    init_file = PLUGIN / "__init__.py"
    assert init_file.exists(), "plugin entrypoint must exist"
    spec = importlib.util.spec_from_file_location(
        "gpt56_ultracode_plugin",
        init_file,
        submodule_search_locations=[str(PLUGIN)],
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    class Context:
        def __init__(self):
            self.tools = {}
            self.commands = {}
            self.hooks = {}
            self.skills = {}

        def register_tool(self, name, toolset, schema, handler, **kwargs):
            self.tools[name] = (toolset, schema, handler, kwargs)

        def register_command(self, name, handler, **kwargs):
            self.commands[name] = (handler, kwargs)

        def register_hook(self, name, handler):
            self.hooks[name] = handler

        def register_skill(self, name, path):
            self.skills[name] = Path(path)

    ctx = Context()
    module.register(ctx)
    assert set(ctx.tools) == {"ultracode_workflow", "ultracode_node"}
    assert set(ctx.commands) == {"ultracode"}
    assert ctx.skills == {
        "gpt56-ultracode": PLUGIN / "skills" / "gpt56-ultracode" / "SKILL.md"
    }
    assert {
        "pre_tool_call",
        "kanban_task_claimed",
        "kanban_task_completed",
        "kanban_task_blocked",
    } <= set(ctx.hooks)
    for _, schema, _, _ in ctx.tools.values():
        assert schema["parameters"]["additionalProperties"] is False


def test_plugin_manifest_is_minimal_and_valid():
    import yaml

    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_text())
    assert manifest["name"] == "gpt56-ultracode"
    assert manifest["version"] == "0.1.0-beta.1"
    assert manifest["kind"] == "standalone"
    assert set(manifest["provides_tools"]) == {"ultracode_workflow", "ultracode_node"}

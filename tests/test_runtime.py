from __future__ import annotations

import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
PROFILE_WRAPPER = PLUGIN / "runtime-assets/bin/gpt56-codex/codex"
WORKER_CODEX_HOME = PLUGIN / "runtime-assets/codex-ultracode-home"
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


def plugin_module():
    path = PLUGIN / "__init__.py"
    assert path.exists(), "plugin entrypoint missing"
    spec = importlib.util.spec_from_file_location("gpt56_ultracode_plugin", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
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


def test_identity_hashes_exact_values_while_durable_json_is_redacted():
    runtime = runtime_module()
    first = {"authorization": "Bearer aaaaaaaaaaaaaaaaa", "value": 1}
    second = {"authorization": "Bearer bbbbbbbbbbbbbbbbb", "value": 1}

    assert runtime.digest(first) != runtime.digest(second)
    assert "aaaaaaaaaaaaaaaaa" not in runtime.canonical_json(first)
    assert "[REDACTED]" in runtime.canonical_json(first)


def test_preview_defaults_to_official_medium_size_guideline():
    runtime = runtime_module()
    preview = runtime.preview_workflow(
        valid_spec(), profiles=PROFILES, ceilings=CEILINGS
    )
    assert preview["size_guideline"] == "medium"
    assert preview["agent_guideline"] == {"maximum_exclusive": 15}


def test_validate_accepts_explicit_dynamic_workflow_size_guideline():
    spec = valid_spec()
    spec["size_guideline"] = "large"
    assert validate(spec)["size_guideline"] == "large"


def test_runtime_defaults_match_official_dynamic_workflow_limits(monkeypatch):
    runtime = runtime_module()
    for env_name in runtime.CEILING_ENV.values():
        monkeypatch.delenv(env_name, raising=False)
    assert runtime.configured_ceilings()["max_active"] == 16
    assert runtime.configured_ceilings()["max_physical_nodes"] == 1000


def test_profile_wrapper_isolates_kanban_workers_without_changing_solo_codex(tmp_path):
    wrapper = PROFILE_WRAPPER.read_text()
    assert 'codexluna) model=gpt-5.6-luna; effort=max ;;' in wrapper
    assert 'codexterra) model=gpt-5.6-terra; effort=xhigh ;;' in wrapper
    assert 'codexsolwriter|codexsolreviewer) model=gpt-5.6-sol; effort=max ;;' in wrapper
    assert '[ -n "${HERMES_KANBAN_TASK:-}" ]' in wrapper

    base = dict(os.environ)
    base.update(HERMES_PROFILE="codexterra", HERMES_GPT56_CODEX_HOME=str(tmp_path / "missing"))
    base.pop("HERMES_KANBAN_TASK", None)
    solo = subprocess.run(
        [str(PROFILE_WRAPPER), "app-server", "--help"],
        env=base,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert solo.returncode == 0, solo.stderr

    worker_bad = subprocess.run(
        [str(PROFILE_WRAPPER), "app-server", "--help"],
        env={**base, "HERMES_KANBAN_TASK": "t_probe"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert worker_bad.returncode != 0

    config = (WORKER_CODEX_HOME / "config.toml").read_text()
    agents = (WORKER_CODEX_HOME / "AGENTS.md").read_text()
    template = tmp_path / "worker-template"
    template.mkdir()
    (template / "config.toml").write_text(config)
    template_config_before = (template / "config.toml").read_bytes()
    (template / "AGENTS.md").write_text(agents)
    template_auth = template / "auth.json"
    template_auth.write_bytes(b'{"test":"template-credential"}')
    template_auth_before = template_auth.read_bytes()
    workers = []
    run_homes = [template / "runs" / "t_probe_a-19", template / "runs" / "t_probe_b-20"]
    try:
        for task_id, run_id in (("t_probe_a", "19"), ("t_probe_b", "20")):
            workers.append(
                subprocess.Popen(
                    [str(PROFILE_WRAPPER), "app-server"],
                    env={
                        **base,
                        "HERMES_KANBAN_TASK": task_id,
                        "HERMES_KANBAN_RUN_ID": run_id,
                        "HERMES_GPT56_CODEX_HOME": str(template),
                    },
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not all((home / "auth.json").exists() for home in run_homes):
            time.sleep(0.05)
        assert all(worker.poll() is None for worker in workers)
        for home in run_homes:
            auth = home / "auth.json"
            birth = home / ".worker-birth"
            assert auth.is_file() and not auth.is_symlink()
            assert (auth.stat().st_mode & 0o777) == 0o600
            assert birth.is_file() and not birth.is_symlink()
            assert (birth.stat().st_mode & 0o777) == 0o400
            assert int(birth.read_text().strip()) == os.getpid()
            auth.write_bytes(b'{"test":"isolated-refresh"}')
        assert template_auth.read_bytes() == template_auth_before
        assert (template / "config.toml").read_bytes() == template_config_before
    finally:
        for worker in workers:
            worker.terminate()
        for worker in workers:
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait(timeout=5)
    assert all(not home.exists() for home in run_homes)
    assert "multi_agent = false" in config and "memories = false" in config
    assert "generate_memories = false" in config and "use_memories = false" in config
    assert "one bounded Hermes Kanban leaf" in agents
    installed_auth = WORKER_CODEX_HOME / "auth.json"
    if installed_auth.exists() or installed_auth.is_symlink():
        assert installed_auth.is_symlink()
        assert installed_auth.resolve() == Path.home() / ".codex/auth.json"


def test_worker_cli_shows_packet_and_completes_through_fenced_runtime(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    script = PLUGIN / "worker_cli.py"
    env = {
        **os.environ,
        "HERMES_KANBAN_TASK": row["id"],
        "HERMES_KANBAN_RUN_ID": str(claimed.current_run_id),
        "HERMES_KANBAN_CLAIM_LOCK": claimed.claim_lock,
        "HERMES_KANBAN_BOARD": board,
    }

    spoofed = subprocess.run(
        [sys.executable, str(script), "show"],
        capture_output=True,
        text=True,
        env={**env, "HERMES_KANBAN_CLAIM_LOCK": "sibling-claim"},
        timeout=20,
    )
    assert spoofed.returncode == 2
    assert "claim" in spoofed.stderr.lower()

    shown = subprocess.run(
        [sys.executable, str(script), "show"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    packet = json.loads(shown.stdout)["result"]["packet"]
    assert packet["ultracode"]["workflow_id"] == workflow_id
    assert packet["prompt"] == "Run inspect"

    payload = {
        "verdict": "pass",
        "summary": "worker bridge completed",
        "outputs": {"value": "bridge", "verdict": "pass", "candidate_revision": "r1"},
        "artifacts": [],
    }
    completed = subprocess.run(
        [sys.executable, str(script), "complete", "--payload", json.dumps(payload)],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    result = json.loads(completed.stdout)["result"]
    assert result["status"] == "DONE"
    assert result["results"]["inspect"]["outputs"]["value"] == "bridge"


def test_tool_handlers_accept_injected_runtime_context(monkeypatch):
    plugin = plugin_module()
    for handler in (plugin.workflow_handler, plugin.node_handler):
        inspect.signature(handler).bind({}, task_id="t_runtime_context")

    seen = {}
    monkeypatch.setattr(
        plugin,
        "complete_current_node",
        lambda payload, *, task_id=None, board=None: seen.update(
            payload=payload, task_id=task_id, board=board
        ),
    )
    plugin.node_handler(
        {
            "action": "complete",
            "verdict": "pass",
            "summary": "done",
            "outputs": {"value": "ok"},
        },
        task_id="t_runtime_context",
    )
    assert seen["task_id"] == "t_runtime_context"


def test_workflow_handler_previews_a_saved_definition(monkeypatch):
    plugin = plugin_module()
    spec = {"schema": "saved"}
    seen = {}
    monkeypatch.setattr(plugin, "load_workflow", lambda name: {"spec": spec})
    monkeypatch.setattr(
        plugin,
        "preview_workflow",
        lambda loaded, arguments=None: seen.update(spec=loaded) or {"mutation": False},
    )

    result = json.loads(
        plugin.workflow_handler({"action": "preview", "saved_name": "review-candidate"})
    )

    assert result == {"mutation": False}
    assert seen["spec"] is spec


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


def test_validate_requires_loop_progress_in_check_and_fix_outputs():
    loop = loop_node()
    loop["check"]["outputs"].remove("candidate_revision")
    with pytest.raises(ValueError, match="progress_key.*check output"):
        validate(valid_spec([loop]))


def test_validate_requires_runtime_artifact_progress_for_write_loop():
    loop = loop_node()
    loop.pop("progress_artifacts")
    with pytest.raises(ValueError, match="write loop.*progress_artifacts"):
        validate(valid_spec([loop]))


def test_validate_rejects_unknown_output_reference():
    first = task("first")
    second = task("second", needs=["first"])
    second["prompt"] = "Use ${nodes.first.outputs.not_declared}"
    with pytest.raises(ValueError, match="not_declared"):
        validate(valid_spec([first, second]))


@pytest.mark.parametrize("reference_kind", ["independent", "descendant", "condition"])
def test_validate_rejects_non_ancestor_data_reference(reference_kind):
    first = task("first")
    second = task("second", needs=["first"])
    third = task("third")
    if reference_kind == "independent":
        second["prompt"] = "Use ${nodes.third.outputs.value}"
    elif reference_kind == "descendant":
        first["prompt"] = "Use ${nodes.second.outputs.value}"
    else:
        second["when"] = {"node": "third", "field": "value", "equals": "ok"}
    with pytest.raises(ValueError, match="ancestor"):
        validate(valid_spec([first, second, third]))


def test_validate_rejects_node_reference_laundered_through_request():
    consumer = task("consumer")
    consumer["prompt"] = "Use ${request}"
    sibling = task("sibling")
    spec = valid_spec([consumer, sibling])
    spec["request"] = "stolen=${nodes.sibling.outputs.value}"
    with pytest.raises(ValueError, match="request.*node output"):
        validate(spec)


@pytest.mark.parametrize("dynamic_name", ["item", "index", "previous"])
def test_validate_rejects_dynamic_reference_laundered_through_request(dynamic_name):
    spec = valid_spec()
    spec["request"] = f"dynamic=${{{dynamic_name}}}"
    with pytest.raises(ValueError, match="unsupported workflow.request reference"):
        validate(spec)


def test_profile_wrapper_rejects_caller_model_route_overrides():
    base = {**os.environ, "HERMES_PROFILE": "codexterra"}
    for option in (
        ["-c", 'model="wrong"'],
        ["--config", 'model_reasoning_effort="low"'],
        ['--config=model="wrong"'],
    ):
        result = subprocess.run(
            [str(PROFILE_WRAPPER), "app-server", *option, "--help"],
            env=base,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 64
        assert "route override" in result.stderr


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


@pytest.mark.parametrize(
    ("profile", "mode"),
    [
        ("codexluna", "write"),
        ("codexterra", "review"),
        ("codexsolwriter", "read"),
        ("codexsolreviewer", "synthesize"),
    ],
)
def test_validate_rejects_profile_role_drift(profile, mode):
    with pytest.raises(ValueError, match=f"{profile}.*{mode}"):
        validate(valid_spec([task("bad", mode=mode, profile=profile)]))


def test_validate_rejects_budget_above_ceiling():
    spec = valid_spec()
    spec["budget"]["max_active"] = 9
    with pytest.raises(ValueError, match="max_active"):
        validate(spec)


def test_operator_can_raise_scale_ceiling_without_code_change(monkeypatch):
    monkeypatch.setenv("HERMES_ULTRACODE_MAX_PHYSICAL_NODES", "100")
    monkeypatch.setenv("HERMES_ULTRACODE_MAX_ACTIVE", "16")
    spec = valid_spec([task(f"n{index}") for index in range(12)])
    spec["budget"].update(max_physical_nodes=12, max_active=12)
    runtime = runtime_module()
    assert runtime.validate_spec(spec, profiles=PROFILES)["budget"]["max_active"] == 12
    monkeypatch.setenv("HERMES_ULTRACODE_MAX_PHYSICAL_NODES", "1001")
    with pytest.raises(runtime.WorkflowError, match="between 1 and 1000"):
        runtime.configured_ceilings()


def test_validate_rejects_automatic_retry_for_write_nodes():
    node = task("write", mode="write", profile="codexterra")
    node["max_retries"] = 1
    with pytest.raises(ValueError, match="write.*retry"):
        validate(valid_spec([node]))


def test_goal_mode_materializes_with_turn_budget(board):
    from hermes_cli import kanban_db as kb

    node = task("long_read")
    node["goal_mode"] = True
    node["goal_max_turns"] = 12
    result = create(valid_spec([node]), board)
    row = physical_rows(board, result["workflow_id"])[0]
    conn = kb.connect(board=board)
    try:
        materialized = kb.get_task(conn, row["id"])
        assert materialized.goal_mode is True
        assert materialized.goal_max_turns == 12
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("mode", "profile"),
    [
        ("write", "codexterra"),
        ("review", "codexsolreviewer"),
        ("synthesize", "codexterra"),
    ],
)
def test_validate_rejects_goal_mode_for_non_read_nodes(mode, profile):
    node = task("bounded", mode=mode, profile=profile)
    node["goal_mode"] = True

    with pytest.raises(ValueError, match="goal_mode.*read mode"):
        validate(valid_spec([node]))


def test_preview_save_and_start_require_exact_plan_approval(board):
    runtime = runtime_module()
    spec = valid_spec()
    preview = runtime.preview_workflow(spec, profiles=PROFILES, ceilings=CEILINGS)
    assert preview["mutation"] is False
    assert preview["approval_token"] == runtime.digest(spec)
    assert preview["plan"][0]["id"] == "inspect"
    assert physical_rows(board, "t_missing") == []

    saved = runtime.save_workflow("daily-check", spec, profiles=PROFILES, ceilings=CEILINGS)
    assert saved["spec_digest"] == preview["spec_digest"]
    assert runtime.load_workflow("daily-check")["spec"] == spec
    with pytest.raises(runtime.WorkflowError, match="approval token"):
        runtime.start_workflow(
            saved_name="daily-check",
            approval_token="sha256:wrong",
            board=board,
            profiles=PROFILES,
            ceilings=CEILINGS,
        )
    started = runtime.start_workflow(
        saved_name="daily-check",
        approval_token=preview["approval_token"],
        board=board,
        profiles=PROFILES,
        ceilings=CEILINGS,
    )
    assert started["status"] == "RUNNING"


def test_saved_workflow_read_rejects_symlink_swap(board):
    runtime = runtime_module()
    runtime.save_workflow("trusted", valid_spec(), profiles=PROFILES, ceilings=CEILINGS)
    runtime.save_workflow("swapped", valid_spec(), profiles=PROFILES, ceilings=CEILINGS)
    trusted = Path(runtime._saved_workflow_path("trusted"))
    swapped = Path(runtime._saved_workflow_path("swapped"))
    swapped.unlink()
    swapped.symlink_to(trusted)

    with pytest.raises(runtime.WorkflowError, match="unsafe"):
        runtime.load_workflow("swapped")
    assert "swapped" not in {item["name"] for item in runtime.list_saved_workflows()}


def test_saved_workflow_binds_typed_arguments_before_approval(board):
    spec = valid_spec()
    spec["inputs"] = {"symbol": {"type": "string", "required": True}}
    spec["request"] = "Analyze ${args.symbol}"
    spec["nodes"][0]["prompt"] = "Execute ${request} for ${args.symbol}"
    runtime = runtime_module()
    with pytest.raises(runtime.WorkflowError, match="does not match string"):
        runtime.preview_workflow(spec, arguments={"symbol": 7}, profiles=PROFILES, ceilings=CEILINGS)
    preview = runtime.preview_workflow(
        spec, arguments={"symbol": "MSFT"}, profiles=PROFILES, ceilings=CEILINGS
    )
    runtime.save_workflow("typed", spec, profiles=PROFILES, ceilings=CEILINGS)
    started = runtime.start_workflow(
        saved_name="typed",
        arguments={"symbol": "MSFT"},
        approval_token=preview["approval_token"],
        board=board,
        profiles=PROFILES,
        ceilings=CEILINGS,
    )
    packet = json.loads(physical_rows(board, started["workflow_id"])[0]["body"])
    assert packet["prompt"] == "Execute Analyze MSFT for MSFT"
    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        root_spec = json.loads(kb.get_task(conn, started["workflow_id"]).body)
    finally:
        conn.close()
    assert "inputs" not in root_spec


def test_map_treats_typed_argument_dynamic_token_as_opaque(board):
    source, mapped = dynamic_source_and_map()
    mapped["task"]["prompt"] = "${args.payload}"
    spec = valid_spec([source, mapped])
    spec["inputs"] = {"payload": {"type": "string", "required": True}}
    runtime = runtime_module()
    arguments = {"payload": "${item}"}
    preview = runtime.preview_workflow(
        spec, arguments=arguments, profiles=PROFILES, ceilings=CEILINGS
    )
    started = runtime.start_workflow(
        spec,
        arguments=arguments,
        approval_token=preview["approval_token"],
        board=board,
        profiles=PROFILES,
        ceilings=CEILINGS,
    )
    finish(board, physical_rows(board, started["workflow_id"])[0], {"items": ["ARG_WAS_RESCANNED"]})
    runtime.reconcile(started["workflow_id"], board=board)
    prompt = json.loads(physical_rows(board, started["workflow_id"])[-1]["body"])["prompt"]
    assert prompt == "${item}"


def test_preview_rejects_unbound_optional_argument_used_by_prompt():
    spec = valid_spec()
    spec["inputs"] = {"payload": {"type": "string", "required": False}}
    spec["nodes"][0]["prompt"] = "${args.payload}"
    runtime = runtime_module()
    with pytest.raises(runtime.WorkflowError, match="argument payload has no value"):
        runtime.preview_workflow(spec, profiles=PROFILES, ceilings=CEILINGS)


def test_durable_payloads_redact_credentials_and_reject_secret_arguments():
    runtime = runtime_module()
    encoded = runtime.canonical_json({"api_key": "sk-abcdefghijklmnop", "safe": "ok"})
    assert "sk-abcdefghijklmnop" not in encoded
    assert "[REDACTED]" in encoded
    spec = valid_spec()
    spec["inputs"] = {"api_key": {"type": "string", "required": True}}
    with pytest.raises(runtime.WorkflowError, match="secret input"):
        runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)

    spec = valid_spec()
    spec["nodes"][0]["prompt"] = "use Bearer aaaaaaaaaaaaaaaaa"
    with pytest.raises(runtime.WorkflowError, match="sensitive material"):
        runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)

    spec = valid_spec()
    spec["inputs"] = {"payload": {"type": "string", "required": True}}
    spec["nodes"][0]["prompt"] = "${args.payload}"
    with pytest.raises(runtime.WorkflowError, match="sensitive material"):
        runtime.preview_workflow(
            spec,
            arguments={"payload": "Bearer bbbbbbbbbbbbbbbbb"},
            profiles=PROFILES,
            ceilings=CEILINGS,
        )


def test_execution_envelope_enforces_tools_context_and_token_budget(board, monkeypatch):
    node = task("isolated")
    node.update(tools=["read_file"], max_context_chars=512, max_tokens=1_000)
    workflow_id = create(valid_spec([node]), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    execution = json.loads(row["body"])["execution"]
    assert execution["max_context_chars"] == 512
    assert execution["max_tokens"] == 1_000
    assert set(execution["allowed_tools"]) == {
        "read_file",
        "ultracode_node",
        "kanban_show",
        "kanban_attachments",
        "kanban_complete",
        "kanban_block",
        "kanban_heartbeat",
    }

    runtime = runtime_module()
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock)
    assert runtime.pre_tool_call(tool_name="read_file", args={}, task_id=row["id"], board=board) is None
    marker = runtime._attempt_lifecycle_marker(
        row["id"], claimed.current_run_id, claimed.claim_lock
    )
    assert os.environ[runtime.LIFECYCLE_MARKER_ENV] == marker
    from agent.delegation_context import scrub_kanban_env

    scrubbed = scrub_kanban_env(os.environ)
    assert "HERMES_KANBAN_TASK" not in scrubbed
    assert scrubbed[runtime.LIFECYCLE_MARKER_ENV] == marker
    denied = runtime.pre_tool_call(tool_name="terminal", args={}, task_id=row["id"], board=board)
    assert denied == {"action": "block", "message": "terminal is outside this leaf's tool allowlist"}

    runtime.record_api_usage(
        task_id=row["id"],
        usage={"input_tokens": 700, "output_tokens": 350},
        api_request_id="req-1",
        board=board,
    )
    status = runtime.status_workflow(workflow_id, board=board)
    assert status["usage"]["total_tokens"] == 1_050
    assert status["usage"]["observed_tokens"] == 1_050
    exhausted = runtime.pre_tool_call(tool_name="read_file", args={}, task_id=row["id"], board=board)
    assert exhausted["action"] == "block"
    assert "token budget exhausted" in exhausted["message"]
    context = runtime.leaf_context(task_id=row["id"], board=board)["context"]
    assert "tokens=1050/1000" in context and "nested agents" in context
    blocked = runtime.enforce_token_budget(task_id=row["id"], board=board)
    assert blocked["status"] == "BLOCKED"


def test_usage_is_non_negative_and_missing_request_ids_cannot_undercount(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claim(board, row)
    runtime = runtime_module()

    for invalid in (-1, True):
        with pytest.raises(runtime.WorkflowError, match="non-negative integers"):
            runtime.record_api_usage(
                task_id=row["id"],
                usage={"input_tokens": invalid, "output_tokens": 0},
                api_request_id="invalid",
                board=board,
            )

    for _ in range(2):
        runtime.record_api_usage(
            task_id=row["id"],
            usage={"input_tokens": 100, "output_tokens": 0},
            api_request_id="",
            board=board,
        )
    runtime.record_api_usage(
        task_id=row["id"],
        usage={"input_tokens": 100, "output_tokens": 0},
        api_request_id="stable",
        board=board,
    )
    runtime.record_api_usage(
        task_id=row["id"],
        usage={"input_tokens": 150, "output_tokens": 0},
        api_request_id="stable",
        board=board,
    )

    kb = runtime._kanban()
    conn = kb.connect(board=board)
    try:
        runtime._append_uc_event(
            conn,
            workflow_id,
            "uc_usage",
            {"task_id": row["id"], "source": "corrupt", "total_tokens": -500},
        )
        events = kb.list_events(conn, workflow_id)
    finally:
        conn.close()
    assert runtime._task_token_usage(events, row["id"]) == 350
    assert runtime.status_workflow(workflow_id, board=board)["usage"]["total_tokens"] == 350


def test_codex_session_usage_is_journaled_from_profile_state_db(board, monkeypatch):
    import os
    import sqlite3

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock)
    state = sqlite3.connect(Path(os.environ["HERMES_HOME"]) / "state.db")
    try:
        state.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, input_tokens INTEGER, output_tokens INTEGER)")
        state.execute("INSERT INTO sessions VALUES ('session-1', 100, 20)")
        state.commit()
    finally:
        state.close()
    runtime = runtime_module()
    recorded = runtime.record_session_usage(
        session_id="session-1", task_id=row["id"], board=board
    )
    assert recorded["total_tokens"] == 120
    usage = runtime.status_workflow(workflow_id, board=board)["usage"]
    assert usage["total_tokens"] == usage["observed_tokens"] == 120


def test_lifecycle_hook_reconciles_next_node_and_journals_event(board):
    runtime = runtime_module()
    spec = valid_spec([task("first"), task("second", needs=["first"])])
    workflow_id = create(spec, board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    finish(board, first, {"value": "one", "verdict": "pass", "candidate_revision": "r1"})

    observed = runtime.lifecycle_observe(
        task_id=first["id"], event="completed", board=board
    )
    assert observed["managed"] is True
    assert observed["status"] == "RUNNING"
    assert [json.loads(row["body"])["ultracode"]["logical_node"] for row in physical_rows(board, workflow_id)] == [
        "first",
        "second",
    ]
    events = runtime.workflow_events(workflow_id, board=board)
    assert any(event["kind"] == "uc_background_event" for event in events)
    health = runtime.health(board=board)
    assert health["ok"] is True
    assert all(health["capabilities"].values())


def test_lifecycle_hook_is_reentrant_inside_controller_lock(board):
    runtime = runtime_module()
    workflow_id = create(valid_spec(), board)["workflow_id"]
    task_id = physical_rows(board, workflow_id)[0]["id"]
    with runtime.workflow_lock(workflow_id, board=board):
        observed = runtime.lifecycle_observe(
            event_name="kanban_task_claimed", task_id=task_id, board=board
        )
    assert observed["managed"] is True


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "ultracode-test")
    claim_keys = (
        "HERMES_KANBAN_TASK",
        "HERMES_KANBAN_RUN_ID",
        "HERMES_KANBAN_CLAIM_LOCK",
        "HERMES_GPT56_CODEX_HOME",
        "GPT56_ULTRACODE_ATTEMPT",
    )
    for key in claim_keys:
        monkeypatch.delenv(key, raising=False)
    yield "ultracode-test"
    for key in claim_keys:
        os.environ.pop(key, None)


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


def finish(board, row, outputs, verdict="pass", artifacts=(), summary="fixture completion"):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    packet = json.loads(row["body"])
    identity = packet["ultracode"]
    artifact_digests = {
        str(Path(path).resolve()): runtime._hash_file(Path(path).resolve())
        for path in artifacts
    }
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
        kb.complete_task(conn, row["id"], summary=summary, metadata=metadata)
    finally:
        conn.close()


def claim(board, row):
    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"], claimer="ultracode-test")
        assert claimed is not None
        os.environ["HERMES_KANBAN_TASK"] = row["id"]
        os.environ["HERMES_KANBAN_RUN_ID"] = str(claimed.current_run_id)
        os.environ["HERMES_KANBAN_CLAIM_LOCK"] = claimed.claim_lock
        return claimed
    finally:
        conn.close()


def persist_worker_birth(board, task_id, claimed, process):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    conn = kb.connect(board=board)
    try:
        with kb.write_txn(conn):
            kb._append_event(
                conn,
                task_id,
                "uc_worker_birth",
                {
                    "worker_pid": process.pid,
                    "create_time": runtime.psutil.Process(process.pid).create_time(),
                    "claim_digest": runtime._claim_digest(claimed.claim_lock),
                },
                run_id=claimed.current_run_id,
            )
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


def test_status_contract_supports_desktop_detail_render(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    status = runtime_module().status_workflow(workflow_id, board=board)
    assert status["name"] == "test"
    assert status["progress"] == {"done": 0, "total": 1}
    events = runtime_module().workflow_events(workflow_id, board=board)
    assert events and {"id", "kind", "payload", "created_at", "run_id"} <= set(events[-1])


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


def test_runtime_materializes_main_generated_twelve_wide_wave(board):
    runtime = runtime_module()
    spec = valid_spec([task(f"unit_{index}") for index in range(12)])
    spec["budget"] = {
        "max_physical_nodes": 12,
        "max_active": 12,
        "max_elapsed_seconds": 120,
    }

    created = runtime.create_workflow(
        spec,
        profiles=PROFILES,
        board=board,
        ceilings=runtime.DEFAULT_CEILINGS,
    )

    rows = physical_rows(board, created["workflow_id"])
    assert len(rows) == 12
    assert {row["status"] for row in rows} == {"ready"}
    assert created["actionable_count"] == 12


def test_parallel_dynamic_writers_cannot_share_one_dir(tmp_path):
    source, mapped = dynamic_source_and_map(max_items=2)
    mapped["task"] = agent_template(profile="codexterra", mode="write", outputs=["result"])
    mapped["task"]["workspace"] = {"kind": "dir", "path": str(tmp_path)}
    spec = valid_spec([source, mapped])
    spec["budget"]["max_active"] = 2
    runtime = runtime_module()

    with pytest.raises(runtime.WorkflowError, match="concurrent dynamic writers"):
        runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)


def test_start_preflights_worktree_git_before_creating_root(board, tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    writer = task("writer", profile="codexterra", mode="write")
    writer["workspace"] = {"kind": "worktree", "path": str(repo)}
    spec = valid_spec([writer])
    runtime = runtime_module()
    preview = runtime.preview_workflow(spec, profiles=PROFILES, ceilings=CEILINGS)

    def deny_git_admin(directory, *, label):
        if Path(directory).name == ".git":
            raise runtime.WorkflowError(f"{label} capability unavailable")

    monkeypatch.setattr(runtime, "_probe_write_directory", deny_git_admin)
    with pytest.raises(runtime.WorkflowError, match="capability unavailable"):
        runtime.start_workflow(
            spec,
            approval_token=preview["approval_token"],
            profiles=PROFILES,
            board=board,
            ceilings=CEILINGS,
        )
    conn = kb.connect(board=board)
    try:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    finally:
        conn.close()


def test_start_preflights_profile_skills_before_creating_root(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    reviewer = task("review", profile="codexsolreviewer", mode="review")
    reviewer["skills"] = ["missing-review-skill"]
    spec = valid_spec([reviewer])
    runtime = runtime_module()
    preview = runtime.preview_workflow(spec, profiles=PROFILES, ceilings=CEILINGS)

    monkeypatch.setattr(
        runtime,
        "_missing_profile_skills",
        lambda profile, skills: ["missing-review-skill"],
        raising=False,
    )
    with pytest.raises(
        runtime.WorkflowError,
        match="profile codexsolreviewer is missing skills: missing-review-skill",
    ):
        runtime.start_workflow(
            spec,
            approval_token=preview["approval_token"],
            profiles=PROFILES,
            board=board,
            ceilings=CEILINGS,
        )

    conn = kb.connect(board=board)
    try:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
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


def test_output_reference_to_skipped_ancestor_blocks_before_materialization(board):
    gate = task("gate")
    conditional = task("conditional", needs=["gate"])
    conditional["outputs"] = ["value"]
    conditional["when"] = {"node": "gate", "field": "verdict", "equals": "go"}
    consumer = task("consumer", needs=["conditional"])
    consumer["prompt"] = "VALUE=${nodes.conditional.outputs.value}"
    workflow_id = create(valid_spec([gate, conditional, consumer]), board)["workflow_id"]
    finish(
        board,
        physical_rows(board, workflow_id)[0],
        {"value": "x", "verdict": "stop", "candidate_revision": "r1"},
    )
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "BLOCKED"
    assert "required output unavailable" in result["terminal"]["reason"]
    assert len(physical_rows(board, workflow_id)) == 1


@pytest.mark.parametrize("kind", ["task", "map", "pipeline", "loop"])
@pytest.mark.parametrize("operator", [{"exists": False}, {"equals": "never"}])
def test_condition_on_skipped_output_blocks_every_node_kind(board, kind, operator):
    gate = task("gate")
    gate["outputs"] = ["verdict", "items"]
    producer = task("producer", needs=["gate"])
    producer["outputs"] = ["value"]
    producer["when"] = {"node": "gate", "field": "verdict", "equals": "run"}
    if kind == "task":
        consumer = task("consumer", needs=["producer"])
    elif kind == "map":
        consumer = {
            "id": "consumer",
            "kind": "map",
            "needs": ["gate", "producer"],
            "items": {"node": "gate", "field": "items"},
            "max_items": 1,
            "failure_policy": "fail_fast",
            "task": agent_template(profile="codexluna", mode="read", outputs=["result"]),
        }
    elif kind == "pipeline":
        consumer = {
            "id": "consumer",
            "kind": "pipeline",
            "needs": ["gate", "producer"],
            "items": {"node": "gate", "field": "items"},
            "max_items": 1,
            "failure_policy": "fail_fast",
            "stages": [agent_template(profile="codexluna", mode="read", outputs=["result"])],
        }
    else:
        consumer = loop_node()
        consumer["id"] = "consumer"
        consumer["needs"] = ["producer"]
    consumer["when"] = {"node": "producer", "field": "value", **operator}
    workflow_id = create(valid_spec([gate, producer, consumer]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"verdict": "stop", "items": ["x"]})
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "BLOCKED"
    assert result["terminal"]["reason"] == "required output unavailable: producer.value"
    assert len(physical_rows(board, workflow_id)) == 1


def test_condition_treats_explicit_null_output_as_available(board):
    producer = task("producer")
    producer["outputs"] = ["value"]
    consumer = task("consumer", needs=["producer"])
    consumer["when"] = {"node": "producer", "field": "value", "equals": None}
    workflow_id = create(valid_spec([producer, consumer]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"value": None})
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "RUNNING"
    assert [row["status"] for row in physical_rows(board, workflow_id)] == ["done", "ready"]


def test_condition_reads_completed_dynamic_aggregate_output(board):
    # Smallest multi-item fixture; production Main computes this bound per workflow.
    source, mapped = dynamic_source_and_map(max_items=2)
    consumer = task("consumer", needs=["fanout"])
    consumer["when"] = {"node": "fanout", "field": "results", "exists": True}
    workflow_id = create(valid_spec([source, mapped, consumer]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["x", "y"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    fanout_rows = physical_rows(board, workflow_id)[1:]
    assert len(fanout_rows) == 2
    finish(board, fanout_rows[0], {"result": "X"})
    finish(board, fanout_rows[1], {"result": "Y"})
    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == "RUNNING"
    packet = json.loads(physical_rows(board, workflow_id)[-1]["body"])
    assert packet["ultracode"]["logical_node"] == "consumer"
    assert packet["parents"] == [row["id"] for row in fanout_rows]
    assert packet["dynamic_parent_outputs"] == [
        {
            "logical_node": "fanout",
            "output_digest": result["results"]["fanout"]["output_digest"],
        }
    ]


def test_condition_reads_adopted_structured_completion_output(board):
    from hermes_cli import kanban_db as kb

    producer = task("producer")
    producer["outputs"] = ["value"]
    consumer = task("consumer", needs=["producer"])
    consumer["when"] = {"node": "producer", "field": "value", "equals": "adopted"}
    workflow_id = create(valid_spec([producer, consumer]), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"])
        assert kb.complete_task(
            conn,
            row["id"],
            summary="raw completion",
            metadata={
                "ultracode_submission": {
                    "verdict": "pass",
                    "outputs": {"value": "adopted"},
                    "artifacts": [],
                }
            },
            expected_run_id=claimed.current_run_id,
        )
    finally:
        conn.close()
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "RUNNING"
    assert json.loads(physical_rows(board, workflow_id)[-1]["body"])["ultracode"]["logical_node"] == "consumer"
    assert any(
        event["kind"] == "uc_completion_adopted"
        for event in runtime_module().workflow_events(workflow_id, board=board)
    )


@pytest.mark.parametrize("kind", ["map", "pipeline"])
def test_dynamic_list_source_skipped_output_blocks_before_fanout(board, kind):
    gate = task("gate")
    gate["outputs"] = ["verdict"]
    source = task("source", needs=["gate"])
    source["outputs"] = ["items"]
    source["when"] = {"node": "gate", "field": "verdict", "equals": "run"}
    dynamic = {
        "id": "dynamic",
        "kind": kind,
        "needs": ["source"],
        "items": {"node": "source", "field": "items"},
        "max_items": 1,
        "failure_policy": "fail_fast",
        **(
            {"task": agent_template(profile="codexluna", mode="read", outputs=["result"])}
            if kind == "map"
            else {"stages": [agent_template(profile="codexluna", mode="read", outputs=["result"])]}
        ),
    }
    workflow_id = create(valid_spec([gate, source, dynamic]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"verdict": "stop"})
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "BLOCKED"
    assert result["terminal"]["reason"] == "required output unavailable: source.items"
    assert len(physical_rows(board, workflow_id)) == 1


def test_hyphenated_output_reference_resolves_with_validator_grammar(board):
    source = task("hyphen_source")
    source["outputs"] = ["foo-bar"]
    consumer = task("consumer", needs=["hyphen_source"])
    consumer["prompt"] = "VALUE=${nodes.hyphen_source.outputs.foo-bar}"
    workflow_id = create(valid_spec([source, consumer]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"foo-bar": "resolved"})
    runtime_module().reconcile(workflow_id, board=board)
    prompt = json.loads(physical_rows(board, workflow_id)[-1]["body"])["prompt"]
    assert prompt == "VALUE=resolved"


def test_explicit_null_output_reference_is_not_treated_as_absent(board):
    source = task("source")
    source["outputs"] = ["nullable"]
    consumer = task("consumer", needs=["source"])
    consumer["prompt"] = "VALUE=${nodes.source.outputs.nullable}"
    workflow_id = create(valid_spec([source, consumer]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"nullable": None})
    runtime_module().reconcile(workflow_id, board=board)
    prompt = json.loads(physical_rows(board, workflow_id)[-1]["body"])["prompt"]
    assert prompt == "VALUE=null"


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
        "progress_artifacts": ["candidate_path"],
        "until": {"field": "verdict", "equals": "pass"},
        "check": agent_template(
            profile="codexsolreviewer",
            mode="review",
            outputs=["verdict", "candidate_revision", "candidate_path"],
        ),
        "fix": agent_template(
            profile="codexterra",
            mode="write",
            outputs=["candidate_revision", "candidate_path"],
        ),
    }


def physical_names(board, workflow_id):
    return [
        (json.loads(row["body"])["ultracode"]["physical_node"], json.loads(row["body"])["ultracode"]["iteration"])
        for row in physical_rows(board, workflow_id)
    ]


def _loop_outputs(candidate: Path, revision: str, *, verdict: str | None = None):
    outputs = {"candidate_revision": revision, "candidate_path": str(candidate)}
    if verdict is not None:
        outputs["verdict"] = verdict
    return outputs


def test_loop_materializes_check_fix_check_and_passes(board, tmp_path):
    candidate = tmp_path / "candidate.txt"
    candidate.write_text("r0")
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    assert physical_names(board, workflow_id) == [("quality.check.0", 0)]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(board, check0, _loop_outputs(candidate, "r0", verdict="fail"), verdict="fail", artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    assert physical_names(board, workflow_id) == [("quality.check.0", 0), ("quality.fix.0", 0)]
    fix0 = physical_rows(board, workflow_id)[-1]
    candidate.write_text("r1")
    finish(board, fix0, _loop_outputs(candidate, "r1"), artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    assert physical_names(board, workflow_id)[-1] == ("quality.check.1", 1)
    check1 = physical_rows(board, workflow_id)[-1]
    finish(board, check1, _loop_outputs(candidate, "r1", verdict="pass"), artifacts=[candidate])
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "DONE"
    assert result["nodes"]["quality"] == "done"


def test_loop_stops_on_verified_no_progress(board, tmp_path):
    candidate = tmp_path / "candidate.txt"
    candidate.write_text("unchanged")
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(board, check0, _loop_outputs(candidate, "before", verdict="fail"), verdict="fail", artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    fix0 = physical_rows(board, workflow_id)[-1]
    finish(board, fix0, _loop_outputs(candidate, "worker-claimed-change"), artifacts=[candidate])
    first_round = runtime_module().reconcile(workflow_id, board=board)
    assert first_round["status"] == "RUNNING"
    check1 = physical_rows(board, workflow_id)[-1]
    finish(board, check1, _loop_outputs(candidate, "still-before", verdict="fail"), verdict="fail", artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    fix1 = physical_rows(board, workflow_id)[-1]
    finish(board, fix1, _loop_outputs(candidate, "still-claimed-change"), artifacts=[candidate])
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "NO_PROGRESS"
    assert len(physical_rows(board, workflow_id)) == 4


def test_loop_accepts_artifact_change_even_when_progress_label_is_unchanged(board, tmp_path):
    candidate = tmp_path / "candidate.txt"
    candidate.write_text("before")
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(board, check0, _loop_outputs(candidate, "same", verdict="fail"), verdict="fail", artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    fix0 = physical_rows(board, workflow_id)[-1]
    candidate.write_text("after")
    finish(board, fix0, _loop_outputs(candidate, "same"), artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    assert physical_names(board, workflow_id)[-1] == ("quality.check.1", 1)


def test_loop_rejects_artifact_path_substitution_as_progress(board, tmp_path):
    before = tmp_path / "before.txt"
    after = tmp_path / "after.txt"
    before.write_text("before")
    after.write_text("after")
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(
        board,
        check0,
        _loop_outputs(before, "r0", verdict="fail"),
        verdict="fail",
        artifacts=[before],
    )
    runtime_module().reconcile(workflow_id, board=board)
    fix0 = physical_rows(board, workflow_id)[-1]
    finish(board, fix0, _loop_outputs(after, "r1"), artifacts=[after])
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "NO_PROGRESS"
    assert len(physical_rows(board, workflow_id)) == 2


def test_loop_stops_at_iteration_safety_cap(board, tmp_path):
    candidate = tmp_path / "candidate.txt"
    candidate.write_text("r0")
    workflow_id = create(valid_spec([loop_node()]), board)["workflow_id"]
    check0 = physical_rows(board, workflow_id)[-1]
    finish(board, check0, _loop_outputs(candidate, "r0", verdict="fail"), verdict="fail", artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    fix0 = physical_rows(board, workflow_id)[-1]
    candidate.write_text("r1")
    finish(board, fix0, _loop_outputs(candidate, "r1"), artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    check1 = physical_rows(board, workflow_id)[-1]
    finish(board, check1, _loop_outputs(candidate, "r1", verdict="fail"), verdict="fail", artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)
    fix1 = physical_rows(board, workflow_id)[-1]
    candidate.write_text("r2")
    finish(board, fix1, _loop_outputs(candidate, "r2"), artifacts=[candidate])
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "SAFETY_CAP"
    assert len(physical_rows(board, workflow_id)) == 4


def dynamic_source_and_map(*, max_items=3, failure_policy="fail_fast"):
    source = task("source")
    source["outputs"] = ["items"]
    mapped = {
        "id": "fanout",
        "kind": "map",
        "needs": ["source"],
        "items": {"node": "source", "field": "items"},
        "max_items": max_items,
        "failure_policy": failure_policy,
        "task": {
            **agent_template(profile="codexluna", mode="read", outputs=["result"]),
            "prompt": "Inspect ${item} at ${index}",
        },
    }
    return source, mapped


def test_map_expands_runtime_list_and_aggregates_outputs(board):
    source, mapped = dynamic_source_and_map()
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    source_row = physical_rows(board, workflow_id)[0]
    finish(board, source_row, {"items": ["alpha", "beta"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)
    assert [json.loads(row["body"])["ultracode"]["physical_node"] for row in rows[1:]] == [
        "fanout.item.0",
        "fanout.item.1",
    ]
    assert [json.loads(row["body"])["prompt"] for row in rows[1:]] == [
        "Inspect alpha at 0",
        "Inspect beta at 1",
    ]
    finish(board, rows[1], {"result": "A"})
    finish(board, rows[2], {"result": "B"})
    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == "DONE"
    assert result["results"]["fanout"]["outputs"] == {
        "results": [{"result": "A"}, {"result": "B"}]
    }


@pytest.mark.parametrize("kind", ["map", "pipeline"])
def test_dynamic_to_dynamic_edge_binds_all_parents_and_aggregate(board, kind):
    source, first = dynamic_source_and_map(max_items=2)
    second = {
        "id": "second_fanout",
        "kind": kind,
        "needs": ["fanout"],
        "items": {"node": "fanout", "field": "results"},
        "max_items": 2,
        "failure_policy": "fail_fast",
    }
    template = {
        **agent_template(profile="codexterra", mode="read", outputs=["result"]),
        "prompt": "Recheck ${item} at ${index}",
    }
    if kind == "map":
        second["task"] = template
    else:
        second["stages"] = [template]
    workflow_id = create(valid_spec([source, first, second]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["alpha", "beta"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    first_rows = [
        row
        for row in physical_rows(board, workflow_id)
        if json.loads(row["body"])["ultracode"]["logical_node"] == "fanout"
    ]
    finish(board, first_rows[0], {"result": "A"})
    finish(board, first_rows[1], {"result": "B"})
    result = runtime.reconcile(workflow_id, board=board)
    second_rows = [
        row
        for row in physical_rows(board, workflow_id)
        if json.loads(row["body"])["ultracode"]["logical_node"] == "second_fanout"
    ]
    assert len(second_rows) == 2
    for row in second_rows:
        packet = json.loads(row["body"])
        assert packet["parents"] == [parent["id"] for parent in first_rows]
        assert packet["dynamic_parent_outputs"] == [
            {
                "logical_node": "fanout",
                "output_digest": result["results"]["fanout"]["output_digest"],
            }
        ]


def test_map_treats_output_derived_node_reference_as_opaque(board):
    source, mapped = dynamic_source_and_map()
    sibling = task("sibling")
    sibling["outputs"] = ["value"]
    workflow_id = create(valid_spec([source, sibling, mapped]), board)["workflow_id"]
    rows = physical_rows(board, workflow_id)
    finish(
        board,
        next(row for row in rows if json.loads(row["body"])["ultracode"]["logical_node"] == "sibling"),
        {"value": "CROSS_BRANCH_SECRET"},
    )
    finish(
        board,
        next(row for row in rows if json.loads(row["body"])["ultracode"]["logical_node"] == "source"),
        {"items": ["${nodes.sibling.outputs.value}"]},
    )
    runtime_module().reconcile(workflow_id, board=board)
    prompt = json.loads(physical_rows(board, workflow_id)[-1]["body"])["prompt"]
    assert prompt == "Inspect ${nodes.sibling.outputs.value} at 0"
    assert "CROSS_BRANCH_SECRET" not in prompt


def test_map_treats_dynamic_tokens_from_ancestor_output_as_opaque(board):
    source, mapped = dynamic_source_and_map()
    source["outputs"] = ["items", "prefix"]
    mapped["task"]["prompt"] = "${nodes.source.outputs.prefix}"
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    finish(
        board,
        physical_rows(board, workflow_id)[0],
        {"items": ["ACTUAL_ITEM"], "prefix": "literal ${item} ${index} ${previous}"},
    )
    runtime_module().reconcile(workflow_id, board=board)
    prompt = json.loads(physical_rows(board, workflow_id)[-1]["body"])["prompt"]
    assert prompt == "literal ${item} ${index} ${previous}"


def test_map_runtime_size_is_bounded_before_fanout(board):
    source, mapped = dynamic_source_and_map(max_items=2)
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    source_row = physical_rows(board, workflow_id)[0]
    finish(board, source_row, {"items": ["a", "b", "c"]})
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "SAFETY_CAP"
    assert len(physical_rows(board, workflow_id)) == 1


def test_map_continue_policy_preserves_item_failure_and_completes(board):
    source, mapped = dynamic_source_and_map(failure_policy="continue")
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    source_row = physical_rows(board, workflow_id)[0]
    finish(board, source_row, {"items": ["bad", "good"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)
    from hermes_cli import kanban_db as kb
    conn = kb.connect(board=board)
    try:
        kb.block_task(conn, rows[1]["id"], reason="item failed", kind="capability")
    finally:
        conn.close()
    finish(board, rows[2], {"result": "B"})
    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == "DONE"
    assert result["results"]["fanout"]["outputs"] == {
        "results": [{"error": "item failed"}, {"result": "B"}]
    }


def test_pipeline_streams_each_item_without_global_stage_barrier(board):
    source = task("source")
    source["outputs"] = ["items"]
    pipeline = {
        "id": "flow",
        "kind": "pipeline",
        "needs": ["source"],
        "items": {"node": "source", "field": "items"},
        "max_items": 2,
        "failure_policy": "fail_fast",
        "stages": [
            {**agent_template(profile="codexluna", mode="read", outputs=["draft"]), "prompt": "Draft ${item}"},
            {
                **agent_template(profile="codexsolreviewer", mode="review", outputs=["verdict"]),
                "prompt": "Review ${item} using ${previous}",
            },
        ],
    }
    workflow_id = create(valid_spec([source, pipeline]), board)["workflow_id"]
    source_row = physical_rows(board, workflow_id)[0]
    finish(board, source_row, {"items": ["a", "b"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)
    stage0 = rows[1:]
    assert len(stage0) == 2
    finish(board, stage0[0], {"draft": "A"})
    runtime.reconcile(workflow_id, board=board)
    physical = [json.loads(row["body"])["ultracode"]["physical_node"] for row in physical_rows(board, workflow_id)]
    assert "flow.stage.1.item.0" in physical
    assert "flow.stage.1.item.1" not in physical

    rows = physical_rows(board, workflow_id)
    finish(board, next(row for row in rows if json.loads(row["body"])["ultracode"]["physical_node"] == "flow.stage.0.item.1"), {"draft": "B"})
    finish(board, next(row for row in rows if json.loads(row["body"])["ultracode"]["physical_node"] == "flow.stage.1.item.0"), {"verdict": "pass"})
    runtime.reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)
    finish(board, next(row for row in rows if json.loads(row["body"])["ultracode"]["physical_node"] == "flow.stage.1.item.1"), {"verdict": "pass"})
    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == "DONE"
    assert result["results"]["flow"]["outputs"] == {
        "results": [{"verdict": "pass"}, {"verdict": "pass"}]
    }


def test_pipeline_treats_previous_output_node_reference_as_opaque(board):
    source = task("source")
    source["outputs"] = ["items"]
    sibling = task("sibling")
    sibling["outputs"] = ["value"]
    pipeline = {
        "id": "flow",
        "kind": "pipeline",
        "needs": ["source"],
        "items": {"node": "source", "field": "items"},
        "max_items": 1,
        "failure_policy": "fail_fast",
        "stages": [
            {**agent_template(profile="codexluna", mode="read", outputs=["draft"]), "prompt": "Draft ${item}"},
            {
                **agent_template(profile="codexsolreviewer", mode="review", outputs=["verdict"]),
                "prompt": "Review ${item} using ${previous}",
            },
        ],
    }
    workflow_id = create(valid_spec([source, sibling, pipeline]), board)["workflow_id"]
    rows = physical_rows(board, workflow_id)
    finish(
        board,
        next(row for row in rows if json.loads(row["body"])["ultracode"]["logical_node"] == "sibling"),
        {"value": "CROSS_BRANCH_SECRET"},
    )
    finish(
        board,
        next(row for row in rows if json.loads(row["body"])["ultracode"]["logical_node"] == "source"),
        {"items": ["item"]},
    )
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    stage0 = physical_rows(board, workflow_id)[-1]
    finish(board, stage0, {"draft": "${nodes.sibling.outputs.value}"})
    runtime.reconcile(workflow_id, board=board)
    prompt = json.loads(physical_rows(board, workflow_id)[-1]["body"])["prompt"]
    assert prompt == 'Review item using {"draft":"${nodes.sibling.outputs.value}"}'
    assert "CROSS_BRANCH_SECRET" not in prompt


def test_pipeline_treats_dynamic_tokens_from_ancestor_output_as_opaque(board):
    source = task("source")
    source["outputs"] = ["items", "prefix"]
    pipeline = {
        "id": "flow",
        "kind": "pipeline",
        "needs": ["source"],
        "items": {"node": "source", "field": "items"},
        "max_items": 1,
        "failure_policy": "fail_fast",
        "stages": [
            {
                **agent_template(profile="codexluna", mode="read", outputs=["draft"]),
                "prompt": "${nodes.source.outputs.prefix}",
            }
        ],
    }
    workflow_id = create(valid_spec([source, pipeline]), board)["workflow_id"]
    finish(
        board,
        physical_rows(board, workflow_id)[0],
        {"items": ["ACTUAL_ITEM"], "prefix": "literal ${item} ${index} ${previous}"},
    )
    runtime_module().reconcile(workflow_id, board=board)
    prompt = json.loads(physical_rows(board, workflow_id)[-1]["body"])["prompt"]
    assert prompt == "literal ${item} ${index} ${previous}"


def test_dynamic_worst_case_counts_against_physical_budget():
    source, mapped = dynamic_source_and_map(max_items=12)
    spec = valid_spec([source, mapped])
    spec["budget"]["max_physical_nodes"] = 12
    with pytest.raises(ValueError, match="worst-case graph size"):
        validate(spec)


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


def test_control_root_remains_sticky_blocked_during_ready_recompute(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    conn = kb.connect(board=board)
    try:
        assert kb.get_task(conn, workflow_id).status == "blocked"
        kb.recompute_ready(conn)
        assert kb.get_task(conn, workflow_id).status == "blocked"
    finally:
        conn.close()


def test_stop_holds_only_inflight_work_and_restart_preserves_lineage(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    spec = valid_spec([task("a"), task("b", needs=["a"])])
    workflow_id = create(spec, board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    finish(board, first, {"value": "one", "verdict": "pass", "candidate_revision": "r1"})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    second = physical_rows(board, workflow_id)[-1]
    claimed = claim(board, second)
    conn = kb.connect(board=board)
    try:
        kb._set_worker_pid(conn, second["id"], 999_996)
    finally:
        conn.close()
    monkeypatch.setattr(
        runtime,
        "_worker_birth_identity",
        lambda *_args, **_kwargs: {"verified": True, "create_time": 1.0},
    )
    monkeypatch.setattr(
        runtime,
        "_terminate_owned_worker",
        lambda **_kwargs: {"host_local": True, "identity_verified": True, "terminated": True},
    )
    first_digest = runtime.status_workflow(workflow_id, board=board)["results"]["a"]["output_digest"]

    stopped = runtime.control_workflow(workflow_id, "stop", reason="operator stop", board=board)
    assert stopped["status"] == "STOPPED"
    assert stopped["nodes"] == {"a": "done", "b": "stopped"}
    assert stopped["results"]["a"]["output_digest"] == first_digest

    restarted = runtime.control_workflow(workflow_id, "restart", board=board)
    assert restarted["status"] == "RUNNING"
    rows = physical_rows(board, workflow_id)
    assert [row["id"] for row in rows] == [first["id"], second["id"]]
    next_run = claim(board, rows[-1])
    assert next_run.current_run_id != claimed.current_run_id
    assert runtime.status_workflow(workflow_id, board=board)["results"]["a"]["output_digest"] == first_digest

    conn = kb.connect(board=board)
    try:
        runs = kb.list_runs(conn, second["id"])
    finally:
        conn.close()
    assert [run.outcome for run in runs] == ["blocked", None]


def test_stop_waits_for_pid_registration_before_claiming_stopped(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"])
        assert claimed is not None and claimed.worker_pid is None
    finally:
        conn.close()

    runtime = runtime_module()
    pending = runtime.control_workflow(workflow_id, "stop", board=board)
    assert pending["status"] == "STOP_PENDING"
    assert physical_rows(board, workflow_id)[0]["status"] == "running"

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        env={
            **os.environ,
            "HERMES_KANBAN_TASK": row["id"],
            "HERMES_KANBAN_RUN_ID": str(claimed.current_run_id),
            "HERMES_KANBAN_CLAIM_LOCK": claimed.claim_lock,
        },
        start_new_session=True,
    )
    conn = kb.connect(board=board)
    try:
        kb._set_worker_pid(conn, row["id"], process.pid)
    finally:
        conn.close()
    persist_worker_birth(board, row["id"], claimed, process)
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter([runtime.psutil.Process(process.pid)]))
    try:
        stopped = runtime.control_workflow(workflow_id, "stop", board=board)
        assert stopped["status"] == "STOPPED"
        assert process.wait(timeout=5) != 0
    finally:
        if process.poll() is None:
            process.kill()


def test_stop_ready_hold_losing_to_claim_stays_pending(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    original = runtime._hold_ready_task
    raced = {}

    def claim_before_ready_cas(module, conn, task_id, *, reason):
        claimed = module.claim_task(conn, task_id)
        assert claimed is not None
        raced["run_id"] = claimed.current_run_id
        result = original(module, conn, task_id, reason=reason)
        module._set_worker_pid(conn, task_id, 424_242)
        return result

    monkeypatch.setattr(runtime, "_hold_ready_task", claim_before_ready_cas)
    result = runtime.control_workflow(workflow_id, "stop", board=board)
    conn = kb.connect(board=board)
    try:
        task_row = kb.get_task(conn, row["id"])
    finally:
        conn.close()
    assert result["status"] == "STOP_PENDING"
    assert task_row.status == "running"
    assert task_row.current_run_id == raced["run_id"]
    assert task_row.worker_pid == 424_242


def test_stop_terminates_owned_live_worker_tree(board, tmp_path):
    import os
    import psutil
    import subprocess
    import sys

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    process = None
    child_pid = None
    try:
        claimed = kb.claim_task(conn, row["id"])
        env = dict(os.environ)
        env.update(
            HERMES_KANBAN_TASK=row["id"],
            HERMES_KANBAN_RUN_ID=str(claimed.current_run_id),
            HERMES_KANBAN_CLAIM_LOCK=claimed.claim_lock,
        )
        child_file = tmp_path / "child.pid"
        code = (
            "import os,subprocess,sys,time;"
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
            "env=os.environ,start_new_session=True);"
            f"open({str(child_file)!r},'w').write(str(p.pid));"
            "time.sleep(60)"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            env=env,
            start_new_session=True,
        )
        kb._set_worker_pid(conn, row["id"], process.pid)
    finally:
        conn.close()
    persist_worker_birth(board, row["id"], claimed, process)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not child_file.exists():
            time.sleep(0.05)
        child_pid = int(child_file.read_text())
        stopped = runtime_module().control_workflow(workflow_id, "stop", board=board)
        assert stopped["status"] == "STOPPED"
        assert process.wait(timeout=5) != 0
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and psutil.pid_exists(child_pid):
            time.sleep(0.05)
        assert not psutil.pid_exists(child_pid)
        restarted = runtime_module().control_workflow(workflow_id, "restart", board=board)
        assert restarted["status"] == "RUNNING"
    finally:
        if process.poll() is None:
            process.kill()
        if child_pid and psutil.pid_exists(child_pid):
            psutil.Process(child_pid).kill()


def test_stop_does_not_signal_pid_with_wrong_claim_identity(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        env={
            **os.environ,
            "HERMES_KANBAN_TASK": row["id"],
            "HERMES_KANBAN_RUN_ID": str(claimed.current_run_id),
            "HERMES_KANBAN_CLAIM_LOCK": "foreign-claim-capability",
        },
        start_new_session=True,
    )
    conn = kb.connect(board=board)
    try:
        kb._set_worker_pid(conn, row["id"], process.pid)
    finally:
        conn.close()
    persist_worker_birth(board, row["id"], claimed, process)
    try:
        pending = runtime_module().control_workflow(workflow_id, "stop", board=board)
        assert pending["status"] == "STOP_PENDING"
        assert process.poll() is None
        assert physical_rows(board, workflow_id)[0]["status"] == "running"
    finally:
        process.kill()
        process.wait(timeout=5)


def test_owned_worker_signal_access_denied_stays_pending(monkeypatch):
    runtime = runtime_module()

    class DeniedProcess:
        pid = 424242

        def environ(self):
            return {
                "HERMES_KANBAN_TASK": "t_owned",
                "HERMES_KANBAN_RUN_ID": "7",
                "HERMES_KANBAN_CLAIM_LOCK": "claim-owned",
            }

        def children(self, recursive=False):
            return []

        def create_time(self):
            return 1.0

        def is_running(self):
            return True

        def status(self):
            return runtime.psutil.STATUS_RUNNING

        def terminate(self):
            raise runtime.psutil.AccessDenied(self.pid)

        def kill(self):
            raise runtime.psutil.AccessDenied(self.pid)

    process = DeniedProcess()
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: process)
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter([process]))

    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=7,
        worker_pid=process.pid,
        claim_lock="claim-owned",
        worker_create_time=1.0,
    )
    assert result["identity_verified"] is True
    assert result["terminated"] is False
    assert result["survivor_pids"] == [process.pid]


def test_owned_worker_descendant_inventory_access_denied_stays_pending(monkeypatch):
    runtime = runtime_module()

    class RootProcess:
        pid = 424243
        active = True

        def environ(self):
            return {
                "HERMES_KANBAN_TASK": "t_owned",
                "HERMES_KANBAN_RUN_ID": "8",
                "HERMES_KANBAN_CLAIM_LOCK": "claim-owned",
            }

        def children(self, recursive=False):
            raise runtime.psutil.AccessDenied(self.pid)

        def create_time(self):
            return 1.0

        def is_running(self):
            return self.active

        def status(self):
            return runtime.psutil.STATUS_RUNNING

        def terminate(self):
            self.active = False

        def kill(self):
            self.active = False

    process = RootProcess()
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: process)
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter([process]))
    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=8,
        worker_pid=process.pid,
        claim_lock="claim-owned",
        worker_create_time=1.0,
    )
    assert result["identity_verified"] is True
    assert result["terminated"] is False
    assert result["inventory_complete"] is False


def test_unrelated_unreadable_process_does_not_poison_owned_inventory(monkeypatch):
    runtime = runtime_module()

    class RootProcess:
        pid = 424_250
        active = True

        def environ(self):
            return {
                "HERMES_KANBAN_TASK": "t_owned",
                "HERMES_KANBAN_RUN_ID": "11",
                "HERMES_KANBAN_CLAIM_LOCK": "claim-owned",
            }

        def children(self, recursive=False):
            return []

        def create_time(self):
            return 1.0

        def is_running(self):
            return self.active

        def status(self):
            return runtime.psutil.STATUS_RUNNING

        def terminate(self):
            self.active = False

        def kill(self):
            self.active = False

    class UnrelatedProcess:
        pid = 424_251

        def environ(self):
            raise runtime.psutil.AccessDenied(self.pid)

    root = RootProcess()
    unrelated = UnrelatedProcess()
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: root)
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter([root, unrelated]))
    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=11,
        worker_pid=root.pid,
        claim_lock="claim-owned",
        worker_create_time=1.0,
    )
    assert result["terminated"] is True
    assert result["inventory_complete"] is True


def test_stop_finds_reparented_process_by_non_authorizing_attempt_marker(monkeypatch):
    runtime = runtime_module()
    marker = runtime._attempt_lifecycle_marker("t_owned", 9, "claim-owned")

    class Process:
        def __init__(self, pid, environment):
            self.pid = pid
            self.environment = environment
            self.active = True
            self.signalled = False

        def environ(self):
            return self.environment

        def children(self, recursive=False):
            return []

        def create_time(self):
            return float(self.pid)

        def is_running(self):
            return self.active

        def status(self):
            return runtime.psutil.STATUS_RUNNING

        def terminate(self):
            self.signalled = True
            self.active = False

        def kill(self):
            self.signalled = True
            self.active = False

    root = Process(
        424_244,
        {
            "HERMES_KANBAN_TASK": "t_owned",
            "HERMES_KANBAN_RUN_ID": "9",
            "HERMES_KANBAN_CLAIM_LOCK": "claim-owned",
        },
    )
    detached = Process(
        424_245,
        {runtime.LIFECYCLE_MARKER_ENV: marker},
    )
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: root)
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter([root, detached]))

    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=9,
        worker_pid=root.pid,
        claim_lock="claim-owned",
        worker_create_time=root.create_time(),
    )
    assert result["terminated"] is True
    assert root.signalled is True
    assert detached.signalled is True
    assert result["owned_pids"] == [root.pid, detached.pid]


def test_stop_stays_pending_when_root_exited_and_scrubbed_child_is_unprovable(tmp_path):
    import signal

    runtime = runtime_module()
    child_file = tmp_path / "scrubbed-child.pid"
    code = (
        "import subprocess,sys;"
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
        "env={},start_new_session=True);"
        f"open({str(child_file)!r},'w').write(str(p.pid))"
    )
    root = subprocess.Popen(
        [sys.executable, "-c", code],
        env={
            **os.environ,
            "HERMES_KANBAN_TASK": "t_owned",
            "HERMES_KANBAN_RUN_ID": "10",
            "HERMES_KANBAN_CLAIM_LOCK": "claim-owned",
        },
        start_new_session=True,
    )
    root_create_time = runtime.psutil.Process(root.pid).create_time()
    child_pid = None
    try:
        assert root.wait(timeout=5) == 0
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not child_file.exists():
            time.sleep(0.05)
        child_pid = int(child_file.read_text())
        result = runtime._terminate_owned_worker(
            task_id="t_owned",
            run_id=10,
            worker_pid=root.pid,
            claim_lock="claim-owned",
            worker_create_time=root_create_time,
        )
        assert result["terminated"] is False
        assert result["inventory_complete"] is False
        assert "cannot be proven" in result["reason"]
        assert runtime.psutil.pid_exists(child_pid)
    finally:
        if child_pid and runtime.psutil.pid_exists(child_pid):
            os.kill(child_pid, signal.SIGKILL)


def test_owned_worker_birth_mismatch_is_never_signalled(monkeypatch):
    runtime = runtime_module()

    class ReusedProcess:
        pid = 424244
        signalled = False

        def environ(self):
            return {
                "HERMES_KANBAN_TASK": "t_owned",
                "HERMES_KANBAN_RUN_ID": "9",
                "HERMES_KANBAN_CLAIM_LOCK": "claim-owned",
            }

        def create_time(self):
            return 2.0

    process = ReusedProcess()
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: process)
    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=9,
        worker_pid=process.pid,
        claim_lock="claim-owned",
        worker_create_time=1.0,
    )
    assert result["identity_verified"] is False
    assert result["terminated"] is False


def test_worker_birth_marker_is_fenced_and_persisted(board, tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    worker_pid = 424245
    conn = kb.connect(board=board)
    try:
        kb._set_worker_pid(conn, row["id"], worker_pid)
        task_row = kb.get_task(conn, row["id"])
        events = kb.list_events(conn, row["id"])
    finally:
        conn.close()
    spawned = next(event for event in events if event.kind == "spawned")
    template = tmp_path / "worker-template"
    runs = template / "runs"
    attempt = runs / f"{row['id']}-{claimed.current_run_id}"
    attempt.mkdir(parents=True)
    runs.chmod(0o700)
    attempt.chmod(0o700)
    marker = attempt / ".worker-birth"
    marker.write_text(f"{worker_pid}\n")
    marker.chmod(0o400)
    monkeypatch.setenv("HERMES_GPT56_CODEX_HOME", str(template))

    class WorkerProcess:
        def environ(self):
            return {
                "HERMES_KANBAN_TASK": row["id"],
                "HERMES_KANBAN_RUN_ID": str(claimed.current_run_id),
                "HERMES_KANBAN_CLAIM_LOCK": claimed.claim_lock,
            }

        def create_time(self):
            return float(spawned.created_at)

    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: WorkerProcess())
    conn = kb.connect(board=board)
    try:
        first = runtime._worker_birth_identity(kb, conn, task_row)
        second = runtime._worker_birth_identity(kb, conn, task_row)
        birth_events = [
            event
            for event in kb.list_events(conn, row["id"])
            if event.kind == "uc_worker_birth"
        ]
    finally:
        conn.close()
    assert first["verified"] is True and first["source"] == "handoff_marker"
    assert second["verified"] is True and second["source"] == "durable_event"
    assert len(birth_events) == 1
    assert birth_events[0].run_id == claimed.current_run_id


def test_stop_surviving_worker_is_pending_and_never_persists_stopped(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"])
        kb._set_worker_pid(conn, row["id"], 999_999)
    finally:
        conn.close()
    runtime = runtime_module()
    monkeypatch.setattr(
        runtime,
        "_worker_birth_identity",
        lambda *_args, **_kwargs: {"verified": True, "create_time": 1.0},
    )
    monkeypatch.setattr(
        runtime,
        "_terminate_owned_worker",
        lambda **_kwargs: {
            "host_local": True,
            "identity_verified": True,
            "terminated": False,
            "survivor_pids": [999_999],
        },
    )
    result = runtime.control_workflow(workflow_id, "stop", board=board)
    assert result["status"] == "STOP_PENDING"
    conn = kb.connect(board=board)
    try:
        task_row = kb.get_task(conn, row["id"])
        kinds = [event.kind for event in kb.list_events(conn, workflow_id)]
    finally:
        conn.close()
    assert task_row.status == "running" and task_row.current_run_id == claimed.current_run_id
    assert "uc_stop_pending" in kinds
    assert "uc_stopped" not in kinds


def test_cancel_surviving_worker_is_pending_not_terminal(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    conn = kb.connect(board=board)
    try:
        kb.claim_task(conn, row["id"])
        kb._set_worker_pid(conn, row["id"], 999_998)
    finally:
        conn.close()
    runtime = runtime_module()
    monkeypatch.setattr(
        runtime,
        "_worker_birth_identity",
        lambda *_args, **_kwargs: {"verified": True, "create_time": 1.0},
    )
    monkeypatch.setattr(
        runtime,
        "_terminate_owned_worker",
        lambda **_kwargs: {
            "host_local": True,
            "identity_verified": True,
            "terminated": False,
            "survivor_pids": [999_998],
        },
    )

    result = runtime.control_workflow(workflow_id, "cancel", board=board)
    assert result["status"] == "CANCEL_PENDING"
    assert result["terminal"] is None
    assert physical_rows(board, workflow_id)[0]["status"] == "running"


def test_cancel_preserves_completion_that_wins_termination_race(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"])
        kb._set_worker_pid(conn, row["id"], 999_997)
        packet = json.loads(kb.get_task(conn, row["id"]).body)
    finally:
        conn.close()
    runtime = runtime_module()
    monkeypatch.setattr(
        runtime,
        "_worker_birth_identity",
        lambda *_args, **_kwargs: {"verified": True, "create_time": 1.0},
    )

    def complete_during_termination(*_args, **_kwargs):
        race_conn = kb.connect(board=board)
        try:
            metadata = runtime._completion_metadata(
                packet,
                task_id=row["id"],
                verdict="pass",
                outputs={"value": "race", "verdict": "pass", "candidate_revision": "r1"},
                artifacts=[],
            )
            assert kb.complete_task(
                race_conn,
                row["id"],
                summary="completion won",
                metadata=metadata,
                expected_run_id=claimed.current_run_id,
            )
        finally:
            race_conn.close()
        return {
            "prev_pid": 999_997,
            "host_local": True,
            "termination_attempted": True,
            "terminated": True,
            "sigkill": False,
        }

    monkeypatch.setattr(runtime, "_terminate_owned_worker", complete_during_termination)
    result = runtime.control_workflow(workflow_id, "cancel", board=board)
    assert result["status"] == "CANCELLED"
    assert physical_rows(board, workflow_id)[0]["status"] == "done"
    assert result["results"]["inspect"]["outputs"]["value"] == "race"


def test_cancel_preserves_completed_outputs_and_archives_only_unfinished(board):
    spec = valid_spec([task("a"), task("b", needs=["a"])])
    workflow_id = create(spec, board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    finish(board, first, {"value": "one", "verdict": "pass", "candidate_revision": "r1"})
    runtime_module().reconcile(workflow_id, board=board)
    before = runtime_module().status_workflow(workflow_id, board=board)
    first_digest = before["results"]["a"]["output_digest"]

    result = runtime_module().control_workflow(workflow_id, "cancel", reason="operator stop", board=board)
    assert result["status"] == "CANCELLED"
    rows = physical_rows(board, workflow_id)
    assert [row["status"] for row in rows] == ["done", "archived"]
    assert result["nodes"] == {"a": "done", "b": "cancelled"}
    assert result["results"]["a"]["output_digest"] == first_digest
    assert result["actionable_count"] == 0
    assert runtime_module().control_workflow(workflow_id, "cancel", board=board) == result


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


def test_reconcile_all_ignores_terminal_event_when_root_is_sticky_blocked(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    runtime = runtime_module()
    conn = kb.connect(board=board)
    try:
        runtime._append_terminal(conn, workflow_id, "SAFETY_CAP", "test terminal")
    finally:
        conn.close()
    assert runtime.status_workflow(workflow_id, board=board)["status"] == "SAFETY_CAP"
    assert runtime.reconcile_all(board=board) == []


def test_control_root_uses_native_block_transition(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    conn = kb.connect(board=board)
    try:
        blocked = [event for event in kb.list_events(conn, workflow_id) if event.kind == "blocked"]
    finally:
        conn.close()
    assert len(blocked) == 1
    payload = blocked[0].payload
    assert payload["kind"] == "needs_input"
    assert payload["reason"].startswith("Ultracode control-plane root")
    assert "worker_initiated" not in payload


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


def test_managed_dependency_block_stays_blocked_during_ready_recompute(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)

    result = runtime_module().block_current_node(
        {"reason": "waiting for an external fixture", "kind": "dependency"},
        task_id=row["id"],
        expected_run_id=claimed.current_run_id,
        board=board,
    )
    assert result["status"] == "BLOCKED"

    conn = kb.connect(board=board)
    try:
        kb.recompute_ready(conn)
        task_row = kb.get_task(conn, row["id"])
    finally:
        conn.close()
    assert task_row is not None and task_row.status == "blocked"
    assert runtime_module().status_workflow(workflow_id, board=board)["status"] == "BLOCKED"


def test_workflow_watcher_returns_one_terminal_notification(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    runtime = runtime_module()
    with ThreadPoolExecutor(max_workers=1) as pool:
        watcher = pool.submit(
            runtime.wait_for_workflow,
            workflow_id,
            board=board,
            interval_seconds=0.01,
            timeout_seconds=2,
        )
        finish(
            board,
            row,
            {"value": "full output must stay durable", "verdict": "pass", "candidate_revision": "r1"},
            summary="\n   Compact handoff for Main   \nignored detail",
        )
        status = runtime.reconcile(workflow_id, board=board)
        notification = watcher.result(timeout=5)

    expected_result = {
        "logical_node": "inspect",
        "task_id": row["id"],
        "verdict": "pass",
        "summary": "Compact handoff for Main",
        "output_digest": status["results"]["inspect"]["output_digest"],
    }
    assert notification["workflow_id"] == workflow_id
    assert notification["watch_status"] == "terminal"
    assert notification["status"] == "DONE"
    assert notification["progress"] == {"done": 1, "total": 1}
    assert notification["latest_event_id"] > 0
    assert notification["terminal"] == {
        "status": "DONE",
        "reason": "all required logical nodes completed",
    }
    assert status["terminal_result"] == expected_result
    assert notification["result"] == expected_result
    assert set(notification["result"]) == {
        "logical_node", "task_id", "verdict", "summary", "output_digest",
    }
    assert "outputs" not in notification["result"]
    assert "artifacts" not in notification["result"]


def test_workflow_watcher_deadline_returns_attention(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]

    notification = runtime_module().wait_for_workflow(
        workflow_id,
        board=board,
        interval_seconds=0.01,
        timeout_seconds=0.01,
    )

    assert notification["workflow_id"] == workflow_id
    assert notification["watch_status"] == "attention"
    assert notification["status"] == "RUNNING"
    assert notification["attention"] == {
        "kind": "watch_timeout",
        "reason": "watch deadline reached while workflow remains RUNNING",
    }


def test_workflow_watcher_rejects_non_finite_timing(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    finish(board, row, {"value": "ok", "verdict": "pass", "candidate_revision": "r1"})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)

    for kwargs in (
        {"interval_seconds": float("nan"), "timeout_seconds": 1},
        {"interval_seconds": float("inf"), "timeout_seconds": 1},
        {"interval_seconds": 0.01, "timeout_seconds": float("nan")},
        {"interval_seconds": 0.01, "timeout_seconds": float("inf")},
    ):
        with pytest.raises(runtime.WorkflowError, match="must be positive and finite"):
            runtime.wait_for_workflow(workflow_id, board=board, **kwargs)


def test_pre_tool_guard_only_applies_to_managed_tasks(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    task_id = row["id"]
    runtime = runtime_module()
    assert runtime.pre_tool_call(tool_name="kanban_complete", args={}, task_id="t_missing", board=board) is None
    unclaimed = runtime.pre_tool_call(tool_name="read_file", args={}, task_id=task_id, board=board)
    assert unclaimed["action"] == "block"
    claim(board, row)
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


def test_reconcile_adopts_structured_cli_completions_that_bypass_tool_hooks(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec([task("a"), task("b")]), board)["workflow_id"]
    rows = physical_rows(board, workflow_id)
    conn = kb.connect(board=board)
    try:
        for index, row in enumerate(rows):
            claimed = kb.claim_task(conn, row["id"])
            assert kb.complete_task(
                conn,
                row["id"],
                summary=f"raw {index}",
                metadata={
                    "ultracode_submission": {
                        "verdict": "pass",
                        "outputs": {
                            "value": f"v{index}",
                            "verdict": "pass",
                            "candidate_revision": f"r{index}",
                        },
                        "artifacts": [],
                    }
                },
                expected_run_id=claimed.current_run_id,
            )
    finally:
        conn.close()
    result = runtime_module().reconcile(workflow_id, board=board)
    assert result["status"] == "DONE"
    assert result["usage"]["estimated_tokens"] > 0
    rows = physical_rows(board, workflow_id)
    assert all("ultracode" in json.loads(row["metadata"]) for row in rows)
    events = runtime_module().workflow_events(workflow_id, board=board)
    assert sum(event["kind"] == "uc_completion_adopted" for event in events) == 2


def test_reconcile_recovers_late_completion_metadata_after_protocol_block(board):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    workflow_id = create(
        valid_spec([task("first"), task("second", needs=["first"])]), board
    )["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    claimed = claim(board, first)
    conn = kb.connect(board=board)
    try:
        assert kb.complete_task(
            conn,
            first["id"],
            summary="completion metadata is committed late",
            metadata={},
            expected_run_id=claimed.current_run_id,
        )
    finally:
        conn.close()

    blocked = runtime.reconcile(workflow_id, board=board)
    assert blocked["status"] == "BLOCKED"
    assert "no structured completion metadata" in blocked["terminal"]["reason"]

    conn = kb.connect(board=board)
    try:
        run = kb.latest_run(conn, first["id"])
        assert run is not None
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE task_runs SET metadata=? WHERE id=?",
                (
                    runtime.canonical_json(
                        {
                            "ultracode_submission": {
                                "verdict": "pass",
                                "outputs": {
                                    "value": "late",
                                    "verdict": "pass",
                                    "candidate_revision": "late-r1",
                                },
                                "artifacts": [],
                            }
                        }
                    ),
                    run.id,
                ),
            )
    finally:
        conn.close()

    recovered_all = runtime.reconcile_all(board=board)
    assert [item["workflow_id"] for item in recovered_all] == [workflow_id]
    recovered = runtime.status_workflow(workflow_id, board=board)
    assert recovered["status"] == "RUNNING"
    assert recovered["nodes"] == {"first": "done", "second": "ready"}
    kinds = [event["kind"] for event in runtime.workflow_events(workflow_id, board=board)]
    assert "uc_completion_adopted" in kinds
    assert "uc_terminal_recovered" in kinds


def test_post_tool_call_reconciles_explicit_kanban_completion(monkeypatch):
    runtime = runtime_module()
    seen = {}
    monkeypatch.setattr(
        runtime,
        "lifecycle_observe",
        lambda **kwargs: seen.update(kwargs) or {"managed": True},
    )

    result = runtime.post_tool_call(
        tool_name="kanban_complete",
        args={"task_id": "t_explicit"},
        task_id="",
        board="board-a",
    )

    assert result["managed"] is True
    assert seen == {"task_id": "t_explicit", "board": "board-a"}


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


def test_plugin_registers_controller_node_commands_and_lifecycle_hooks(monkeypatch, tmp_path):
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
            self.cli_commands = {}
            self.hooks = {}

        def register_tool(self, name, toolset, schema, handler, **kwargs):
            self.tools[name] = (toolset, schema, handler, kwargs)

        def register_command(self, name, handler, **kwargs):
            self.commands[name] = (handler, kwargs)

        def register_cli_command(self, name, **kwargs):
            self.cli_commands[name] = kwargs

        def register_hook(self, name, handler):
            self.hooks[name] = handler

    ctx = Context()
    real_codex = tmp_path / "codex"
    real_codex.write_text("#!/bin/sh\nexit 0\n")
    real_codex.chmod(0o700)
    monkeypatch.delenv("HERMES_GPT56_REAL_CODEX", raising=False)
    monkeypatch.delenv("HERMES_GPT56_CODEX_HOME", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(module.shutil, "which", lambda name: str(real_codex))
    module.register(ctx)
    wrapper_dir = str(PLUGIN / "runtime-assets/bin/gpt56-codex")
    assert os.environ["PATH"].split(os.pathsep)[0] == wrapper_dir
    assert os.environ["HERMES_GPT56_REAL_CODEX"] == str(real_codex)
    assert os.environ["HERMES_GPT56_CODEX_HOME"] == str(WORKER_CODEX_HOME)
    assert set(ctx.tools) == {"ultracode_workflow", "ultracode_node"}
    assert set(ctx.commands) == {"ultracode", "gpt56-dynamyicworkflow"}
    assert set(ctx.cli_commands) == {"ultracode"}
    assert {
        "pre_tool_call",
        "post_tool_call",
        "pre_llm_call",
        "post_api_request",
        "post_llm_call",
        "on_session_end",
        "kanban_task_claimed",
        "kanban_task_completed",
        "kanban_task_blocked",
    } <= set(ctx.hooks)
    for _, schema, _, _ in ctx.tools.values():
        assert schema["parameters"]["additionalProperties"] is False
    workflow_schema = ctx.tools["ultracode_workflow"][1]["parameters"]
    assert len(workflow_schema["properties"]["spec"]["properties"]["nodes"]["items"]["oneOf"]) == 4


def test_plugin_manifest_is_minimal_and_valid():
    import yaml

    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_text())
    assert manifest["name"] == "gpt56-ultracode-runtime"
    assert manifest["version"] == "2.3.0"
    assert manifest["kind"] == "standalone"
    assert set(manifest["provides_tools"]) == {"ultracode_workflow", "ultracode_node"}


def test_dashboard_backend_and_desktop_run_view_are_wired(board):
    manifest = json.loads((PLUGIN / "dashboard" / "manifest.json").read_text())
    assert manifest["name"] == "gpt56-ultracode-runtime"
    assert manifest["api"] == "plugin_api.py"
    api_file = PLUGIN / "dashboard" / manifest["api"]
    spec = importlib.util.spec_from_file_location("gpt56_ultracode_plugin_api_test", api_file)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    paths = {route.path for route in module.router.routes}
    assert {"/health", "/workflows", "/workflows/{workflow_id}", "/workflows/{workflow_id}/events"} <= paths
    assert manifest["version"] == "2.3.0"
    workflow_id = create(valid_spec(), board)["workflow_id"]
    status = runtime_module().status_workflow(workflow_id, board=board)
    result = subprocess.run(
        [
            "node",
            "--experimental-vm-modules",
            str(PLUGIN / "tests" / "desktop_plugin_smoke.mjs"),
        ],
        env={
            **os.environ,
            "HERMES_HOME": str(Path.home() / ".hermes"),
            "ULTRACODE_STATUS_FIXTURE": json.dumps(status),
        },
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "desktop plugin smoke ok" in result.stdout


def test_e2e_process_classifier_rejects_wrapper_and_accepts_routed_app_servers():
    path = PLUGIN / "tests" / "e2e_profile_canary.py"
    spec = importlib.util.spec_from_file_location("gpt56_ultracode_e2e_classifier_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    wrapper = (
        f"/bin/sh {module.PROFILE_WRAPPER} app-server "
        "-c sandbox_workspace_write.network_access=false"
    )
    node = (
        'node /opt/hermes/bin/codex -c model="gpt-5.6-luna" '
        '-c model_reasoning_effort="max" app-server '
        '-c sandbox_workspace_write.network_access=false'
    )
    native = (
        "/opt/hermes/lib/node_modules/@openai/codex/vendor/aarch64-apple-darwin/"
        'codex/codex -c model="gpt-5.6-luna" '
        '-c model_reasoning_effort="max" app-server'
    )

    assert module._app_server_kind(wrapper) == "wrapper"
    assert module._app_server_kind(node) == "launcher"
    assert module._app_server_kind(native) == "native"
    assert module._select_actual_app_server(
        [(10, 1, wrapper), (11, 10, node), (12, 11, native)], {10, 11, 12}
    ) == (12, native)
    assert module._select_actual_app_server([(10, 1, wrapper), (11, 10, node)], {10, 11}) is None

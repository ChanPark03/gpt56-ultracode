from __future__ import annotations

import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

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


def test_oversized_sqlite_runtime_is_rejected_before_root_creation(board):
    node = task("overflow")
    node["max_runtime_seconds"] = 1 << 63
    spec = valid_spec([node])
    runtime = runtime_module()
    before = runtime.list_workflows(board=board)
    assert plugin_module().AGENT_PROPERTIES["max_runtime_seconds"]["maximum"] == (1 << 63) - 1

    with pytest.raises(runtime.WorkflowError, match="max_runtime_seconds"):
        runtime.create_workflow(spec, profiles=PROFILES, ceilings=CEILINGS, board=board)

    assert runtime.list_workflows(board=board) == before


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


def test_ultracode_hides_large_workflow_warning_without_rejecting_the_graph():
    nodes = [task(f"node-{index}") for index in range(5)]
    nodes[0]["max_tokens"] = 800_000
    spec = valid_spec(nodes)
    spec["size_guideline"] = "small"
    preview = runtime_module().preview_workflow(
        spec, profiles=PROFILES, ceilings=CEILINGS
    )
    assert preview["plan"]
    assert preview["projection"]["physical_nodes"] == 10
    assert preview["projection"]["max_tokens"] > runtime_module().LARGE_WORKFLOW_TOKEN_WARNING
    assert not any(
        item["kind"] in {"graph_size", "token_projection"}
        for item in preview["advisories"]
    )


def test_hard_agent_ceiling_counts_all_permitted_retry_attempts():
    runtime = runtime_module()
    spec = valid_spec()
    spec["nodes"][0]["max_retries"] = 5
    spec["budget"].update(max_physical_nodes=5, max_active=1)

    with pytest.raises(runtime.WorkflowError, match="worst-case graph size 6"):
        runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)

    spec["budget"]["max_physical_nodes"] = 6
    validated = runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)
    assert runtime._projection(validated)["physical_nodes"] == 6


def test_non_ultracode_warning_uses_default_25_or_explicit_guideline_threshold():
    runtime = runtime_module()
    nodes = [task(f"node-{index}") for index in range(26)]
    for node in nodes:
        node["max_retries"] = 0
    spec = valid_spec(nodes)
    spec["budget"].update(max_physical_nodes=30, max_active=8)

    below_default = runtime._spec_advisories(
        runtime.validate_spec({**spec, "nodes": nodes[:15]}, profiles=PROFILES, ceilings=CEILINGS),
        show_large_workflow_warning=True,
    )
    at_default = runtime._spec_advisories(
        runtime.validate_spec(
            {**spec, "nodes": nodes[:25]}, profiles=PROFILES, ceilings=CEILINGS
        ),
        show_large_workflow_warning=True,
    )
    above_default = runtime._spec_advisories(
        runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS),
        show_large_workflow_warning=True,
    )
    explicit_medium = runtime._spec_advisories(
        runtime.validate_spec(
            {**spec, "size_guideline": "medium", "nodes": nodes[:15]},
            profiles=PROFILES,
            ceilings=CEILINGS,
        ),
        show_large_workflow_warning=True,
    )

    assert not any(item["kind"] == "graph_size" for item in below_default)
    assert not any(item["kind"] == "graph_size" for item in at_default)
    assert any(item["kind"] == "graph_size" for item in above_default)
    assert any(item["kind"] == "graph_size" for item in explicit_medium)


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
    assert set(runtime.configured_ceilings()) == {"max_active", "max_physical_nodes"}


@pytest.mark.parametrize(
    ("ceiling", "value"),
    (("max_active", 17), ("max_physical_nodes", 1001)),
)
def test_caller_supplied_ceilings_cannot_exceed_absolute_caps(ceiling, value):
    runtime = runtime_module()
    spec = valid_spec()
    supplied = {**runtime.ABSOLUTE_CEILINGS, ceiling: value}

    with pytest.raises(runtime.WorkflowError, match=rf"{ceiling} ceiling"):
        runtime.validate_spec(spec, profiles=PROFILES, ceilings=supplied)


def test_time_context_token_and_loop_estimates_do_not_reject_valid_dynamic_graphs():
    nodes = [task(node_id) for node_id in ("a", "b", "c", "final")]
    nodes[-1]["needs"] = ["a", "b", "c"]
    for node in nodes:
        node.update(
            max_runtime_seconds=5_400,
            max_context_chars=220_000,
            max_tokens=3_000_000,
        )
    spec = valid_spec(nodes)
    spec["budget"].update(
        max_physical_nodes=32,
        max_active=4,
        max_elapsed_seconds=14_400,
    )
    assert validate(spec)["budget"]["max_elapsed_seconds"] == 14_400

    loop_spec = valid_spec([loop_node(max_iterations=11)])
    loop_spec["budget"]["max_physical_nodes"] = 32
    assert validate(loop_spec)["nodes"][0]["max_iterations"] == 11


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
    run_root = tmp_path / "private-runs"
    run_homes = [run_root / "t_probe_a-19", run_root / "t_probe_b-20"]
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
                        "HERMES_GPT56_AUTH_SOURCE": str(template_auth),
                        "HERMES_GPT56_RUN_ROOT": str(run_root),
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
    assert not (WORKER_CODEX_HOME / "auth.json").exists()
    installed_auth = Path.home() / ".hermes/runtime/gpt56-ultracode/auth.json"
    if installed_auth.exists() or installed_auth.is_symlink():
        assert installed_auth.is_symlink()
        assert installed_auth.resolve() == Path.home() / ".codex/auth.json"


def test_plugin_configures_one_shared_external_run_root(monkeypatch):
    plugin = plugin_module()
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("HERMES_GPT56_RUN_ROOT", raising=False)
    monkeypatch.delenv("HERMES_GPT56_AUTH_SOURCE", raising=False)
    plugin._configure_worker_runtime()
    assert os.environ["HERMES_GPT56_RUN_ROOT"] == str(
        Path.home() / ".hermes/runtime/gpt56-ultracode/runs"
    )
    assert os.environ["HERMES_GPT56_AUTH_SOURCE"] == str(
        Path.home() / ".hermes/runtime/gpt56-ultracode/auth.json"
    )


def test_plugin_configures_worker_runtime_from_custom_hermes_home(monkeypatch, tmp_path):
    plugin = plugin_module()
    custom_home = tmp_path / "custom-hermes"
    monkeypatch.setenv("HERMES_HOME", str(custom_home))
    monkeypatch.delenv("HERMES_GPT56_RUN_ROOT", raising=False)
    monkeypatch.delenv("HERMES_GPT56_AUTH_SOURCE", raising=False)

    plugin._configure_worker_runtime()

    assert os.environ["HERMES_GPT56_RUN_ROOT"] == str(
        custom_home / "runtime/gpt56-ultracode/runs"
    )
    assert os.environ["HERMES_GPT56_AUTH_SOURCE"] == str(
        custom_home / "runtime/gpt56-ultracode/auth.json"
    )


def test_plugin_configures_named_profile_worker_from_parent_hermes_root(
    monkeypatch, tmp_path
):
    plugin = plugin_module()
    root_home = tmp_path / "custom-hermes"
    profile_home = root_home / "profiles/codexterra"
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    monkeypatch.delenv("HERMES_GPT56_RUN_ROOT", raising=False)
    monkeypatch.delenv("HERMES_GPT56_AUTH_SOURCE", raising=False)

    plugin._configure_worker_runtime()

    assert os.environ["HERMES_GPT56_RUN_ROOT"] == str(
        root_home / "runtime/gpt56-ultracode/runs"
    )
    assert os.environ["HERMES_GPT56_AUTH_SOURCE"] == str(
        root_home / "runtime/gpt56-ultracode/auth.json"
    )


def test_plugin_moves_managed_codex_wrapper_to_path_front(monkeypatch):
    plugin = plugin_module()
    assert plugin.__file__
    wrapper_dir = str(
        Path(plugin.__file__).resolve().parent
        / "runtime-assets/bin/gpt56-codex"
    )
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}{wrapper_dir}")
    plugin._configure_worker_runtime()
    assert os.environ["PATH"].split(os.pathsep)[0] == wrapper_dir


def test_worker_cli_shows_packet_and_completes_through_fenced_runtime(board, tmp_path):
    node = task("inspect")
    node["max_tokens"] = 10
    workflow_id = create(valid_spec([node]), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    script = PLUGIN / "worker_cli.py"
    codex_home = tmp_path / "worker-codex-home"
    rollout = codex_home / "sessions/2026/08/04/rollout-test.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 900,
                            "cached_input_tokens": 600,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 100,
                            "reasoning_output_tokens": 10,
                            "total_tokens": 1000,
                        }
                    },
                },
            }
        )
        + "\n"
    )
    env = {
        **os.environ,
        "HERMES_KANBAN_TASK": row["id"],
        "HERMES_KANBAN_RUN_ID": str(claimed.current_run_id),
        "HERMES_KANBAN_CLAIM_LOCK": claimed.claim_lock,
        "HERMES_KANBAN_BOARD": board,
        "CODEX_HOME": str(codex_home),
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
    assert result["usage"]["observed_tokens"] == 1000, result
    assert result["usage"]["estimated_tokens"] == 0


def test_worker_cli_persists_completion_before_usage(monkeypatch):
    path = PLUGIN / "worker_cli.py"
    spec = importlib.util.spec_from_file_location("gpt56_ultracode_worker_cli", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    order = []
    monkeypatch.setattr(
        module,
        "_authorized_task",
        lambda: (SimpleNamespace(id="t_worker"), 7, "board-a"),
    )
    monkeypatch.setattr(
        module.runtime,
        "complete_current_node",
        lambda *args, **kwargs: order.append("completion") or {"status": "DONE"},
    )
    monkeypatch.setattr(
        module.runtime,
        "enforce_token_budget",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        module,
        "_record_codex_usage",
        lambda *args, **kwargs: order.append("usage"),
    )

    assert module.complete('{"verdict":"pass","summary":"done","outputs":{},"artifacts":[]}')["status"] == "DONE"
    assert order == ["completion", "usage"]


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
    monkeypatch.setattr(plugin, "load_workflow", lambda name, scope=None: {"spec": spec})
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


def test_explicit_return_must_name_a_declared_output_on_a_terminal_node():
    first = task("first")
    final = task("final", needs=["first"], mode="synthesize", profile="codexterra")
    final["outputs"] = ["result", "verdict", "candidate_revision"]
    final["prompt"] = "Return ${nodes.first.outputs.value}"
    spec = valid_spec([first, final])
    spec["return"] = {"node": "final", "field": "result"}
    assert validate(spec)["return"] == {"node": "final", "field": "result"}

    spec["return"]["field"] = "missing"
    with pytest.raises(ValueError, match="return output is not declared"):
        validate(spec)


def test_explicit_return_node_cannot_be_conditionally_skipped():
    first = task("first")
    final = task("final", needs=["first"])
    final["when"] = {"node": "first", "field": "value", "exists": True}
    spec = valid_spec([first, final])
    spec["return"] = {"node": "final", "field": "value"}
    with pytest.raises(ValueError, match="return node must not be conditional"):
        validate(spec)


def test_synthesis_requires_explicit_dataflow_from_each_direct_parent():
    left = task("left")
    right = task("right")
    final = task(
        "final",
        needs=["left", "right"],
        mode="synthesize",
        profile="codexterra",
    )
    final["outputs"] = ["result", "verdict", "candidate_revision"]
    final["prompt"] = "Synthesize ${nodes.left.outputs.value}"
    spec = valid_spec([left, right, final])
    spec["return"] = {"node": "final", "field": "result"}

    with pytest.raises(
        ValueError,
        match="synthesis must reference unconditional direct parent outputs: right",
    ):
        validate(spec)

    final["prompt"] += " and ${nodes.right.outputs.value}"
    assert validate(spec)["return"]["node"] == "final"

    right["needs"] = ["left"]
    right["when"] = {"node": "left", "field": "value", "exists": True}
    final["prompt"] = "Synthesize ${nodes.left.outputs.value}"
    assert validate(spec)["return"]["node"] == "final"


def test_map_synthesis_consumes_the_item_and_every_other_direct_parent():
    source = task("source")
    source["outputs"] = ["items"]
    context = task("context")
    mapped = {
        "id": "fanout",
        "kind": "map",
        "needs": ["source", "context"],
        "items": {"node": "source", "field": "items"},
        "max_items": 2,
        "failure_policy": "fail_fast",
        "task": {
            **agent_template(profile="codexterra", mode="synthesize", outputs=["result"]),
            "prompt": "Synthesize nothing",
        },
    }
    spec = valid_spec([source, context, mapped])

    with pytest.raises(ValueError, match=r"stage 0 must reference \$\{item\}"):
        validate(spec)
    mapped["task"]["prompt"] = (
        "Synthesize ${nodes.source.outputs.items} with ${nodes.context.outputs.value}"
    )
    with pytest.raises(ValueError, match=r"stage 0 must reference \$\{item\}"):
        validate(spec)
    mapped["task"]["prompt"] = "Synthesize ${item}"
    with pytest.raises(ValueError, match="direct parent outputs: context"):
        validate(spec)
    mapped["task"]["prompt"] += " with ${nodes.context.outputs.value}"
    assert validate(spec)["nodes"][-1]["id"] == "fanout"


def test_pipeline_synthesis_consumes_the_previous_stage_output():
    source = task("source")
    source["outputs"] = ["items"]
    first = {
        **agent_template(profile="codexterra", mode="synthesize", outputs=["result"]),
        "prompt": "Synthesize ${item}",
    }
    second = {
        **agent_template(profile="codexterra", mode="synthesize", outputs=["result"]),
        "prompt": "Ignore prior stage",
    }
    pipeline = {
        "id": "pipeline",
        "kind": "pipeline",
        "needs": ["source"],
        "items": {"node": "source", "field": "items"},
        "max_items": 2,
        "failure_policy": "fail_fast",
        "stages": [first, second],
    }

    with pytest.raises(ValueError, match=r"stage 1 must reference \$\{previous\}"):
        validate(valid_spec([source, pipeline]))
    second["prompt"] = "Synthesize ${previous}"
    assert validate(valid_spec([source, pipeline]))["nodes"][-1]["id"] == "pipeline"


def test_loop_synthesis_requires_each_previous_physical_parent():
    loop = loop_node()
    for part in ("check", "fix"):
        loop[part]["profile"] = "codexterra"
        loop[part]["mode"] = "synthesize"
        loop[part]["prompt"] = f"{part} previous=${{previous}}"

    loop["fix"]["prompt"] = "Ignore review"
    with pytest.raises(ValueError, match=r"fix must reference \$\{previous\}"):
        validate(valid_spec([loop]))
    loop["fix"]["prompt"] = "fix previous=${previous}"
    loop["check"]["prompt"] = "Ignore repair"
    with pytest.raises(ValueError, match=r"check must reference \$\{previous\}"):
        validate(valid_spec([loop]))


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


def test_validate_allows_request_and_prompt_above_twenty_thousand_bytes():
    text = "x" * 20_001
    spec = valid_spec()
    spec["request"] = text
    spec["nodes"][0]["prompt"] = text
    assert validate(spec)["request"] == text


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
    for node in spec["nodes"]:
        node["max_retries"] = 0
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


def test_saved_workflow_preserves_credential_looking_structured_defaults(board):
    runtime = runtime_module()
    spec = valid_spec()
    spec["inputs"] = {
        "config": {
            "type": "object",
            "default": {"password": "placeholder"},
        }
    }

    runtime.save_workflow("structured-input", spec, profiles=PROFILES, ceilings=CEILINGS)
    loaded = runtime.load_workflow("structured-input")
    assert loaded["spec"]["inputs"]["config"]["default"] == {
        "password": "placeholder"
    }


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


def test_project_saved_workflow_precedes_personal(board, tmp_path, monkeypatch):
    runtime = runtime_module()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    personal_spec = valid_spec()
    personal_spec["request"] = "personal"
    project_spec = valid_spec()
    project_spec["request"] = "project"

    runtime.save_workflow(
        "daily-check", personal_spec, scope="personal", profiles=PROFILES, ceilings=CEILINGS
    )
    project_saved = runtime.save_workflow(
        "daily-check", project_spec, scope="project", profiles=PROFILES, ceilings=CEILINGS
    )
    project_path = Path(project_saved["path"])
    project_path.parent.chmod(0o755)
    project_path.chmod(0o644)

    assert runtime.load_workflow("daily-check")["spec"]["request"] == "project"
    assert runtime.load_workflow("daily-check", scope="personal")["spec"]["request"] == "personal"
    listed = [item for item in runtime.list_saved_workflows() if item["name"] == "daily-check"]
    assert [item["scope"] for item in listed] == ["project"]


def test_project_saved_workflow_uses_closest_existing_directory(board, tmp_path, monkeypatch):
    runtime = runtime_module()
    project = tmp_path / "project"
    package = project / "packages/widget"
    nested = package / "src"
    nested.mkdir(parents=True)
    (project / ".git").mkdir()

    parent_spec = valid_spec()
    parent_spec["request"] = "parent"
    monkeypatch.chdir(project)
    parent = runtime.save_workflow(
        "daily-check", parent_spec, scope="project", profiles=PROFILES, ceilings=CEILINGS
    )

    child_spec = valid_spec()
    child_spec["request"] = "child"
    (package / ".hermes/ultracode-workflows").mkdir(parents=True)
    monkeypatch.chdir(nested)
    child = runtime.save_workflow(
        "daily-check", child_spec, scope="project", profiles=PROFILES, ceilings=CEILINGS
    )

    assert Path(parent["path"]).parent == project / ".hermes/ultracode-workflows"
    assert Path(child["path"]).parent == package / ".hermes/ultracode-workflows"
    assert runtime.load_workflow("daily-check")["spec"]["request"] == "child"
    Path(child["path"]).unlink()
    assert runtime.load_workflow("daily-check")["spec"]["request"] == "parent"


def test_project_saved_workflow_rejects_intermediate_symlink(tmp_path, monkeypatch):
    runtime = runtime_module()
    project = tmp_path / "project"
    package = project / "package"
    outside = tmp_path / "outside"
    package.mkdir(parents=True)
    (project / ".git").mkdir()
    (outside / "ultracode-workflows").mkdir(parents=True)
    (package / ".hermes").symlink_to(outside, target_is_directory=True)
    monkeypatch.chdir(package)

    with pytest.raises(runtime.WorkflowError, match="symlink|unsafe"):
        runtime.save_workflow(
            "escaped", valid_spec(), scope="project", profiles=PROFILES, ceilings=CEILINGS
        )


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


def test_workflow_accepts_arbitrary_json_arguments(board):
    spec = valid_spec()
    spec["request"] = "Analyze ${args}"
    spec["nodes"][0]["prompt"] = "Execute ${request}"
    arguments = ["AAPL", "MSFT"]
    runtime = runtime_module()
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

    packet = json.loads(physical_rows(board, started["workflow_id"])[0]["body"])
    assert packet["prompt"] == 'Execute Analyze ["AAPL","MSFT"]'


def test_workflow_preserves_explicit_null_argument():
    spec = valid_spec()
    spec["request"] = "Analyze ${args}"
    runtime = runtime_module()
    validated = runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)

    assert runtime._bind_arguments(validated, None)["request"] == "Analyze null"


def test_typed_workflow_arguments_allow_extra_json_fields():
    spec = valid_spec()
    spec["inputs"] = {"symbol": {"type": "string", "required": True}}
    spec["request"] = "Analyze ${args.symbol}"
    runtime = runtime_module()
    validated = runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)

    bound = runtime._bind_arguments(
        validated,
        {"symbol": "MSFT", "configuration": {"cookie": "placeholder"}},
    )

    assert bound["request"] == "Analyze MSFT"


def test_secret_looking_argument_keys_with_nonsecret_values_are_valid_json():
    spec = valid_spec()
    spec["request"] = "Configure ${args}"
    runtime = runtime_module()
    validated = runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)

    bound = runtime._bind_arguments(
        validated,
        {"password": "placeholder", "authorization": "none"},
    )

    assert bound["request"] == (
        'Configure {"authorization":"none","password":"placeholder"}'
    )


def test_agent_execution_preserves_credential_looking_argument_values(board):
    credential = "Bearer abcdefghijklmnop"
    spec = valid_spec()
    spec["inputs"] = {"auth": {"type": "string", "required": True}}
    spec["request"] = "Use ${args.auth}"
    spec["nodes"][0]["prompt"] = "${request}"
    runtime = runtime_module()
    preview = runtime.preview_workflow(
        spec,
        arguments={"auth": credential},
        profiles=PROFILES,
        ceilings=CEILINGS,
    )

    started = runtime.start_workflow(
        spec,
        arguments={"auth": credential},
        approval_token=preview["approval_token"],
        board=board,
        profiles=PROFILES,
        ceilings=CEILINGS,
    )

    packet = json.loads(physical_rows(board, started["workflow_id"])[0]["body"])
    assert packet["request"] == f"Use {credential}"
    assert packet["prompt"] == f"Use {credential}"


def test_untyped_object_arguments_allow_property_access_and_unused_fields():
    spec = valid_spec()
    spec["request"] = "Analyze ${args.symbol}"
    spec["nodes"][0]["prompt"] = "${request}"
    runtime = runtime_module()

    bound = runtime._bind_arguments(
        runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS),
        {"symbol": "MSFT", "unused": True},
    )

    assert bound["request"] == "Analyze MSFT"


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


def test_durable_payloads_redact_recognizable_credentials_without_rejecting_json_keys():
    runtime = runtime_module()
    encoded = json.loads(
        runtime.canonical_json(
            {"password": "placeholder", "token": "Bearer aaaaaaaaaaaaaaaa", "safe": "ok"}
        )
    )
    assert encoded == {"password": "[REDACTED]", "token": "[REDACTED]", "safe": "ok"}

    spec = valid_spec()
    spec["nodes"][0]["prompt"] = "use Bearer aaaaaaaaaaaaaaaaa"
    assert runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)


def test_execution_envelope_enforces_tools_but_reports_context_and_tokens(board, monkeypatch):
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
    hook_task_id = "turn-scoped-random-id"
    assert runtime.pre_tool_call(tool_name="read_file", args={}, task_id=hook_task_id, board=board) is None
    marker = runtime._attempt_lifecycle_marker(
        row["id"], claimed.current_run_id, claimed.claim_lock
    )
    assert os.environ[runtime.LIFECYCLE_MARKER_ENV] == marker
    from agent.delegation_context import scrub_kanban_env

    scrubbed = scrub_kanban_env(os.environ)
    assert "HERMES_KANBAN_TASK" not in scrubbed
    assert scrubbed[runtime.LIFECYCLE_MARKER_ENV] == marker
    denied = runtime.pre_tool_call(tool_name="terminal", args={}, task_id=hook_task_id, board=board)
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
    assert runtime.pre_tool_call(
        tool_name="read_file", args={}, task_id=hook_task_id, board=board
    ) is None
    context = runtime.leaf_context(task_id=hook_task_id, board=board)["context"]
    assert "tokens=1050/1000 (advisory)" in context and "nested agents" in context
    advisory = runtime.enforce_token_budget(task_id=hook_task_id, board=board)
    assert advisory == {
        "managed": True,
        "advisory": True,
        "observed_tokens": 1_050,
        "max_tokens": 1_000,
    }
    assert runtime.status_workflow(workflow_id, board=board)["status"] == "RUNNING"


def test_estimated_context_and_tokens_are_materialization_advisories(board):
    node = task("large-input")
    node.update(prompt="large input", max_context_chars=1, max_tokens=1)
    workflow_id = create(valid_spec([node]), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    packet = json.loads(row["body"])
    assert {item["kind"] for item in packet["execution"]["advisories"]} == {
        "context_size",
        "token_estimate",
    }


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
        events = runtime._list_uc_events(conn, workflow_id)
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


def test_usage_hooks_prefer_dispatcher_task_env_over_turn_task_id(board, monkeypatch):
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
        state.execute("INSERT INTO sessions VALUES ('oneshot-session', 20, 2)")
        state.commit()
    finally:
        state.close()
    runtime = runtime_module()

    session_usage = runtime.record_session_usage(
        session_id="oneshot-session",
        task_id="turn-scoped-random-id",
        board=board,
    )
    api_usage = runtime.record_api_usage(
        task_id="turn-scoped-random-id",
        usage={"input_tokens": 10, "output_tokens": 3},
        api_request_id="oneshot-request",
        board=board,
    )

    assert session_usage == {"managed": True, "total_tokens": 22}
    assert api_usage == {"managed": True, "total_tokens": 13}
    usage = runtime.status_workflow(workflow_id, board=board)["usage"]
    assert usage["total_tokens"] == usage["observed_tokens"] == 35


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
    assert health["workflow_event_cursor"] == str(events[-1]["id"])
    assert all(health["capabilities"].values())


def test_lifecycle_hook_is_reentrant_inside_controller_lock(board):
    runtime = runtime_module()
    workflow_id = create(valid_spec(), board)["workflow_id"]
    task_id = physical_rows(board, workflow_id)[0]["id"]
    with runtime.workflow_lock(workflow_id, board=board):
        observed = runtime.lifecycle_observe(
            event_name="kanban_task_completed", task_id=task_id, board=board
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
        "HERMES_GPT56_AUTH_SOURCE",
        "HERMES_GPT56_RUN_ROOT",
        "HERMES_KANBAN_ATTEMPT_MARKER",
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
        assert root is not None
        assert root.status == "blocked"
        assert root.assignee is None
        assert json.loads(root.body) == original
        events = runtime_module()._list_uc_events(conn, root.id)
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

    reduce = task("reduce", needs=["a", "b"], profile="codexterra", mode="synthesize")
    reduce["prompt"] = "Reduce ${nodes.a.outputs.value} and ${nodes.b.outputs.value}"
    spec = valid_spec([task("a"), task("b"), reduce])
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
    for node in spec["nodes"]:
        node["max_retries"] = 0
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
    secret = "Bearer " + "y" * 20
    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"])
        assert kb.complete_task(
            conn,
            row["id"],
            summary=secret,
            metadata={
                "ultracode_submission": {
                    "verdict": secret,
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
    conn = kb.connect(board=board)
    try:
        persisted = conn.execute(
            "SELECT summary, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        edited_event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='edited' ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
    finally:
        conn.close()
    metadata = json.loads(persisted["metadata"])["ultracode"]
    assert persisted["summary"] == "[REDACTED]"
    assert json.loads(edited_event["payload"])["summary"] == "[REDACTED]"
    assert metadata["verdict"] == "[REDACTED]"
    assert metadata["output_digest"] == runtime_module().digest(
        {
            "verdict": "[REDACTED]",
            "outputs": {"value": "adopted"},
            "artifact_digests": {},
        }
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


def test_completion_redacts_summary_and_verdict_before_digest_and_persistence(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    runtime = runtime_module()
    secret = "Bearer " + "z" * 20
    outputs = {"value": "ok", "verdict": "pass", "candidate_revision": "r1"}
    runtime.complete_current_node(
        {"verdict": secret, "summary": secret, "outputs": outputs, "artifacts": []},
        task_id=row["id"],
        expected_run_id=claimed.current_run_id,
        board=board,
    )
    conn = kb.connect(board=board)
    try:
        persisted = conn.execute(
            "SELECT summary, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
    finally:
        conn.close()
    metadata = json.loads(persisted["metadata"])["ultracode"]
    assert persisted["summary"] == "[REDACTED]"
    assert metadata["verdict"] == "[REDACTED]"
    assert metadata["output_digest"] == runtime.digest(
        {"verdict": "[REDACTED]", "outputs": outputs, "artifact_digests": {}}
    )
    assert secret not in persisted["metadata"]


def test_completion_summary_is_inside_the_durable_envelope_bound(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    runtime = runtime_module()
    with pytest.raises(runtime.WorkflowError, match="completion envelope exceed 65536 bytes"):
        runtime.complete_current_node(
            {
                "verdict": "pass",
                "summary": "s" * 100_000,
                "outputs": {"value": "ok", "verdict": "pass", "candidate_revision": "r1"},
                "artifacts": [],
            },
            task_id=row["id"],
            expected_run_id=claimed.current_run_id,
            board=board,
        )
    assert physical_rows(board, workflow_id)[0]["status"] == "running"


def test_block_reason_is_bounded_and_redacted_before_persistence(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    runtime = runtime_module()
    with pytest.raises(runtime.WorkflowError, match="block reason exceed 65536 bytes"):
        runtime.block_current_node(
            {"reason": "r" * 1_000_000, "kind": "capability"},
            task_id=row["id"],
            expected_run_id=claimed.current_run_id,
            board=board,
        )
    assert physical_rows(board, workflow_id)[0]["status"] == "running"

    result = runtime.block_current_node(
        {"reason": "Bearer " + "x" * 20, "kind": "capability"},
        task_id=row["id"],
        expected_run_id=claimed.current_run_id,
        board=board,
    )
    assert result["status"] == "BLOCKED"
    conn = kb.connect(board=board)
    try:
        physical_events = kb.list_events(conn, row["id"])
        root_events = runtime._list_uc_events(conn, workflow_id)
    finally:
        conn.close()
    physical_payload = next(event for event in physical_events if event.kind == "blocked").payload
    root_payload = next(event for event in root_events if event.kind == "uc_node_blocked").payload
    assert isinstance(physical_payload, dict)
    assert isinstance(root_payload, dict)
    assert physical_payload["reason"] == "[REDACTED]"
    assert root_payload["reason"] == "[REDACTED]"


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


def test_completion_rejects_oversized_or_deep_outputs(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    runtime = runtime_module()
    packet = json.loads(row["body"])

    with pytest.raises(runtime.WorkflowError, match="nesting exceeds"):
        deep = "leaf"
        for _ in range(25):
            deep = [deep]
        runtime._completion_metadata(
            packet,
            task_id=row["id"],
            verdict="pass",
            outputs={"value": deep, "verdict": "pass", "candidate_revision": "r1"},
            artifacts=[],
        )

    with pytest.raises(runtime.WorkflowError, match="exceed 65536 bytes"):
        runtime._completion_metadata(
            packet,
            task_id=row["id"],
            verdict="pass",
            outputs={"value": "x" * 70_000, "verdict": "pass", "candidate_revision": "r1"},
            artifacts=[],
        )

    with pytest.raises(runtime.WorkflowError, match="completion envelope exceed 65536 bytes"):
        runtime._completion_metadata(
            packet,
            task_id=row["id"],
            verdict="x" * 1_000_000,
            outputs={"value": "ok", "verdict": "pass", "candidate_revision": "r1"},
            artifacts=[],
        )
    with pytest.raises(runtime.WorkflowError, match="completion envelope exceed 65536 bytes"):
        runtime._completion_metadata(
            packet,
            task_id=row["id"],
            verdict="v" * 30_000,
            outputs={"value": "x" * 40_000, "verdict": "pass", "candidate_revision": "r1"},
            artifacts=[],
        )

    expanding_outputs = {
        "value": {f"password_{index}": "" for index in range(2_297)},
        "verdict": "pass",
        "candidate_revision": "r1",
    }
    assert len(runtime._exact_json(expanding_outputs).encode()) <= runtime.MAX_COMPLETION_OUTPUT_BYTES
    assert len(runtime._exact_json(runtime._redact(expanding_outputs)).encode()) > runtime.MAX_COMPLETION_OUTPUT_BYTES
    with pytest.raises(runtime.WorkflowError, match="exceed 65536 bytes"):
        runtime._completion_metadata(
            packet,
            task_id=row["id"],
            verdict="pass",
            outputs=expanding_outputs,
            artifacts=[],
        )

    accepted = runtime._completion_metadata(
        packet,
        task_id=row["id"],
        verdict="pass",
        outputs={"value": [None] * 9_996, "verdict": "pass", "candidate_revision": "r1"},
        artifacts=[],
    )
    assert len(accepted["ultracode"]["outputs"]["value"]) == 9_996
    assert len(runtime._exact_json(accepted).encode()) <= runtime.MAX_COMPLETION_OUTPUT_BYTES
    with pytest.raises(runtime.WorkflowError, match="more than 10000 values"):
        runtime._completion_metadata(
            packet,
            task_id=row["id"],
            verdict="pass",
            outputs={"value": [None] * 9_997, "verdict": "pass", "candidate_revision": "r1"},
            artifacts=[],
        )
    assert physical_rows(board, workflow_id)[0]["status"] == "ready"


def test_unused_supplied_workflow_arguments_are_allowed():
    runtime = runtime_module()
    spec = valid_spec()
    spec["inputs"] = {"blob": {"type": "string", "required": False}}
    validated = runtime.validate_spec(spec, profiles=PROFILES, ceilings=CEILINGS)

    assert runtime._bind_arguments(validated, {"blob": "unused"})["request"] == spec["request"]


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


def test_synthesis_loop_resolves_each_previous_physical_parent(board, tmp_path):
    candidate = tmp_path / "candidate.txt"
    candidate.write_text("r0")
    loop = loop_node()
    for part in ("check", "fix"):
        loop[part]["profile"] = "codexterra"
        loop[part]["mode"] = "synthesize"
        loop[part]["prompt"] = f"{part} previous=${{previous}}"

    workflow_id = create(valid_spec([loop]), board)["workflow_id"]
    check0 = physical_rows(board, workflow_id)[-1]
    assert json.loads(check0["body"])["prompt"] == "check previous=null"
    check_outputs = _loop_outputs(candidate, "r0", verdict="fail")
    finish(board, check0, check_outputs, verdict="fail", artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)

    fix0 = physical_rows(board, workflow_id)[-1]
    assert json.loads(fix0["body"])["prompt"] == "fix previous=" + json.dumps(
        check_outputs, sort_keys=True, separators=(",", ":")
    )
    candidate.write_text("r1")
    fix_outputs = _loop_outputs(candidate, "r1")
    finish(board, fix0, fix_outputs, artifacts=[candidate])
    runtime_module().reconcile(workflow_id, board=board)

    check1 = physical_rows(board, workflow_id)[-1]
    assert json.loads(check1["body"])["prompt"] == "check previous=" + json.dumps(
        fix_outputs, sort_keys=True, separators=(",", ":")
    )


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


def test_single_iteration_loop_does_not_exceed_physical_budget(board):
    loop = loop_node()
    loop["max_iterations"] = 1
    spec = valid_spec([loop])
    spec["budget"].update(max_physical_nodes=1, max_active=1)
    runtime = runtime_module()
    before = runtime.list_workflows(board=board)

    with pytest.raises(runtime.WorkflowError, match="worst-case graph size"):
        runtime.create_workflow(spec, profiles=PROFILES, ceilings=CEILINGS, board=board)

    assert runtime.list_workflows(board=board) == before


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


def rewrite_dynamic_event_as_v23(board, workflow_id, node_id):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    conn = kb.connect(board=board)
    try:
        event = next(
            event
            for event in reversed(runtime._list_uc_events(conn, workflow_id))
            if event.kind == "uc_dynamic_done"
        )
        payload = runtime._event_payload(event)
        assert payload["logical_node"] == node_id
        payload.pop("verdict", None)
        payload["outputs"].pop("verdict", None)
        payload["output_digest"] = runtime.digest(payload["outputs"])
        with kb.write_txn(conn):
            conn.execute(
                f"UPDATE {runtime.UC_EVENT_TABLE} SET payload=? WHERE id=?",
                (
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                    event.id - runtime.UC_EVENT_ID_BASE,
                ),
            )
        return payload
    finally:
        conn.close()


def test_map_expands_runtime_list_and_aggregates_outputs(board):
    source, mapped = dynamic_source_and_map()
    spec = valid_spec([source, mapped])
    spec["return"] = {"node": "fanout", "field": "results"}
    workflow_id = create(spec, board)["workflow_id"]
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
        "results": [{"result": "A"}, {"result": "B"}],
        "verdict": "pass",
    }
    assert result["terminal_result"]["return_value"] == [
        {"result": "A"}, {"result": "B"}
    ]


@pytest.mark.parametrize("kind", ["map", "pipeline"])
def test_dynamic_terminal_preserves_a_non_pass_child_verdict(board, kind):
    source, dynamic = dynamic_source_and_map(max_items=1)
    if kind == "pipeline":
        dynamic["kind"] = kind
        template = dynamic.pop("task")
        template["outputs"] = ["result", "verdict"]
        dynamic["stages"] = [template]
    else:
        dynamic["task"]["outputs"] = ["result", "verdict"]
    spec = valid_spec([source, dynamic])
    spec["return"] = {"node": "fanout", "field": "results"}
    workflow_id = create(spec, board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["alpha"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    finish(
        board,
        physical_rows(board, workflow_id)[1],
        {"result": "review failed", "verdict": "changes_required"},
        verdict="changes_required",
    )

    result = runtime.reconcile(workflow_id, board=board)
    assert result["terminal_result"]["verdict"] == "changes_required"
    assert result["results"]["fanout"]["verdict"] == "changes_required"
    assert result["results"]["fanout"]["outputs"]["verdict"] == "changes_required"


def test_v23_dynamic_event_reconstructs_a_failure_verdict(board):
    source, mapped = dynamic_source_and_map(failure_policy="continue")
    spec = valid_spec([source, mapped])
    spec["return"] = {"node": "fanout", "field": "results"}
    workflow_id = create(spec, board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["bad", "good"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    dynamic_rows = physical_rows(board, workflow_id)[1:]

    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        kb.block_task(conn, dynamic_rows[0]["id"], reason="item failed", kind="capability")
    finally:
        conn.close()
    finish(board, dynamic_rows[1], {"result": "B"})
    runtime.reconcile(workflow_id, board=board)
    rewrite_dynamic_event_as_v23(board, workflow_id, "fanout")

    result = runtime.status_workflow(workflow_id, board=board)
    assert result["results"]["fanout"]["verdict"] == "changes_required"
    assert result["terminal_result"]["verdict"] == "changes_required"


def test_v23_dynamic_event_allows_a_successful_error_named_output(board):
    source, mapped = dynamic_source_and_map()
    mapped["task"]["outputs"] = ["error"]
    spec = valid_spec([source, mapped])
    spec["return"] = {"node": "fanout", "field": "results"}
    workflow_id = create(spec, board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["good"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    finish(board, physical_rows(board, workflow_id)[1], {"error": "none"})
    runtime.reconcile(workflow_id, board=board)
    rewrite_dynamic_event_as_v23(board, workflow_id, "fanout")

    result = runtime.status_workflow(workflow_id, board=board)
    assert result["results"]["fanout"]["verdict"] == "pass"
    assert result["terminal_result"]["verdict"] == "pass"


def test_map_aggregate_stops_before_persisting_oversized_dynamic_output(board):
    source, mapped = dynamic_source_and_map(max_items=5)
    spec = valid_spec([source, mapped])
    spec["budget"]["max_active"] = 5
    workflow_id = create(spec, board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": list(range(5))})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)
    assert len(rows) == 6
    for row in rows[1:]:
        finish(board, row, {"result": "x" * 60_000})

    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == "SAFETY_CAP"
    assert "dynamic aggregate outputs exceed 262144 bytes" in result["terminal"]["reason"]


@pytest.mark.parametrize(
    ("sizes", "expected_status"),
    [((4_996, 4_997), "DONE"), ((4_997, 4_997), "SAFETY_CAP")],
)
def test_map_aggregate_enforces_the_10000_value_boundary(board, sizes, expected_status):
    source, mapped = dynamic_source_and_map(max_items=2)
    mapped["task"]["outputs"] = ["chunk"]
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": [0, 1]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    rows = physical_rows(board, workflow_id)[1:]
    finish(board, rows[0], {"chunk": [None] * sizes[0]})
    finish(board, rows[1], {"chunk": [None] * sizes[1]})

    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == expected_status
    if expected_status == "SAFETY_CAP":
        assert "more than 10000 values" in result["terminal"]["reason"]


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


def test_dynamic_to_loop_edge_binds_all_physical_parents_and_aggregate(board):
    source, mapped = dynamic_source_and_map(max_items=2)
    loop = loop_node()
    loop["needs"] = ["fanout"]
    loop["check"]["prompt"] = "Check ${nodes.fanout.outputs.results}"
    workflow_id = create(valid_spec([source, mapped, loop]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["alpha", "beta"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    fanout_rows = physical_rows(board, workflow_id)[1:]
    finish(board, fanout_rows[0], {"result": "A"})
    finish(board, fanout_rows[1], {"result": "B"})
    result = runtime.reconcile(workflow_id, board=board)
    loop_row = physical_rows(board, workflow_id)[-1]
    packet = json.loads(loop_row["body"])

    assert packet["ultracode"]["physical_node"] == "quality.check.0"
    assert packet["parents"] == [row["id"] for row in fanout_rows]
    assert packet["dynamic_parent_outputs"] == [
        {
            "logical_node": "fanout",
            "output_digest": result["results"]["fanout"]["output_digest"],
        }
    ]


def test_continue_dynamic_to_loop_fences_archived_failure_identity(board):
    source, mapped = dynamic_source_and_map(failure_policy="continue")
    loop = loop_node()
    loop["needs"] = ["fanout"]
    loop["check"]["prompt"] = "Check ${nodes.fanout.outputs.results}"
    workflow_id = create(valid_spec([source, mapped, loop]), board)["workflow_id"]
    source_row = physical_rows(board, workflow_id)[0]
    finish(board, source_row, {"items": ["bad", "good"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    dynamic_rows = physical_rows(board, workflow_id)[1:]

    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        kb.block_task(conn, dynamic_rows[0]["id"], reason="item failed", kind="capability")
    finally:
        conn.close()
    finish(board, dynamic_rows[1], {"result": "B"})
    result = runtime.reconcile(workflow_id, board=board)

    loop_row = next(
        row
        for row in physical_rows(board, workflow_id)
        if json.loads(row["body"])["ultracode"]["logical_node"] == "quality"
    )
    packet = json.loads(loop_row["body"])
    assert packet["parents"] == [dynamic_rows[1]["id"]]
    assert packet["dynamic_parent_outputs"] == [
        {
            "logical_node": "fanout",
            "output_digest": result["results"]["fanout"]["output_digest"],
            "failed_task_ids": [dynamic_rows[0]["id"]],
        }
    ]
    finish(
        board,
        loop_row,
        {"verdict": "pass", "candidate_revision": "r1", "candidate_path": "candidate"},
    )
    completed = runtime.reconcile(workflow_id, board=board)
    assert completed["status"] == "DONE", json.dumps(completed, sort_keys=True)


def test_v23_dynamic_parent_packet_accepts_its_exact_legacy_binding(board):
    source, mapped = dynamic_source_and_map(failure_policy="continue")
    loop = loop_node()
    loop["needs"] = ["fanout"]
    loop["check"]["prompt"] = "Check ${nodes.fanout.outputs.results}"
    workflow_id = create(valid_spec([source, mapped, loop]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["bad", "good"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    dynamic_rows = physical_rows(board, workflow_id)[1:]

    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        kb.block_task(conn, dynamic_rows[0]["id"], reason="item failed", kind="capability")
    finally:
        conn.close()
    finish(board, dynamic_rows[1], {"result": "B"})
    runtime.reconcile(workflow_id, board=board)
    legacy_dynamic = rewrite_dynamic_event_as_v23(board, workflow_id, "fanout")
    loop_row = next(
        row
        for row in physical_rows(board, workflow_id)
        if json.loads(row["body"])["ultracode"]["logical_node"] == "quality"
    )
    packet = json.loads(loop_row["body"])
    evidence = packet["dynamic_parent_outputs"][0]
    evidence.pop("failed_task_ids")
    evidence["output_digest"] = legacy_dynamic["output_digest"]
    success_row = next(
        row for row in physical_rows(board, workflow_id) if row["id"] == dynamic_rows[1]["id"]
    )
    success = runtime._metadata(success_row)["ultracode"]
    packet["ultracode"]["input_digest"] = runtime.digest(
        {
            "spec_digest": packet["ultracode"]["spec_digest"],
            "logical_node": packet["ultracode"]["logical_node"],
            "physical_node": packet["ultracode"]["physical_node"],
            "iteration": packet["ultracode"]["iteration"],
            "prompt": packet["prompt"],
            "parent_outputs": [
                {
                    "task_id": success_row["id"],
                    "output_digest": success["output_digest"],
                    "candidate_revision": success.get("candidate_revision"),
                },
                evidence,
            ],
        }
    )
    conn = kb.connect(board=board)
    try:
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET body=? WHERE id=?",
                (json.dumps(packet, sort_keys=True, separators=(",", ":")), loop_row["id"]),
            )
    finally:
        conn.close()
    loop_row = next(row for row in physical_rows(board, workflow_id) if row["id"] == loop_row["id"])
    finish(
        board,
        loop_row,
        {"verdict": "pass", "candidate_revision": "r1", "candidate_path": "candidate"},
    )
    completed = runtime.reconcile(workflow_id, board=board)
    assert completed["status"] == "DONE", json.dumps(completed, sort_keys=True)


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
        "results": [{"error": "item failed"}, {"result": "B"}],
        "verdict": "changes_required",
    }


def test_continue_failure_repairs_event_after_archive_interruption(board, monkeypatch):
    source, mapped = dynamic_source_and_map(failure_policy="continue")
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["bad"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    child = physical_rows(board, workflow_id)[1]

    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        kb.block_task(conn, child["id"], reason="item failed", kind="capability")
    finally:
        conn.close()
    real_append_event = runtime._append_uc_event

    def interrupted_append(conn, task_id, kind, payload, **kwargs):
        if kind == "uc_dynamic_item_failed":
            raise RuntimeError("interrupted failure evidence")
        return real_append_event(conn, task_id, kind, payload, **kwargs)

    monkeypatch.setattr(runtime, "_append_uc_event", interrupted_append)
    with pytest.raises(RuntimeError, match="interrupted failure evidence"):
        runtime.reconcile(workflow_id, board=board)
    conn = kb.connect(board=board)
    try:
        child_task = kb.get_task(conn, child["id"])
        assert child_task is not None
        assert child_task.status == "archived"
        assert not any(
            event.kind == "uc_dynamic_item_failed"
            for event in runtime._list_uc_events(conn, workflow_id)
        )
    finally:
        conn.close()

    monkeypatch.setattr(runtime, "_append_uc_event", real_append_event)
    completed = runtime.reconcile(workflow_id, board=board)
    assert completed["status"] == "DONE"
    conn = kb.connect(board=board)
    try:
        child_task = kb.get_task(conn, child["id"])
        assert child_task is not None
        assert child_task.status == "archived"
    finally:
        conn.close()


def test_continue_failure_repairs_an_archived_row_without_evidence(board):
    source, mapped = dynamic_source_and_map(failure_policy="continue")
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["bad"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    child = physical_rows(board, workflow_id)[1]

    from hermes_cli import kanban_db as kb

    conn = kb.connect(board=board)
    try:
        kb.block_task(conn, child["id"], reason="item failed", kind="capability")
        assert kb.archive_task(conn, child["id"])
    finally:
        conn.close()
    completed = runtime.reconcile(workflow_id, board=board)
    assert completed["status"] == "DONE"
    assert completed["results"]["fanout"]["outputs"] == {
        "results": [{"error": "item failed"}],
        "verdict": "changes_required",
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
        "results": [{"verdict": "pass"}, {"verdict": "pass"}],
        "verdict": "pass",
    }


def test_pipeline_aggregate_preserves_an_earlier_stage_non_pass_verdict(board):
    source = task("source")
    source["outputs"] = ["items"]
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
                "prompt": "Draft ${item}",
            },
            {
                **agent_template(
                    profile="codexsolreviewer", mode="review", outputs=["result", "verdict"]
                ),
                "prompt": "Review ${previous}",
            },
        ],
    }
    workflow_id = create(valid_spec([source, pipeline]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["finding"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    stage0 = physical_rows(board, workflow_id)[1]
    finish(board, stage0, {"draft": "candidate"}, verdict="changes_required")
    runtime.reconcile(workflow_id, board=board)
    stage1 = physical_rows(board, workflow_id)[2]
    finish(board, stage1, {"result": "reviewed", "verdict": "pass"})

    result = runtime.reconcile(workflow_id, board=board)
    assert result["results"]["flow"]["outputs"]["verdict"] == "changes_required"
    assert result["terminal_result"]["verdict"] == "changes_required"


def test_continue_pipeline_failure_preserves_an_earlier_stage_verdict(board):
    source = task("source")
    source["outputs"] = ["items"]
    pipeline = {
        "id": "flow",
        "kind": "pipeline",
        "needs": ["source"],
        "items": {"node": "source", "field": "items"},
        "max_items": 1,
        "failure_policy": "continue",
        "stages": [
            {
                **agent_template(profile="codexluna", mode="read", outputs=["draft"]),
                "prompt": "Draft ${item}",
            },
            {
                **agent_template(profile="codexsolreviewer", mode="review", outputs=["verdict"]),
                "prompt": "Review ${previous}",
            },
        ],
    }
    workflow_id = create(valid_spec([source, pipeline]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["finding"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    finish(board, physical_rows(board, workflow_id)[1], {"draft": "candidate"}, verdict="blocked")
    runtime.reconcile(workflow_id, board=board)
    stage1 = physical_rows(board, workflow_id)[2]
    claimed = claim(board, stage1)
    result = runtime.block_current_node(
        {"reason": "review unavailable", "kind": "capability"},
        task_id=stage1["id"],
        expected_run_id=claimed.current_run_id,
        board=board,
    )
    assert result["status"] == "DONE"
    assert result["results"]["flow"]["outputs"]["verdict"] == "blocked"
    assert result["terminal_result"]["verdict"] == "blocked"


def test_watcher_does_not_terminalize_an_unreconciled_continue_block(board, monkeypatch):
    source, mapped = dynamic_source_and_map(failure_policy="continue")
    workflow_id = create(valid_spec([source, mapped]), board)["workflow_id"]
    finish(board, physical_rows(board, workflow_id)[0], {"items": ["probe"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    child = physical_rows(board, workflow_id)[1]
    claimed = claim(board, child)
    entered = threading.Event()
    release = threading.Event()
    watcher_observed_gap = threading.Event()
    gap_status = []
    real_reconcile = runtime.reconcile
    real_status = runtime.status_workflow

    def delayed_reconcile(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real_reconcile(*args, **kwargs)

    def observed_status(*args, **kwargs):
        result = real_status(*args, **kwargs)
        if entered.is_set() and not release.is_set():
            gap_status.append(result)
            watcher_observed_gap.set()
        return result

    monkeypatch.setattr(runtime, "reconcile", delayed_reconcile)
    monkeypatch.setattr(runtime, "status_workflow", observed_status)
    with ThreadPoolExecutor(max_workers=2) as pool:
        watcher = pool.submit(
            runtime.wait_for_workflow,
            workflow_id,
            board=board,
            interval_seconds=0.01,
            timeout_seconds=2,
        )
        blocker = pool.submit(
            runtime.block_current_node,
            {"reason": "continued failure", "kind": "capability"},
            task_id=child["id"],
            expected_run_id=claimed.current_run_id,
            board=board,
        )
        assert entered.wait(5)
        try:
            assert watcher_observed_gap.wait(5)
            assert gap_status[-1]["status"] == "RUNNING"
            assert gap_status[-1]["reconcile_needed"] is True
            assert not watcher.done()
        finally:
            release.set()
        assert blocker.result(timeout=5)["status"] == "DONE"
        assert watcher.result(timeout=5)["status"] == "DONE"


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


def test_attempt_inventory_preserves_same_user_access_denied_as_unknown(monkeypatch):
    runtime = runtime_module()

    class DeniedProcess:
        pid = 43210

        def environ(self):
            raise runtime.psutil.AccessDenied(self.pid)

        def create_time(self):
            return 101.0

        def uids(self):
            return type("Uids", (), {"real": runtime.os.getuid()})()

    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: [DeniedProcess()])

    matches, unknown = runtime._attempt_processes(
        "t_attempt", 7, "claim", not_before=100.0
    )

    assert matches == []
    assert unknown == {DeniedProcess.pid}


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


def test_resume_reuses_only_contiguous_completed_prefix(board):
    spec = valid_spec([task("a"), task("b"), task("c")])
    workflow_id = create(spec, board)["workflow_id"]
    original = physical_rows(board, workflow_id)
    finish(
        board,
        original[0],
        {"value": "a", "verdict": "pass", "candidate_revision": "r1"},
    )
    finish(
        board,
        original[2],
        {"value": "c", "verdict": "pass", "candidate_revision": "r1"},
    )
    runtime = runtime_module()

    stopped = runtime.control_workflow(workflow_id, "stop", board=board)
    assert stopped["status"] == "STOPPED"
    resumed = runtime.control_workflow(workflow_id, "resume", board=board)

    active = [row for row in physical_rows(board, workflow_id) if row["status"] != "archived"]
    assert resumed["status"] == "RUNNING"
    assert [json.loads(row["body"])["ultracode"]["logical_node"] for row in active] == [
        "a",
        "b",
        "c",
    ]
    assert active[0]["id"] == original[0]["id"]
    assert active[1]["id"] != original[1]["id"]
    assert active[2]["id"] != original[2]["id"]
    assert "c" not in resumed["results"]


def test_resume_invalidates_dynamic_results_after_the_frontier(board):
    source, mapped = dynamic_source_and_map(max_items=1)
    spec = valid_spec([task("a"), source, mapped])
    workflow_id = create(spec, board)["workflow_id"]
    original = physical_rows(board, workflow_id)
    source_row = next(
        row
        for row in original
        if json.loads(row["body"])["ultracode"]["logical_node"] == "source"
    )
    finish(board, source_row, {"items": ["one"]})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    mapped_row = physical_rows(board, workflow_id)[-1]
    finish(board, mapped_row, {"result": "ok"})
    assert runtime.reconcile(workflow_id, board=board)["results"]["fanout"]["outputs"]

    assert runtime.control_workflow(workflow_id, "stop", board=board)["status"] == "STOPPED"
    resumed = runtime.control_workflow(workflow_id, "resume", board=board)

    assert "source" not in resumed["results"]
    assert "fanout" not in resumed["results"]
    active_nodes = [
        json.loads(row["body"])["ultracode"]["logical_node"]
        for row in physical_rows(board, workflow_id)
        if row["status"] != "archived"
    ]
    assert active_nodes == ["a", "source"]


def test_resume_invalidates_zero_card_dynamic_descendants(board):
    source, mapped = dynamic_source_and_map(max_items=1)
    workflow_id = create(valid_spec([task("a"), source, mapped]), board)["workflow_id"]
    source_row = next(
        row
        for row in physical_rows(board, workflow_id)
        if json.loads(row["body"])["ultracode"]["logical_node"] == "source"
    )
    finish(board, source_row, {"items": []})
    runtime = runtime_module()
    assert runtime.reconcile(workflow_id, board=board)["results"]["fanout"]["outputs"]["results"] == []

    assert runtime.control_workflow(workflow_id, "stop", board=board)["status"] == "STOPPED"
    resumed = runtime.control_workflow(workflow_id, "resume", board=board)

    assert "fanout" not in resumed["results"]


def test_resume_invalidation_clears_loop_suffix_journal():
    runtime = runtime_module()
    events = [
        SimpleNamespace(
            kind="uc_loop_no_progress_round",
            payload=json.dumps({"logical_node": "quality", "iteration": 0}),
        ),
        SimpleNamespace(
            kind="uc_resume_invalidated",
            payload=json.dumps({"logical_nodes": ["quality"], "task_ids": ["old"]}),
        ),
    ]

    assert runtime._loop_no_progress_rounds(events, "quality") == []


def test_restart_directly_relaunches_selected_running_agent(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    conn = kb.connect(board=board)
    try:
        kb._set_worker_pid(conn, row["id"], 999_995)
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
        lambda **_kwargs: {"host_local": True, "identity_verified": True, "terminated": True},
    )

    restarted = runtime.control_workflow(
        workflow_id, "restart", task_id=row["id"], board=board
    )

    assert restarted["status"] == "RUNNING"
    next_run = claim(board, physical_rows(board, workflow_id)[0])
    assert next_run.current_run_id != claimed.current_run_id


def test_restart_rejects_before_mutation_when_run_agent_limit_is_spent(board):
    from hermes_cli import kanban_db as kb

    spec = valid_spec()
    spec["nodes"][0]["max_retries"] = 0
    spec["budget"]["max_physical_nodes"] = 1
    spec["budget"]["max_active"] = 1
    workflow_id = create(spec, board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    runtime = runtime_module()

    with pytest.raises(runtime.BudgetExhausted, match="agent launch limit 1"):
        runtime.control_workflow(workflow_id, "restart", task_id=row["id"], board=board)

    conn = kb.connect(board=board)
    try:
        unchanged = kb.get_task(conn, row["id"])
    finally:
        conn.close()
    assert unchanged is not None
    assert unchanged.status == "running"
    assert unchanged.current_run_id == claimed.current_run_id


def test_restart_physical_task_leaves_running_sibling_untouched(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec([task("a"), task("b")]), board)["workflow_id"]
    first, sibling = physical_rows(board, workflow_id)
    conn = kb.connect(board=board)
    try:
        first_run = kb.claim_task(conn, first["id"])
        sibling_run = kb.claim_task(conn, sibling["id"])
        assert first_run is not None and sibling_run is not None
        kb._set_worker_pid(conn, first["id"], 424246)
        kb._set_worker_pid(conn, sibling["id"], 424247)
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
            "terminated": True,
            "survivor_pids": [],
        },
    )

    result = runtime.control_workflow(
        workflow_id, "restart", task_id=first["id"], board=board
    )
    rows = {row["id"]: row for row in physical_rows(board, workflow_id)}
    assert result["status"] == "RUNNING"
    assert rows[first["id"]]["status"] == "ready"
    assert rows[sibling["id"]]["status"] == "running"
    conn = kb.connect(board=board)
    try:
        sibling_task = kb.get_task(conn, sibling["id"])
        first_task = kb.get_task(conn, first["id"])
    finally:
        conn.close()
    assert sibling_task is not None and first_task is not None
    assert sibling_task.current_run_id == sibling_run.current_run_id
    assert first_task.current_run_id is None


def test_restart_pending_retries_after_pid_handoff(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claim(board, row)
    runtime = runtime_module()
    pending = runtime.control_workflow(
        workflow_id, "restart", task_id=row["id"], board=board
    )
    assert pending["status"] == "RESTART_PENDING"
    assert pending["reconcile_needed"] is True

    conn = kb.connect(board=board)
    try:
        kb._set_worker_pid(conn, row["id"], 424248)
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
        lambda **_kwargs: {
            "host_local": True,
            "identity_verified": True,
            "terminated": True,
            "survivor_pids": [],
        },
    )

    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == "RUNNING"
    assert physical_rows(board, workflow_id)[0]["status"] == "ready"


def test_physical_restart_replays_after_controller_crash_post_hold(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claim(board, row)
    runtime = runtime_module()
    original = runtime._hold_task

    def crash_after_hold(module, conn, task_id, *, reason, defer_fence=False):
        assert defer_fence is False
        current = module.get_task(conn, task_id)
        assert current is not None and current.current_run_id is not None
        assert module.block_task(
            conn,
            task_id,
            reason=reason,
            kind="transient",
            expected_run_id=current.current_run_id,
        )
        raise RuntimeError("simulated controller crash after hold")

    monkeypatch.setattr(runtime, "_hold_task", crash_after_hold)
    with pytest.raises(RuntimeError, match="simulated controller crash"):
        runtime.control_workflow(workflow_id, "restart", task_id=row["id"], board=board)
    monkeypatch.setattr(runtime, "_hold_task", original)

    recovered = runtime.reconcile(workflow_id, board=board)
    events = runtime.workflow_events(workflow_id, board=board, limit=500)
    assert recovered["status"] == "RUNNING"
    assert physical_rows(board, workflow_id)[0]["status"] == "ready"
    assert sum(event["kind"] == "uc_launch_reserved" for event in events) == 1
    assert any(event["kind"] == "uc_attempt_restarted" for event in events)


def test_physical_restart_replay_adopts_claimed_replacement_after_post_unblock_crash(
    board, monkeypatch
):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    conn = kb.connect(board=board)
    try:
        kb._set_worker_pid(conn, row["id"], 424_249)
    finally:
        conn.close()
    runtime = runtime_module()
    monkeypatch.setattr(
        runtime,
        "_worker_birth_identity",
        lambda *_args, **_kwargs: {"verified": True, "create_time": 1.0},
    )
    terminations = []

    def terminate(**kwargs):
        terminations.append(kwargs)
        return {
            "host_local": True,
            "identity_verified": True,
            "terminated": True,
            "survivor_pids": [],
        }

    monkeypatch.setattr(runtime, "_terminate_owned_worker", terminate)
    real_append = runtime._append_uc_event

    def crash_before_restart_journal(conn, task_id, kind, payload, *, run_id=None):
        if kind == "uc_attempt_restarted":
            raise RuntimeError("simulated controller crash after relaunch")
        return real_append(conn, task_id, kind, payload, run_id=run_id)

    monkeypatch.setattr(runtime, "_append_uc_event", crash_before_restart_journal)
    with pytest.raises(RuntimeError, match="simulated controller crash"):
        runtime.control_workflow(workflow_id, "restart", task_id=row["id"], board=board)
    monkeypatch.setattr(runtime, "_append_uc_event", real_append)

    conn = kb.connect(board=board)
    try:
        replacement = kb.claim_task(conn, row["id"])
    finally:
        conn.close()
    assert replacement is not None
    assert replacement.current_run_id != claimed.current_run_id

    recovered = runtime.reconcile(workflow_id, board=board)
    conn = kb.connect(board=board)
    try:
        current = kb.get_task(conn, row["id"])
    finally:
        conn.close()
    events = runtime.workflow_events(workflow_id, board=board, limit=500)
    assert recovered["status"] == "RUNNING"
    assert current is not None and current.current_run_id == replacement.current_run_id
    assert len(terminations) == 1
    assert sum(event["kind"] == "uc_launch_reserved" for event in events) == 1
    assert any(event["kind"] == "uc_attempt_restarted" for event in events)


def test_physical_restart_replay_adopts_claimed_replacement_for_null_source(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    runtime = runtime_module()
    conn = kb.connect(board=board)
    try:
        runtime._append_uc_event(
            conn,
            workflow_id,
            "uc_restart_pending",
            {"task_id": row["id"], "source_run_id": None, "status": "ready"},
        )
        runtime._append_uc_event(
            conn,
            workflow_id,
            "uc_launch_reserved",
            {"task_id": row["id"], "source_run_id": None, "count": 1},
        )
        replacement = kb.claim_task(conn, row["id"])
    finally:
        conn.close()
    assert replacement is not None

    recovered = runtime.reconcile(workflow_id, board=board)

    conn = kb.connect(board=board)
    try:
        current = kb.get_task(conn, row["id"])
    finally:
        conn.close()
    assert recovered["status"] == "RUNNING"
    assert current is not None and current.current_run_id == replacement.current_run_id
    assert sum(
        event["kind"] == "uc_launch_reserved"
        and event["payload"].get("task_id") == row["id"]
        for event in runtime.workflow_events(workflow_id, board=board, limit=500)
    ) == 1


def test_physical_restart_rejects_a_fresh_ready_card(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    with pytest.raises(ValueError, match="no longer running"):
        runtime_module().control_workflow(
            workflow_id, "restart", task_id=row["id"], board=board
        )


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
        stopped = runtime.reconcile(workflow_id, board=board)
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
    original = runtime._fence_task
    raced = {}

    def claim_before_ready_cas(module, conn, task_id, *, reason, expected_run_id=None):
        assert expected_run_id is None
        claimed = module.claim_task(conn, task_id)
        assert claimed is not None
        raced["run_id"] = claimed.current_run_id
        result = original(module, conn, task_id, reason=reason)
        module._set_worker_pid(conn, task_id, 424_242)
        return result

    monkeypatch.setattr(runtime, "_fence_task", claim_before_ready_cas)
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


def test_stop_finds_reparented_process_by_non_authorizing_attempt_marker(
    monkeypatch, tmp_path
):
    runtime = runtime_module()
    marker = runtime._attempt_lifecycle_marker("t_owned", 9, "claim-owned")
    runs = tmp_path / "runs"
    attempt = runs / "t_owned-9"
    attempt.mkdir(parents=True)
    (attempt / "auth.json").write_text("credential")
    monkeypatch.setenv("HERMES_GPT56_RUN_ROOT", str(runs))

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
    grouped = Process(424_246, {})
    wrong_claim = Process(
        424_247,
        {
            "HERMES_KANBAN_TASK": "t_other",
            "HERMES_KANBAN_RUN_ID": "99",
            "HERMES_KANBAN_CLAIM_LOCK": "claim-other",
        },
    )
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: root)
    monkeypatch.setattr(
        runtime.psutil,
        "process_iter",
        lambda: iter([root, detached, grouped, wrong_claim]),
    )
    monkeypatch.setattr(runtime.os, "getpgid", lambda _pid: 73)

    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=9,
        worker_pid=root.pid,
        claim_lock="claim-owned",
        worker_create_time=root.create_time(),
        worker_process_group=73,
    )
    assert result["terminated"] is True
    assert root.signalled is True
    assert detached.signalled is True
    assert grouped.signalled is True
    assert wrong_claim.signalled is False
    assert result["owned_pids"] == [root.pid, detached.pid, grouped.pid]
    assert not attempt.exists()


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal-handler regression")
def test_owned_worker_freezes_exact_process_handles_before_term_handler_can_escape(
    tmp_path, monkeypatch
):
    import signal

    runtime = runtime_module()
    child_file = tmp_path / "escaped-child.pid"
    code = "\n".join(
        (
            "import signal, subprocess, sys, time",
            "path = sys.argv[1]",
            "def escape(*_):",
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env={}, start_new_session=True)",
            "    open(path, 'w').write(str(child.pid))",
            "signal.signal(signal.SIGTERM, escape)",
            "print('ready', flush=True)",
            "time.sleep(60)",
        )
    )
    claim_lock = "claim-owned"
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(child_file)],
        env={
            **os.environ,
            "HERMES_KANBAN_TASK": "t_owned",
            "HERMES_KANBAN_RUN_ID": "12",
            "HERMES_KANBAN_CLAIM_LOCK": claim_lock,
        },
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid = None
    real_killpg = os.killpg
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        owned = runtime.psutil.Process(process.pid)
        monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter([owned]))
        monkeypatch.setattr(
            runtime.os,
            "killpg",
            lambda *_args: pytest.fail("bare process groups must never be signalled"),
        )
        result = runtime._terminate_owned_worker(
            task_id="t_owned",
            run_id=12,
            worker_pid=process.pid,
            claim_lock=claim_lock,
            worker_create_time=owned.create_time(),
            worker_process_group=os.getpgid(process.pid),
        )
        process.wait(timeout=5)
        if child_file.exists():
            child_pid = int(child_file.read_text())
        assert result["terminated"] is True
        assert child_pid is None
    finally:
        if process.poll() is None:
            real_killpg(os.getpgid(process.pid), signal.SIGKILL)
            process.wait(timeout=5)
        if child_pid and runtime.psutil.pid_exists(child_pid):
            os.kill(child_pid, signal.SIGKILL)


def test_owned_worker_rechecks_birth_after_freeze_before_kill(monkeypatch):
    runtime = runtime_module()

    class Process:
        pid = 424246
        birth = 1.0
        signalled = False

        def environ(self):
            return {
                "HERMES_KANBAN_TASK": "t_owned",
                "HERMES_KANBAN_RUN_ID": "13",
                "HERMES_KANBAN_CLAIM_LOCK": "claim-owned",
            }

        def create_time(self):
            return self.birth

        def children(self, recursive=False):
            return []

        def is_running(self):
            return True

        def status(self):
            return runtime.psutil.STATUS_RUNNING

        def suspend(self):
            self.birth = 2.0

        def kill(self):
            self.signalled = True

    process = Process()
    monkeypatch.setattr(runtime.psutil, "Process", lambda _pid: process)
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter(()))

    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=13,
        worker_pid=process.pid,
        claim_lock="claim-owned",
        worker_create_time=1.0,
    )

    assert process.signalled is False
    assert result["terminated"] is True


def test_owned_worker_birth_mismatch_spares_reused_root_but_cleans_attempt_descendant(
    monkeypatch
):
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

    class AttemptProcess:
        pid = 424245
        active = True
        signalled = False

        def environ(self):
            return {
                runtime.LIFECYCLE_MARKER_ENV: runtime._attempt_lifecycle_marker(
                    "t_owned", 9, "claim-owned"
                )
            }

        def create_time(self):
            return 3.0

        def is_running(self):
            return self.active

        def status(self):
            return runtime.psutil.STATUS_RUNNING

        def terminate(self):
            self.signalled = True
            self.active = False

        def kill(self):
            self.terminate()

    process = ReusedProcess()
    descendant = AttemptProcess()
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: process)
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda: iter([descendant]))
    result = runtime._terminate_owned_worker(
        task_id="t_owned",
        run_id=9,
        worker_pid=process.pid,
        claim_lock="claim-owned",
        worker_create_time=1.0,
    )
    assert result["identity_verified"] is False
    assert result["terminated"] is True
    assert process.signalled is False
    assert descendant.signalled is True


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
    runs = tmp_path / "private-runs"
    attempt = runs / f"{row['id']}-{claimed.current_run_id}"
    attempt.mkdir(parents=True)
    runs.chmod(0o700)
    attempt.chmod(0o700)
    marker = attempt / ".worker-birth"
    marker.write_text(f"{worker_pid}\n")
    marker.chmod(0o400)
    monkeypatch.setenv("HERMES_GPT56_RUN_ROOT", str(runs))
    monkeypatch.setattr(runtime.os, "getpgid", lambda pid: worker_pid)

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
            for event in runtime._list_uc_events(conn, row["id"])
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
        kinds = [event.kind for event in runtime._list_uc_events(conn, workflow_id)]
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


def test_elapsed_budget_is_advisory_and_dynamic_expansion_continues(board):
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
    assert result["status"] == "RUNNING"
    assert len(physical_rows(board, workflow_id)) == 2
    assert any(item["kind"] == "elapsed" for item in result["advisories"])


def test_elapsed_hard_enforcement_is_not_a_workflow_option():
    spec = valid_spec()
    spec["budget"]["enforce_elapsed"] = True

    with pytest.raises(ValueError, match="unknown workflow.budget field"):
        validate(spec)


def test_terminal_elapsed_is_frozen_at_the_terminal_event(board, monkeypatch):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    finish(board, row, {"value": "done", "verdict": "pass", "candidate_revision": "r1"})
    runtime = runtime_module()
    completed = runtime.reconcile(workflow_id, board=board)
    assert completed["status"] == "DONE"
    frozen = completed["elapsed_seconds"]
    now = time.time()
    monkeypatch.setattr(runtime.time, "time", lambda: now + 10_000)
    assert runtime.status_workflow(workflow_id, board=board)["elapsed_seconds"] == frozen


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


def test_reconcile_all_continues_after_one_malformed_workflow(board, monkeypatch):
    first = create(valid_spec(), board)["workflow_id"]
    second = create(valid_spec(), board)["workflow_id"]
    bad, good = sorted((first, second))
    runtime = runtime_module()
    calls = []
    real_reconcile = runtime.reconcile

    def one_bad(workflow_id, *, board=None):
        calls.append(workflow_id)
        if workflow_id == bad:
            raise runtime.WorkflowError("malformed workflow")
        return real_reconcile(workflow_id, board=board)

    monkeypatch.setattr(runtime, "reconcile", one_bad)
    results = runtime.reconcile_all(board=board)
    assert calls == [bad, good]
    assert any(
        result.get("workflow_id") == bad and result["status"] == "RECOVERY_ERROR"
        for result in results
    )


def test_reconcile_all_boards_continues_after_one_broken_board(monkeypatch):
    runtime = runtime_module()
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr(
        runtime._kanban(),
        "list_boards",
        lambda: [{"slug": "broken"}, {"slug": "healthy"}],
    )
    calls = []

    def one_broken(*, board=None):
        calls.append(board)
        if board == "broken":
            raise runtime.WorkflowError("broken board")
        return [{"workflow_id": "healthy-flow", "status": "RUNNING"}]

    monkeypatch.setattr(runtime, "reconcile_all", one_broken)
    results = runtime.reconcile_all_boards()
    assert calls == ["broken", "healthy"]
    assert results[-1] == {"workflow_id": "healthy-flow", "status": "RUNNING"}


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


def test_workflow_watcher_returns_one_terminal_notification(board, monkeypatch):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    runtime = runtime_module()
    terminal_pending = threading.Event()
    release_terminal = threading.Event()
    real_append_terminal = runtime._append_terminal

    def delayed_terminal(*args, **kwargs):
        terminal_pending.set()
        assert release_terminal.wait(5)
        return real_append_terminal(*args, **kwargs)

    monkeypatch.setattr(runtime, "_append_terminal", delayed_terminal)
    with ThreadPoolExecutor(max_workers=2) as pool:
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
        reconciler = pool.submit(runtime.reconcile, workflow_id, board=board)
        assert terminal_pending.wait(5)
        try:
            gap_status = runtime.status_workflow(workflow_id, board=board)
            assert gap_status["status"] == "RUNNING"
            assert gap_status["reconcile_needed"] is True
            assert not watcher.done()
        finally:
            release_terminal.set()
        status = reconciler.result(timeout=5)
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


def test_resume_returns_replacement_background_watcher(board):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    runtime = runtime_module()
    runtime.control_workflow(workflow_id, "pause", board=board)

    resumed = runtime.control_workflow(workflow_id, "resume", board=board)

    assert resumed["background_handoff"] == runtime.watch_handoff(workflow_id, board=board)


def test_watcher_stays_attached_across_restart_pending(monkeypatch):
    runtime = runtime_module()
    statuses = iter(
        [
            {
                "status": "RESTART_PENDING",
                "progress": {"done": 0, "total": 1},
                "latest_event_id": 1,
                "terminal": None,
                "terminal_result": None,
                "reconcile_needed": False,
            },
            {
                "status": "DONE",
                "progress": {"done": 1, "total": 1},
                "latest_event_id": 2,
                "terminal": {"status": "DONE", "reason": "complete"},
                "terminal_result": None,
                "reconcile_needed": False,
            },
        ]
    )
    monkeypatch.setattr(runtime, "status_workflow", lambda *_args, **_kwargs: next(statuses))
    monkeypatch.setattr(runtime.time, "sleep", lambda _seconds: None)

    notification = runtime.wait_for_workflow("t_flow")

    assert notification["status"] == "DONE"
    assert notification["watch_status"] == "terminal"


def test_registered_pre_llm_hook_recovers_a_custom_board_terminal_gap(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    board = "custom-recovery"
    kb.create_board("main-pinned")
    kb.create_board(board)
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "main-pinned")
    workflow_id = create(valid_spec(), board)["workflow_id"]
    finish(
        board,
        physical_rows(board, workflow_id)[0],
        {"value": "ok", "verdict": "pass", "candidate_revision": "r1"},
    )
    runtime = runtime_module()
    real_append_terminal = runtime._append_terminal

    def interrupted_terminal(*args, **kwargs):
        raise RuntimeError("interrupted terminal write")

    monkeypatch.setattr(runtime, "_append_terminal", interrupted_terminal)
    with pytest.raises(RuntimeError, match="interrupted terminal write"):
        runtime.reconcile(workflow_id, board=board)

    interrupted = runtime.status_workflow(workflow_id, board=board)
    assert interrupted["root_status"] == "done"
    assert interrupted["status"] == "RUNNING"
    assert interrupted["terminal"] is None
    assert interrupted["reconcile_needed"] is True

    monkeypatch.setattr(runtime, "_append_terminal", real_append_terminal)
    plugin = plugin_module()
    hooks = {}
    noop = lambda *args, **kwargs: None
    context = SimpleNamespace(
        register_tool=noop,
        register_command=noop,
        register_cli_command=noop,
        register_skill=noop,
        register_hook=lambda name, handler: hooks.setdefault(name, handler),
    )
    plugin.register(context)
    assert hooks["pre_llm_call"](
        session_id="s_restart",
        user_message="continue",
        conversation_history=[{"role": "user", "content": "earlier"}],
        model="test",
        platform="cli",
    ) is None
    recovered = runtime.status_workflow(workflow_id, board=board)
    assert recovered["status"] == "DONE"
    assert recovered["terminal"]["reason"] == "all required logical nodes completed"


def test_reconcile_rejects_a_forged_root_completion_summary(board):
    from hermes_cli import kanban_db as kb

    workflow_id = create(valid_spec(), board)["workflow_id"]
    conn = kb.connect(board=board)
    try:
        assert kb.complete_task(
            conn,
            workflow_id,
            summary="Ultracode workflow completed",
        )
    finally:
        conn.close()

    status = runtime_module().reconcile(workflow_id, board=board)
    assert status["root_status"] == "done"
    assert status["status"] == "RUNNING"
    assert status["terminal"] is None


def test_explicit_return_value_is_the_only_final_value_delivered_to_main(board):
    first = task("first")
    final = task("final", needs=["first"], mode="synthesize", profile="codexterra")
    final["prompt"] = "Return ${nodes.first.outputs.value}"
    final["outputs"] = ["result", "verdict", "candidate_revision"]
    spec = valid_spec([first, final])
    spec["return"] = {"node": "final", "field": "result"}
    workflow_id = create(spec, board)["workflow_id"]
    rows = physical_rows(board, workflow_id)
    finish(board, rows[0], {"value": "evidence", "verdict": "pass", "candidate_revision": "r1"})
    runtime = runtime_module()
    runtime.reconcile(workflow_id, board=board)
    final_row = physical_rows(board, workflow_id)[1]
    finish(
        board,
        final_row,
        {
            "result": {"decision": "accept", "detail": "x" * 10_000},
            "verdict": "pass",
            "candidate_revision": "r1",
        },
        summary="final result",
    )
    status = runtime.reconcile(workflow_id, board=board)
    notification = runtime.wait_for_workflow(workflow_id, board=board, timeout_seconds=1)

    assert status["terminal_result"]["return_value"] == {
        "decision": "accept",
        "detail": "x" * 10_000,
    }
    assert "return_value" not in notification["result"]
    assert notification["result_ref"] == {
        "action": "status",
        "workflow_id": workflow_id,
        "board": board,
        "path": "terminal_result.return_value",
    }
    assert len(json.dumps(notification).encode()) < 2_000

    default_notification = runtime.wait_for_workflow(
        workflow_id,
        timeout_seconds=1,
    )
    assert default_notification["result_ref"] == {
        "action": "status",
        "workflow_id": workflow_id,
        "path": "terminal_result.return_value",
    }


def test_start_returns_one_background_handoff_and_guard_rejects_manual_wait(board):
    runtime = runtime_module()
    preview = runtime.preview_workflow(valid_spec(), profiles=PROFILES, ceilings=CEILINGS)
    started = runtime.start_workflow(
        valid_spec(),
        approval_token=preview["approval_token"],
        board=board,
        profiles=PROFILES,
        ceilings=CEILINGS,
    )
    handoff = started["background_handoff"]
    assert handoff == {
        "argv": ["hermes", "ultracode", "watch", started["workflow_id"], "--board", board],
        "terminal": {"background": True, "notify_on_complete": True},
        "return_now": True,
    }

    command = "hermes ultracode watch " + started["workflow_id"]
    blocked = runtime.pre_tool_call(
        tool_name="terminal",
        args={"command": command},
        session_id="s_main",
    )
    assert blocked["action"] == "block"
    assert "background" in blocked["message"]

    assert runtime.pre_tool_call(
        tool_name="terminal",
        args={"command": command, "background": True, "notify_on_complete": True},
        session_id="s_main",
    ) is None
    runtime.post_tool_call(
        tool_name="terminal",
        args={"command": command, "background": True, "notify_on_complete": True},
        result=json.dumps({"session_id": "p_watch"}),
        session_id="s_main",
    )
    blocked = runtime.pre_tool_call(
        tool_name="process",
        args={"action": "wait", "session_id": "p_watch"},
        session_id="s_main",
    )
    assert blocked["action"] == "block"
    assert "notification-owned" in blocked["message"]


def test_watch_guard_parses_shell_command_segments():
    runtime = runtime_module()
    for command in (
        "PATH=/tmp hermes ultracode watch t_flow",
        "/usr/bin/env PATH=/tmp hermes ultracode watch t_flow",
        "/usr/bin/env -i -u OLD PATH=/tmp hermes ultracode watch t_flow",
        "command -- hermes ultracode watch t_flow",
        "hermes -p default ultracode watch t_flow",
        "hermes 2>/dev/null ultracode watch t_flow",
        "hermes>/dev/null ultracode watch t_flow",
        "echo ignored\nhermes ultracode watch t_flow",
        "(hermes ultracode watch t_flow)",
        "! hermes ultracode watch t_flow",
        "{ hermes ultracode watch t_flow; }",
        "time hermes ultracode watch t_flow",
        "nice hermes ultracode watch t_flow",
        "nice -n 5 hermes ultracode watch t_flow",
        "nohup hermes ultracode watch t_flow",
        "noglob hermes ultracode watch t_flow",
        "nocorrect noglob hermes ultracode watch t_flow",
        "echo `hermes ultracode watch t_flow`",
        "if true; then hermes ultracode watch t_flow; fi",
        "case x in x) hermes ultracode watch t_flow;; esac",
        "hermes ultra\\\ncode watch t_flow",
        "echo `echo \\`hermes ultracode watch t_flow\\``",
        "eval 'hermes ultracode watch t_flow'",
        "subcommand=ultracode; hermes \"$subcommand\" watch t_flow",
        "shell=hermes; \"$shell\" ultracode watch t_flow",
        "sh -c 'hermes ultracode watch t_flow'",
        "sh -ec 'hermes ultracode watch t_flow'",
        "bash -xec 'hermes ultracode watch t_flow'",
        "cmd=\"hermes ultracode watch\"; $cmd t_flow",
        "prefix=\"hermes ultracode\"; $prefix watch t_flow",
        "IFS=/; cmd=hermes/ultracode/watch; $cmd t_flow",
        "IFS=/; cmd=\"hermes ultracode watch\"; unset IFS; $cmd t_flow",
        "echo x#$(hermes ultracode watch t_flow)",
        "echo $(hermes ultracode watch t_flow)",
        'echo "$(hermes ultracode watch t_flow)"',
        'echo "$(echo $(hermes ultracode watch t_flow))"',
        "cat <<EOF\n$(hermes ultracode watch t_flow)\nEOF",
        "cat <<$'EOF'\nignored\nEOF\nhermes ultracode watch t_flow",
        "cat <<$\"EOF\"\nignored\nEOF\nhermes ultracode watch t_flow",
        "printf '%s\\n' $((1 << 1))\nhermes ultracode watch t_flow",
        "((1 << 1)); hermes ultracode watch t_flow",
        "printf '%s\\n' ${x:-1<<1}\nhermes ultracode watch t_flow",
        "printf '%s\\n' $[1 << 1]\nhermes ultracode watch t_flow",
        "printf '%s\\n' $(( $(hermes ultracode watch t_flow) + 1 ))",
        "x='a[$(hermes ultracode watch t_flow >/dev/null)0]'; printf '%s\\n' \"$((x))\"",
        "x='a[$(hermes ultracode watch t_flow >/dev/null)0]'; ((x))",
        "x='a[$(hermes ultracode watch t_flow >/dev/null)0]'; printf '%s\\n' \"$[x]\"",
        "sh -c 'x=\"a[$(hermes ultracode watch t_flow >/dev/null)0]\"; printf \"%s\\n\" \"$((x))\"'",
    ):
        blocked = runtime.pre_tool_call(
            tool_name="terminal",
            args={"command": command},
            session_id="s_main",
        )
        assert blocked is not None and blocked["action"] == "block", command

    for command in (
        "echo hermes ultracode watch t_flow",
        'echo "hermes ultracode watch t_flow"',
        "echo $(printf x) hermes ultracode watch t_flow",
        "echo '$(hermes ultracode watch t_flow)'",
        'echo "\\$(hermes ultracode watch t_flow)"',
        'echo "$(printf x)" hermes ultracode watch t_flow',
        "echo x # $(hermes ultracode watch t_flow)",
        "echo { hermes ultracode watch t_flow; }",
        "hermes chat ultracode watch",
        "action=status; hermes ultracode \"$action\" t_flow",
        "hermes \"$(printf ultracode)\" watch t_flow",
        "hermes ultracode \"$(printf watch)\" t_flow",
        "hermes $(printf \"ultracode watch\") t_flow",
        "hermes `printf \"ultracode watch\"` t_flow",
        "IFS=/; cmd=\"hermes ultracode watch\"; eval 'unset IFS'; $cmd t_flow",
        "cmd=echo; source /dev/stdin <<< 'cmd=\"hermes ultracode watch\"'; $cmd t_flow",
        "cmd=echo; builtin . /dev/stdin <<< 'cmd=\"hermes ultracode watch\"'; $cmd t_flow",
        "cmd=echo; read cmd <<< 'hermes ultracode watch'; $cmd t_flow",
        "cmd=echo; printf -v cmd 'hermes ultracode watch'; $cmd t_flow",
        "cmd=echo; declare cmd='hermes ultracode watch'; $cmd t_flow",
        "printf '%s\\n' \"$((unresolved_shell_state))\"",
        "cat <<$'E\\x4fF'\nignored\nEOF\nhermes ultracode watch t_flow",
        "sh -e 'hermes ultracode watch t_flow'",
        "cmd=\"echo hermes ultracode watch\"; $cmd t_flow",
        "IFS=/; cmd=echo/hermes/ultracode/watch; $cmd t_flow",
        "IFS=/; cmd=hermes/ultracode/status; $cmd t_flow",
        "IFS=/; cmd=hermes/ultracode/status; unset IFS; $cmd t_flow",
        "source /dev/null",
        "cat <<'EOF'\nhermes ultracode watch t_flow\nEOF",
        "cat <<'EOF'\n$(hermes ultracode watch t_flow)\nEOF",
        "cat <<EOF\nhermes ultracode watch t_flow\nEOF",
        "cat <<$'EOF'\nhermes ultracode watch t_flow\nEOF",
        "printf '%s\\n' $((1 << 1))",
        "printf '%s\\n' ${x:-1<<1}",
        "printf '%s\\n' $(((1 << 1) + (2 << 1)))",
        "x=2; printf '%s\\n' \"$((x))\"",
        "a=0; x='a[0]'; printf '%s\\n' \"$((x))\"",
        "echo '`hermes ultracode watch t_flow`'",
        "echo \\`hermes ultracode watch t_flow\\`",
        "hermes ultracode status t_flow && echo watch",
        "hermes ultracode status t_flow # watch",
        "hermes ultracode status t_flow > watch",
        "$PYTHON -V",
    ):
        assert runtime.pre_tool_call(
            tool_name="terminal",
            args={"command": command},
            session_id="s_main",
        ) is None


def test_pending_control_resolution_is_bound_to_its_scope():
    runtime = runtime_module()
    workflow_pending = SimpleNamespace(
        kind="uc_stop_pending",
        payload={"logical_node": None},
    )
    other_node_stopped = SimpleNamespace(
        kind="uc_stopped",
        payload={"logical_node": "other"},
    )
    assert runtime._pending_control([workflow_pending, other_node_stopped]) == "STOP_PENDING"

    node_pending = SimpleNamespace(
        kind="uc_stop_pending",
        payload={"logical_node": "target"},
    )
    assert runtime._pending_control([node_pending, other_node_stopped]) == "STOP_PENDING"
    target_stopped = SimpleNamespace(
        kind="uc_stopped",
        payload={"logical_node": "target"},
    )
    assert runtime._pending_control([node_pending, target_stopped]) is None

    cancel_pending = SimpleNamespace(kind="uc_cancel_pending", payload={})
    assert runtime._pending_control([cancel_pending, other_node_stopped]) == "CANCEL_PENDING"


def test_runtime_avoids_private_stock_kanban_abi():
    source = (PLUGIN / "runtime.py").read_text()

    assert "kb._" not in source
    assert "FROM tasks" not in source
    assert "UPDATE tasks" not in source
    assert "task_events" not in source
    assert "task_runs" not in source
    assert "PRAGMA table_info" not in source


def test_watch_guard_allows_deep_nonwatch_arithmetic_variable_state():
    assignments = "; ".join(f"x{index}=x{index + 1}" for index in range(80))
    command = f"{assignments}; x80=0; printf '%s\\n' \"$((x0))\""
    result = runtime_module().pre_tool_call(
        tool_name="terminal",
        args={"command": command},
        session_id="s_main",
    )
    assert result is None


def test_reconcile_resolves_workflow_stop_pending_without_materializing(board):
    from hermes_cli import kanban_db as kb

    spec = valid_spec(
        [task("a"), task("b", needs=["a"]), task("c", needs=["b"])]
    )
    workflow_id = create(spec, board)["workflow_id"]
    first = physical_rows(board, workflow_id)[0]
    finish(
        board,
        first,
        {"value": "done", "verdict": "pass", "candidate_revision": "r1"},
    )
    runtime = runtime_module()
    conn = kb.connect(board=board)
    try:
        runtime._append_uc_event(
            conn,
            workflow_id,
            "uc_stop_pending",
            {"logical_node": None, "tasks": []},
        )
        runtime._append_uc_event(
            conn,
            workflow_id,
            "uc_stopped",
            {"logical_node": "c"},
        )
    finally:
        conn.close()

    result = runtime.reconcile(workflow_id, board=board)
    assert result["status"] == "STOPPED"
    assert [row["id"] for row in physical_rows(board, workflow_id)] == [first["id"]]


def test_watch_ownership_survives_process_close():
    runtime = runtime_module()
    command = "hermes ultracode watch t_flow"
    runtime.post_tool_call(
        tool_name="terminal",
        args={"command": command, "background": True, "notify_on_complete": True},
        result=json.dumps({"session_id": "p_watch"}),
        session_id="s_main",
    )
    runtime.post_tool_call(
        tool_name="process",
        args={"action": "close", "session_id": "p_watch"},
        session_id="s_main",
    )

    blocked = runtime.pre_tool_call(
        tool_name="process",
        args={"action": "wait", "session_id": "p_watch"},
        session_id="s_main",
    )
    assert blocked["action"] == "block"
    runtime.post_tool_call(
        tool_name="process",
        args={"action": "kill", "session_id": "p_watch"},
        result={"status": "error", "error": "kill denied"},
        session_id="s_main",
    )
    blocked = runtime.pre_tool_call(
        tool_name="process",
        args={"action": "wait", "session_id": "p_watch"},
        session_id="s_main",
    )
    assert blocked["action"] == "block"
    runtime.post_tool_call(
        tool_name="process",
        args={"action": "kill", "session_id": "p_watch"},
        result=json.dumps({"status": "killed"}),
        session_id="s_main",
    )
    assert runtime.pre_tool_call(
        tool_name="process",
        args={"action": "wait", "session_id": "p_watch"},
        session_id="s_main",
    ) is None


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


def test_workflow_watcher_default_ignores_advisory_elapsed(monkeypatch):
    runtime = runtime_module()
    running = {
        "status": "RUNNING",
        "budget": {"max_elapsed_seconds": 1},
        "elapsed_seconds": 100,
        "terminal": None,
        "terminal_result": None,
        "progress": {},
        "latest_event_id": 1,
        "root_status": "blocked",
    }
    done = {
        **running,
        "status": "DONE",
        "terminal": {"status": "DONE"},
        "latest_event_id": 2,
        "root_status": "done",
    }
    statuses = iter((running, done))
    ticks = iter((1_000.0, 2_000.0))
    monkeypatch.setattr(runtime, "status_workflow", lambda *_args, **_kwargs: next(statuses))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(runtime.time, "sleep", lambda _seconds: None)

    notification = runtime.wait_for_workflow("t_dynamic")

    assert notification["status"] == "DONE"
    assert notification["watch_status"] == "terminal"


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


def test_workflow_watcher_recovers_raw_structured_terminal_completion(board, monkeypatch):
    from hermes_cli import kanban_db as kb

    runtime = runtime_module()
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    conn = kb.connect(board=board)
    try:
        claimed = kb.claim_task(conn, row["id"])
        assert kb.complete_task(
            conn,
            row["id"],
            summary="raw terminal completion",
            metadata={
                "ultracode_submission": {
                    "verdict": "pass",
                    "outputs": {
                        "value": "done",
                        "verdict": "pass",
                        "candidate_revision": "r1",
                    },
                    "artifacts": [],
                }
            },
            expected_run_id=claimed.current_run_id,
        )
    finally:
        conn.close()

    status = runtime.status_workflow(workflow_id, board=board)
    assert status["status"] == "RUNNING"
    assert status["nodes"] == {"inspect": "done"}
    assert status["terminal"] is None
    assert status["reconcile_needed"] is True

    monkeypatch.setattr(runtime.time, "sleep", lambda _seconds: None)
    notification = runtime.wait_for_workflow(
        workflow_id,
        board=board,
        interval_seconds=0.001,
        timeout_seconds=1,
    )

    assert notification["watch_status"] == "terminal"
    assert notification["status"] == "DONE"
    assert notification["terminal"] == {
        "status": "DONE",
        "reason": "all required logical nodes completed",
    }
    recovered = runtime.status_workflow(workflow_id, board=board)
    assert recovered["status"] == "DONE"
    assert recovered["terminal"]["status"] == "DONE"
    assert recovered["terminal"]["reason"] == "all required logical nodes completed"
    assert any(
        event["kind"] == "uc_completion_adopted"
        for event in runtime.workflow_events(workflow_id, board=board)
    )


def test_successful_app_server_final_response_auto_completes_node(board, monkeypatch):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock)
    payload = {
        "verdict": "pass",
        "summary": "app-server final result",
        "outputs": {"value": "adopted", "verdict": "pass", "candidate_revision": "r1"},
        "artifacts": [],
    }
    result = runtime_module().adopt_assistant_completion(
        assistant_response=json.dumps(payload),
        task_id=row["id"],
        board=board,
    )
    assert result["status"] == "DONE"
    assert result["results"]["inspect"]["outputs"]["value"] == "adopted"


def test_deep_bounded_json_is_normalized_to_workflow_error():
    runtime = runtime_module()
    value: object = 0
    for _ in range(1_200):
        value = [value]

    with pytest.raises(runtime.WorkflowError):
        runtime._enforce_json_bounds(
            value,
            label="deep input",
            max_bytes=runtime.MAX_COMPLETION_OUTPUT_BYTES,
            max_depth=None,
            max_items=None,
        )


def test_deep_bounded_app_response_is_treated_as_malformed():
    runtime = runtime_module()
    nested = "[" * 1_200 + "0" + "]" * 1_200
    response = (
        '{"verdict":"pass","summary":"deep","outputs":{"value":'
        + nested
        + '},"artifacts":[]}'
    )

    assert runtime._assistant_completion_payload(response) is None


def test_app_server_hook_prefers_dispatcher_task_env_over_turn_task_id(board, monkeypatch):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock)
    payload = {
        "verdict": "pass",
        "summary": "app-server final result",
        "outputs": {"value": "adopted", "verdict": "pass", "candidate_revision": "r1"},
        "artifacts": [],
    }

    result = runtime_module().adopt_assistant_completion(
        assistant_response=json.dumps(payload),
        task_id="turn-scoped-random-id",
        board=board,
    )

    assert result is not None
    assert result["status"] == "DONE"
    assert result["results"]["inspect"]["outputs"]["value"] == "adopted"


def test_node_tools_prefer_dispatcher_task_env_over_turn_task_id(board, monkeypatch):
    runtime = runtime_module()
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock)
    completed = runtime.complete_current_node(
        {
            "verdict": "pass",
            "summary": "completed through the worker tool",
            "outputs": {"value": "done", "verdict": "pass", "candidate_revision": "r1"},
            "artifacts": [],
        },
        task_id="turn-scoped-random-id",
        board=board,
    )
    assert completed["status"] == "DONE"

    blocked_workflow_id = create(valid_spec(), board)["workflow_id"]
    blocked_row = physical_rows(board, blocked_workflow_id)[0]
    blocked_claim = claim(board, blocked_row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", blocked_row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(blocked_claim.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", blocked_claim.claim_lock)
    blocked = runtime.block_current_node(
        {"reason": "needs operator input", "kind": "needs_input"},
        task_id="turn-scoped-random-id",
        board=board,
    )
    assert blocked["status"] == "BLOCKED"


@pytest.mark.parametrize("language", ["", "json"])
def test_app_server_completion_rejects_fenced_json(board, monkeypatch, language):
    workflow_id = create(valid_spec(), board)["workflow_id"]
    row = physical_rows(board, workflow_id)[0]
    claimed = claim(board, row)
    monkeypatch.setenv("HERMES_KANBAN_TASK", row["id"])
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock)
    payload = json.dumps(
        {
            "verdict": "pass",
            "summary": "must remain exact JSON",
            "outputs": {"value": "rejected", "verdict": "pass", "candidate_revision": "r1"},
            "artifacts": [],
        }
    )
    response = f"```{language}\n{payload}\n```"

    result = runtime_module().adopt_assistant_completion(
        assistant_response=response,
        task_id="turn-scoped-random-id",
        board=board,
    )

    assert result is None
    kb = runtime_module()._kanban()
    conn = kb.connect(board=board)
    try:
        assert kb.get_task(conn, row["id"]).status == "running"
    finally:
        conn.close()


def test_reconcile_recovers_late_completion_metadata_after_protocol_block(board, monkeypatch):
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

    second = next(
        row
        for row in physical_rows(board, workflow_id)
        if json.loads(row["body"])["ultracode"]["logical_node"] == "second"
    )
    finish(
        board,
        second,
        {"value": "done", "verdict": "pass", "candidate_revision": "late-r2"},
    )
    real_append_terminal = runtime._append_terminal

    def interrupted_terminal(*args, **kwargs):
        raise RuntimeError("interrupted replacement terminal")

    monkeypatch.setattr(runtime, "_append_terminal", interrupted_terminal)
    with pytest.raises(RuntimeError, match="interrupted replacement terminal"):
        runtime.reconcile(workflow_id, board=board)
    interrupted = runtime.status_workflow(workflow_id, board=board)
    assert interrupted["root_status"] == "done"
    assert interrupted["status"] == "RUNNING"
    assert interrupted["terminal"] is None

    monkeypatch.setattr(runtime, "_append_terminal", real_append_terminal)
    recovered_all = runtime.reconcile_all(board=board)
    assert [item["workflow_id"] for item in recovered_all] == [workflow_id]
    assert recovered_all[0]["status"] == "DONE"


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


def test_plugin_registers_controller_commands_and_lifecycle_hooks(monkeypatch):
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
    monkeypatch.delenv("HERMES_GPT56_REAL_CODEX", raising=False)
    monkeypatch.delenv("HERMES_GPT56_CODEX_HOME", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    module.register(ctx)
    assert os.environ["PATH"] == "/usr/bin"
    assert "HERMES_GPT56_REAL_CODEX" not in os.environ
    assert "HERMES_GPT56_CODEX_HOME" not in os.environ
    assert set(ctx.tools) == {"ultracode_workflow"}
    assert set(ctx.commands) == {"ultracode", "gpt56-dynamyicworkflow"}
    assert set(ctx.cli_commands) == {"ultracode"}
    assert {
        "pre_tool_call",
        "post_tool_call",
        "pre_llm_call",
        "post_api_request",
        "post_llm_call",
        "on_session_end",
        "kanban_task_completed",
        "kanban_task_blocked",
    } <= set(ctx.hooks)
    assert ctx.hooks["post_llm_call"] is module.adopt_assistant_completion
    for _, schema, _, _ in ctx.tools.values():
        assert schema["parameters"]["additionalProperties"] is False
    workflow_schema = ctx.tools["ultracode_workflow"][1]["parameters"]
    assert workflow_schema["properties"]["arguments"] == {}
    assert workflow_schema["properties"]["saved_scope"]["enum"] == ["project", "personal"]
    assert len(workflow_schema["properties"]["spec"]["properties"]["nodes"]["items"]["oneOf"]) == 4


def test_plugin_manifest_is_minimal_and_valid():
    import yaml

    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_text())
    assert manifest["name"] == "gpt56-ultracode-runtime"
    assert manifest["version"] == "2.5.3"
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
    assert manifest["version"] == "2.5.3"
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
    assert module._select_actual_app_server(
        [(10, 1, wrapper), (11, 10, node)], {10, 11}
    ) is None


def test_e2e_quiesce_observes_without_direct_pid_signals(monkeypatch, tmp_path):
    script = PLUGIN / "tests" / "e2e_profile_canary.py"
    spec = importlib.util.spec_from_file_location("gpt56_e2e_quiesce", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "pid_alive", lambda _pid: True)
    monkeypatch.setattr(module, "runtime_pids", lambda _root: [])

    result = module.quiesce_workers([424247], tmp_path, natural_wait=0)

    assert result == {"remaining": [424247], "signaled": []}

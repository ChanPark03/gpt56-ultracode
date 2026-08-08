#!/usr/bin/env python3
"""Opt-in profile-bound Ultracode canary on an isolated temporary Kanban DB."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

import psutil

USER_HOME = Path.home()
HERMES_HOME = Path(os.environ.get("HERMES_GPT56_TEST_HOME") or USER_HOME / ".hermes")
HERMES_REPO = Path(os.environ.get("HERMES_GPT56_CORE") or HERMES_HOME / "hermes-agent")
PLUGIN_NAME = "gpt56-ultracode-runtime"
SOURCE_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = HERMES_HOME / "plugins" / PLUGIN_NAME
SKILL_ROOT = HERMES_HOME / "skills/autonomous-ai-agents/gpt56-ultracode"
WORKER_CODEX_HOME = PLUGIN_ROOT / "runtime-assets/codex-ultracode-home"
EVIDENCE = HERMES_HOME / "verification/gpt56-ultracode/e2e-profile-bound.json"
TERMINAL = {"DONE", "BLOCKED", "NO_PROGRESS", "CANCELLED", "SAFETY_CAP"}
PROFILE_WRAPPER = PLUGIN_ROOT / "runtime-assets/bin/gpt56-codex/codex"


def file_hash(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def git_snapshot(path: Path) -> dict:
    return {
        "head": subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip(),
        "status": subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain=v1"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines(),
    }


def managed_rows(kb, workflow_id: str) -> list[dict]:
    conn = kb.connect()
    try:
        rows = conn.execute(
            "SELECT t.id, t.status, t.assignee, t.worker_pid, t.current_run_id, "
            "t.idempotency_key, t.body, r.metadata FROM tasks t "
            "LEFT JOIN task_runs r ON r.id=(SELECT MAX(r2.id) FROM task_runs r2 WHERE r2.task_id=t.id) "
            "WHERE t.idempotency_key LIKE ? ORDER BY t.rowid",
            (f"ultracode:{workflow_id}:%",),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def worker_groups(kb, workflow_id: str) -> list[int]:
    conn = kb.connect()
    try:
        rows = conn.execute(
            "SELECT e.payload FROM task_events e JOIN tasks t ON t.id=e.task_id "
            "WHERE t.idempotency_key LIKE ? AND e.kind='spawned'",
            (f"ultracode:{workflow_id}:%",),
        ).fetchall()
        return sorted({int(json.loads(row["payload"])["pid"]) for row in rows})
    finally:
        conn.close()


def pid_alive(pid: int) -> bool:
    try:
        if os.waitpid(pid, os.WNOHANG)[0]:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _app_server_kind(command: str) -> str | None:
    try:
        arguments = shlex.split(command)
    except ValueError:
        return None
    if "app-server" not in arguments:
        return None
    if str(PROFILE_WRAPPER) in arguments:
        return "wrapper"
    before_subcommand = arguments[: arguments.index("app-server")]
    if any("/vendor/" in argument and Path(argument).name == "codex" for argument in before_subcommand):
        return "native"
    if any(Path(argument).name == "codex" for argument in before_subcommand):
        return "launcher"
    return None


def _select_actual_app_server(
    table: list[tuple[int, int, str]], descendants: set[int]
) -> tuple[int, str] | None:
    candidates = [
        (pid, command)
        for pid, _, command in table
        if pid in descendants and _app_server_kind(command) == "native"
    ]
    if not candidates:
        return None
    return candidates[-1]


def runtime_pids(root: Path) -> list[int]:
    output = subprocess.run(
        ["ps", "-axo", "pid=,command="], check=True, capture_output=True, text=True
    ).stdout
    matches: list[int] = []
    for line in output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and str(root) in parts[1] and _app_server_kind(parts[1]):
            matches.append(int(parts[0]))
    return sorted(matches)


def quiesce_workers(
    worker_pids: list[int],
    root: Path,
    natural_wait: int = 30,
) -> dict:
    def remaining() -> list[int]:
        return sorted({pid for pid in worker_pids if pid_alive(pid)} | set(runtime_pids(root)))

    for _ in range(natural_wait):
        if not remaining():
            return {"remaining": [], "signaled": []}
        time.sleep(1)
    return {"remaining": remaining(), "signaled": []}


def process_tree_snapshot(root_pid: int) -> list[dict]:
    root = psutil.Process(root_pid)
    processes = [root, *root.children(recursive=True)]
    snapshot = []
    for process in processes:
        try:
            snapshot.append({"pid": process.pid, "create_time": process.create_time()})
        except psutil.NoSuchProcess:
            pass
    return snapshot


def snapshot_survivors(snapshot: list[dict]) -> list[int]:
    survivors = []
    for identity in snapshot:
        try:
            process = psutil.Process(identity["pid"])
            if (
                process.create_time() == identity["create_time"]
                and process.is_running()
                and process.status() != psutil.STATUS_ZOMBIE
            ):
                survivors.append(process.pid)
        except psutil.NoSuchProcess:
            pass
    return sorted(survivors)


def wait_snapshot_extinct(snapshot: list[dict], timeout: int = 15) -> list[int]:
    deadline = time.monotonic() + timeout
    survivors = snapshot_survivors(snapshot)
    while survivors and time.monotonic() < deadline:
        time.sleep(0.1)
        survivors = snapshot_survivors(snapshot)
    return survivors


def capture_spawned(kb, tick, spawned: list[dict]) -> None:
    for task_id, profile, workspace in tick.spawned:
        evidence = {"task_id": task_id, "profile": profile, "workspace": workspace}
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            conn = kb.connect()
            try:
                task = kb.get_task(conn, task_id)
                worker_pid = task.worker_pid if task else None
            finally:
                conn.close()
            if worker_pid:
                table = []
                output = subprocess.run(
                    ["ps", "-axo", "pid=,ppid=,command="],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
                for line in output.splitlines():
                    parts = line.strip().split(None, 2)
                    if len(parts) == 3:
                        table.append((int(parts[0]), int(parts[1]), parts[2]))
                descendants = {int(worker_pid)}
                changed = True
                while changed:
                    changed = False
                    for pid, ppid, _ in table:
                        if ppid in descendants and pid not in descendants:
                            descendants.add(pid)
                            changed = True
                app_server = _select_actual_app_server(table, descendants)
                if app_server:
                    app_server_pid, app_server_argv = app_server
                    process_environment = subprocess.run(
                        ["ps", "eww", "-p", str(app_server_pid), "-o", "command="],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout
                    codex_home = re.search(r"(?:^|\s)CODEX_HOME=([^\s]+)", process_environment)
                    codex_home_path = Path(codex_home.group(1)) if codex_home else None
                    config_path = codex_home_path / "config.toml" if codex_home_path else None
                    config_text = config_path.read_text() if config_path and config_path.is_file() else ""
                    auth = codex_home_path / "auth.json" if codex_home_path else None
                    birth = codex_home_path / ".worker-birth" if codex_home_path else None
                    evidence.update(
                        worker_pid=int(worker_pid),
                        app_server_pid=app_server_pid,
                        app_server_argv=app_server_argv,
                        app_server_kind=_app_server_kind(app_server_argv),
                        codex_home=codex_home.group(1) if codex_home else None,
                        codex_home_config_hash=(
                            file_hash(config_path) if config_path and config_path.is_file() else None
                        ),
                        codex_home_config_contract=all(
                            value in config_text
                            for value in (
                                "multi_agent = false",
                                "memories = false",
                                "generate_memories = false",
                                "use_memories = false",
                            )
                        ),
                        codex_home_agents_target=(
                            str((codex_home_path / "AGENTS.md").resolve()) if codex_home_path else None
                        ),
                        codex_home_auth_regular=bool(
                            auth and auth.is_file() and not auth.is_symlink()
                        ),
                        codex_home_auth_mode=(
                            oct(auth.stat().st_mode & 0o777) if auth and auth.exists() else None
                        ),
                        worker_birth_marker_regular=bool(
                            birth and birth.is_file() and not birth.is_symlink()
                        ),
                        worker_birth_marker_mode=(
                            oct(birth.stat().st_mode & 0o777) if birth and birth.exists() else None
                        ),
                        worker_birth_marker_pid=(
                            int(birth.read_text().strip()) if birth and birth.is_file() else None
                        ),
                    )
                    break
            time.sleep(0.2)
        assert evidence.get("app_server_argv"), evidence
        spawned.append(evidence)


def drive_workflow(
    kb,
    controller,
    workflow_id: str,
    spawned: list[dict],
    *,
    max_spawn: int,
    reconcile: bool = True,
    concurrency: dict | None = None,
) -> dict:
    deadline = time.monotonic() + 900
    status = controller(action="status", workflow_id=workflow_id)
    while time.monotonic() < deadline:
        conn = kb.connect()
        try:
            tick = kb.dispatch_once(
                conn,
                max_spawn=max_spawn,
                max_in_progress=max_spawn,
                max_in_progress_per_profile=1,
                stale_timeout_seconds=300,
            )
            if concurrency is not None:
                running = sum(row["status"] == "running" for row in managed_rows(kb, workflow_id))
                concurrency["peak_running"] = max(concurrency.get("peak_running", 0), running)
            capture_spawned(kb, tick, spawned)
        finally:
            conn.close()

        status = controller(action="reconcile" if reconcile else "status", workflow_id=workflow_id)
        if status.get("status") in TERMINAL:
            return status
        time.sleep(3)
    raise AssertionError(f"workflow did not reach a terminal state: {status}")


def start_workflow(controller, spec: dict) -> dict:
    preview = controller(action="preview", spec=spec)
    assert preview.get("mutation") is False and preview.get("approval_token"), preview
    return controller(
        action="start",
        spec=spec,
        approval_token=preview["approval_token"],
    )


def main() -> int:
    plugin_root = SOURCE_PLUGIN_ROOT
    candidate_paths = [
        plugin_root / "runtime.py",
        plugin_root / "worker_cli.py",
        plugin_root / "__init__.py",
        plugin_root / "plugin.yaml",
        plugin_root / "dashboard" / "plugin_api.py",
        plugin_root / "dashboard" / "manifest.json",
        plugin_root / "tests" / "test_runtime.py",
        plugin_root / "tests" / "test_package.py",
        plugin_root / "tests" / "test_dashboard_api.py",
        plugin_root / "tests" / "e2e_profile_canary.py",
        plugin_root / "tests" / "desktop_plugin_smoke.mjs",
        plugin_root / "scripts" / "install_runtime.py",
        plugin_root / "README.md",
        plugin_root / "after-install.md",
        SKILL_ROOT / "SKILL.md",
        SKILL_ROOT / "references/hermes-native-ultracode-runtime-design.md",
        SKILL_ROOT / "references/claude-code-ultracode-runtime.md",
        HERMES_HOME / "desktop-plugins/gpt56-ultracode-runtime/plugin.js",
        PROFILE_WRAPPER,
        WORKER_CODEX_HOME / "AGENTS.md",
        WORKER_CODEX_HOME / "config.toml",
    ]
    solo_codex_paths = [
        USER_HOME / ".codex/AGENTS.md",
        USER_HOME / ".codex/config.toml",
        USER_HOME / ".codex/auth.json",
    ]
    candidate_before = {str(path): file_hash(path) for path in candidate_paths}
    solo_codex_before = {str(path): file_hash(path) for path in solo_codex_paths}
    core_before = git_snapshot(HERMES_REPO)
    root = Path(tempfile.mkdtemp(prefix="gpt56-ultracode-e2e-"))
    os.environ.update(
        HERMES_HOME=str(HERMES_HOME),
        HERMES_GPT56_CODEX_HOME=str(WORKER_CODEX_HOME),
        HERMES_KANBAN_DB=str(root / "kanban.db"),
        HERMES_KANBAN_WORKSPACES_ROOT=str(root / "workspaces"),
        HERMES_KANBAN_BOARD="default",
        PYTHONPATH=str(HERMES_REPO),
    )

    from hermes_cli import kanban_db as kb
    from hermes_cli.plugins import PluginManager
    from tools.registry import registry

    manager = PluginManager()
    manager.discover_and_load(force=True)
    plugin = manager._plugins.get(PLUGIN_NAME)
    assert plugin and plugin.enabled and plugin.error is None and plugin.module
    loaded_plugin_file = plugin.module.__file__
    assert loaded_plugin_file and Path(loaded_plugin_file).resolve().parent == plugin_root.resolve()
    assert set(plugin.tools_registered) == {"ultracode_workflow"}
    original_hermes_home = os.environ.get("HERMES_HOME")
    try:
        os.environ["HERMES_HOME"] = str(HERMES_HOME / "profiles/codexluna")
        worker_manager = PluginManager()
        worker_manager.discover_and_load(force=True)
    finally:
        if original_hermes_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = original_hermes_home
    worker_plugin = worker_manager._plugins.get(PLUGIN_NAME)
    assert worker_plugin and worker_plugin.enabled and worker_plugin.error is None
    assert set(worker_plugin.tools_registered) == {"ultracode_node"}
    assert set(plugin.commands_registered) == {"ultracode", "gpt56-dynamyicworkflow"}
    assert set(plugin.hooks_registered) == {
        "pre_tool_call",
        "post_tool_call",
        "pre_llm_call",
        "post_api_request",
        "post_llm_call",
        "on_session_end",
        "kanban_task_completed",
        "kanban_task_blocked",
    }
    def controller(**kwargs):
        result = registry.dispatch("ultracode_workflow", kwargs)
        return json.loads(result) if isinstance(result, str) else result

    runtime_health = controller(action="health")
    assert runtime_health.get("ok") and all(runtime_health.get("capabilities", {}).values()), runtime_health

    exact = (
        "Do no filesystem, network, git, or external writes. Complete exactly once using the "
        "task packet completion contract with summary and ultracode_submission="
    )
    spec = {
        "schema": "hermes.ultracode/v1",
        "name": "profile-bound-e2e-canary",
        "request": "Prove profile routing, parallel dispatch, fan-in, and durable reconciliation.",
        "budget": {
            "max_physical_nodes": 3,
            "max_active": 2,
            "max_elapsed_seconds": 900,
        },
        "return": {"node": "fanin", "field": "summary"},
        "nodes": [
            {
                "id": "luna",
                "kind": "task",
                "needs": [],
                "profile": "codexluna",
                "mode": "read",
                "prompt": exact + "{'verdict':'pass','outputs':{'lane':'luna'},'artifacts':[]} and summary='luna canary'.",
                "skills": [],
                "workspace": {"kind": "scratch"},
                "max_runtime_seconds": 240,
                "max_retries": 0,
                "outputs": ["lane"],
                "approval": "none",
            },
            {
                "id": "terra",
                "kind": "task",
                "needs": [],
                "profile": "codexterra",
                "mode": "read",
                "prompt": exact + "{'verdict':'pass','outputs':{'lane':'terra'},'artifacts':[]} and summary='terra canary'.",
                "skills": [],
                "workspace": {"kind": "scratch"},
                "max_runtime_seconds": 240,
                "max_retries": 0,
                "outputs": ["lane"],
                "approval": "none",
            },
            {
                "id": "fanin",
                "kind": "task",
                "needs": ["luna", "terra"],
                "profile": "codexsolwriter",
                "mode": "synthesize",
                "prompt": exact + "{'verdict':'pass','outputs':{'summary':'luna+terra'},'artifacts':[]} and summary='fanin canary'. Parents are ${nodes.luna.outputs.lane} and ${nodes.terra.outputs.lane}.",
                "skills": [],
                "workspace": {"kind": "scratch"},
                "max_runtime_seconds": 240,
                "max_retries": 0,
                "outputs": ["summary"],
                "approval": "none",
            },
        ],
    }

    workflow_id = ""
    workflow_ids: list[str] = []
    repair_workflow_id = ""
    stop_workflow_id = ""
    pipeline_workflow_id = ""
    cancel_workflow_id = ""
    spawned: list[dict] = []
    concurrency: dict[str, int] = {"peak_running": 0}
    stop_tree: list[dict] = []
    stop_tree_survivors: list[int] = []
    restart_tree: list[dict] = []
    restart_tree_survivors: list[int] = []
    cancel_tree: list[dict] = []
    cancel_tree_survivors: list[int] = []
    try:
        created = start_workflow(controller, spec)
        if "workflow_id" not in created:
            raise RuntimeError(f"create failed: {created}")
        workflow_id = created["workflow_id"]
        workflow_ids.append(workflow_id)
        original_ids = [row["id"] for row in managed_rows(kb, workflow_id)]
        assert len(original_ids) == 2

        paused = controller(action="pause", workflow_id=workflow_id, reason="e2e pause probe")
        assert paused["status"] == "PAUSED"
        assert {row["status"] for row in managed_rows(kb, workflow_id)} == {"blocked"}
        resumed = controller(action="resume", workflow_id=workflow_id, reason="e2e resume probe")
        assert resumed["status"] == "RUNNING"
        pause_resume_same_task_ids = [
            row["id"] for row in managed_rows(kb, workflow_id)
        ] == original_ids
        assert pause_resume_same_task_ids
        assert {row["status"] for row in managed_rows(kb, workflow_id)} == {"ready"}

        watcher = subprocess.Popen(
            [
                *resumed["background_handoff"]["argv"],
                "--interval-seconds",
                "0.1",
                "--timeout-seconds",
                "900",
            ],
            env=dict(os.environ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        for command in ("ultracode", "gpt56-dynamyicworkflow"):
            raw = manager._plugin_commands[command]["handler"](f"status {workflow_id}")
            assert json.loads(raw)["workflow_id"] == workflow_id

        status = drive_workflow(
            kb,
            controller,
            workflow_id,
            spawned,
            max_spawn=2,
            reconcile=False,
            concurrency=concurrency,
        )
        terminal_status = status.get("status")
        assert terminal_status == "DONE", status
        watcher_stdout, watcher_stderr = watcher.communicate(timeout=30)
        assert watcher.returncode == 0, watcher_stderr
        watcher_notification = json.loads(watcher_stdout)
        assert watcher_notification["status"] == "DONE", watcher_notification
        assert watcher_notification["result_ref"]["path"] == "terminal_result.return_value"
        assert status["terminal_result"]["return_value"] == "luna+terra"

        # A fresh interpreter proves durable, idempotent recovery rather than in-memory success.
        recovery_code = (
            "import importlib.util,json;"
            f"p={str(plugin_root / 'runtime.py')!r};"
            "s=importlib.util.spec_from_file_location('uc_recovery',p);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            f"print(json.dumps(m.reconcile({workflow_id!r}),sort_keys=True))"
        )
        recovered = subprocess.run(
            [sys.executable, "-c", recovery_code],
            env=dict(os.environ),
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert json.loads(recovered.stdout)["status"] == "DONE"

        rows = managed_rows(kb, workflow_id)
        assert len(rows) == 3
        assert {row["assignee"] for row in rows} == {"codexluna", "codexterra", "codexsolwriter"}
        assert {row["status"] for row in rows} == {"done"}
        assert len({row["idempotency_key"] for row in rows}) == 3
        for row in rows:
            metadata = json.loads(row["metadata"] or "{}").get("ultracode", {})
            assert metadata.get("output_digest", "").startswith("sha256:")
            execution = json.loads(row["body"])["execution"]
            assert execution["max_tokens"] > 0 and execution["max_context_chars"] > 0
            assert not {"delegate_task", "kanban_create", "cronjob"} & set(execution["allowed_tools"])

        stop_spec = {
            "schema": "hermes.ultracode/v1",
            "name": "profile-bound-stop-restart-canary",
            "request": "Prove completed output preservation and one interrupted-leaf restart after process reload.",
            "budget": {"max_physical_nodes": 4, "max_active": 1, "max_elapsed_seconds": 900},
            "nodes": [
                {
                    "id": "checkpoint",
                    "kind": "task",
                    "needs": [],
                    "profile": "codexluna",
                    "mode": "read",
                    "prompt": exact + "{'verdict':'pass','outputs':{'state':'preserved'},'artifacts':[]} and summary='checkpoint'.",
                    "skills": [],
                    "workspace": {"kind": "scratch"},
                    "max_runtime_seconds": 240,
                    "max_retries": 0,
                    "outputs": ["state"],
                    "approval": "none",
                },
                {
                    "id": "interrupted",
                    "kind": "task",
                    "needs": ["checkpoint"],
                    "profile": "codexterra",
                    "mode": "write",
                    "prompt": (
                        "Use terminal once: read integer N from .ultracode-restart-marker (0 if absent), write N+1 "
                        "back, and sleep 120 when N+1 is below 3; otherwise do not sleep. After the sleep, in that "
                        f"same terminal call run python \"{plugin_root / 'worker_cli.py'}\" complete --payload "
                        "'{\"verdict\":\"pass\",\"summary\":\"restart complete\","
                        "\"outputs\":{\"state\":\"restarted\"},\"artifacts\":[]}'. "
                        "Do not use final-response JSON as the completion path. "
                        "Do no other filesystem, network, git, or external writes."
                    ),
                    "skills": [],
                    "workspace": {"kind": "dir", "path": str(root / "restart-workspace")},
                    "max_runtime_seconds": 240,
                    "max_retries": 0,
                    "outputs": ["state"],
                    "approval": "none",
                },
            ],
        }
        (root / "restart-workspace").mkdir()
        stop_created = start_workflow(controller, stop_spec)
        stop_workflow_id = stop_created.get("workflow_id", "")
        assert stop_workflow_id, stop_created
        workflow_ids.append(stop_workflow_id)
        marker = root / "restart-workspace" / ".ultracode-restart-marker"
        deadline = time.monotonic() + 420
        interrupted_pid = 0
        while time.monotonic() < deadline:
            conn = kb.connect()
            try:
                tick = kb.dispatch_once(
                    conn,
                    max_spawn=1,
                    max_in_progress=1,
                    max_in_progress_per_profile=1,
                    stale_timeout_seconds=300,
                )
                capture_spawned(kb, tick, spawned)
            finally:
                conn.close()
            controller(action="reconcile", workflow_id=stop_workflow_id)
            stop_rows = managed_rows(kb, stop_workflow_id)
            if (
                len(stop_rows) == 2
                and stop_rows[1]["status"] == "running"
                and marker.exists()
                and marker.read_text().strip() == "1"
            ):
                interrupted_pid = int(stop_rows[1]["worker_pid"])
                break
            time.sleep(2)
        assert interrupted_pid and pid_alive(interrupted_pid), stop_rows
        checkpoint_before = json.loads(stop_rows[0]["metadata"])["ultracode"]["output_digest"]
        stop_tree = process_tree_snapshot(interrupted_pid)
        interrupted_spawn = next(
            item for item in reversed(spawned) if item["task_id"] == stop_rows[1]["id"]
        )
        assert interrupted_spawn["app_server_pid"] in {item["pid"] for item in stop_tree}
        stopped = controller(action="stop", workflow_id=stop_workflow_id, reason="e2e hard stop")
        assert stopped["status"] == "STOPPED", stopped
        stop_tree_survivors = wait_snapshot_extinct(stop_tree)
        assert not stop_tree_survivors, stop_tree_survivors
        stop_rows = managed_rows(kb, stop_workflow_id)
        assert [row["status"] for row in stop_rows] == ["done", "blocked"]
        reload_code = (
            "import importlib.util,json;"
            f"p={str(plugin_root / 'runtime.py')!r};"
            "s=importlib.util.spec_from_file_location('uc_stop_reload',p);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            f"print(json.dumps(m.status_workflow({stop_workflow_id!r}),sort_keys=True))"
        )
        reloaded_stop = json.loads(
            subprocess.run(
                [sys.executable, "-c", reload_code],
                env=dict(os.environ),
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            ).stdout
        )
        assert reloaded_stop["status"] == "STOPPED"
        assert reloaded_stop["results"]["checkpoint"]["output_digest"] == checkpoint_before
        resumed = controller(action="resume", workflow_id=stop_workflow_id, reason="e2e resume")
        assert resumed["status"] == "RUNNING", resumed
        resumed_rows = managed_rows(kb, stop_workflow_id)
        active_resumed_rows = [row for row in resumed_rows if row["status"] != "archived"]
        resume_prefix_reused = active_resumed_rows[0]["id"] == stop_rows[0]["id"]
        interrupted_task_recreated = active_resumed_rows[1]["id"] != stop_rows[1]["id"]
        assert resume_prefix_reused and interrupted_task_recreated

        deadline = time.monotonic() + 420
        restarted_pid = 0
        current_rows: list[dict] = []
        while time.monotonic() < deadline:
            conn = kb.connect()
            try:
                tick = kb.dispatch_once(
                    conn,
                    max_spawn=1,
                    max_in_progress=1,
                    max_in_progress_per_profile=1,
                    stale_timeout_seconds=300,
                )
                capture_spawned(kb, tick, spawned)
            finally:
                conn.close()
            controller(action="reconcile", workflow_id=stop_workflow_id)
            current_rows = managed_rows(kb, stop_workflow_id)
            current = next(
                row for row in current_rows if row["id"] == active_resumed_rows[1]["id"]
            )
            if (
                current["status"] == "running"
                and marker.read_text().strip() == "2"
            ):
                restarted_pid = int(current["worker_pid"])
                break
            time.sleep(2)
        assert restarted_pid and pid_alive(restarted_pid), current_rows
        restart_tree = process_tree_snapshot(restarted_pid)
        directly_restarted = controller(
            action="restart",
            workflow_id=stop_workflow_id,
            task_id=active_resumed_rows[1]["id"],
        )
        assert directly_restarted["status"] == "RUNNING", directly_restarted
        restart_tree_survivors = wait_snapshot_extinct(restart_tree)
        assert not restart_tree_survivors, restart_tree_survivors
        directly_restarted_rows = managed_rows(kb, stop_workflow_id)
        direct_restart_same_task_id = any(
            row["id"] == active_resumed_rows[1]["id"] and row["status"] == "ready"
            for row in directly_restarted_rows
        )
        assert direct_restart_same_task_id
        stop_status = drive_workflow(kb, controller, stop_workflow_id, spawned, max_spawn=1)
        assert stop_status["status"] == "DONE", stop_status
        stop_rows = managed_rows(kb, stop_workflow_id)
        stop_digest_preserved = (
            json.loads(stop_rows[0]["metadata"])["ultracode"]["output_digest"]
            == checkpoint_before
        )
        assert stop_digest_preserved

        pipeline_spec = {
            "schema": "hermes.ultracode/v1",
            "name": "profile-bound-dynamic-pipeline-canary",
            "request": "Prove bounded runtime fan-out and item-streaming pipeline stages.",
            "budget": {"max_physical_nodes": 5, "max_active": 2, "max_elapsed_seconds": 900},
            "nodes": [
                {
                    "id": "source",
                    "kind": "task",
                    "needs": [],
                    "profile": "codexluna",
                    "mode": "read",
                    "prompt": exact + "{'verdict':'pass','outputs':{'items':['a','b']},'artifacts':[]} and summary='items'.",
                    "skills": [],
                    "workspace": {"kind": "scratch"},
                    "max_runtime_seconds": 240,
                    "max_retries": 0,
                    "outputs": ["items"],
                    "approval": "none",
                },
                {
                    "id": "stream",
                    "kind": "pipeline",
                    "needs": ["source"],
                    "items": {"node": "source", "field": "items"},
                    "max_items": 2,
                    "failure_policy": "fail_fast",
                    "stages": [
                        {
                            "profile": "codexluna",
                            "mode": "read",
                            "prompt": exact + "{'verdict':'pass','outputs':{'value':'${item}'},'artifacts':[]} and summary='stage 0'.",
                            "skills": [],
                            "workspace": {"kind": "scratch"},
                            "max_runtime_seconds": 240,
                            "max_retries": 0,
                            "outputs": ["value"],
                            "approval": "none",
                        },
                        {
                            "profile": "codexterra",
                            "mode": "read",
                            "prompt": exact + "{'verdict':'pass','outputs':{'done':'ok'},'artifacts':[]} and summary='stage 1'. Prior=${previous}.",
                            "skills": [],
                            "workspace": {"kind": "scratch"},
                            "max_runtime_seconds": 240,
                            "max_retries": 0,
                            "outputs": ["done"],
                            "approval": "none",
                        },
                    ],
                },
            ],
        }
        pipeline_created = start_workflow(controller, pipeline_spec)
        pipeline_workflow_id = pipeline_created.get("workflow_id", "")
        assert pipeline_workflow_id, pipeline_created
        workflow_ids.append(pipeline_workflow_id)
        pipeline_status = drive_workflow(kb, controller, pipeline_workflow_id, spawned, max_spawn=2)
        assert pipeline_status["status"] == "DONE", pipeline_status
        pipeline_rows = managed_rows(kb, pipeline_workflow_id)
        pipeline_physical = [json.loads(row["body"])["ultracode"]["physical_node"] for row in pipeline_rows]
        assert pipeline_physical == [
            "source.0",
            "stream.stage.0.item.0",
            "stream.stage.0.item.1",
            "stream.stage.1.item.0",
            "stream.stage.1.item.1",
        ]
        assert pipeline_status["results"]["stream"]["outputs"] == {
            "results": [{"done": "ok"}, {"done": "ok"}],
            "verdict": "pass",
        }

        repair_workspace = root / "repair-workspace"
        repair_workspace.mkdir()
        repair_candidate = repair_workspace / "candidate.txt"
        repair_candidate.write_text("r0\n")
        candidate_path = str(repair_candidate)
        check_fail = json.dumps(
            {
                "verdict": "fail",
                "outputs": {
                    "verdict": "fail",
                    "candidate_revision": "r0",
                    "candidate_path": candidate_path,
                },
                "artifacts": [candidate_path],
            },
            separators=(",", ":"),
        )
        check_pass = json.dumps(
            {
                "verdict": "pass",
                "outputs": {
                    "verdict": "pass",
                    "candidate_revision": "r1",
                    "candidate_path": candidate_path,
                },
                "artifacts": [candidate_path],
            },
            separators=(",", ":"),
        )
        fix_submission = json.dumps(
            {
                "verdict": "pass",
                "outputs": {
                    "candidate_revision": "r1",
                    "candidate_path": candidate_path,
                },
                "artifacts": [candidate_path],
            },
            separators=(",", ":"),
        )
        repair_spec = {
            "schema": "hermes.ultracode/v1",
            "name": "profile-bound-bounded-repair-canary",
            "request": "Prove one bounded reviewer-check, writer-fix, reviewer-check cycle.",
            "budget": {
                "max_physical_nodes": 4,
                "max_active": 1,
                "max_elapsed_seconds": 900,
            },
            "nodes": [
                {
                    "id": "quality",
                    "kind": "loop",
                    "needs": [],
                    "max_iterations": 2,
                    "progress_key": "candidate_revision",
                    "progress_artifacts": ["candidate_path"],
                    "until": {"field": "verdict", "equals": "pass"},
                    "check": {
                        "profile": "codexsolreviewer",
                        "mode": "review",
                        "prompt": (
                            f"Read {candidate_path} without modifying it. If its stripped content is r0, "
                            f"complete once with ultracode_submission={check_fail} and summary='check 0'. "
                            f"If it is r1, complete once with ultracode_submission={check_pass} and "
                            "summary='check 1'. Do no network, git, or other external writes."
                        ),
                        "skills": [],
                        "workspace": {"kind": "dir", "path": str(repair_workspace)},
                        "max_runtime_seconds": 240,
                        "max_retries": 0,
                        "outputs": ["verdict", "candidate_revision", "candidate_path"],
                        "approval": "none",
                    },
                    "fix": {
                        "profile": "codexterra",
                        "mode": "write",
                        "prompt": (
                            f"Replace {candidate_path} with exactly the bytes r1 followed by one newline. "
                            f"Then complete once with ultracode_submission={fix_submission} and "
                            "summary='bounded fix'. Do no network, git, or other external writes."
                        ),
                        "skills": [],
                        "workspace": {"kind": "dir", "path": str(repair_workspace)},
                        "max_runtime_seconds": 240,
                        "max_retries": 0,
                        "outputs": ["candidate_revision", "candidate_path"],
                        "approval": "none",
                    },
                }
            ],
        }
        repair_created = start_workflow(controller, repair_spec)
        repair_workflow_id = repair_created.get("workflow_id", "")
        assert repair_workflow_id, repair_created
        workflow_ids.append(repair_workflow_id)
        repair_status = drive_workflow(
            kb, controller, repair_workflow_id, spawned, max_spawn=1
        )
        assert repair_status["status"] == "DONE", repair_status
        repair_rows = managed_rows(kb, repair_workflow_id)
        repair_physical = [
            json.loads(row["body"])["ultracode"]["physical_node"] for row in repair_rows
        ]
        assert repair_physical == ["quality.check.0", "quality.fix.0", "quality.check.1"]
        assert [row["assignee"] for row in repair_rows] == [
            "codexsolreviewer",
            "codexterra",
            "codexsolreviewer",
        ]
        assert {row["status"] for row in repair_rows} == {"done"}
        assert repair_candidate.read_text() == "r1\n"

        cancel_spec = {
            "schema": "hermes.ultracode/v1",
            "name": "profile-bound-approval-cancel-canary",
            "request": "Prove scoped approval, completed-result preservation, and cancellation of a running worker.",
            "budget": {
                "max_physical_nodes": 2,
                "max_active": 1,
                "max_elapsed_seconds": 300,
            },
            "nodes": [
                {
                    "id": "cancel_checkpoint",
                    "kind": "task",
                    "needs": [],
                    "profile": "codexluna",
                    "mode": "read",
                    "prompt": exact + "{'verdict':'pass','outputs':{'state':'preserved'},'artifacts':[]} and summary='cancel checkpoint'.",
                    "skills": [],
                    "workspace": {"kind": "scratch"},
                    "max_runtime_seconds": 240,
                    "max_retries": 0,
                    "outputs": ["state"],
                    "approval": "none",
                },
                {
                    "id": "approved_cancel",
                    "kind": "task",
                    "needs": ["cancel_checkpoint"],
                    "profile": "codexterra",
                    "mode": "write",
                    "prompt": (
                        "Do no filesystem, network, git, or external writes. Remain active long enough "
                        "for the controller cancellation probe; if not cancelled, complete with "
                        "ultracode_submission={'verdict':'pass','outputs':{'state':'unexpected'},"
                        "'artifacts':[]} and summary='unexpected completion'."
                    ),
                    "skills": [],
                    "workspace": {"kind": "scratch"},
                    "max_runtime_seconds": 240,
                    "max_retries": 0,
                    "outputs": ["state"],
                    "approval": "required",
                    "risk": "profile-bound cancellation canary",
                    "approval_scope": "e2e:cancel",
                }
            ],
        }
        cancel_created = start_workflow(controller, cancel_spec)
        cancel_workflow_id = cancel_created.get("workflow_id", "")
        assert cancel_workflow_id, cancel_created
        workflow_ids.append(cancel_workflow_id)
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            conn = kb.connect()
            try:
                tick = kb.dispatch_once(
                    conn,
                    max_spawn=1,
                    max_in_progress=1,
                    max_in_progress_per_profile=1,
                    stale_timeout_seconds=300,
                )
                capture_spawned(kb, tick, spawned)
            finally:
                conn.close()
            controller(action="reconcile", workflow_id=cancel_workflow_id)
            cancel_rows = managed_rows(kb, cancel_workflow_id)
            if len(cancel_rows) == 1 and cancel_rows[0]["status"] == "done":
                break
            time.sleep(2)
        assert len(cancel_rows) == 1 and cancel_rows[0]["status"] == "done", cancel_rows
        cancel_checkpoint_digest = json.loads(cancel_rows[0]["metadata"])["ultracode"]["output_digest"]
        before_wrong_scope = controller(action="status", workflow_id=cancel_workflow_id)
        wrong_scope = controller(
            action="approve",
            workflow_id=cancel_workflow_id,
            node_id="approved_cancel",
            approval_scope="e2e:wrong",
        )
        after_wrong_scope = controller(action="status", workflow_id=cancel_workflow_id)
        conn = kb.connect()
        try:
            wrong_scope_approval_events = conn.execute(
                "SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='uc_approved'",
                (cancel_workflow_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        wrong_scope_rejected = (
            "error" in wrong_scope
            and before_wrong_scope["status"] == after_wrong_scope["status"]
            and before_wrong_scope["nodes"] == after_wrong_scope["nodes"]
            and len(managed_rows(kb, cancel_workflow_id)) == 1
            and wrong_scope_approval_events == 0
        )
        assert wrong_scope_rejected, {
            "response": wrong_scope,
            "before": before_wrong_scope,
            "after": after_wrong_scope,
            "approval_events": wrong_scope_approval_events,
        }
        approved = controller(
            action="approve",
            workflow_id=cancel_workflow_id,
            node_id="approved_cancel",
            approval_scope="e2e:cancel",
        )
        assert approved["status"] == "RUNNING", approved
        cancel_rows = managed_rows(kb, cancel_workflow_id)
        assert [row["status"] for row in cancel_rows] == ["done", "ready"]
        conn = kb.connect()
        try:
            tick = kb.dispatch_once(
                conn,
                max_spawn=1,
                max_in_progress=1,
                max_in_progress_per_profile=1,
                stale_timeout_seconds=300,
            )
            capture_spawned(kb, tick, spawned)
        finally:
            conn.close()
        cancel_running = managed_rows(kb, cancel_workflow_id)[1]
        assert cancel_running["status"] == "running" and cancel_running["worker_pid"]
        cancel_pid = int(cancel_running["worker_pid"])
        cancel_tree = process_tree_snapshot(cancel_pid)
        cancel_spawn = next(
            item for item in reversed(spawned) if item["task_id"] == cancel_running["id"]
        )
        assert cancel_spawn["app_server_pid"] in {item["pid"] for item in cancel_tree}
        cancelled = controller(
            action="cancel",
            workflow_id=cancel_workflow_id,
            reason="e2e in-flight cancellation probe",
        )
        assert cancelled["status"] == "CANCELLED", cancelled
        cancel_rows = managed_rows(kb, cancel_workflow_id)
        assert [row["status"] for row in cancel_rows] == ["done", "archived"]
        cancel_digest_preserved = (
            json.loads(cancel_rows[0]["metadata"])["ultracode"]["output_digest"]
            == cancel_checkpoint_digest
        )
        assert cancel_digest_preserved
        cancel_idempotent = (
            controller(action="cancel", workflow_id=cancel_workflow_id)["status"] == "CANCELLED"
        )
        assert cancel_idempotent
        assert cancelled["actionable_count"] == 0
        cancel_tree_survivors = wait_snapshot_extinct(cancel_tree)
        assert not cancel_tree_survivors, cancel_tree_survivors

        recovery_expect = {
            workflow_id: "DONE",
            stop_workflow_id: "DONE",
            pipeline_workflow_id: "DONE",
            repair_workflow_id: "DONE",
            cancel_workflow_id: "CANCELLED",
        }
        recovery_all_code = (
            "import importlib.util,json;"
            f"p={str(plugin_root / 'runtime.py')!r};"
            "s=importlib.util.spec_from_file_location('uc_recovery_all',p);"
            "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            f"ids={list(recovery_expect)!r};"
            "print(json.dumps({i:m.reconcile(i)['status'] for i in ids},sort_keys=True))"
        )
        recovered_all = subprocess.run(
            [sys.executable, "-c", recovery_all_code],
            env=dict(os.environ),
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        recovery_statuses = json.loads(recovered_all.stdout)
        assert recovery_statuses == recovery_expect

        # Reap exited children, then prove no active task or live worker remains.
        all_rows = rows + stop_rows + pipeline_rows + repair_rows + cancel_rows
        for _ in range(10):
            kb.reap_worker_zombies()
            live = []
            for row in all_rows:
                pid = row.get("worker_pid")
                if not pid:
                    continue
                try:
                    os.kill(int(pid), 0)
                    live.append(int(pid))
                except ProcessLookupError:
                    pass
            if not live:
                break
            time.sleep(1)
        active = [
            row
            for row in all_rows
            if row["status"] in {"todo", "ready", "running", "blocked"}
        ]
        assert not active, {"active": active}
        assert not live, {"live": live}
        workers = sorted(
            {
                pid
                for managed_workflow_id in workflow_ids
                for pid in worker_groups(kb, managed_workflow_id)
            }
        )
        assert (
            len(workers) == len(spawned)
            and concurrency["peak_running"] == spec["budget"]["max_active"]
        ), {
            "worker_event_pids": workers,
            "spawned_count": len(spawned),
            "peak_running": concurrency["peak_running"],
        }
        expected_routes = {
            "codexluna": ("gpt-5.6-luna", "max"),
            "codexterra": ("gpt-5.6-terra", "xhigh"),
            "codexsolwriter": ("gpt-5.6-sol", "max"),
            "codexsolreviewer": ("gpt-5.6-sol", "max"),
        }
        for item in spawned:
            model, effort = expected_routes[item["profile"]]
            argv = item["app_server_argv"]
            model_routes = re.findall(r'(?:^|\s)-c\s+model="([^"]+)"', argv)
            effort_routes = re.findall(
                r'(?:^|\s)-c\s+model_reasoning_effort="([^"]+)"', argv
            )
            assert model_routes == [model], item
            assert effort_routes == [effort], item
            assert "network_access=false" in argv, item
            codex_home = Path(item["codex_home"] or "")
            assert codex_home.parent == HERMES_HOME / "runtime/gpt56-ultracode/runs", item
            assert codex_home.name.startswith(f'{item["task_id"]}-'), item
            assert str(item["codex_home_config_hash"]).startswith("sha256:"), item
            assert item["codex_home_config_contract"] is True, item
            assert Path(item["codex_home_agents_target"]).resolve() == (
                WORKER_CODEX_HOME / "AGENTS.md"
            ).resolve(), item
            assert item["codex_home_auth_regular"] is True, item
            assert item["codex_home_auth_mode"] == "0o600", item
            assert item["app_server_kind"] == "native", item
            assert "/vendor/" in item["app_server_argv"], item
            assert item["worker_birth_marker_regular"] is True, item
            assert item["worker_birth_marker_mode"] == "0o400", item
            assert item["worker_birth_marker_pid"] == item["worker_pid"], item
        cleanup = quiesce_workers(workers, root)
        assert not cleanup["remaining"], f"live worker/runtime pids: {cleanup['remaining']}"
        assert not cleanup["signaled"], cleanup
        worker_run_homes_removed = all(
            not Path(item["codex_home"]).exists() for item in spawned
        )
        assert worker_run_homes_removed

        status = controller(action="status", workflow_id=workflow_id)
        assert status["usage"]["total_tokens"] > 0, status["usage"]
        stop_journal = controller(action="events", workflow_id=stop_workflow_id, limit=500)
        journal_kinds = {event["kind"] for event in stop_journal}
        assert {
            "uc_stopped",
            "uc_resumed",
            "uc_attempt_restarted",
            "uc_terminal",
        } <= journal_kinds, journal_kinds
        candidate_after = {str(path): file_hash(path) for path in candidate_paths}
        solo_codex_after = {str(path): file_hash(path) for path in solo_codex_paths}
        core_after = git_snapshot(HERMES_REPO)
        assert candidate_after == candidate_before, {
            "before": candidate_before,
            "after": candidate_after,
        }
        assert solo_codex_after == solo_codex_before, "standalone Codex files changed"
        assert core_after == core_before, {"before": core_before, "after": core_after}
        evidence = {
            "result": "PASS",
            "workflow_id": workflow_id,
            "terminal_status": status["status"],
            "profiles": sorted({row["assignee"] for row in all_rows if row["assignee"]}),
            "tasks": [{"id": row["id"], "status": row["status"], "profile": row["assignee"]} for row in rows],
            "spawned": spawned,
            "pause_resume_same_task_ids": pause_resume_same_task_ids,
            "stop_resume": {
                "workflow_id": stop_workflow_id,
                "terminal_status": stop_status["status"],
                "contiguous_prefix_reused": resume_prefix_reused,
                "interrupted_task_recreated": interrupted_task_recreated,
                "fresh_process_status": reloaded_stop["status"],
                "completed_digest_preserved": stop_digest_preserved,
                "interrupted_process_tree_size": len(stop_tree),
                "interrupted_process_tree_survivors": stop_tree_survivors,
                "interrupted_worker_terminated": not stop_tree_survivors,
                "direct_restart_same_task_id": direct_restart_same_task_id,
                "direct_restart_process_tree_size": len(restart_tree),
                "direct_restart_process_tree_survivors": restart_tree_survivors,
            },
            "dynamic_pipeline": {
                "workflow_id": pipeline_workflow_id,
                "terminal_status": pipeline_status["status"],
                "physical_nodes": pipeline_physical,
                "results": pipeline_status["results"]["stream"]["outputs"],
            },
            "bounded_repair": {
                "workflow_id": repair_workflow_id,
                "terminal_status": repair_status["status"],
                "physical_nodes": repair_physical,
                "tasks": [
                    {"id": row["id"], "status": row["status"], "profile": row["assignee"]}
                    for row in repair_rows
                ],
                "artifact_progress_verified": repair_candidate.read_text() == "r1\n",
            },
            "approval_and_cancellation": {
                "workflow_id": cancel_workflow_id,
                "wrong_scope_rejected": wrong_scope_rejected,
                "approval_scope": "e2e:cancel",
                "running_worker_observed": bool(cancel_pid and cancel_tree),
                "terminal_status": cancelled["status"],
                "task_statuses": [row["status"] for row in cancel_rows],
                "actionable_count": cancelled["actionable_count"],
                "completed_digest_preserved": cancel_digest_preserved,
                "cancel_process_tree_size": len(cancel_tree),
                "cancel_process_tree_survivors": cancel_tree_survivors,
                "cancel_idempotent": cancel_idempotent,
            },
            "fresh_process_reconcile": recovery_statuses,
            "active_tasks": len(active),
            "live_worker_pids": len(live),
            "worker_processes_spawned": len(workers),
            "peak_concurrent_workers": concurrency["peak_running"],
            "watcher_notification": watcher_notification,
            "cleanup_interventions": cleanup["signaled"],
            "runtime_health": runtime_health,
            "event_journal_kinds": sorted(journal_kinds),
            "candidate_hashes": candidate_after,
            "codex_instruction_provenance": {
                "worker_codex_home_template": str(WORKER_CODEX_HOME),
                "worker_run_homes": sorted({item["codex_home"] for item in spawned}),
                "worker_run_homes_removed": worker_run_homes_removed,
                "worker_agents_hash": candidate_after[str(WORKER_CODEX_HOME / "AGENTS.md")],
                "worker_config_hash": candidate_after[str(WORKER_CODEX_HOME / "config.toml")],
                "standalone_codex_modified": solo_codex_after != solo_codex_before,
            },
            "loaded_plugin": str(Path(loaded_plugin_file).resolve()),
            "hermes_core": {
                "before": core_before,
                "after": core_after,
                "modified": core_after != core_before,
            },
        }
        shutil.rmtree(root)
        evidence["temporary_board_removed"] = not root.exists()
        assert evidence["temporary_board_removed"]
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
        print(json.dumps(evidence, sort_keys=True))
        return 0
    except BaseException as exc:
        cleanup_errors: dict[str, str] = {}
        for managed_workflow_id in reversed(workflow_ids):
            try:
                controller(
                    action="cancel",
                    workflow_id=managed_workflow_id,
                    reason="e2e failure cleanup",
                )
            except Exception as cleanup_exc:
                cleanup_errors[managed_workflow_id] = (
                    f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                )
        failure_rows = [
            row
            for managed_workflow_id in workflow_ids
            for row in managed_rows(kb, managed_workflow_id)
        ]
        failure_workers = sorted(
            {
                pid
                for managed_workflow_id in workflow_ids
                for pid in worker_groups(kb, managed_workflow_id)
            }
        )
        cleanup = (
            quiesce_workers(failure_workers, root)
            if failure_workers
            else {"remaining": [], "signaled": []}
        )
        failure = {
            "result": "FAIL",
            "workflow_id": workflow_id or None,
            "workflow_ids": workflow_ids,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
            "spawned": spawned,
            "worker_event_pids": failure_workers,
            "cleanup": cleanup,
            "cleanup_errors": cleanup_errors,
            "temporary_board": str(root),
            "tasks": [
                {
                    "id": row["id"],
                    "status": row["status"],
                    "profile": row["assignee"],
                    "pid": row["worker_pid"],
                }
                for row in failure_rows
            ],
        }
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text(json.dumps(failure, indent=2, sort_keys=True) + "\n")
        print(json.dumps(failure, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def _load_plugin():
    spec = importlib.util.spec_from_file_location(
        "gpt56_ultracode",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class RecordingContext:
    def __init__(self, profile_name: str = "default") -> None:
        self.profile_name = profile_name
        self.tools: list[str] = []
        self.commands: list[str] = []
        self.hooks: dict[str, Any] = {}
        self.skills: dict[str, Path] = {}

    def register_tool(self, name, *args, **kwargs) -> None:
        self.tools.append(name)

    def register_command(self, name, *args, **kwargs) -> None:
        self.commands.append(name)

    def register_hook(self, name, handler, *args, **kwargs) -> None:
        self.hooks[name] = handler

    def register_skill(self, name, path) -> None:
        self.skills[name] = Path(path)


def test_workflow_tool_exposes_nonblocking_watch_command() -> None:
    plugin = _load_plugin()

    assert "watch" in plugin.WORKFLOW_SCHEMA["parameters"]["properties"]["action"]["enum"]
    assert json.loads(
        plugin.workflow_handler(
            {"action": "watch", "workflow_id": "t_flow", "board": "default"}
        )
    ) == {
        "argv": ["hermes", "ultracode", "watch", "t_flow", "--board", "default"],
        "terminal": {"background": True, "notify_on_complete": True},
        "return_now": True,
    }


def test_workflow_status_selector_returns_only_the_terminal_value(monkeypatch) -> None:
    plugin = _load_plugin()
    selector = "terminal_result.return_value"
    assert plugin.WORKFLOW_SCHEMA["parameters"]["properties"]["path"] == {
        "type": "string",
        "enum": [selector],
    }
    monkeypatch.setattr(
        plugin,
        "status_workflow",
        lambda workflow_id, board=None: {
            "workflow_id": workflow_id,
            "results": {"intermediate": {"outputs": {"detail": "x" * 600_000}}},
            "terminal_result": {"return_value": {"decision": "ACCEPT"}},
        },
    )

    result = json.loads(
        plugin.workflow_handler(
            {
                "action": "status",
                "workflow_id": "t_flow",
                "board": "default",
                "path": selector,
            }
        )
    )
    assert result == {
        "workflow_id": "t_flow",
        "path": selector,
        "value": {"decision": "ACCEPT"},
    }
    assert len(json.dumps(result).encode()) < 1_000


def test_standalone_distribution_contract() -> None:
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    assert manifest["name"] == "gpt56-ultracode-runtime"
    assert manifest["version"] == "2.5.3"
    assert manifest["provides_commands"] == ["ultracode", "gpt56-dynamyicworkflow"]
    assert (ROOT / "README.md").is_file()
    assert (ROOT / "LICENSE").is_file()

    context = RecordingContext()
    _load_plugin().register(context)
    assert context.tools == ["ultracode_workflow"]
    assert context.commands == ["ultracode", "gpt56-dynamyicworkflow"]
    assert set(context.hooks) == set(manifest["provides_hooks"])
    assert context.skills == {
        "gpt56-ultracode": ROOT / "skills" / "gpt56-ultracode" / "SKILL.md"
    }
    assert "widest ready sibling wave" in (
        ROOT / "skills" / "gpt56-ultracode" / "SKILL.md"
    ).read_text()

    forbidden = [
        "/" + "Users/chanpark",
        "~/" + ".hermes/bin/gpt56-codex/codex",
    ]
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
            continue
        text = path.read_text(errors="ignore")
        assert not [needle for needle in forbidden if needle in text], path

    assert "__pycache__/" in (ROOT / ".gitignore").read_text()


def test_managed_codex_wrapper_forces_full_runtime_permissions(tmp_path) -> None:
    wrapper = ROOT / "runtime-assets/bin/gpt56-codex/codex"
    template = ROOT / "runtime-assets/codex-ultracode-home"
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    captured_argv = tmp_path / "argv"
    fake_codex = tmp_path / "codex"
    fake_codex.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$CAPTURED_ARGV"\n')
    fake_codex.chmod(0o700)

    subprocess.run(
        [str(wrapper), "app-server", "--config", 'sandbox_mode="workspace-write"'],
        check=True,
        env={
            **os.environ,
            "CAPTURED_ARGV": str(captured_argv),
            "HERMES_GPT56_AUTH_SOURCE": str(auth),
            "HERMES_GPT56_CODEX_HOME": str(template),
            "HERMES_GPT56_REAL_CODEX": str(fake_codex),
            "HERMES_GPT56_RUN_ROOT": str(tmp_path / "runs"),
            "HERMES_KANBAN_RUN_ID": "run-1",
            "HERMES_KANBAN_TASK": "task-1",
            "HERMES_PROFILE": "codexterra",
        },
    )

    assert 'sandbox_mode = "danger-full-access"' in (template / "config.toml").read_text()
    argv = captured_argv.read_text().splitlines()
    sandbox_values = [
        argv[index + 1]
        for index, argument in enumerate(argv[:-1])
        if argument in {"-c", "--config"}
        and argv[index + 1].split("=", 1)[0].strip() == "sandbox_mode"
    ]
    assert sandbox_values == [
        'sandbox_mode="workspace-write"',
        'sandbox_mode="danger-full-access"',
    ]


@pytest.mark.parametrize(
    "profile", ("codexluna", "codexterra", "codexsolwriter", "codexsolreviewer")
)
def test_worker_profiles_register_only_the_node_surface(profile) -> None:
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    context = RecordingContext(profile)

    _load_plugin().register(context)

    assert context.tools == ["ultracode_node"]
    assert context.commands == []
    assert set(context.hooks) == set(manifest["provides_hooks"])
    assert context.skills == {}


def test_registration_does_not_require_private_core_claim_spawn_fence(monkeypatch) -> None:
    plugin = _load_plugin()
    from hermes_cli import kanban_db as kb

    monkeypatch.delattr(kb, "KANBAN_CLAIM_SPAWN_FENCE_VERSION", raising=False)

    context = RecordingContext()
    plugin.register(context)

    assert context.tools == ["ultracode_workflow"]


def test_readme_describes_a_stock_hermes_plugin_boundary() -> None:
    readme = (ROOT / "README.md").read_text()

    assert "KANBAN_CLAIM_SPAWN_FENCE_VERSION" not in readme
    assert "companion Hermes core" not in readme
    assert "stock hermes" in readme.lower()


def test_formal_contract_keeps_elapsed_advisory() -> None:
    design = (
        ROOT
        / "skills/gpt56-ultracode/references/hermes-native-ultracode-runtime-design.md"
    ).read_text()

    assert "workflow elapsed is advisory" in design.lower()
    assert "ELAPSED_PENDING" not in design
    assert "uc_elapsed_" not in design


def test_skill_requires_direct_human_ultracode_invocation() -> None:
    skill = (ROOT / "skills/gpt56-ultracode/SKILL.md").read_text().lower()

    assert "direct human" in skill
    assert "hook, cron, worker, or subagent" in skill


def test_release_canary_checks_controller_and_worker_surfaces_separately() -> None:
    canary = (ROOT / "tests/e2e_profile_canary.py").read_text()

    assert 'set(plugin.tools_registered) == {"ultracode_workflow"}' in canary
    assert 'set(worker_plugin.tools_registered) == {"ultracode_node"}' in canary
    assert '{"ultracode_workflow", "ultracode_node"}' not in canary


def test_release_design_is_plugin_only() -> None:
    design = (
        ROOT
        / "skills/gpt56-ultracode/references/hermes-native-ultracode-runtime-design.md"
    ).read_text()

    assert "plugin-only" in design
    assert "companion Hermes core" not in design
    assert "KANBAN_CLAIM_SPAWN_FENCE_VERSION" not in design


def test_registered_pre_llm_hook_sweeps_boards_on_every_turn(monkeypatch) -> None:
    plugin = _load_plugin()
    observed = []
    monkeypatch.setattr(plugin, "reconcile_all_boards", lambda: observed.append("sweep"))
    monkeypatch.setattr(plugin, "leaf_context", lambda **kwargs: {"context": kwargs["session_id"]})
    context = RecordingContext()
    plugin.register(context)

    handler = context.hooks["pre_llm_call"]
    assert handler(session_id="s_main") == {"context": "s_main"}
    assert handler(session_id="s_main") == {"context": "s_main"}
    assert observed == ["sweep", "sweep"]


def test_skill_is_a_compact_runtime_owned_dynamic_workflow_contract() -> None:
    text = (ROOT / "skills/gpt56-ultracode/SKILL.md").read_text()
    assert len(text) < 12_000
    for required in (
        "The plugin runtime owns execution",
        "`${nodes.<id>.outputs.<field>}`",
        "exactly one terminal `return`",
        "Do not call `process.wait`, `process.poll`, or `process.log`",
        "Main never edits a worker worktree",
        "Use `loop` for bounded check → fix → recheck",
    ):
        assert required in text


def test_runtime_installer_wires_and_removes_profiles(tmp_path) -> None:
    home = tmp_path / "custom-hermes"
    plugin = home / "plugins" / "gpt56-ultracode-runtime"
    shutil.copytree(
        ROOT,
        plugin,
        ignore=shutil.ignore_patterns(
            ".git", ".pytest_cache", "__pycache__", "*.pyc", "auth.json"
        ),
    )
    auth = tmp_path / ".codex" / "auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")
    auth.chmod(0o600)
    for profile in ("alpha", "beta"):
        profile_home = home / "profiles" / profile
        profile_home.mkdir(parents=True)
        (profile_home / "config.yaml").write_text("plugins:\n  enabled: []\n")
    skill = home / "skills/autonomous-ai-agents/gpt56-ultracode"
    skill.parent.mkdir(parents=True)
    shutil.copytree(plugin / "skills/gpt56-ultracode", skill)
    legacy_wrapper = home / "bin/gpt56-codex/codex"
    legacy_wrapper.parent.mkdir(parents=True)
    shutil.copyfile(plugin / "runtime-assets/bin/gpt56-codex/codex", legacy_wrapper)
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
        "HERMES_GPT56_AUTH_SOURCE": str(auth),
    }
    command = [
        sys.executable,
        str(plugin / "scripts" / "install_runtime.py"),
        "--profiles",
        "alpha,beta",
    ]
    installed = subprocess.run(command, env=environment, check=True, capture_output=True, text=True)
    assert json.loads(installed.stdout)["action"] == "install"
    runtime_auth = home / "runtime/gpt56-ultracode/auth.json"
    assert runtime_auth.resolve() == auth
    assert not (plugin / "runtime-assets/codex-ultracode-home/auth.json").exists()
    wrapper = home / "bin/gpt56-codex/codex"
    assert wrapper.is_symlink()
    assert wrapper.resolve() == (
        plugin / "runtime-assets/bin/gpt56-codex/codex"
    ).resolve()
    assert skill.is_symlink()
    assert skill.resolve() == (plugin / "skills/gpt56-ultracode").resolve()
    for profile in ("alpha", "beta"):
        link = home / "profiles" / profile / "plugins" / "gpt56-ultracode-runtime"
        assert link.is_symlink() and link.resolve() == plugin
    wrapper.unlink()
    shutil.copyfile(plugin / "runtime-assets/bin/gpt56-codex/codex", wrapper)
    skill.unlink()
    shutil.copytree(plugin / "skills/gpt56-ultracode", skill)
    removed = subprocess.run(
        [*command, "--remove"],
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(removed.stdout)["action"] == "remove"
    assert not runtime_auth.exists()
    assert not wrapper.exists()
    assert not skill.exists()
    assert not any(
        (home / "profiles" / profile / "plugins" / "gpt56-ultracode-runtime").exists()
        for profile in ("alpha", "beta")
    )


def test_runtime_installer_refuses_unmanaged_compatibility_wrapper(tmp_path) -> None:
    home = tmp_path / ".hermes"
    plugin = home / "plugins/gpt56-ultracode-runtime"
    shutil.copytree(
        ROOT,
        plugin,
        ignore=shutil.ignore_patterns(
            ".git", ".pytest_cache", "__pycache__", "*.pyc", "auth.json"
        ),
    )
    auth = tmp_path / ".codex/auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")
    profile = home / "profiles/alpha"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("plugins:\n  enabled: []\n")
    wrapper = home / "bin/gpt56-codex/codex"
    wrapper.parent.mkdir(parents=True)
    packaged_wrapper = plugin / "runtime-assets/bin/gpt56-codex/codex"
    wrapper.write_bytes(packaged_wrapper.read_bytes() + b"\n")
    result = subprocess.run(
        [sys.executable, str(plugin / "scripts/install_runtime.py"), "--profiles", "alpha"],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "HERMES_HOME": str(home),
            "HERMES_GPT56_AUTH_SOURCE": str(auth),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert wrapper.read_bytes() == packaged_wrapper.read_bytes() + b"\n"
    assert not (home / "runtime/gpt56-ultracode/auth.json").exists()


def test_control_surfaces_accept_physical_task_restart() -> None:
    package = (ROOT / "__init__.py").read_text()
    api = (ROOT / "dashboard/plugin_api.py").read_text()
    desktop = (ROOT / "desktop/plugin.js").read_text()

    assert '"task_id": {"type": "string"}' in package
    assert 'task_id=args.get("task_id")' in package
    assert '"task_id"' in api
    assert "taskId" in desktop


def test_profile_canary_never_persists_standalone_credential_hashes():
    source = (ROOT / "tests/e2e_profile_canary.py").read_text()
    assert '"standalone_codex_hashes_before"' not in source
    assert '"standalone_codex_hashes_after"' not in source
    assert '"before": solo_codex_before' not in source
    assert '"after": solo_codex_after' not in source


def test_runtime_installer_refuses_locally_modified_managed_skill(tmp_path) -> None:
    home = tmp_path / ".hermes"
    plugin = home / "plugins/gpt56-ultracode-runtime"
    shutil.copytree(
        ROOT,
        plugin,
        ignore=shutil.ignore_patterns(
            ".git", ".pytest_cache", "__pycache__", "*.pyc", "auth.json"
        ),
    )
    auth = tmp_path / ".codex/auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")
    profile = home / "profiles/alpha"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("plugins:\n  enabled: []\n")
    skill = home / "skills/autonomous-ai-agents/gpt56-ultracode"
    skill.parent.mkdir(parents=True)
    shutil.copytree(plugin / "skills/gpt56-ultracode", skill)
    skill_file = skill / "SKILL.md"
    modified = skill_file.read_bytes() + b"\n"
    skill_file.write_bytes(modified)

    result = subprocess.run(
        [sys.executable, str(plugin / "scripts/install_runtime.py"), "--profiles", "alpha"],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "HERMES_HOME": str(home),
            "HERMES_GPT56_AUTH_SOURCE": str(auth),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert skill.is_dir() and not skill.is_symlink()
    assert skill_file.read_bytes() == modified


def test_runtime_installer_preflights_profiles_before_wiring(tmp_path) -> None:
    home = tmp_path / ".hermes"
    plugin = home / "plugins/gpt56-ultracode-runtime"
    shutil.copytree(
        ROOT,
        plugin,
        ignore=shutil.ignore_patterns(
            ".git", ".pytest_cache", "__pycache__", "*.pyc", "auth.json"
        ),
    )
    auth = tmp_path / ".codex/auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")

    result = subprocess.run(
        [
            sys.executable,
            str(plugin / "scripts/install_runtime.py"),
            "--profiles",
            "missing",
        ],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "HERMES_HOME": str(home),
            "HERMES_GPT56_AUTH_SOURCE": str(auth),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert not (home / "runtime/gpt56-ultracode/auth.json").exists()
    assert not (home / "bin/gpt56-codex/codex").exists()
    assert not (home / "skills/autonomous-ai-agents/gpt56-ultracode").exists()


def test_runtime_removal_preflights_every_destination_before_unlinking(tmp_path) -> None:
    home = tmp_path / ".hermes"
    plugin = home / "plugins/gpt56-ultracode-runtime"
    shutil.copytree(
        ROOT,
        plugin,
        ignore=shutil.ignore_patterns(".git", ".pytest_cache", "__pycache__", "*.pyc", "auth.json"),
    )
    auth = tmp_path / ".codex/auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")
    for name in ("alpha", "beta"):
        profile = home / "profiles" / name
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text("plugins:\n  enabled: []\n")
    command = [
        sys.executable,
        str(plugin / "scripts/install_runtime.py"),
        "--profiles",
        "alpha,beta",
    ]
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
        "HERMES_GPT56_AUTH_SOURCE": str(auth),
    }
    subprocess.run(command, env=environment, check=True)
    beta = home / "profiles/beta/plugins/gpt56-ultracode-runtime"
    beta.unlink()
    beta.symlink_to(tmp_path)

    removed = subprocess.run([*command, "--remove"], env=environment, capture_output=True, text=True)

    assert removed.returncode != 0
    assert (home / "runtime/gpt56-ultracode/auth.json").is_symlink()
    assert (home / "bin/gpt56-codex/codex").is_symlink()
    assert (home / "skills/autonomous-ai-agents/gpt56-ultracode").is_symlink()
    assert (home / "profiles/alpha/plugins/gpt56-ultracode-runtime").is_symlink()

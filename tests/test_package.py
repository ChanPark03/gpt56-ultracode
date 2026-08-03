from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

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
    def __init__(self) -> None:
        self.tools: list[str] = []
        self.commands: list[str] = []
        self.hooks: list[str] = []
        self.skills: dict[str, Path] = {}

    def register_tool(self, name, *args, **kwargs) -> None:
        self.tools.append(name)

    def register_command(self, name, *args, **kwargs) -> None:
        self.commands.append(name)

    def register_hook(self, name, *args, **kwargs) -> None:
        self.hooks.append(name)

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
        "argv": ["hermes", "ultracode", "watch", "t_flow", "--board", "default"]
    }


def test_standalone_distribution_contract() -> None:
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    assert manifest["name"] == "gpt56-ultracode-runtime"
    assert manifest["version"] == "2.3.0"
    assert manifest["provides_commands"] == ["ultracode", "gpt56-dynamyicworkflow"]
    assert (ROOT / "README.md").is_file()
    assert (ROOT / "LICENSE").is_file()

    context = RecordingContext()
    _load_plugin().register(context)
    assert context.tools == ["ultracode_workflow", "ultracode_node"]
    assert context.commands == ["ultracode", "gpt56-dynamyicworkflow"]
    assert set(context.hooks) == set(manifest["provides_hooks"])
    assert context.skills == {
        "gpt56-ultracode": ROOT / "skills" / "gpt56-ultracode" / "SKILL.md"
    }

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


def test_runtime_installer_wires_and_removes_profiles(tmp_path) -> None:
    home = tmp_path / ".hermes"
    plugin = home / "plugins" / "gpt56-ultracode-runtime"
    shutil.copytree(
        ROOT,
        plugin,
        ignore=shutil.ignore_patterns(".git", ".pytest_cache", "__pycache__", "*.pyc"),
    )
    auth = tmp_path / ".codex" / "auth.json"
    auth.parent.mkdir()
    auth.write_text("{}")
    auth.chmod(0o600)
    for profile in ("alpha", "beta"):
        profile_home = home / "profiles" / profile
        profile_home.mkdir(parents=True)
        (profile_home / "config.yaml").write_text("plugins:\n  enabled: []\n")
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
    }
    command = [
        sys.executable,
        str(plugin / "scripts" / "install_runtime.py"),
        "--profiles",
        "alpha,beta",
    ]
    installed = subprocess.run(command, env=environment, check=True, capture_output=True, text=True)
    assert json.loads(installed.stdout)["action"] == "install"
    assert (plugin / "runtime-assets/codex-ultracode-home/auth.json").resolve() == auth
    for profile in ("alpha", "beta"):
        link = home / "profiles" / profile / "plugins" / "gpt56-ultracode-runtime"
        assert link.is_symlink() and link.resolve() == plugin
    removed = subprocess.run(
        [*command, "--remove"],
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(removed.stdout)["action"] == "remove"
    assert not (plugin / "runtime-assets/codex-ultracode-home/auth.json").exists()
    assert not any(
        (home / "profiles" / profile / "plugins" / "gpt56-ultracode-runtime").exists()
        for profile in ("alpha", "beta")
    )

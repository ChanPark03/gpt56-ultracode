from __future__ import annotations

import importlib.util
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


def test_standalone_distribution_contract() -> None:
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    assert manifest["name"] == "gpt56-ultracode"
    assert manifest["version"] == "0.1.0-beta.1"
    assert manifest["provides_commands"] == ["ultracode"]
    assert (ROOT / "README.md").is_file()
    assert (ROOT / "LICENSE").is_file()

    context = RecordingContext()
    _load_plugin().register(context)
    assert context.tools == ["ultracode_workflow", "ultracode_node"]
    assert context.commands == ["ultracode"]
    assert context.skills == {
        "gpt56-ultracode": ROOT / "skills" / "gpt56-ultracode" / "SKILL.md"
    }

    forbidden = [
        "/" + "Users/chanpark",
        "~/" + ".hermes/bin/gpt56-codex/codex",
        "gpt56-" + "dynamyicworkflow",
    ]
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
            continue
        text = path.read_text(errors="ignore")
        assert not [needle for needle in forbidden if needle in text], path

    assert "__pycache__/" in (ROOT / ".gitignore").read_text()

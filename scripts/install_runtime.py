#!/usr/bin/env python3
"""Provision and remove source-contained Ultracode worker runtime links."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

PLUGIN_NAME = "gpt56-ultracode-runtime"
DEFAULT_PROFILES = "codexluna,codexterra,codexsolwriter,codexsolreviewer"
PROFILE_RE = re.compile(r"[A-Za-z0-9_.-]+")


def _replace_symlink(path: Path, target: Path) -> None:
    if path.is_symlink():
        if path.resolve() == target.resolve():
            return
        raise RuntimeError(f"refusing to replace symlink with another target: {path}")
    if path.exists():
        raise RuntimeError(f"refusing to replace existing path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.symlink_to(target)
    os.replace(temporary, path)


def _owned_unlink(path: Path, target: Path) -> bool:
    if not path.is_symlink() or path.resolve() != target.resolve():
        return False
    path.unlink()
    return True


def _replace_managed_wrapper(path: Path, target: Path) -> None:
    if path.is_file() and not path.is_symlink():
        text = path.read_text(errors="ignore")
        if "gpt56-codex:" not in text or "HERMES_GPT56_CODEX_HOME" not in text:
            raise RuntimeError(f"refusing to replace unmanaged wrapper: {path}")
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.symlink_to(target)
        os.replace(temporary, path)
        return
    _replace_symlink(path, target)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profiles", default=DEFAULT_PROFILES)
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()

    plugin_root = Path(__file__).resolve().parents[1]
    default_home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    profiles_root = Path.home() / ".hermes" / "profiles"
    template = plugin_root / "runtime-assets/codex-ultracode-home"
    auth_source = Path(
        os.environ.get("HERMES_GPT56_AUTH_SOURCE") or Path.home() / ".codex" / "auth.json"
    ).expanduser()
    auth_link = template / "auth.json"
    wrapper_source = plugin_root / "runtime-assets/bin/gpt56-codex/codex"
    wrapper_link = default_home / "bin/gpt56-codex/codex"
    profiles = [value.strip() for value in args.profiles.split(",") if value.strip()]
    if not profiles or any(PROFILE_RE.fullmatch(value) is None for value in profiles):
        raise RuntimeError("profile names must contain only letters, digits, dot, underscore, or dash")

    changed: list[str] = []
    if args.remove:
        if _owned_unlink(auth_link, auth_source):
            changed.append(str(auth_link))
        if _owned_unlink(wrapper_link, wrapper_source):
            changed.append(str(wrapper_link))
        for profile in profiles:
            link = profiles_root / profile / "plugins" / PLUGIN_NAME
            if _owned_unlink(link, plugin_root):
                changed.append(str(link))
        print(json.dumps({"action": "remove", "changed": changed}, sort_keys=True))
        return 0

    if not auth_source.is_file():
        raise RuntimeError(f"Codex auth file is missing: {auth_source}")
    if not (template / "AGENTS.md").is_file() or not (template / "config.toml").is_file():
        raise RuntimeError("source-contained worker template is incomplete")
    _replace_symlink(auth_link, auth_source)
    changed.append(str(auth_link))
    _replace_managed_wrapper(wrapper_link, wrapper_source)
    changed.append(str(wrapper_link))
    for profile in profiles:
        profile_home = profiles_root / profile
        if not (profile_home / "config.yaml").is_file():
            raise RuntimeError(f"Hermes profile is missing: {profile}")
        link = profile_home / "plugins" / PLUGIN_NAME
        _replace_symlink(link, plugin_root)
        changed.append(str(link))
    print(
        json.dumps(
            {
                "action": "install",
                "default_home": str(default_home),
                "plugin_root": str(plugin_root),
                "profiles": profiles,
                "changed": changed,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

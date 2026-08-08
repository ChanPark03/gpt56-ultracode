#!/usr/bin/env python3
"""Provision and remove source-contained Ultracode worker runtime links."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
from pathlib import Path

PLUGIN_NAME = "gpt56-ultracode-runtime"
DEFAULT_PROFILES = "codexluna,codexterra,codexsolwriter,codexsolreviewer"
PROFILE_RE = re.compile(r"[A-Za-z0-9_.-]+")
LEGACY_SKILL_DIGESTS = {
    Path("SKILL.md"): "5bb95c6af27d725690063e8291a4800fa94f200eeb4180e9a06d49fb91468ed8",
    Path("references"): None,
    Path("references/claude-code-ultracode-runtime.md"): (
        "2a94d83492c6856c773037ce7b74fd657028ce926332a4bd597e545cc2794a39"
    ),
    Path("references/hermes-native-ultracode-runtime-design.md"): (
        "6930944fd3f093848549085fa830aa3c93ef61e69fd979ffaeedac0d058490f6"
    ),
}


def _preflight_symlink(path: Path, target: Path) -> None:
    if path.is_symlink():
        if path.resolve() == target.resolve():
            return
        raise RuntimeError(f"refusing to replace symlink with another target: {path}")
    if path.exists():
        raise RuntimeError(f"refusing to replace existing path: {path}")


def _replace_symlink(path: Path, target: Path) -> None:
    _preflight_symlink(path, target)
    if path.is_symlink():
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.symlink_to(target)
    os.replace(temporary, path)


def _owned_unlink(path: Path, target: Path) -> bool:
    if not path.is_symlink() or path.resolve() != target.resolve():
        return False
    path.unlink()
    return True


def _is_exact_managed_copy(path: Path, target: Path) -> bool:
    if path.is_symlink() or target.is_symlink():
        return False
    if path.is_file() and target.is_file():
        return path.read_bytes() == target.read_bytes()
    if not path.is_dir() or not target.is_dir():
        return False

    def digests(root: Path) -> dict[Path, str | None] | None:
        if any(item.is_symlink() for item in root.rglob("*")):
            return None
        return {
            item.relative_to(root): (
                hashlib.sha256(item.read_bytes()).hexdigest() if item.is_file() else None
            )
            for item in root.rglob("*")
        }

    actual = digests(path)
    expected = digests(target)
    return actual is not None and (actual == expected or actual == LEGACY_SKILL_DIGESTS)


def _remove_managed_copy(path: Path, target: Path) -> bool:
    if _owned_unlink(path, target):
        return True
    if not _is_exact_managed_copy(path, target):
        return False
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    return True


def _preflight_remove(path: Path, target: Path, *, allow_copy: bool = False) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() and path.resolve() == target.resolve():
        return
    if allow_copy and _is_exact_managed_copy(path, target):
        return
    raise RuntimeError(f"refusing to remove unmanaged path: {path}")


def _preflight_managed_wrapper(path: Path, target: Path) -> None:
    if path.is_file() and not path.is_symlink():
        if not _is_exact_managed_copy(path, target):
            raise RuntimeError(f"refusing to replace unmanaged wrapper: {path}")
        return
    _preflight_symlink(path, target)


def _replace_managed_wrapper(path: Path, target: Path) -> None:
    _preflight_managed_wrapper(path, target)
    if path.is_file() and not path.is_symlink():
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.symlink_to(target)
        os.replace(temporary, path)
        return
    _replace_symlink(path, target)


def _preflight_managed_skill(path: Path, target: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        if not _is_exact_managed_copy(path, target):
            raise RuntimeError(f"refusing to replace unmanaged skill directory: {path}")
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        backup = path.with_name(f".{path.name}.{os.getpid()}.old")
        if temporary.exists() or temporary.is_symlink() or backup.exists():
            raise RuntimeError(f"managed skill migration path already exists: {path}")
        return
    _preflight_symlink(path, target)


def _replace_managed_skill(path: Path, target: Path) -> None:
    _preflight_managed_skill(path, target)
    if path.is_dir() and not path.is_symlink():
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        backup = path.with_name(f".{path.name}.{os.getpid()}.old")
        temporary.symlink_to(target)
        os.replace(path, backup)
        try:
            os.replace(temporary, path)
        except Exception:
            os.replace(backup, path)
            temporary.unlink(missing_ok=True)
            raise
        shutil.rmtree(backup)
        return
    _replace_symlink(path, target)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profiles", default=DEFAULT_PROFILES)
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()

    plugin_root = Path(__file__).resolve().parents[1]
    default_home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    if default_home.parent.name == "profiles":
        default_home = default_home.parent.parent
    profiles_root = default_home / "profiles"
    template = plugin_root / "runtime-assets/codex-ultracode-home"
    auth_source = Path(
        os.environ.get("HERMES_GPT56_AUTH_SOURCE") or Path.home() / ".codex" / "auth.json"
    ).expanduser()
    auth_link = default_home / "runtime/gpt56-ultracode/auth.json"
    legacy_auth_link = template / "auth.json"
    wrapper_source = plugin_root / "runtime-assets/bin/gpt56-codex/codex"
    wrapper_link = default_home / "bin/gpt56-codex/codex"
    skill_source = plugin_root / "skills/gpt56-ultracode"
    skill_link = default_home / "skills/autonomous-ai-agents/gpt56-ultracode"
    profiles = [value.strip() for value in args.profiles.split(",") if value.strip()]
    if not profiles or any(PROFILE_RE.fullmatch(value) is None for value in profiles):
        raise RuntimeError("profile names must contain only letters, digits, dot, underscore, or dash")

    changed: list[str] = []
    if args.remove:
        _preflight_remove(auth_link, auth_source)
        _preflight_remove(legacy_auth_link, auth_source)
        _preflight_remove(wrapper_link, wrapper_source, allow_copy=True)
        _preflight_remove(skill_link, skill_source, allow_copy=True)
        for profile in profiles:
            _preflight_remove(
                profiles_root / profile / "plugins" / PLUGIN_NAME,
                plugin_root,
            )
        if _owned_unlink(auth_link, auth_source):
            changed.append(str(auth_link))
        if _owned_unlink(legacy_auth_link, auth_source):
            changed.append(str(legacy_auth_link))
        if _remove_managed_copy(wrapper_link, wrapper_source):
            changed.append(str(wrapper_link))
        if _remove_managed_copy(skill_link, skill_source):
            changed.append(str(skill_link))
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
    if not (skill_source / "SKILL.md").is_file():
        raise RuntimeError("source-contained Ultracode skill is incomplete")
    profile_homes = {profile: profiles_root / profile for profile in profiles}
    for profile, profile_home in profile_homes.items():
        if not (profile_home / "config.yaml").is_file():
            raise RuntimeError(f"Hermes profile is missing: {profile}")
    _preflight_symlink(auth_link, auth_source)
    _preflight_remove(legacy_auth_link, auth_source)
    _preflight_managed_wrapper(wrapper_link, wrapper_source)
    _preflight_managed_skill(skill_link, skill_source)
    for profile_home in profile_homes.values():
        _preflight_symlink(profile_home / "plugins" / PLUGIN_NAME, plugin_root)
    _replace_symlink(auth_link, auth_source)
    changed.append(str(auth_link))
    if _owned_unlink(legacy_auth_link, auth_source):
        changed.append(str(legacy_auth_link))
    _replace_managed_wrapper(wrapper_link, wrapper_source)
    changed.append(str(wrapper_link))
    _replace_managed_skill(skill_link, skill_source)
    changed.append(str(skill_link))
    for profile in profiles:
        profile_home = profile_homes[profile]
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

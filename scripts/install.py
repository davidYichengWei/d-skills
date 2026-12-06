#!/usr/bin/env python3
"""Install, update, or uninstall d-skills across Claude Code, Codex, Antigravity, and Cursor.

Supports group-level and per-skill selective installation via CLI flags or a JSON config
file (~/.config/d-skills/config.json by default). Each agent's skills directory keeps an
independent `.d-skills-manifest.json` so re-running the installer safely prunes deselected
d-skills without ever touching third-party skills installed from other sources.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

MANIFEST_NAME = ".d-skills-manifest.json"
CATALOG_NAME = "catalog.json"
DEFAULT_CONFIG_REL = Path(".config") / "d-skills" / "config.json"
ALLOWED_CONFIG_KEYS = {"agents", "groups", "include", "exclude"}
EXCLUDED_ENTRIES = {"__pycache__", ".DS_Store"}


def agent_targets(home: Path) -> dict[str, Path]:
    return {
        "claude": home / ".claude" / "skills",
        "codex": home / ".codex" / "skills",
        "antigravity": home / ".gemini" / "config" / "skills",
        "cursor": home / ".cursor" / "skills",
    }


def discover_skills(repo_root: Path) -> list[str]:
    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        return []
    found = []
    for entry in sorted(skills_dir.iterdir()):
        if entry.is_dir() and not entry.name.startswith(".") and (entry / "SKILL.md").is_file():
            found.append(entry.name)
    return found


def load_catalog(repo_root: Path) -> dict[str, Any]:
    path = repo_root / CATALOG_NAME
    if not path.is_file():
        return {"version": 1, "groups": [], "soft_dependencies": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        raise ValueError(f"invalid catalog format in {path}")
    return data


def catalog_group_map(catalog: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for g in catalog.get("groups", []):
        gid = str(g["id"])
        out[gid] = [str(item["name"]) for item in g.get("skills", [])]
    return out


def load_manifest(target_dir: Path) -> list[str]:
    mf = target_dir / MANIFEST_NAME
    if not mf.is_file():
        return []
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        skills = data.get("skills", [])
        return [str(s) for s in skills] if isinstance(skills, list) else []
    except Exception:
        return []


def save_manifest(target_dir: Path, skills: list[str]) -> None:
    mf = target_dir / MANIFEST_NAME
    payload = {
        "repo": "d-skills",
        "version": 1,
        "skills": sorted(set(skills)),
    }
    mf.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_config_file(path: Path) -> dict[str, list[str]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in config file {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"config file {path} must contain a JSON object")

    unknown_keys = sorted(set(raw.keys()) - ALLOWED_CONFIG_KEYS)
    if unknown_keys:
        raise ValueError(
            f"unknown key(s) in {path}: {', '.join(unknown_keys)} "
            f"(allowed: {', '.join(sorted(ALLOWED_CONFIG_KEYS))})"
        )

    parsed: dict[str, list[str]] = {}
    for key, val in raw.items():
        if not isinstance(val, list) or any(not isinstance(item, str) or not item.strip() for item in val):
            raise ValueError(f"config field '{key}' in {path} must be a list of non-empty strings")
        parsed[key] = [item.strip() for item in val]
    return parsed


def save_config_file(path: Path, payload: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def copy_skill(src: Path, dst: Path) -> None:
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)

    def ignore(_dir: str, names: list[str]) -> set[str]:
        return {n for n in names if n in EXCLUDED_ENTRIES or n.endswith(".pyc")}

    shutil.copytree(src, dst, ignore=ignore)


def parse_csv(values: list[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        for part in item.split(","):
            part = part.strip()
            if part and part not in seen:
                out.append(part)
                seen.add(part)
    return out


def run_git_update(repo_root: Path, dry_run: bool) -> int:
    if dry_run:
        print(f"[dry-run] would run: git -C {repo_root} pull --ff-only")
        return 0
    if not (repo_root / ".git").exists():
        print(f"error: {repo_root} is not a git repository; cannot run --update", file=sys.stderr)
        return 1
    status = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "--untracked-files=no"],
        capture_output=True,
        text=True,
    )
    if status.returncode != 0:
        print(status.stderr.strip() or "error: git status failed", file=sys.stderr)
        return status.returncode
    if status.stdout.strip():
        print(
            "error: repository has uncommitted tracked changes; commit or stash them before --update",
            file=sys.stderr,
        )
        return 1
    pull = subprocess.run(
        ["git", "-C", str(repo_root), "pull", "--ff-only"],
        text=True,
    )
    return pull.returncode


def print_catalog(catalog: dict[str, Any], filter_groups: list[str] | None = None) -> int:
    groups = catalog.get("groups", [])
    valid_ids = {str(g["id"]) for g in groups}
    if filter_groups and "*" not in filter_groups:
        unknown = [g for g in filter_groups if g not in valid_ids]
        if unknown:
            print(
                f"error: unknown group(s): {', '.join(unknown)} (valid: {', '.join(sorted(valid_ids))})",
                file=sys.stderr,
            )
            return 2
        selected_ids = set(filter_groups)
        groups = [g for g in groups if str(g["id"]) in selected_ids]

    total = sum(len(g.get("skills", [])) for g in groups)
    print(f"d-skills catalog ({total} skills across {len(groups)} group(s)):\n")
    for g in groups:
        skills = g.get("skills", [])
        print(f"[{g['id']}] {g['title']} ({len(skills)}) — {g['description']}")
        for item in skills:
            print(f"  - {item['name']:<26} {item['summary']}")
        print()
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--agents",
        action="append",
        help="Target agents (comma-separated or repeatable): claude, codex, antigravity, cursor (default: all)",
    )
    ap.add_argument(
        "--group",
        "--groups",
        dest="groups",
        action="append",
        help="Install skill group(s) from catalog.json (comma-separated or repeatable; use '*' for all)",
    )
    ap.add_argument(
        "--include",
        action="append",
        help="Add individual skill(s) on top of selected groups (comma-separated or repeatable)",
    )
    ap.add_argument(
        "--only",
        action="append",
        help="Install only these exact skill(s) (comma-separated or repeatable; cannot combine with --group/--include)",
    )
    ap.add_argument(
        "--exclude",
        action="append",
        help="Exclude these skill(s) from the resolved selection (comma-separated or repeatable)",
    )
    ap.add_argument(
        "--config",
        help="Path to JSON config file (default: ~/.config/d-skills/config.json if present)",
    )
    ap.add_argument(
        "--no-config",
        action="store_true",
        help="Ignore ~/.config/d-skills/config.json for this run",
    )
    ap.add_argument(
        "--save-config",
        action="store_true",
        help="Save the resolved selection to ~/.config/d-skills/config.json (or --config path)",
    )
    ap.add_argument(
        "--update",
        action="store_true",
        help="Run 'git pull --ff-only' in this repository before installing",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Overwrite pre-existing unmanaged skills with the same name and adopt them into manifest",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without writing files or pulling git",
    )
    ap.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove all skills managed by d-skills from the selected agents",
    )
    ap.add_argument(
        "--list",
        action="store_true",
        help="List all skill groups and skills in catalog.json and exit",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    ap = build_parser()
    args = ap.parse_args(argv)

    # Validate mutually exclusive flags early
    if args.config and args.no_config:
        print("error: cannot combine --config with --no-config", file=sys.stderr)
        return 2
    if args.save_config and args.no_config:
        print("error: cannot combine --save-config with --no-config", file=sys.stderr)
        return 2
    if args.only and (args.groups or args.include):
        print("error: cannot combine --only with --group or --include", file=sys.stderr)
        return 2
    if args.uninstall and (args.update or args.save_config or args.groups or args.include or args.only or args.exclude):
        print(
            "error: --uninstall removes all d-skills managed skills for the selected agents and cannot be combined with skill filters, --update, or --save-config",
            file=sys.stderr,
        )
        return 2
    if args.list and (args.update or args.uninstall or args.save_config):
        print("error: --list cannot be combined with --update, --uninstall, or --save-config", file=sys.stderr)
        return 2

    # Handle --update before loading catalog/skills so freshly pulled changes take effect immediately
    if args.update and os.environ.get("_D_SKILLS_POST_UPDATE") != "1":
        rc = run_git_update(repo_root, dry_run=args.dry_run)
        if rc != 0:
            return rc
        if not args.dry_run:
            env = os.environ.copy()
            env["_D_SKILLS_POST_UPDATE"] = "1"
            reexec_argv = [sys.executable, str(Path(__file__).resolve()), *(argv if argv is not None else sys.argv[1:])]
            os.execve(sys.executable, reexec_argv, env)

    try:
        catalog = load_catalog(repo_root)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.list:
        return print_catalog(catalog, filter_groups=parse_csv(args.groups) or None)

    all_skills = discover_skills(repo_root)
    all_skill_set = set(all_skills)
    group_map = catalog_group_map(catalog)
    valid_group_ids = set(group_map.keys())

    home = Path(os.path.expanduser("~"))
    targets = agent_targets(home)
    default_config_path = home / DEFAULT_CONFIG_REL

    # Load config file (explicit --config or auto-discovered ~/.config/d-skills/config.json)
    config: dict[str, list[str]] = {}
    loaded_config_path: Path | None = None
    if args.config:
        cfg_path = Path(args.config).expanduser()
        if not (args.save_config and not cfg_path.exists()):
            try:
                config = load_config_file(cfg_path)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            loaded_config_path = cfg_path
    elif not args.no_config and default_config_path.is_file():
        try:
            config = load_config_file(default_config_path)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        loaded_config_path = default_config_path

    # Resolve agents
    cli_agents = parse_csv(args.agents)
    selected_agents = cli_agents or config.get("agents") or list(targets.keys())
    unknown_agents = [a for a in selected_agents if a not in targets]
    if unknown_agents:
        print(f"error: unknown agent(s): {', '.join(unknown_agents)} (valid: {', '.join(targets)})", file=sys.stderr)
        return 2

    if loaded_config_path is not None:
        print(f"using config: {loaded_config_path}")

    if args.uninstall:
        for agent in selected_agents:
            tdir = targets[agent]
            prev_managed = load_manifest(tdir)
            if args.dry_run:
                print(f"[dry-run] {agent}: would remove {len(prev_managed)} managed skill(s) from {tdir}")
                continue
            removed = 0
            for s in prev_managed:
                dest = tdir / s
                if dest.is_symlink() or dest.is_file():
                    dest.unlink()
                    removed += 1
                elif dest.is_dir():
                    shutil.rmtree(dest)
                    removed += 1
            mf = tdir / MANIFEST_NAME
            if mf.exists():
                mf.unlink()
            print(f"uninstalled {removed} skill(s) from {agent}: {tdir}")
        return 0

    # Resolve skill selection
    cli_groups = parse_csv(args.groups)
    cli_include = parse_csv(args.include)
    cli_only = parse_csv(args.only)
    cli_exclude = parse_csv(args.exclude)
    cli_exclude_given = args.exclude is not None

    if cli_only:
        eff_groups: list[str] = []
        eff_include: list[str] = cli_only
        eff_exclude: list[str] = cli_exclude
        selection_from_default_all = False
    elif cli_groups or cli_include:
        eff_groups = cli_groups
        eff_include = cli_include
        eff_exclude = cli_exclude
        selection_from_default_all = False
    else:
        cfg_has_groups = "groups" in config
        cfg_has_include = "include" in config
        eff_groups = list(config.get("groups", []))
        eff_include = list(config.get("include", []))
        eff_exclude = cli_exclude if cli_exclude_given else list(config.get("exclude", []))
        selection_from_default_all = not cfg_has_groups and not cfg_has_include

    # Validate groups and skill names
    unknown_groups = [g for g in eff_groups if g != "*" and g not in valid_group_ids]
    if unknown_groups:
        print(
            f"error: unknown group(s): {', '.join(unknown_groups)} (valid: {', '.join(sorted(valid_group_ids))}, or '*')",
            file=sys.stderr,
        )
        return 2

    unknown_skills = sorted((set(eff_include) | set(eff_exclude)) - all_skill_set)
    if unknown_skills:
        print(f"error: unknown skill(s): {', '.join(unknown_skills)}", file=sys.stderr)
        return 2

    if selection_from_default_all or "*" in eff_groups:
        base_set = set(all_skills)
    else:
        base_set = set(eff_include)
        for gid in eff_groups:
            base_set.update(group_map[gid])

    exclude_set = set(eff_exclude)
    selected_skills = [s for s in all_skills if s in base_set and s not in exclude_set]
    if not selected_skills:
        print("error: selection resolved to 0 skills (use --uninstall to remove managed skills)", file=sys.stderr)
        return 2

    # Pre-flight conflict check before mutating anything (including saving config)
    if not args.force:
        conflicts: list[str] = []
        for agent in selected_agents:
            tdir = targets[agent]
            managed = set(load_manifest(tdir))
            for s in selected_skills:
                dest = tdir / s
                if dest.exists() and s not in managed:
                    conflicts.append(f"{agent}: {dest}")
        if conflicts:
            print(
                "error: refusing to overwrite unmanaged existing skill(s); re-run with --force to adopt them:",
                file=sys.stderr,
            )
            for c in conflicts:
                print(f"  - {c}", file=sys.stderr)
            return 1

    # Save config if requested (only after pre-flight checks succeed)
    if args.save_config:
        save_path = Path(args.config).expanduser() if args.config else default_config_path
        saved_groups = ["*"] if selection_from_default_all else eff_groups
        config_payload = {
            "agents": selected_agents,
            "groups": saved_groups,
            "include": eff_include,
            "exclude": eff_exclude,
        }
        if args.dry_run:
            print(f"[dry-run] would save config to {save_path}:")
            print(json.dumps(config_payload, indent=2, ensure_ascii=False))
        else:
            save_config_file(save_path, config_payload)
            print(f"saved config: {save_path}")

    # Install & prune per agent
    for agent in selected_agents:
        tdir = targets[agent]
        prev_managed = load_manifest(tdir)
        to_prune = [s for s in prev_managed if s not in selected_skills]
        if args.dry_run:
            print(
                f"[dry-run] {agent} ({tdir}): install {len(selected_skills)}, prune {len(to_prune)}"
                + (f" ({', '.join(to_prune)})" if to_prune else "")
            )
            continue

        tdir.mkdir(parents=True, exist_ok=True)
        for s in to_prune:
            dest = tdir / s
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            elif dest.is_dir():
                shutil.rmtree(dest)
        for s in selected_skills:
            copy_skill(repo_root / "skills" / s, tdir / s)
        save_manifest(tdir, selected_skills)
        prune_note = f" (pruned {len(to_prune)}: {', '.join(to_prune)})" if to_prune else ""
        print(f"installed {len(selected_skills)} skills for {agent}: {tdir}{prune_note}")

    # Soft dependency hints (never auto-install unasked skills)
    selected_set = set(selected_skills)
    for gid, recommended in catalog.get("soft_dependencies", {}).items():
        group_skills = set(group_map.get(gid, []))
        if group_skills & selected_set:
            missing = [s for s in recommended if s not in selected_set]
            if missing:
                print(f"note: group '{gid}' works best with: {', '.join(recommended)} (not selected: {', '.join(missing)})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

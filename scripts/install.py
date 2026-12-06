#!/usr/bin/env python3
"""Install, update, or uninstall d-skills across Claude Code, Codex, Antigravity, and Cursor.

First-time runs in an interactive terminal launch a 3-step guided wizard with automatic
local agent/T3 detection and sensible defaults. Subsequent runs replay the saved config
(~/.config/d-skills/config.json) silently; non-TTY / scripted runs or runs with --yes
or explicit filter flags never prompt.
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

# Ensure sibling cli_ui is importable regardless of current working directory
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from cli_ui import (  # noqa: E402
    Choice,
    Theme,
    confirm,
    pad_right,
    select_many,
    select_one,
    supports_color,
    terminal_size,
    wrap_cjk,
)

MANIFEST_NAME = ".d-skills-manifest.json"
CATALOG_NAME = "catalog.json"
DEFAULT_CONFIG_REL = Path(".config") / "d-skills" / "config.json"
ALLOWED_CONFIG_KEYS = {"agents", "groups", "include", "exclude"}
EXCLUDED_ENTRIES = {"__pycache__", ".DS_Store"}

AGENT_SPECS: list[tuple[str, str, Path, str]] = [
    ("claude", "Claude Code", Path(".claude") / "skills", "claude"),
    ("codex", "Codex", Path(".codex") / "skills", "codex"),
    ("antigravity", "Antigravity", Path(".gemini") / "config" / "skills", "agy"),
    ("cursor", "Cursor", Path(".cursor") / "skills", "cursor"),
]

AGENT_LABELS: dict[str, str] = {key: label for key, label, _, _ in AGENT_SPECS}
RECOMMENDED_BASE_GROUPS = ["core", "code-intel", "shortcuts"]


def agent_targets(home: Path) -> dict[str, Path]:
    return {key: home / rel for key, _, rel, _ in AGENT_SPECS}


def agent_rel_display(key: str) -> str:
    for k, _, rel, _ in AGENT_SPECS:
        if k == key:
            return f"~/{rel.as_posix()}"
    return key


def detect_installed_agents(home: Path) -> set[str]:
    detected: set[str] = set()
    skip_host_apps = os.environ.get("D_SKILLS_SKIP_HOST_APPS") == "1"
    for key, _, rel, binary in AGENT_SPECS:
        root_dir = home / rel.parts[0]
        if root_dir.exists():
            detected.add(key)
            continue
        if shutil.which(binary):
            detected.add(key)
            continue
        if key == "cursor" and not skip_host_apps and sys.platform == "darwin":
            if Path("/Applications/Cursor.app").exists():
                detected.add(key)
    return detected


def detect_t3_code(home: Path) -> bool:
    return (home / ".t3").exists() or (home / ".config" / "t3-collab").exists()


def has_t3_collab_config(home: Path) -> bool:
    return (home / ".config" / "t3-collab" / "config.json").is_file()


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


def compute_selected_skills(
    all_skills: list[str],
    group_map: dict[str, list[str]],
    groups: list[str],
    include: list[str],
    exclude: list[str],
    default_all: bool = False,
) -> list[str]:
    if default_all or "*" in groups:
        base_set = set(all_skills)
    else:
        base_set = set(include)
        for gid in groups:
            base_set.update(group_map.get(gid, []))
    exclude_set = set(exclude)
    return [s for s in all_skills if s in base_set and s not in exclude_set]


def find_unmanaged_conflicts(
    targets: dict[str, Path],
    selected_agents: list[str],
    selected_skills: list[str],
) -> list[tuple[str, str, Path]]:
    conflicts: list[tuple[str, str, Path]] = []
    for agent in selected_agents:
        tdir = targets[agent]
        managed = set(load_manifest(tdir))
        for s in selected_skills:
            dest = tdir / s
            if dest.exists() and s not in managed:
                conflicts.append((agent, s, dest))
    return conflicts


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
    theme = Theme(supports_color())
    cols, _ = terminal_size()
    max_w = max(60, min(cols - 1, 96))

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
    print(theme.bold(f"d-skills catalog ({total} skills across {len(groups)} group(s))"))
    print()

    name_col = 26
    indent = " " * (4 + name_col + 2)
    for g in groups:
        skills = g.get("skills", [])
        header = f"[{g['id']}] {g['title']} ({len(skills)})"
        print(f"{theme.accent_bold(header)}")
        for line in wrap_cjk(str(g["description"]), max_w, initial_indent="  ", subsequent_indent="  "):
            print(theme.dim(line))
        for item in skills:
            prefix = f"  - {pad_right(str(item['name']), name_col)}  "
            wrapped = wrap_cjk(str(item["summary"]), max_w, initial_indent=prefix, subsequent_indent=indent)
            for ln in wrapped:
                print(ln)
        print()
    return 0


def run_interactive_wizard(
    home: Path,
    catalog: dict[str, Any],
    all_skills: list[str],
    group_map: dict[str, list[str]],
    targets: dict[str, Path],
    existing_config: dict[str, list[str]],
    save_path: Path,
    force_flag: bool,
    dry_run: bool,
) -> tuple[list[str], list[str], list[str], list[str], bool] | None:
    """Guided 3-step setup returning (agents, groups, include, exclude, force) or None if cancelled."""
    theme = Theme(supports_color())
    groups_meta = catalog.get("groups", [])
    all_group_ids = [str(g["id"]) for g in groups_meta]

    print()
    print(theme.bold(f"d-skills 安装向导（{len(all_skills)} 个技能 · {len(groups_meta)} 个分组）"))
    print(theme.dim("全程可按回车使用推荐项，按 Ctrl+C 随时取消。"))
    print()

    # --- Step 1/3: Target agents (auto-detected & pre-checked) ---
    detected = detect_installed_agents(home)
    existing_agents = set(existing_config.get("agents", []))
    if existing_agents:
        default_agents = existing_agents
    elif detected:
        default_agents = detected
    else:
        default_agents = set(targets.keys())
        print(theme.dim("未检测到本机 Agent 目录，已默认全选四端，可按需取消。"))

    agent_choices = [
        Choice(
            value=key,
            label=label,
            meta=f"{pad_right(agent_rel_display(key), 25)} {'已检测到' if key in detected else '未检测到'}",
            checked=(key in default_agents),
        )
        for key, label, _, _ in AGENT_SPECS
    ]
    selected_agents = select_many("步骤 1/3 · 选择要同步的 Agent", agent_choices, min_selected=1, theme=theme)
    print()

    # --- Step 2/3: Skill selection (presets first, optional group + single-skill fine-tuning) ---
    has_t3 = detect_t3_code(home)
    rec_groups = [g for g in RECOMMENDED_BASE_GROUPS if g in group_map]
    if has_t3 and "t3" in group_map:
        rec_groups.insert(1, "t3")
    rec_count = len(compute_selected_skills(all_skills, group_map, rec_groups, [], []))
    rec_note = f"{rec_count} 个 · {'/'.join(rec_groups)}" + ("（含 T3）" if has_t3 else "")
    if has_t3:
        print(theme.dim("已检测到 T3 Code，推荐开发套装已自动纳入 t3 组。"))

    has_saved_selection = bool(existing_config)
    mode_choices: list[Choice] = []
    if has_saved_selection:
        cur_skills = compute_selected_skills(
            all_skills,
            group_map,
            existing_config.get("groups", []),
            existing_config.get("include", []),
            existing_config.get("exclude", []),
            default_all=("groups" not in existing_config and "include" not in existing_config),
        )
        mode_choices.append(
            Choice(
                value="custom_existing",
                label="基于当前配置调整",
                meta=f"当前 {len(cur_skills)} 个 · 按分组或单个技能增删",
            )
        )
    mode_choices.extend(
        [
            Choice(value="recommended", label="常用开发套装（推荐）", meta=rec_note),
            Choice(value="all", label="全部 7 组", meta=f"{len(all_skills)} 个 · 包含全部技能"),
            Choice(value="custom", label="按分组自定义", meta="从 7 个分组勾选，可选细调单个技能"),
        ]
    )

    mode = select_one("步骤 2/3 · 选择要安装的技能范围", mode_choices, default_index=0, theme=theme)
    print()

    if mode == "recommended":
        eff_groups = rec_groups
        eff_include: list[str] = []
        eff_exclude: list[str] = []
    elif mode == "all":
        eff_groups = ["*"]
        eff_include = []
        eff_exclude = []
    else:
        if mode == "custom_existing":
            cfg_groups = existing_config.get("groups", [])
            pre_groups = set(all_group_ids) if ("*" in cfg_groups or (not cfg_groups and not existing_config.get("include"))) else set(cfg_groups)
            prior_include = set(existing_config.get("include", []))
            prior_exclude = set(existing_config.get("exclude", []))
        else:
            pre_groups = set(rec_groups)
            prior_include = set()
            prior_exclude = set()

        group_choices = [
            Choice(
                value=str(g["id"]),
                label=f"{g['id']} ({len(g['skills'])})",
                meta=f"{g['title']} · {g['description']}",
                checked=(str(g["id"]) in pre_groups),
            )
            for g in groups_meta
        ]
        eff_groups = select_many("步骤 2/3 · 勾选技能分组", group_choices, min_selected=0, theme=theme)
        print()

        # Optional per-skill fine-tuning (default N so Enter moves straight ahead)
        group_skill_union: set[str] = set()
        for gid in eff_groups:
            group_skill_union.update(group_map.get(gid, []))

        if mode == "custom_existing":
            # Keep prior per-skill tweaks coherent with newly selected groups
            initial_skill_set = (group_skill_union | prior_include) - prior_exclude
        else:
            initial_skill_set = set(group_skill_union)

        need_fine_tune = (not eff_groups) or confirm(
            "是否需要按单个技能微调（单独追加或排除）？", default=False, theme=theme
        )
        if need_fine_tune:
            print()
            skill_choices: list[Choice] = []
            for g in groups_meta:
                gid = str(g["id"])
                for item in g["skills"]:
                    sname = str(item["name"])
                    skill_choices.append(
                        Choice(
                            value=sname,
                            label=sname,
                            meta=f"[{gid}] {item['summary']}",
                            checked=(sname in initial_skill_set),
                        )
                    )
            picked_skills = set(
                select_many("步骤 2/3 · 微调单个技能", skill_choices, min_selected=1, theme=theme)
            )
            eff_include = sorted(picked_skills - group_skill_union)
            eff_exclude = sorted(group_skill_union - picked_skills)
            print()
        else:
            eff_include = sorted(initial_skill_set - group_skill_union)
            eff_exclude = sorted(group_skill_union - initial_skill_set)

    selected_skills = compute_selected_skills(all_skills, group_map, eff_groups, eff_include, eff_exclude)
    if not selected_skills:
        print(theme.warn("未选中任何技能，已取消安装。"))
        return None

    # --- Step 3/3: Review plan, surface prunes/conflicts, confirm ---
    print(theme.bold("步骤 3/3 · 确认安装计划"))
    agent_names = ", ".join(AGENT_LABELS.get(a, a) for a in selected_agents)
    print(f"  目标 Agent ：{agent_names}（{len(selected_agents)} 端）")

    if "*" in eff_groups:
        group_desc = "全部 7 组"
    elif eff_groups:
        group_desc = ", ".join(eff_groups)
    else:
        group_desc = "仅单项指定"
    extra_parts: list[str] = []
    if eff_include:
        extra_parts.append(f"+{len(eff_include)} 单项")
    if eff_exclude:
        extra_parts.append(f"-{len(eff_exclude)} 排除")
    extra_str = f"（{'，'.join(extra_parts)}）" if extra_parts else ""
    print(f"  技能范围   ：{group_desc}{extra_str}，共 {len(selected_skills)} 个")

    # Show any skills that will be removed compared to previous managed installs
    prune_union: set[str] = set()
    for a in selected_agents:
        prev = load_manifest(targets[a])
        for s in prev:
            if s not in selected_skills:
                prune_union.add(s)
    if prune_union:
        prune_list = sorted(prune_union)
        preview = ", ".join(prune_list[:5]) + (f" 等 {len(prune_list)} 个" if len(prune_list) > 5 else "")
        print(theme.warn(f"  将移除旧项 ：{len(prune_list)} 个不再选中的 d-skills 技能（{preview}）"))

    # Soft dependency hint before confirming
    selected_set = set(selected_skills)
    for gid, recommended in catalog.get("soft_dependencies", {}).items():
        if set(group_map.get(gid, [])) & selected_set:
            missing = [s for s in recommended if s not in selected_set]
            if missing:
                print(theme.dim(f"  建议搭配   ：{gid} 组搭配 {', '.join(recommended)} 体验更完整（本次未选：{', '.join(missing)}）"))

    display_cfg_path = str(save_path).replace(str(home), "~", 1)
    if dry_run:
        print(theme.dim(f"  预览模式   ：不会写入文件（配置文件目标：{display_cfg_path}）"))
    else:
        print(f"  保存配置   ：{display_cfg_path}")

    # Check unmanaged conflicts right here so the user decides up front
    force_adopt = force_flag
    if not force_adopt:
        conflicts = find_unmanaged_conflicts(targets, selected_agents, selected_skills)
        if conflicts:
            print()
            print(theme.warn(f"  发现 {len(conflicts)} 处同名非 d-skills 托管目录："))
            for agent, sname, dest in conflicts[:6]:
                print(theme.warn(f"    - {AGENT_LABELS.get(agent, agent)}: {sname} ({dest})"))
            if len(conflicts) > 6:
                print(theme.warn(f"    … 另有 {len(conflicts) - 6} 处"))
            if not confirm(f"是否覆盖并接管以上 {len(conflicts)} 处同名技能？", default=False, theme=theme):
                print("已取消安装（未修改任何文件）。")
                return None
            force_adopt = True

    print()
    if not confirm("确认开始安装？", default=True, theme=theme):
        print("已取消安装（未修改任何文件）。")
        return None
    print()

    return selected_agents, eff_groups, eff_include, eff_exclude, force_adopt


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Launch interactive guided setup wizard (pre-fills from saved config if present)",
    )
    ap.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Non-interactive mode (never prompt; use config or defaults)",
    )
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
    theme = Theme(supports_color())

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
    if args.interactive and (
        args.yes
        or args.uninstall
        or args.list
        or args.update
        or args.no_config
        or args.agents
        or args.groups
        or args.include
        or args.only
        or args.exclude
    ):
        print(
            "error: --interactive cannot be combined with --yes, --uninstall, --list, --update, --no-config, or CLI filter flags",
            file=sys.stderr,
        )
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
        if not ((args.save_config or args.interactive) and not cfg_path.exists()):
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

    # Decide whether to run the guided interactive wizard
    has_explicit_cli = bool(
        args.yes
        or args.uninstall
        or args.update
        or args.dry_run
        or args.no_config
        or args.config
        or args.save_config
        or args.agents
        or args.groups
        or args.include
        or args.only
        or args.exclude
    )
    should_run_wizard = args.interactive or (
        not has_explicit_cli
        and loaded_config_path is None
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )

    save_target_path = Path(args.config).expanduser() if args.config else default_config_path
    used_wizard = False
    force_adopt = args.force
    should_save_config = args.save_config

    if should_run_wizard:
        try:
            result = run_interactive_wizard(
                home=home,
                catalog=catalog,
                all_skills=all_skills,
                group_map=group_map,
                targets=targets,
                existing_config=config,
                save_path=save_target_path,
                force_flag=args.force,
                dry_run=args.dry_run,
            )
        except KeyboardInterrupt:
            print("\n已取消安装（未修改任何文件）。")
            return 130
        if result is None:
            return 0
        selected_agents, eff_groups, eff_include, eff_exclude, force_adopt = result
        selection_from_default_all = False
        should_save_config = True
        used_wizard = True
    else:
        # Non-interactive path
        cli_agents = parse_csv(args.agents)
        selected_agents = cli_agents or config.get("agents") or list(targets.keys())
        unknown_agents = [a for a in selected_agents if a not in targets]
        if unknown_agents:
            print(
                f"error: unknown agent(s): {', '.join(unknown_agents)} (valid: {', '.join(targets)})",
                file=sys.stderr,
            )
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

        cli_groups = parse_csv(args.groups)
        cli_include = parse_csv(args.include)
        cli_only = parse_csv(args.only)
        cli_exclude = parse_csv(args.exclude)
        cli_exclude_given = args.exclude is not None

        if cli_only:
            eff_groups = []
            eff_include = cli_only
            eff_exclude = cli_exclude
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

    selected_skills = compute_selected_skills(
        all_skills,
        group_map,
        eff_groups,
        eff_include,
        eff_exclude,
        default_all=selection_from_default_all,
    )
    if not selected_skills:
        print("error: selection resolved to 0 skills (use --uninstall to remove managed skills)", file=sys.stderr)
        return 2

    # Pre-flight conflict check before mutating anything (including saving config)
    if not force_adopt:
        conflicts = find_unmanaged_conflicts(targets, selected_agents, selected_skills)
        if conflicts:
            print(
                "error: refusing to overwrite unmanaged existing skill(s); re-run with --force to adopt them:",
                file=sys.stderr,
            )
            for agent, _, dest in conflicts:
                print(f"  - {agent}: {dest}", file=sys.stderr)
            return 1

    # Save config if requested (only after pre-flight checks succeed)
    if should_save_config:
        saved_groups = ["*"] if selection_from_default_all else eff_groups
        config_payload = {
            "agents": selected_agents,
            "groups": saved_groups,
            "include": eff_include,
            "exclude": eff_exclude,
        }
        if args.dry_run:
            print(f"[dry-run] would save config to {save_target_path}:")
            print(json.dumps(config_payload, indent=2, ensure_ascii=False))
        else:
            save_config_file(save_target_path, config_payload)
            if not used_wizard:
                print(f"saved config: {save_target_path}")

    # Install & prune per agent
    if used_wizard and not args.dry_run:
        print(theme.bold("同步完成："))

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

        if used_wizard:
            label = pad_right(AGENT_LABELS.get(agent, agent), 12)
            rel = pad_right(agent_rel_display(agent), 26)
            prune_str = f"（已移除 {len(to_prune)} 个旧技能）" if to_prune else ""
            print(f"  {theme.accent('✓')} {label} {theme.dim(rel)} 已同步 {len(selected_skills)} 个{prune_str}")
        else:
            prune_note = f" (pruned {len(to_prune)}: {', '.join(to_prune)})" if to_prune else ""
            print(f"installed {len(selected_skills)} skills for {agent}: {tdir}{prune_note}")

    # Post-install guidance
    selected_set = set(selected_skills)
    if used_wizard and not args.dry_run:
        display_cfg = str(save_target_path).replace(str(home), "~", 1)
        print()
        print(f"配置已保存至 {theme.dim(display_cfg)}")
        print()
        print(theme.bold("下一步："))
        print(f"  {pad_right('重新选择技能', 16)}./install.sh -i")
        print(f"  {pad_right('拉取最新更新', 16)}./install.sh --update")
        if (set(group_map.get("t3", [])) & selected_set) and not has_t3_collab_config(home):
            print(
                f"  {pad_right('初始化 T3 配置', 16)}在 T3 Code 运行 $t3-setup"
                + theme.dim("（未检测到 t3-collab 配置）")
            )
    else:
        for gid, recommended in catalog.get("soft_dependencies", {}).items():
            group_skills = set(group_map.get(gid, []))
            if group_skills & selected_set:
                missing = [s for s in recommended if s not in selected_set]
                if missing:
                    print(
                        f"note: group '{gid}' works best with: {', '.join(recommended)} (not selected: {', '.join(missing)})"
                    )
        if not has_explicit_cli and loaded_config_path is None and not args.dry_run:
            print("tip: run './install.sh -i' in an interactive terminal to pick agents and skill groups.")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except Exception:
            pass
        raise SystemExit(0)

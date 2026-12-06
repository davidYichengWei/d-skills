#!/usr/bin/env python3
"""Install, update, or uninstall d-skills across Claude Code, Codex, Antigravity, and Cursor.

Each agent's skills directory keeps an independent `.d-skills-manifest.json` so
re-running the installer safely prunes skills removed from d-skills without ever
touching third-party skills installed from other sources.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

MANIFEST_NAME = ".d-skills-manifest.json"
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
    for item in values:
        for part in item.split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    all_skills = discover_skills(repo_root)

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--agents",
        action="append",
        help="Target agents (comma-separated or repeatable): claude, codex, antigravity, cursor (default: all)",
    )
    ap.add_argument(
        "--only",
        action="append",
        help="Install only these skills (comma-separated or repeatable)",
    )
    ap.add_argument(
        "--exclude",
        action="append",
        help="Skip these skills (comma-separated or repeatable)",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Overwrite pre-existing unmanaged skills with the same name and adopt them into manifest",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without writing files",
    )
    ap.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove all skills managed by d-skills from the selected agents",
    )
    ap.add_argument(
        "--list",
        action="store_true",
        help="List all skills in this repository and exit",
    )
    args = ap.parse_args(argv)

    if args.list:
        for s in all_skills:
            print(s)
        return 0

    home = Path(os.path.expanduser("~"))
    targets = agent_targets(home)
    selected_agents = parse_csv(args.agents) or list(targets.keys())
    unknown_agents = [a for a in selected_agents if a not in targets]
    if unknown_agents:
        print(f"error: unknown agent(s): {', '.join(unknown_agents)} (valid: {', '.join(targets)})", file=sys.stderr)
        return 2

    only = set(parse_csv(args.only))
    exclude = set(parse_csv(args.exclude))
    unknown_skills = (only | exclude) - set(all_skills)
    if unknown_skills:
        print(f"error: unknown skill(s): {', '.join(sorted(unknown_skills))}", file=sys.stderr)
        return 2

    selected_skills = [s for s in all_skills if (not only or s in only) and s not in exclude]

    # Pre-flight conflict check before mutating anything
    if not args.uninstall and not args.force:
        conflicts: list[str] = []
        for agent in selected_agents:
            tdir = targets[agent]
            managed = set(load_manifest(tdir))
            for s in selected_skills:
                dest = tdir / s
                if dest.exists() and s not in managed:
                    conflicts.append(f"{agent}: {dest}")
        if conflicts:
            print("error: refusing to overwrite unmanaged existing skill(s); re-run with --force to adopt them:", file=sys.stderr)
            for c in conflicts:
                print(f"  - {c}", file=sys.stderr)
            return 1

    for agent in selected_agents:
        tdir = targets[agent]
        prev_managed = load_manifest(tdir)
        if args.uninstall:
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
            continue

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

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

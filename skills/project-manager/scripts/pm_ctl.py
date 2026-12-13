#!/usr/bin/env python3
"""Deterministic control-plane ledger, staging worktree, Merge Train, and Deploy Train CLI for project-manager.

Python 3.8+ standard library only. Keeps project state under <git-common-dir>/pm/
and shared PM model notes under ~/.config/t3-collab/experience/.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import fnmatch
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
DEFAULT_BASE_REF = "pm/base"
DEFAULT_STAGING_BRANCH = "pm/staging"
VALID_LAND_MODES = ("working-tree", "ship")
VALID_CARRIERS = ("thread_launch", "thread_fork", "delegate", "direct")
DEFAULT_DEPLOY_LEASE_TTL = 900
VALID_PROFILES = ("worker", "council", "research", "impl", "verify", "d-mode")
WRITABLE_PROFILES = ("worker", "impl", "d-mode")
VALID_TIERS = ("light", "mid", "standard", "heavy")
VALID_PHASES = (
    "queued",
    "council",
    "research",
    "implement",
    "verify",
    "fix",
    "merging",
    "merged",
    "done",
    "failed",
    "cancelled",
)
ACTIVE_PHASES = ("queued", "council", "research", "implement", "verify", "fix", "merging")

# Fine-grained progress steps shown on the live board. A "major" step maps to a phase via `key`;
# workers add "sub" steps under the major step currently in progress with the `step` command.
STEP_STATUSES = ("pending", "in_progress", "done", "failed")
STEP_LABELS = {
    "council": "多模型并行分析",
    "research": "调研分析",
    "synthesize": "综合结论",
    "report": "整理结论",
    "sync": "同步基线",
    "implement": "编写与自测",
    "proof": "隔离环境验证",
    "verify": "异构复核",
    "fix": "按复核意见返修",
    "merge": "合入暂存分支",
}
STEP_KEY_ORDER = ("council", "research", "synthesize", "report", "sync", "implement", "proof", "verify", "fix", "merge")
PROFILE_STEP_KEYS = {
    "d-mode": ("sync", "implement", "verify", "merge"),
    "worker": ("sync", "implement", "merge"),
    "impl": ("sync", "implement", "merge"),
    "council": ("council", "synthesize"),
    "research": ("research", "report"),
    "verify": ("proof", "verify"),
}
# the merge step as older ledgers stored it, before it was reworded (kept as escapes on purpose)
LEGACY_STEP_LABELS = {"\u5408\u9f99\u96c6\u6210\u5206\u652f": STEP_LABELS["merge"]}
MAX_STEP_LABEL = 80
MAX_STEP_DETAIL = 240
MAX_STEPS_PER_TASK = 200

# Sub-agents working inside one task (writer, reviewers, fix rounds, council members). The control
# plane records one entry per delegate_task with `agent-add` and closes it with `agent-update`.
AGENT_ROLES = ("implement", "verify", "fix", "council", "research", "general")
AGENT_STATUSES = ("running", "done", "approved", "changes_requested", "failed", "cancelled")
AGENT_FINAL_STATUSES = ("done", "approved", "changes_requested", "failed", "cancelled")
PROFILE_MAIN_ROLE = {
    "worker": "implement",
    "impl": "implement",
    "d-mode": "implement",
    "council": "council",
    "research": "research",
    "verify": "verify",
}
THREAD_LINK_PREFIX = "t3-thread://"
MAX_AGENTS_PER_TASK = 60
MAX_AGENT_TITLE = 80
MAX_AGENT_BRIEF = 4000
MAX_AGENT_SUMMARY = 2000
MAX_AGENT_FINDING = 400
MAX_AGENT_FINDINGS = 40
_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_THREAD_LINK = re.compile(r"^t3-thread://[A-Za-z0-9._~:/?#@!$&()*+,;=%-]+$")
_MODEL_SPLIT = re.compile(r"\s*(?:[+,，、&]|\s/\s|\band\b|和)\s*")

# Decisions waiting for the user. The control plane files one with `ask`; the user answers with a
# button on the board (or in chat, which the control plane mirrors with `attention-resolve`);
# `wait-attention` wakes the control plane the moment an answer lands.
ATTENTION_STATUSES = ("pending", "answered", "resolved")
RECOMMENDED_WORDS = ("recommended", "推荐")
MAX_ATTENTION_TITLE = 120
MAX_ATTENTION_CONTEXT = 400
MAX_ATTENTION_OPTIONS = 6
MAX_OPTION_LABEL = 60
MAX_OPTION_HINT = 120
MAX_ATTENTION_NOTE = 500
MAX_RESOLVED_ATTENTION_KEPT = 100
WAIT_ATTENTION_POLL_SECONDS = 0.5
# `wait-attention` leaves a heartbeat so the board can tell whether anyone is listening for answers
WATCHER_HEARTBEAT_SECONDS = 5.0
WATCHER_STALE_SECONDS = 20.0

# Why a merged change could not be laid onto the home worktree yet (kept on the ledger and each task).
LAND_STAGED_INDEX = "staged_index_nonempty"  # the user has `git add`-ed something and is about to commit
LAND_OVERLAP = "overlapping_local_edits"  # the user hand-edited a file the change also touches
LAND_PATCH_FAILED = "patch_does_not_apply"
LAND_ERROR = "error"
MAX_BLOCKED_FILES_KEPT = 50
SELF_MERGE_PROFILES = ("worker", "impl")


class OrchError(RuntimeError):
    def __init__(self, message: str, hint: Optional[str] = None, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.hint = hint
        self.details = details or {}


class AttentionError(OrchError):
    """An answer that cannot be recorded; `code` tells the board which HTTP status fits.

    not_found: no such item. not_pending: already answered or resolved. bad_choice: the option is
    not one of the item's. empty: neither an option nor a note. note_not_allowed: a note was sent
    to an item that takes none.
    """

    def __init__(self, code: str, message: str, hint: Optional[str] = None, details: Optional[Dict[str, Any]] = None):
        super().__init__(message, hint, details)
        self.code = code


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def run_git(
    args: Sequence[str],
    *,
    cwd: pathlib.Path,
    env: Optional[Dict[str, str]] = None,
    input_bytes: Optional[bytes] = None,
    check: bool = True,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    cmd = ["git", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        raise OrchError(
            f"git {' '.join(args)} failed (exit {proc.returncode}): {err or out}",
            hint=f"Run manually in {cwd}: git {' '.join(args)}",
        )
    if not binary:
        proc.stdout = proc.stdout.decode("utf-8", errors="replace")  # type: ignore[assignment]
        proc.stderr = proc.stderr.decode("utf-8", errors="replace")  # type: ignore[assignment]
    return proc


def list_worktrees(repo: pathlib.Path) -> List[Dict[str, Optional[str]]]:
    proc = run_git(["worktree", "list", "--porcelain"], cwd=repo)
    entries: List[Dict[str, Optional[str]]] = []
    current: Dict[str, Optional[str]] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            current["path"] = str(pathlib.Path(val).resolve())
        elif key == "HEAD":
            current["head"] = val.strip()
        elif key == "branch":
            ref = val.strip()
            current["branch"] = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        elif key == "detached":
            current["branch"] = None
        elif key == "bare":
            current["bare"] = "true"
    if current:
        entries.append(current)
    return entries


def resolve_repo_paths(repo_arg: Optional[str]) -> Tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """Return (current_toplevel, primary_worktree, git_common_dir)."""
    start = pathlib.Path(repo_arg or os.getcwd()).resolve()
    top = pathlib.Path(run_git(["rev-parse", "--show-toplevel"], cwd=start).stdout.strip()).resolve()
    common_raw = run_git(["rev-parse", "--git-common-dir"], cwd=top).stdout.strip()
    common = pathlib.Path(common_raw)
    if not common.is_absolute():
        common = (top / common).resolve()
    else:
        common = common.resolve()
    wts = list_worktrees(top)
    if not wts or not wts[0].get("path"):
        raise OrchError(f"cannot determine primary worktree for {top}")
    primary_wt = pathlib.Path(wts[0]["path"]).resolve()  # type: ignore[arg-type]
    return top, primary_wt, common


def state_dir_for(common_dir: pathlib.Path) -> pathlib.Path:
    return common_dir / "pm"


def ledger_path_for(common_dir: pathlib.Path) -> pathlib.Path:
    return state_dir_for(common_dir) / "ledger.json"


def lock_path_for(common_dir: pathlib.Path) -> pathlib.Path:
    return state_dir_for(common_dir) / "ledger.lock"


@contextlib.contextmanager
def state_lock(common_dir: pathlib.Path):
    sdir = state_dir_for(common_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    lpath = lock_path_for(common_dir)
    with open(lpath, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_ledger(common_dir: pathlib.Path) -> Dict[str, Any]:
    path = ledger_path_for(common_dir)
    if not path.is_file():
        raise OrchError(
            f"project-manager ledger not initialized: {path}",
            hint="Run: python3 pm_ctl.py init",
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OrchError(f"cannot read ledger {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise OrchError(f"unsupported ledger schema in {path}")
    _project_defaults(data)
    return data


def _project_defaults(data: Dict[str, Any]) -> None:
    """Upgrade in memory only. Reading an old ledger must never count as activity."""
    data.setdefault("goal", {"title": "", "summary": "", "updated_at": None})
    data.setdefault("milestones", [])
    data.setdefault("risks", [])
    data.setdefault("health_probe", None)
    pulse = data.setdefault("pulse", {})
    pulse.setdefault("mode", "advancing")
    for key in ("headline", "next_step", "runway_until", "next_human_gate", "last_event"):
        pulse.setdefault(key, "")
    pulse.setdefault("updated_at", None)
    pulse.setdefault("last_activity_at", data.get("updated_at"))


def save_ledger(common_dir: pathlib.Path, data: Dict[str, Any], event: str = "更新项目记录") -> None:
    path = ledger_path_for(common_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _project_defaults(data)
    data["updated_at"] = utc_now()
    data["pulse"].update(last_activity_at=data["updated_at"], last_event=_clean_text(event, 96))
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), prefix=".ledger.", suffix=".tmp", delete=False
    ) as tmp:
        tmp_path = pathlib.Path(tmp.name)
        json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
    tmp_path.replace(path)


def home_worktree_from_ledger(ledger: Dict[str, Any], fallback: pathlib.Path) -> pathlib.Path:
    raw = ledger.get("home_worktree") or ledger.get("main_worktree")
    return pathlib.Path(raw).resolve() if raw else fallback.resolve()


def ref_exists(repo: pathlib.Path, ref: str) -> bool:
    proc = run_git(["rev-parse", "--verify", "--quiet", ref], cwd=repo, check=False)
    return proc.returncode == 0


def rev_parse(repo: pathlib.Path, ref: str) -> str:
    return run_git(["rev-parse", ref], cwd=repo).stdout.strip()


def is_ancestor(repo: pathlib.Path, older: str, newer: str) -> bool:
    proc = run_git(["merge-base", "--is-ancestor", older, newer], cwd=repo, check=False)
    return proc.returncode == 0


def current_branch_name(repo: pathlib.Path) -> Optional[str]:
    proc = run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def is_dirty(repo: pathlib.Path) -> bool:
    return bool(run_git(["status", "--porcelain"], cwd=repo).stdout.strip())


def snapshot_working_tree(repo: pathlib.Path) -> str:
    """Capture tracked + untracked (non-ignored) working tree into a Git tree SHA without touching .git/index.

    Copies the real worktree index into a temporary index file so Git's stat cache is preserved
    (keeping large repos fast while never modifying the user's real staging area).
    """
    fd, tmp_idx = tempfile.mkstemp(prefix="pm-idx-")
    os.close(fd)
    try:
        real_idx_raw = run_git(["rev-parse", "--git-path", "index"], cwd=repo).stdout.strip()
        real_idx = pathlib.Path(real_idx_raw)
        if not real_idx.is_absolute():
            real_idx = (repo / real_idx).resolve()
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = tmp_idx
        if real_idx.is_file():
            # copy2 preserves real_idx mtime so Git's racy-git check still re-hashes same-size same-second edits
            shutil.copy2(real_idx, tmp_idx)
        else:
            os.unlink(tmp_idx)
            run_git(["read-tree", "HEAD"], cwd=repo, env=env)
        run_git(["add", "-A"], cwd=repo, env=env)
        tree_sha = run_git(["write-tree"], cwd=repo, env=env).stdout.strip()
        return tree_sha
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


def _commit_env(repo: pathlib.Path) -> dict[str, str]:
    env = os.environ.copy()
    has_name = bool(run_git(["config", "--get", "user.name"], cwd=repo, check=False).stdout.strip())
    has_email = bool(run_git(["config", "--get", "user.email"], cwd=repo, check=False).stdout.strip())
    if not has_name:
        env.setdefault("GIT_AUTHOR_NAME", "project-manager")
        env.setdefault("GIT_COMMITTER_NAME", "project-manager")
    if not has_email:
        env.setdefault("GIT_AUTHOR_EMAIL", "project-manager@local")
        env.setdefault("GIT_COMMITTER_EMAIL", "project-manager@local")
    return env


def create_snapshot_commit(repo: pathlib.Path, parent_sha: str, tree_sha: str, message: str) -> str:
    env = _commit_env(repo)
    proc = run_git(
        ["commit-tree", tree_sha, "-p", parent_sha, "-m", message],
        cwd=repo,
        env=env,
    )
    return proc.stdout.strip()


def normalize_pattern(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text or text == ".":
        return "."
    return str(pathlib.PurePosixPath(text))


def _has_glob(pat: str) -> bool:
    return any(ch in pat for ch in ("*", "?", "["))


def _static_prefix(pat: str) -> str:
    parts: List[str] = []
    for part in pat.split("/"):
        if _has_glob(part):
            break
        parts.append(part)
    return "/".join(parts)


def _is_ancestor_or_same(a: str, b: str) -> bool:
    if a == "." or b == ".":
        return True
    return a == b or b.startswith(a + "/")


def patterns_overlap(raw_a: str, raw_b: str) -> bool:
    a = normalize_pattern(raw_a)
    b = normalize_pattern(raw_b)
    if a == "." or b == ".":
        return True
    if a == b:
        return True
    ga, gb = _has_glob(a), _has_glob(b)
    if not ga and not gb:
        return _is_ancestor_or_same(a, b) or _is_ancestor_or_same(b, a)
    if ga and not gb:
        if fnmatch.fnmatchcase(b, a) or fnmatch.fnmatchcase(b + "/", a):
            return True
        pa = _static_prefix(a)
        return bool(pa) and (_is_ancestor_or_same(b, pa) or _is_ancestor_or_same(pa, b))
    if gb and not ga:
        return patterns_overlap(b, a)
    pa, pb = _static_prefix(a), _static_prefix(b)
    if not pa or not pb:
        return True
    return _is_ancestor_or_same(pa, pb) or _is_ancestor_or_same(pb, pa)


def path_allowed_by_write_set(path_str: str, write_set: Sequence[str]) -> bool:
    norm = normalize_pattern(path_str)
    for raw in write_set:
        pat = normalize_pattern(raw)
        if pat == ".":
            return True
        if _has_glob(pat):
            if fnmatch.fnmatchcase(norm, pat):
                return True
            if pat.endswith("/**") and _is_ancestor_or_same(pat[:-3], norm):
                return True
        else:
            if _is_ancestor_or_same(pat, norm):
                return True
    return False


def find_overlaps(
    tasks: Sequence[Dict[str, Any]],
    requested: Sequence[str],
    *,
    exclude_task_id: Optional[str] = None,
) -> List[Dict[str, str]]:
    overlaps: List[Dict[str, str]] = []
    req_clean = [normalize_pattern(p) for p in requested if p.strip()]
    if not req_clean:
        return overlaps
    for task in tasks:
        tid = task.get("id")
        if tid == exclude_task_id:
            continue
        if task.get("phase") not in ACTIVE_PHASES:
            continue
        existing = task.get("write_set") or []
        for ep in existing:
            for rp in req_clean:
                if patterns_overlap(ep, rp):
                    overlaps.append(
                        {
                            "task_id": str(tid),
                            "title": str(task.get("title") or ""),
                            "phase": str(task.get("phase") or ""),
                            "existing_pattern": str(ep),
                            "requested_pattern": rp,
                        }
                    )
    return overlaps


def staging_commits(repo: pathlib.Path, base_ref: str, staging_branch: str) -> List[Dict[str, str]]:
    if not (ref_exists(repo, base_ref) and ref_exists(repo, staging_branch)):
        return []
    proc = run_git(["log", "--reverse", "--format=%H%x1f%s", f"{base_ref}..{staging_branch}"], cwd=repo)
    commits = []
    for line in proc.stdout.splitlines():
        if "\x1f" in line:
            sha, subj = line.split("\x1f", 1)
            commits.append({"sha": sha[:12], "full_sha": sha, "subject": subj})
    return commits


def _name_only(repo: pathlib.Path, old: str, new: str) -> List[str]:
    """Files that differ between two commits or trees; a rename lists both of its paths."""
    out = run_git(["diff", "--name-only", "--no-renames", old, new], cwd=repo).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def land_cursor(ledger: Dict[str, Any], repo: pathlib.Path) -> str:
    """The newest staging commit already laid onto the home worktree.

    Ledgers written before the cursor existed (or whose staging branch was rebuilt since) fall
    back to the baseline, which is exactly what the home worktree held back then.
    """
    cursor = ledger.get("handed_off_sha")
    staging_branch = ledger["staging_branch"]
    if cursor and ref_exists(repo, f"{cursor}^{{commit}}") and ref_exists(repo, staging_branch):
        if is_ancestor(repo, cursor, staging_branch):
            return rev_parse(repo, cursor)
    return rev_parse(repo, ledger["base_sha"])


def commits_between(repo: pathlib.Path, older: str, newer: str) -> List[str]:
    """Full SHAs in older..newer, oldest first."""
    out = run_git(["rev-list", "--reverse", f"{older}..{newer}"], cwd=repo).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def home_expected_tree(ledger: Dict[str, Any], repo: pathlib.Path) -> str:
    """Tree the home worktree held right after the last landing (the baseline before any)."""
    tree = ledger.get("home_expected_tree")
    if tree and ref_exists(repo, f"{tree}^{{tree}}"):
        return str(tree)
    return rev_parse(repo, f"{ledger['base_sha']}^{{tree}}")


def staged_files(repo: pathlib.Path) -> List[str]:
    """What the user has `git add`-ed and not committed yet."""
    out = run_git(["diff", "--cached", "--name-only", "--no-renames"], cwd=repo).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def home_drift(ledger: Dict[str, Any], home_wt: pathlib.Path) -> Dict[str, Any]:
    """Files the user changed by hand in the home worktree since the last landing."""
    try:
        expected = home_expected_tree(ledger, home_wt)
    except OrchError as exc:
        return {"drifted": False, "changed_files": [], "error": str(exc)}
    live_tree = snapshot_working_tree(home_wt)
    if expected == live_tree:
        return {"drifted": False, "changed_files": [], "live_tree": live_tree}
    return {"drifted": True, "changed_files": _name_only(home_wt, expected, live_tree), "live_tree": live_tree}


def home_unshared_files(ledger: Dict[str, Any], home_wt: pathlib.Path) -> List[str]:
    """Every file where the home worktree differs from what a freshly synced worker starts from.

    Wider than `home_drift`: hand edits made before an earlier landing still count, because
    pm/staging never picked them up and a worker touching the same file would collide.
    """
    cursor_tree = rev_parse(home_wt, f"{land_cursor(ledger, home_wt)}^{{tree}}")
    live_tree = snapshot_working_tree(home_wt)
    return [] if cursor_tree == live_tree else _name_only(home_wt, cursor_tree, live_tree)


def _task_commits(task: Dict[str, Any]) -> List[str]:
    return [str(sha) for sha in (task.get("merge_commit_full"), task.get("revert_commit_full")) if sha]


def _clear_land_block(task: Dict[str, Any]) -> None:
    task.pop("land_blocked_reason", None)
    task.pop("land_blocked_files", None)


def land_increment(
    ledger: Dict[str, Any],
    home_wt: pathlib.Path,
    *,
    force: bool = False,
) -> Dict[str, Any]:
    """Lay `handed_off_sha..pm/staging` onto the home worktree; the caller holds the state lock and saves.

    Never rewrites pm/base or pm/staging, never touches the user's index, and never
    overwrites a file the user edited by hand: it pauses instead, with the reason recorded on the
    ledger and on every task still waiting. `force` skips the two pauses (something staged, a
    hand-edited file in the way) but the change must still apply cleanly as it is.
    """
    staging_branch = ledger["staging_branch"]
    staging_sha = rev_parse(home_wt, staging_branch)
    cursor = land_cursor(ledger, home_wt)
    pending = commits_between(home_wt, cursor, staging_sha)
    pending_set = set(pending)
    waiting = [t for t in ledger.get("tasks") or [] if pending_set.intersection(_task_commits(t))]
    result: Dict[str, Any] = {
        "applied": False,
        "from_sha": cursor[:12],
        "staging_sha": staging_sha[:12],
        "commits": len(pending),
        "tasks": [str(t.get("id")) for t in waiting],
        "files": [],
    }
    if not pending:
        ledger.pop("land_blocked", None)
        result["already_handed_off"] = True
        result["message"] = "home worktree already holds everything merged on " + staging_branch
        return result

    now = utc_now()
    patch_files = _name_only(home_wt, cursor, staging_sha)
    result["files"] = patch_files

    def landed(tree: str) -> Dict[str, Any]:
        ledger["handed_off_sha"] = staging_sha
        ledger["home_expected_tree"] = tree
        ledger.pop("land_blocked", None)
        for task in waiting:
            _clear_land_block(task)
            if task.get("merge_commit_full") in pending_set:
                task["landed_at"] = now
            if task.get("revert_commit_full") in pending_set:
                task["revert_landed_at"] = now
        return result

    def blocked(reason: str, files: Sequence[str], hint: str, **extra: Any) -> Dict[str, Any]:
        kept = sorted(files)[:MAX_BLOCKED_FILES_KEPT]
        ledger["land_blocked"] = {"reason": reason, "files": kept, "file_count": len(files), "at": now, "staging_sha": staging_sha}
        for task in waiting:
            own = set(task.get("merged_files") or [])
            task["land_blocked_reason"] = reason
            task["land_blocked_files"] = [f for f in kept if f in own] if reason == LAND_OVERLAP else kept
        result.update({"blocked": True, "reason": reason, "blocked_files": kept, "hint": hint}, **extra)
        return result

    patch_bytes = run_git(["diff", "--binary", "--no-renames", cursor, staging_sha], cwd=home_wt, binary=True).stdout
    if not patch_bytes:  # e.g. a change merged and reverted before it ever landed
        result["noop"] = True
        return landed(snapshot_working_tree(home_wt))

    staged = staged_files(home_wt)
    if staged and not force:
        return blocked(
            LAND_STAGED_INDEX,
            staged,
            "The user has staged changes ready to commit; nothing was applied. Landing resumes once the index is "
            "empty (commit or unstage), then re-run: handoff --mode working-tree.",
        )
    drift = home_drift(ledger, home_wt)
    overlap = sorted(set(drift["changed_files"]).intersection(patch_files))
    if overlap and not force:
        return blocked(
            LAND_OVERLAP,
            overlap,
            "The user hand-edited files this change also touches; nothing was overwritten. Reconcile with the user "
            "(or dispatch a worker to rebase the change onto their edit), then re-run: handoff --mode working-tree.",
        )
    check = run_git(["apply", "--check", "-"], cwd=home_wt, input_bytes=patch_bytes, check=False)
    if check.returncode != 0:
        return blocked(
            LAND_PATCH_FAILED,
            overlap or patch_files,
            f"Home worktree was NOT modified. Inspect: git -C {home_wt} diff {cursor[:12]}..{staging_branch}",
            git_stderr=check.stderr.strip(),
        )
    run_git(["apply", "-"], cwd=home_wt, input_bytes=patch_bytes)
    result["applied"] = True
    result["staging_index_touched"] = False
    return landed(snapshot_working_tree(home_wt))


def land_summary(landing: Dict[str, Any]) -> Dict[str, Any]:
    """What `merge` / `revert` report about the landing they triggered."""
    out = {key: landing[key] for key in ("applied", "files", "commits", "tasks") if key in landing}
    out["reason"] = landing.get("reason")
    out["blocked_files"] = landing.get("blocked_files") or []
    for key in ("already_handed_off", "noop", "hint", "git_stderr"):
        if landing.get(key):
            out[key] = landing[key]
    return out


def try_land(ledger: Dict[str, Any], home_wt: pathlib.Path) -> Dict[str, Any]:
    """`land_increment` for callers whose own work already succeeded: a failure here is reported, not raised."""
    try:
        return land_summary(land_increment(ledger, home_wt))
    except OrchError as exc:
        return {"applied": False, "reason": LAND_ERROR, "blocked_files": [], "hint": str(exc)}


# ---- deployment tracking ---------------------------------------------------------------------------


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime.datetime]:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def active_deploy_lease(ledger: Dict[str, Any], now: Optional[datetime.datetime] = None) -> Optional[Dict[str, Any]]:
    lease = ledger.get("deploy_lease")
    if not isinstance(lease, dict) or not lease.get("lease_id"):
        return None
    exp = _parse_iso_utc(lease.get("expires_at"))
    cur = now or datetime.datetime.now(datetime.timezone.utc)
    if exp is not None and cur >= exp:
        return None
    return lease


def deploy_overview(ledger: Dict[str, Any], repo: pathlib.Path) -> Dict[str, Any]:
    """How far pm/staging is ahead of what was last marked deployed; one source for the CLI and the board."""
    tasks = [t for t in (ledger.get("tasks") or []) if isinstance(t, dict)]
    staging_branch = ledger["staging_branch"]
    staging_sha = rev_parse(repo, staging_branch)
    base_sha = rev_parse(repo, ledger["base_sha"])
    deployed = ledger.get("deployed_sha") or None
    lease = active_deploy_lease(ledger)
    tracked = bool(deployed or ledger.get("deploy_target") or lease)
    stale = False
    since = base_sha
    if deployed:
        if ref_exists(repo, f"{deployed}^{{commit}}") and is_ancestor(repo, deployed, staging_sha):
            since = rev_parse(repo, deployed)
        else:
            stale = True  # staging was rebuilt since; nothing on it is known to be live
    ahead = set(commits_between(repo, since, staging_sha))
    undeployed: List[Dict[str, Any]] = []
    undeployed_reverts: List[Dict[str, Any]] = []
    for task in tasks:
        merge_sha, revert_sha = task.get("merge_commit_full"), task.get("revert_commit_full")
        brief = {"id": str(task.get("id")), "title": str(task.get("title") or ""), "merge_commit": task.get("merge_commit")}
        if merge_sha in ahead and revert_sha not in ahead:
            undeployed.append(brief)
        elif revert_sha in ahead and merge_sha not in ahead:
            undeployed_reverts.append(brief)  # live, withdrawn since: the next deploy takes it out
    by_id = {str(t.get("id")): t for t in tasks}
    waiting_ids = {t["id"] for t in undeployed}

    def upstream(task: Dict[str, Any], seen: set) -> set:
        found = set()
        for dep in task.get("depends_on") or []:
            dep = str(dep)
            if dep in seen:
                continue
            seen.add(dep)
            if dep in waiting_ids:
                found.add(dep)
            if dep in by_id:
                found |= upstream(by_id[dep], seen)
        return found

    blocking = []
    for task in tasks:
        if task.get("phase") not in ACTIVE_PHASES:
            continue
        needs = upstream(task, set())
        if needs:
            blocking.append(
                {
                    "id": str(task.get("id")),
                    "title": str(task.get("title") or ""),
                    "phase": task.get("phase"),
                    "depends_on_undeployed": sorted(needs),
                }
            )
    changes = len(undeployed) + len(undeployed_reverts)
    return {
        "tracked": tracked,
        "deploy_target": ledger.get("deploy_target") or None,
        "deployed_sha": str(deployed)[:12] if deployed else None,
        "deployed_sha_full": deployed,
        "deployed_at": ledger.get("deployed_at") or None,
        "deployed_sha_stale": stale,
        "staging_sha": staging_sha[:12],
        "staging_sha_full": staging_sha,
        "undeployed_count": len(undeployed),
        "undeployed_tasks": undeployed,
        "undeployed_reverts": undeployed_reverts,
        "undeployed_commits": sorted(ahead),
        "blocking_downstream": blocking,
        "active_lease": lease,
        "last_deploy_error": ledger.get("last_deploy_error") or None,
        # a whole milestone: something new to ship, nothing unfinished building on it, and no active deploy lock
        "ready_to_deploy": bool(changes) and not blocking and lease is None,
        "up_to_date": not changes,
    }


# ---- who is listening for the user's answers ---------------------------------------------------


def watcher_path_for(common_dir: pathlib.Path) -> pathlib.Path:
    return state_dir_for(common_dir) / "watcher.json"


def _pid_running(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError, OverflowError) as exc:
        return isinstance(exc, PermissionError)
    return True


def write_watcher(common_dir: pathlib.Path, started_at: str) -> None:
    path = watcher_path_for(common_dir)
    record = {"pid": os.getpid(), "started_at": started_at, "heartbeat_at": utc_now(), "heartbeat_epoch": time.time()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".watcher.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(record) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass  # the heartbeat is a courtesy to the board; waiting itself must go on


def clear_watcher(common_dir: pathlib.Path) -> None:
    path = watcher_path_for(common_dir)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(record, dict) and record.get("pid") == os.getpid():
            path.unlink()
    except (OSError, ValueError):
        pass


def watcher_status(common_dir: pathlib.Path) -> Dict[str, Any]:
    """Whether a `wait-attention` is alive right now (its process exists and its heartbeat is recent)."""
    try:
        record = json.loads(watcher_path_for(common_dir).read_text(encoding="utf-8"))
        age = time.time() - float(record["heartbeat_epoch"])
        pid = int(record["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"online": False, "pid": None, "heartbeat_at": None}
    online = _pid_running(pid) and -WATCHER_STALE_SECONDS < age < WATCHER_STALE_SECONDS
    return {"online": online, "pid": pid, "heartbeat_at": record.get("heartbeat_at")}


def next_task_id(tasks: Sequence[Dict[str, Any]]) -> str:
    max_num = 0
    for task in tasks:
        tid = str(task.get("id") or "")
        if tid.startswith("T") and tid[1:].isdigit():
            max_num = max(max_num, int(tid[1:]))
    return f"T{max_num + 1}"


def get_task(ledger: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    for task in ledger.get("tasks") or []:
        if task.get("id") == task_id:
            return task
    ids = [str(t.get("id")) for t in ledger.get("tasks") or []]
    raise OrchError(
        f"task not found: {task_id}",
        hint=f"Known task IDs: {', '.join(ids) if ids else '(none)'}",
    )


def _clean_text(raw: Any, limit: int) -> str:
    text = " ".join(str(raw if raw is not None else "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _next_step_id(steps: Sequence[Dict[str, Any]]) -> str:
    max_num = 0
    for step in steps:
        sid = str(step.get("id") or "")
        if sid.startswith("s") and sid[1:].isdigit():
            max_num = max(max_num, int(sid[1:]))
    return f"s{max_num + 1}"


def _make_step(steps: Sequence[Dict[str, Any]], label: str, *, key: Optional[str] = None, sub: bool = False) -> Dict[str, Any]:
    return {
        "id": _next_step_id(steps),
        "label": label,
        "status": "pending",
        "detail": None,
        "updated_at": None,
        "key": key,
        "sub": sub,
    }


def build_steps(profile: Optional[str], labels: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """Preset the major steps for a profile, or use caller-supplied labels (matched to phases by name)."""
    steps: List[Dict[str, Any]] = []
    if labels:
        key_by_label = {label: key for key, label in STEP_LABELS.items()}
        for raw in labels:
            label = _clean_text(raw, MAX_STEP_LABEL)
            if label:
                steps.append(_make_step(steps, label, key=key_by_label.get(label)))
        return steps
    for key in PROFILE_STEP_KEYS.get(str(profile), PROFILE_STEP_KEYS["worker"]):
        steps.append(_make_step(steps, STEP_LABELS[key], key=key))
    return steps


def _set_step_status(step: Dict[str, Any], status: str, now: Optional[str]) -> None:
    if step.get("status") != status:
        step["status"] = status
        step["updated_at"] = now


def _step_index_by_key(steps: Sequence[Dict[str, Any]], key: str) -> Optional[int]:
    for idx, step in enumerate(steps):
        if step.get("key") == key and not step.get("sub"):
            return idx
    return None


def _group_end(steps: Sequence[Dict[str, Any]], major_idx: int) -> int:
    """Index just past the sub steps that hang under the major step at major_idx."""
    end = major_idx + 1
    while end < len(steps) and steps[end].get("sub"):
        end += 1
    return end


def _group_start(steps: Sequence[Dict[str, Any]], idx: int) -> int:
    start = idx
    while start > 0 and steps[start].get("sub"):
        start -= 1
    return start


def _insert_major_step(steps: List[Dict[str, Any]], key: str) -> int:
    """Insert a phase step missing from the preset (e.g. the fix round) at its canonical position."""
    rank = STEP_KEY_ORDER.index(key)
    pos = len(steps)
    for idx, step in enumerate(steps):
        other = step.get("key")
        if not step.get("sub") and other in STEP_KEY_ORDER and STEP_KEY_ORDER.index(other) > rank:
            pos = idx
            break
    steps.insert(pos, _make_step(steps, STEP_LABELS[key], key=key))
    return pos


def _phase_step_key(task: Dict[str, Any], phase: str, steps: Sequence[Dict[str, Any]]) -> Optional[str]:
    if phase in ("council", "research"):
        # a research task may be driven with either phase name; follow the step the task actually has
        solo = phase == "research" or task.get("profile") == "research"
        for key in ("research", "council") if solo else ("council", "research"):
            if _step_index_by_key(steps, key) is not None:
                return key
        return "research" if solo else "council"
    if phase == "implement":
        idx = _step_index_by_key(steps, "sync")
        if idx is not None and steps[idx].get("status") != "done" and not task.get("worker_synced"):
            return "sync"
        return "implement"
    if phase == "verify":
        if task.get("profile") == "verify":
            idx = _step_index_by_key(steps, "proof")
            if idx is not None and steps[idx].get("status") in ("pending", "in_progress"):
                return "proof"
        return "verify"
    if phase == "fix":
        return "fix"
    if phase == "merging":
        return "merge"
    return None


def advance_steps_for_phase(task: Dict[str, Any], phase: str, now: Optional[str]) -> None:
    """Move the major steps of task["steps"] to match a phase the task has just entered."""
    steps: List[Dict[str, Any]] = task["steps"]
    if phase == "failed":
        for step in steps:
            if step.get("status") == "in_progress":
                _set_step_status(step, "failed", now)
        return
    if phase == "done":
        for step in steps:
            if step.get("status") == "in_progress":
                _set_step_status(step, "done", now)
        return
    if phase == "merged":
        if not task.get("steps_custom") and _step_index_by_key(steps, "merge") is None:
            _insert_major_step(steps, "merge")
        for step in steps:
            if step.get("status") in ("pending", "in_progress"):
                _set_step_status(step, "done", now)
        return
    key = _phase_step_key(task, phase, steps)
    if key is None:  # queued / cancelled keep whatever progress was recorded
        return
    idx = _step_index_by_key(steps, key)
    if idx is None:
        if task.get("steps_custom"):
            return
        idx = _insert_major_step(steps, key)
    end = _group_end(steps, idx)
    for pos, step in enumerate(steps):
        if idx <= pos < end:
            continue
        if step.get("status") == "in_progress":
            _set_step_status(step, "done", now)
        elif step.get("status") == "pending" and not step.get("sub") and pos < idx:
            _set_step_status(step, "done", now)
    target = steps[idx]
    if target.get("status") != "in_progress":
        if target.get("status") in ("done", "failed"):
            rounds = int(target.get("round") or 1) + 1
            target["round"] = rounds
            target["detail"] = f"第 {rounds} 轮"
        _set_step_status(target, "in_progress", now)


def derive_steps(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Reconstruct steps for a task written by an older ledger that has no `steps` field."""
    phase = str(task.get("phase") or "queued")
    shadow = {
        "profile": task.get("profile") or "worker",
        "worker_synced": task.get("worker_synced"),
        "steps": build_steps(task.get("profile")),
    }
    if phase in ("merged", "done"):
        for step in shadow["steps"]:
            step["status"] = "done"
    else:
        advance_steps_for_phase(shadow, phase, None)
    return shadow["steps"]


def normalize_steps(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return a clean copy of the task's steps; never raises on missing or malformed data."""
    raw = task.get("steps")
    if not isinstance(raw, list):
        raw = derive_steps(task)
    out: List[Dict[str, Any]] = []
    for pos, step in enumerate(raw):
        if not isinstance(step, dict):
            continue
        label = _clean_text(step.get("label"), MAX_STEP_LABEL)
        if not label:
            continue
        label = LEGACY_STEP_LABELS.get(label, label)
        status = step.get("status")
        clean = {
            "id": str(step.get("id") or f"s{pos + 1}"),
            "label": label,
            "status": status if status in STEP_STATUSES else "pending",
            "detail": _clean_text(step.get("detail"), MAX_STEP_DETAIL) or None,
            "updated_at": step.get("updated_at") or None,
            "key": step.get("key") if step.get("key") in STEP_LABELS else None,
            "sub": bool(step.get("sub")),
        }
        if step.get("round"):
            clean["round"] = step["round"]
        out.append(clean)
    return out


def ensure_steps(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Materialize steps onto the task (call BEFORE changing its phase so old ledgers derive correctly)."""
    task["steps"] = normalize_steps(task)
    return task["steps"]


def note_worker_synced(task: Dict[str, Any], now: str) -> None:
    steps = task["steps"]
    idx = _step_index_by_key(steps, "sync")
    if idx is not None and steps[idx].get("status") in ("pending", "in_progress"):
        _set_step_status(steps[idx], "done", now)
    if task.get("phase") == "implement":
        advance_steps_for_phase(task, "implement", now)


def _find_step(steps: Sequence[Dict[str, Any]], name: str) -> Optional[int]:
    wanted = name.casefold()
    for idx in range(len(steps) - 1, -1, -1):
        if str(steps[idx].get("label") or "").casefold() == wanted:
            return idx
    for idx, step in enumerate(steps):
        if str(step.get("id") or "").casefold() == wanted:
            return idx
    return None


def _insert_sub_step(steps: List[Dict[str, Any]], label: str) -> int:
    """Add a worker-reported sub step under the major step in progress (else just before merging)."""
    anchor: Optional[int] = None
    for idx in range(len(steps) - 1, -1, -1):
        if steps[idx].get("status") == "in_progress":
            anchor = _group_start(steps, idx)
            break
    if anchor is not None:
        pos = _group_end(steps, anchor)
    else:
        merge_idx = _step_index_by_key(steps, "merge")
        pos = merge_idx if merge_idx is not None else len(steps)
    steps.insert(pos, _make_step(steps, label, sub=True))
    return pos


def mark_step(task: Dict[str, Any], name: str, status: str, now: str) -> Dict[str, Any]:
    steps: List[Dict[str, Any]] = task["steps"]
    label = _clean_text(name, MAX_STEP_LABEL)
    if not label:
        raise OrchError("step name must not be empty")
    idx = _find_step(steps, label)
    if idx is None:
        if len(steps) >= MAX_STEPS_PER_TASK:
            raise OrchError(
                f"task {task.get('id')} already has {len(steps)} steps",
                hint="Reuse an existing step name instead of adding a new one for every small action.",
            )
        idx = _insert_sub_step(steps, label)
    step = steps[idx]
    if status == "in_progress":
        if step.get("sub"):
            # sub steps run one at a time: starting the next one closes the previous one
            start = _group_start(steps, idx)
            for pos in range(start, _group_end(steps, start)):
                other = steps[pos]
                if pos != idx and other.get("sub") and other.get("status") == "in_progress":
                    _set_step_status(other, "done", now)
        else:
            for pos in range(idx):
                if steps[pos].get("status") == "in_progress":
                    _set_step_status(steps[pos], "done", now)
    elif status == "done" and not step.get("sub"):
        for pos in range(idx + 1, _group_end(steps, idx)):
            if steps[pos].get("status") == "in_progress":
                _set_step_status(steps[pos], "done", now)
    _set_step_status(step, status, now)
    step["updated_at"] = now
    return step


def _clean_block(raw: Any, limit: int) -> str:
    """Like _clean_text but keeps line breaks (briefs and receipts are multi-line)."""
    lines = [" ".join(line.split()) for line in str(raw if raw is not None else "").replace("\r", "").split("\n")]
    out: List[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    text = "\n".join(out).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def model_names(raw: Any) -> List[str]:
    """Split a model label that names several models (`Opus 5.5 + Gemini 4`) into its parts."""
    names: List[str] = []
    for part in _MODEL_SPLIT.split(str(raw or "").strip()):
        part = part.strip()
        if part and part not in names:
            names.append(part)
    return names


def clean_thread_link(raw: Any) -> Optional[str]:
    text = str(raw or "").strip()
    return text if _THREAD_LINK.match(text) else None


def derive_agents(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Readable stand-in agents for a task whose ledger entry records none (older ledgers, plain workers)."""
    phase = str(task.get("phase") or "queued")
    if phase == "queued":
        return []  # nothing has been dispatched yet
    profile = str(task.get("profile") or "worker")
    models = model_names(task.get("model"))
    role = PROFILE_MAIN_ROLE.get(profile, "general")
    if phase in ("council", "research") and role == "implement":
        return []  # the task's model is its writer; who takes part in the discussion was not recorded
    if role == "council" and len(models) == 1:
        role = "research"
    if phase in ("merged", "done"):
        status = "done"
    elif phase in ("failed", "cancelled"):
        status = phase
    elif role == "implement" and phase in ("verify", "merging"):
        status = "done"
    else:
        status = "running"
    closed = phase in ("merged", "done", "failed", "cancelled")
    single = len(models) <= 1
    out: List[Dict[str, Any]] = []
    for pos, model in enumerate(models or [None]):
        out.append(
            {
                "id": "main" if single else f"main-{pos + 1}",
                "role": role,
                "model": model,
                "title": None,
                "brief": None,
                "status": status,
                "summary": (task.get("summary") or None) if single else None,
                "detail": None,
                "findings": [],
                "thread_id": (task.get("child_thread") or None) if single else None,
                "thread_link": None,
                "worktree": task.get("worktree") or None,
                "round": 1,
                "started_at": task.get("started_at") or task.get("created_at") or None,
                "finished_at": (task.get("updated_at") or None) if closed else None,
                "updated_at": task.get("updated_at") or None,
                "derived": True,
            }
        )
    return out


def normalize_agents(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Clean copy of the task's agents, or derived stand-ins when none are recorded; never raises."""
    raw = task.get("agents")
    out: List[Dict[str, Any]] = []
    seen = set()
    for pos, agent in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(agent, dict):
            continue
        aid = str(agent.get("id") or f"a{pos + 1}")
        if aid in seen:
            continue
        seen.add(aid)
        role = agent.get("role")
        status = agent.get("status")
        findings = agent.get("findings")
        try:
            round_no = max(1, int(agent.get("round") or 1))
        except (TypeError, ValueError):
            round_no = 1
        out.append(
            {
                "id": aid,
                "role": role if role in AGENT_ROLES else "general",
                "model": _clean_text(agent.get("model"), MAX_AGENT_TITLE) or None,
                "title": _clean_text(agent.get("title"), MAX_AGENT_TITLE) or None,
                "brief": _clean_block(agent.get("brief"), MAX_AGENT_BRIEF) or None,
                "status": status if status in AGENT_STATUSES else "running",
                "summary": _clean_block(agent.get("summary"), MAX_AGENT_SUMMARY) or None,
                "detail": _clean_text(agent.get("detail"), MAX_STEP_DETAIL) or None,
                "findings": [
                    text
                    for text in (_clean_block(item, MAX_AGENT_FINDING) for item in (findings if isinstance(findings, list) else []))
                    if text
                ][:MAX_AGENT_FINDINGS],
                "thread_id": _clean_text(agent.get("thread_id"), 200) or None,
                "thread_link": clean_thread_link(agent.get("thread_link")),
                "worktree": agent.get("worktree") or None,
                "round": round_no,
                "started_at": agent.get("started_at") or None,
                "finished_at": agent.get("finished_at") or None,
                "updated_at": agent.get("updated_at") or None,
                "derived": bool(agent.get("derived")),
            }
        )
    return out or derive_agents(task)


def ensure_agents(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Materialize agents before the first explicit write.

    A task from an older ledger has no `agents` field: keep its implied main agent so adding a
    reviewer does not make the writer disappear. Tasks created with the field start from empty.
    """
    raw = task.get("agents")
    if isinstance(raw, list):
        task["agents"] = normalize_agents(task) if any(isinstance(a, dict) for a in raw) else []
    else:
        task["agents"] = derive_agents(task)
    return task["agents"]


def get_agent(task: Dict[str, Any], agent_id: str) -> Dict[str, Any]:
    for agent in task.get("agents") or []:
        if agent.get("id") == agent_id:
            return agent
    ids = [str(a.get("id")) for a in task.get("agents") or []]
    raise OrchError(
        f"agent not found on {task.get('id')}: {agent_id}",
        hint=f"Known agent IDs: {', '.join(ids) if ids else '(none)'}. Register one with agent-add first.",
    )


# ---- decisions waiting for the user --------------------------------------------------------------


def parse_option(raw: Any) -> Dict[str, Any]:
    """`id:显示文案[:recommended]` -> one option. The text may contain colons of its own."""
    oid, sep, rest = str(raw if raw is not None else "").strip().partition(":")
    oid = oid.strip()
    recommended = False
    head, mark_sep, mark = rest.rpartition(":")
    if mark_sep and mark.strip().lower() in RECOMMENDED_WORDS:
        rest, recommended = head, True
    label = _clean_text(rest, MAX_OPTION_LABEL)
    if not sep or not _AGENT_ID.match(oid) or not label:
        raise OrchError(
            f"invalid --option: {raw!r}",
            hint='Write it as "id:显示文案" or "id:显示文案:recommended" (id: letters, digits, dot, dash, underscore).',
        )
    return {"id": oid, "label": label, "recommended": recommended, "hint": None}


def attention_view(item: Dict[str, Any]) -> Dict[str, Any]:
    """Clean copy of one item, with every field present; never raises."""
    options: List[Dict[str, Any]] = []
    seen = set()
    raw_options = item.get("options")
    for opt in raw_options if isinstance(raw_options, list) else []:
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("id") or "").strip()
        label = _clean_text(opt.get("label"), MAX_OPTION_LABEL)
        if not oid or oid in seen or not label:
            continue
        seen.add(oid)
        options.append(
            {
                "id": oid,
                "label": label,
                "recommended": bool(opt.get("recommended")),
                "hint": _clean_text(opt.get("hint"), MAX_OPTION_HINT) or None,
            }
        )
    status = item.get("status")
    return {
        "id": str(item.get("id") or "").strip(),
        "task_id": str(item.get("task_id") or "").strip() or None,
        "title": _clean_text(item.get("title"), MAX_ATTENTION_TITLE),
        "context": _clean_block(item.get("context"), MAX_ATTENTION_CONTEXT) or None,
        "options": options,
        "allow_note": bool(item.get("allow_note")),
        "status": status if status in ATTENTION_STATUSES else "pending",
        "chosen": str(item.get("chosen")) if item.get("chosen") is not None else None,
        "chosen_label": _clean_text(item.get("chosen_label"), MAX_OPTION_LABEL) or None,
        "note": _clean_block(item.get("note"), MAX_ATTENTION_NOTE) or None,
        "created_at": item.get("created_at") or None,
        "answered_at": item.get("answered_at") or None,
        "acknowledged": bool(item.get("acknowledged")),
    }


def normalize_attention(ledger: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Clean copy of the ledger's decisions in filing order (older ledgers have none); never raises."""
    raw = ledger.get("attention")
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        view = attention_view(item)
        if not view["id"] or view["id"] in seen or not view["title"]:
            continue
        seen.add(view["id"])
        out.append(view)
    return out


def _attention_items(ledger: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The stored list itself, for writing (created on first use)."""
    raw = ledger.get("attention")
    items = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    ledger["attention"] = items
    return items


def _get_attention(ledger: Dict[str, Any], item_id: str) -> Dict[str, Any]:
    items = _attention_items(ledger)
    for item in items:
        if str(item.get("id")) == item_id:
            return item
    ids = [str(item.get("id")) for item in items]
    raise AttentionError(
        "not_found",
        f"attention item not found: {item_id}",
        hint=f"Known IDs: {', '.join(ids) if ids else '(none)'}. File one with ask first.",
    )


def _option_label(item: Dict[str, Any], chosen: str) -> str:
    for opt in attention_view(item)["options"]:
        if opt["id"] == chosen:
            return opt["label"]
    ids = [opt["id"] for opt in attention_view(item)["options"]]
    raise AttentionError(
        "bad_choice",
        f"{chosen!r} is not an option of {item.get('id')}",
        hint=f"Options: {', '.join(ids) if ids else '(none; this item takes a note only)'}",
    )


def _unanswered_ids(ledger: Dict[str, Any]) -> List[str]:
    return [view["id"] for view in normalize_attention(ledger) if view["status"] == "pending"]


def _resume_after_decision(ledger: Dict[str, Any]) -> None:
    # The last answer removes this gate, but only the board's activity checks can show progress.
    if ledger["pulse"]["mode"] == "waiting_user" and not _unanswered_ids(ledger):
        ledger["pulse"].update(mode="advancing", updated_at=utc_now())


def _unread_answers(ledger: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [v for v in normalize_attention(ledger) if v["status"] == "answered" and not v["acknowledged"]]


def answer_attention(common_dir: pathlib.Path, item_id: str, chosen: Optional[str] = None, note: Optional[str] = None) -> Dict[str, Any]:
    """Record the user's answer to a pending item; shared by `attention-answer` and the board's POST."""
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        item = _get_attention(ledger, item_id)
        view = attention_view(item)
        if view["status"] != "pending":
            raise AttentionError(
                "not_pending",
                f"attention item {item_id} was already {view['status']}",
                hint="Each item takes one answer; file a new one with ask to decide again.",
                details={"item": view},
            )
        chosen_label = _option_label(item, chosen) if chosen is not None else None
        note_text = _clean_block(note, MAX_ATTENTION_NOTE)
        if note_text and not view["allow_note"]:
            raise AttentionError("note_not_allowed", f"attention item {item_id} does not take a note")
        if chosen is None and not note_text:
            raise AttentionError(
                "empty",
                f"no answer given for {item_id}",
                hint="Pass --chosen <option id>" + (" or a non-empty --note." if view["allow_note"] else "."),
            )
        item.update(
            {
                "status": "answered",
                "chosen": chosen,
                "chosen_label": chosen_label,
                "note": note_text or None,
                "answered_at": utc_now(),
                "acknowledged": False,
            }
        )
        _resume_after_decision(ledger)
        save_ledger(common_dir, ledger, f"已答复拍板事项 {item['id']}")
        return attention_view(item)


def take_answers(common_dir: pathlib.Path, ack: bool) -> List[Dict[str, Any]]:
    """Every answer the control plane has not picked up yet; with ack they are marked picked up in the same lock."""
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        unread = {view["id"] for view in _unread_answers(ledger)}
        answers = []
        for item in _attention_items(ledger):
            if str(item.get("id")) not in unread:
                continue
            if ack:
                item["acknowledged"] = True
                item["status"] = "resolved"
            view = attention_view(item)
            # just what the control plane acts on; the question's full record stays in the ledger
            answers.append({key: view[key] for key in ("id", "task_id", "title", "chosen", "chosen_label", "note", "answered_at")})
        if ack and answers:
            save_ledger(common_dir, ledger, "主控已取走答复")
        return answers


def ensure_staging_worktree(repo: pathlib.Path, common_dir: pathlib.Path, staging_branch: str) -> pathlib.Path:
    staging_wt = (state_dir_for(common_dir) / "staging-wt").resolve()
    wts = list_worktrees(repo)
    for wt in wts:
        if wt.get("branch") == staging_branch and wt.get("path"):
            return pathlib.Path(wt["path"]).resolve()
    if staging_wt.exists():
        shutil.rmtree(staging_wt)
    run_git(["worktree", "add", str(staging_wt), staging_branch], cwd=repo)
    return staging_wt


def unlanded_commits(ledger: Dict[str, Any], repo: pathlib.Path) -> List[Dict[str, str]]:
    """Merged commits on pm/staging that the home worktree does not hold yet."""
    staging_branch = ledger["staging_branch"]
    if not ref_exists(repo, staging_branch):
        return []
    return staging_commits(repo, land_cursor(ledger, repo), staging_branch)


def _ensure_note(path: pathlib.Path) -> None:
    """Publish a complete template once, even when two projects start together."""
    if path.is_file() and not path.is_symlink():
        return
    template = pathlib.Path(__file__).resolve().parents[1] / "templates" / path.name
    with tempfile.NamedTemporaryFile(dir=str(path.parent)) as draft:
        draft.write(template.read_bytes())
        draft.flush()
        try:
            os.link(draft.name, path)
        except FileExistsError:
            if path.is_symlink() or not path.is_file():
                raise OrchError(f"expected a regular PM note: {path}")


def pm_context(common_dir: pathlib.Path) -> Dict[str, str]:
    project = state_dir_for(common_dir) / "pm.md"
    models = pathlib.Path.home() / ".config/t3-collab/experience/models.md"
    cases = models.parent / "cases"
    try:
        project.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        models.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        cases.mkdir(mode=0o700, exist_ok=True)
        for note in (project, models):
            _ensure_note(note)
    except OSError as exc:
        raise OrchError(f"cannot initialize PM context: {exc}") from exc
    return {"project": str(project), "models": str(models), "cases": str(cases)}


def cmd_context(args: argparse.Namespace) -> Dict[str, str]:
    _, primary, common_dir = resolve_repo_paths(args.repo)
    paths = pm_context(common_dir)
    if args.record is None:
        return paths
    summary = args.record.strip()
    body = sys.stdin.read().strip()
    if not body or not summary or len(summary.splitlines()) != 1:
        raise OrchError("give --record a one-line conclusion and pipe case evidence to stdin")
    now = datetime.datetime.now().astimezone()
    models = pathlib.Path(paths["models"])
    case = pathlib.Path(paths["cases"]) / now.strftime("%Y-%m") / (
        now.strftime("%d-") + uuid.uuid4().hex[:12] + ".md"
    )
    try:
        case.parent.mkdir(mode=0o700, exist_ok=True)
        with case.open("x", encoding="utf-8") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(f"# {summary}\n\n{now.isoformat(timespec='seconds')} · {primary.name}\n\n{body}\n")
        with models.open("a", encoding="utf-8") as index:
            fcntl.flock(index, fcntl.LOCK_EX)
            index.write(f"\n- {summary} [案例]({case.relative_to(models.parent)})\n")
            index.flush()
    except OSError as exc:
        raise OrchError(f"cannot record PM case {case}: {exc}") from exc
    return {**paths, "case": str(case)}


def _apply_init_meta(ledger: Dict[str, Any], args: argparse.Namespace) -> None:
    if getattr(args, "land_mode", None):
        ledger["land_mode"] = args.land_mode
    else:
        ledger.setdefault("land_mode", "working-tree")
    if getattr(args, "main_thread_id", None):
        ledger["main_thread_id"] = args.main_thread_id
    gid = getattr(args, "group_id", None)
    gname = getattr(args, "group_name", None)
    if gid or gname:
        group = dict(ledger.get("thread_group") or {})
        if gid:
            group["id"] = gid
        if gname:
            group["name"] = gname
        ledger["thread_group"] = group


def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, primary_wt, common_dir = resolve_repo_paths(args.repo)
    context = pm_context(common_dir)
    base_ref = args.base_ref
    staging_branch = args.staging_branch
    with state_lock(common_dir):
        lpath = ledger_path_for(common_dir)
        if lpath.is_file():
            existing = load_ledger(common_dir)
            if not args.reset:
                home_wt = home_worktree_from_ledger(existing, cur_wt)
                staging_wt = ensure_staging_worktree(home_wt, common_dir, existing["staging_branch"])
                existing["staging_wt"] = str(staging_wt)
                _apply_init_meta(existing, args)
                save_ledger(common_dir, existing, "更新项目设置")
                drift = home_drift(existing, home_wt)
                return {
                    "already_initialized": True,
                    "context": context,
                    "home_worktree": str(home_wt),
                    "main_worktree": str(home_wt),
                    "primary_worktree": str(primary_wt),
                    "land_mode": existing.get("land_mode", "working-tree"),
                    "main_thread_id": existing.get("main_thread_id"),
                    "thread_group": existing.get("thread_group"),
                    "base_ref": existing["base_ref"],
                    "base_sha": existing["base_sha"],
                    "staging_branch": existing["staging_branch"],
                    "staging_wt": str(staging_wt),
                    "staging_sha": rev_parse(home_wt, existing["staging_branch"]),
                    "main_drifted": drift["drifted"],
                    "main_drift_files": drift["changed_files"],
                    "active_tasks": sum(1 for t in existing["tasks"] if t.get("phase") in ACTIVE_PHASES),
                }
            # Guard --reset against silently dropping un-handed-off staging commits
            old_commits = unlanded_commits(existing, cur_wt)
            if old_commits and not args.force:
                raise OrchError(
                    f"refusing --reset: {len(old_commits)} merged commit(s) on {existing['staging_branch']} have not been handed off",
                    hint="Run `handoff --mode working-tree` (or `ship-mark`) first, or pass --reset --force to discard.",
                    details={"unhanded_off_commits": old_commits},
                )

        # Anchor the control plane to the exact worktree where init was invoked (supports linked worktree sessions)
        home_wt = cur_wt
        orig_head = rev_parse(home_wt, "HEAD")
        orig_branch = current_branch_name(home_wt)
        dirty = is_dirty(home_wt)
        if dirty:
            tree_sha = snapshot_working_tree(home_wt)
            base_sha = create_snapshot_commit(
                home_wt, orig_head, tree_sha, "pm: baseline snapshot of home working tree"
            )
        else:
            base_sha = orig_head

        run_git(["update-ref", f"refs/heads/{base_ref}", base_sha], cwd=home_wt)

        wts = list_worktrees(home_wt)
        for wt in wts:
            if wt.get("branch") == staging_branch and wt.get("path"):
                run_git(["worktree", "remove", "--force", str(wt["path"])], cwd=home_wt)

        run_git(["update-ref", f"refs/heads/{staging_branch}", base_sha], cwd=home_wt)
        staging_wt = ensure_staging_worktree(home_wt, common_dir, staging_branch)

        ledger = {
            "schema_version": SCHEMA_VERSION,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "home_worktree": str(home_wt),
            "main_worktree": str(home_wt),
            "primary_worktree": str(primary_wt),
            "common_dir": str(common_dir),
            "land_mode": getattr(args, "land_mode", None) or "working-tree",
            "main_thread_id": getattr(args, "main_thread_id", None),
            "thread_group": None,
            "orig_branch": orig_branch,
            "orig_head": orig_head,
            "base_ref": base_ref,
            "base_sha": base_sha,
            "base_is_snapshot": dirty,
            "staging_branch": staging_branch,
            "staging_wt": str(staging_wt),
            "handed_off_sha": None,
            "home_expected_tree": rev_parse(home_wt, f"{base_sha}^{{tree}}"),
            "deployed_sha": None,
            "deploy_target": None,
            "deploy_lease": None,
            "last_deploy_error": None,
            "tasks": [],
            "attention": [],
        }
        _apply_init_meta(ledger, args)
        save_ledger(common_dir, ledger, "初始化项目")
        return {
            "already_initialized": False,
            "context": context,
            "home_worktree": str(home_wt),
            "main_worktree": str(home_wt),
            "primary_worktree": str(primary_wt),
            "land_mode": ledger["land_mode"],
            "main_thread_id": ledger.get("main_thread_id"),
            "thread_group": ledger.get("thread_group"),
            "orig_branch": orig_branch,
            "orig_head": orig_head[:12],
            "base_ref": base_ref,
            "base_sha": base_sha[:12],
            "base_is_snapshot": dirty,
            "staging_branch": staging_branch,
            "staging_wt": str(staging_wt),
        }


def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, primary_wt, common_dir = resolve_repo_paths(args.repo)
    ledger = load_ledger(common_dir)
    home_wt = home_worktree_from_ledger(ledger, cur_wt)
    live_wts = {wt["path"]: wt for wt in list_worktrees(home_wt) if wt.get("path")}
    staging_branch = ledger["staging_branch"]
    base_ref = ledger["base_ref"]
    staging_sha = rev_parse(home_wt, staging_branch) if ref_exists(home_wt, staging_branch) else None
    commits = staging_commits(home_wt, base_ref, staging_branch)
    drift = home_drift(ledger, home_wt)
    staged = staged_files(home_wt)
    unlanded = unlanded_commits(ledger, home_wt)
    deploy = deploy_overview(ledger, home_wt) if staging_sha else None
    staging_wt = ledger.get("staging_wt")
    staging_wt_dirty = False
    if staging_wt and pathlib.Path(staging_wt).is_dir():
        staging_wt_dirty = is_dirty(pathlib.Path(staging_wt))

    task_views = []
    known_wt_paths = {str(home_wt), str(primary_wt)}
    if staging_wt:
        known_wt_paths.add(str(pathlib.Path(staging_wt).resolve()))

    for t in ledger.get("tasks") or []:
        wt_path = t.get("worktree")
        wt_exists = False
        wt_dirty = False
        wt_head = None
        if wt_path:
            resolved = str(pathlib.Path(wt_path).resolve())
            known_wt_paths.add(resolved)
            if resolved in live_wts and pathlib.Path(resolved).is_dir():
                wt_exists = True
                wt_head = live_wts[resolved].get("head")
                wt_dirty = is_dirty(pathlib.Path(resolved))
        task_views.append(
            {
                "id": t["id"],
                "title": t["title"],
                "profile": t.get("profile", "worker"),
                "carrier": t.get("carrier") or "unknown",
                "tier": t.get("tier", "standard"),
                "phase": t.get("phase"),
                "model": t.get("model"),
                "reported_model": t.get("reported_model"),
                "write_set": t.get("write_set") or [],
                "depends_on": t.get("depends_on") or [],
                "child_thread": t.get("child_thread"),
                "thread_link": t.get("thread_link"),
                "task_handle": t.get("task_handle"),
                "worktree": wt_path,
                "worktree_exists": wt_exists,
                "worktree_dirty": wt_dirty,
                "worktree_head": wt_head[:12] if wt_head else None,
                "worktree_cleaned_at": t.get("worktree_cleaned_at"),
                "worker_synced": bool(t.get("worker_synced")),
                "pending_deltas": len(t.get("deltas") or []),
                "deltas": t.get("deltas") or [],
                "merge_commit": t.get("merge_commit"),
                "review_required": bool(t.get("review_required")),
                "landed_at": t.get("landed_at"),
                "land_blocked_reason": t.get("land_blocked_reason"),
                "land_blocked_files": t.get("land_blocked_files") or [],
                "reverted_at": t.get("reverted_at"),
                "revert_commit": t.get("revert_commit"),
                "summary": t.get("summary"),
                "steps": normalize_steps(t),
                "agents": normalize_agents(t),
                "note": t.get("note"),
            }
        )

    untracked_wts = [
        {"path": p, "branch": info.get("branch"), "head": (info.get("head") or "")[:12]}
        for p, info in live_wts.items()
        if p not in known_wt_paths
    ]
    return {
        "home_worktree": str(home_wt),
        "main_worktree": str(home_wt),
        "primary_worktree": str(primary_wt),
        "land_mode": ledger.get("land_mode", "working-tree"),
        "main_thread_id": ledger.get("main_thread_id"),
        "thread_group": ledger.get("thread_group"),
        "base_ref": base_ref,
        "base_sha": ledger["base_sha"][:12],
        "base_is_snapshot": ledger.get("base_is_snapshot", False),
        "staging_branch": staging_branch,
        "staging_wt": staging_wt,
        "staging_sha": staging_sha[:12] if staging_sha else None,
        "staging_wt_dirty": staging_wt_dirty,
        "staging_commits": commits,
        "unhanded_off_commits": len(unlanded),
        "handed_off_sha": (ledger.get("handed_off_sha") or "")[:12] or None,
        "land_blocked": ledger.get("land_blocked") if unlanded else None,
        "main_drifted": drift["drifted"],
        "main_drift_files": drift["changed_files"],
        "home_staged_files": staged,
        "deploy": {k: v for k, v in deploy.items() if not k.endswith("_full") and k != "undeployed_commits"} if deploy else None,
        "watcher": watcher_status(common_dir),
        "tasks": task_views,
        **{key: ledger[key] for key in ("goal", "pulse", "milestones", "risks")},
        # decisions still open: waiting for the user, or answered and not picked up yet
        "attention": [view for view in normalize_attention(ledger) if view["status"] != "resolved"],
        "untracked_worktrees": untracked_wts,
    }


def cmd_check_conflicts(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    ledger = load_ledger(common_dir)
    requested = [normalize_pattern(p) for p in args.write_set]
    overlaps = find_overlaps(ledger.get("tasks") or [], requested, exclude_task_id=args.exclude)
    # the user's own hand edits in the home worktree: workers start from pm/staging and never see
    # them, so a task that writes one of these files would collide when its change is laid back
    home_wt = home_worktree_from_ledger(ledger, cur_wt)
    try:
        home_files = home_unshared_files(ledger, home_wt)
    except OrchError:
        home_files = []
    home_hits = [f for f in home_files if path_allowed_by_write_set(f, requested)]
    return {
        "requested": requested,
        "disjoint": len(overlaps) == 0,
        "overlaps": overlaps,
        "home_drifted_files": home_files[:MAX_BLOCKED_FILES_KEPT],
        "home_drifted_count": len(home_files),
        "home_drift_overlaps": home_hits,
    }


def cmd_task_add(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        tid = args.id or next_task_id(ledger["tasks"])
        if any(t.get("id") == tid for t in ledger["tasks"]):
            raise OrchError(f"task ID already exists: {tid}")
        write_set = [normalize_pattern(p) for p in (args.write_set or []) if p.strip()]
        if args.profile in WRITABLE_PROFILES and not write_set:
            raise OrchError(
                f"writable profile '{args.profile}' requires a non-empty --write-set",
                hint="Declare the files, directories, or globs this task may modify (e.g. --write-set src/foo.py tests/test_foo.py).",
            )
        overlaps = find_overlaps(ledger["tasks"], write_set)
        if overlaps and args.fail_on_conflict:
            raise OrchError(
                f"write-set conflict detected for {tid}",
                hint="Coalesce into the overlapping task with task-delta, or drop --fail-on-conflict to queue.",
                details={"overlaps": overlaps},
            )
        staging_sha = rev_parse(home_wt, ledger["staging_branch"])
        phase = args.phase or (
            "council"
            if args.profile == "council"
            else "research"
            if args.profile == "research"
            else "verify"
            if args.profile == "verify"
            else "implement"
            if args.profile in ("worker", "impl")
            else "queued"
        )
        now = utc_now()
        task = {
            "id": tid,
            "title": args.title,
            "profile": args.profile,
            "carrier": args.carrier or "delegate",
            "tier": args.tier,
            "phase": phase,
            "model": args.model,
            "write_set": write_set,
            "depends_on": list(args.depends_on or []),
            "child_thread": args.child_thread,
            "thread_link": getattr(args, "thread_link", None),
            "task_handle": args.task_handle,
            "worktree": str(pathlib.Path(args.worktree).resolve()) if args.worktree else None,
            "branch": args.branch,
            "worker_base_sha": staging_sha,
            "worker_synced": False,
            "review_required": bool(args.review_required),
            "deltas": [],
            "merge_commit": None,
            "merged_files": [],
            "summary": None,
            "note": None,
            "steps": build_steps(args.profile, args.steps),
            "steps_custom": bool(args.steps),
            "agents": [],
            "started_at": None if phase == "queued" else now,
            "created_at": now,
            "updated_at": now,
        }
        advance_steps_for_phase(task, phase, now)
        if (
            task["steps_custom"]
            and task["steps"]
            and phase in ACTIVE_PHASES
            and phase != "queued"
            and not any(s["status"] == "in_progress" for s in task["steps"])
        ):
            _set_step_status(task["steps"][0], "in_progress", now)
        ledger["tasks"].append(task)
        save_ledger(common_dir, ledger, f"新增任务 {task['id']}")
        return {"task": task, "disjoint": len(overlaps) == 0, "overlaps": overlaps}


def cmd_task_update(args: argparse.Namespace) -> Dict[str, Any]:
    _, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        task = get_task(ledger, args.task_id)
        now = utc_now()
        if args.phase is not None and args.phase != task.get("phase"):
            ensure_steps(task)
            task["phase"] = args.phase
            if args.phase in ("done", "merged"):
                task["finished_at"] = now
            else:
                task.pop("finished_at", None)
            advance_steps_for_phase(task, args.phase, now)
            if args.phase != "queued" and not task.get("started_at"):
                task["started_at"] = now
        if args.profile is not None:
            task["profile"] = args.profile
        if getattr(args, "carrier", None) is not None:
            task["carrier"] = args.carrier
        if ((args.tier is not None and args.tier != task.get("tier")) or
                (args.model is not None and args.model != task.get("model"))):
            task.pop("reported_model", None)
        if args.tier is not None:
            task["tier"] = args.tier
        if args.model is not None:
            task["model"] = args.model
        if args.reported_model is not None:
            task["reported_model"] = args.reported_model
        if args.child_thread is not None:
            task["child_thread"] = args.child_thread
        if getattr(args, "thread_link", None) is not None:
            task["thread_link"] = args.thread_link
        if args.task_handle is not None:
            task["task_handle"] = args.task_handle
        if args.worktree is not None:
            task["worktree"] = str(pathlib.Path(args.worktree).resolve())
        if args.branch is not None:
            task["branch"] = args.branch
        if args.summary is not None:
            task["summary"] = args.summary
        if args.review_required is not None:
            task["review_required"] = bool(args.review_required)
        if args.add_write_set:
            existing = list(task.get("write_set") or [])
            for raw in args.add_write_set:
                norm = normalize_pattern(raw)
                if norm not in existing:
                    existing.append(norm)
            task["write_set"] = existing
        if args.clear_deltas:
            task["deltas"] = []
        task["updated_at"] = now
        save_ledger(common_dir, ledger, f"更新任务 {task['id']}")
        overlaps = find_overlaps(ledger["tasks"], task.get("write_set") or [], exclude_task_id=task["id"])
        return {"task": task, "disjoint": len(overlaps) == 0, "overlaps": overlaps}


def cmd_task_delta(args: argparse.Namespace) -> Dict[str, Any]:
    _, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        task = get_task(ledger, args.task_id)
        deltas = list(task.get("deltas") or [])
        delta = {
            "seq": len(deltas) + 1,
            "text": args.text,
            "added_at": utc_now(),
        }
        deltas.append(delta)
        task["deltas"] = deltas
        if args.add_write_set:
            existing = list(task.get("write_set") or [])
            for raw in args.add_write_set:
                norm = normalize_pattern(raw)
                if norm not in existing:
                    existing.append(norm)
            task["write_set"] = existing
        task["updated_at"] = utc_now()
        save_ledger(common_dir, ledger, f"追加要求 {task['id']}")
        overlaps = find_overlaps(ledger["tasks"], task.get("write_set") or [], exclude_task_id=task["id"])
        return {
            "task_id": task["id"],
            "phase": task["phase"],
            "delta": delta,
            "pending_deltas": len(deltas),
            "overlaps": overlaps,
        }


def _extract_worktree_patch_checked(
    worker_wt: pathlib.Path,
    expected_base_sha: str,
) -> Tuple[List[str], bytes]:
    """Extract patch from a worker worktree after verifying it was synced from expected_base_sha."""
    worker_head = rev_parse(worker_wt, "HEAD")
    if worker_head != expected_base_sha and not is_ancestor(worker_wt, expected_base_sha, worker_head):
        raise OrchError(
            f"worker worktree {worker_wt} HEAD ({worker_head[:12]}) is not based on expected worker_base_sha ({expected_base_sha[:12]})",
            hint=(
                "The worker likely skipped `sync-worker`, so diffing against pm/staging would silently revert "
                "baseline or prior merged edits. Re-run the worker after `sync-worker`, or pass an explicit --base-sha."
            ),
            details={"worker_head": worker_head, "expected_base_sha": expected_base_sha},
        )
    tree_sha = snapshot_working_tree(worker_wt)
    files = [
        line.strip()
        for line in run_git(["diff", "--name-only", expected_base_sha, tree_sha], cwd=worker_wt).stdout.splitlines()
        if line.strip()
    ]
    patch = run_git(["diff", "--binary", expected_base_sha, tree_sha], cwd=worker_wt, binary=True).stdout
    return files, patch


def cmd_sync_worker(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, primary_wt, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, primary_wt)
        staging_wt = pathlib.Path(ledger["staging_wt"]).resolve()
        protected = {home_wt, primary_wt, staging_wt}
        if cur_wt in protected:
            raise OrchError(
                f"refusing to run sync-worker in protected worktree: {cur_wt}",
                hint="sync-worker may ONLY run inside an isolated linked worktree created for a worker (never home, primary, or staging worktrees).",
            )
        branch = current_branch_name(cur_wt)
        orig_branch = ledger.get("orig_branch")
        if orig_branch and branch == orig_branch:
            raise OrchError(
                f"refusing to run sync-worker on user branch '{orig_branch}'",
                hint="Worker must be on its own isolated branch, never the user's original branch.",
            )
        if is_dirty(cur_wt) and not args.force:
            raise OrchError(
                f"worker worktree has uncommitted changes: {cur_wt}",
                hint="Inspect changes before resetting, or pass --force if discarding them is intentional.",
            )

        target_ref = args.at or ledger["staging_branch"]
        if not ref_exists(cur_wt, target_ref):
            raise OrchError(f"target ref/SHA not found: {target_ref}")
        target_sha = rev_parse(cur_wt, target_ref)

        carry_files: List[str] = []
        carry_patch = b""
        if args.carry_from:
            old_wt = pathlib.Path(args.carry_from).resolve()
            if old_wt == cur_wt:
                raise OrchError("--carry-from cannot point to the current worktree itself")
            if not old_wt.is_dir():
                raise OrchError(f"--carry-from directory does not exist: {old_wt}")
            old_base = args.carry_base_sha
            if not old_base and args.task_id:
                old_base = get_task(ledger, args.task_id).get("worker_base_sha")
            if not old_base:
                old_base = rev_parse(old_wt, "HEAD")
            carry_files, carry_patch = _extract_worktree_patch_checked(old_wt, old_base)

        run_git(["reset", "--hard", target_sha], cwd=cur_wt)
        run_git(["clean", "-fd"], cwd=cur_wt)

        if carry_patch:
            apply_proc = run_git(["apply", "--3way", "-"], cwd=cur_wt, input_bytes=carry_patch, check=False)
            if apply_proc.returncode != 0:
                unmerged = [
                    line.strip()
                    for line in run_git(["diff", "--name-only", "--diff-filter=U"], cwd=cur_wt, check=False).stdout.splitlines()
                    if line.strip()
                ]
                run_git(["reset", "--hard", target_sha], cwd=cur_wt)
                run_git(["clean", "-fd"], cwd=cur_wt)
                raise OrchError(
                    f"conflict carrying prior changes from {args.carry_from} onto {target_sha[:12]}",
                    hint="Inspect conflicting files against latest pm/staging and reconcile manually or via dedicated worker.",
                    details={
                        "conflict": True,
                        "conflicting_files": unmerged or carry_files,
                        "git_stderr": apply_proc.stderr.strip(),
                    },
                )
            # Clear staging index entries created by --3way so carried edits remain cleanly unstaged in worker worktree
            run_git(["reset", "--mixed", "HEAD"], cwd=cur_wt)

        if args.task_id:
            task = get_task(ledger, args.task_id)
            now = utc_now()
            ensure_steps(task)
            task["worktree"] = str(cur_wt)
            task["branch"] = branch
            task["worker_base_sha"] = target_sha
            task["worker_synced"] = True
            note_worker_synced(task, now)
            if task.get("phase") != "queued" and not task.get("started_at"):
                task["started_at"] = now
            task["updated_at"] = now
            save_ledger(common_dir, ledger, f"同步工作树 {task['id']}")

        return {
            "synced": True,
            "worktree": str(cur_wt),
            "branch": branch,
            "worker_base_sha": target_sha[:12],
            "full_sha": target_sha,
            "target_ref": target_ref,
            "carried_from": str(pathlib.Path(args.carry_from).resolve()) if args.carry_from else None,
            "carried_files": carry_files,
            "task_id": args.task_id,
        }


def _extract_worker_patch(
    worker_source: str,
    home_wt: pathlib.Path,
    base_sha: str,
    explicit_base: bool,
) -> Tuple[List[str], bytes, str]:
    """Return (changed_files, binary_patch_bytes, source_kind) from a worktree path or git ref."""
    src_path = pathlib.Path(worker_source)
    if src_path.is_dir():
        resolved = src_path.resolve()
        if explicit_base:
            tree_sha = snapshot_working_tree(resolved)
            files = [
                line.strip()
                for line in run_git(["diff", "--name-only", base_sha, tree_sha], cwd=resolved).stdout.splitlines()
                if line.strip()
            ]
            patch = run_git(["diff", "--binary", base_sha, tree_sha], cwd=resolved, binary=True).stdout
            return files, patch, "worktree"
        files, patch = _extract_worktree_patch_checked(resolved, base_sha)
        return files, patch, "worktree"

    if ref_exists(home_wt, worker_source):
        target_sha = rev_parse(home_wt, worker_source)
        if not explicit_base and target_sha != base_sha and not is_ancestor(home_wt, base_sha, target_sha):
            raise OrchError(
                f"ref '{worker_source}' ({target_sha[:12]}) does not descend from worker_base_sha ({base_sha[:12]})",
                hint="Pass an explicit --base-sha or rebase the branch onto pm/staging first.",
            )
        files = [
            line.strip()
            for line in run_git(["diff", "--name-only", base_sha, target_sha], cwd=home_wt).stdout.splitlines()
            if line.strip()
        ]
        patch = run_git(["diff", "--binary", base_sha, target_sha], cwd=home_wt, binary=True).stdout
        return files, patch, "ref"

    raise OrchError(
        f"worker source is neither an existing worktree directory nor a git ref: {worker_source}",
        hint="Pass --from <worker_worktree_path> or --from <branch_name>.",
    )


def _check_self_merge(task: Dict[str, Any], args: argparse.Namespace) -> None:
    """A worker may merge its own task only when nothing still calls for the control plane's judgement."""
    tid = task.get("id")

    def refuse(reason: str, message: str, hint: str, **extra: Any) -> None:
        raise OrchError(message, hint=hint, details=dict({"self_merge_refused": True, "reason": reason}, **extra))

    profile = str(task.get("profile") or "worker")
    if profile not in SELF_MERGE_PROFILES:
        refuse(
            "profile",
            f"{tid} runs as '{profile}', which the control plane merges after its review rounds",
            "Hand back your receipt and stop; do not merge this task yourself.",
            profile=profile,
        )
    if task.get("review_required"):
        refuse(
            "review_required",
            f"{tid} is marked for an independent review before it merges",
            "Hand back your receipt and stop; the control plane merges it once the review passes.",
        )
    deltas = task.get("deltas") or []
    if deltas:
        refuse(
            "pending_deltas",
            f"{tid} has {len(deltas)} follow-up request(s) that were not worked in yet",
            "Hand back your receipt and stop; the control plane dispatches a continuation for the follow-ups first.",
            has_pending_deltas=True,
            pending_deltas=len(deltas),
        )
    if task.get("phase") not in ("implement", "fix", "merging"):
        refuse("phase", f"{tid} is in phase '{task.get('phase')}', not being written", "Only a task still being written can merge itself.")
    if args.base_sha or not task.get("worker_base_sha") or not task.get("worker_synced"):
        refuse(
            "not_synced",
            f"{tid} was not synced with sync-worker, or an explicit --base-sha was passed",
            f"Run sync-worker --task-id {tid} in your worktree first; --self always diffs against the recorded worker_base_sha.",
        )
    if not task.get("worktree") or (args.source and pathlib.Path(args.source).resolve() != pathlib.Path(task["worktree"]).resolve()):
        refuse("source", f"--self merges only the worktree recorded for {tid}", "Drop --from, or run from the worktree sync-worker bound to this task.")


def _remove_task_worktree(
    ledger: Dict[str, Any],
    home_wt: pathlib.Path,
    primary_wt: pathlib.Path,
    task: Dict[str, Any],
    *,
    force: bool = False,
    expected_patch_sha256: Optional[str] = None,
    explicit_worktree: Optional[str] = None,
) -> Dict[str, Any]:
    wt_raw = explicit_worktree or task.get("worktree")
    if not wt_raw:
        return {"removed": False, "reason": "no_worktree_recorded"}
    wt_path = pathlib.Path(wt_raw).resolve()
    protected = {home_wt.resolve(), primary_wt.resolve()}
    if ledger.get("staging_wt"):
        protected.add(pathlib.Path(ledger["staging_wt"]).resolve())
    if wt_path in protected:
        raise OrchError(
            f"refusing to remove protected worktree: {wt_path}",
            hint="Only isolated task worktrees may be removed via cleanup-worktree.",
        )

    phase = task.get("phase")
    branch_to_delete: Optional[str] = task.get("branch")
    if wt_path.exists():
        if not force:
            if phase not in ("merged", "done", "cancelled"):
                raise OrchError(
                    f"refusing to remove active worktree for {task['id']} (phase={phase})",
                    hint="Merge or cancel the task first, or pass --force to discard.",
                )
            if phase == "merged":
                expected = expected_patch_sha256 or task.get("merged_patch_sha256")
                base_sha = task.get("worker_base_sha")
                if base_sha and ref_exists(home_wt, f"{base_sha}^{{commit}}"):
                    _, current_patch, _ = _extract_worker_patch(str(wt_path), home_wt, base_sha, False)
                    if current_patch:
                        cur_sha = hashlib.sha256(current_patch).hexdigest()
                        if not expected or cur_sha != expected:
                            raise OrchError(
                                f"worktree for {task['id']} has unmerged edits made after merge: {wt_path}",
                                hint="Re-merge the new edits first, or pass --force to discard them.",
                            )
                elif is_dirty(wt_path):
                    raise OrchError(
                        f"worktree for {task['id']} is dirty and cannot be verified against merge baseline: {wt_path}",
                        hint="Pass --force to discard.",
                    )
            elif is_dirty(wt_path):
                raise OrchError(
                    f"worktree for {task['id']} has uncommitted changes: {wt_path}",
                    hint="Pass --force to discard uncommitted worktree changes.",
                )
        try:
            detected_branch = current_branch_name(wt_path)
            if detected_branch:
                branch_to_delete = detected_branch
        except OrchError:
            pass
        run_git(["worktree", "remove", "--force", str(wt_path)], cwd=home_wt, check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path)
    run_git(["worktree", "prune"], cwd=home_wt, check=False)

    branch_deleted: Optional[str] = None
    protected_branches = {
        b
        for b in (
            ledger.get("orig_branch"),
            ledger.get("staging_branch"),
            ledger.get("base_ref"),
            "master",
            "main",
            "HEAD",
        )
        if b
    }
    if branch_to_delete and branch_to_delete not in protected_branches:
        checked_out = {wt.get("branch") for wt in list_worktrees(home_wt) if wt.get("branch")}
        if branch_to_delete not in checked_out and ref_exists(home_wt, f"refs/heads/{branch_to_delete}"):
            proc = run_git(["branch", "-D", branch_to_delete], cwd=home_wt, check=False)
            if proc.returncode == 0:
                branch_deleted = branch_to_delete

    now = utc_now()
    task["last_worktree"] = str(wt_path)
    if not explicit_worktree or (task.get("worktree") and pathlib.Path(task["worktree"]).resolve() == wt_path):
        task["worktree"] = None
    task["worktree_cleaned_at"] = now
    if branch_deleted:
        task["branch_deleted"] = branch_deleted
    task["updated_at"] = now
    return {
        "removed": True,
        "worktree": str(wt_path),
        "branch_deleted": branch_deleted,
    }


def cmd_cleanup_worktree(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, primary_wt, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        task = get_task(ledger, args.task_id)
        outcome = _remove_task_worktree(
            ledger,
            home_wt,
            primary_wt,
            task,
            force=args.force,
            explicit_worktree=args.worktree,
        )
        save_ledger(common_dir, ledger, f"清理工作树 {task['id']}")
        return {"task_id": task["id"], **outcome}


def cmd_merge(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, primary_wt, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        task = get_task(ledger, args.task_id)
        if args.self_merge:
            _check_self_merge(task, args)
            args.check_write_set = True
        staging_wt = ensure_staging_worktree(home_wt, common_dir, ledger["staging_branch"])
        if is_dirty(staging_wt):
            raise OrchError(
                f"staging worktree is dirty: {staging_wt}",
                hint=f"staging-wt is reserved for Merge Train only. Inspect: git -C {staging_wt} status",
            )

        if args.source:
            source = args.source
        elif task.get("worktree"):
            recorded_wt = pathlib.Path(task["worktree"])
            if not recorded_wt.is_dir():
                raise OrchError(
                    f"recorded worker worktree for {task['id']} no longer exists: {recorded_wt}",
                    hint=(
                        "Refusing to fall back silently to an empty branch ref. "
                        "Recover the worktree or pass an explicit --from <ref> if commits were made."
                    ),
                )
            source = str(recorded_wt)
        elif task.get("branch"):
            source = str(task["branch"])
        else:
            raise OrchError(
                f"no worker worktree or branch known for {task['id']}",
                hint="Pass --from <worker_worktree_or_branch>.",
            )

        explicit_base = bool(args.base_sha)
        base_sha = args.base_sha or task.get("worker_base_sha")
        if not base_sha:
            if pathlib.Path(source).is_dir():
                worker_head = rev_parse(pathlib.Path(source), "HEAD")
                base_sha = run_git(["merge-base", ledger["base_ref"], worker_head], cwd=home_wt).stdout.strip()
            else:
                base_sha = run_git(["merge-base", ledger["base_ref"], source], cwd=home_wt).stdout.strip()

        changed_files, patch_bytes, source_kind = _extract_worker_patch(source, home_wt, base_sha, explicit_base)

        expanded_write_set: List[str] = []
        if args.check_write_set:
            if not task.get("write_set"):
                raise OrchError(
                    f"cannot verify write_set for {task['id']}: write_set is empty",
                    hint=f"Set write_set via task-update {task['id']} --add-write-set ... before merging.",
                )
            out_of_bounds = [f for f in changed_files if not path_allowed_by_write_set(f, task["write_set"])]
            if out_of_bounds:
                if getattr(args, "allow_disjoint_expansion", False):
                    overlaps = find_overlaps(ledger["tasks"], out_of_bounds, exclude_task_id=task["id"])
                    drift_overlaps = []
                    if ledger.get("land_mode", "working-tree") == "working-tree":
                        drift = home_drift(ledger, home_wt)
                        drift_overlaps = [f for f in out_of_bounds if f in set(drift.get("changed_files") or [])]
                    if overlaps or drift_overlaps:
                        raise OrchError(
                            f"expanded files outside write_set for {task['id']} collide with active work: {', '.join(out_of_bounds)}",
                            hint="Coordinate the overlapping files with the conflicting task or user hand-edits before merging.",
                            details={
                                "out_of_bounds": out_of_bounds,
                                "overlaps": overlaps,
                                "home_drift_overlaps": drift_overlaps,
                            },
                        )
                    existing_ws = list(task.get("write_set") or [])
                    for f in out_of_bounds:
                        norm = normalize_pattern(f)
                        if norm not in existing_ws:
                            existing_ws.append(norm)
                            expanded_write_set.append(norm)
                    task["write_set"] = existing_ws
                else:
                    raise OrchError(
                        f"worker modified files outside declared write_set for {task['id']}: {', '.join(out_of_bounds)}",
                        hint=(
                            "Review those files; if the expansion is legitimate, extend write_set via "
                            f"task-update {task['id']} --add-write-set ... or pass --allow-disjoint-expansion."
                        ),
                        details={"out_of_bounds": out_of_bounds, "write_set": task["write_set"]},
                    )

        if not patch_bytes:
            if source_kind == "ref" and not args.allow_empty:
                raise OrchError(
                    f"ref '{source}' has zero diff relative to {base_sha[:12]}",
                    hint="Workers do not commit changes; pass the worker's worktree path via --from, or pass --allow-empty if intentional.",
                )
            return {
                "merged": False,
                "noop": True,
                "task_id": task["id"],
                "changed_files": [],
                "message": "no changes relative to worker base",
            }

        apply_proc = run_git(
            ["apply", "--3way", "--index", "-"],
            cwd=staging_wt,
            input_bytes=patch_bytes,
            check=False,
        )
        if apply_proc.returncode != 0:
            unmerged = [
                line.strip()
                for line in run_git(["diff", "--name-only", "--diff-filter=U"], cwd=staging_wt, check=False).stdout.splitlines()
                if line.strip()
            ]
            run_git(["reset", "--hard", "HEAD"], cwd=staging_wt)
            run_git(["clean", "-fd"], cwd=staging_wt)
            raise OrchError(
                f"merge conflict integrating {task['id']} into {ledger['staging_branch']}",
                hint=(
                    f"Staging worktree was kept clean. Sync the task worktree to "
                    f"{ledger['staging_branch']} via sync-worker to resolve conflicts and re-verify."
                ),
                details={
                    "conflict": True,
                    "conflicting_files": unmerged or changed_files,
                    "git_stderr": apply_proc.stderr.strip(),
                },
            )

        diffstat = run_git(["diff", "--cached", "--stat"], cwd=staging_wt).stdout.strip()
        if args.dry_run:
            run_git(["reset", "--hard", "HEAD"], cwd=staging_wt)
            run_git(["clean", "-fd"], cwd=staging_wt)
            return {
                "dry_run": True,
                "would_merge": True,
                "task_id": task["id"],
                "source_kind": source_kind,
                "changed_files": changed_files,
                "expanded_write_set": expanded_write_set,
                "diffstat": diffstat,
            }

        commit_msg = args.message or f"pm({task['id']}): {task['title']}"
        env = _commit_env(staging_wt)
        run_git(["commit", "--no-verify", "-m", commit_msg], cwd=staging_wt, env=env)
        new_sha = rev_parse(staging_wt, "HEAD")
        patch_sha256 = hashlib.sha256(patch_bytes).hexdigest()

        task["merge_commit"] = new_sha[:12]
        task["merge_commit_full"] = new_sha
        task["merged_patch_sha256"] = patch_sha256
        task["merged_files"] = changed_files
        now = utc_now()
        ensure_steps(task)
        task["phase"] = "merged"
        advance_steps_for_phase(task, "merged", now)
        task["merged_at"] = now
        task["self_merged"] = bool(args.self_merge)
        for key in ("landed_at", "reverted_at", "revert_commit", "revert_commit_full", "revert_landed_at"):
            task.pop(key, None)
        _clear_land_block(task)
        task["updated_at"] = now
        result: Dict[str, Any] = {
            "merged": True,
            "task_id": task["id"],
            "merge_commit": new_sha[:12],
            "full_sha": new_sha,
            "self_merged": bool(args.self_merge),
            "staging_branch": ledger["staging_branch"],
            "staging_wt": str(staging_wt),
            "changed_files": changed_files,
            "diffstat": diffstat,
        }
        if expanded_write_set:
            result["expanded_write_set"] = expanded_write_set
        # the merge itself is done and stays done; laying it onto the home worktree may have to wait
        save_ledger(common_dir, ledger, f"合入任务 {task['id']}")
        do_auto_handoff = args.auto_handoff
        if do_auto_handoff is None:
            do_auto_handoff = ledger.get("land_mode", "working-tree") != "ship"
        if do_auto_handoff:
            result["auto_handoff"] = try_land(ledger, home_wt)
            save_ledger(common_dir, ledger, f"合入任务 {task['id']}")
        if getattr(args, "cleanup_worktree", False) and source_kind == "worktree":
            result["worktree_cleanup"] = _remove_task_worktree(
                ledger,
                home_wt,
                primary_wt,
                task,
                expected_patch_sha256=patch_sha256,
                explicit_worktree=source,
            )
            save_ledger(common_dir, ledger, f"合入任务 {task['id']}")
        return result


def cmd_handoff(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        base_ref = ledger["base_ref"]
        staging_branch = ledger["staging_branch"]
        commits = staging_commits(home_wt, base_ref, staging_branch)

        if args.mode == "commits":
            return {
                "mode": "commits",
                "home_worktree": str(home_wt),
                "base_ref": base_ref,
                "staging_branch": staging_branch,
                "staging_wt": ledger.get("staging_wt"),
                "commits": commits,
                "review_command": f"git -C {home_wt} log -p {base_ref}..{staging_branch}",
            }

        patch_bytes = run_git(["diff", "--binary", base_ref, staging_branch], cwd=home_wt, binary=True).stdout
        files = [
            line.strip()
            for line in run_git(["diff", "--name-only", base_ref, staging_branch], cwd=home_wt).stdout.splitlines()
            if line.strip()
        ]

        if args.mode == "patch":
            if not args.output:
                raise OrchError("--output <file> is required for --mode patch")
            out_path = pathlib.Path(args.output).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(patch_bytes)
            return {
                "mode": "patch",
                "output": str(out_path),
                "bytes": len(patch_bytes),
                "files": files,
                "commits": commits,
            }

        landing = land_increment(ledger, home_wt, force=args.force)
        save_ledger(common_dir, ledger, "检查落回主目录的结果")
        landing.update(
            {
                "mode": "working-tree",
                "home_worktree": str(home_wt),
                "main_worktree": str(home_wt),
                "commits_applied": landing["commits"] if landing["applied"] else 0,
            }
        )
        return landing


def cmd_revert(args: argparse.Namespace) -> Dict[str, Any]:
    """Take one merged task back out of pm/staging with a revert commit (history is kept)."""
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        task = get_task(ledger, args.task_id)
        merge_sha = task.get("merge_commit_full")
        if not merge_sha or task.get("reverted_at"):
            raise OrchError(
                f"{task['id']} has no merged commit to revert" + (" (already reverted)" if task.get("reverted_at") else ""),
                hint="Only a task merged into pm/staging can be reverted, once.",
            )
        staging_branch = ledger["staging_branch"]
        if not is_ancestor(home_wt, merge_sha, staging_branch):
            raise OrchError(
                f"merge commit {merge_sha[:12]} of {task['id']} is no longer on {staging_branch}",
                hint="It was merged before the staging branch was rebuilt; undo it by hand in the home worktree.",
            )
        staging_wt = ensure_staging_worktree(home_wt, common_dir, staging_branch)
        if is_dirty(staging_wt):
            raise OrchError(
                f"staging worktree is dirty: {staging_wt}",
                hint=f"staging-wt is reserved for Merge Train only. Inspect: git -C {staging_wt} status",
            )
        env = _commit_env(staging_wt)
        proc = run_git(["revert", "--no-edit", merge_sha], cwd=staging_wt, env=env, check=False)
        if proc.returncode != 0:
            unmerged = [
                line.strip()
                for line in run_git(["diff", "--name-only", "--diff-filter=U"], cwd=staging_wt, check=False).stdout.splitlines()
                if line.strip()
            ]
            run_git(["revert", "--abort"], cwd=staging_wt, check=False)
            run_git(["reset", "--hard", "HEAD"], cwd=staging_wt)
            run_git(["clean", "-fd"], cwd=staging_wt)
            raise OrchError(
                f"cannot revert {task['id']} cleanly: later merges build on it",
                hint="Staging worktree was kept clean. Dispatch a worker to undo the change on top of the latest pm/staging instead.",
                details={"conflict": True, "conflicting_files": unmerged or task.get("merged_files") or [], "git_stderr": proc.stderr.strip()},
            )
        new_sha = rev_parse(staging_wt, "HEAD")
        now = utc_now()
        was_landed = bool(task.get("landed_at")) or not any(c["full_sha"] == merge_sha for c in unlanded_commits(ledger, home_wt))
        ensure_steps(task)
        task["phase"] = "cancelled"
        task["reverted_at"] = now
        task["revert_commit"] = new_sha[:12]
        task["revert_commit_full"] = new_sha
        if args.reason:
            task["revert_reason"] = _clean_text(args.reason, MAX_STEP_DETAIL)
        task["updated_at"] = now
        result = {
            "reverted": True,
            "task_id": task["id"],
            "merge_commit": merge_sha[:12],
            "revert_commit": new_sha[:12],
            "full_sha": new_sha,
            "was_landed": was_landed,
            "reverted_files": task.get("merged_files") or [],
        }
        save_ledger(common_dir, ledger, f"撤回任务 {task['id']}")
        if args.auto_handoff:
            result["auto_handoff"] = try_land(ledger, home_wt)
            save_ledger(common_dir, ledger, f"撤回任务 {task['id']}")
        return result


def cmd_deploy_status(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    ledger = load_ledger(common_dir)
    home_wt = home_worktree_from_ledger(ledger, cur_wt)
    view = deploy_overview(ledger, home_wt)
    view.pop("undeployed_commits")
    view["unlanded_commits"] = len(unlanded_commits(ledger, home_wt))
    return view


def cmd_deploy_claim(args: argparse.Namespace) -> Dict[str, Any]:
    """Claim an exclusive non-blocking deploy lease for the current pm/staging milestone."""
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    ttl = max(30, int(args.ttl or DEFAULT_DEPLOY_LEASE_TTL))
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        stale_lease = ledger.get("deploy_lease")
        if stale_lease and active_deploy_lease(ledger, now_dt) is None:
            ledger["deploy_lease"] = None
            save_ledger(common_dir, ledger, "清除过期部署租约")
        overview = deploy_overview(ledger, home_wt)
        active = overview.get("active_lease")
        if active:
            return {
                "claimed": False,
                "reason": "deploy_in_progress",
                "will_coalesce": True,
                "active_lease": active,
                "staging_sha": overview["staging_sha"],
                "undeployed_count": overview["undeployed_count"],
                "undeployed_tasks": overview["undeployed_tasks"],
            }
        if overview["up_to_date"]:
            return {
                "claimed": False,
                "reason": "up_to_date",
                "deployed_sha": overview["deployed_sha"],
                "staging_sha": overview["staging_sha"],
            }
        if overview["blocking_downstream"]:
            return {
                "claimed": False,
                "reason": "blocked_by_downstream",
                "blocking_downstream": overview["blocking_downstream"],
                "undeployed_tasks": overview["undeployed_tasks"],
            }
        target = _clean_text(args.target, MAX_AGENT_TITLE) if args.target else (ledger.get("deploy_target") or "default")
        holder = _clean_text(args.holder, MAX_AGENT_TITLE) if args.holder else "main"
        lease_id = f"dep-{uuid.uuid4().hex[:10]}"
        lease = {
            "lease_id": lease_id,
            "holder": holder,
            "target": target,
            "target_sha": overview["staging_sha_full"],
            "target_sha_short": overview["staging_sha"],
            "started_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": (now_dt + datetime.timedelta(seconds=ttl)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        ledger["deploy_lease"] = lease
        ledger["deploy_target"] = target
        save_ledger(common_dir, ledger, "开始部署")
        return {
            "claimed": True,
            "lease": lease,
            "deploy_sha": overview["staging_sha_full"],
            "deploy_sha_short": overview["staging_sha"],
            "staging_wt": ledger.get("staging_wt"),
            "undeployed_tasks": overview["undeployed_tasks"],
            "undeployed_reverts": overview["undeployed_reverts"],
        }


def cmd_deploy_finish(args: argparse.Namespace) -> Dict[str, Any]:
    """Complete a claimed deploy lease and report whether new merges arrived mid-deploy."""
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        lease = ledger.get("deploy_lease")
        if not isinstance(lease, dict) or lease.get("lease_id") != args.lease_id:
            raise OrchError(
                f"no matching deploy lease: {args.lease_id}",
                hint="Inspect active lease via `deploy-status` or record manually via `deploy-mark`.",
            )
        staging_branch = ledger["staging_branch"]
        sha_ref = args.sha or lease["target_sha"]
        if not ref_exists(home_wt, f"{sha_ref}^{{commit}}"):
            raise OrchError(f"not a commit: {sha_ref}")
        sha = rev_parse(home_wt, f"{sha_ref}^{{commit}}")
        if not is_ancestor(home_wt, sha, staging_branch) or not is_ancestor(home_wt, ledger["base_sha"], sha):
            raise OrchError(f"{sha[:12]} is not on {staging_branch}")
        ledger["deployed_sha"] = sha
        ledger["deployed_at"] = utc_now()
        ledger["deploy_target"] = lease["target"]
        ledger["deploy_lease"] = None
        ledger["last_deploy_error"] = None
        save_ledger(common_dir, ledger, "部署完成")
        overview = deploy_overview(ledger, home_wt)
        return {
            "finished": True,
            "lease_id": args.lease_id,
            "target": lease["target"],
            "deployed_sha": sha[:12],
            "deployed_sha_full": sha,
            "needs_follow_on_deploy": overview["ready_to_deploy"],
            "undeployed_count": overview["undeployed_count"],
            "undeployed_tasks": overview["undeployed_tasks"],
            "undeployed_reverts": overview["undeployed_reverts"],
            "blocking_downstream": overview["blocking_downstream"],
        }


def cmd_deploy_fail(args: argparse.Namespace) -> Dict[str, Any]:
    """Release a claimed deploy lease after failure without advancing deployed_sha."""
    _, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        lease = ledger.get("deploy_lease")
        if not isinstance(lease, dict) or lease.get("lease_id") != args.lease_id:
            raise OrchError(f"no matching deploy lease: {args.lease_id}")
        err = {
            "at": utc_now(),
            "lease_id": args.lease_id,
            "target": lease.get("target"),
            "target_sha": lease.get("target_sha_short"),
            "reason": _clean_text(args.reason or "deploy failed", MAX_STEP_DETAIL),
        }
        ledger["deploy_lease"] = None
        ledger["last_deploy_error"] = err
        save_ledger(common_dir, ledger, "部署失败")
        return {"released": True, "lease_id": args.lease_id, "last_deploy_error": err}


def cmd_ship_mark(args: argparse.Namespace) -> Dict[str, Any]:
    """In ship mode, mark pm/staging commits up to --sha as pushed/shipped so cleanup and status stay accurate."""
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        staging_branch = ledger["staging_branch"]
        if not ref_exists(home_wt, f"{args.sha}^{{commit}}"):
            raise OrchError(f"not a commit: {args.sha}")
        sha = rev_parse(home_wt, f"{args.sha}^{{commit}}")
        if not is_ancestor(home_wt, sha, staging_branch) or not is_ancestor(home_wt, ledger["base_sha"], sha):
            raise OrchError(f"{sha[:12]} is not on {staging_branch}")
        prev = ledger.get("handed_off_sha") or ledger["base_sha"]
        covered = set(commits_between(home_wt, prev, sha))
        now = utc_now()
        shipped_tasks: List[str] = []
        for task in ledger.get("tasks") or []:
            if task.get("merge_commit_full") in covered:
                task["landed_at"] = now
                task["shipped_at"] = now
                _clear_land_block(task)
                shipped_tasks.append(str(task.get("id")))
        ledger["handed_off_sha"] = sha
        ledger["shipped_sha"] = sha
        ledger["shipped_at"] = now
        if args.remote_sha:
            ledger["shipped_remote_sha"] = args.remote_sha
        ledger["land_blocked"] = None
        save_ledger(common_dir, ledger, "登记推送结果")
        return {
            "shipped": True,
            "sha": sha[:12],
            "full_sha": sha,
            "remote_sha": args.remote_sha,
            "shipped_tasks": shipped_tasks,
            "unhanded_off_commits": len(unlanded_commits(ledger, home_wt)),
        }


def cmd_deploy_mark(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        staging_branch = ledger["staging_branch"]
        if not ref_exists(home_wt, f"{args.sha}^{{commit}}"):
            raise OrchError(f"not a commit: {args.sha}", hint="Pass the pm/staging commit that was deployed (see deploy-status).")
        sha = rev_parse(home_wt, f"{args.sha}^{{commit}}")
        if not is_ancestor(home_wt, sha, staging_branch) or not is_ancestor(home_wt, ledger["base_sha"], sha):
            raise OrchError(
                f"{sha[:12]} is not on {staging_branch}",
                hint="Only a commit between pm/base and the head of pm/staging can be marked deployed.",
            )
        target = _clean_text(args.target, MAX_AGENT_TITLE) if args.target is not None else None
        ledger["deployed_sha"] = sha
        ledger["deployed_at"] = utc_now()
        ledger["deploy_lease"] = None
        if target is not None:
            ledger["deploy_target"] = target or None
        save_ledger(common_dir, ledger, "登记部署结果")
        view = deploy_overview(ledger, home_wt)
        view.pop("undeployed_commits")
        view["marked"] = True
        return view


def cmd_cleanup(args: argparse.Namespace) -> Dict[str, Any]:
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        home_wt = home_worktree_from_ledger(ledger, cur_wt)
        base_ref = ledger["base_ref"]
        staging_branch = ledger["staging_branch"]
        commits = unlanded_commits(ledger, home_wt)
        if commits and not args.force:
            raise OrchError(
                f"{len(commits)} merged commit(s) on {staging_branch} have not been handed off yet",
                hint="Run `handoff --mode working-tree` (or inspect commits) first, or pass --force to discard.",
                details={"unhanded_off_commits": commits},
            )
        staging_wt = ledger.get("staging_wt")
        if staging_wt and pathlib.Path(staging_wt).exists():
            run_git(["worktree", "remove", "--force", staging_wt], cwd=home_wt, check=False)
            if pathlib.Path(staging_wt).exists():
                shutil.rmtree(staging_wt)
        run_git(["worktree", "prune"], cwd=home_wt, check=False)

        dropped_refs: List[str] = []
        if args.drop_branches:
            for ref in (staging_branch, base_ref):
                if ref_exists(home_wt, ref):
                    run_git(["branch", "-D", ref], cwd=home_wt)
                    dropped_refs.append(ref)

        lpath = ledger_path_for(common_dir)
        if lpath.exists():
            lpath.unlink()
        board_stopped = False
        if ui_state_path_for(common_dir).exists():
            try:
                board_stopped = bool(load_ui_module().stop_board(common_dir).get("stopped"))
            except Exception:  # the board is a convenience; never block cleanup on it
                board_stopped = False
        return {
            "cleaned": True,
            "removed_staging_wt": staging_wt,
            "dropped_refs": dropped_refs,
            "board_stopped": board_stopped,
        }


def cmd_step(args: argparse.Namespace) -> Dict[str, Any]:
    """Record fine-grained progress; safe to call from the home worktree or any worker worktree."""
    _, _, common_dir = resolve_repo_paths(args.repo)
    done = list(args.done or [])
    failed = list(args.fail or [])
    started = list(args.start or [])
    if not (done or failed or started or args.detail is not None or args.note is not None):
        raise OrchError(
            "nothing to record",
            hint='Pass at least one of --done "<step>", --start "<step>", --fail "<step>", --detail, --note.',
        )
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        task = get_task(ledger, args.task_id)
        steps = ensure_steps(task)
        now = utc_now()
        touched: Optional[Dict[str, Any]] = None
        for name in done:
            touched = mark_step(task, name, "done", now)
        for name in started:
            touched = mark_step(task, name, "in_progress", now)
        for name in failed:
            touched = mark_step(task, name, "failed", now)
        if args.detail is not None:
            if touched is None:
                current = [s for s in steps if s.get("status") == "in_progress"]
                if not current:
                    raise OrchError(
                        f"no step in progress on {task['id']} to attach --detail to",
                        hint='Name the step with --start "<step>" or --done "<step>".',
                    )
                touched = current[-1]
                touched["updated_at"] = now
            touched["detail"] = _clean_text(args.detail, MAX_STEP_DETAIL) or None
        if args.note is not None:
            task["note"] = _clean_text(args.note, MAX_STEP_DETAIL) or None
            task["note_at"] = now
        task["updated_at"] = now
        detail = args.note or args.detail or (touched or {}).get("label", "进度说明")
        save_ledger(common_dir, ledger, f"更新进度 {task['id']} · {detail}")
        return {
            "task_id": task["id"],
            "phase": task.get("phase"),
            "note": task.get("note"),
            "steps": normalize_steps(task),
        }


def cmd_agent_add(args: argparse.Namespace) -> Dict[str, Any]:
    """Register one sub-agent (one delegate_task) working on a task."""
    _, _, common_dir = resolve_repo_paths(args.repo)
    agent_id = str(args.agent_id or "").strip()
    if not _AGENT_ID.match(agent_id):
        raise OrchError(
            f"invalid --agent-id: {args.agent_id!r}",
            hint="Use letters, digits, dot, dash or underscore (e.g. impl-codex, verify-claude-r2).",
        )
    model = _clean_text(args.model, MAX_AGENT_TITLE)
    if not model:
        raise OrchError("--model must not be empty", hint="Pass the model this agent runs on (e.g. --model claude-opus-5-5).")
    if args.thread_link is not None and clean_thread_link(args.thread_link) is None:
        raise OrchError(
            f"invalid --thread-link: {args.thread_link!r}",
            hint=f"Pass the thread's own link, which starts with {THREAD_LINK_PREFIX}",
        )
    if args.round is not None and args.round < 1:
        raise OrchError("--round must be 1 or greater")
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        task = get_task(ledger, args.task_id)
        agents = ensure_agents(task)
        if any(a.get("id") == agent_id for a in agents):
            raise OrchError(
                f"agent ID already exists on {task['id']}: {agent_id}",
                hint=f"Update it with agent-update {task['id']} --agent-id {agent_id} ..., or pick a new ID for a new round.",
            )
        if len(agents) >= MAX_AGENTS_PER_TASK:
            raise OrchError(f"task {task['id']} already has {len(agents)} agents")
        now = utc_now()
        status = args.status or "running"
        agent = {
            "id": agent_id,
            "role": args.role,
            "model": model,
            "title": _clean_text(args.title, MAX_AGENT_TITLE) or None,
            "brief": _clean_block(args.brief, MAX_AGENT_BRIEF) or None,
            "status": status,
            "summary": None,
            "detail": None,
            "findings": [],
            "thread_id": _clean_text(args.thread_id, 200) or None,
            "thread_link": clean_thread_link(args.thread_link),
            "worktree": str(pathlib.Path(args.worktree).resolve()) if args.worktree else None,
            "round": args.round or 1,
            "started_at": now,
            "finished_at": now if status in AGENT_FINAL_STATUSES else None,
            "updated_at": now,
        }
        agents.append(agent)
        task["updated_at"] = now
        save_ledger(common_dir, ledger, f"派出成员 {task['id']} · {agent['id']}")
        return {"task_id": task["id"], "phase": task.get("phase"), "agent": agent, "agents": normalize_agents(task)}


def cmd_agent_update(args: argparse.Namespace) -> Dict[str, Any]:
    """Record a sub-agent's progress, verdict, receipt or review findings."""
    _, _, common_dir = resolve_repo_paths(args.repo)
    fields = (args.status, args.summary, args.detail, args.findings, args.thread_id, args.thread_link)
    if all(value is None for value in fields):
        raise OrchError(
            "nothing to record",
            hint="Pass at least one of --status, --summary, --detail, --findings, --thread-id, --thread-link.",
        )
    if args.thread_link is not None and clean_thread_link(args.thread_link) is None:
        raise OrchError(
            f"invalid --thread-link: {args.thread_link!r}",
            hint=f"Pass the thread's own link, which starts with {THREAD_LINK_PREFIX}",
        )
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        task = get_task(ledger, args.task_id)
        ensure_agents(task)
        agent = get_agent(task, args.agent_id)
        now = utc_now()
        if args.status is not None and args.status != agent.get("status"):
            agent["status"] = args.status
            agent["finished_at"] = now if args.status in AGENT_FINAL_STATUSES else None
        if args.summary is not None:
            agent["summary"] = _clean_block(args.summary, MAX_AGENT_SUMMARY) or None
        if args.detail is not None:
            agent["detail"] = _clean_text(args.detail, MAX_STEP_DETAIL) or None
        if args.findings is not None:
            cleaned = [text for text in (_clean_block(item, MAX_AGENT_FINDING) for item in args.findings) if text]
            if len(cleaned) > MAX_AGENT_FINDINGS:
                raise OrchError(
                    f"too many findings ({len(cleaned)}); at most {MAX_AGENT_FINDINGS} are kept",
                    hint="Merge related findings into one line each.",
                )
            agent["findings"] = cleaned
        if args.thread_id is not None:
            agent["thread_id"] = _clean_text(args.thread_id, 200) or None
        if args.thread_link is not None:
            agent["thread_link"] = clean_thread_link(args.thread_link)
        agent.pop("derived", None)  # explicitly maintained from now on
        agent["updated_at"] = now
        task["updated_at"] = now
        progress = {"approved": "复核通过", "changes_requested": "复核要求返修", "failed": "执行失败",
                    "cancelled": "已取消", "done": "执行完成", "running": "更新成员进度"}
        save_ledger(common_dir, ledger, f"{task['id']} · {progress[agent['status']]} · {agent['id']}")
        return {"task_id": task["id"], "phase": task.get("phase"), "agent": agent, "agents": normalize_agents(task)}


def cmd_ask(args: argparse.Namespace) -> Dict[str, Any]:
    """File (or reword) a decision for the user; the board shows it as buttons."""
    _, _, common_dir = resolve_repo_paths(args.repo)
    title = _clean_text(args.title, MAX_ATTENTION_TITLE)
    if not title:
        raise OrchError("--title must not be empty", hint="Put the question itself in --title.")
    options = [parse_option(raw) for raw in args.option or []]
    by_id = {opt["id"]: opt for opt in options}
    if len(by_id) != len(options):
        raise OrchError("two --option entries share an id", hint="Give each option its own id.")
    if len(options) > MAX_ATTENTION_OPTIONS:
        raise OrchError(f"too many options ({len(options)}); at most {MAX_ATTENTION_OPTIONS}", hint="Merge close options, or split the question.")
    if sum(1 for opt in options if opt["recommended"]) > 1:
        raise OrchError("more than one option is marked recommended", hint="Mark the single option you would pick.")
    if not options and not args.allow_note:
        raise OrchError("nothing to answer with", hint='Pass at least one --option "id:显示文案", or --allow-note for a free-text answer.')
    for raw in args.hint or []:
        oid, sep, text = str(raw).partition(":")
        if not sep or oid.strip() not in by_id:
            raise OrchError(f"invalid --hint: {raw!r}", hint='Write it as "<option id>:一句话说明", for an option given in this call.')
        by_id[oid.strip()]["hint"] = _clean_text(text, MAX_OPTION_HINT) or None
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        items = _attention_items(ledger)
        if args.task:
            get_task(ledger, args.task)
        item_id = str(args.id or "").strip()
        if not item_id:
            numbers = [int(str(i.get("id"))[1:]) for i in items if re.match(r"^A\d+$", str(i.get("id")))]
            item_id = f"A{max(numbers or [0]) + 1}"
        if not _AGENT_ID.match(item_id):
            raise OrchError(f"invalid --id: {args.id!r}", hint="Use letters, digits, dot, dash or underscore (e.g. A1).")
        existing = next((i for i in items if str(i.get("id")) == item_id), None)
        prior = attention_view(existing) if existing is not None else None
        if prior and prior["status"] == "answered" and not prior["acknowledged"]:
            raise OrchError(
                f"{item_id} has an answer that was not picked up yet",
                hint="Run wait-attention --ack to read it first, then ask again (or use a new --id).",
                details={"item": prior},
            )
        now = utc_now()
        item = {
            "id": item_id,
            "task_id": args.task or None,
            "title": title,
            "context": _clean_block(args.context, MAX_ATTENTION_CONTEXT) or None,
            "options": options,
            "allow_note": bool(args.allow_note),
            "status": "pending",
            "chosen": None,
            "chosen_label": None,
            "note": None,
            # rewording a question still on the board keeps its place; asking again starts a new one
            "created_at": (prior["created_at"] if prior and prior["status"] == "pending" else None) or now,
            "answered_at": None,
            "acknowledged": False,
        }
        reworded = bool(prior and prior["status"] == "pending")
        if reworded:
            items[items.index(existing)] = item
        else:
            if existing is not None:
                items.remove(existing)
            items.append(item)
        resolved = [i for i in items if attention_view(i)["status"] == "resolved"]
        for old in resolved[: max(0, len(resolved) - MAX_RESOLVED_ATTENTION_KEPT)]:
            items.remove(old)
        save_ledger(common_dir, ledger, f"提交拍板事项 {item['id']}")
        return {"item": attention_view(item), "updated": reworded, "pending": _unanswered_ids(ledger)}


def cmd_attention_answer(args: argparse.Namespace) -> Dict[str, Any]:
    """Record the user's answer to a pending item (what a click on the board does)."""
    _, _, common_dir = resolve_repo_paths(args.repo)
    return {"item": answer_attention(common_dir, args.item_id, args.chosen, args.note)}


def cmd_attention_resolve(args: argparse.Namespace) -> Dict[str, Any]:
    """Close an item the user settled in chat, so it leaves the board and no watcher fires for it."""
    _, _, common_dir = resolve_repo_paths(args.repo)
    with state_lock(common_dir):
        ledger = load_ledger(common_dir)
        item = _get_attention(ledger, args.item_id)
        before = attention_view(item)
        if args.chosen is not None:
            item["chosen_label"] = _option_label(item, args.chosen)
            item["chosen"] = args.chosen
        if args.note is not None:
            item["note"] = _clean_block(args.note, MAX_ATTENTION_NOTE) or None
        item["status"] = "resolved"
        item["acknowledged"] = True
        item["answered_at"] = before["answered_at"] or utc_now()
        _resume_after_decision(ledger)
        save_ledger(common_dir, ledger, f"已处理拍板事项 {item['id']}")
        return {
            "item": attention_view(item),
            "already_resolved": before["status"] == "resolved",
            "pending": _unanswered_ids(ledger),
        }


def _file_signature(path: pathlib.Path) -> Optional[Tuple[int, int, int]]:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ino, st.st_size)


def cmd_wait_attention(args: argparse.Namespace) -> Dict[str, Any]:
    """Block until the user answers something, or nothing is left to wait for.

    Sleeps between cheap stat() calls and re-reads the ledger only when the file changed, so a
    watcher left in the background costs nothing.
    """
    _, _, common_dir = resolve_repo_paths(args.repo)
    if args.timeout < 0:
        raise OrchError("--timeout must be 0 (wait until answered) or a positive number of seconds")
    started_at = utc_now()
    write_watcher(common_dir, started_at)
    try:
        return _wait_attention(args, common_dir, started_at)
    finally:
        clear_watcher(common_dir)


def _wait_attention(args: argparse.Namespace, common_dir: pathlib.Path, started_at: str) -> Dict[str, Any]:
    path = ledger_path_for(common_dir)
    deadline = time.monotonic() + args.timeout if args.timeout else None
    seen: Optional[Tuple[int, int, int]] = None
    pending: List[str] = []
    first = True
    beat = time.monotonic()
    while True:
        if time.monotonic() - beat >= WATCHER_HEARTBEAT_SECONDS:
            beat = time.monotonic()
            write_watcher(common_dir, started_at)
        signature = _file_signature(path)
        if first or signature != seen:
            first, seen = False, signature
            ledger = load_ledger(common_dir)
            if _unread_answers(ledger):
                answers = take_answers(common_dir, args.ack)
                ledger = load_ledger(common_dir)
                if answers:  # empty only when the control plane closed them in the meantime
                    return {"answers": answers, "acknowledged": bool(args.ack), "pending": _unanswered_ids(ledger)}
            pending = _unanswered_ids(ledger)
            if not pending:
                return {"answers": [], "all_resolved": True}
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                return {"answers": [], "timed_out": True, "pending": pending}
            time.sleep(min(WAIT_ATTENTION_POLL_SECONDS, left))
        else:
            time.sleep(WAIT_ATTENTION_POLL_SECONDS)


def ui_state_path_for(common_dir: pathlib.Path) -> pathlib.Path:
    return state_dir_for(common_dir) / "ui.json"


def load_ui_module():
    """Load the sibling pm_ui.py (live board server) without requiring it on sys.path."""
    import importlib.util

    existing = sys.modules.get("pm_ui")
    if existing is not None:
        return existing
    sys.modules.setdefault("pm_ctl", sys.modules[__name__])
    path = pathlib.Path(__file__).resolve().parent / "pm_ui.py"
    if not path.is_file():
        raise OrchError(f"live board module not found: {path}")
    spec = importlib.util.spec_from_file_location("pm_ui", str(path))
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules["pm_ui"] = module
    try:
        spec.loader.exec_module(module)  # type: ignore[union-attr]
    except Exception:
        sys.modules.pop("pm_ui", None)
        raise
    return module


PROJECT_EVENTS = {
    "goal-set": "更新项目目标", "pulse-set": "更新推进计划",
    "milestone-add": "新增里程碑", "milestone-update": "更新里程碑", "milestone-remove": "移除里程碑",
    "risk-add": "登记风险", "risk-update": "更新风险", "risk-resolve": "解决风险",
    "health-config": "更新健康探针",
}


def cmd_project(args: argparse.Namespace) -> Dict[str, Any]:
    """Partial updates share the task ledger's lock and atomic replacement."""
    cwd, _, common = resolve_repo_paths(args.repo)
    command = args.command
    kind, action = command.split("-")
    event = PROJECT_EVENTS[command]
    with state_lock(common):
        ledger = load_ledger(common)
        now = utc_now()
        if kind == "health":
            config = None
            if not args.clear:
                path = pathlib.Path(args.cwd).expanduser().resolve() if args.cwd else home_worktree_from_ledger(ledger, cwd)
                if not path.is_dir() or not args.cmd.strip() or min(args.interval, args.timeout) < 1:
                    raise OrchError("请提供有效的目录、非空命令和正整数秒数")
                config = dict(cmd=args.cmd, cwd=str(path), interval=args.interval, timeout=args.timeout,
                              label=args.label.strip() or "线上健康")
            ledger["health_probe"] = config
            result = {"health_probe": config}
        else:
            if kind in ("pulse", "goal"):
                item = ledger[kind]
            else:
                items = ledger[kind + "s"]
                rid = args.id
                if rid is None:
                    used = {row["id"] for row in items}
                    rid = next(kind[0].upper() + str(n) for n in range(1, len(items) + 2)
                               if kind[0].upper() + str(n) not in used)
                item = next((row for row in items if row["id"] == rid), None)
                if action == "add":
                    if item or not rid.strip():
                        raise OrchError(f"编号重复或为空：{rid}")
                    item = {"id": rid}
                    if kind == "milestone":
                        item.update(track="主线", status="planned", task_ids=[], note="")
                    else:
                        item.update(severity="medium", kind="followup", task_id=None, detail="", disposal="",
                                    status="deferred" if args.kind == "deferred" else "open", created_at=now)
                    items.append(item)
                elif item is None:
                    raise OrchError(f"找不到记录：{rid}")
                if action == "remove":
                    items.remove(item)
                elif action == "resolve":
                    item["status"] = "resolved"
                event += " " + rid

            changes = {key: value.strip() if isinstance(value, str) else value
                       for key, value in vars(args).items()
                       if key not in ("command", "func", "repo", "json", "id") and value is not None}
            if not changes and action in ("set", "update"):
                raise OrchError("请指定要更新的内容")
            if any(not changes.get(k, True) for k in ("track", "title")):
                raise OrchError("标题和轨道不能为空")
            if "task_ids" in changes:
                changes["task_ids"] = list(dict.fromkeys(changes["task_ids"]))
                for tid in changes["task_ids"]:
                    get_task(ledger, tid)
            if changes.get("task_id"):
                get_task(ledger, changes["task_id"])
            if action != "remove":
                item.update(changes, updated_at=now)
            result = {kind: item}
        save_ledger(common, ledger, event)
        return result


def _project_commands(sub) -> None:
    for name, help_text in PROJECT_EVENTS.items():
        parser = sub.add_parser(name, help=help_text)
        parser.set_defaults(func=cmd_project)
        kind, action = name.split("-")
        if kind == "health":
            source = parser.add_mutually_exclusive_group(required=True)
            source.add_argument("--cmd", help="可信的只读命令，标准输出为 JSON")
            source.add_argument("--clear", action="store_true")
            parser.add_argument("--cwd")
            parser.add_argument("--interval", type=int, default=60)
            parser.add_argument("--timeout", type=int, default=15)
            parser.add_argument("--label", default="线上健康")
        elif kind == "pulse":
            parser.add_argument("--mode", choices=("advancing", "waiting_user", "milestone_done", "paused"))
            for flag in ("headline", "next-step", "runway-until", "next-human-gate"):
                parser.add_argument("--" + flag)
        elif kind == "goal":
            parser.add_argument("--title")
            parser.add_argument("--summary")
        else:
            parser.add_argument("--id" if action == "add" else "id")
            if action == "remove":
                continue
            if action == "resolve":
                parser.add_argument("--disposal")
                continue
            parser.add_argument("--title", required=action == "add")
            if kind == "milestone":
                parser.add_argument("--track")
                parser.add_argument("--status", choices=("planned", "in_progress", "done", "blocked"))
                parser.add_argument("--task-ids", nargs="*")
                parser.add_argument("--note")
            else:
                parser.add_argument("--severity", choices=("high", "medium", "low"))
                parser.add_argument("--kind", choices=("escalation", "deferred", "blocker", "followup"))
                parser.add_argument("--status", choices=("open", "deferred", "resolved"))
                parser.add_argument("--task-id")
                parser.add_argument("--detail")
                parser.add_argument("--disposal")


def cmd_serve(args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    cur_wt, _, common_dir = resolve_repo_paths(args.repo)
    return load_ui_module().serve_command(args, common_dir=common_dir, cwd=cur_wt)


def format_human(cmd: str, payload: Dict[str, Any]) -> str:
    if cmd == "status":
        lines = [
            f"Repo (home): {payload['home_worktree']}",
            f"Staging: {payload['staging_branch']} ({payload['staging_sha']}) | commits ahead of base: {len(payload['staging_commits'])} | home drifted: {payload['main_drifted']}",
        ]
        if payload["main_drifted"]:
            lines.append("  Home drift files: " + ", ".join(payload["main_drift_files"][:10]))
        if not payload["tasks"]:
            lines.append("Tasks: (none)")
        else:
            lines.append("Tasks:")
            for t in payload["tasks"]:
                deltas = f" +{t['pending_deltas']} delta" if t["pending_deltas"] else ""
                mc = f" commit={t['merge_commit']}" if t.get("merge_commit") else ""
                wt = " wt=ok" if t["worktree_exists"] else (" wt=missing" if t["worktree"] else "")
                lines.append(
                    f"  {t['id']} [{t['profile']}/{t['tier']}] phase={t['phase']}{deltas}{mc}{wt} | {t['title']}"
                )
        for item in payload.get("attention") or []:
            state = "waiting for the user" if item["status"] == "pending" else f"answered: {item['chosen_label'] or item['note']} (not picked up yet)"
            lines.append(f"Decision {item['id']} [{state}] {item['title']}")
        if payload["untracked_worktrees"]:
            lines.append(f"Untracked worktrees: {len(payload['untracked_worktrees'])}")
        return "\n".join(lines)
    if cmd == "step":
        marks = {"done": "[x]", "in_progress": "[>]", "pending": "[ ]", "failed": "[!]"}
        lines = [f"{payload['task_id']} phase={payload['phase']}"]
        for s in payload["steps"]:
            detail = f" - {s['detail']}" if s.get("detail") else ""
            lines.append(f"{'    ' if s['sub'] else '  '}{marks[s['status']]} {s['label']}{detail}")
        if payload.get("note"):
            lines.append(f"  note: {payload['note']}")
        return "\n".join(lines)
    if cmd in ("agent-add", "agent-update"):
        marks = {"running": "[>]", "done": "[x]", "approved": "[x]", "changes_requested": "[!]", "failed": "[!]", "cancelled": "[-]"}
        lines = [f"{payload['task_id']} phase={payload['phase']}"]
        for a in payload["agents"]:
            rnd = f" r{a['round']}" if a["round"] > 1 else ""
            lines.append(f"  {marks[a['status']]} {a['id']} [{a['role']}{rnd}] {a['model'] or '-'} status={a['status']}")
        return "\n".join(lines)
    if cmd in ("ask", "attention-answer", "attention-resolve"):
        item = payload["item"]
        line = f"{item['id']} [{item['status']}] {item['title']}"
        if item["status"] == "pending":
            choices = ", ".join(f"{o['id']}{'*' if o['recommended'] else ''}" for o in item["options"])
            return line + f" | options: {choices or '(note only)'}"
        answer = " / ".join(text for text in (item["chosen_label"], item["note"]) if text)
        return line + (f" | {answer}" if answer else "")
    if cmd == "wait-attention":  # read by the control plane, so always the same JSON
        return json.dumps({"ok": True, **payload}, ensure_ascii=False, indent=2)
    if cmd == "serve":
        if payload.get("running"):
            how = "already running" if payload.get("reused") else "running"
            return f"Board {how}: {payload['url']} (pid {payload['pid']})"
        if payload.get("stopped"):
            return f"Board stopped (pid {payload['pid']})"
        return "Board is not running"
    return json.dumps(payload, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pm_ctl.py",
        description="Control-plane task ledger, write-set conflict check, staging worktree, Merge Train, and Deploy Train CLI.",
    )
    parser.add_argument("--repo", help="Path inside target git repository (defaults to cwd).")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    sub = parser.add_subparsers(dest="command", required=True)

    _project_commands(sub)
    p_init = sub.add_parser("init", help="Initialize project-manager baseline snapshot, staging branch, and staging worktree.")
    p_init.add_argument("--base-ref", default=DEFAULT_BASE_REF)
    p_init.add_argument("--staging-branch", default=DEFAULT_STAGING_BRANCH)
    p_init.add_argument("--land-mode", choices=VALID_LAND_MODES, default=None, help="working-tree (default) or ship.")
    p_init.add_argument("--main-thread-id", help="Main project-manager T3 threadId (for child callbacks).")
    p_init.add_argument("--group-id", help="T3 sidebar thread group ID shared with spawned task threads.")
    p_init.add_argument("--group-name", help="T3 sidebar thread group name.")
    p_init.add_argument("--reset", action="store_true", help="Re-capture baseline and reset staging branch.")
    p_init.add_argument("--force", action="store_true", help="Allow --reset even with un-handed-off staging commits.")
    p_init.set_defaults(func=cmd_init)

    p_ctx = sub.add_parser("context", help="Initialize PM notes without touching the task ledger.")
    p_ctx.add_argument("--record", metavar="CONCLUSION", help="Save a notable case from stdin and index it.")
    p_ctx.set_defaults(func=cmd_context)

    p_status = sub.add_parser("status", aliases=["reconcile"], help="Reconcile ledger against live git worktrees and staging branch.")
    p_status.set_defaults(func=cmd_status)

    p_cc = sub.add_parser("check-conflicts", help="Check write-set overlaps against active tasks.")
    p_cc.add_argument("--write-set", nargs="+", required=True, help="Relative files, directories, or globs.")
    p_cc.add_argument("--exclude", help="Task ID to exclude from overlap check.")
    p_cc.set_defaults(func=cmd_check_conflicts)

    p_add = sub.add_parser("task-add", help="Register a new orchestrated task in the ledger.")
    p_add.add_argument("--id", help="Optional explicit task ID (defaults to T1, T2, ...).")
    p_add.add_argument("--title", required=True, help="Short imperative task summary.")
    p_add.add_argument("--profile", choices=VALID_PROFILES, default="worker")
    p_add.add_argument("--carrier", choices=VALID_CARRIERS, default=None, help="thread_launch, thread_fork, delegate, or direct.")
    p_add.add_argument("--tier", choices=VALID_TIERS, default="standard")
    p_add.add_argument("--phase", choices=VALID_PHASES)
    p_add.add_argument("--model", help="Assigned model/provider label.")
    p_add.add_argument("--write-set", nargs="*", default=[])
    p_add.add_argument("--depends-on", nargs="*", default=[])
    p_add.add_argument("--child-thread")
    p_add.add_argument("--thread-link", help=f"Child thread link ({THREAD_LINK_PREFIX}...).")
    p_add.add_argument("--task-handle")
    p_add.add_argument("--worktree")
    p_add.add_argument("--branch")
    p_add.add_argument("--fail-on-conflict", action="store_true")
    p_add.add_argument("--steps", nargs="*", default=[], help="Custom step names for the live board (defaults follow --profile).")
    p_add.add_argument("--review-required", action="store_true", help="High-risk change: an independent review comes first, so `merge --self` is refused.")
    p_add.set_defaults(func=cmd_task_add)

    p_upd = sub.add_parser("task-update", help="Update an existing task's phase, handle, worktree, or write-set.")
    p_upd.add_argument("task_id")
    p_upd.add_argument("--phase", choices=VALID_PHASES)
    p_upd.add_argument("--profile", choices=VALID_PROFILES)
    p_upd.add_argument("--carrier", choices=VALID_CARRIERS)
    p_upd.add_argument("--tier", choices=VALID_TIERS)
    p_upd.add_argument("--model")
    p_upd.add_argument("--reported-model", help="Model reported by the provider, when available.")
    p_upd.add_argument("--child-thread")
    p_upd.add_argument("--thread-link")
    p_upd.add_argument("--task-handle")
    p_upd.add_argument("--worktree")
    p_upd.add_argument("--branch")
    p_upd.add_argument("--add-write-set", nargs="*", default=[])
    p_upd.add_argument("--summary")
    p_upd.add_argument("--clear-deltas", action="store_true")
    p_upd.add_argument("--review-required", dest="review_required", action="store_true", default=None, help="Require an independent review before merging (blocks `merge --self`).")
    p_upd.add_argument("--no-review-required", dest="review_required", action="store_false", help="Lift --review-required.")
    p_upd.set_defaults(func=cmd_task_update)

    p_delta = sub.add_parser("task-delta", help="Append a queued scope expansion delta to an active task.")
    p_delta.add_argument("task_id")
    p_delta.add_argument("--text", required=True)
    p_delta.add_argument("--add-write-set", nargs="*", default=[])
    p_delta.set_defaults(func=cmd_task_delta)

    p_sync = sub.add_parser("sync-worker", help="Align an isolated worker linked worktree to pm/staging (or --at ref).")
    p_sync.add_argument("--task-id", help="Optional task ID to bind this worktree and base SHA.")
    p_sync.add_argument("--at", help="Pin worker to an explicit ref/SHA instead of latest pm/staging.")
    p_sync.add_argument("--carry-from", help="Carry uncommitted changes from a prior worker worktree onto the synced base.")
    p_sync.add_argument("--carry-base-sha", help="Explicit base SHA for --carry-from (defaults to task's prior worker_base_sha).")
    p_sync.add_argument("--force", action="store_true", help="Discard uncommitted changes inside the worker worktree.")
    p_sync.set_defaults(func=cmd_sync_worker)

    p_merge = sub.add_parser("merge", help="Merge a completed task's changes into pm/staging as one commit.")
    p_merge.add_argument("task_id")
    p_merge.add_argument("--from", dest="source", help="Worker worktree path or branch ref.")
    p_merge.add_argument("--base-sha", help="Explicit base commit SHA for the worker diff.")
    p_merge.add_argument("--message", help="Commit message for staging branch.")
    p_merge.add_argument("--check-write-set", action="store_true", help="Fail if changed files fall outside write_set.")
    p_merge.add_argument(
        "--allow-disjoint-expansion",
        action="store_true",
        help="With --check-write-set, auto-expand write_set for user-steered extra files if disjoint from all other active tasks.",
    )
    p_merge.add_argument("--cleanup-worktree", action="store_true", help="Safely remove the merged task worktree and temp branch after committing.")
    p_merge.add_argument("--dry-run", action="store_true", help="Verify clean apply without committing.")
    p_merge.add_argument("--allow-empty", action="store_true", help="Allow empty diff when merging from a git ref.")
    p_merge.add_argument(
        "--self",
        dest="self_merge",
        action="store_true",
        help="A worker merging its own task: only plain worker/impl tasks with no pending follow-ups; implies --check-write-set.",
    )
    p_merge.add_argument("--auto-handoff", dest="auto_handoff", action="store_true", default=None, help="After merging, lay the change onto the home worktree (default in working-tree mode).")
    p_merge.add_argument("--no-auto-handoff", dest="auto_handoff", action="store_false", help="Merge only; leave the home worktree alone.")
    p_merge.set_defaults(func=cmd_merge)

    p_cwt = sub.add_parser("cleanup-worktree", help="Safely remove a completed or cancelled task's isolated worktree and temporary branch.")
    p_cwt.add_argument("task_id")
    p_cwt.add_argument("--worktree", help="Optional explicit worktree path to remove (defaults to task's recorded worktree).")
    p_cwt.add_argument("--force", action="store_true", help="Remove even if the worktree has unmerged changes or task is still active.")
    p_cwt.set_defaults(func=cmd_cleanup_worktree)

    p_rev = sub.add_parser("revert", help="Take a merged task back out of pm/staging (git revert) and out of the home worktree.")
    p_rev.add_argument("task_id")
    p_rev.add_argument("--reason", help="One line on why it was withdrawn.")
    p_rev.add_argument("--auto-handoff", dest="auto_handoff", action="store_true", default=True)
    p_rev.add_argument("--no-auto-handoff", dest="auto_handoff", action="store_false", help="Revert on pm/staging only; leave the home worktree alone.")
    p_rev.set_defaults(func=cmd_revert)

    p_ds = sub.add_parser("deploy-status", help="What pm/staging holds beyond the last deployed commit, active deploy lease, and milestone readiness.")
    p_ds.set_defaults(func=cmd_deploy_status)

    p_dc = sub.add_parser("deploy-claim", help="Claim an exclusive non-blocking deploy lease for the current pm/staging milestone.")
    p_dc.add_argument("--target", help="Deployment target name (e.g. kb-maint).")
    p_dc.add_argument("--holder", help="Who holds this deploy lease (defaults to main).")
    p_dc.add_argument("--ttl", type=int, default=DEFAULT_DEPLOY_LEASE_TTL, help="Lease TTL in seconds (default 900).")
    p_dc.set_defaults(func=cmd_deploy_claim)

    p_df = sub.add_parser("deploy-finish", help="Finish a claimed deploy lease, advance deployed_sha, and report whether new merges need a follow-on deploy.")
    p_df.add_argument("--lease-id", required=True)
    p_df.add_argument("--sha", help="Optional explicit deployed commit SHA on pm/staging (defaults to lease target_sha).")
    p_df.set_defaults(func=cmd_deploy_finish)

    p_dfail = sub.add_parser("deploy-fail", help="Release a claimed deploy lease on failure without advancing deployed_sha.")
    p_dfail.add_argument("--lease-id", required=True)
    p_dfail.add_argument("--reason", help="Short failure reason.")
    p_dfail.set_defaults(func=cmd_deploy_fail)

    p_dm = sub.add_parser("deploy-mark", help="Record that a pm/staging commit is now deployed.")
    p_dm.add_argument("--sha", required=True, help="The deployed commit (SHA or ref on pm/staging).")
    p_dm.add_argument("--target", help="Where it was deployed (e.g. kb-maint).")
    p_dm.set_defaults(func=cmd_deploy_mark)

    p_sm = sub.add_parser("ship-mark", help="In ship mode, mark pm/staging commits up to --sha as pushed/shipped.")
    p_sm.add_argument("--sha", required=True, help="The shipped commit (SHA or ref on pm/staging).")
    p_sm.add_argument("--remote-sha", help="Optional pushed commit SHA on the remote branch.")
    p_sm.set_defaults(func=cmd_ship_mark)

    p_ho = sub.add_parser("handoff", help="Deliver staging commits to the user for review (commits, working-tree, or patch).")
    p_ho.add_argument("--mode", choices=("commits", "working-tree", "patch"), default="commits")
    p_ho.add_argument("--output", help="Output file path when --mode patch.")
    p_ho.add_argument("--force", action="store_true")
    p_ho.set_defaults(func=cmd_handoff)

    p_cl = sub.add_parser("cleanup", help="Remove staging worktree, ledger, and optionally pm branches.")
    p_cl.add_argument("--drop-branches", action="store_true")
    p_cl.add_argument("--force", action="store_true")
    p_cl.set_defaults(func=cmd_cleanup)

    p_step = sub.add_parser("step", help="Record fine-grained progress on a task (callable from any worktree of the repo).")
    p_step.add_argument("task_id")
    p_step.add_argument("--done", action="append", metavar="STEP", help="Step that just finished (repeatable).")
    p_step.add_argument("--start", action="append", metavar="STEP", help="Step now in progress (repeatable).")
    p_step.add_argument("--fail", action="append", metavar="STEP", help="Step that failed (repeatable).")
    p_step.add_argument("--detail", help="Short detail for the step named in this call (else the step in progress).")
    p_step.add_argument("--note", help="One-line current situation of the whole task.")
    p_step.set_defaults(func=cmd_step)

    p_aadd = sub.add_parser("agent-add", help="Register a sub-agent (one delegate_task) working on a task.")
    p_aadd.add_argument("task_id")
    p_aadd.add_argument("--agent-id", required=True, help="Stable ID unique within the task (e.g. impl-codex, verify-claude-r2).")
    p_aadd.add_argument("--role", required=True, choices=AGENT_ROLES)
    p_aadd.add_argument("--model", required=True, help="Model this agent runs on.")
    p_aadd.add_argument("--title", help="Short human title (defaults to model + role on the board).")
    p_aadd.add_argument("--brief", help="Summary of what this agent was asked to do.")
    p_aadd.add_argument("--thread-id", help="Child thread ID returned by delegate_task.")
    p_aadd.add_argument("--thread-link", help=f"Child thread link ({THREAD_LINK_PREFIX}...).")
    p_aadd.add_argument("--worktree", help="Isolated worktree this agent works in.")
    p_aadd.add_argument("--round", type=int, help="Round number for repeated review/fix rounds (default 1).")
    p_aadd.add_argument("--status", choices=AGENT_STATUSES, default="running")
    p_aadd.set_defaults(func=cmd_agent_add)

    p_aupd = sub.add_parser("agent-update", help="Record a sub-agent's status, receipt, progress or review findings.")
    p_aupd.add_argument("task_id")
    p_aupd.add_argument("--agent-id", required=True)
    p_aupd.add_argument("--status", choices=AGENT_STATUSES)
    p_aupd.add_argument("--summary", help="Handoff receipt or conclusion.")
    p_aupd.add_argument("--detail", help="One-line current situation while running.")
    p_aupd.add_argument("--findings", nargs="*", help="Review findings, one per argument (replaces the list; pass none to clear).")
    p_aupd.add_argument("--thread-id")
    p_aupd.add_argument("--thread-link")
    p_aupd.set_defaults(func=cmd_agent_update)

    p_ask = sub.add_parser("ask", help="File a decision for the user; the board shows it as buttons.")
    p_ask.add_argument("--id", help="Stable ID (defaults to A1, A2, ...). Reusing the ID of a question still open rewords it.")
    p_ask.add_argument("--task", help="Task this decision belongs to.")
    p_ask.add_argument("--title", required=True, help="The question, in one line.")
    p_ask.add_argument("--context", help="One or two sentences of background.")
    p_ask.add_argument("--option", action="append", metavar="ID:LABEL[:recommended]", help="One choice (repeatable); mark at most one as recommended.")
    p_ask.add_argument("--hint", action="append", metavar="ID:TEXT", help="One line under an option saying what picking it means (repeatable).")
    p_ask.add_argument("--allow-note", action="store_true", help="Let the user add a line of text, or answer with text alone.")
    p_ask.set_defaults(func=cmd_ask)

    p_ans = sub.add_parser("attention-answer", help="Record the user's answer to a pending decision (what a click on the board does).")
    p_ans.add_argument("item_id")
    p_ans.add_argument("--chosen", help="ID of the picked option.")
    p_ans.add_argument("--note", help="The user's added text (only for items filed with --allow-note).")
    p_ans.set_defaults(func=cmd_attention_answer)

    p_res = sub.add_parser("attention-resolve", help="Close a decision the user settled in chat, so it leaves the board.")
    p_res.add_argument("item_id")
    p_res.add_argument("--chosen", help="ID of the option the user went with, if any.")
    p_res.add_argument("--note", help="What the user said.")
    p_res.set_defaults(func=cmd_attention_resolve)

    p_wait = sub.add_parser("wait-attention", help="Block until the user answers a decision; prints the answers as JSON.")
    p_wait.add_argument("--timeout", type=float, default=0, help="Seconds to wait; 0 (default) waits until answered.")
    p_wait.add_argument("--ack", action="store_true", help="Mark the returned answers as picked up, so the next wait does not return them again.")
    p_wait.set_defaults(func=cmd_wait_attention)

    p_srv = sub.add_parser("serve", help="Serve the live board on the local loopback interface.")
    p_srv.add_argument("--host", default="127.0.0.1", help="Loopback address only.")
    p_srv.add_argument("--port", type=int, default=0, help="0 picks a free port.")
    p_srv.add_argument("--daemon", action="store_true", help="Run in the background; reuses a healthy running board.")
    p_srv.add_argument("--stop", action="store_true", help="Stop the background board.")
    p_srv.add_argument("--status", action="store_true", help="Report whether the background board is running.")
    p_srv.set_defaults(func=cmd_serve)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        payload = args.func(args)
    except OrchError as exc:
        err_obj: Dict[str, Any] = {"ok": False, "error": str(exc)}
        if exc.hint:
            err_obj["hint"] = exc.hint
        if exc.details:
            err_obj["details"] = exc.details
        if args.json:
            sys.stdout.write(json.dumps(err_obj, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stderr.write(f"ERROR: {exc}\n")
            if exc.hint:
                sys.stderr.write(f"NEXT: {exc.hint}\n")
        return 1

    if payload is None:  # foreground `serve` already printed its own ready line
        return 0
    if args.json:
        sys.stdout.write(json.dumps({"ok": True, **payload}, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(format_human(args.command, payload) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Live board for project-manager: a loopback HTTP server plus one self-contained page.

Python 3.8+ standard library only. The server reads <git-common-dir>/pm/ledger.json on
in the background, sampling the configured health probe and asking git (read-only) about the
files that task has changed. It writes in two places only, both through pm_ctl under the
ledger lock and both only for a request from its own page: the user's answer to a decision the
control plane filed with `pm_ctl.py ask`, and a retry of laying merged changes onto the
home worktree (the same guarded `handoff --mode working-tree` the control plane runs, with no
model turn in between). Wording, grouping and status mapping are decided here so the page only
renders.

  GET  /                            the page (board, and `#task/<id>` for one task)
  GET  /api/state                   every task, grouped for the board, plus decisions waiting for the user
  GET  /api/task/<id>               one task in full: agents, steps, scope, live file changes
  POST /api/attention/<id>/answer   the user's pick; same-origin requests from the page only
  POST /api/health/refresh          request a fresh probe sample (same-origin only)
  POST /api/handoff/retry           lay what is merged onto the home worktree; same-origin only

Started through `pm_ctl.py serve`; the background instance records itself in
<git-common-dir>/pm/ui.json and exits by itself once that record is gone.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import http.server
import importlib.util
import json
import os
import pathlib
import re
import selectors
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

_HERE = pathlib.Path(__file__).resolve().parent


def _load_ctl():
    module = sys.modules.get("pm_ctl")
    if module is not None:
        return module
    ctl_path = _HERE / "pm_ctl.py"
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None)
    if main_file and pathlib.Path(main_file).resolve() == ctl_path:
        sys.modules["pm_ctl"] = main_mod  # type: ignore[assignment]
        return main_mod
    spec = importlib.util.spec_from_file_location("pm_ctl", str(ctl_path))
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules["pm_ctl"] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


ctl = _load_ctl()

LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
POLL_INTERVAL_MS = 2000


def _ui_version() -> str:
    """Short id of the code this process serves; an open tab reloads itself when it changes."""
    try:
        return hashlib.sha256(pathlib.Path(__file__).resolve().read_bytes()).hexdigest()[:12]
    except OSError:  # unreadable source: every start still counts as a new version
        return "pid%d-%d" % (os.getpid(), int(time.time()))


UI_VERSION = _ui_version()
STATE_CACHE_SECONDS = 0.8
WATCHDOG_SECONDS = 5.0

# ---- wording: every label the page shows is decided here ---------------------------------------

PROFILE_LABELS = {
    "d-mode": ("自主闭环", "多模型讨论后编写、复核、返修，直到合并"),
    "worker": ("单任务", "一个模型编写并自测，然后合并"),
    "impl": ("单任务", "一个模型编写并自测，然后合并"),
    "verify": ("独立验证", "在隔离环境实测，再由其他模型复核"),
}
# read-only analysis is named by how many models actually take part, not by the profile word
READONLY_PROFILES = ("council", "research")
READONLY_LABELS = {
    False: ("只读调研", "一个模型只读调研，不改代码"),
    True: ("多模型讨论", "多个模型并行只读分析，不改代码"),
}
# the badge at the top right of a task: its current status in three or four characters
STATUS_HINTS = {
    "排队中": "等前面的任务完成后再开始",
    "调研中": "一个模型只读调研，不改代码",
    "讨论中": "多个模型并行只读分析",
    "编写中": "在隔离工作区里改代码并自己跑测试",
    "验证中": "在隔离工作区里实际跑一遍",
    "复核中": "由另一家模型独立检查这次改动",
    "返修中": "按复核发现的问题修改",
    "合并中": "正在把改动并入暂存分支",
    "已合暂存": "改动已并入暂存分支，还没落回你的主目录",
    "已落主目录": "改动已在你的主目录里，可以直接 git diff、git add",
    "已部署": "这单的改动已经部署上线",
    "已撤回": "这单的改动已从暂存分支撤回",
}
# where a merged change is now; every merged task is in exactly one of these
LAND_LABELS = {"staged": "已合暂存", "landed": "已落主目录", "deployed": "已部署"}
REVERTED_LABEL = "已撤回"
# why a merged change is still waiting outside the home worktree -> (reason, what to do next)
LAND_REASONS = {
    ctl.LAND_STAGED_INDEX: ("暂存区有待提交改动", "提交或取消暂存后重试"),
    ctl.LAND_OVERLAP: ("主目录有同文件手改", "交给主控协调，或自己处理后重试"),
    ctl.LAND_PATCH_FAILED: ("改动套不上主目录当前内容", "交给主控处理"),
    ctl.LAND_ERROR: ("落回时出错", "稍后重试，不行就交给主控"),
}
LAND_STAGED_CLEARED = ("暂存区已清空", "现在可以重试")
LAND_RETRY_LABEL = "重试落回主目录"
LAND_FIRST_LABEL = "落回主目录"
STALE_ANSWER_SECONDS = 30
HANDOFF_RETRY_PATH = "/api/handoff/retry"
CLOSED_LABELS = {"merged": "已合并", "done": "已完成", "failed": "失败", "cancelled": "已取消"}
STEP_STATUS_LABELS = {"done": "已完成", "in_progress": "进行中", "pending": "待开始", "failed": "失败"}
SOLO_STEP_LABELS = {"council": ctl.STEP_LABELS["research"], "synthesize": ctl.STEP_LABELS["report"]}
ROLE_LABELS = {
    "implement": "编写",
    "verify": "复核",
    "fix": "返修",
    "council": "讨论",
    "research": "调研",
    "general": "协助",
}
AGENT_STATUS_LABELS = {
    "running": ("运行中", "running"),
    "done": ("已完成", "done"),
    "approved": ("通过", "done"),
    "changes_requested": ("打回返修", "attention"),
    "failed": ("失败", "failed"),
    "cancelled": ("已取消", "cancelled"),
}
SUMMARY_TITLES = {"verify": "复核结论", "council": "结论", "research": "结论"}
FINDINGS_TITLES = {"verify": "复核发现的问题"}
CHANGE_LABELS = {"added": "新增", "deleted": "删除", "renamed": "改名"}
MAX_CARD_AGENTS = 6
MAX_DIFF_FILES = 200
MAX_UNTRACKED_READS = 300  # new files whose lines are counted per refresh ...
MAX_UNTRACKED_BYTES = 512 * 1024  # ... each at most this big ...
MAX_UNTRACKED_TOTAL_BYTES = 4 * 1024 * 1024  # ... and this much in total
GIT_TIMEOUT_SECONDS = 3.0
# decisions waiting for the user
ATTENTION_LABEL = "待你拍板"
RECOMMENDED_BADGE = "推荐"
RECEIPT_PREFIX = "已通知主控："
MAX_RECEIPT_NOTE = 30
MAX_ANSWER_BODY_BYTES = 16 * 1024
REQUEST_MARK_HEADER = "X-Dispatch-Request"
ANSWER_PATH = re.compile(r"^/api/attention/([^/]+)/answer$")
ANSWER_ERRORS = {  # AttentionError.code -> (HTTP status, what the page tells the user)
    "not_found": (404, "这一项已经撤回，不用再选"),
    "not_pending": (409, "这一项已经答复过了"),
    "bad_choice": (400, "选项刚刚有变化，请按最新的再选一次"),
    "empty": (400, "请先选一项，或写一句说明"),
    "note_not_allowed": (400, "这一项不收补充说明，请直接选"),
}
MODEL_WORDS = {"gpt": "GPT", "glm": "GLM"}
_NUMERIC = re.compile(r"\d+(\.\d+)*")


def model_label(raw: Any) -> Optional[str]:
    """`codex/gpt-6.2-astra` -> `GPT-6.2 Astra`, `claude-fable-5-2` -> `Fable 5.2`."""
    text = str(raw or "").strip()
    if not text:
        return None
    if re.search(r"[\s+,，、]", text):
        return text  # already a human-written label
    name = re.split(r"[/:]", text)[-1]
    name = re.sub(r"-\d{8}$", "", name)
    if name.lower().startswith("claude-"):
        name = name[len("claude-") :]
    out: List[str] = []
    prev_numeric = False
    for token in (t for t in name.split("-") if t):
        numeric = bool(_NUMERIC.fullmatch(token))
        if numeric and out and prev_numeric:
            out[-1] += "." + token  # 5-2 -> 5.2
        elif numeric and out and out[-1] in MODEL_WORDS.values():
            out[-1] += "-" + token  # GPT 6.2 -> GPT-6.2
        elif token.isalpha():
            out.append(MODEL_WORDS.get(token.lower(), token.capitalize()))
        else:
            out.append(token)
        prev_numeric = numeric
    return " ".join(out) or text


# which family an agent belongs to decides the mark drawn beside it: (key, name, word prefixes)
BRANDS = (
    ("claude", "Claude", ("claude", "anthropic", "opus", "sonnet", "haiku", "fable", "mythos")),
    ("agy", "Antigravity", ("agy", "antigravity", "gemini", "google")),
    ("codex", "Codex", ("codex", "openai", "gpt", "chatgpt")),
)
BRAND_NAMES = {key: name for key, name, _ in BRANDS}
_BRAND_WORD = re.compile(r"[a-z]+\d*")


def model_brand(raw: Any) -> Optional[str]:
    """`codex/gpt-6.2-astra` -> `codex`, `claudeAgent/claude-opus-5-5` -> `claude`; None when unknown.

    The part before a slash is the agent that runs the model, so it is asked first.
    """
    for part in str(raw or "").lower().split("/"):
        for word in _BRAND_WORD.findall(part):
            for key, _, prefixes in BRANDS:
                if word.startswith(prefixes):
                    return key
            if re.fullmatch(r"o\d+", word):  # o3, o4-mini
                return "codex"
    return None


def _brand_fields(raw: Any) -> Dict[str, Any]:
    """What the page needs to draw one model's mark; a model of several families gets no mark."""
    names = ctl.model_names(raw)
    brands = {model_brand(name) for name in names}
    brand = brands.pop() if len(brands) == 1 else None
    label = model_label(raw)
    letter = next((ch for ch in (label or "") if ch.isalnum()), None) if len(names) == 1 else None
    return {
        "brand": brand,
        "brand_label": BRAND_NAMES.get(brand or ""),
        "brand_letter": letter.upper() if letter and not brand else None,
        "model_id": str(raw).strip() if raw and str(raw).strip() else None,
    }


def _without_task_id(text: Any, task_id: Any) -> Optional[str]:
    """`R2 异构只读复核` -> `异构只读复核` on R2's own card, where the ID is already printed."""
    value = str(text or "").strip()
    tid = str(task_id or "").strip()
    if not value or not tid:
        return value or None
    rest = re.sub(r"^%s(?![0-9A-Za-z_])[\s:：·|/、,，.\-–—]*" % re.escape(tid), "", value)
    return rest or value


def _repo_name(ledger: Optional[Dict[str, Any]], common_dir: pathlib.Path) -> str:
    primary = (ledger or {}).get("primary_worktree") or (ledger or {}).get("home_worktree")
    if primary:
        return pathlib.Path(primary).name
    return common_dir.parent.name if common_dir.name == ".git" else common_dir.name


def _commit_file_stats(cwd: pathlib.Path, sha: str, cache: Dict[str, Any]) -> Optional[Dict[str, int]]:
    if sha in cache:
        return cache[sha]
    proc = ctl.run_git(["show", "--name-status", "--format=", "-M", sha], cwd=cwd, check=False)
    if proc.returncode != 0:
        return None  # do not cache: the object may simply not be fetched yet
    stats = {"added": 0, "modified": 0, "deleted": 0}
    for line in proc.stdout.splitlines():
        code = line[:1]
        if code == "A":
            stats["added"] += 1
        elif code == "D":
            stats["deleted"] += 1
        elif code:
            stats["modified"] += 1
    cache[sha] = stats
    return stats


def _files_label(stats: Optional[Dict[str, int]], fallback_total: int) -> Optional[str]:
    if stats is None:
        return f"改动 {fallback_total} 个文件" if fallback_total else None
    parts = [
        (f"改 {stats['modified']}", stats["modified"]),
        (f"新增 {stats['added']}", stats["added"]),
        (f"删 {stats['deleted']}", stats["deleted"]),
    ]
    used = [text for text, count in parts if count]
    total = sum(count for _, count in parts)
    if not used:
        return None
    if len(used) == 1:
        return f"{used[0]} 个文件"
    return f"{total} 个文件（{' · '.join(used)}）"


# ---- who is working on a task --------------------------------------------------------------------


def _is_multi_model(task: Dict[str, Any], agents: List[Dict[str, Any]]) -> bool:
    """Whether the read-only analysis of this task is really done by two or more models."""
    profile = str(task.get("profile") or "worker")
    recorded = [a for a in agents if not a["derived"]]
    analysts = [a for a in recorded if a["role"] in ("council", "research")]
    if profile in READONLY_PROFILES:
        names = {model_label(a["model"]) for a in (analysts or recorded) if a["model"]}
        names = names or {model_label(name) for name in ctl.model_names(task.get("model"))}
    else:
        # the task's own model is its writer; only analysts recorded one by one tell us more
        names = {model_label(a["model"]) for a in analysts if a["model"]}
    if names:
        return len(names) >= 2
    return profile != "research"


def _parse_time(raw: Any) -> Optional[datetime.datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        value = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)


def _duration_label(started: Any, finished: Any) -> Optional[str]:
    """Same clock format the page uses for running timers: `3:07`, `1:02:45`."""
    begin, end = _parse_time(started), _parse_time(finished)
    if begin is None or end is None:
        return None
    secs = max(0, int((end - begin).total_seconds()))
    hours, minutes, seconds = secs // 3600, (secs % 3600) // 60, secs % 60
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _agent_view(agent: Dict[str, Any], task_phase: str, full: bool, task_id: Any = None) -> Dict[str, Any]:
    status = agent["status"]
    status_label, tone = AGENT_STATUS_LABELS[status]
    finished_at = agent["finished_at"]
    if status == "running" and task_phase in ("merged", "done"):
        status, status_label, tone = "done", "已完成", "done"  # the task closed without a last update
    elif status == "running" and task_phase in ("failed", "cancelled"):
        status, status_label, tone = "cancelled", "已中止", "cancelled"
    role_label = ROLE_LABELS[agent["role"]]
    model = model_label(agent["model"])
    name = agent["title"] or (f"{model} {role_label}" if model else f"{role_label}（未记录模型）")
    aside = [text for text in (model if agent["title"] else None, f"第 {agent['round']} 轮" if agent["round"] > 1 else None) if text]
    summary = agent["summary"]
    headline = agent["detail"] if status == "running" else ((summary or "").split("\n")[0] or agent["detail"])
    findings = agent["findings"]
    duration = None if status == "running" else _duration_label(agent["started_at"], finished_at)
    # a title is the control plane's own words; the task's ID in front of it repeats what the card says
    short_name = _without_task_id(agent["title"], task_id) if agent["title"] else name
    round_label = f"第 {agent['round']} 轮" if agent["round"] > 1 else None
    view: Dict[str, Any] = {
        "id": agent["id"],
        "role": agent["role"],
        "role_label": role_label,
        "round": agent["round"],
        "model_label": model,
        **_brand_fields(agent["model"]),
        "name": name,
        "short_name": short_name,
        # what the list under a name says: who it is and what it does, when the name does not
        "byline": " · ".join(t for t in ((model, role_label) if agent["title"] else ()) + (round_label,) if t) or None,
        # the hover text of this agent's mark: everything the short label leaves out
        "tip": " · ".join(
            t
            for t in (
                short_name,
                model if agent["title"] else None,
                round_label,
                status_label,
                f"用时 {duration}" if duration else None,
                str(agent["model"]) if agent["model"] and agent["model"] != model else None,
            )
            if t
        ),
        "aside": " · ".join(aside) or None,
        "status": status,
        "status_label": status_label,
        "tone": tone,
        "headline": headline or None,
        "findings_count": len(findings),
        "findings_label": f"{len(findings)} 个问题" if findings else None,
        "started_at": agent["started_at"],
        "finished_at": finished_at,
        "duration_label": duration,
        "hop": 0,
    }
    if full:
        view.update(
            {
                "brief": agent["brief"],
                "detail": agent["detail"],
                "summary": summary,
                "summary_title": SUMMARY_TITLES.get(agent["role"], "交接回执"),
                "findings": findings,
                "findings_title": FINDINGS_TITLES.get(agent["role"], "发现的问题"),
            }
        )
    return view


def _mark_hops(views: List[Dict[str, Any]]) -> None:
    """Number the hand-offs: agents sharing a `hop` worked side by side, the next number took over from them.

    Side by side means the same job in the same round with overlapping time (two reviewers, a
    council); a retry of the same job after the first one ended is a hand-off like any other.
    """
    hop = 0
    for prev, cur in zip([None] + views[:-1], views):  # type: ignore[list-item]
        if prev is not None:
            ended, began = _parse_time(prev["finished_at"]), _parse_time(cur["started_at"])
            together = (prev["role"], prev["round"]) == (cur["role"], cur["round"]) and not (ended and began and began >= ended)
            hop += 0 if together else 1
        cur["hop"] = hop


def _card_agents(views: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The compact strip on a task card: everyone still running plus the most recent finished ones."""
    if len(views) <= MAX_CARD_AGENTS:
        return views, None
    keep = {a["id"] for a in views if a["status"] == "running"}
    for a in reversed(views):
        if len(keep) >= MAX_CARD_AGENTS:
            break
        keep.add(a["id"])
    shown = [a for a in views if a["id"] in keep]
    return shown, f"更早的 {len(views) - len(shown)} 个"


def _step_views(task: Dict[str, Any], solo: bool = False) -> List[Dict[str, Any]]:
    out = []
    for s in ctl.normalize_steps(task):
        label = s["label"]
        if solo and s.get("key") in SOLO_STEP_LABELS and label == ctl.STEP_LABELS[s["key"]]:
            label = SOLO_STEP_LABELS[s["key"]]  # one model working alone is not a "multi-model" step
        out.append(
            {
                "id": s["id"],
                "label": label,
                "status": s["status"],
                "status_label": STEP_STATUS_LABELS[s["status"]],
                "detail": s["detail"],
                "updated_at": s["updated_at"],
                "sub": s["sub"],
            }
        )
    return out


def _progress(steps: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """What a folded card says instead of its timeline: `步骤 4 / 5` plus the step being worked on."""
    total = sum(1 for s in steps if not s["sub"])
    if not total:
        return None
    done = sum(1 for s in steps if not s["sub"] and s["status"] == "done")
    position: Dict[str, int] = {}
    major = 0
    for step in steps:
        if not step["sub"]:
            major += 1
        position[step["id"]] = max(major, 1)
    live = [s for s in steps if s["status"] == "in_progress"]
    failed = [s for s in steps if s["status"] == "failed"]
    # one mark per major step, so the card shows how far along it is without reading the numbers
    segments: List[str] = []
    for step in steps:
        if not step["sub"]:
            segments.append({"in_progress": "live"}.get(step["status"], step["status"]))
        elif segments and step["status"] == "failed" and segments[-1] != "done":
            segments[-1] = "failed"
    waiting = next((s for s in steps if not s["sub"] and s["status"] == "pending"), None)
    out: Dict[str, Any] = {
        "done": done,
        "total": total,
        "current_label": None,
        "current_detail": None,
        "since": None,
        "tone": "running",
        "segments": segments,
        # between two steps nothing is "current": say what comes next instead of leaving a bare count
        "next_label": None if (live or failed or waiting is None) else waiting["label"],
    }
    if live:
        current = live[-1]  # sub steps follow their major step, so the last one is the innermost
        out.update(
            label=f"步骤 {position[current['id']]} / {total}",
            current_label=current["label"],
            current_detail=current["detail"],
            since=current["updated_at"],
        )
    elif failed:
        current = failed[-1]
        out.update(
            label=f"步骤 {position[current['id']]} / {total}",
            current_label=f"{current['label']} 失败",
            current_detail=current["detail"],
            tone="failed",
        )
    else:
        out["label"] = f"已完成 {done} / {total}"
    return out


def _active_status(task: Dict[str, Any], phase: str, multi: bool) -> str:
    if phase in ("council", "research"):
        return "讨论中" if multi else "调研中"
    if phase == "implement":
        return "编写中"
    if phase == "verify":
        if task.get("profile") == "verify":
            for step in ctl.normalize_steps(task):
                if step.get("key") == "proof" and not step["sub"] and step["status"] in ("pending", "in_progress"):
                    return "验证中"
        return "复核中"
    if phase == "fix":
        return "返修中"
    if phase == "merging":
        return "合并中"
    return phase


def _waiting(task: Dict[str, Any], by_id: Dict[str, Dict[str, Any]]) -> Tuple[str, str]:
    """Return (label, tone) describing what a queued task is waiting for."""
    blocked: List[str] = []
    broken: List[str] = []
    for dep in task.get("depends_on") or []:
        other = by_id.get(str(dep))
        if other is None:
            blocked.append(str(dep))
            continue
        phase = other.get("phase")
        if phase in ("merged", "done"):
            continue
        if phase in ("failed", "cancelled"):
            broken.append(f"{dep} {CLOSED_LABELS[phase]}")
            continue
        blocked.append(f"{dep} 完成")
    if broken:
        return "前置任务没有完成：" + "、".join(broken), "attention"
    if blocked:
        return "等待前置：" + "、".join(blocked), "queued"
    return "待派发", "queued"


def _has(shas: Any, commit: Any) -> bool:
    """Whether a task's recorded commit (older ledgers keep only a short one) is among full SHAs."""
    text = str(commit or "")
    return bool(text) and any(sha.startswith(text) for sha in shas)


def _pending_kind(task: Dict[str, Any], flow: Dict[str, Any]) -> Optional[str]:
    """What of this task the home worktree still lacks: its change, its withdrawal, or nothing."""
    pending = flow["pending"]
    merge = _has(pending, task.get("merge_commit_full") or task.get("merge_commit"))
    revert = _has(pending, task.get("revert_commit_full"))
    if merge == revert:  # neither, or both: merged and withdrawn before it ever landed
        return None
    return "merge" if merge else "revert"


def _is_deployed(task: Dict[str, Any], flow: Dict[str, Any]) -> bool:
    deploy = flow.get("deploy")
    if not deploy or not deploy["tracked"] or deploy["deployed_sha_stale"] or not deploy["deployed_sha"]:
        return False
    commit = task.get("merge_commit_full") or task.get("merge_commit")
    if _has(flow["reachable"], commit):
        return not _has(deploy["undeployed_commits"], commit)
    # merged before the staging branch was last rebuilt (older ledgers): go by when it was merged
    merged_at = _parse_time(task.get("merged_at") or task.get("updated_at"))
    deployed_at = _parse_time(deploy.get("deployed_at"))
    return bool(merged_at and deployed_at and merged_at <= deployed_at)


def _land_state(task: Dict[str, Any], flow: Dict[str, Any]) -> str:
    if _pending_kind(task, flow) == "merge":
        return "staged"
    return "deployed" if _is_deployed(task, flow) else "landed"


def _files_brief(files: List[str], count: Optional[int] = None) -> Optional[str]:
    total = max(len(files), int(count or 0))
    if not files:
        return None
    return files[0] if total == 1 else f"{files[0]} 等 {total} 个文件"


def _land_block(task: Optional[Dict[str, Any]], flow: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Why landing is paused, in the user's words; None when nothing was held back."""
    block = flow.get("block")
    if not block:
        return None
    reason = str(block.get("reason") or "")
    files = [str(f) for f in (block.get("files") or [])]
    count = block.get("file_count")
    if task is not None and reason == ctl.LAND_OVERLAP:
        own = [str(f) for f in (task.get("land_blocked_files") or [])]
        files, count = (own, len(own)) if own else ([], 0)
    label, next_step = LAND_REASONS.get(reason, LAND_REASONS[ctl.LAND_ERROR])
    if reason == ctl.LAND_STAGED_INDEX and flow.get("index_clear"):
        label, next_step = LAND_STAGED_CLEARED
        files = []
    brief = _files_brief(files, count)
    return {
        "reason": reason,
        "label": label + (f"：{brief}" if brief and task is not None else ""),
        "files_label": brief,
        "next_label": next_step,
        "at": block.get("at") or None,
    }


def _task_view(
    task: Dict[str, Any],
    by_id: Dict[str, Dict[str, Any]],
    *,
    flow: Dict[str, Any],
    cwd: Optional[pathlib.Path],
    stat_cache: Dict[str, Any],
    full: bool = False,
) -> Dict[str, Any]:
    phase = str(task.get("phase") or "queued")
    profile = str(task.get("profile") or "worker")
    agents = ctl.normalize_agents(task)
    multi = _is_multi_model(task, agents)
    if profile in READONLY_PROFILES:
        profile_label, profile_hint = READONLY_LABELS[multi]
    else:
        profile_label, profile_hint = PROFILE_LABELS.get(profile, ("任务", ""))
    steps = _step_views(task, solo=not multi)
    agent_views = [_agent_view(a, phase, full, task.get("id")) for a in agents]
    _mark_hops(agent_views)
    card_agents, more_label = _card_agents(agent_views)
    view: Dict[str, Any] = {
        "id": str(task.get("id") or ""),
        "title": str(task.get("title") or ""),
        "profile": profile,
        "profile_label": profile_label,
        "profile_hint": profile_hint,
        "profile_quiet": False,  # the board turns this on when every running card would say the same
        "phase": phase,
        "status_label": "",
        "status_hint": "",
        "tone": "running",
        "depends_on": task.get("depends_on") or [],
        "thread_link": ctl.clean_thread_link(task.get("thread_link")),
        "reported_model": task.get("reported_model"),
        "model": task.get("model"),
        "model_label": model_label(task.get("reported_model") or task.get("model")),
        **_brand_fields(task.get("reported_model") or task.get("model")),
        "tier": task.get("tier") or "standard",
        "started_at": task.get("started_at") or task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "steps": steps,
        "progress": _progress(steps),
        "agents": agent_views if full else card_agents,
        "agent_count": len(agent_views),
        "agents_more_label": None if full else more_label,
        "note": task.get("note") or None,
        "note_brief": _without_task_id(task.get("note"), task.get("id")),
        "note_at": task.get("note_at") or None,
        "summary": task.get("summary") or None,
    }
    view["tier_label"] = TIER_LABELS.get(task.get("tier"))
    current = next((a for a in agents if a["status"] == "running" and not a["derived"]), None)
    owner = current or next((a for a in agents if a["thread_link"]), None)
    if owner:
        view["thread_link"] = owner["thread_link"] or view["thread_link"]
        if owner["model"] and (not view["model_label"] or (current and owner["role"] not in ("implement", "fix"))):
            view["model_label"] = model_label(owner["model"])
            view.update(_brand_fields(owner["model"]))
    deltas = len(task.get("deltas") or [])
    view["pending_deltas"] = deltas
    view["delta_label"] = f"追加要求 {deltas} 条待并入" if deltas else None

    if phase == "queued":
        view["tone"] = "queued"
        view["status_label"] = "排队中"
        view["waiting_label"], wait_tone = _waiting(task, by_id)
        if wait_tone == "attention":
            view["tone"] = "attention"
    elif phase in ("merged", "done"):
        view["tone"] = "done"
        commit = task.get("merge_commit_full") or task.get("merge_commit")
        view["merge_commit"] = str(commit)[:7] if commit else None
        land = _land_state(task, flow) if commit else None
        view["land_state"] = view["group"] = land or "readonly"
        view["land_note"] = None
        view["land_note_own"] = False  # the board's top line already gives a reason shared by every held task
        view["deployed"] = bool(commit) and _is_deployed(task, flow)
        if land:
            # where the code is now: on the staging branch only, in your worktree, or live
            view["closed_tag"] = view["status_label"] = LAND_LABELS[land]
            view["closed_tag_tone"] = "quiet" if land == "landed" else "plain"
            if land == "staged":
                block = _land_block(task, flow)
                view["closed_tag_tone"] = "attention" if block else "todo"
                view["land_note"] = block["label"] if block else None
                view["land_note_own"] = bool(block and block["reason"] == ctl.LAND_OVERLAP and block["files_label"])
                if block:
                    view["tone"] = "attention"
        else:
            view["closed_tag"] = "只读" if profile not in ctl.WRITABLE_PROFILES else None
            view["closed_tag_tone"] = "quiet"
            view["status_label"] = CLOSED_LABELS[phase]
        stats = _commit_file_stats(cwd, str(commit), stat_cache) if (commit and cwd) else None
        view["files"] = stats
        view["files_label"] = _files_label(stats, len(task.get("merged_files") or []))
    elif phase in ("failed", "cancelled"):
        view["tone"] = "failed" if phase == "failed" else "cancelled"
        view["status_label"] = CLOSED_LABELS[phase]
        view["needs_attention"] = phase == "failed"
        view["group"] = "failed" if phase == "failed" else "cancelled"
        stopped = [s for s in steps if s["status"] == "failed"] or [s for s in steps if s["status"] == "in_progress"]
        if phase == "cancelled" and task.get("reverted_at"):
            view["status_label"] = REVERTED_LABEL
            left_behind = _pending_kind(task, flow) == "revert"
            reason = str(task.get("revert_reason") or "").strip()
            view["stopped_label"] = "；".join(
                text for text in (reason, "主目录里这单的改动还没退掉" if left_behind else "") if text
            ) or None
        elif stopped:
            last = stopped[-1]
            view["stopped_label"] = f"停在「{last['label']}」" + (f"：{last['detail']}" if last["detail"] else "")
        else:
            view["stopped_label"] = None
    else:
        view["status_label"] = _active_status(task, phase, multi)
        if phase == "fix" or any(s["status"] == "failed" for s in steps):
            view["tone"] = "attention"
    view["status_hint"] = STATUS_HINTS.get(view["status_label"], "")
    return view


# ---- live file changes (read-only git, bounded by a timeout) ------------------------------------


def _git_ro(args: List[str], cwd: pathlib.Path) -> Optional[bytes]:
    """Run a read-only git query; None when it fails or takes too long. Never touches the index."""
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "-c", "core.quotepath=off", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _count(raw: str) -> Optional[int]:
    return int(raw) if raw.isdigit() else None


def _parse_numstat(raw: bytes) -> List[Dict[str, Any]]:
    """Parse `--numstat -z`: `added<TAB>deleted<TAB>path<NUL>`, renames as `..<TAB><NUL>old<NUL>new<NUL>`."""
    tokens = raw.decode("utf-8", errors="replace").split("\0")
    out: List[Dict[str, Any]] = []
    pos = 0
    while pos < len(tokens):
        parts = tokens[pos].lstrip("\n").split("\t", 2)
        pos += 1
        if len(parts) < 3:
            continue
        path, old_path = parts[2], None
        if not path:
            if pos + 1 >= len(tokens):
                break
            old_path, path = tokens[pos], tokens[pos + 1]
            pos += 2
        added, deleted = _count(parts[0]), _count(parts[1])
        out.append({"path": path, "old_path": old_path, "added": added, "deleted": deleted, "binary": parts[0] == "-"})
    return out


def _change_kind(code: str) -> str:
    if "R" in code or "C" in code:
        return "renamed"
    if "D" in code:
        return "deleted"
    if "A" in code or "?" in code:
        return "added"
    return "modified"


def _parse_name_status(raw: bytes) -> Dict[str, str]:
    """Parse `--name-status -z` into {path: kind}."""
    tokens = raw.decode("utf-8", errors="replace").split("\0")
    kinds: Dict[str, str] = {}
    pos = 0
    while pos + 1 < len(tokens):
        code = tokens[pos].strip()
        pos += 1
        if not code:
            continue
        if code[:1] in ("R", "C") and pos + 1 < len(tokens):
            kinds[tokens[pos + 1]] = "renamed"
            pos += 2
        else:
            kinds[tokens[pos]] = _change_kind(code[:1])
            pos += 1
    return kinds


def _parse_porcelain(raw: bytes) -> List[Tuple[str, str]]:
    """Parse `status --porcelain -z` into [(XY, path)], skipping the old name of a rename."""
    tokens = raw.decode("utf-8", errors="replace").split("\0")
    out: List[Tuple[str, str]] = []
    pos = 0
    while pos < len(tokens):
        entry = tokens[pos]
        pos += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            pos += 1
        out.append((code, path))
    return out


def _untracked_lines(path: pathlib.Path, budget: int) -> Tuple[Optional[int], bool, int]:
    """(line count, is_binary, bytes read) of a new file the worker has not committed; bounded read."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > min(MAX_UNTRACKED_BYTES, budget):
            return None, False, 0
        data = path.read_bytes()
    except OSError:
        return None, False, 0
    if b"\0" in data[:8192]:
        return None, True, len(data)
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0), False, len(data)


def _diff_payload(source: str, title: str, files: List[Dict[str, Any]], commit: Optional[str] = None) -> Dict[str, Any]:
    files = sorted(files, key=lambda f: f["path"])
    added = sum(f["added"] or 0 for f in files)
    deleted = sum(f["deleted"] or 0 for f in files)
    shown = files[:MAX_DIFF_FILES]
    for entry in shown:
        entry["kind_label"] = CHANGE_LABELS.get(entry["kind"])
    return {
        "source": source,
        "title": title,
        "commit": commit,
        "files": shown,
        "file_count": len(files),
        "count_label": f"{len(files)} 个文件" if files else None,
        "added": added,
        "deleted": deleted,
        # some new files were too many or too big to count: the page then shows no line totals
        "counts_partial": any(f["added"] is None and not f["binary"] for f in files),
        "hidden_label": f"另有 {len(files) - len(shown)} 个文件未列出" if len(files) > len(shown) else None,
        "empty_label": None if files else "暂无文件改动",
        "visible": True,
    }


def _diff_unavailable(source: str, title: str) -> Dict[str, Any]:
    payload = _diff_payload(source, title, [])
    payload["empty_label"] = "暂时读不到改动，稍后自动重试"
    payload["source"] = "unavailable"
    return payload


def _worktree_diff(worktree: pathlib.Path, base_sha: Optional[str]) -> Dict[str, Any]:
    title = "工作区当前改动"
    status = _git_ro(["status", "--porcelain=v1", "-z", "--untracked-files=all"], worktree)
    if status is None:
        return _diff_unavailable("worktree", title)
    numstat = _git_ro(["diff", "--numstat", "-z", "-M", base_sha], worktree) if base_sha else None
    if numstat is None:
        numstat = _git_ro(["diff", "--numstat", "-z", "-M", "HEAD"], worktree)
    if numstat is None:
        return _diff_unavailable("worktree", title)
    by_path: Dict[str, Dict[str, Any]] = {}
    for entry in _parse_numstat(numstat):
        entry["kind"] = "renamed" if entry["old_path"] else "modified"
        by_path[entry["path"]] = entry
    reads = 0
    budget = MAX_UNTRACKED_TOTAL_BYTES
    for code, path in _parse_porcelain(status):
        entry = by_path.get(path)
        if entry is None:
            entry = {"path": path, "old_path": None, "added": None, "deleted": None, "binary": False}
            by_path[path] = entry
            if code == "??" and reads < MAX_UNTRACKED_READS:
                reads += 1
                entry["added"], entry["binary"], used = _untracked_lines(worktree / path, budget)
                budget -= used
                entry["deleted"] = None if entry["added"] is None else 0
        if entry.get("kind") != "renamed":
            entry["kind"] = _change_kind(code)
    return dict(_diff_payload("worktree", title, list(by_path.values())), dirty=bool(status))


def _commit_diff(cwd: pathlib.Path, sha: str, cache: Dict[str, Any]) -> Dict[str, Any]:
    title = "已合并的改动"
    key = "diff:" + sha
    if key not in cache:
        numstat = _git_ro(["show", "--numstat", "--format=", "-M", "-z", sha], cwd)
        names = _git_ro(["show", "--name-status", "--format=", "-M", "-z", sha], cwd)
        if numstat is None or names is None:
            return _diff_unavailable("commit", title)  # not cached: retry on the next poll
        kinds = _parse_name_status(names)
        files = _parse_numstat(numstat)
        for entry in files:
            entry["kind"] = kinds.get(entry["path"], "modified")
        cache[key] = files
    return _diff_payload("commit", title, [dict(entry) for entry in cache[key]], commit=sha[:7])


def diff_summary(task: Dict[str, Any], cwd: Optional[pathlib.Path], cache: Dict[str, Any]) -> Dict[str, Any]:
    """Files this task changed: the merged commit once merged, else the worker worktree as it is now."""
    commit = task.get("merge_commit_full") or task.get("merge_commit")
    worktree = task.get("worktree")
    try:
        if commit and cwd:
            return _commit_diff(cwd, str(commit), cache)
        if worktree and pathlib.Path(worktree).is_dir():
            return _worktree_diff(pathlib.Path(worktree), task.get("worker_base_sha"))
    except Exception:  # a broken worktree must not take the task page down
        return _diff_unavailable("worktree", "工作区当前改动")
    payload = _diff_payload("none", "改动文件", [])
    payload["visible"] = str(task.get("profile") or "worker") in ctl.WRITABLE_PROFILES
    return payload


# ---- decisions waiting for the user ---------------------------------------------------------------


def _attention_views(ledger: Dict[str, Any], by_id: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """What the board shows under 「待你拍板」: only the items still waiting, oldest first."""
    out = []
    for item in ctl.normalize_attention(ledger):
        if item["status"] != "pending":
            continue
        task = by_id.get(item["task_id"] or "")
        options = [
            {
                "id": opt["id"],
                "label": opt["label"],
                "hint": opt["hint"],
                "recommended": opt["recommended"],
                "badge": RECOMMENDED_BADGE if opt["recommended"] else None,
            }
            for opt in item["options"]
        ]
        out.append(
            {
                "id": item["id"],
                # an ID may be asked again later; the page keeps what was typed per asking
                "key": f"{item['id']}@{item['created_at'] or ''}",
                "title": item["title"],
                "context": item["context"],
                "task_id": item["task_id"] if task else None,
                "task_title": str(task.get("title") or "") if task else None,
                "options": options,
                "allow_note": item["allow_note"],
                "note_placeholder": ("补充说明（可选）" if options else "写下你的答复") if item["allow_note"] else None,
                "note_send_label": ("只提交说明" if options else "提交") if item["allow_note"] else None,
                "created_at": item["created_at"],
            }
        )
    out.sort(key=lambda view: (view["created_at"] or "", view["id"]))
    return out


def _receipt(item: Dict[str, Any]) -> str:
    said = item.get("chosen_label")
    if not said:
        said = " ".join(str(item.get("note") or "").split())
        if len(said) > MAX_RECEIPT_NOTE:
            said = said[: MAX_RECEIPT_NOTE - 1] + "…"
    return RECEIPT_PREFIX + said


# ---- state for the page -------------------------------------------------------------------------


def _empty_state(common_dir: pathlib.Path, now: str) -> Dict[str, Any]:
    return {
        "ok": True,
        "initialized": False,
        "now": now,
        "poll_interval_ms": POLL_INTERVAL_MS,
        "repo": {"name": _repo_name(None, common_dir)},
        "integration": {"branch": None, "merged_count": 0, "pending_land": 0, "ahead_of_deploy": None, "label": "", "hint": "", "tone": "quiet"},
        "landing": None,
        "notices": [],
        "counts": {"active": 0, "queued": 0, "completed": 0, "failed": 0, "attention": 0},
        "attention_label": ATTENTION_LABEL,
        "attention": [],
        "active_tasks": [],
        "queued_tasks": [],
        "completed_tasks": [],
        "failed_tasks": [],
        "folds": [],
    }


def _load_context(common_dir: pathlib.Path, fallback_cwd: Optional[pathlib.Path]) -> Dict[str, Any]:
    """Read the ledger and what git says about the staging branch (raises OrchError when unreadable)."""
    ledger = ctl.load_ledger(common_dir)
    tasks = [t for t in (ledger.get("tasks") or []) if isinstance(t, dict)]
    cwd: Optional[pathlib.Path] = None
    for candidate in (ledger.get("home_worktree"), ledger.get("primary_worktree"), fallback_cwd):
        if candidate and pathlib.Path(candidate).is_dir():
            cwd = pathlib.Path(candidate)
            break
    staging_branch = ledger.get("staging_branch")
    commits: List[Dict[str, str]] = []
    flow: Dict[str, Any] = {"pending": [], "reachable": [], "deploy": None, "block": None, "index_clear": False}
    if cwd and staging_branch and ledger.get("base_ref") and ledger.get("base_sha"):
        try:
            commits = ctl.staging_commits(cwd, ledger["base_ref"], staging_branch)
            flow["reachable"] = [c["full_sha"] for c in commits]
            if ctl.ref_exists(cwd, staging_branch):
                flow["pending"] = ctl.commits_between(cwd, ctl.land_cursor(ledger, cwd), staging_branch)
                flow["deploy"] = ctl.deploy_overview(ledger, cwd)
        except (ctl.OrchError, OSError, KeyError):
            pass
    block = ledger.get("land_blocked")
    if flow["pending"] and isinstance(block, dict):
        flow["block"] = block
        if block.get("reason") == ctl.LAND_STAGED_INDEX and cwd:
            # the reason was recorded at the last attempt; say so once the user has cleared the index
            listed = _git_ro(["diff", "--cached", "--name-only"], cwd)
            flow["index_clear"] = listed is not None and not listed.strip()
    return {
        "ledger": ledger,
        "tasks": tasks,
        "by_id": {str(t.get("id")): t for t in tasks},
        "cwd": cwd,
        "commits": commits,
        "flow": flow,
        # tasks whose change (or withdrawal) the home worktree still lacks
        "pending": sum(1 for t in tasks if _pending_kind(t, flow)),
    }


def _stale_answers(ledger: Dict[str, Any], now: str) -> List[Dict[str, Any]]:
    """Answers the user gave that nobody has picked up for a while."""
    now_dt = _parse_time(now)
    out = []
    for item in ctl.normalize_attention(ledger):
        if item["status"] != "answered" or item["acknowledged"]:
            continue
        answered = _parse_time(item["answered_at"])
        if now_dt and answered and (now_dt - answered).total_seconds() > STALE_ANSWER_SECONDS:
            out.append(item)
    return out


def _landing_view(ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The one line above the board that says merged work is still outside the home worktree."""
    pending = ctx["pending"]
    if not pending:
        return None
    block = _land_block(None, ctx["flow"])
    return {
        "pending": pending,
        "blocked": bool(block),
        "title": f"{pending} 单已合暂存，还没落回主目录",
        "reason_label": block["label"] if block else None,
        "files_label": block["files_label"] if block else None,
        "next_label": block["next_label"] if block else None,
        "at": block["at"] if block else None,
        "action_label": LAND_RETRY_LABEL if block else LAND_FIRST_LABEL,
    }


STALL_SECONDS = 30 * 60
WORKTREE_SAMPLE_SECONDS = 12
VIEWER_IDLE_SECONDS = 60
TIER_LABELS = {"light": "轻量", "mid": "中档", "standard": "标准", "heavy": "高阶"}


def _model_ids(labels):
    return {(model_label(m) or "").casefold() for label in labels for m in ctl.model_names(label)}


def _efficiency(tasks, completed):
    tiers = dict.fromkeys(ctl.VALID_TIERS, 0)
    passed = reworked = requests = findings = unknown = 0
    durations = []
    for task in tasks:
        if task.get("phase") == "queued":
            continue
        tier = task.get("tier")
        if tier in tiers:
            tiers[tier] += 1
        else:
            unknown += 1
        if task.get("phase") in ("merged", "done"):
            start = _parse_time(task.get("created_at"))
            end = _parse_time(task.get("merged_at") or task.get("finished_at") or task.get("updated_at"))
            if start and end and end >= start:
                durations.append((end - start).total_seconds())

        agents = [a for a in ctl.normalize_agents(task) if not a["derived"]]
        writers = [a["model"] for a in agents if a["role"] == "implement" and a["model"]]
        if task.get("profile", "worker") in ctl.WRITABLE_PROFILES or writers:
            writers = [task["reported_model"]] if task.get("reported_model") else writers or [task.get("model")]
        # Compare model identities, ignoring provider prefixes. Missing identities prove nothing.
        identities = _model_ids(writers)
        first = []
        for a in agents:
            if a["role"] != "verify" or not identities:
                continue
            reviewers = _model_ids([a["model"]])
            if not reviewers or not reviewers.isdisjoint(identities):
                continue
            requests += a["status"] == "changes_requested"
            findings += len(a["findings"])
            if a["round"] == 1:
                first.append(a["status"])
        if "changes_requested" in first:
            reworked += 1
        elif first and all(status == "approved" for status in first):
            passed += 1
    return dict(tiers=tiers, unknown_tier=unknown, first_pass=passed, reworked=reworked,
                reviewed=passed + reworked, changes_requested=requests, findings=findings,
                delivered=len(completed), deployed=sum(bool(t.get("deployed")) for t in completed),
                median_seconds=statistics.median(durations) if durations else None, timed=len(durations))


def _pulse(ledger, now, pending, active, queued, workers, dirty, last_changed_at=None):
    pulse = dict(ledger["pulse"])
    mode = pulse["mode"]
    last = _parse_time(pulse["last_activity_at"])
    changed = _parse_time(last_changed_at)
    if changed and (not last or changed > last):
        # Keep display time and silence duration on the same clock. Never write a sample to the ledger.
        last = changed
        pulse.update(last_activity_at=last_changed_at, last_event="工作树已更新")
    recent = last and (_parse_time(now) - last).total_seconds() <= STALL_SECONDS
    if pending:
        state, label = "waiting_user", "等你拍板"
    elif mode in ("paused", "milestone_done", "waiting_user"):
        state = mode
        label = {"paused": "已暂停", "milestone_done": "阶段完成", "waiting_user": "等你拍板"}[mode]
    elif workers or (active and recent):
        state, label = "advancing", "自主推进中"
    elif (active or queued) and last and not recent:
        state, label = "stalled", "疑似停滞"
    elif queued:
        state, label = "queued", "等待派工"
    else:
        state, label = "idle", "暂无推进记录" if active else "暂无在办任务"
    return dict(pulse, effective_mode=state, label=label, running=len(workers), dirty=dirty)


def _workspace_paths(tasks):
    for task in tasks:
        if task.get("phase") not in ctl.ACTIVE_PHASES or task.get("phase") == "queued":
            continue
        if task.get("worktree"):
            yield task["worktree"]
        for agent in task.get("agents") or []:
            if isinstance(agent, dict) and agent.get("status") == "running" and agent.get("worktree"):
                yield agent["worktree"]


def _workspace_stats(path):
    # Compare to HEAD: committed changes since dispatch must not keep a silent PM green.
    try:
        diff = _worktree_diff(pathlib.Path(path), None)
        if diff["source"] != "unavailable":
            return {k: diff[k] for k in ("file_count", "added", "deleted", "counts_partial", "dirty")}
    except Exception:
        pass  # worktree disappeared or git timed out
    return None


def _observe_worktree(path, previous, *, resuming=False):
    stats = _workspace_stats(path)
    if stats is None:
        return None
    # A dirty checkout may have been handed back hours ago. The first successful read is a baseline.
    # Changes during an unobserved interval cannot be dated to the moment the board reopens.
    changed = previous and not resuming and any(previous.get(k) != value for k, value in stats.items())
    return dict(stats, last_changed_at=ctl.utc_now() if changed else (previous or {}).get("last_changed_at"))


def _project_view(ctx, now, attention, active, queued, completed, diffs):
    ledger = ctx["ledger"]
    paths = set(_workspace_paths(ctx["tasks"]))
    if diffs is None:  # direct callers; HTTP always supplies the background sampler's snapshot
        diffs = {path: _workspace_stats(path) for path in paths}
    dirty = any((diffs.get(path) or {}).get("dirty") for path in paths)
    changes = [(diffs.get(path) or {}).get("last_changed_at") for path in paths]
    last_changed_at = max(filter(None, changes), default=None)  # UTC timestamps from ctl.utc_now()
    workers = []
    unstaffed = []
    for view in active:
        task = ctx["by_id"][view["id"]]
        running = [a for a in ctl.normalize_agents(task) if not a["derived"] and a["status"] == "running"]
        if not running:
            unstaffed.append(dict(task_id=view["id"], title=view["title"], thread_link=view["thread_link"],
                                  diff=diffs.get(task.get("worktree")), has_worktree=bool(task.get("worktree")),
                                  role=view["status_label"], model=view["model_label"], tier=view["tier_label"]))
        for agent in running:
            path = agent["worktree"] or task.get("worktree")
            role = agent["role"]
            model = agent["model"] or task.get("model")
            if role in ("fix", "implement"):
                model = task.get("reported_model") or model
            workers.append(dict(task_id=view["id"], title=view["title"], id=agent["id"],
                                role={"implement": "实现", "council": "会诊"}.get(role, ROLE_LABELS[role]),
                                model=model_label(model), tier=TIER_LABELS.get(task.get("tier")),
                                started_at=agent["started_at"] or view["started_at"],
                                thread_link=agent["thread_link"] or view["thread_link"],
                                diff=diffs.get(path), has_worktree=bool(path)))
    done = {t["id"] for t in completed}
    milestones = []
    for item in ledger["milestones"]:
        ids = item.get("task_ids") or []
        milestones.append(dict(item, completed=len(done.intersection(ids)), total=len(ids)))
    return dict(pulse=_pulse(ledger, now, attention, active, queued, workers, dirty, last_changed_at),
                workers=workers, unstaffed=unstaffed, goal=ledger["goal"], milestones=milestones, risks=ledger["risks"],
                efficiency=_efficiency(ctx["tasks"], completed))


def build_state(
    common_dir: pathlib.Path,
    fallback_cwd: Optional[pathlib.Path] = None,
    stat_cache: Optional[Dict[str, Any]] = None,
    *,
    diffs=None,
    health=None,
) -> Dict[str, Any]:
    """Everything the board needs for one refresh, grouped and worded for display."""
    now = ctl.utc_now()
    stat_cache = stat_cache if stat_cache is not None else {}
    if not ctl.ledger_path_for(common_dir).is_file():
        return _empty_state(common_dir, now)
    try:
        ctx = _load_context(common_dir, fallback_cwd)
    except ctl.OrchError as exc:
        state = _empty_state(common_dir, now)
        state.update({"ok": False, "initialized": True, "error": "账本暂时读不出来，稍后自动重试", "error_detail": str(exc)})
        return state
    ledger, commits, pending, flow = ctx["ledger"], ctx["commits"], ctx["pending"], ctx["flow"]

    active: List[Dict[str, Any]] = []
    queued: List[Dict[str, Any]] = []
    completed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for task in ctx["tasks"]:
        view = _task_view(task, ctx["by_id"], flow=flow, cwd=ctx["cwd"], stat_cache=stat_cache)
        phase = view["phase"]
        if phase == "queued":
            queued.append(view)
        elif phase in ("merged", "done"):
            completed.append(view)
        elif phase in ("failed", "cancelled"):
            failed.append(view)
        else:
            active.append(view)
    completed.sort(key=lambda v: v.get("updated_at") or "", reverse=True)
    completed.sort(key=lambda v: v.get("land_state") != "staged")  # what still has to reach you comes first
    if len({v["profile_label"] for v in active}) == 1:
        # the way of working tells cards apart only when they differ; otherwise it stays in the hover text
        for v in active:
            v["profile_quiet"] = True

    deploy = flow.get("deploy") if flow.get("deploy") and flow["deploy"]["tracked"] else None
    ahead = None
    parts: List[str] = []
    hints: List[str] = []
    if pending:
        parts.append(f"{pending} 单已合暂存")
        hints.append("已并入暂存分支，还没落回主目录")
    if deploy:
        ahead = deploy["undeployed_count"] + len(deploy["undeployed_reverts"])
        target = deploy["deploy_target"]
        parts.append(f"领先线上 {ahead} 单" if ahead else "已全部部署")
        hints.append((f"线上：{target}" if target else "线上") + (f"，停在 {deploy['deployed_sha'][:7]}" if deploy["deployed_sha"] else "，还没部署过"))
    elif not pending and any(v.get("land_state") == "landed" for v in completed):
        parts.append("已全部落回主目录")
    integration_label = " · ".join(parts)
    integration_tone = "todo" if (pending or ahead) else "quiet"

    folds = []
    if completed:
        waiting = sum(1 for v in completed if v.get("land_state") == "staged")
        note = f"{waiting} 单已合暂存" if waiting else None
        folds.append(
            {
                "key": "completed",
                "label": "已完成",
                "count": len(completed),
                "count_label": f"{len(completed)} 单",
                "note_label": note,
                "task_ids": [v["id"] for v in completed],
            }
        )
    cancelled = [v["id"] for v in failed if v.get("group") == "cancelled"]
    if cancelled:
        folds.append(
            {
                "key": "cancelled",
                "label": "已取消",
                "count": len(cancelled),
                "count_label": f"{len(cancelled)} 单",
                "note_label": None,
                "task_ids": cancelled,
            }
        )

    attention = _attention_views(ledger, ctx["by_id"])
    notices = []
    stale = _stale_answers(ledger, now)
    if stale and not ctl.watcher_status(common_dir)["online"]:
        notices.append(
            {
                "key": "answers",
                "text": f"{len(stale)} 项答复主控还没取走",
                "detail": "监听没在运行，回会话里说一声就会继续",
                "since": min(item["answered_at"] for item in stale),
            }
        )
    return {
        "ok": True,
        "initialized": True,
        **_project_view(ctx, now, attention, active, queued, completed, diffs),
        "health": (health or {"label": ledger["health_probe"].get("label", "线上健康"), "refreshing": True})
                  if ledger.get("health_probe") else None,
        "now": now,
        "poll_interval_ms": POLL_INTERVAL_MS,
        "repo": {"name": _repo_name(ledger, common_dir), "branch": ledger.get("orig_branch")},
        "integration": {
            "branch": ledger.get("staging_branch"),
            "merged_count": len(commits),
            "pending_land": pending,
            "ahead_of_deploy": ahead,
            "deploy_target": deploy["deploy_target"] if deploy else None,
            "label": integration_label,
            "hint": "；".join(hints),
            "tone": integration_tone,
        },
        "landing": _landing_view(ctx),
        "notices": notices,
        "counts": {
            "active": len(active),
            "queued": len(queued),
            "completed": len(completed),
            "failed": len(failed),
            "attention": len(attention),
        },
        "attention_label": ATTENTION_LABEL,
        "attention": attention,
        "active_tasks": active,
        "queued_tasks": queued,
        "completed_tasks": completed,
        "failed_tasks": failed,
        "folds": folds,
    }


def build_task_detail(
    common_dir: pathlib.Path,
    task_id: str,
    fallback_cwd: Optional[pathlib.Path] = None,
    stat_cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One task in full: every agent with its brief and receipt, steps, scope and live file changes."""
    now = ctl.utc_now()
    stat_cache = stat_cache if stat_cache is not None else {}
    base = {"now": now, "poll_interval_ms": POLL_INTERVAL_MS, "repo": {"name": _repo_name(None, common_dir)}}
    missing = dict(base, ok=False, error="not_found", message=f"找不到任务 {task_id}，它可能已经被清理")
    if not ctl.ledger_path_for(common_dir).is_file():
        return missing
    try:
        ctx = _load_context(common_dir, fallback_cwd)
    except ctl.OrchError as exc:
        return dict(base, ok=False, error="账本暂时读不出来，稍后自动重试", error_detail=str(exc))
    task = ctx["by_id"].get(task_id)
    if task is None:
        return missing
    view = _task_view(task, ctx["by_id"], flow=ctx["flow"], cwd=ctx["cwd"], stat_cache=stat_cache, full=True)
    view["write_set"] = [str(p) for p in (task.get("write_set") or [])]
    view["deltas"] = [
        {"seq": d.get("seq"), "text": str(d.get("text") or ""), "added_at": d.get("added_at") or None}
        for d in (task.get("deltas") or [])
        if isinstance(d, dict) and d.get("text")
    ]
    view["diff_summary"] = diff_summary(task, ctx["cwd"], stat_cache)
    base["repo"] = {"name": _repo_name(ctx["ledger"], common_dir), "branch": ctx["ledger"].get("orig_branch")}
    # the decisions themselves live on the board; a task page only says that some are waiting
    waiting = len(_attention_views(ctx["ledger"], ctx["by_id"]))
    base["attention_label"] = f"{ATTENTION_LABEL} {waiting}" if waiting else None
    return dict(base, ok=True, task=view)


# ---- page ---------------------------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>任务看板</title>
<link rel="icon" href="data:,">
<style>
/* Apple-style liquid glass on a plain neutral canvas: colour is kept for status, never for decoration. */
:root {
  color-scheme: light dark;
  --canvas: #f0f1f3;
  --glow-a: #e4e9f1;
  --glow-b: #ebe8ef;
  --glow-c: #e6ebe9;
  --surface: #ffffff;
  --solid: #fafafb;
  --glass: rgba(255, 255, 255, .66);
  --glass-quiet: rgba(255, 255, 255, .34);
  --edge: rgba(255, 255, 255, .82);
  --sunken: rgba(118, 118, 128, .11);
  --hover: rgba(118, 118, 128, .07);
  --foot: rgba(118, 118, 128, .05);
  --line: rgba(29, 29, 31, .07);
  --line-strong: rgba(29, 29, 31, .15);
  --text: #1d1d1f;
  --text-2: #5e5e66;
  --text-3: #7c7c85;
  --accent: #0071e3;
  --accent-soft: rgba(10, 132, 255, .11);
  --accent-line: rgba(10, 132, 255, .36);
  --run: #0a84ff;
  --run-halo: rgba(10, 132, 255, .26);
  --ok: #34c759;
  --warn: #b25000;
  --warn-dot: #ff9500;
  --warn-soft: rgba(255, 149, 0, .14);
  --bad: #d70015;
  --bad-dot: #ff3b30;
  --bad-soft: rgba(255, 59, 48, .10);
  --idle: #c4c4ca;
  --seg: rgba(29, 29, 31, .13);
  --seg-done: rgba(29, 29, 31, .58);
  --av: #f2f2f5;
  --av-ring: rgba(29, 29, 31, .09);
  --knot: #1d1d1f;
  --shadow: inset 0 1px 0 rgba(255, 255, 255, .95), 0 0 0 1px rgba(29, 29, 31, .035), 0 10px 28px -14px rgba(28, 36, 80, .22), 0 1px 2px rgba(28, 36, 80, .05);
  --shadow-up: inset 0 1px 0 rgba(255, 255, 255, .95), 0 0 0 1px rgba(29, 29, 31, .05), 0 16px 34px -14px rgba(28, 36, 80, .30), 0 1px 3px rgba(28, 36, 80, .07);
  --shadow-quiet: 0 0 0 1px rgba(29, 29, 31, .045);
  --r: 16px;
  --r-in: 10px;
  --ease: cubic-bezier(.2, .7, .2, 1);
  --font: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif;
  --mono: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --canvas: #0f0f11;
    --glow-a: #151920;
    --glow-b: #19161d;
    --glow-c: #141816;
    --surface: #1c1c1f;
    --solid: #1c1c1f;
    --glass: rgba(255, 255, 255, .055);
    --glass-quiet: rgba(255, 255, 255, .028);
    --edge: rgba(255, 255, 255, .085);
    --sunken: rgba(255, 255, 255, .085);
    --hover: rgba(255, 255, 255, .05);
    --foot: rgba(255, 255, 255, .03);
    --line: rgba(255, 255, 255, .075);
    --line-strong: rgba(255, 255, 255, .16);
    --text: #f2f2f4;
    --text-2: #a9a9b2;
    --text-3: #80808a;
    --accent: #4da3ff;
    --accent-soft: rgba(10, 132, 255, .18);
    --accent-line: rgba(77, 163, 255, .42);
    --run-halo: rgba(10, 132, 255, .34);
    --ok: #30d158;
    --warn: #ffb340;
    --warn-dot: #ff9f0a;
    --warn-soft: rgba(255, 159, 10, .16);
    --bad: #ff6961;
    --bad-dot: #ff453a;
    --bad-soft: rgba(255, 69, 58, .16);
    --idle: #5c5c64;
    --seg: rgba(255, 255, 255, .15);
    --seg-done: rgba(255, 255, 255, .62);
    --av: #2c2c31;
    --av-ring: rgba(255, 255, 255, .10);
    --knot: #f2f2f4;
    --shadow: inset 0 1px 0 rgba(255, 255, 255, .06), 0 10px 28px -14px rgba(0, 0, 0, .6);
    --shadow-up: inset 0 1px 0 rgba(255, 255, 255, .10), 0 16px 34px -14px rgba(0, 0, 0, .75);
    --shadow-quiet: none;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; background: var(--canvas); }
body {
  margin: 0;
  min-height: 100vh;
  background:
    radial-gradient(720px 420px at 0% -6%, var(--glow-a) 0%, transparent 62%),
    radial-gradient(640px 400px at 100% 2%, var(--glow-b) 0%, transparent 60%),
    radial-gradient(760px 520px at 60% 112%, var(--glow-c) 0%, transparent 60%),
    var(--canvas);
  background-attachment: fixed;
  color: var(--text);
  font: 13px/1.5 var(--font);
  font-variant-numeric: tabular-nums;
  -webkit-font-smoothing: antialiased;
  overflow-wrap: anywhere;
}
button { font: inherit; color: inherit; background: none; border: 0; padding: 0; cursor: pointer; text-align: left; }
a { color: inherit; text-decoration: none; }
button:disabled { cursor: default; }
button:focus-visible, a:focus-visible { outline: 2px solid var(--run); outline-offset: 2px; border-radius: 6px; }
[hidden] { display: none !important; }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
svg { display: block; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
.defs { position: absolute; width: 0; height: 0; }

/* top bar */
.bar {
  position: sticky; top: 0; z-index: 5;
  display: flex; align-items: center; flex-wrap: wrap; gap: 4px 12px;
  min-height: 46px; padding: 10px 16px;
  background: var(--canvas);
  background: color-mix(in srgb, var(--canvas) 70%, transparent);
  -webkit-backdrop-filter: saturate(180%) blur(18px); backdrop-filter: saturate(180%) blur(18px);
  border-bottom: 1px solid var(--line);
}
.bar-main { display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 10px; flex: 1 1 auto; min-width: 0; }
.bar-main.is-task { align-items: center; gap: 4px 8px; }
.repo { font-size: 14px; font-weight: 650; letter-spacing: -.01em; }
.integ { font-size: 12px; color: var(--text-3); }
button.integ { color: var(--accent); font-weight: 500; }
button.integ:hover { text-decoration: underline; text-underline-offset: 3px; }
.back { display: inline-flex; align-items: center; gap: 3px; margin-left: -6px; padding: 3px 10px 3px 6px; border-radius: 999px; font-size: 12.5px; font-weight: 500; color: var(--text-2); white-space: nowrap; transition: background-color .16s var(--ease), color .16s var(--ease); }
.back:hover { background: var(--sunken); color: var(--text); }
.back svg { width: 12px; height: 12px; }
.live { display: inline-flex; align-items: center; gap: 6px; font-size: 11.5px; color: var(--text-3); white-space: nowrap; }
.live i { width: 6px; height: 6px; border-radius: 50%; background: var(--text-3); animation: breathe 2.6s ease-in-out infinite; }
.live[data-state="offline"] { color: var(--warn); }
.live[data-state="offline"] i { background: var(--warn-dot); animation: none; }

main { max-width: 720px; margin: 0 auto; padding: 14px 12px 32px; transition: opacity .2s var(--ease); }
main.stale { opacity: .55; }
.view { display: grid; grid-template-columns: minmax(0, 1fr); gap: 20px; }
.view.enter { animation: rise .2s var(--ease) both; }
@media (min-width: 520px) { main { padding: 20px 18px 44px; } .bar { padding-left: 22px; padding-right: 22px; } :root { --r: 18px; } }
.head { display: flex; align-items: baseline; gap: 6px; margin: 0 6px 8px; font-size: 12px; font-weight: 600; color: var(--text-2); }
.head b { font-weight: 500; color: var(--text-3); }
.head-side { margin-left: auto; font-weight: 400; text-align: right; color: var(--text-3); }
.head-btn { display: inline-flex; align-items: baseline; gap: 6px; font: inherit; color: inherit; }
.head-btn svg { align-self: center; width: 10px; height: 10px; margin-left: -2px; color: var(--text-3); transition: transform .16s var(--ease); }
.head-btn[aria-expanded="true"] svg { transform: rotate(90deg); }
.head-btn:hover { color: var(--text); }
.head-act { margin-left: auto; font-size: 11.5px; font-weight: 400; color: var(--text-3); }
.head-act:hover { color: var(--text-2); }
.head-side code { font: 11px var(--mono); }

/* shared atoms */
.tid { flex: none; font: 600 11px/1.55 var(--mono); padding: 0 6px; border-radius: 6px; background: var(--sunken); color: var(--text-2); }
.tag { flex: none; padding: 1px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 600; line-height: 1.65; white-space: nowrap; background: var(--sunken); color: var(--text-2); }
.tag[data-tone="running"] { background: var(--accent-soft); color: var(--accent); }
.tag[data-tone="attention"] { background: var(--warn-soft); color: var(--warn); }
.tag[data-tone="failed"] { background: var(--bad-soft); color: var(--bad); }
.tag[data-tone="cancelled"] { color: var(--text-3); }
.tag.lite { padding: 0 7px; font-size: 11px; font-weight: 500; }
.tag.lite[data-tone="todo"] { background: var(--accent-soft); color: var(--accent); }
.tag.lite[data-tone="attention"] { background: var(--warn-soft); color: var(--warn); }
.tag.lite[data-tone="quiet"] { background: transparent; box-shadow: inset 0 0 0 1px var(--line-strong); color: var(--text-3); }
.go { flex: none; width: 11px; height: 11px; color: var(--text-3); transition: transform .16s var(--ease), color .16s var(--ease); }
.group, .card, .asks, .land {
  background: var(--glass); border: 1px solid var(--edge); border-radius: var(--r); box-shadow: var(--shadow);
  -webkit-backdrop-filter: blur(24px) saturate(180%); backdrop-filter: blur(24px) saturate(180%);
}
.group { overflow: hidden; }
.row { display: flex; align-items: flex-start; gap: 10px; padding: 10px 14px; }
.row + .row { border-top: 1px solid var(--line); }
a.row { transition: background-color .16s var(--ease); }
a.row:hover { background: var(--hover); }
a.row:hover .go { color: var(--text-2); transform: translateX(2px); }
a.row:focus-visible { outline-offset: -2px; border-radius: var(--r-in); }
.row-main { flex: 1 1 auto; min-width: 0; }
.row-title { font-weight: 500; line-height: 1.45; }
.row-sub { margin-top: 2px; font-size: 12px; color: var(--text-2); }
.row-sub[data-tone="attention"] { color: var(--warn); }
.row-sub code { font: 11.5px var(--mono); color: var(--text-2); }
.row-sub .dot { margin: 0 6px; color: var(--text-3); }
.agent-sub .dot { color: var(--text-3); }
.row .tid { margin-top: 2px; }
.row .go { margin-top: 5px; }
.row .tag.lite { margin-top: 2px; }
/* what has not started yet stays in the background: thinner surface, no lift */
.group.is-quiet { background: var(--glass-quiet); border-color: transparent; box-shadow: var(--shadow-quiet); -webkit-backdrop-filter: none; backdrop-filter: none; }
.group.is-quiet .row { padding-top: 9px; padding-bottom: 9px; }
.group.is-quiet .row-title { font-weight: 450; color: var(--text-2); }
.group.is-quiet a.row:hover .row-title { color: var(--text); }
.group.is-quiet .row-sub { font-size: 11.5px; color: var(--text-3); }
.group.is-quiet .row-sub[data-tone="attention"] { color: var(--warn); }
.group.is-quiet .tid { background: transparent; box-shadow: inset 0 0 0 1px var(--line-strong); color: var(--text-3); }

/* an agent's mark: its family's sign on a soft round base, with a small dot for how it is doing */
.av { position: relative; flex: none; display: inline-grid; place-items: center; width: 22px; height: 22px; border-radius: 50%; background: var(--av); box-shadow: inset 0 0 0 1px var(--av-ring); vertical-align: middle; }
.av svg { width: 62%; height: 62%; stroke: none; }
.av .bk { fill: var(--knot); }
.av .bn { stroke: var(--text-3); stroke-width: 1.7; }
.av b { font: 650 10.5px/1 var(--font); color: var(--text-2); letter-spacing: 0; }
.av.xs { width: 16px; height: 16px; }
.av.xs b { font-size: 8.5px; }
.av.lg { width: 28px; height: 28px; }
.av.lg svg { width: 58%; height: 58%; }
.av.lg b { font-size: 12.5px; }
.av > i { position: absolute; right: -2px; bottom: -2px; width: 9px; height: 9px; border-radius: 50%; border: 1.5px solid var(--solid); background: var(--idle); }
.av.lg > i { right: -1px; bottom: -1px; width: 10px; height: 10px; }
.av > i[data-tone="running"] { background: var(--run); animation: halo 2s ease-in-out infinite; }
.av > i[data-tone="done"] { background: var(--ok); }
.av > i[data-tone="attention"] { background: var(--warn-dot); }
.av > i[data-tone="failed"] { background: var(--bad-dot); }

/* decisions waiting for the user: the one place on the board that takes an answer */
.head.is-ask { color: var(--accent); }
.head.is-ask b { color: inherit; }
.asks { border-color: var(--accent-line); box-shadow: 0 0 0 3px var(--accent-soft), var(--shadow); overflow: hidden; }
.ask { padding: 12px 14px 14px; }
.ask + .ask { border-top: 1px solid var(--line); }
.ask.enter { animation: rise .22s var(--ease) both; }
.ask-top { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; font-size: 12px; color: var(--text-2); }
.ask-task { display: inline-flex; align-items: center; gap: 7px; min-width: 0; }
.ask-task-t { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ask-task:hover .ask-task-t { color: var(--text); text-decoration: underline; text-decoration-color: var(--line-strong); text-underline-offset: 3px; }
.ask-top .ago { flex: none; margin-left: auto; font-size: 11.5px; color: var(--text-3); white-space: nowrap; }
.ask-title { margin: 0; font-size: 14px; font-weight: 620; line-height: 1.45; letter-spacing: -.003em; }
.ask-ctx { margin: 3px 0 0; font-size: 12.5px; color: var(--text-2); white-space: pre-wrap; }
.ask-opts { display: grid; gap: 6px; margin-top: 11px; }
.opt { display: flex; align-items: flex-start; gap: 10px; width: 100%; padding: 8px 12px; border-radius: var(--r-in); border: 1px solid var(--line-strong); background: var(--surface); transition: border-color .16s var(--ease), background-color .16s var(--ease), opacity .16s var(--ease); }
.opt:hover:not(:disabled) { border-color: var(--accent-line); background: color-mix(in srgb, var(--surface) 92%, var(--text)); }
.opt:focus-visible { outline-offset: 1px; border-radius: var(--r-in); }
.opt-main { flex: 1 1 auto; min-width: 0; }
.opt-label { display: block; font-weight: 500; line-height: 1.5; }
.opt-hint { display: block; margin-top: 1px; font-size: 12px; color: var(--text-2); }
.opt-badge, .opt-state { flex: none; margin-top: 2px; font-size: 11px; line-height: 1.6; white-space: nowrap; }
.opt-badge { padding: 0 7px; border-radius: 999px; font-weight: 600; background: var(--accent); color: var(--surface); }
.opt-state { color: var(--text-2); }
.opt.is-rec { border-color: var(--accent-line); background: color-mix(in srgb, var(--surface) 90%, var(--run)); }
.opt.is-rec:hover:not(:disabled) { border-color: var(--accent); background: color-mix(in srgb, var(--surface) 86%, var(--run)); }
.opt:disabled { opacity: .45; }
.opt.is-sending { opacity: 1; }
.ask-note { display: flex; gap: 6px; margin-top: 8px; }
.ask-opts + .ask-note { margin-top: 6px; }
.ask-title + .ask-note, .ask-ctx + .ask-note { margin-top: 11px; }
.ask-input { flex: 1 1 auto; min-width: 0; margin: 0; padding: 6px 11px; border-radius: var(--r-in); border: 1px solid var(--line-strong); background: var(--surface); color: var(--text); font: inherit; line-height: 1.5; }
.ask-input::placeholder { color: var(--text-3); }
.ask-input:focus-visible { outline: 2px solid var(--run); outline-offset: -1px; }
.ask-input:disabled { opacity: .45; }
.ask-send { flex: none; padding: 6px 12px; border-radius: var(--r-in); border: 1px solid var(--line-strong); font-size: 12.5px; color: var(--text-2); white-space: nowrap; transition: background-color .16s var(--ease), opacity .16s var(--ease); }
.ask-send:hover:not(:disabled) { background: var(--sunken); color: var(--text); }
.ask-send:disabled { opacity: .45; }
.ask-err { margin-top: 8px; padding: 6px 10px; border-radius: 8px; background: var(--warn-soft); color: var(--warn); font-size: 12.5px; }
.ask.is-closed { display: flex; align-items: baseline; gap: 8px; padding: 10px 14px; font-size: 12.5px; color: var(--text-2); }
.ask-closed-mark { flex: none; align-self: center; width: 12px; height: 12px; color: var(--text-3); }
.ask-closed-mark svg { width: 12px; height: 12px; }
.ask-closed-text { flex: 1 1 auto; min-width: 0; }

/* merged work that has not reached the home worktree yet, and other quiet reminders */
.lands { display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; }
.land { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 14px; padding: 10px 12px 10px 14px; }
.land.enter { animation: rise .22s var(--ease) both; }
.land-main { flex: 1 1 220px; min-width: 0; }
.land-title { font-weight: 550; line-height: 1.45; }
.land-sub { margin-top: 1px; font-size: 12px; color: var(--text-2); }
.land-sub .dot { margin: 0 6px; color: var(--text-3); }
.land-sub .why { color: var(--warn); }
.land-sub .ago { color: var(--text-3); white-space: nowrap; }
.land-msg { margin-top: 3px; font-size: 12px; color: var(--text-2); }
.land-msg[data-tone="attention"] { color: var(--warn); }
.land-btn { flex: none; padding: 5px 13px; border-radius: 999px; border: 1px solid var(--line-strong); background: var(--surface); font-size: 12.5px; font-weight: 500; color: var(--accent); white-space: nowrap; transition: background-color .16s var(--ease), border-color .16s var(--ease), opacity .16s var(--ease); }
.land-btn:hover:not(:disabled) { border-color: var(--accent-line); background: color-mix(in srgb, var(--surface) 90%, var(--run)); }
.land-btn:disabled { opacity: .5; color: var(--text-2); }
.land.is-receipt { padding: 9px 14px; font-size: 12.5px; color: var(--text-2); gap: 8px; }
.land.is-receipt svg { flex: none; width: 12px; height: 12px; color: var(--text-3); }
.tip { display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 8px; padding: 0 6px; font-size: 12px; color: var(--text-2); }
.tip::before { content: ""; flex: none; align-self: center; width: 6px; height: 6px; border-radius: 50%; background: var(--warn-dot); }
.tip b { font-weight: 550; color: var(--text); }
.tip .ago { color: var(--text-3); white-space: nowrap; }

/* active task card */
.cards { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; }
.card { padding: 12px 14px 13px; transition: box-shadow .22s var(--ease); }
/* a click on the card's body folds or unfolds its steps (the card lifts and the steps line lights up to say so); */
/* only the title, which underlines under the pointer, opens the task */
.card.can-fold { cursor: pointer; }
.card.can-fold:hover { box-shadow: var(--shadow-up); }
.card.can-fold:hover .steps-bar { color: var(--text); }
.card.can-fold:hover .steps-bar > svg { color: var(--text-2); }
.card.can-fold:has(.title a:hover, .fold-btn:hover) .steps-bar { color: var(--text-2); }
.card.can-fold:has(.title a:hover, .fold-btn:hover) .steps-bar > svg { color: var(--text-3); }
.card.enter, .row.enter { animation: rise .22s var(--ease) both; }
.card-top { display: flex; align-items: center; gap: 8px; min-height: 20px; font-size: 11.5px; color: var(--text-3); }
.card-top .tag { margin-left: auto; }
.title { margin: 7px 0 0; font-size: 14px; font-weight: 620; line-height: 1.45; letter-spacing: -.004em; }
.title a { cursor: pointer; text-decoration: underline; text-decoration-color: transparent; text-decoration-thickness: 1.5px; text-underline-offset: 4px; transition: text-decoration-color .16s var(--ease); }
.title a:hover, .title a:focus-visible { text-decoration-color: currentColor; }

/* who is on the task: one model, or a chain that reads left to right as work is handed over */
.who { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 12px; margin-top: 9px; min-height: 22px; font-size: 12px; color: var(--text-2); }
.who-side { margin-left: auto; color: var(--text-3); white-space: nowrap; }
.solo { display: inline-flex; align-items: center; gap: 7px; min-width: 0; color: var(--text); font-weight: 500; }
.chain { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 6px 0; min-width: 0; }
.hop { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.hop-arrow { flex: none; width: 13px; height: 8px; margin: 0 2px 0 8px; color: var(--text-3); stroke-width: 1.4; opacity: .85; }
.hop-avs { display: inline-flex; gap: 4px; }
.hop-t { color: var(--text-2); }
.hop[data-live] .hop-t { color: var(--text); font-weight: 550; }
.hop[data-tone="attention"] .hop-t { color: var(--warn); font-weight: 550; }
.hop[data-tone="failed"] .hop-t { color: var(--bad); font-weight: 550; }
.hop[data-tone="cancelled"] .hop-t, .hop.is-more { color: var(--text-3); }

/* the line under a card's header: progress at a glance, and the switch that folds the timeline away */
.steps-bar { display: flex; align-items: center; gap: 8px; width: 100%; margin-top: 10px; padding: 2px 0; font-size: 12px; line-height: 1.5; color: var(--text-2); transition: color .16s var(--ease); }
.steps-bar > svg { flex: none; width: 10px; height: 10px; margin-right: -2px; color: var(--text-3); transition: transform .16s var(--ease), color .16s var(--ease); }
.steps-bar[aria-expanded="true"] > svg { transform: rotate(90deg); }
.steps-bar:hover { color: var(--text); }
.steps-bar:hover > svg { color: var(--text-2); }
.steps-bar:focus-visible { outline-offset: 3px; }
.segs { flex: none; display: inline-flex; gap: 3px; }
.segs i { width: 14px; height: 4px; border-radius: 2px; background: var(--seg); }
.segs.is-dense { gap: 2px; }
.segs.is-dense i { width: 6px; }
.segs i[data-s="done"] { background: var(--seg-done); }
.segs i[data-s="live"] { background: var(--run); animation: breathe 1.8s ease-in-out infinite; }
.segs i[data-s="failed"] { background: var(--bad-dot); }
.steps-sum { flex: none; font-weight: 500; }
.steps-now { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); }
.steps-now::before { content: "·"; margin-right: 8px; color: var(--text-3); }
.steps-now .muted { color: var(--text-3); }
.steps-bar[data-tone="failed"] .steps-now { color: var(--bad); }
.steps-bar + .steps { margin-top: 10px; padding-top: 0; border-top: 0; }
.steps { list-style: none; margin: 12px 0 0; padding: 12px 0 0; border-top: 1px solid var(--line); }
.group > .steps { margin: 0; padding: 13px 14px; border-top: 0; }
.step { position: relative; padding: 0 0 9px 25px; }
.step:last-child { padding-bottom: 0; }
.step::before { content: ""; position: absolute; left: 7px; top: 0; bottom: 0; width: 1px; background: var(--line-strong); }
.step:first-child::before { top: 9px; }
.step:last-child::before { bottom: auto; height: 9px; }
.step:first-child:last-child::before { display: none; }
.step.enter { animation: rise .22s var(--ease) both; }
.mark { position: absolute; left: 0; top: 2px; width: 15px; height: 15px; border-radius: 50%; display: grid; place-items: center; background: var(--solid); color: var(--text-3); }
.mark svg { width: 11px; height: 11px; }
.step[data-status="done"] .mark { background: color-mix(in srgb, var(--solid) 88%, var(--text)); color: var(--text-2); }
.step[data-status="pending"] .mark::after { content: ""; width: 9px; height: 9px; border-radius: 50%; border: 1.5px solid var(--text-3); opacity: .6; }
.step[data-status="in_progress"] .mark::after { content: ""; width: 7px; height: 7px; border-radius: 50%; background: var(--run); }
.step[data-status="in_progress"] .mark::before { content: ""; position: absolute; inset: 1px; border-radius: 50%; background: var(--run); opacity: 0; animation: pulse 2s var(--ease) infinite; }
.step.has-live-sub .mark::before { display: none; }
.step[data-status="failed"] .mark { background: color-mix(in srgb, var(--solid) 86%, var(--bad-dot)); color: var(--bad); }
.step-line { display: flex; align-items: baseline; gap: 8px; }
.step-label { flex: 1 1 auto; min-width: 0; color: var(--text-2); }
.step[data-status="pending"] .step-label { color: var(--text-3); }
.step[data-status="in_progress"] .step-label { color: var(--text); font-weight: 600; }
.step[data-status="failed"] .step-label { color: var(--bad); font-weight: 600; }
.step-time { flex: none; font-size: 11.5px; color: var(--text-3); white-space: nowrap; }
.step-detail { font-size: 12px; color: var(--text-2); margin-top: 1px; }
.step[data-status="pending"] .step-detail { color: var(--text-3); }
.step.is-sub { font-size: 12.5px; padding-bottom: 6px; }
.step.is-sub .mark { background: var(--solid); color: var(--text-3); }
.step.is-sub .mark svg { width: 9px; height: 9px; }
.step.is-sub[data-status="in_progress"] .mark::after { width: 5px; height: 5px; }
.step.is-sub[data-status="in_progress"] .mark::before { inset: 3px; }
.step.is-sub[data-status="in_progress"] .step-label { font-weight: 500; }
.step.is-sub[data-status="failed"] .mark { background: var(--solid); color: var(--bad); }
.fold-btn { flex: none; display: inline-flex; align-items: center; gap: 3px; font-size: 11.5px; color: var(--text-3); white-space: nowrap; }
.fold-btn:hover { color: var(--text-2); }
.fold-btn svg { width: 10px; height: 10px; transition: transform .16s var(--ease); }
.fold-btn[aria-expanded="true"] svg { transform: rotate(90deg); }

/* an unfolded card also names everyone in the chain above in full */
.crew { display: grid; grid-template-columns: minmax(0, 1fr); gap: 9px; margin-top: 12px; padding-top: 11px; border-top: 1px solid var(--line); }
.crew-row { display: flex; align-items: flex-start; gap: 9px; }
.crew-row .av { margin-top: 1px; }
.crew-main { flex: 1 1 auto; min-width: 0; }
.crew-name { display: block; font-size: 12.5px; font-weight: 550; line-height: 1.45; }
.crew-by { display: block; font-size: 11.5px; color: var(--text-3); }
.crew-by [data-tone="attention"] { color: var(--warn); }
.crew-by [data-tone="failed"] { color: var(--bad); }
.crew-row .step-time { margin-top: 2px; }

/* the latest word on a card: a quiet footer instead of a boxed note */
.foot { display: flex; align-items: baseline; gap: 10px; margin: 12px -14px -13px; padding: 8px 14px 9px; border-top: 1px solid var(--line); border-radius: 0 0 calc(var(--r) - 1px) calc(var(--r) - 1px); background: var(--foot); font-size: 12.5px; color: var(--text-2); }
.foot-v { flex: 1 1 auto; min-width: 0; }
.foot .ago { flex: none; font-size: 11.5px; color: var(--text-3); white-space: nowrap; }

/* folded groups at the bottom */
.folds { display: grid; grid-template-columns: minmax(0, 1fr); gap: 2px; }
.fold-head { display: flex; align-items: center; gap: 7px; width: 100%; padding: 8px 6px; font-size: 12.5px; color: var(--text-2); border-radius: 8px; transition: color .16s var(--ease); }
.fold-head:hover { color: var(--text); }
.fold-head svg { width: 11px; height: 11px; color: var(--text-3); transition: transform .16s var(--ease); }
.fold-head[aria-expanded="true"] svg { transform: rotate(90deg); }
.fold-head .count { color: var(--text-3); }
.fold-head .fold-note { color: var(--text-3); }
.fold-head .fold-note::before { content: "·"; margin-right: 7px; }
.fold-body { margin: 2px 0 8px; }

.empty { padding: 56px 16px 40px; text-align: center; color: var(--text-3); font-size: 12.5px; }
.empty strong { display: block; margin-bottom: 4px; font-size: 13.5px; font-weight: 600; color: var(--text-2); }
.empty .link { display: inline-block; margin-top: 14px; }
.problem { margin-bottom: 14px; padding: 9px 12px; border-radius: var(--r-in); background: var(--warn-soft); color: var(--warn); font-size: 12.5px; }
.quiet { padding: 12px 14px; font-size: 12.5px; color: var(--text-3); }
.link { color: var(--accent); font-weight: 500; }
.link:hover { text-decoration: underline; text-underline-offset: 3px; }

/* task page */
.d-head { padding: 2px 6px 0; }
.d-kind { font-size: 12px; color: var(--text-3); }
.d-kind .dot { margin: 0 6px; }
.d-title { margin: 3px 0 0; font-size: 18px; font-weight: 650; line-height: 1.38; letter-spacing: -.012em; }
.d-head .who { margin-top: 10px; }
.facts { margin: 14px -6px 0; }
.fact { display: flex; align-items: baseline; gap: 10px; padding: 9px 14px; font-size: 12.5px; }
.fact + .fact { border-top: 1px solid var(--line); }
.fact-k { flex: none; min-width: 3.3em; font-size: 11.5px; color: var(--text-3); }
.fact-v { flex: 1 1 auto; min-width: 0; }
.fact .ago { flex: none; font-size: 11.5px; color: var(--text-3); white-space: nowrap; }
.fact[data-tone="attention"] { background: var(--warn-soft); color: var(--warn); }
.fact[data-tone="failed"] { background: var(--bad-soft); color: var(--bad); }
.fact[data-tone="attention"] .fact-k, .fact[data-tone="failed"] .fact-k { color: inherit; opacity: .8; }
.agent + .agent { border-top: 1px solid var(--line); }
/* a grid, so the one-line gist under a name can run the full width below the status on a narrow sidebar */
.agent-head { display: grid; grid-template-columns: auto minmax(0, 1fr) auto auto; column-gap: 10px; align-items: start; width: 100%; padding: 11px 12px 11px 14px; transition: background-color .16s var(--ease); }
.agent-head:hover { background: var(--hover); }
.agent-head:hover .go { color: var(--text-2); }
.agent-head:focus-visible { outline-offset: -2px; border-radius: var(--r-in); }
.agent-head .av { grid-column: 1; grid-row: 1 / span 2; margin-top: 1px; }
.agent-main { display: contents; }
.agent-name { grid-column: 2; font-weight: 600; line-height: 1.45; }
.agent-by { grid-column: 2; font-size: 11.5px; color: var(--text-3); }
.agent-sub { grid-column: 2 / -1; margin-top: 4px; font-size: 12px; color: var(--text-2); display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.agent-side { grid-column: 3; grid-row: 1 / span 2; display: flex; align-items: center; gap: 8px; margin-top: 2px; }
.agent-head .go { grid-column: 4; grid-row: 1 / span 2; margin-top: 7px; }
.agent-head[aria-expanded="true"] .go { transform: rotate(90deg); }
.agent-body { padding: 2px 14px 14px 52px; display: grid; gap: 12px; }
@media (max-width: 460px) { .agent-body { padding-left: 14px; } }
.kv-k { margin-bottom: 4px; font-size: 11.5px; font-weight: 600; color: var(--text-3); }
.kv-k b { font-weight: 600; color: var(--text-2); }
.pre { white-space: pre-wrap; padding: 8px 10px; border-radius: var(--r-in); background: var(--sunken); font-size: 12.5px; line-height: 1.6; max-height: 280px; overflow-y: auto; }
.findings { margin: 0; padding: 0; list-style: none; counter-reset: finding; display: grid; gap: 5px; }
.findings li { counter-increment: finding; position: relative; padding: 7px 10px 7px 30px; border-radius: var(--r-in); background: var(--warn-soft); font-size: 12.5px; line-height: 1.55; white-space: pre-wrap; }
.findings li::before { content: counter(finding); position: absolute; left: 10px; top: 7px; font-size: 11.5px; font-weight: 600; color: var(--warn); }

.file { display: flex; align-items: baseline; gap: 8px; padding: 7px 14px; font-size: 12.5px; }
.file + .file { border-top: 1px solid var(--line); }
.file-path { flex: 1 1 auto; min-width: 0; font: 12px/1.5 var(--mono); }
.file-path .dir { color: var(--text-3); }
.file-kind { flex: none; font-size: 11.5px; color: var(--text-3); }
.file-n { flex: none; min-width: 34px; text-align: right; font: 11.5px/1.5 var(--mono); color: var(--text-2); white-space: nowrap; }
.file-n.del, .file-n.zero { color: var(--text-3); }
.file-n.zero { opacity: .55; }
.scope { padding: 12px 14px; }
.scope + .scope { border-top: 1px solid var(--line); }
.chips { display: flex; flex-wrap: wrap; gap: 5px; }
.chip { max-width: 100%; padding: 1px 7px; border-radius: 6px; background: var(--sunken); font: 11.5px/1.6 var(--mono); color: var(--text-2); }
.deltas { margin: 0; padding: 0; list-style: none; display: grid; gap: 8px; }
.deltas li { display: flex; align-items: baseline; gap: 10px; font-size: 12.5px; }
.deltas .delta-text { flex: 1 1 auto; min-width: 0; white-space: pre-wrap; }
.deltas .ago { flex: none; font-size: 11.5px; color: var(--text-3); white-space: nowrap; }

@keyframes pulse { 0% { transform: scale(.55); opacity: .45; } 70%, 100% { transform: scale(1.55); opacity: 0; } }
@keyframes breathe { 0%, 100% { opacity: .4; } 50% { opacity: 1; } }
@keyframes halo { 0%, 100% { box-shadow: 0 0 0 1.5px var(--run-halo); } 50% { box-shadow: 0 0 0 4px transparent; } }
@keyframes rise { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation: none !important; transition: none !important; }
  .step[data-status="in_progress"] .mark::before { opacity: .22; }
  .av > i[data-tone="running"] { box-shadow: 0 0 0 2px var(--run-halo); }
}

/* Project overview. Keep the reading measure of the existing list and detail pages. */
main { max-width: 1240px; }
#view-task, #task-list { width: 100%; max-width: 760px; margin: auto; }
.bar { padding-inline: max(18px, (100% - 1204px)/2); }
.bar-main { align-items: center; }
.switch { display:flex; gap:2px; padding:3px; background:var(--sunken); border-radius:99px; margin-left:auto; }
.switch button, .action { padding:5px 12px; border-radius:99px; font-size:12px; white-space:nowrap; }
.switch [aria-pressed=true] { background:var(--solid); box-shadow:var(--shadow); font-weight:600; }
.action { background:var(--sunken); color:var(--text-2); }
.action:hover, .switch button:hover { color:var(--accent); }
.action:disabled { color:var(--text-3); }
.live[data-state=live] i { background:var(--ok); animation:none; }
#view-list, .stack, #overview { gap:16px; }
#overview, .stack { display:grid; align-items:start; grid-template-columns:minmax(0,1fr); }
#overview { grid-template-columns:minmax(0,1.75fr) minmax(342px,1fr); }
.glass { min-width:0; padding:18px 20px; border-radius:calc(var(--r) + 3px); background:var(--glass);
  border:1px solid var(--edge); box-shadow:var(--shadow); backdrop-filter:saturate(160%) blur(24px); }
.glass h2, .glass h3, .glass p { margin:0; }
.glass h2 { font-size:15px; font-weight:650; letter-spacing:.01em; }
.glass h3 { font-size:14px; font-weight:600; }
.glass h2 small { font-size:12px; color:var(--text-2); margin-left:8px; font-weight:400; }
.glass p { margin-top:5px; }
.cap, .lineup { display:flex; align-items:center; flex-wrap:wrap; gap:6px 10px; }
.cap { justify-content:space-between; margin-bottom:12px; }
.cap > *, .lineup > * { min-width:0; }
.muted, .stamp, .glass small { font-size:12px; color:var(--text-2); }
.hero { padding:20px 24px; background:linear-gradient(115deg,var(--glass),var(--glass-quiet)),var(--glass-quiet); }
.hero h1 { margin:10px 0 16px; font-size:clamp(20px,2vw,27px); font-weight:650; letter-spacing:-.02em; line-height:1.35; }
.hero .stamp { margin-left:4px; }
.beacon { display:inline-flex; gap:8px; align-items:center; padding:5px 12px; border-radius:99px; font-weight:600; background:var(--sunken); }
.beacon::before { content:""; width:8px; height:8px; border-radius:50%; background:currentColor; }
.beacon.advancing { background:rgba(52,199,89,.13); color:light-dark(#137537,#69db90); }
.beacon.advancing::before { background:var(--ok); box-shadow:0 0 0 4px rgba(52,199,89,.15); animation:breathe 2s infinite; }
.beacon.waiting_user { color:var(--warn); background:var(--warn-soft); }
.beacon.stalled { color:var(--bad); background:var(--bad-soft); }
.runway { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:16px; padding-top:14px; border-top:1px solid var(--line); }
.runway div { position:relative; padding-right:14px; font-size:14px; font-weight:550; }
.runway div:first-child:after { content:"→"; position:absolute; right:0; top:12px; color:var(--text-3); }
.runway div:last-child { padding-left:18px; border-left:1px solid var(--line-strong); padding-right:0; }
.runway small { display:block; font-weight:400; margin-bottom:4px; }
.head.is-ask { color:var(--warn); }
.asks { border-color:var(--edge); box-shadow:var(--shadow); }
.ask { padding:14px 20px; }
.ask-opts { grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr)); gap:10px; }
.graph-scroll { overflow:auto; max-height:480px; }
#dag { position:relative; display:grid; gap:32px; padding:4px 2px; }
#dag svg { position:absolute; inset:0; color:var(--text-3); stroke-width:1.35; pointer-events:none; }
.level { display:grid; gap:12px; align-content:space-evenly; min-width:0; }
.node, .desk { position:relative; padding:12px; border-radius:14px; background:var(--glass); border:1px solid var(--line); }
.node { display:flex; flex-direction:column; gap:6px; justify-content:center; }
.node[data-tone=running] { border-color:var(--accent-line); }
.node .lineup, .desk .lineup { gap:4px 6px; }
.node .tid, .desk .tid { max-width:100%; }
.node strong { font-size:13px; font-weight:600; }
.jump { margin-left:auto; position:relative; z-index:1; color:var(--accent); font-size:12px; white-space:nowrap; }
.jump:hover, .glass a:hover { text-decoration:underline; text-underline-offset:3px; }
.target::after { content:""; position:absolute; inset:0; border-radius:14px; }
.node:has(.target:hover), .desk:has(.target:hover) { background:var(--surface); }
#graph-note:not(:empty) { margin-top:8px; }
.desks { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(246px,100%),1fr)); gap:10px; }
#floor p.muted { margin:10px 0 6px; }
.desk h3 { margin:9px 0 4px; }
.desk time { font:600 13px var(--mono); margin-left:auto; }
.desk .jump { margin:0 0 0 6px; }
.desk footer { display:flex; flex-wrap:wrap; align-items:center; gap:4px 10px; border-top:1px solid var(--line); margin-top:12px; padding-top:9px; font-size:12px; }
.desk code { font:12px var(--mono); }
.track, .risk, .glass details { padding-top:12px; margin-top:12px; border-top:1px solid var(--line); }
.track .lineup + .lineup { margin-top:10px; }
.track .lineup small { margin-left:auto; }
.track b { font-weight:600; }
.meter { height:5px; margin:7px 0 10px; border-radius:6px; background:var(--sunken); overflow:hidden; }
.meter i { display:block; height:100%; background:var(--seg-done); border-radius:inherit; }
.glass summary { cursor:pointer; color:var(--text-2); font-size:12px; }
.glass details a { color:var(--accent); }
.risk h3 { margin:6px 0 2px; }
.risk a { margin-left:auto; }
.scores { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px; margin:12px 0; }
.score { padding:10px 12px; background:var(--hover); border-radius:12px; }
.score strong { display:block; font-size:19px; margin-top:3px; }
.score small { display:block; font-size:11.5px; }
.tiers { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin-top:14px; }
.tiers .meter { margin-bottom:3px; }
#health .scores { grid-template-columns:repeat(auto-fit,minmax(min(136px,100%),1fr)); margin-bottom:0; }
#health .score strong { font-size:17px; }
#health-error, .glass .error { color:var(--bad); }
.glass .warn { color:var(--warn); }
@media (max-width:1020px) {
  #overview { grid-template-columns:minmax(0,1fr); }
  .stack { display:contents; }
  #goal { grid-row:3; }
  .glass { padding:16px; }
  .hero { padding:18px 20px; }
  .runway div { font-size:13px; text-wrap:balance; }
  .node { padding:10px; }
  #dag { gap:24px; }
}
@media (min-width:561px) and (max-width:680px) {
  .runway { gap:10px; grid-template-columns:1fr 1fr; }
  .runway div:last-child { grid-column:1 / -1; padding:0; border:0; }
  .runway div:last-child small { display:inline; margin-right:12px; }
}
@media (max-width:560px) {
  .runway { grid-template-columns:minmax(0,1fr); gap:10px; }
  .runway div:last-child { border:0; padding:0; }
  .runway div:first-child:after { display:none; }
  .runway small { display:inline-block; min-width:84px; margin:0; }
  .switch button { padding-inline:8px; }
}
@media (prefers-reduced-motion:reduce) { .beacon.advancing::before { animation:none; } }
</style>
</head>
<body>
<svg class="defs" aria-hidden="true" focusable="false"><defs>
  <mask id="dp-agy-m" maskUnits="userSpaceOnUse" x="0" y="1" width="24" height="23"><path d="M21.751 22.607c1.34 1.005 3.35.335 1.508-1.508C17.73 15.74 18.904 1 12.037 1 5.17 1 6.342 15.74.815 21.1c-2.01 2.009.167 2.511 1.507 1.506 5.192-3.517 4.857-9.714 9.715-9.714 4.857 0 4.522 6.197 9.714 9.715z" fill="#fff" stroke="none"/></mask>
  <filter id="dp-agy-1" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="-3.288" y="-11.917" width="19.838" height="17.587"><feGaussianBlur stdDeviation="1.117"/></filter>
  <filter id="dp-agy-2" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="4.251" y="-13.493" width="38.9" height="38.565"><feGaussianBlur stdDeviation="5.4"/></filter>
  <filter id="dp-agy-3" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="-21.889" y="-10.592" width="40.955" height="36.517"><feGaussianBlur stdDeviation="4.591"/></filter>
  <filter id="dp-agy-5" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="-19.099" y="-10.278" width="36.632" height="36.595"><feGaussianBlur stdDeviation="4.591"/></filter>
  <filter id="dp-agy-6" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x=".981" y="8.758" width="33.533" height="34.087"><feGaussianBlur stdDeviation="4.363"/></filter>
  <filter id="dp-agy-7" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="-6.143" y="-21.659" width="35.978" height="35.276"><feGaussianBlur stdDeviation="3.954"/></filter>
  <filter id="dp-agy-8" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="-11.96" y="-.46" width="45.114" height="46.523"><feGaussianBlur stdDeviation="3.531"/></filter>
  <filter id="dp-agy-9" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="10.485" y=".58" width="25.094" height="24.054"><feGaussianBlur stdDeviation="3.159"/></filter>
  <filter id="dp-agy-10" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="5.833" y="-12.467" width="33.508" height="30.007"><feGaussianBlur stdDeviation="2.669"/></filter>
  <filter id="dp-agy-11" filterUnits="userSpaceOnUse" color-interpolation-filters="sRGB" x="-8.355" y="-8.876" width="22.194" height="26.151"><feGaussianBlur stdDeviation="3.303"/></filter>
  <g id="dp-agy-mark" mask="url(#dp-agy-m)" stroke="none">
    <g filter="url(#dp-agy-1)"><path d="M-1.018-3.992c-.408 3.591 2.686 6.89 6.91 7.37 4.225.48 7.98-2.043 8.387-5.633.408-3.59-2.686-6.89-6.91-7.37-4.225-.479-7.98 2.043-8.387 5.633z" fill="#FFE432"/></g>
    <g filter="url(#dp-agy-2)"><path d="M15.269 7.747c1.058 4.557 5.691 7.374 10.348 6.293 4.657-1.082 7.575-5.653 6.516-10.21-1.058-4.556-5.691-7.374-10.348-6.292-4.657 1.082-7.575 5.653-6.516 10.21z" fill="#FC413D"/></g>
    <g filter="url(#dp-agy-3)"><path d="M-12.443 10.804c1.338 4.703 7.36 7.11 13.453 5.378 6.092-1.733 9.947-6.95 8.61-11.652C8.282-.173 2.26-2.58-3.833-.848-9.925.884-13.78 6.1-12.443 10.804z" fill="#00B95C"/></g>
    <g filter="url(#dp-agy-3)"><path d="M-12.443 10.804c1.338 4.703 7.36 7.11 13.453 5.378 6.092-1.733 9.947-6.95 8.61-11.652C8.282-.173 2.26-2.58-3.833-.848-9.925.884-13.78 6.1-12.443 10.804z" fill="#00B95C"/></g>
    <g filter="url(#dp-agy-5)"><path d="M-7.608 14.703c3.352 3.424 9.126 3.208 12.896-.483 3.77-3.69 4.108-9.459.756-12.883C2.69-2.087-3.083-1.871-6.853 1.82c-3.77 3.69-4.108 9.458-.755 12.883z" fill="#00B95C"/></g>
    <g filter="url(#dp-agy-6)"><path d="M9.932 27.617c1.04 4.482 5.384 7.303 9.7 6.3 4.316-1.002 6.971-5.448 5.93-9.93-1.04-4.483-5.384-7.304-9.7-6.301-4.316 1.002-6.971 5.448-5.93 9.93z" fill="#3186FF"/></g>
    <g filter="url(#dp-agy-7)"><path d="M2.572-8.185C.392-3.329 2.778 2.472 7.9 4.771c5.122 2.3 11.042.227 13.222-4.63 2.18-4.855-.205-10.656-5.327-12.955-5.122-2.3-11.042-.227-13.222 4.63z" fill="#FBBC04"/></g>
    <g filter="url(#dp-agy-8)"><path d="M-3.267 38.686c-5.277-2.072 3.742-19.117 5.984-24.83 2.243-5.712 8.34-8.664 13.616-6.592 5.278 2.071 11.533 13.482 9.29 19.195-2.242 5.713-23.613 14.298-28.89 12.227z" fill="#3186FF"/></g>
    <g filter="url(#dp-agy-9)"><path d="M28.71 17.471c-1.413 1.649-5.1.808-8.236-1.878-3.135-2.687-4.531-6.201-3.118-7.85 1.412-1.649 5.1-.808 8.235 1.878s4.532 6.2 3.119 7.85z" fill="#749BFF"/></g>
    <g filter="url(#dp-agy-10)"><path d="M18.163 9.077c5.81 3.93 12.502 4.19 14.946.577 2.443-3.612-.287-9.727-6.098-13.658-5.81-3.931-12.502-4.19-14.946-.577-2.443 3.612.287 9.727 6.098 13.658z" fill="#FC413D"/></g>
    <g filter="url(#dp-agy-11)"><path d="M-.915 2.684c-1.44 3.473-.97 6.967 1.05 7.804 2.02.837 4.824-1.3 6.264-4.772 1.44-3.473.97-6.967-1.05-7.804-2.02-.837-4.824 1.3-6.264 4.772z" fill="#FFEE48"/></g>
  </g>
</defs></svg>
<header class="bar">
  <div class="bar-main" id="bar-list">
    <span class="repo" id="repo"></span>
    <span id="integ-slot"></span>
    <nav class="switch" aria-label="看板视图"><button data-page="overview" aria-pressed="true">项目总览</button><button data-page="tasks" aria-pressed="false">任务清单</button></nav>
  </div>
  <div class="bar-main is-task" id="bar-task" hidden></div>
  <span class="live" id="live" data-state="live" title="每 2 秒自动刷新"><i></i><span id="live-text">实时</span></span>
</header>
<main id="app">
  <div class="problem" id="problem" hidden></div>
  <div class="view" id="view-list">
    <section id="pulse" class="glass hero" hidden></section>
    <section id="sec-ask" hidden><h2 class="head is-ask"><span id="ask-label"></span><b id="n-ask"></b></h2><div class="asks" id="asks"></div></section>
    <section id="sec-land" hidden><div class="lands" id="lands"></div></section>
    <section id="sec-alert" hidden><h2 class="head">需要处理 <b id="n-alert"></b></h2><div class="group" id="alert"></div></section>
    <div id="overview" hidden>
      <div class="stack">
        <section class="glass" id="dispatch">
          <div class="cap"><h2>派工与依赖</h2><button class="action" id="history">全部历史</button></div>
          <div class="graph-scroll"><div id="dag"></div></div>
          <div class="muted" id="graph-note"></div>
        </section>
        <section class="glass" id="floor"></section>
        <section class="glass" id="health" hidden>
          <div class="cap"><h2 id="health-label"></h2><button class="action" id="refresh">立即刷新探针</button></div>
          <div id="health-error" role="status"></div><div id="health-body"></div>
        </section>
      </div>
      <div class="stack">
        <section class="glass" id="goal" hidden></section>
        <section class="glass" id="risks"></section>
        <section class="glass" id="efficiency"></section>
      </div>
    </div>
    <div id="task-list" class="view">
    <section id="sec-active" hidden><h2 class="head"><button class="head-btn" type="button" data-toggle-section="active" aria-expanded="true"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3.5L10.5 8 6 12.5"/></svg><span>进行中</span><b id="n-active"></b></button><button class="head-act" type="button" id="cards-all" data-cards-all="" hidden></button></h2><div class="cards" id="active"></div></section>
    <section id="sec-queued" hidden><h2 class="head"><button class="head-btn" type="button" data-toggle-section="queued" aria-expanded="true"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3.5L10.5 8 6 12.5"/></svg><span>排队</span><b id="n-queued"></b></button></h2><div class="group is-quiet" id="queued"></div></section>
    <div class="empty" id="empty" hidden></div>
    <section id="sec-folds" hidden><div class="folds" id="folds"></div></section>
    </div>
  </div>
  <div class="view" id="view-task" hidden>
    <div id="d-head"></div>
    <section id="d-agents"></section>
    <section id="d-steps"></section>
    <section id="d-diff"></section>
    <section id="d-scope"></section>
  </div>
</main>
<script>
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var ICON = {
    done: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 8.4l2.6 2.6L12 5.4"/></svg>',
    failed: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 5l6 6M11 5l-6 6"/></svg>',
    attention: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6.5 4L3.5 7l3 3M4 7h5.2a3 3 0 0 1 0 6H8"/></svg>',
    cancelled: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4.5 8h7"/></svg>',
    chevron: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3.5L10.5 8 6 12.5"/></svg>',
    back: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M10 3.5L5.5 8l4.5 4.5"/></svg>'
  };
  var GO = '<svg class="go" viewBox="0 0 16 16" aria-hidden="true"><path d="M6 3.5L10.5 8 6 12.5"/></svg>';
  var HOP = '<svg class="hop-arrow" viewBox="0 0 13 8" aria-hidden="true"><path d="M1 4h10.5M8.5 1l3 3-3 3"/></svg>';
  /* the marks of the three agent families, drawn inline so the page needs nothing from outside */
  var SPARK = 'M4.709 15.955l4.72-2.647.08-.23-.08-.128H9.2l-.79-.048-2.698-.073-2.339-.097-2.266-.122-.571-.121L0 11.784l.055-.352.48-.321.686.06 1.52.103 2.278.158 1.652.097 2.449.255h.389l.055-.157-.134-.098-.103-.097-2.358-1.596-2.552-1.688-1.336-.972-.724-.491-.364-.462-.158-1.008.656-.722.881.06.225.061.893.686 1.908 1.476 2.491 1.833.365.304.145-.103.019-.073-.164-.274-1.355-2.446-1.446-2.49-.644-1.032-.17-.619a2.97 2.97 0 01-.104-.729L6.283.134 6.696 0l.996.134.42.364.62 1.414 1.002 2.229 1.555 3.03.456.898.243.832.091.255h.158V9.01l.128-1.706.237-2.095.23-2.695.08-.76.376-.91.747-.492.584.28.48.685-.067.444-.286 1.851-.559 2.903-.364 1.942h.212l.243-.242.985-1.306 1.652-2.064.73-.82.85-.904.547-.431h1.033l.76 1.129-.34 1.166-1.064 1.347-.881 1.142-1.264 1.7-.79 1.36.073.11.188-.02 2.856-.606 1.543-.28 1.841-.315.833.388.091.395-.328.807-1.969.486-2.309.462-3.439.813-.042.03.049.061 1.549.146.662.036h1.622l3.02.225.79.522.474.638-.079.485-1.215.62-1.64-.389-3.829-.91-1.312-.329h-.182v.11l1.093 1.068 2.006 1.81 2.509 2.33.127.578-.322.455-.34-.049-2.205-1.657-.851-.747-1.926-1.62h-.128v.17l.444.649 2.345 3.521.122 1.08-.17.353-.608.213-.668-.122-1.374-1.925-1.415-2.167-1.143-1.943-.14.08-.674 7.254-.316.37-.729.28-.607-.461-.322-.747.322-1.476.389-1.924.315-1.53.286-1.9.17-.632-.012-.042-.14.018-1.434 1.967-2.18 2.945-1.726 1.845-.414.164-.717-.37.067-.662.401-.589 2.388-3.036 1.44-1.882.93-1.086-.006-.158h-.055L4.132 18.56l-1.13.146-.487-.456.061-.746.231-.243 1.908-1.312-.006.006z';
  var KNOT = 'M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z';
  var BRAND = {
    codex: '<svg viewBox="0 0 24 24" aria-hidden="true"><path class="bk" d="' + KNOT + '"/></svg>',
    claude: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="' + SPARK + '" fill="#D97757" fill-rule="nonzero" stroke="none"/></svg>',
    agy: '<svg viewBox="0 0 24 24" aria-hidden="true"><use href="#dp-agy-mark"/></svg>',
    none: '<svg viewBox="0 0 24 24" aria-hidden="true"><path class="bn" d="M12 3.6 19.4 7.7v8.6L12 20.4l-7.4-4.1V7.7zM4.9 7.9 12 11.9l7.1-4M12 11.9v8.2" fill="none"/></svg>'
  };
  var ui = {
    data: null, detail: null, route: { view: 'list' }, problem: '', skew: 0,
    openSteps: {}, openAgents: {}, seen: {}, first: true,
    prefs: { sections: {}, cards: {}, folds: {} }, prefKey: null,
    fails: 0, timer: null, seq: 0, inApp: false, listScroll: 0, hadSelection: false,
    asks: {}, uiVersion: null, page: "overview", history: false, etag: null,
    land: { state: 'idle', msg: '', tone: '', until: 0, shown: false }
  };
  var RECEIPT_MS = 2600;  /* how long "已通知主控" stays after the answer is in */

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function pad(n) { return n < 10 ? '0' + n : '' + n; }
  function serverNow() { return Date.now() - ui.skew; }
  function clock(iso) {
    var secs = Math.max(0, Math.floor((serverNow() - Date.parse(iso)) / 1000));
    if (isNaN(secs)) return '';
    var h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60), s = secs % 60;
    return h ? h + ':' + pad(m) + ':' + pad(s) : m + ':' + pad(s);
  }
  function ago(iso) {
    var secs = Math.max(0, Math.floor((serverNow() - Date.parse(iso)) / 1000));
    if (isNaN(secs)) return '';
    if (secs < 5) return '刚刚';
    if (secs < 60) return secs + ' 秒前';
    if (secs < 3600) return Math.floor(secs / 60) + ' 分钟前';
    if (secs < 86400) return Math.floor(secs / 3600) + ' 小时前';
    return Math.floor(secs / 86400) + ' 天前';
  }
  function tick() {
    var i, nodes = document.querySelectorAll('[data-since]');
    for (i = 0; i < nodes.length; i++) {
      var a = clock(nodes[i].getAttribute('data-since'));
      if (nodes[i].textContent !== a) nodes[i].textContent = a;
    }
    for (const el of document.querySelectorAll('[data-silent]')) {
      const minutes = Math.floor((serverNow() - Date.parse(el.dataset.silent)) / 60000);
      const text = minutes + ' 分钟';
      if (el.textContent !== text) el.textContent = text;
    }
    nodes = document.querySelectorAll('[data-ago]');
    for (i = 0; i < nodes.length; i++) {
      var b = ago(nodes[i].getAttribute('data-ago'));
      if (b) b += nodes[i].getAttribute('data-ago-suffix') || '';
      if (nodes[i].textContent !== b) nodes[i].textContent = b;
    }
  }
  function patch(el, html) {
    if (el.__html !== html) { el.innerHTML = html; el.__html = html; }
  }
  function show(el, on) { if (el.hidden === on) el.hidden = !on; }
  function taskHref(id) { return '#task/' + encodeURIComponent(id); }

  /* ---- what is folded: remembered in this browser, per repository ---- */
  function loadPrefs(name) {
    ui.prefKey = 'pm-board:' + name;
    try {
      var raw = JSON.parse(window.localStorage.getItem(ui.prefKey) || '{}') || {};
      ['sections', 'cards', 'folds'].forEach(function (k) {
        if (raw[k] && typeof raw[k] === 'object') ui.prefs[k] = raw[k];
      });
    } catch (e) { /* private mode or blocked storage: folding still works until the page is closed */ }
  }
  function savePrefs() {
    try { window.localStorage.setItem(ui.prefKey, JSON.stringify(ui.prefs)); } catch (e) { /* see loadPrefs */ }
  }
  /* task IDs start again at T1 in a new round, so a card is remembered together with its start time */
  function cardKey(t) { return t.id + '@' + (t.started_at || ''); }
  function cardOpen(t, manyCards) {
    var v = ui.prefs.cards[cardKey(t)];
    return v === 1 ? true : v === 0 ? false : !manyCards;  /* three or more running: start folded */
  }
  function sectionOpen(key) { return ui.prefs.sections[key] !== 0; }
  function refocus(attr, key) {
    var nodes = document.querySelectorAll('[' + attr + ']');
    for (var i = 0; i < nodes.length; i++) {
      if (nodes[i].getAttribute(attr) === key) { nodes[i].focus({ preventScroll: true }); return; }
    }
  }
  function tag(t) {
    return '<span class="tag" data-tone="' + esc(t.tone) + '"' + (t.status_hint ? ' title="' + esc(t.status_hint) + '"' : '') + '>' + esc(t.status_label) + '</span>';
  }
  /* one agent's mark; `o` is an agent or a task (both carry brand fields), `tone` adds the status dot */
  function av(o, size, tone, tip) {
    var mark = BRAND[o.brand] || (o.brand_letter ? '<b>' + esc(o.brand_letter) + '</b>' : BRAND.none);
    return '<span class="av' + (size ? ' ' + size : '') + '"' + (tip ? ' title="' + esc(tip) + '"' : '') + '>' + mark +
      (tone ? '<i data-tone="' + esc(tone) + '"></i>' : '') + '</span>';
  }

  /* ---- steps ---- */
  function stepRow(s, trailing, liveSub) {
    /* the timer and the pulse sit on the innermost step in progress only */
    var mark = ICON[s.status] || '';
    var time = s.status === 'in_progress' && s.updated_at && !liveSub
      ? '<span class="step-time" data-since="' + esc(s.updated_at) + '"></span>' : '';
    return '<li class="step' + (s.sub ? ' is-sub' : '') + (liveSub ? ' has-live-sub' : '') + '" data-status="' + esc(s.status) + '" data-step="' + esc(s.id) + '">' +
      '<span class="mark" title="' + esc(s.status_label) + '">' + mark + '</span>' +
      '<div class="step-line"><span class="step-label">' + esc(s.label) +
      '<span class="sr">（' + esc(s.status_label) + '）</span></span>' + (trailing || '') + time + '</div>' +
      (s.detail ? '<div class="step-detail">' + esc(s.detail) + '</div>' : '') + '</li>';
  }
  function toggle(key, open, text) {
    return '<button class="fold-btn" type="button" data-toggle-step="' + esc(key) + '" aria-expanded="' + (open ? 'true' : 'false') + '">' +
      ICON.chevron + '<span>' + esc(text) + '</span></button>';
  }
  function stepsHtml(task, full) {
    /* full: the task page shows every sub step; the board folds the finished ones */
    var groups = [], cur = null;
    task.steps.forEach(function (s) {
      if (!s.sub || !cur) { cur = { head: s.sub ? null : s, subs: s.sub ? [s] : [] }; groups.push(cur); }
      else cur.subs.push(s);
    });
    var out = '';
    groups.forEach(function (g, gi) {
      var key = task.id + '/' + (g.head ? g.head.id : 'g' + gi);
      var open = !!ui.openSteps[key];
      var live = !g.head || g.head.status === 'in_progress';
      var shown = g.subs, trailing = '', more = '';
      if (full) {
        /* nothing folded */
      } else if (!live) {
        if (!open) shown = g.subs.filter(function (s) { return s.status === 'failed' || s.status === 'in_progress'; });
        if (g.subs.length) trailing = toggle(key, open, g.subs.length + ' 小步');
      } else if (g.subs.length > 5) {
        var keepFrom = g.subs.length - 3;
        var early = g.subs.filter(function (s, i) { return i < keepFrom && s.status === 'done'; });
        if (early.length) {
          if (!open) shown = g.subs.filter(function (s, i) { return i >= keepFrom || s.status !== 'done'; });
          more = '<li class="step is-sub"><div class="step-line">' +
            toggle(key, open, open ? '收起较早的 ' + early.length + ' 步' : '较早的 ' + early.length + ' 步已完成') + '</div></li>';
        }
      }
      var liveSub = g.subs.some(function (s) { return s.status === 'in_progress'; });
      if (g.head) out += stepRow(g.head, trailing, liveSub);
      out += more;
      shown.forEach(function (s) { out += stepRow(s, ''); });
    });
    return out ? '<ol class="steps">' + out + '</ol>' : '';
  }

  /* ---- decisions waiting for the user ---- */
  function askState(key) {
    return ui.asks[key] || (ui.asks[key] = { item: null, note: '', state: 'idle', chosen: null, error: '', receipt: '', closedAt: 0 });
  }
  function askClosed(st) { return st.state === 'sent' || st.state === 'gone'; }
  function askHtml(a, st) {
    if (askClosed(st)) {
      return '<span class="ask-closed-mark">' + (st.state === 'sent' ? ICON.done : ICON.cancelled) + '</span>' +
        '<span class="ask-closed-text">' + esc(st.receipt) + '</span>';
    }
    var busy = st.state === 'sending';
    var out = '';
    if (a.task_id) {
      out += '<div class="ask-top"><a class="ask-task" href="' + esc(taskHref(a.task_id)) + '"><span class="tid">' + esc(a.task_id) + '</span>' +
        '<span class="ask-task-t">' + esc(a.task_title) + '</span></a>' +
        (a.created_at ? '<span class="ago" data-ago="' + esc(a.created_at) + '"></span>' : '') + '</div>';
    }
    out += '<h3 class="ask-title">' + esc(a.title) + '</h3>';
    if (a.context) out += '<p class="ask-ctx">' + esc(a.context) + '</p>';
    if (a.options.length) {
      out += '<div class="ask-opts">' + a.options.map(function (o) {
        var mine = busy && st.chosen === o.id;
        return '<button class="opt' + (o.recommended ? ' is-rec' : '') + (mine ? ' is-sending' : '') + '" type="button" data-ask-opt="' + esc(o.id) + '"' + (busy ? ' disabled' : '') + '>' +
          '<span class="opt-main"><span class="opt-label">' + esc(o.label) + '</span>' +
          (o.hint ? '<span class="opt-hint">' + esc(o.hint) + '</span>' : '') + '</span>' +
          (mine ? '<span class="opt-state">提交中…</span>' : o.badge ? '<span class="opt-badge">' + esc(o.badge) + '</span>' : '') + '</button>';
      }).join('') + '</div>';
    }
    if (a.allow_note) {
      /* what is typed, and whether the button beside it is live, are set on the elements (see syncAsks), */
      /* so a refresh never rewrites the field someone is typing in */
      out += '<div class="ask-note"><input class="ask-input" type="text" maxlength="500" autocomplete="off" data-ask-note' +
        ' placeholder="' + esc(a.note_placeholder) + '" aria-label="' + esc(a.note_placeholder) + '"' + (busy ? ' disabled' : '') + '>' +
        '<button class="ask-send" type="button" data-ask-send>' + (busy && st.chosen === null ? '提交中…' : esc(a.note_send_label)) + '</button></div>';
    }
    if (st.state === 'error' && st.error) out += '<div class="ask-err" role="alert">' + esc(st.error) + '</div>';
    return out;
  }
  function syncAsks(box, items) {
    var old = {}, i, prev = null;
    for (i = 0; i < box.children.length; i++) old[box.children[i].getAttribute('data-ask')] = box.children[i];
    items.forEach(function (a) {
      var st = askState(a.key), el = old[a.key];
      if (!el) {
        el = document.createElement('article');
        el.setAttribute('data-ask', a.key);
        el.className = 'ask' + (ui.first ? '' : ' enter');
      } else delete old[a.key];
      el.classList.toggle('is-closed', askClosed(st));
      var html = askHtml(a, st);
      if (el.__html !== html) {
        var held = el.contains(document.activeElement) ? document.activeElement : null;
        var heldOpt = held && held.getAttribute('data-ask-opt');
        var caret = held && held.hasAttribute('data-ask-note') ? [held.selectionStart, held.selectionEnd] : null;
        el.innerHTML = html; el.__html = html;
        var again = caret ? el.querySelector('[data-ask-note]') : null;
        if (heldOpt) {
          var opts = el.querySelectorAll('[data-ask-opt]');
          for (i = 0; i < opts.length; i++) if (opts[i].getAttribute('data-ask-opt') === heldOpt) again = opts[i];
        }
        var field = el.querySelector('[data-ask-note]');
        if (field) field.value = st.note;
        if (again && !again.disabled) {
          again.focus({ preventScroll: true });
          if (caret) { try { again.setSelectionRange(caret[0], caret[1]); } catch (e) { /* not a text field any more */ } }
        }
      }
      var send = el.querySelector('[data-ask-send]');
      if (send) send.disabled = st.state === 'sending' || !st.note.trim();
      var want = prev ? prev.nextSibling : box.firstChild;
      if (el !== want) box.insertBefore(el, want);
      prev = el;
    });
    for (var key in old) if (Object.prototype.hasOwnProperty.call(old, key)) old[key].remove();
  }
  function renderAsks(d) {
    var listed = {}, items = [], waiting = 0, now = Date.now();
    (d.attention || []).forEach(function (a) {
      var st = askState(a.key);
      st.item = a; listed[a.key] = 1;
      if (!askClosed(st)) waiting += 1;
      items.push(a);
    });
    for (var key in ui.asks) {
      if (!Object.prototype.hasOwnProperty.call(ui.asks, key) || listed[key]) continue;
      var st = ui.asks[key];
      /* answered: its receipt stays for a moment; anything else left the board (withdrawn, or settled in chat) */
      if (askClosed(st) && st.item && now - st.closedAt < RECEIPT_MS) items.push(st.item);
      else if (st.state !== 'sending') delete ui.asks[key];
    }
    items.sort(function (x, y) {
      var a = (x.created_at || '') + '\n' + x.id, b = (y.created_at || '') + '\n' + y.id;
      return a < b ? -1 : a > b ? 1 : 0;
    });
    show($('sec-ask'), items.length > 0);
    if ($('ask-label').textContent !== d.attention_label) $('ask-label').textContent = d.attention_label || '';
    $('n-ask').textContent = waiting || '';
    syncAsks($('asks'), items);
    return { shown: items.length, waiting: waiting };
  }
  function submitAsk(key, chosen) {
    var st = ui.asks[key];
    if (!st || !st.item || st.state === 'sending' || askClosed(st)) return;  /* one answer per item, however fast the clicks */
    var note = st.item.allow_note ? st.note.trim() : '';
    if (chosen === null && !note) return;
    st.state = 'sending'; st.chosen = chosen; st.error = '';
    render();
    var body = { chosen: chosen };
    if (note) body.note = note;
    function close(state, text) {
      st.state = state; st.receipt = text; st.closedAt = Date.now();
      schedule(0);
      render();
      setTimeout(render, RECEIPT_MS + 60);
    }
    fetch('api/attention/' + encodeURIComponent(st.item.id) + '/answer', {
      method: 'POST', cache: 'no-store',
      headers: { 'Content-Type': 'application/json', 'X-Dispatch-Request': '1' },
      body: JSON.stringify(body)
    }).then(function (res) {
      return res.json().then(function (d) { return { status: res.status, d: d || {} }; }, function () { return { status: res.status, d: {} }; });
    }).then(function (r) {
      if (r.status === 200 && r.d.ok) close('sent', r.d.receipt || '已通知主控');
      else if (r.status === 409 || r.status === 404) close('gone', r.d.message || '这一项已经处理过了');
      else { st.state = 'error'; st.error = r.d.message || '没提交上，请再点一次'; render(); }
    }).catch(function () {
      st.state = 'error'; st.error = '没连上看板，请稍后再点一次'; render();
    });
  }

  /* ---- merged work still outside the home worktree ---- */
  function landHtml(d) {
    var l = d.landing, st = ui.land, now = Date.now(), out = '';
    var live = st.msg && now < st.until;
    if (l) {
      var sub = [];
      if (l.reason_label) sub.push('<span class="why">' + esc(l.reason_label) + '</span>');
      if (l.files_label) sub.push(esc(l.files_label));
      if (l.next_label) sub.push(esc(l.next_label));
      if (l.at) sub.push('<span class="ago" data-ago="' + esc(l.at) + '" data-ago-suffix="拦下"></span>');
      var busy = st.state === 'sending';
      out += '<div class="land' + (st.shown || ui.first ? '' : ' enter') + '" data-land><div class="land-main">' +
        '<div class="land-title">' + esc(l.title) + '</div>' +
        (sub.length ? '<div class="land-sub">' + sub.join('<span class="dot">·</span>') + '</div>' : '') +
        (live ? '<div class="land-msg" role="status" data-tone="' + esc(st.tone) + '">' + esc(st.msg) + '</div>' : '') + '</div>' +
        '<button class="land-btn" type="button" data-land-retry' + (busy ? ' disabled' : '') + '>' + (busy ? '正在落回…' : esc(l.action_label)) + '</button></div>';
    } else if (live) {
      out += '<div class="land is-receipt" role="status">' + (st.tone ? '' : ICON.done) + '<span>' + esc(st.msg) + '</span></div>';
    }
    st.shown = !!l;
    (d.notices || []).forEach(function (n) {
      out += '<div class="tip"><b>' + esc(n.text) + '</b><span>' + esc(n.detail) + '</span>' +
        (n.since ? '<span class="ago">已等 <span data-since="' + esc(n.since) + '"></span></span>' : '') + '</div>';
    });
    return out;
  }
  function retryLand() {
    var st = ui.land;
    if (st.state === 'sending') return;  /* one landing at a time, however fast the clicks */
    st.state = 'sending'; st.msg = '';
    render();
    function settle(msg, tone, keep) {
      st.state = 'idle'; st.msg = msg; st.tone = tone; st.until = Date.now() + keep;
      render();
      setTimeout(render, keep + 60);
      schedule(0);
    }
    fetch('api/handoff/retry', {
      method: 'POST', cache: 'no-store',
      headers: { 'Content-Type': 'application/json', 'X-Dispatch-Request': '1' },
      body: '{}'
    }).then(function (res) {
      return res.json().then(function (d) { return { status: res.status, d: d || {} }; }, function () { return { status: res.status, d: {} }; });
    }).then(function (r) {
      if (r.status === 200 && r.d.ok && r.d.settled) settle(r.d.message || '已落回主目录', '', RECEIPT_MS);
      else settle(r.d.message || '这次没落回去，请再点一次', 'attention', RECEIPT_MS * 3);
    }).catch(function () {
      settle('没连上看板，请稍后再点一次', 'attention', RECEIPT_MS * 3);
    });
  }

  /* ---- board: cards and rows ---- */
  function loudOf(a) { return a.tone === 'attention' || a.tone === 'failed'; }
  function chainHtml(t) {
    /* agents that share a `hop` worked side by side; each later hop took over from the one before */
    var hops = [], out = '';
    t.agents.forEach(function (a) {
      var last = hops[hops.length - 1];
      if (last && last.hop === a.hop) last.members.push(a); else hops.push({ hop: a.hop, members: [a] });
    });
    if (t.agents_more_label) out += '<span class="hop is-more">' + esc(t.agents_more_label) + '</span>';
    hops.forEach(function (h, i) {
      var loud = h.members.filter(loudOf)[0];
      var live = h.members.some(function (a) { return a.status === 'running'; });
      var tone = loud ? loud.tone : live ? 'running' : h.members[h.members.length - 1].tone;
      out += '<span class="hop" data-tone="' + esc(tone) + '"' + (live ? ' data-live' : '') + '>' +
        (i || t.agents_more_label ? HOP : '') +
        '<span class="hop-avs">' + h.members.map(function (a) { return av(a, '', a.tone, a.tip); }).join('') + '</span>' +
        '<span class="hop-t" title="' + esc(h.members.map(function (a) { return a.tip; }).join('\n')) + '">' + esc(h.members[0].role_label) +
        (loud ? ' · ' + esc(loud.status_label) : '') + '</span>' +
        (loud ? '' : '<span class="sr">（' + esc(h.members[0].status_label) + '）</span>') + '</span>';
    });
    return '<span class="chain">' + out + '</span>';
  }
  function whoHtml(t, running) {
    var out = '';
    if (t.agents && t.agent_count >= 2) out += chainHtml(t);
    else if (t.model_label) {
      var one = t.agents && t.agents.length === 1 ? t.agents[0] : null;
      out += '<span class="solo" title="' + esc(t.model_id || t.model_label) + '">' + av(one || t, '', one && running ? one.tone : '') +
        '<span>' + esc(t.model_label) + '</span></span>';
    }
    if (t.delta_label) out += '<span>' + esc(t.delta_label) + '</span>';
    if (running && t.started_at) out += '<span class="who-side">已运行 <span data-since="' + esc(t.started_at) + '"></span></span>';
    return out ? '<div class="who">' + out + '</div>' : '';
  }
  function crewHtml(t) {
    if (!t.agents || t.agent_count < 2) return '';
    return '<div class="crew">' + t.agents.map(function (a) {
      var by = (a.byline ? esc(a.byline) : '') +
        (loudOf(a) ? (a.byline ? ' · ' : '') + '<span data-tone="' + esc(a.tone) + '">' + esc(a.status_label) + '</span>' : '');
      var time = a.status === 'running'
        ? (a.started_at ? '<span class="step-time" data-since="' + esc(a.started_at) + '"></span>' : '')
        : (a.duration_label ? '<span class="step-time" title="用时">' + esc(a.duration_label) + '</span>' : '');
      return '<div class="crew-row" title="' + esc(a.model_id || '') + '">' + av(a, '', a.tone) +
        '<span class="crew-main"><span class="crew-name">' + esc(a.short_name) + '<span class="sr">（' + esc(a.status_label) + '）</span></span>' +
        (by ? '<span class="crew-by">' + by + '</span>' : '') + '</span>' + time + '</div>';
    }).join('') + '</div>';
  }
  function segsHtml(p) {
    var segs = p.segments || [];
    if (segs.length < 2 || segs.length > 12) return '';  /* past a dozen the marks are too thin to read: the count speaks alone */
    return '<span class="segs' + (segs.length > 6 ? ' is-dense' : '') + '" aria-hidden="true">' + segs.map(function (s) { return '<i data-s="' + esc(s) + '"></i>'; }).join('') + '</span>';
  }
  function stepsBar(t, open) {
    var p = t.progress;
    if (!p) return '';
    var now = '';
    if (!open && p.current_label) {
      now = '<span class="steps-now">' + esc(p.current_label) +
        (p.current_detail ? '<span class="muted"> · ' + esc(p.current_detail) + '</span>' : '') + '</span>' +
        (p.since ? '<span class="step-time" data-since="' + esc(p.since) + '"></span>' : '');
    } else if (!open && p.next_label) {
      now = '<span class="steps-now"><span class="muted">下一步 </span>' + esc(p.next_label) + '</span>';
    }
    return '<button class="steps-bar" type="button" data-toggle-card="' + esc(cardKey(t)) + '" aria-expanded="' + (open ? 'true' : 'false') + '"' +
      ' data-tone="' + esc(p.tone) + '" title="' + (open ? '收起步骤' : '展开步骤') + '">' + ICON.chevron + segsHtml(p) +
      '<span class="steps-sum">' + esc(p.label) + '</span>' + now + '</button>';
  }
  function cardHtml(t, open) {
    var note = t.note_brief || t.note;
    var kind = t.profile_label + (t.profile_hint ? '：' + t.profile_hint : '');
    return '<div class="card-top"><span class="tid" title="' + esc(kind) + '">' + esc(t.id) + '</span>' +
      (t.profile_quiet ? '' : '<span title="' + esc(t.profile_hint) + '">' + esc(t.profile_label) + '</span>') + tag(t) + '</div>' +
      '<h3 class="title"><a href="' + esc(taskHref(t.id)) + '" title="查看任务详情">' + esc(t.title) + '</a></h3>' +
      whoHtml(t, true) +
      stepsBar(t, open) +
      (open || !t.progress ? stepsHtml(t, false) + crewHtml(t) : '') +
      (note ? '<div class="foot"><span class="foot-v"><span class="sr">近况：</span>' + esc(note) + '</span>' +
        (t.note_at ? '<span class="ago" data-ago="' + esc(t.note_at) + '"></span>' : '') + '</div>' : '');
  }
  function syncCards(box, tasks) {
    var old = {}, i;
    for (i = 0; i < box.children.length; i++) old[box.children[i].getAttribute('data-id')] = box.children[i];
    var prev = null;
    tasks.forEach(function (t) {
      var el = old[t.id];
      var isNew = !el;
      if (isNew) {
        el = document.createElement('article');
        el.className = 'card' + (ui.first ? '' : ' enter');
        el.setAttribute('data-id', t.id);
      } else delete old[t.id];
      el.classList.toggle('can-fold', !!t.progress);
      var html = cardHtml(t, cardOpen(t, tasks.length >= 3));
      if (el.__html !== html) {
        el.innerHTML = html; el.__html = html;
        var seen = ui.seen[t.id];
        if (seen && !isNew) {
          var rows = el.querySelectorAll('[data-step]');
          for (var k = 0; k < rows.length; k++) {
            if (!seen[rows[k].getAttribute('data-step')]) rows[k].classList.add('enter');
          }
        }
      }
      var known = ui.seen[t.id] || (ui.seen[t.id] = {});
      t.steps.forEach(function (s) { known[s.id] = 1; });
      var want = prev ? prev.nextSibling : box.firstChild;
      if (el !== want) box.insertBefore(el, want);
      prev = el;
    });
    for (var id in old) if (Object.prototype.hasOwnProperty.call(old, id)) old[id].remove();
  }
  function rowOpen(t) { return '<a class="row" href="' + esc(taskHref(t.id)) + '"><span class="tid">' + esc(t.id) + '</span><div class="row-main">'; }
  function queuedRow(t) {
    return rowOpen(t) + '<div class="row-title">' + esc(t.title) + '</div>' +
      '<div class="row-sub" data-tone="' + esc(t.tone) + '">' + esc(t.waiting_label) + '</div></div>' + GO + '</a>';
  }
  function alertRow(t) {
    return rowOpen(t) + '<div class="row-title">' + esc(t.title) + '</div>' +
      (t.stopped_label ? '<div class="row-sub">' + esc(t.stopped_label) + '</div>' : '') + '</div>' + tag(t) + GO + '</a>';
  }
  function closedFacts(t) {
    var facts = [];
    if (t.merge_commit) facts.push('<code title="暂存分支上的提交">' + esc(t.merge_commit) + '</code>');
    if (t.files_label) facts.push(esc(t.files_label));
    if (t.deployed && t.land_state === 'staged') facts.push('已部署');
    return facts;
  }
  function closedRow(t) {
    var facts = closedFacts(t);
    if (t.stopped_label) facts.push(esc(t.stopped_label));
    return rowOpen(t) + '<div class="row-title">' + esc(t.title) + '</div>' +
      (facts.length ? '<div class="row-sub">' + facts.join('<span class="dot">·</span>') + '</div>' : '') +
      (t.land_note && t.land_note_own ? '<div class="row-sub" data-tone="attention">' + esc(t.land_note) + '</div>' : '') +
      (t.summary ? '<div class="row-sub">' + esc(t.summary) + '</div>' : '') + '</div>' +
      (t.closed_tag ? '<span class="tag lite" data-tone="' + esc(t.closed_tag_tone) + '">' + esc(t.closed_tag) + '</span>' : '') + GO + '</a>';
  }
  function foldsHtml(d) {
    var byId = {};
    d.completed_tasks.concat(d.failed_tasks).forEach(function (t) { byId[t.id] = t; });
    return d.folds.map(function (f) {
      var open = !!ui.prefs.folds[f.key];
      var rows = f.task_ids.map(function (id) { return byId[id] ? closedRow(byId[id]) : ''; }).join('');
      return '<div class="fold" data-fold="' + esc(f.key) + '">' +
        '<button class="fold-head" type="button" data-toggle-fold="' + esc(f.key) + '" aria-expanded="' + (open ? 'true' : 'false') + '">' +
        ICON.chevron + '<span>' + esc(f.label) + '</span><span class="count">' + esc(f.count_label) + '</span>' +
        (f.note_label ? '<span class="fold-note">' + esc(f.note_label) + '</span>' : '') + '</button>' +
        '<div class="fold-body group"' + (open ? '' : ' hidden') + '>' + rows + '</div></div>';
    }).join('');
  }
  function badge(text, tone) {
    return '<span class="tag lite" data-tone="' + esc(tone) + '">' + esc(text) + '</span>';
  }
  function jump(item) {
    return item.thread_link ? '<a class="jump" href="' + esc(item.thread_link) + '" aria-label="打开关联线程">线程 ↗</a>' : '';
  }
  function titleLink(id, title) {
    return '<a class="target" href="' + esc(taskHref(id)) + '">' + esc(title) + '</a>';
  }
  function relative(iso) {
    return iso ? '<time data-ago="' + esc(iso) + '" title="' + esc(iso) + '"></time>' : '时间未记录';
  }
  function heroHtml(d) {
    const p = d.pulse, lead = d.active_tasks[0] || d.queued_tasks[0];
    const title = p.headline || (lead ? lead.id + ' · ' + lead.title : d.goal.title || '等待下一项安排');
    const quiet = p.effective_mode === 'stalled' ? '<span class="error">已静默 <time data-silent="' +
      esc(p.last_activity_at) + '"></time>，没有成员在运行</span>' : '';
    const step = (label, text) => '<div><small>' + label + '</small>' + esc(text || '尚未记录') + '</div>';
    return '<div class="lineup"><span class="beacon ' + esc(p.effective_mode) + '">' + esc(p.label) +
      '</span><span class="stamp">最近动作：' + relative(p.last_activity_at) +
      (p.last_event ? ' · ' + esc(p.last_event) : '') + '</span>' + quiet + '</div><h1>' + esc(title) + '</h1>' +
      '<div class="runway">' + step('下一步', p.next_step) + step('自主推进至', p.runway_until) +
      step('下次请你拍板', p.next_human_gate) + '</div>';
  }

  function renderGoal(d) {
    const g = d.goal, tracks = new Map();
    d.milestones.forEach(m => {
      if (!tracks.has(m.track)) tracks.set(m.track, []);
      tracks.get(m.track).push(m);
    });
    show($('goal'), !!(g.title || g.summary || tracks.size));
    let html = '<div class="cap"><h2>项目目标与里程碑</h2></div><h3>' + esc(g.title) + '</h3>' +
      (g.summary ? '<p class="muted">' + esc(g.summary) + '</p>' : '');
    const states = {planned:['计划中','quiet'], in_progress:['进行中','running'], done:['已完成','done'], blocked:['受阻','attention']};
    tracks.forEach((items, track) => {
      const done = items.filter(m => m.status === 'done').length;
      html += '<div class="track"><div class="lineup"><b>' + esc(track) + '</b><small>里程碑 ' + done + ' / ' + items.length +
        '</small></div>' + meter(done, items.length);
      items.forEach(m => {
        const state = states[m.status] || ['未记录','quiet'];
        html += '<div class="lineup">' + badge(...state) + '<span>' + esc(m.title) + '</span>' +
          (m.total ? '<small>任务 ' + m.completed + ' / ' + m.total + '</small>' : '') + '</div>' +
          (m.note ? '<p class="muted">' + esc(m.note) + '</p>' : '');
      });
      html += '</div>';
    });
    patch($('goal'), html);
  }

  function renderRisks(items) {
    const kinds = {blocker:'阻塞', escalation:'一线上报', deferred:'延后事项', followup:'跟进'};
    const levels = {high:['高风险','failed'], medium:['中风险','attention'], low:['低风险','quiet']};
    function row(r) {
      const origin = r.task_id ? '<a href="' + esc(taskHref(r.task_id)) + '">' + esc(r.task_id) + ' ›</a>' : '';
      const kind = r.status === 'deferred' ? '已延后' : kinds[r.kind];
      return '<div class="risk"><div class="lineup">' + badge(...(levels[r.severity] || ['未分级','quiet'])) +
        '<small>' + esc(kind) + '</small>' + origin + '</div><h3>' + esc(r.title) + '</h3>' +
        (r.detail ? '<p class="muted">' + esc(r.detail) + '</p>' : '') +
        '<p>处置 · ' + esc(r.disposal || '尚未记录') + '</p></div>';
    }
    const open = items.filter(r => r.status !== 'resolved');
    open.sort((a,b) => Object.keys(levels).indexOf(a.severity) - Object.keys(levels).indexOf(b.severity));
    const closed = items.filter(r => r.status === 'resolved');
    const expanded = $('risks').querySelector('details[open]');
    patch($('risks'), '<h2>风险与延后事项</h2>' + (open.map(row).join('') || '<p class="muted">暂无未解决的风险</p>') +
      (closed.length ? '<details><summary>已解决 · ' + closed.length + '</summary>' + closed.map(row).join('') + '</details>' : ''));
    if (expanded && closed.length) $('risks').querySelector('details').open = true;
  }

  function renderFloor(d) {
    const desk = w => {
      const diff = w.diff;
      let stats = !w.has_worktree ? '未关联工作树' : '暂未读到改动';
      if (diff) stats = diff.file_count + ' 个文件' + (diff.counts_partial ? ' · 行数未统计完整' :
        '<code>+' + diff.added + '　−' + diff.deleted + '</code>');
      return '<article class="desk"><div class="lineup"><span class="tid">' + esc(w.task_id) + '</span>' +
        badge(w.role, w.started_at ? 'running' : 'quiet') + (w.started_at ? '<time data-since="' + esc(w.started_at) + '"></time>' : '') +
        jump(w) + '</div><h3>' + titleLink(w.task_id, w.title) + '</h3><div class="muted">' +
        esc([w.model || '未记录模型', w.tier].filter(Boolean).join(' · ')) + '</div><footer>' + stats + '</footer></article>';
    };
    const desks = d.workers.map(desk);
    const others = d.unstaffed.length ? '<p class="muted">在办任务 · 未登记运行中的成员</p><div class="desks">' +
      d.unstaffed.map(desk).join('') + '</div>' : '';
    const waiting = d.queued_tasks.map(t => '<a href="' + esc(taskHref(t.id)) + '">' + esc(t.id + ' ' + t.title) + '</a>');
    const idle = d.unstaffed.length ? '' : '工位空闲';
    patch($('floor'), '<div class="cap"><h2>在线工位<small>' + desks.length + ' 个</small></h2></div>' +
      (desks.length ? '<div class="desks">' + desks.join('') + '</div>' : '<div class="muted">' + idle +
        (waiting.length ? '<p>排队 · ' + waiting.join('、') + '</p>' : '') + '</div>') + others);
  }

  function meter(n, total) {
    return '<div class="meter"><i style="width:' + (total ? 100 * n / total : 0) + '%"></i></div>';
  }
  function score(label, value, hint, tone) {
    return '<div class="score"><span class="muted">' + esc(label) + '</span><strong class="' +
      (tone === 'error' || tone === 'warn' ? tone : '') + '">' + esc(value == null ? '—' : value) +
      '</strong>' + (hint ? '<small>' + esc(hint) + '</small>' : '') + '</div>';
  }
  function duration(s) {
    if (s == null) return '—';
    if (s < 60) return Math.round(s) + ' 秒';
    if (s < 3600) return Math.floor(s / 60) + ' 分钟';
    return Math.floor(s / 3600) + ' 小时 ' + Math.floor(s / 60) % 60 + ' 分';
  }
  function efficiencyHtml(e) {
    const names = {light:'轻量',mid:'中档',standard:'标准',heavy:'高阶'};
    const total = Object.values(e.tiers).reduce((a,b) => a+b, 0);
    const rate = e.reviewed >= 20 ? Math.round(e.first_pass / e.reviewed * 100) + '% · ' : '';
    const bars = Object.keys(names).map(k => '<div><span class="muted">' + names[k] + '</span> ' + e.tiers[k] +
      meter(e.tiers[k], total) + '</div>').join('');
    return '<h2>派工与交付效率</h2><div class="scores">' +
      score('首轮通过', e.reviewed ? e.first_pass + ' / ' + e.reviewed : '—', rate + '首轮返修 ' + e.reworked + ' 单') +
      score('异构复核打回', e.changes_requested + ' 次', '发现 ' + e.findings + ' 个问题') +
      score('交付周期中位数', duration(e.median_seconds), '有时间记录 ' + e.timed + ' 单') +
      score('已交付', e.delivered + ' 单', '已部署 ' + e.deployed + ' 单') + '</div>' +
      '<div class="muted">派工档位 · 已记录 ' + total + ' 单' + (e.unknown_tier ? '，缺档位 ' + e.unknown_tier + ' 单' : '') +
      '</div><div class="tiers">' + bars + '</div><details><summary>统计口径</summary>' +
      '<p>按已派任务的请求档位计数。复核仅统计实现与复核模型均有记录且不同的任务。首轮多人复核需全部明确通过，有一次打回就算返修。问题数包括各轮记录。</p>' +
      '<p>交付含已合入和已完成任务，周期从创建算起。旧任务缺完成时间时用最后更新时间估算。部署以可核实的部署记录为准。</p></details>';
  }

  function renderHealth(h) {
    show($('health'), !!h);
    if (!h) return;
    $('health-label').textContent = h.label;
    $('refresh').disabled = !!h.refreshing || !!ui.refreshing;
    $('refresh').textContent = $('refresh').disabled ? '刷新中…' : '立即刷新探针';
    const tags = {ok:['正常','done'], warn:['需关注','attention'], error:['异常','failed']};
    const metrics = (h.metrics || []).map(m => score(m.label, m.value, m.hint, m.tone));
    patch($('health-body'), '<div class="lineup">' + badge(...(tags[h.status] || ['采样中','quiet'])) +
      esc(h.headline) + (h.updated_at ? '<small>' + relative(h.updated_at) + '</small>' : '') + '</div>' +
      (h.alerts || []).map(a => '<p class="warn">' + esc(a) + '</p>').join('') +
      (metrics.length ? '<div class="scores">' + metrics.join('') + '</div>' : ''));
  }
  $('refresh').onclick = async function () {
    if (this.disabled) return;
    ui.refreshing = this.disabled = true;
    this.textContent = '刷新中…';
    $('health-error').textContent = '';
    try {
      const res = await fetch('api/health/refresh', {method:'POST', headers:{'X-Dispatch-Request':'1'}});
      if (!res.ok) throw new Error();
    } catch (_) {
      $('health-error').textContent = '刷新请求失败，请重试';
    } finally {
      ui.refreshing = false;
      ui.etag = null;
      schedule(150);
    }
  };

  /* Limit only historical ancestors. A broken dependency or cycle must never hide current work. */
  function renderGraph(d) {
    const live = d.active_tasks.concat(d.queued_tasks);
    const all = live.concat(d.completed_tasks, d.failed_tasks);
    const byId = new Map(all.map(t => [t.id, t]));
    const selected = new Set((ui.history ? all : live).map(t => t.id));
    if (!ui.history) {
      if (!live.length) d.completed_tasks.slice(0,3).forEach(t => selected.add(t.id));
      for (const id of selected) {
        for (const dep of byId.get(id).depends_on) {
          if (selected.size < live.length + 8 && byId.has(dep)) selected.add(dep);
        }
      }
    }
    const history = $('history');
    history.textContent = ui.history ? '聚焦当前' : '全部历史';
    history.setAttribute('aria-pressed', String(ui.history));
    show(history, ui.history || selected.size < all.length);
    show($('dispatch'), !!all.length);
    const incoming = new Map(), out = new Map(), ready = [], layers = [], depth = new Map();
    let missing = false, trimmed = false;
    for (const id of selected) {
      const parents = byId.get(id).depends_on.filter(parent => {
        if (!byId.has(parent)) missing = true;
        else if (!selected.has(parent)) trimmed = true;
        return selected.has(parent);
      });
      incoming.set(id, parents.length);
      if (!parents.length) ready.push(id);
      for (const parent of parents) {
        if (!out.has(parent)) out.set(parent, []);
        out.get(parent).push(id);
      }
    }
    for (const id of ready) {
      const level = depth.get(id) || 0;
      if (!layers[level]) layers[level] = [];
      layers[level].push(id);
      for (const child of out.get(id) || []) {
        depth.set(child, Math.max(depth.get(child) || 0, level + 1));
        incoming.set(child, incoming.get(child) - 1);
        if (!incoming.get(child)) ready.push(child);
      }
    }
    const cycle = ready.length !== selected.size;
    if (cycle) layers.push([...selected].filter(id => incoming.get(id)));
    const note = [cycle && '存在循环依赖，相关任务列在末列', missing && '部分前置任务未登记',
      trimmed && '较早的前置任务已折叠', !live.length && !ui.history && '当前没有派工，展示最近完成的任务'];
    function node(id) {
      const t = byId.get(id);
      return '<div class="node" data-id="' + esc(id) + '" data-tone="' + esc(t.tone) +
        '"><div class="lineup"><span class="tid">' + esc(id) + '</span>' + badge(t.status_label,t.tone) +
        '</div><strong>' + titleLink(id,t.title) + '</strong><div class="lineup muted">' +
        esc([t.model_label, t.tier_label].filter(Boolean).join(' · ')) + jump(t) + '</div></div>';
    }
    const box = $('dag');
    const html = '<svg aria-hidden="true"></svg>' +
      layers.map(layer => '<div class="level">' + layer.map(node).join('') + '</div>').join('');
    const edges = JSON.stringify([...out]);
    if (box.__html !== html || box.edges !== edges) {
      box.edges = edges;
      box.links = out;
      box.style.gridTemplateColumns = 'repeat(' + Math.max(1,layers.length) + ',minmax(0,1fr))';
      box.style.minWidth = Math.max(0,layers.length * 181 - 20) + 'px';
      patch(box, html);
      drawGraph();
    }
    $('graph-note').textContent = note.filter(Boolean).join(' · ');
  }
  function drawGraph() {
    const box = $('dag');
    if (!box.offsetWidth || !box.links) return;
    const nodes = new Map([...box.querySelectorAll('.node')].map(n => [n.dataset.id,n]));
    const svg = box.querySelector('svg');
    svg.setAttribute('width', box.clientWidth);
    svg.setAttribute('height', box.clientHeight);
    const lines = [];
    box.links.forEach((targets, parent) => {
      const a = nodes.get(parent);
      for (const id of targets) {
        const b = nodes.get(id);
        const x = a.offsetLeft + a.offsetWidth, y = a.offsetTop + a.offsetHeight/2;
        const end = b.offsetLeft - 2, z = b.offsetTop + b.offsetHeight/2;
        if (end <= x) continue;
        const mid = (x + end) / 2;
        const curve = end-x < 50 ? 'C'+mid+','+y+' '+mid+','+z+' '+end+','+z :
          'C'+(x+16)+','+y+' '+x+',2 '+(x+16)+',2 H'+(end-16)+' C'+end+',2 '+(end-16)+','+z+' '+end+','+z;
        lines.push('<path d="M'+x+','+y+curve+' m-4,-3 l4,3 -4,3"/>');
      }
    });
    patch(svg, lines.join(''));
  }
  new ResizeObserver(drawGraph).observe($('dag'));
  $('history').onclick = () => { ui.history = !ui.history; renderGraph(ui.data); };
  document.querySelectorAll('[data-page]').forEach(b => {
    b.onclick = () => {
      if (ui.page === b.dataset.page) return;
      ui.page = b.dataset.page;
      render();
      window.scrollTo(0,0);
    };
  });
  function renderTower(d) {
    const overview = ui.page === 'overview' && d.initialized && !!d.pulse;
    document.querySelectorAll('[data-page]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.page === ui.page)));
    show($('task-list'), !overview);
    show($('overview'), overview);
    show($('pulse'), overview);
    if (!overview) return;
    patch($('pulse'), heroHtml(d));
    renderGoal(d);
    renderGraph(d);
    renderFloor(d);
    renderRisks(d.risks);
    renderHealth(d.health);
    const explaining = $('efficiency').querySelector('details[open]');
    patch($('efficiency'), efficiencyHtml(d.efficiency));
    if (explaining) $('efficiency').querySelector('details').open = true;
  }

  function renderList() {
    var d = ui.data;
    if (!d) return;
    if (!ui.prefKey) loadPrefs(d.repo.name);
    if ($('repo').textContent !== d.repo.name) $('repo').textContent = d.repo.name;
    var asks = renderAsks(d);
    renderTower(d);
    document.title = (asks.waiting ? '(' + asks.waiting + ') ' : '') + d.repo.name + ' · 任务看板';
    var integ = d.integration || {};
    patch($('integ-slot'), !integ.label ? '' : integ.tone === 'todo'
      ? '<button class="integ" type="button" data-open-fold="completed" title="' + esc(integ.hint) + '">' + esc(integ.label) + '</button>'
      : '<span class="integ" title="' + esc(integ.hint) + '">' + esc(integ.label) + '</span>');
    var lands = landHtml(d);
    show($('sec-land'), !!lands);
    patch($('lands'), lands);

    var alerts = d.failed_tasks.filter(function (t) { return t.needs_attention; });
    show($('sec-alert'), alerts.length > 0);
    $('n-alert').textContent = alerts.length;
    patch($('alert'), alerts.map(alertRow).join(''));

    var many = d.active_tasks.length >= 3, activeOpen = sectionOpen('active'), queuedOpen = sectionOpen('queued');
    show($('sec-active'), d.active_tasks.length > 0);
    $('n-active').textContent = d.active_tasks.length;
    document.querySelector('[data-toggle-section="active"]').setAttribute('aria-expanded', activeOpen ? 'true' : 'false');
    show($('active'), activeOpen);
    syncCards($('active'), d.active_tasks);
    var anyOpen = d.active_tasks.some(function (t) { return t.progress && cardOpen(t, many); });
    var all = $('cards-all');
    show(all, activeOpen && d.active_tasks.length >= 2);
    all.setAttribute('data-cards-all', anyOpen ? 'close' : 'open');
    if (all.textContent !== (anyOpen ? '全部收起' : '全部展开')) all.textContent = anyOpen ? '全部收起' : '全部展开';
    if (d.ok && d.initialized) {
      /* forget cards that are no longer running, so the record stays small */
      var alive = {}, changed = false;
      d.active_tasks.forEach(function (t) { alive[cardKey(t)] = 1; });
      for (var k in ui.prefs.cards) {
        if (Object.prototype.hasOwnProperty.call(ui.prefs.cards, k) && !alive[k]) { delete ui.prefs.cards[k]; changed = true; }
      }
      if (changed) savePrefs();
    }

    show($('sec-queued'), d.queued_tasks.length > 0);
    $('n-queued').textContent = d.queued_tasks.length;
    document.querySelector('[data-toggle-section="queued"]').setAttribute('aria-expanded', queuedOpen ? 'true' : 'false');
    show($('queued'), queuedOpen);
    patch($('queued'), d.queued_tasks.map(queuedRow).join(''));

    var idle = !ui.problem && !d.active_tasks.length && !d.queued_tasks.length && !alerts.length && !asks.shown && !lands;
    show($('empty'), idle);
    if (idle) {
      patch($('empty'), d.initialized
        ? '<strong>现在没有在跑的任务</strong>新任务派出后会出现在这里'
        : '<strong>还没有开始编排</strong>在会话里输入 $project-manager 后，任务会出现在这里');
    }

    show($('sec-folds'), d.folds.length > 0);
    patch($('folds'), foldsHtml(d));
    ui.first = false;
  }

  /* ---- task page ---- */
  function block(title, body) {
    return '<div class="kv"><div class="kv-k">' + title + '</div>' + body + '</div>';
  }
  function agentBody(a) {
    var out = '';
    if (a.brief) out += block('派发指令', '<div class="pre">' + esc(a.brief) + '</div>');
    if (a.summary) out += block(esc(a.summary_title), '<div class="pre">' + esc(a.summary) + '</div>');
    if (a.findings && a.findings.length) {
      out += block(esc(a.findings_title) + ' <b>' + a.findings.length + '</b>',
        '<ol class="findings">' + a.findings.map(function (f) { return '<li>' + esc(f) + '</li>'; }).join('') + '</ol>');
    }
    return out || '<div class="quiet" style="padding:0">还没有记录派发指令和回执</div>';
  }
  function agentHtml(task, a) {
    var key = task.id + '/' + a.id;
    var open = !!ui.openAgents[key];
    var full = a.brief !== undefined;  /* the board's short record has no brief or receipt yet */
    var sub = [];
    if (a.findings_label) sub.push(esc(a.findings_label));
    if (a.headline && !(open && a.headline === (a.summary || '').split('\n')[0])) sub.push(esc(a.headline));
    var time = a.status === 'running'
      ? (a.started_at ? '<span class="step-time" data-since="' + esc(a.started_at) + '"></span>' : '')
      : (a.duration_label ? '<span class="step-time" title="用时">' + esc(a.duration_label) + '</span>' : '');
    return '<div class="agent" data-agent="' + esc(a.id) + '">' +
      '<button class="agent-head" type="button" data-toggle-agent="' + esc(key) + '" aria-expanded="' + (open ? 'true' : 'false') + '">' +
      av(a, 'lg', a.tone) + '<span class="agent-main"><span class="agent-name" title="' + esc(a.title || a.name) + '">' + esc(a.short_name || a.name) + '</span>' +
      (a.byline ? '<span class="agent-by" title="' + esc(a.model_id || '') + '">' + esc(a.byline) + '</span>' : '') +
      (sub.length ? '<span class="agent-sub">' + sub.join('<span class="dot"> · </span>') + '</span>' : '') + '</span>' +
      '<span class="agent-side"><span class="tag" data-tone="' + esc(a.tone) + '">' + esc(a.status_label) + '</span>' + time + '</span>' + GO + '</button>' +
      (open ? '<div class="agent-body">' + (full ? agentBody(a) : '<div class="quiet" style="padding:0">正在读取…</div>') + '</div>' : '') + '</div>';
  }
  function fileRow(f) {
    var cut = f.path.lastIndexOf('/') + 1;
    var nums = f.binary ? '<span class="file-n">二进制</span>'
      : f.added == null && f.deleted == null ? ''
      : '<span class="file-n' + (f.added ? '' : ' zero') + '">+' + (f.added || 0) + '</span>' +
        '<span class="file-n del' + (f.deleted ? '' : ' zero') + '">−' + (f.deleted || 0) + '</span>';
    return '<div class="file"><span class="file-path"' + (f.old_path ? ' title="原路径 ' + esc(f.old_path) + '"' : '') + '>' +
      '<span class="dir">' + esc(f.path.slice(0, cut)) + '</span>' + esc(f.path.slice(cut)) + '</span>' +
      (f.kind_label ? '<span class="file-kind">' + esc(f.kind_label) + '</span>' : '') + nums + '</div>';
  }
  function renderTask() {
    var d = ui.detail, id = ui.route.id;
    var back = '<button class="back" type="button" data-back>' + ICON.back + '<span>返回看板</span></button>';
    var sections = ['d-agents', 'd-steps', 'd-diff', 'd-scope'];
    if (!d || d.missing || !d.task || d.task.id !== id) {
      patch($('bar-task'), back + '<span class="tid">' + esc(id) + '</span>');
      document.title = id + ' · 任务看板';
      patch($('d-head'), d && d.missing
        ? '<div class="empty"><strong>' + esc(d.message || '找不到这个任务') + '</strong><a class="link" href="#" data-back>返回看板</a></div>'
        : '<div class="empty">正在读取…</div>');
      sections.forEach(function (s) { patch($(s), ''); });
      return;
    }
    var t = d.task;
    document.title = t.id + ' · ' + t.title;
    patch($('bar-task'), back + '<span class="tid">' + esc(t.id) + '</span>' + tag(t) +
      (d.attention_label ? '<button class="integ" type="button" data-back title="回看板答复">' + esc(d.attention_label) + '</button>' : ''));

    /* a merged task is no longer running, even while it is held */
    var running = (t.tone === 'running' || t.tone === 'attention') && !t.land_state && t.phase !== 'queued';
    var facts = '';
    function fact(key, text, tone, at) {
      facts += '<div class="fact"' + (tone ? ' data-tone="' + tone + '"' : '') + '><span class="fact-k">' + key + '</span><span class="fact-v">' + esc(text) + '</span>' +
        (at ? '<span class="ago" data-ago="' + esc(at) + '"></span>' : '') + '</div>';
    }
    if (t.waiting_label) fact('排队', t.waiting_label, t.tone === 'attention' ? 'attention' : '');
    if (t.land_note) fact('未落回', t.land_note, 'attention');
    if (t.stopped_label) fact('停止', t.stopped_label, t.tone === 'failed' ? 'failed' : '');
    if (t.note) fact('近况', t.note_brief || t.note, '', t.note_at);
    if (t.summary) fact('结果', t.summary, '');
    /* everyone on the task is listed right below; the head names a model only when no agent is on record */
    var solo = !t.agent_count && t.model_label
      ? '<div class="who"><span class="solo" title="' + esc(t.model_id || t.model_label) + '">' + av(t) + '<span>' + esc(t.model_label) + '</span></span></div>' : '';
    patch($('d-head'), '<div class="d-head"><div class="d-kind"><span title="' + esc(t.profile_hint) + '">' + esc(t.profile_label) + '</span>' +
      (running && t.started_at ? '<span class="dot">·</span>已运行 <span data-since="' + esc(t.started_at) + '"></span>' : '') + '</div>' +
      '<h1 class="d-title">' + esc(t.title) + '</h1>' + solo +
      (facts ? '<div class="group facts">' + facts + '</div>' : '') + '</div>');

    var agents = t.agents || [];
    patch($('d-agents'), '<h2 class="head">协作 Agent' + (agents.length ? ' <b>' + agents.length + '</b>' : '') + '</h2><div class="group">' +
      (agents.length ? agents.map(function (a) { return agentHtml(t, a); }).join('')
        : '<div class="quiet">' + (t.phase === 'queued' ? '还在排队，没有派出 Agent' : '这个任务没有登记协作 Agent') + '</div>') + '</div>');

    var steps = stepsHtml(t, true);
    patch($('d-steps'), steps ? '<h2 class="head">步骤</h2><div class="group">' + steps + '</div>' : '');

    var diff = t.diff_summary;
    if (!diff || !diff.visible) patch($('d-diff'), '');
    else {
      var side = [];
      if (diff.source === 'worktree') side.push('工作区实时');
      if (diff.source === 'commit') side.push('已合并 <code>' + esc(diff.commit) + '</code>');
      if (diff.file_count && !diff.counts_partial) side.push('+' + diff.added + ' −' + diff.deleted);
      patch($('d-diff'), '<h2 class="head">改动文件' + (diff.file_count ? ' <b>' + diff.file_count + '</b>' : '') +
        (side.length ? '<span class="head-side">' + side.join(' · ') + '</span>' : '') + '</h2><div class="group">' +
        (diff.files.length ? diff.files.map(fileRow).join('') : '<div class="quiet">' + esc(diff.empty_label) + '</div>') +
        (diff.hidden_label ? '<div class="quiet">' + esc(diff.hidden_label) + '</div>' : '') + '</div>');
    }

    var scope = '';
    if (t.write_set && t.write_set.length) {
      scope += '<div class="scope">' + block('可改范围', '<div class="chips">' +
        t.write_set.map(function (p) { return '<span class="chip">' + esc(p) + '</span>'; }).join('') + '</div>') + '</div>';
    }
    if (t.deltas && t.deltas.length) {
      scope += '<div class="scope">' + block('追加要求 <b>' + t.deltas.length + '</b> · 待并入', '<ul class="deltas">' +
        t.deltas.map(function (x) {
          return '<li><span class="delta-text">' + esc(x.text) + '</span>' + (x.added_at ? '<span class="ago" data-ago="' + esc(x.added_at) + '"></span>' : '') + '</li>';
        }).join('') + '</ul>') + '</div>';
    }
    patch($('d-scope'), scope ? '<h2 class="head">范围与追加要求</h2><div class="group">' + scope + '</div>' : '');
  }

  /* ---- render and routing ---- */
  function render() {
    var inTask = ui.route.view === 'task';
    show($('view-list'), !inTask);
    show($('view-task'), inTask);
    show($('bar-list'), !inTask);
    show($('bar-task'), inTask);
    var problem = $('problem');
    show(problem, !!ui.problem);
    if (problem.textContent !== ui.problem) problem.textContent = ui.problem;
    if (inTask) renderTask(); else renderList();
    tick();
  }
  function parseRoute() {
    var m = /^#task\/(.+)$/.exec(location.hash || '');
    if (!m) return { view: 'list' };
    var id = m[1];
    try { id = decodeURIComponent(id); } catch (e) { /* keep the raw text */ }
    return { view: 'task', id: id };
  }
  function findTask(id) {
    var d = ui.data, lists = d ? [d.active_tasks, d.queued_tasks, d.failed_tasks, d.completed_tasks] : [];
    for (var i = 0; i < lists.length; i++) {
      for (var k = 0; k < lists[i].length; k++) if (lists[i][k].id === id) return lists[i][k];
    }
    return null;
  }
  function onRoute() {
    var prev = ui.route, next = parseRoute();
    if (prev.view === next.view && prev.id === next.id) return;
    ui.route = next;
    ui.seq += 1;  /* drop any answer still on its way for the old view */
    ui.problem = '';
    if (next.view === 'task') {
      if (prev.view === 'list') { ui.inApp = true; ui.listScroll = window.scrollY; }
      if (!ui.detail || !ui.detail.task || ui.detail.task.id !== next.id) {
        var known = findTask(next.id);  /* show what the board already knows while the full record loads */
        ui.detail = known ? { task: known } : null;
      }
    }
    var view = $(next.view === 'task' ? 'view-task' : 'view-list');
    view.classList.remove('enter');
    render();
    void view.offsetWidth;
    view.classList.add('enter');
    window.scrollTo(0, next.view === 'task' ? 0 : ui.listScroll);
    schedule(0);
  }
  function goBoard() {
    if (ui.inApp && window.history.length > 1) { ui.inApp = false; window.history.back(); return; }
    window.history.replaceState(null, '', location.pathname + location.search);
    onRoute();
  }

  /* ---- polling ---- */
  function setLive(online) {
    var live = $('live');
    live.setAttribute('data-state', online ? 'live' : 'offline');
    $('live-text').textContent = online ? '实时' : '连接已断开，重连中';
    $('app').classList.toggle('stale', !online);
  }
  function typing() {
    var held = document.activeElement;
    return !!held && /^(INPUT|TEXTAREA)$/.test(held.tagName);
  }
  function schedule(ms) {
    clearTimeout(ui.timer);
    ui.timer = setTimeout(poll, ms);
  }
  function poll() {
    var started = Date.now(), route = ui.route, seq = ++ui.seq;
    var inTask = route.view === 'task';
    var headers = !inTask && ui.etag ? { 'If-None-Match': ui.etag } : {};
    var etag;
    fetch(inTask ? 'api/task/' + encodeURIComponent(route.id) : 'api/state', { cache: 'no-store', headers: headers }).then(function (res) {
      if (res.status === 304) return null;
      etag = res.headers.get('ETag');
      if (!res.ok && !(inTask && res.status === 404)) throw new Error('HTTP ' + res.status);
      return res.json();
    }).then(function (d) {
      if (seq !== ui.seq) return;
      if (!d) {
        if (ui.fails) setLive(true);
        ui.fails = 0;
        schedule(document.hidden ? 10000 : 2000);
        return;
      }
      var server = Date.parse(d.now);
      if (!isNaN(server)) ui.skew = (started + Date.now()) / 2 - server;
      ui.fails = 0;
      if (d.ui_version) {
        if (!ui.uiVersion) ui.uiVersion = d.ui_version;
        else if (d.ui_version !== ui.uiVersion && !typing()) {
          /* the board was restarted on newer code: this tab still runs the old page, so load the new one */
          location.reload();
          return;
        }
      }
      if (inTask) {
        var missing = d.error === 'not_found';
        ui.problem = d.ok || missing ? '' : (d.error || '账本暂时读不出来，稍后自动重试');
        if (missing) ui.detail = { missing: true, message: d.message };
        else if (d.ok) ui.detail = d;
      } else {
        ui.problem = d.ok ? '' : (d.error || '账本暂时读不出来，稍后自动重试');
        ui.etag = d.ok && ui.uiVersion === d.ui_version ? etag : null;
        if (d.ok || !ui.data) ui.data = d;  /* keep the last good view while the ledger is unreadable */
      }
      setLive(true);
      render();
      /* a task that is gone will not come back soon: keep asking, but slowly */
      schedule(document.hidden || (inTask && d.error === 'not_found') ? 10000 : (d.poll_interval_ms || 2000));
    }).catch(function () {
      if (seq !== ui.seq) return;
      ui.fails += 1;
      if (ui.fails >= 2) setLive(false);
      schedule(Math.min(2000 * ui.fails, 8000));
    });
  }

  function selectedText() { return String(window.getSelection ? window.getSelection() : ''); }
  document.addEventListener('mousedown', function () { ui.hadSelection = !!selectedText(); }, true);
  function toggleCard(bar) {
    ui.prefs.cards[bar.getAttribute('data-toggle-card')] = bar.getAttribute('aria-expanded') === 'true' ? 0 : 1;
    savePrefs();
    render();
  }
  function askKeyOf(node) {
    var card = node.closest('[data-ask]');
    return card ? card.getAttribute('data-ask') : null;
  }
  document.addEventListener('input', function (ev) {
    var field = ev.target;
    if (!field.hasAttribute || !field.hasAttribute('data-ask-note')) return;
    var st = ui.asks[askKeyOf(field)];
    if (!st) return;
    st.note = field.value;
    var send = field.parentNode.querySelector('[data-ask-send]');
    if (send) send.disabled = st.state === 'sending' || !st.note.trim();
  });
  document.addEventListener('keydown', function (ev) {
    var field = ev.target;
    if (ev.key !== 'Enter' || ev.isComposing || ev.keyCode === 229) return;  /* Enter that confirms an input-method candidate is not a submit */
    if (!field.hasAttribute || !field.hasAttribute('data-ask-note')) return;
    ev.preventDefault();
    var st = ui.asks[askKeyOf(field)];
    /* with options on the card the answer is a click on one of them; Enter submits only a free-text question */
    if (st && st.item && !st.item.options.length) submitAsk(askKeyOf(field), null);
  });
  document.addEventListener('click', function (ev) {
    if (!ev.target.closest) return;
    var land = ev.target.closest('[data-land-retry]');
    if (land) {
      if (!land.disabled) retryLand();
      return;
    }
    var pick = ev.target.closest('[data-ask-opt],[data-ask-send]');
    if (pick) {
      if (!pick.disabled) submitAsk(askKeyOf(pick), pick.hasAttribute('data-ask-opt') ? pick.getAttribute('data-ask-opt') : null);
      return;
    }
    var el = ev.target.closest('[data-toggle-step],[data-toggle-fold],[data-open-fold],[data-toggle-agent],[data-back],[data-toggle-card],[data-toggle-section],[data-cards-all]');
    var key;
    if (el) {
      if ((key = el.getAttribute('data-toggle-step'))) {
        ui.openSteps[key] = !ui.openSteps[key];
        render();
      } else if ((key = el.getAttribute('data-toggle-fold'))) {
        ui.prefs.folds[key] = ui.prefs.folds[key] ? 0 : 1;
        savePrefs();
        render();
      } else if ((key = el.getAttribute('data-toggle-card'))) {
        toggleCard(el);
        refocus('data-toggle-card', key);
      } else if ((key = el.getAttribute('data-toggle-section'))) {
        ui.prefs.sections[key] = sectionOpen(key) ? 0 : 1;
        savePrefs();
        render();
      } else if ((key = el.getAttribute('data-cards-all'))) {
        ((ui.data && ui.data.active_tasks) || []).forEach(function (t) { ui.prefs.cards[cardKey(t)] = key === 'open' ? 1 : 0; });
        savePrefs();
        render();
      } else if ((key = el.getAttribute('data-open-fold'))) {
        ui.page = 'tasks';
        ui.prefs.folds[key] = 1;
        savePrefs();
        render();
        var fold = document.querySelector('[data-fold="' + key + '"]');
        if (fold) fold.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      } else if ((key = el.getAttribute('data-toggle-agent'))) {
        ui.openAgents[key] = !ui.openAgents[key];
        render();
        refocus('data-toggle-agent', key);
      } else if (el.hasAttribute('data-back')) {
        ev.preventDefault();
        goBoard();
      }
      return;
    }
    if (ev.target.closest('a,button,input')) return;  /* real links, buttons and fields act by themselves */
    /* anywhere else on a running task's card folds or unfolds its steps; opening the task is the title's job */
    var body = ev.target.closest('#active .card');
    /* selecting text is not a click, and neither is the click that only drops a selection */
    if (!body || ui.hadSelection || selectedText()) return;
    var bar = body.querySelector('[data-toggle-card]');
    if (bar) toggleCard(bar);
  });
  window.addEventListener('hashchange', onRoute);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) schedule(0); });
  setInterval(tick, 1000);
  ui.route = parseRoute();
  render();
  poll();
})();
</script>
</body>
</html>
"""


# ---- HTTP server --------------------------------------------------------------------------------


def _health_result(data):
    """Normalise published metrics or the optional AutoPilot patrol daily report."""
    if not isinstance(data, dict):
        raise ValueError()
    alerts = data.get("alerts", [])
    metrics = data.get("metrics", [])
    status = data.get("status")
    if "status" not in data and "alerts" in data:
        status = "warn" if alerts else "ok"
        labels = {"enabled": "已开启", "starts": "今日启动", "pending_first": "待首次分析",
                  "skipped_no_logs": "缺少日志跳过", "recorded_evidence_errors": "证据采集异常"}
        daily = data.get("daily") or {}
        if not isinstance(daily, dict):
            raise ValueError()
        metrics = []
        for key, value in daily.items():
            if isinstance(value, list):
                metrics.append(dict(label=key, value=f"{len(value)} 条"))
            elif isinstance(value, dict):
                for sub, number in value.items():
                    if isinstance(number, (int, float, bool)) or sub in labels or sub == "说明":
                        metrics.append(dict(label=f"{key} · {labels.get(sub, sub)}", value=number))
            else:
                metrics.append(dict(label=key, value=value))
    if status not in ("ok", "warn", "error") or not isinstance(alerts, list) or not isinstance(metrics, list):
        raise ValueError()
    rows = []
    for row in metrics:
        if not isinstance(row, dict) or not row.get("label") or "value" not in row:
            raise ValueError()
        value = row["value"]
        if isinstance(value, bool):
            value = "是" if value else "否"
        rows.append(dict(label=str(row["label"]), value=value, hint=row.get("hint"), tone=row.get("tone")))
    messages = [str(a.get("message") or a.get("title") or a.get("detail") or "未说明的告警")
                if isinstance(a, dict) else str(a) for a in alerts]
    return dict(status=status, headline=data.get("headline"), metrics=rows, alerts=messages,
                updated_at=data.get("updated_at") or data.get("at") or ctl.utc_now())


def _probe_output(proc, timeout, cancelled):
    """Bound both elapsed time and captured output, including commands that spawn children."""
    deadline = time.monotonic() + timeout
    raw = bytearray()
    with selectors.DefaultSelector() as poller:
        poller.register(proc.stdout, selectors.EVENT_READ)
        while poller.get_map() or proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancelled and cancelled.is_set()):
                raise subprocess.TimeoutExpired("health", timeout)
            if not poller.select(min(remaining, 0.2)):
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                poller.unregister(proc.stdout)
                continue
            raw.extend(chunk)
            if len(raw) > 1024 * 1024:
                raise ValueError("probe output exceeds 1 MiB")
    return raw


def _sample_health(config, cancelled=None):
    """Only a trusted local CLI config can supply a command. Never return its command or stderr."""
    try:
        with subprocess.Popen(config["cmd"], shell=True, cwd=config.get("cwd"), start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                raw = _probe_output(proc, config.get("timeout", 15), cancelled)
            except Exception:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            if proc.returncode:
                raise OSError()
            result = _health_result(json.loads(raw.decode("utf-8")))
            json.dumps(result, allow_nan=False, ensure_ascii=False).encode("utf-8")
            return result
    except subprocess.TimeoutExpired:
        message = "探针超时，请检查服务或调整超时时间"
    except (ValueError, TypeError, RecursionError):
        message = "探针返回的数据格式有误，请检查输出"
    except Exception:
        message = "探针执行失败，请检查命令和工作目录"
    return dict(status="error", headline=message, metrics=[], alerts=[], updated_at=ctl.utc_now(), failed=True)


class HealthSampler:
    """One independent sampler per board. Refreshes coalesce and obsolete results are discarded."""

    def __init__(self, changed):
        self.changed = changed
        self.lock = threading.Condition()
        self.config = self.result = None
        self.due = 0.0
        self.busy = self.stopped = False
        self.cancelled = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def configure(self, config):
        with self.lock:
            if config != self.config:
                self.cancelled.set()
                self.cancelled = threading.Event()
                self.config = config
                self.result = None
                self.due = 0.0
                self.lock.notify()
            if config:
                return dict(self.result or {}, label=config.get("label") or "线上健康",
                            refreshing=self.busy or not self.due)

    def refresh(self):
        with self.lock:
            if not self.config:
                return False
            if not self.busy:
                self.due = 0.0
                self.lock.notify()
            return True

    def close(self):
        with self.lock:
            self.stopped = True
            self.cancelled.set()
            self.lock.notify()
        self.thread.join(timeout=1)

    def run(self):
        while True:
            with self.lock:
                if self.stopped:
                    return
                config = self.config
                delay = self.due - time.monotonic()
                if not config or delay > 0:
                    self.lock.wait(delay if config else None)
                    continue
                self.busy = True
                cancelled = self.cancelled
            self.changed.set()
            sample = _sample_health(config, cancelled)
            with self.lock:
                self.busy = False
                if config is self.config:
                    self.result = sample
                    self.due = time.monotonic() + max(1, config.get("interval", 60))
            self.changed.set()


class BoardServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: Tuple[str, int], common_dir: pathlib.Path, fallback_cwd: Optional[pathlib.Path]):
        super().__init__(address, BoardHandler)
        self.common_dir = common_dir
        self.fallback_cwd = fallback_cwd
        self._stat_cache: Dict[str, Any] = {}
        self._cache_lock = threading.Condition()
        self._cached = None
        self._refresh_needed = True
        self._active_until = 0.0
        self._worktree_wake = threading.Event()
        self._closed = threading.Event()
        self._changed = threading.Event()
        self._health = HealthSampler(self._changed)
        self._diffs = {}
        self._detail_lock = threading.Lock()
        self._detail_cached: Dict[str, Tuple[float, int, bytes]] = {}
        self.land_lock = threading.Lock()  # one landing at a time from this board, however fast the clicks

        for collect in (self._watch_state, self._watch_worktrees):
            threading.Thread(target=collect, daemon=True).start()

    def server_close(self):
        self._closed.set()
        self._changed.set()
        self._worktree_wake.set()
        self._health.close()
        super().server_close()

    def _note_visit(self):
        with self._cache_lock:
            now = time.monotonic()
            resume = now >= self._active_until
            self._active_until = now + VIEWER_IDLE_SECONDS
            if resume:
                self._refresh_needed = True
                self._worktree_wake.set()
                self._changed.set()

    def _stamp(self):
        try:
            st = ctl.ledger_path_for(self.common_dir).stat()
            return st.st_ino, st.st_mtime_ns
        except OSError:
            return None

    def request_health_refresh(self):
        # A just-cleared probe must not be launched from the previous dashboard snapshot.
        try:
            config = ctl.load_ledger(self.common_dir).get("health_probe")
        except ctl.OrchError:
            config = None
        self._health.configure(config)
        return self._health.refresh()

    def _watch_worktrees(self):
        delay = None
        need_reset = False
        while not self._closed.is_set():
            was_idle = delay is None
            woken = self._worktree_wake.wait(delay)
            self._worktree_wake.clear()
            if self._closed.is_set():
                return
            if time.monotonic() >= self._active_until:
                delay = None
                continue
            if was_idle or woken:
                need_reset = need_reset or was_idle
            delay = WORKTREE_SAMPLE_SECONDS
            try:
                paths = set(_workspace_paths(ctl.load_ledger(self.common_dir)["tasks"]))
                fresh = {}
                for path in paths:
                    if self._closed.is_set():
                        return
                    if time.monotonic() >= self._active_until:
                        break
                    fresh[path] = _observe_worktree(path, self._diffs.get(path), resuming=need_reset)
                if len(fresh) == len(paths):
                    need_reset = False
                    if fresh != self._diffs:
                        self._diffs = fresh
                        self._changed.set()
            except Exception:
                pass

    def _watch_state(self):
        # Git, including the legacy integration/deploy queries, stays off the HTTP thread.
        config_stamp = config = None
        while not self._closed.is_set():
            self._changed.clear()
            stamp = self._stamp()
            try:
                if stamp != config_stamp:
                    config = ctl.load_ledger(self.common_dir).get("health_probe") if stamp else None
                    config_stamp = stamp
                health = self._health.configure(config)
                # Config changes (especially --clear) still reach the independent probe while idle.
                if time.monotonic() >= self._active_until:
                    self._changed.wait(POLL_INTERVAL_MS / 1000)
                    continue
                state = build_state(self.common_dir, self.fallback_cwd, self._stat_cache,
                                    diffs=self._diffs, health=health)
                state["ui_version"] = UI_VERSION
                # Server time is transport metadata, not a change to the board.
                body = json.dumps({k: v for k, v in state.items() if k != "now"}, ensure_ascii=False).encode()
            except Exception as exc:
                state = _empty_state(self.common_dir, ctl.utc_now())
                state.pop("now")
                state.update(ok=False, initialized=True, error="账本暂时读不出来，稍后自动重试", error_detail=str(exc))
                body = json.dumps(state).encode()
            if stamp != self._stamp():
                continue
            etag = 'W/"' + hashlib.sha256(body).hexdigest() + '"'
            with self._cache_lock:
                self._cached = (stamp, etag, body)
                self._refresh_needed = False
                self._cache_lock.notify_all()
            self._changed.wait(POLL_INTERVAL_MS / 1000)

    def snapshot(self):
        self._note_visit()
        with self._cache_lock:
            def current():
                return not self._refresh_needed and self._cached and self._cached[0] == self._stamp()
            if not current():
                self._changed.set()
                # Slow refresh: keep serving the previous body with its original ETag.
                self._cache_lock.wait_for(current, timeout=0.5)
            return self._cached[1:] if self._cached else None

    def task_bytes(self, task_id: str) -> Tuple[int, bytes]:
        """(HTTP status, body) for one task; its own lock so slow git never stalls the board."""
        self._note_visit()
        with self._detail_lock:
            hit = self._detail_cached.get(task_id)
            if hit and time.monotonic() - hit[0] < STATE_CACHE_SECONDS:
                return hit[1], hit[2]
            try:
                detail = build_task_detail(self.common_dir, task_id, self.fallback_cwd, self._stat_cache)
            except Exception as exc:  # keep the board up; the page shows a gentle notice and retries
                detail = {
                    "ok": False,
                    "now": ctl.utc_now(),
                    "poll_interval_ms": POLL_INTERVAL_MS,
                    "error": "账本暂时读不出来，稍后自动重试",
                    "error_detail": str(exc),
                }
            detail["ui_version"] = UI_VERSION
            status = 404 if detail.get("error") == "not_found" else 200
            body = json.dumps(detail, ensure_ascii=False).encode("utf-8")
            if len(self._detail_cached) > 32:
                self._detail_cached.clear()
            self._detail_cached[task_id] = (time.monotonic(), status, body)
            return status, body

    def forget_cached(self) -> None:
        """Refresh after a write, retaining the last snapshot only as a timeout fallback."""
        with self._cache_lock:
            self._refresh_needed = True
            self._changed.set()
        with self._detail_lock:
            self._detail_cached.clear()


class BoardHandler(http.server.BaseHTTPRequestHandler):
    server_version = "pm-board"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - quiet by design
        return

    def _send(self, status: int, content_type: str, body: bytes, head_only: bool = False, etag=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if etag:
            self.send_header("ETag", etag)
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _route(self, head_only: bool) -> None:
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"), head_only)
            elif path == "/api/health":
                body = {"ok": True, "pid": os.getpid(), "common_dir": str(self.server.common_dir)}  # type: ignore[attr-defined]
                self._send(200, "application/json; charset=utf-8", json.dumps(body).encode("utf-8"), head_only)
            elif path == "/api/state":
                snapshot = self.server.snapshot()
                if snapshot is None:
                    self._send(503, "application/json", b'{"ok":false}', head_only)
                    return
                etag, body = snapshot
                if self.headers.get("If-None-Match") == etag:
                    self._send(304, "application/json", b"", True, etag)
                else:
                    body = body[:-1] + b', "now": "' + ctl.utc_now().encode() + b'"}'
                    self._send(200, "application/json; charset=utf-8", body, head_only, etag)
            elif path.startswith("/api/task/") and len(path) > len("/api/task/"):
                task_id = urllib.parse.unquote(path[len("/api/task/") :])
                status, body = self.server.task_bytes(task_id)  # type: ignore[attr-defined]
                self._send(status, "application/json; charset=utf-8", body, head_only)
            else:
                self._send(404, "application/json; charset=utf-8", b'{"ok": false, "error": "not found"}', head_only)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, payload: Dict[str, Any]) -> None:
        self._send(status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _from_this_page(self) -> bool:
        """Whether a browser sent this from the board's own page: a write must not be triggerable by another site.

        The address the browser used (Host) has to be loopback, and Origin / Referer (at least one,
        and every one that is present) have to name that same address and port. A page on another
        site, or on another local port, fails here; so does a rebound DNS name. The marker header
        on top forces a CORS preflight for any cross-origin script, which this server never grants.
        """
        if self.headers.get(REQUEST_MARK_HEADER) != "1":
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site")  # set by the browser itself; a script cannot forge it
        if fetch_site is not None and fetch_site.strip().lower() != "same-origin":
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        if host not in {f"{name}:{port}" for name in LOOPBACK_HOSTS}:
            return False
        claims = [raw.strip() for raw in (self.headers.get("Origin"), self.headers.get("Referer")) if raw and raw.strip()]
        if not claims:
            return False
        for raw in claims:
            parts = urllib.parse.urlsplit(raw)
            if parts.scheme != "http" or parts.netloc.lower() != host:
                return False
        return True

    def _answer(self, item_id: str) -> Tuple[int, Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return 411, {"ok": False, "error": "length_required", "message": "没提交上，请再点一次"}
        if length < 0 or length > MAX_ANSWER_BODY_BYTES:
            return 413, {"ok": False, "error": "too_large", "message": "补充说明太长了，请缩短后再提交"}
        raw = self.rfile.read(length)  # read before judging, so the reply is not cut short by unread input
        if not self._from_this_page():
            return 403, {"ok": False, "error": "forbidden", "message": "这次提交不是从看板页面发出的，已拒绝"}
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return 415, {"ok": False, "error": "unsupported_media_type", "message": "没提交上，请再点一次"}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            data = None
        chosen = data.get("chosen") if isinstance(data, dict) else None
        note = data.get("note") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(chosen, (str, type(None))) or not isinstance(note, (str, type(None))):
            return 400, {"ok": False, "error": "bad_request", "message": "没提交上，请再点一次"}
        try:
            item = ctl.answer_attention(self.server.common_dir, item_id, chosen, note)  # type: ignore[attr-defined]
        except ctl.AttentionError as exc:
            status, message = ANSWER_ERRORS.get(exc.code, (400, "没提交上，请再点一次"))
            return status, {"ok": False, "error": exc.code, "message": message, "item": exc.details.get("item")}
        except ctl.OrchError as exc:
            return 500, {"ok": False, "error": "ledger", "message": "账本暂时写不进去，请再点一次", "error_detail": str(exc)}
        self.server.forget_cached()  # type: ignore[attr-defined]
        return 200, {"ok": True, "item": item, "receipt": _receipt(item)}

    def _handoff_retry(self) -> Tuple[int, Dict[str, Any]]:
        """Lay what is merged onto the home worktree, exactly as `handoff --mode working-tree` would."""
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > MAX_ANSWER_BODY_BYTES:
            return 413, {"ok": False, "error": "too_large", "message": "没提交上，请再点一次"}
        self.rfile.read(length)  # read before judging, so the reply is not cut short by unread input
        if not self._from_this_page():
            return 403, {"ok": False, "error": "forbidden", "message": "这次请求不是从看板页面发出的，已拒绝"}
        server = self.server
        try:
            ledger = ctl.load_ledger(server.common_dir)  # type: ignore[attr-defined]
            home = next(
                (c for c in (ledger.get("home_worktree"), server.fallback_cwd) if c and pathlib.Path(c).is_dir()),  # type: ignore[attr-defined]
                None,
            )
            if home is None:
                raise ctl.OrchError("home worktree not found")
            args = argparse.Namespace(repo=str(home), mode="working-tree", output=None, force=False)
            with server.land_lock:  # type: ignore[attr-defined]
                landing = ctl.cmd_handoff(args)
        except ctl.OrchError as exc:
            return 500, {"ok": False, "error": "handoff", "message": "这次没落回去，稍后再试或交给主控", "error_detail": str(exc)}
        finally:
            server.forget_cached()  # type: ignore[attr-defined]
        files = landing.get("files") or []
        if landing.get("applied") or landing.get("noop"):
            message = f"已落回主目录：{len(files)} 个文件" if files else "已落回主目录"
        elif landing.get("already_handed_off"):
            message = "已经都在主目录里了"
        else:
            label, next_step = LAND_REASONS.get(str(landing.get("reason")), LAND_REASONS[ctl.LAND_ERROR])
            brief = _files_brief([str(f) for f in landing.get("blocked_files") or []])
            message = f"还落不回去：{label}" + (f"（{brief}）" if brief else "") + f"，{next_step}"
        return 200, {
            "ok": True,
            "applied": bool(landing.get("applied")),
            "settled": bool(landing.get("applied") or landing.get("noop") or landing.get("already_handed_off")),
            "reason": landing.get("reason"),
            "blocked_files": landing.get("blocked_files") or [],
            "files": files,
            "message": message,
        }

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        match = ANSWER_PATH.match(path)
        try:
            if path == "/api/health/refresh":
                if not self._from_this_page():
                    self._json(403, {"ok": False, "error": "forbidden"})
                elif not self.server.request_health_refresh():
                    self._json(404, {"ok": False, "error": "未配置健康探针"})
                else:
                    self._json(202, {"ok": True})
                return
            if path == HANDOFF_RETRY_PATH:
                status, payload = self._handoff_retry()
                self._json(status, payload)
                return
            if not match:
                self._json(404, {"ok": False, "error": "not found"})
                return
            status, payload = self._answer(urllib.parse.unquote(match.group(1)))
            self._json(status, payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        self._route(False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._route(True)


def _check_host(host: str) -> str:
    if host not in LOOPBACK_HOSTS:
        raise ctl.OrchError(
            f"refusing to listen on {host}",
            hint="The board is local-only; use --host 127.0.0.1.",
        )
    return "127.0.0.1"


def make_server(common_dir: pathlib.Path, cwd: Optional[pathlib.Path], host: str = "127.0.0.1", port: int = 0) -> BoardServer:
    try:
        return BoardServer((_check_host(host), port), common_dir, cwd)
    except OSError as exc:
        raise ctl.OrchError(f"cannot listen on 127.0.0.1:{port}: {exc}", hint="Pass --port 0 to pick a free port.") from exc


def _url_for(port: int) -> str:
    return f"http://127.0.0.1:{port}/"


# ---- background instance bookkeeping ------------------------------------------------------------


def _read_info(common_dir: pathlib.Path) -> Optional[Dict[str, Any]]:
    path = ctl.ui_state_path_for(common_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("pid"), int) or not isinstance(data.get("port"), int):
        return None
    return data


def _write_info(common_dir: pathlib.Path, info: Dict[str, Any]) -> None:
    path = ctl.ui_state_path_for(common_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".ui.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _remove_info(common_dir: pathlib.Path, pid: Optional[int] = None) -> None:
    info = _read_info(common_dir)
    if pid is not None and info is not None and info.get("pid") != pid:
        return
    with contextlib.suppress(OSError):
        ctl.ui_state_path_for(common_dir).unlink()


def _pid_alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)  # reap it if it happens to be our own finished child
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _health(port: int, timeout: float = 1.0) -> Optional[Dict[str, Any]]:
    """Ask a board for its identity, bypassing any http_proxy set in the session."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as res:
            data = json.loads(res.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return data if isinstance(data, dict) and data.get("ok") else None


def _is_our_board(info: Dict[str, Any]) -> bool:
    health = _health(info["port"])
    return bool(health) and health.get("pid") == info["pid"]


def _looks_like_board(pid: int) -> bool:
    proc = subprocess.run(["ps", "-p", str(pid), "-o", "command="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    return "pm_ui.py" in proc.stdout.decode("utf-8", errors="replace")


@contextlib.contextmanager
def _ui_lock(common_dir: pathlib.Path):
    sdir = ctl.state_dir_for(common_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    with open(sdir / "ui.lock", "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _running_payload(info: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    payload = {
        "running": True,
        "url": info.get("url") or _url_for(info["port"]),
        "port": info["port"],
        "pid": info["pid"],
        "started_at": info.get("started_at"),
        "repo": info.get("repo"),
    }
    payload.update(extra)
    return payload


def board_status(common_dir: pathlib.Path) -> Dict[str, Any]:
    info = _read_info(common_dir)
    if info and _pid_alive(info["pid"]) and _is_our_board(info):
        return _running_payload(info)
    return {"running": False}


def stop_board(common_dir: pathlib.Path) -> Dict[str, Any]:
    with _ui_lock(common_dir):
        info = _read_info(common_dir)
        if info is None:
            _remove_info(common_dir)
            return {"running": False, "stopped": False}
        pid = info["pid"]
        stopped = False
        if _pid_alive(pid) and (_is_our_board(info) or _looks_like_board(pid)):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 5.0
            while _pid_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            if _pid_alive(pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            stopped = True
        _remove_info(common_dir)
        return {"running": False, "stopped": stopped, "pid": pid}


def start_board_daemon(common_dir: pathlib.Path, cwd: pathlib.Path, host: str, port: int) -> Dict[str, Any]:
    _check_host(host)
    with _ui_lock(common_dir):
        info = _read_info(common_dir)
        if info and _pid_alive(info["pid"]) and _is_our_board(info):
            return _running_payload(info, reused=True)
        _remove_info(common_dir)
        log_path = ctl.state_dir_for(common_dir) / "ui.log"
        with open(log_path, "wb") as log:
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(pathlib.Path(__file__).resolve()),
                    "--common-dir",
                    str(common_dir),
                    "--cwd",
                    str(cwd),
                    "--port",
                    str(port),
                    "--state-file",
                ],
                cwd=str(common_dir),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                close_fds=True,
            )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if child.poll() is not None:
                break
            info = _read_info(common_dir)
            if info and info["pid"] == child.pid and _is_our_board(info):
                return _running_payload(info, reused=False)
            time.sleep(0.05)
        if child.poll() is None:
            child.kill()
        tail = ""
        with contextlib.suppress(OSError):
            tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-400:]
        raise ctl.OrchError(
            "live board failed to start",
            hint=f"See {log_path}" + (f": {tail}" if tail else ""),
        )


def run_board(
    common_dir: pathlib.Path,
    cwd: Optional[pathlib.Path],
    host: str,
    port: int,
    *,
    record: bool,
    announce: bool,
) -> None:
    """Serve until SIGTERM/SIGINT (or, when recorded in ui.json, until that record is gone)."""
    server = make_server(common_dir, cwd, host, port)
    actual_port = server.server_address[1]
    pid = os.getpid()
    info = {
        "pid": pid,
        "port": actual_port,
        "url": _url_for(actual_port),
        "started_at": ctl.utc_now(),
        "repo": str(cwd) if cwd else str(common_dir),
    }

    def shut_down(*_: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)

    if record:
        _write_info(common_dir, info)

        def watchdog() -> None:
            misses = 0
            while True:
                time.sleep(WATCHDOG_SECONDS)
                current = _read_info(common_dir)
                misses = 0 if (current and current.get("pid") == pid) else misses + 1
                if misses >= 2:
                    shut_down()
                    return

        threading.Thread(target=watchdog, daemon=True).start()
    if announce:
        sys.stdout.write(json.dumps({"ok": True, "serving": True, **info}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        if record:
            _remove_info(common_dir, pid)


def serve_command(args: argparse.Namespace, *, common_dir: pathlib.Path, cwd: pathlib.Path) -> Optional[Dict[str, Any]]:
    """Entry point for `pm_ctl.py serve`."""
    if args.stop:
        return stop_board(common_dir)
    if args.status:
        return board_status(common_dir)
    if args.daemon:
        return start_board_daemon(common_dir, cwd, args.host, args.port)
    _check_host(args.host)
    run_board(common_dir, cwd, args.host, args.port, record=False, announce=True)
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="project-manager live board server (use `pm_ctl.py serve` instead).")
    parser.add_argument("--common-dir", required=True)
    parser.add_argument("--cwd")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--state-file", action="store_true", help="Record this instance in <common-dir>/pm/ui.json.")
    args = parser.parse_args(argv)
    try:
        run_board(
            pathlib.Path(args.common_dir).resolve(),
            pathlib.Path(args.cwd).resolve() if args.cwd else None,
            args.host,
            args.port,
            record=args.state_file,
            announce=not args.state_file,
        )
    except ctl.OrchError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

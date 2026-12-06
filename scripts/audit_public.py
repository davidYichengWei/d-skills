#!/usr/bin/env python3
"""Public-release sanitization audit for d-skills.

Fails with exit code 1 if any internal company domains, proprietary project names,
internal IPs, or personal hardcoded local paths/credentials remain in the repo.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache"}
SKIP_EXTS = {".woff2", ".woff", ".ttf", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf"}
SKIP_FILES = {
    "scripts/audit_public.py",
    "tests/test_audit.py",
}

FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("internal_domain", re.compile(r"\b(?:woa\.com|git\.woa|oa\.com|km\.woa|tapd\.woa|devops\.woa|dbtest\.woa|ai4x\.woa)\b", re.I)),
    ("internal_email", re.compile(r"@tencent\.com\b", re.I)),
    ("internal_tools", re.compile(r"(?:工蜂|企微|企业微信|智研|蓝盾|云巢|tapd|iwiki|codebuddy|devcloud|mergeplane|submit-mr|tdsql-cr|tdsql-kb|tdsql-feedback|tapd-status-transition|cross-model-collaboration|verify-tdsql|sqlengine-formal-verification)", re.I)),
    ("internal_products", re.compile(r"(?:\btdsql\b|\btdstore\b|\bsqlengine\b|\bdbtest\b|\btxsql\b|\bpolaris\b|北极星|\bshark\b|td_lazy_compaction|TDLazy|ThomasWrite|m0_stuck|宽表)", re.I)),
    ("internal_project_header", re.compile(r"^project:\s*(?:tdsql-harness|SQLEngine)\s*$", re.I)),
    ("internal_ip", re.compile(r"\b(?:21\.91\.|21\.6\.|9\.135\.|9\.30\.)\d+")),
    ("personal_path_or_id", re.compile(r"(?:/Users/yichengwei|/data1/davidycwei|davidycwei|~/tools/agent-skills|\btb3922\d*|用户7040\d*|旧研究号|已暂停（2026-11-26）)")),
]


def audit_repo(repo_root: Path) -> list[tuple[str, int, str, str]]:
    violations: list[tuple[str, int, str, str]] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for fn in sorted(files):
            fp = Path(root) / fn
            if fp.suffix.lower() in SKIP_EXTS:
                continue
            rel = fp.relative_to(repo_root).as_posix()
            if rel in SKIP_FILES:
                continue
            try:
                lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for idx, line in enumerate(lines, 1):
                for label, pat in FORBIDDEN_PATTERNS:
                    if pat.search(line):
                        violations.append((rel, idx, label, line.strip()[:140]))
    return violations


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    violations = audit_repo(repo_root)
    if violations:
        print(f"AUDIT FAILED: {len(violations)} violation(s) found:", file=sys.stderr)
        for rel, idx, label, preview in violations:
            print(f"  [{label}] {rel}:{idx} -> {preview}", file=sys.stderr)
        return 1
    print("AUDIT PASSED: 0 internal/personal leaks found across repository.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Zero-dependency terminal UI primitives for d-skills installer.

Design guardrails:
- Neutral palette + single cyan accent; status colors only for warnings/errors.
- Auto-disables ANSI escapes when non-TTY, NO_COLOR is set, or TERM=dumb.
- Display-width-aware CJK padding, truncation, and wrapping (safe for 80-col terminals).
- Arrow-key + Spacebar TUI on POSIX TTYs with automatic numbered-input fallback.
"""

from __future__ import annotations

import os
import select
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from typing import Sequence

try:
    import termios
    import tty
except ImportError:  # Windows
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]


@dataclass(frozen=True)
class Choice:
    value: str
    label: str
    meta: str = ""
    checked: bool = False


class Theme:
    """Minimal color palette that stays legible with color disabled."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled or not text:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def accent(self, text: str) -> str:
        return self._wrap("36", text)

    def accent_bold(self, text: str) -> str:
        return self._wrap("1;36", text)

    def warn(self, text: str) -> str:
        return self._wrap("33", text)

    def err(self, text: str) -> str:
        return self._wrap("31", text)


def supports_color(stream=None) -> bool:
    out = stream or sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    try:
        return bool(out.isatty())
    except Exception:
        return False


def supports_raw_tty() -> bool:
    if termios is None or tty is None:
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    if os.environ.get("D_SKILLS_LINE_MODE") == "1":
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def terminal_size() -> tuple[int, int]:
    size = shutil.get_terminal_size(fallback=(80, 24))
    cols = max(40, size.columns)
    rows = max(16, size.lines)
    return cols, rows


def char_width(ch: str) -> int:
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def pad_right(text: str, width: int) -> str:
    w = display_width(text)
    if w >= width:
        return text
    return text + (" " * (width - w))


def truncate_width(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    out: list[str] = []
    used = 0
    limit = max_width - 1
    for ch in text:
        cw = char_width(ch)
        if used + cw > limit:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def wrap_cjk(
    text: str,
    max_width: int,
    initial_indent: str = "",
    subsequent_indent: str = "",
) -> list[str]:
    """Wrap mixed CJK/ASCII text cleanly to display columns with hanging indentation."""
    if max_width <= 4:
        return [initial_indent + text]
    lines: list[str] = []
    init_w = display_width(initial_indent)
    sub_w = display_width(subsequent_indent)
    cur = initial_indent
    cur_w = init_w
    at_line_start = True
    limit = max(max_width, init_w + 8)

    # Tokenize into ASCII word runs vs individual CJK / space chars
    tokens: list[str] = []
    buf = ""
    for ch in text:
        if ch.isascii() and not ch.isspace():
            buf += ch
        else:
            if buf:
                tokens.append(buf)
                buf = ""
            tokens.append(ch)
    if buf:
        tokens.append(buf)

    for tok in tokens:
        tw = display_width(tok)
        if at_line_start and tok == " ":
            continue
        if cur_w + tw <= limit:
            cur += tok
            cur_w += tw
            at_line_start = False
            continue
        if not at_line_start:
            lines.append(cur.rstrip())
            cur = subsequent_indent
            cur_w = sub_w
            at_line_start = True
            limit = max(max_width, sub_w + 8)
            if tok == " ":
                continue
        if cur_w + tw > limit:
            for ch in tok:
                cw = char_width(ch)
                if cur_w + cw > limit and not at_line_start:
                    lines.append(cur.rstrip())
                    cur = subsequent_indent
                    cur_w = sub_w
                    at_line_start = True
                    limit = max(max_width, sub_w + 8)
                cur += ch
                cur_w += cw
                at_line_start = False
        else:
            cur += tok
            cur_w += tw
            at_line_start = False

    if not at_line_start or not lines:
        lines.append(cur.rstrip())
    return lines


def _read_key(fd: int) -> str:
    ch = os.read(fd, 1)
    if not ch:
        return "EOF"
    if ch == b"\x03":
        raise KeyboardInterrupt
    if ch in (b"\r", b"\n"):
        return "ENTER"
    if ch == b" ":
        return "SPACE"
    if ch in (b"a", b"A"):
        return "TOGGLE_ALL"
    if ch in (b"k", b"K"):
        return "UP"
    if ch in (b"j", b"J"):
        return "DOWN"
    if ch in (b"q", b"Q"):
        return "ESC"
    if ch == b"\x1b":
        # Check for escape sequence (arrow keys: ESC [ A/B or ESC O A/B)
        rlist, _, _ = select.select([fd], [], [], 0.05)
        if not rlist:
            return "ESC"
        nxt = os.read(fd, 1)
        if nxt in (b"[", b"O"):
            rlist2, _, _ = select.select([fd], [], [], 0.05)
            if rlist2:
                code = os.read(fd, 1)
                if code == b"A":
                    return "UP"
                if code == b"B":
                    return "DOWN"
        return "OTHER"
    return "OTHER"


def _render_menu_block(lines: Sequence[str], prev_count: int) -> int:
    out = sys.stdout
    if prev_count > 0:
        out.write(f"\033[{prev_count}A")
    for line in lines:
        out.write(f"\r\033[2K{line}\r\n")
    # If new render has fewer lines than previous, clear trailing leftovers
    if prev_count > len(lines):
        extra = prev_count - len(lines)
        for _ in range(extra):
            out.write("\r\033[2K\r\n")
        out.write(f"\033[{extra}A")
    out.flush()
    return len(lines)


def _format_option_row(
    theme: Theme,
    cursor_here: bool,
    marker: str,
    label: str,
    meta: str,
    label_col_w: int,
    max_cols: int,
    selected: bool,
) -> str:
    prefix_plain = f"  {'>' if cursor_here else ' '} {marker} "
    prefix_w = display_width(prefix_plain)
    avail = max(12, max_cols - prefix_w - 1)

    if meta:
        padded_label = pad_right(truncate_width(label, min(label_col_w, avail)), min(label_col_w, avail))
        rem = avail - display_width(padded_label) - 2
        if rem >= 6:
            meta_fit = truncate_width(meta, rem)
            body_plain_label = padded_label
            body_meta = "  " + meta_fit
        else:
            body_plain_label = truncate_width(label, avail)
            body_meta = ""
    else:
        body_plain_label = truncate_width(label, avail)
        body_meta = ""

    arrow = theme.accent_bold(">") if cursor_here else " "
    styled_marker = theme.accent_bold(marker) if (cursor_here or selected) else theme.dim(marker)
    styled_label = theme.accent_bold(body_plain_label) if cursor_here else (
        theme.bold(body_plain_label) if selected else body_plain_label
    )
    styled_meta = theme.dim(body_meta) if body_meta else ""
    return f"  {arrow} {styled_marker} {styled_label}{styled_meta}"


def _window_slice(total: int, cursor: int, max_visible: int) -> tuple[int, int]:
    if total <= max_visible:
        return 0, total
    half = max_visible // 2
    start = max(0, cursor - half)
    end = start + max_visible
    if end > total:
        end = total
        start = max(0, end - max_visible)
    return start, end


def select_one(
    title: str,
    choices: Sequence[Choice],
    default_index: int = 0,
    theme: Theme | None = None,
) -> str:
    if not choices:
        raise ValueError("select_one requires at least one choice")
    th = theme or Theme(supports_color())
    idx = max(0, min(default_index, len(choices) - 1))

    if not supports_raw_tty():
        return _select_one_line(title, choices, idx, th)

    cols, rows = terminal_size()
    max_visible = min(len(choices), max(6, rows - 8))
    label_col_w = min(28, max(display_width(c.label) for c in choices))
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    prev_lines = 0

    try:
        tty.setraw(fd)
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        while True:
            start, end = _window_slice(len(choices), idx, max_visible)
            lines = [
                th.bold(truncate_width(title, cols - 1)),
                th.dim(truncate_width("  操作：↑/↓ 移动  回车 确认  Ctrl+C 取消", cols - 1)),
            ]
            if start > 0:
                lines.append(th.dim(f"    ↑ 还有 {start} 项"))
            for i in range(start, end):
                c = choices[i]
                marker = "●" if i == idx else "○"
                lines.append(
                    _format_option_row(
                        th,
                        cursor_here=(i == idx),
                        marker=marker,
                        label=c.label,
                        meta=c.meta,
                        label_col_w=label_col_w,
                        max_cols=cols,
                        selected=(i == idx),
                    )
                )
            if end < len(choices):
                lines.append(th.dim(f"    ↓ 还有 {len(choices) - end} 项"))
            prev_lines = _render_menu_block(lines, prev_lines)

            key = _read_key(fd)
            if key == "UP":
                idx = (idx - 1) % len(choices)
            elif key == "DOWN":
                idx = (idx + 1) % len(choices)
            elif key == "ENTER":
                chosen = choices[idx]
                meta_part = ""
                if chosen.meta:
                    rem = max(0, cols - 7 - display_width(chosen.label))
                    if rem >= 6:
                        meta_part = f"  {th.dim(truncate_width(chosen.meta, rem))}"
                summary = [
                    th.bold(truncate_width(title, cols - 1)),
                    f"  {th.accent('●')} {truncate_width(chosen.label, cols - 6)}{meta_part}",
                ]
                _render_menu_block(summary, prev_lines)
                return chosen.value
            elif key in ("ESC", "EOF"):
                raise KeyboardInterrupt
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def _select_one_line(title: str, choices: Sequence[Choice], default_index: int, theme: Theme) -> str:
    cols, _ = terminal_size()
    print(theme.bold(title))
    label_col_w = min(26, max(display_width(c.label) for c in choices))
    for i, c in enumerate(choices, 1):
        mark = "●" if (i - 1) == default_index else "○"
        lbl = pad_right(c.label, label_col_w) if c.meta else c.label
        row = f"  {i}. {mark} {lbl}" + (f"  {c.meta}" if c.meta else "")
        print(truncate_width(row, cols - 1))
    while True:
        try:
            raw = input(f"请选择编号 [1-{len(choices)}，直接回车默认 {default_index + 1}]: ").strip()
        except EOFError as exc:
            raise KeyboardInterrupt from exc
        if not raw:
            return choices[default_index].value
        if raw.isdigit() and 1 <= int(raw) <= len(choices):
            return choices[int(raw) - 1].value
        print(theme.warn(f"请输入 1 到 {len(choices)} 之间的数字。"))


def select_many(
    title: str,
    choices: Sequence[Choice],
    min_selected: int = 1,
    theme: Theme | None = None,
) -> list[str]:
    if not choices:
        return []
    th = theme or Theme(supports_color())
    selected = [bool(c.checked) for c in choices]

    if not supports_raw_tty():
        return _select_many_line(title, choices, selected, min_selected, th)

    cols, rows = terminal_size()
    max_visible = min(len(choices), max(8, rows - 9))
    label_col_w = min(26, max(display_width(c.label) for c in choices))
    idx = 0
    notice = ""
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    prev_lines = 0

    try:
        tty.setraw(fd)
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        while True:
            start, end = _window_slice(len(choices), idx, max_visible)
            checked_count = sum(1 for s in selected if s)
            header = f"{title}（已选 {checked_count}/{len(choices)}）"
            lines = [
                th.bold(truncate_width(header, cols - 1)),
                th.dim(truncate_width("  操作：↑/↓ 移动  空格 切换  a 全选/清空  回车 确认  Ctrl+C 取消", cols - 1)),
            ]
            if start > 0:
                lines.append(th.dim(f"    ↑ 还有 {start} 项"))
            for i in range(start, end):
                c = choices[i]
                marker = "[x]" if selected[i] else "[ ]"
                lines.append(
                    _format_option_row(
                        th,
                        cursor_here=(i == idx),
                        marker=marker,
                        label=c.label,
                        meta=c.meta,
                        label_col_w=label_col_w,
                        max_cols=cols,
                        selected=selected[i],
                    )
                )
            if end < len(choices):
                lines.append(th.dim(f"    ↓ 还有 {len(choices) - end} 项"))
            if notice:
                lines.append(th.warn(f"  {notice}"))
            prev_lines = _render_menu_block(lines, prev_lines)

            key = _read_key(fd)
            notice = ""
            if key == "UP":
                idx = (idx - 1) % len(choices)
            elif key == "DOWN":
                idx = (idx + 1) % len(choices)
            elif key == "SPACE":
                selected[idx] = not selected[idx]
            elif key == "TOGGLE_ALL":
                target = not all(selected)
                selected = [target] * len(choices)
            elif key == "ENTER":
                picked = [choices[i].value for i, ok in enumerate(selected) if ok]
                if len(picked) < min_selected:
                    notice = f"请至少选择 {min_selected} 项"
                    continue
                picked_labels = [choices[i].label for i, ok in enumerate(selected) if ok]
                preview = ", ".join(picked_labels[:6])
                if len(picked_labels) > 6:
                    preview += f" 等 {len(picked_labels)} 项"
                summary = [
                    th.bold(truncate_width(header, cols - 1)),
                    f"  {th.accent('✓')} {truncate_width(preview, cols - 6)}",
                ]
                _render_menu_block(summary, prev_lines)
                return picked
            elif key in ("ESC", "EOF"):
                raise KeyboardInterrupt
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def _select_many_line(
    title: str,
    choices: Sequence[Choice],
    selected: list[bool],
    min_selected: int,
    theme: Theme,
) -> list[str]:
    cols, _ = terminal_size()
    label_col_w = min(24, max(display_width(c.label) for c in choices))
    while True:
        checked_count = sum(1 for s in selected if s)
        print(theme.bold(f"{title}（已选 {checked_count}/{len(choices)}）"))
        for i, c in enumerate(choices, 1):
            mark = "[x]" if selected[i - 1] else "[ ]"
            lbl = pad_right(c.label, label_col_w) if c.meta else c.label
            row = f"  {i:>2}. {mark} {lbl}" + (f"  {c.meta}" if c.meta else "")
            print(truncate_width(row, cols - 1))
        try:
            raw = input("输入编号切换（如 1,3），all 全选，none 清空，直接回车确认: ").strip().lower()
        except EOFError as exc:
            raise KeyboardInterrupt from exc
        if not raw:
            picked = [choices[i].value for i, ok in enumerate(selected) if ok]
            if len(picked) < min_selected:
                print(theme.warn(f"请至少选择 {min_selected} 项。"))
                continue
            return picked
        if raw == "all":
            selected = [True] * len(choices)
            continue
        if raw == "none":
            selected = [False] * len(choices)
            continue
        bad = False
        for part in raw.replace("，", ",").replace(" ", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if part.isdigit() and 1 <= int(part) <= len(choices):
                pos = int(part) - 1
                selected[pos] = not selected[pos]
            else:
                bad = True
        if bad:
            print(theme.warn(f"无法识别的输入，请输入 1-{len(choices)} 之间的编号、all、none 或回车确认。"))


def confirm(prompt: str, default: bool = True, theme: Theme | None = None) -> bool:
    th = theme or Theme(supports_color())
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        try:
            raw = input(f"{prompt} {th.dim(suffix)}: ").strip().lower()
        except EOFError as exc:
            raise KeyboardInterrupt from exc
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print(th.warn("请输入 y 或 n（直接回车使用默认值）。"))

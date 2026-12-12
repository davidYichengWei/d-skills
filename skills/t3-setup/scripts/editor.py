#!/usr/bin/env python3
"""Interactive editor for the T3 collaboration skill's shared model tiers."""
import argparse
import copy
import curses
import datetime
import difflib
import fcntl
import hashlib
from itertools import zip_longest
import json
import locale
import os
from pathlib import Path
import sys
import tempfile
import unicodedata

from resolve import CONFIG, TIERS, resolve

EFFORTS = ("reasoningEffort", "effort", "thought_level")
ROLES = {"implement.code": "代码", "implement.prompt": "提示词", "implement.ui": "UI",
         "council": "会诊", "verify": "复核", "patrol.mechanical": "机械巡检",
         "patrol.judgment": "判断巡检", "patrol.deep": "深度巡检"}
NAMES = {"codex": "Codex", "claude": "Claude", "gemini": "Gemini"}
ENTER = (10, 13, curses.KEY_ENTER)
MULTI = ("council", "verify")


def catalog(providers):
    """Keep only model metadata needed by the picker, never thread details."""
    result = {}
    for provider in providers:
        if provider.get("canRunChildTask") is not True:
            continue
        models = {}
        for model in provider["models"]:
            effort = next((o for o in model.get("options", []) if o["id"] in EFFORTS), None)
            if not effort or not effort.get("values"):
                continue
            models[model["id"]] = dict(label=model.get("label") or model["id"],
                                       key=effort["id"], values=effort["values"])
        if models:
            result[provider["providerInstanceId"]] = models
    if not result:
        raise ValueError("清单缺少可派发的模型与 effort，保留现有缓存")
    return dict(date=datetime.date.today().isoformat(), providers=result)


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def encode(data):
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()


def setting(entry):
    opts = entry.get("options", {})
    return entry.get("model", ""), next((opts[k] for k in EFFORTS if k in opts), "")


class Editor:
    def __init__(self, path=CONFIG):
        self.path = path
        self.original = path.read_bytes()
        self.base = hashlib.sha256(self.original).hexdigest()[:16]
        self.config = json.loads(self.original)
        self.data = copy.deepcopy(self.config)
        self.cache = json.loads(path.with_name("catalog.json").read_bytes())
        self.rows = {}
        models = self.config["models"]
        for alias in [a for a in NAMES if a in models] + sorted(set(models) - set(NAMES)):
            for tier in TIERS:
                key = alias + "." + tier
                self.rows[key] = dict(name=NAMES.get(alias, alias), tier=tier, roles=[],
                                      provider=models[alias]["provider"],
                                      current=setting(models[alias].get(tier, {})))
        workflow = resolve(self.config)
        self.flows = {}
        for role, name in ROLES.items():
            selected = []
            for entry in workflow.get(role, []):
                if entry["alias"]:
                    selected.append(entry["alias"] + "." + entry["tier"])
                else:
                    selected.append("自定义 · " + describe(setting(entry["target"])))
            self.flows[role] = dict(name=name, multi=role in MULTI, original=selected, selected=selected[:])

        for role in dict.fromkeys([*ROLES, *workflow]):
            for target in workflow.get(role, []):
                if target["alias"]:
                    self.rows[target["alias"] + "." + target["tier"]]["roles"].append(ROLES.get(role, role))

    def options(self, key):
        return self.cache["providers"].get(self.rows[key]["provider"], {})

    def current(self, key):
        alias, tier = key.split(".")
        return setting(self.data["models"][alias].get(tier, {}))

    def restore(self, key):
        alias, tier = key.split(".")
        if tier in self.config["models"][alias]:
            self.data["models"][alias][tier] = copy.deepcopy(self.config["models"][alias][tier])
        else:
            self.data["models"][alias].pop(tier, None)

    def edit(self, key, model, value):
        if key not in self.rows or model not in self.options(key):
            raise ValueError("当前清单找不到该档位或模型")
        info = self.options(key)[model]
        if value not in info["values"]:
            raise ValueError(model + " 不支持 " + value)
        alias, tier = key.split(".")
        entry = copy.deepcopy(self.config["models"][alias].get(tier, {}))
        opts = entry.setdefault("options", {})
        if entry.get("model") != model and set(opts).difference(EFFORTS):
            raise ValueError("该档含额外参数，换型号前请用 $t3-setup 核对兼容性")
        for name in EFFORTS:
            opts.pop(name, None)
        opts[info["key"]] = value
        entry["model"] = model
        self.data["models"][alias][tier] = entry

    def available(self, key):
        model, effort = self.current(key)
        return effort in self.options(key).get(model, {}).get("values", [])

    def assign(self, role, selected):
        if role not in self.flows or not selected or (role not in MULTI and len(selected) != 1):
            raise ValueError("工作流名称或人数无效")
        if len(set(selected)) != len(selected):
            raise ValueError("请勿重复选择同一档位")
        if any(k not in self.rows or not self.available(k) for k in selected):
            raise ValueError("该工作流含未知或不可用的档位")
        self.flows[role]["selected"] = selected[:]

    def roles(self, key):
        assigned = [f["name"] for f in self.flows.values() if key in f["selected"]]
        extra = [r for r in self.rows[key]["roles"] if r not in ROLES.values()]
        return "、".join(assigned + extra) or "按需指定"

    def flow_changes(self):
        return [role for role, f in self.flows.items() if f["selected"] != f["original"]]

    def changed(self):
        tiers = [k for k, row in self.rows.items() if self.current(k) != row["current"]]
        return tiers + ["workflow." + role for role in self.flow_changes()]

    def review(self):
        lines = []
        for key in self.changed():
            if key in self.rows:
                lines.append((key + "    " + self.roles(key),
                              describe(self.rows[key]["current"]), describe(self.current(key))))
            else:
                flow = self.flows[key[len("workflow."):]]
                original, selected = flow["original"], flow["selected"]
                for op, i, end, j, stop in difflib.SequenceMatcher(None, original, selected).get_opcodes():
                    if op == "equal":
                        continue
                    for n, (old, new) in enumerate(zip_longest(original[i:end], selected[j:stop])):
                        index = (j if new else i) + n + 1
                        title = "工作流 · " + flow["name"] + (" #%d" % index if flow["multi"] else "")
                        before = old + "  " + describe(self.rows[old]["current"]) if old in self.rows else old
                        after = new + "  " + describe(self.current(new)) if new in self.rows else new
                        lines.append((title, before or "未设置", after or "移除"))
        return lines

    def candidate(self):
        data = copy.deepcopy(self.data)
        for role in self.flow_changes():
            choices = self.flows[role]["selected"]
            self.assign(role, choices)  # recheck after subsequent tier edits
            if role in MULTI:
                data["workflow"][role] = choices
            else:
                group, name = role.split(".")
                data["workflow"].setdefault(group, {})[name] = choices[0]
        resolve(data)
        return data

    def save(self):
        if not self.changed():
            raise ValueError("没有修改")
        data = self.candidate()
        with self.path.with_name(".editor.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.path.is_symlink() or self.path.read_bytes() != self.original:
                raise ValueError("配置已变化或为软链接，未覆盖。请重新打开")
            if json.loads(self.path.with_name("catalog.json").read_bytes()) != self.cache:
                raise ValueError("模型清单已刷新，请重新打开")
            backup = self.path.with_name("config.json.bak-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
            atomic(backup, self.original)
            atomic(self.path, encode(data))
            return backup


def clip(text, width):
    result = ""
    for ch in text:
        width -= 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if width < 0:
            break
        result += ch
    return result


def describe(pair):
    return " · ".join(pair) if pair[0] else "未设置"


def screen(win, editor, review=False, start_key=None, workflow=False):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    highlight = curses.A_REVERSE
    accent = curses.A_BOLD
    if curses.has_colors():
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
        highlight = curses.color_pair(1) | curses.A_BOLD
    keys = list(editor.rows)
    pos = keys.index(start_key) if start_key else 0
    message = ""
    mode = "review" if review else "list"
    pick, model = 0, ""
    roles = list(editor.flows)
    role_pos, selected = 0, []
    while True:
        win.erase()
        h, w = win.getmaxyx()

        def put(y, x, text, style=0):
            if 0 <= y < h and x < w - 1:
                win.addstr(y, x, clip(text, w - x - 1), style)

        if h < 11 or w < 68:
            if mode == "discard":
                put(0, 0, "放弃修改？ Y 放弃 / Esc 返回")
                ch = win.getch()
                if ch in (ord("y"), ord("Y")):
                    return
                if ch == 27:
                    mode = "list"
            else:
                put(0, 0, "请放大至 68 × 11，Q 退出")
                if win.getch() in (ord("q"), ord("Q")):
                    if not editor.changed():
                        return
                    mode = "discard"
            continue
        changes = editor.changed()
        key = keys[pos]
        row = editor.rows[key]
        models = editor.options(key)
        role = roles[role_pos]
        flow = editor.flows[role]
        put(0, 2, "T3  /  工作流" if workflow else "T3  /  模型档位", accent)
        put(0, w-39, "清单 " + editor.cache["date"] + "    已改 %d 项" % len(changes))
        footer = ""
        if mode == "list" and workflow:
            count = h-9
            start = max(0, role_pos-count+1)
            put(2, 3, "工作流          参与档位")
            put(2, w-11, "%d / %d" % (role_pos+1, len(roles)))
            for y, name in enumerate(roles[start:start+count], 3):
                f = editor.flows[name]
                tag = "* " if name in editor.flow_changes() else "  "
                put(y, 1, tag + f["name"], highlight if name == role else accent)
                put(y, 19, ", ".join(f["selected"]) or "未设置", highlight if name == role else 0)
            put(h-5, 2, "、".join(describe(editor.current(k)) if k in editor.rows else k
                                  for k in flow["selected"]) or "回车设置")
            put(h-4, 2, "可选多位，按勾选顺序派发" if flow["multi"] else "选择一个档位")
            footer = "↑↓ 选择  Enter 修改  W 模型  U 撤销  S 预览  Q 退出"
        elif mode == "assign":
            choices = [k for k in keys if editor.available(k)]
            put(2, 2, flow["name"] + ("  /  多选" if flow["multi"] else "  /  单选"), accent)
            put(2, w-11, "%d / %d" % (pick+1, len(choices)))
            start = max(0, pick-(h-8)+1)
            for y, item in enumerate(choices[start:start+h-8], 4):
                mark = "✓ " if item in selected else "  "
                put(y, 2, mark + "%-19s %s" % (item, describe(editor.current(item))),
                    highlight if item == choices[pick] else 0)
            footer = ("空格 增减成员   " if flow["multi"] else "") + "Enter 确定    Esc 取消"
        elif mode == "list":
            put(2, 4, "提供方     档位        模型                           Effort", accent)
            if len(keys) > h-9:
                put(1, w-11, "%d / %d" % (pos+1, len(keys)))
            count = h-9
            start = min(max(0, pos-count+1), max(0, len(keys)-count))
            for y, k in enumerate(keys[start:start+count], 3):
                r = editor.rows[k]
                mid, value = editor.current(k)
                invalid = mid and value not in editor.options(k).get(mid, {}).get("values", [])
                flag = "!" if invalid else "*" if k in changes else " "
                line = " %s %-10s %-11s %-30s %s" % (flag, r["name"], r["tier"], mid or "—", value or "—")
                put(y, 1, line, highlight if k == key else 0)
            put(h-5, 2, "默认用于  " + editor.roles(key))
            pair = editor.current(key)
            available = models.get(pair[0], {}).get("values", [])
            put(h-4, 2, ("可选  " + " · ".join(available)) if pair[1] in available else
                ("! 当前组合不在清单中，请重选" if pair[0] else "回车添加该档"))
            footer = "↑↓ 选档  Enter 修改  E 强度  W 工作流  U 撤销  S 预览  Q 退出"
        elif mode in ("model", "effort"):
            choices = list(models) if mode == "model" else models[model]["values"]
            put(2, 2, key + ("  /  选择模型" if mode == "model" else "  /  " + model + "  /  Effort"), accent)
            put(2, w-11, "%d / %d" % (pick+1, len(choices)))
            start = max(0, pick-(h-8)+1)
            for y, item in enumerate(choices[start:start+h-8], 4):
                label = item
                if mode == "model" and models[item]["label"] != item:
                    label += "   " + models[item]["label"]
                if item == editor.current(key)[int(mode == "effort")]:
                    label += "   ✓"
                put(y, 3, "  " + label + "  ", highlight if item == choices[pick] else 0)
            footer = "↑↓ 选择    Enter 确定    Esc 取消"
        elif mode == "review":
            put(2, 2, "确认改动   ·   保存前会备份原文件", accent)
            review_lines = editor.review()
            count = (h-7)//3
            pick = min(pick, max(0, len(review_lines)-count))
            put(2, w-11, "%d / %d" % (min(pick+count, len(review_lines)), len(review_lines)))
            for y, (label, old, new) in enumerate(review_lines[pick:pick+count]):
                put(3+y*3, 2, label, accent)
                put(4+y*3, 4, "原来  " + old)
                put(5+y*3, 4, "改为  " + new, accent)
            footer = ("↑↓ 查看全部    " if len(review_lines)>count else "")+"Y 保存全部    Esc 返回编辑"
        else:
            put(3, 2, "放弃全部未保存的改动？", accent)
            footer = "Y 放弃并退出    Esc 返回编辑"
        put(h-3, 2, message, accent)
        put(h-2, 2, footer, accent)
        win.refresh()
        ch = win.getch()
        message = ""
        if 65 <= ch <= 90:
            ch += 32
        delta = {curses.KEY_UP:-1, curses.KEY_DOWN:1, ord('k'):-1, ord('j'):1}.get(ch, 0)
        if mode == "list":
            if workflow:
                role_pos = (role_pos+delta) % len(roles)
            else:
                pos = (pos+delta) % len(keys)
            if ch == ord("w"):
                workflow = not workflow
            elif ch in (27, ord("q")):
                if not changes:
                    return
                mode = "discard"
            elif ch == ord("u"):
                if workflow:
                    flow["selected"] = flow["original"][:]
                else:
                    editor.restore(key)
            elif ch == ord("s"):
                if changes:
                    try:
                        editor.candidate()
                        mode, pick = "review", 0
                    except ValueError as exc:
                        message = str(exc)
                else:
                    message = "还没有改动"
            elif workflow:
                if ch in ENTER:
                    choices = [k for k in keys if editor.available(k)]
                    if not choices:
                        message = "请先配置可用档位"
                        continue
                    selected = [k for k in flow["selected"] if k in choices]
                    pick = choices.index(selected[0]) if selected else 0
                    mode = "assign"
            elif ch in ENTER or ch == ord("e"):
                if not models:
                    message = "提供方不在清单中，请用 $t3-setup 刷新"
                    continue
                model, value = editor.current(key)
                mode = "effort" if ch == ord("e") and model in models else "model"
                choices = list(models) if mode == "model" else models[model]["values"]
                current = model if mode == "model" else value
                pick = choices.index(current) if current in choices else 0
        elif ch in (27, ord("q")):
            mode = "list"
        elif mode == "assign":
            pick = (pick+delta) % len(choices)
            item = choices[pick]
            if ch == ord(" ") and flow["multi"]:
                if item in selected:
                    selected.remove(item)
                else:
                    selected.append(item)
            elif ch in ENTER:
                try:
                    editor.assign(role, selected if flow["multi"] else [item])
                    mode = "list"
                except ValueError as exc:
                    message = str(exc)
        elif mode in ("review", "discard"):
            if ch == ord("y"):
                return editor.save() if mode == "review" else None
            if mode == "review":
                pick = max(0, min(len(review_lines)-count, pick+delta))
        else:
            pick = (pick+delta) % len(choices)
            if ch in ENTER and mode == "model":
                model = choices[pick]
                value = editor.current(key)[1]
                values = models[model]["values"]
                pick = values.index(value) if value in values else 0
                mode = "effort"
            elif ch in ENTER:
                try:
                    editor.edit(key, model, choices[pick])
                except ValueError as exc:
                    message = str(exc)
                mode = "list"


def main():
    parser = argparse.ArgumentParser(
        prog="t3-config", description="选择模型与思考强度。直接运行打开编辑器，用 workflow 调整分工，或指定 codex.standard 等档位。",
        epilog="W 工作流   Enter 修改   E 只改强度   U 撤销一档   S 预览   Y 确认   Q 退出")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="列出当前分工与档位")
    mode.add_argument("--apply", action="store_true", help="应用用户已确认的草稿，必须带 --base")
    parser.add_argument("--workflow", action="store_true", help="直接进入工作流")
    mode.add_argument("--panel", action="store_true", help="输出可在 T3 内展示的 HTML 选择器")
    mode.add_argument("--catalog", action="store_true", help="从标准输入读取 T3 能力清单")
    parser.add_argument("--base", help="面板生成时的配置指纹")
    parser.add_argument("edits", nargs="*", metavar="alias.tier=model@effort")
    args = parser.parse_args()
    if args.catalog:
        data = catalog(json.load(sys.stdin)["providers"])
        CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic(CONFIG.with_name("catalog.json"), encode(data))
        print("已更新模型清单")
        return
    editor = Editor()
    if args.edits == ["workflow"]:
        args.workflow = True
        args.edits.clear()
    if args.list:
        print("T3 模型清单", editor.cache["date"])
        if args.workflow:
            for flow in editor.flows.values():
                print(flow["name"], "、".join(flow["selected"]) or "未设置")
            return
        for key, row in editor.rows.items():
            print("%-17s %-42s %s" % (key, describe(row["current"]), "、".join(row["roles"])))
        return
    if not editor.rows:
        parser.error("未配置模型，请先运行 $t3-setup")
    start_key = None
    if len(args.edits) == 1 and "=" not in args.edits[0]:
        name = args.edits.pop().lower()
        start_key = name if "." in name else name + ".standard"
        if start_key not in editor.rows:
            parser.error("没有该档位，请用 t3-config --list 查看")
    if args.apply and not (args.base and args.edits):
        parser.error("--apply 仅接受带 --base 的完整草稿")
    if args.base and args.base != editor.base:
        parser.error("配置已有变化，请直接运行 t3-config 重新选择")
    assignments = {}
    for edit in args.edits:
        key, pair = edit.split("=", 1)
        if key.startswith("workflow."):
            assignments[key[len("workflow."):]] = pair.split(",")
        else:
            model, effort = pair.rsplit("@", 1)
            editor.edit(key, model, effort)
    for role, choices in assignments.items():
        editor.assign(role, [k if "." in k else k + ".standard" for k in choices])
    if args.panel:
        panel = Path(__file__).resolve().with_name("picker.html").read_text(encoding="utf-8")
        data = dict(rows=editor.rows, base=editor.base, flows=editor.flows, showFlows=args.workflow,
                    initial={k: editor.current(k) for k in editor.rows}, **editor.cache)
        print(panel.replace("__CATALOG__", json.dumps(data, ensure_ascii=False).replace("<", r"\u003c")))
        return
    if args.apply:
        print("已保存，备份", editor.save())
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("请在交互终端运行，或用 t3-config --list 只读查看")
    if "UTF" not in locale.nl_langinfo(locale.CODESET).upper():
        locale.setlocale(locale.LC_CTYPE, "en_US.UTF-8")
    os.environ.setdefault("ESCDELAY", "50")
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(40)
    backup = curses.wrapper(screen, editor, bool(editor.changed()), start_key, args.workflow)
    print("已保存。备份 " + str(backup) if backup else "未写入配置")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, TypeError, ValueError, AttributeError, OSError, curses.error, locale.Error) as exc:
        sys.exit("未保存。请检查配置或用 $t3-setup 刷新清单。%s" % exc)
    except KeyboardInterrupt:
        sys.exit("未保存")

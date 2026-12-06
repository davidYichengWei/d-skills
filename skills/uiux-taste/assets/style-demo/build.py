"""生成 AutoPilot 首页四种视觉风格的对比 demo（同一份真实数据、同一结构，只换风格；数字键 1–4 切换）。

用法：python3 build.py [输出路径]，默认写到当前目录的 autopilot-styles.html。
"""
import base64
import json
import re
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONTS = HERE / "fonts"
ROWS = json.loads((HERE / "rows.json").read_text())
NOW = datetime.fromisoformat("2026-11-25T15:30:00+08:00")


def font(name):
    return "data:font/woff2;base64," + base64.b64encode((FONTS / name).read_bytes()).decode()


def waited(since):
    mins = int((NOW - datetime.fromisoformat(since)).total_seconds() // 60)
    if mins < 60:
        return "%d 分" % mins
    if mins < 48 * 60:
        return "%d 小时" % (mins // 60)
    return "%d 天" % (mins // 1440)


def title(t):
    return re.sub(r"^(【[^】]*】)+", "", t).strip()


def ci_status(r):
    if r["code"] == "ci_stuck":
        return "warn", "卡住"
    if r["code"] == "followup_needed":
        return "run", "AI 跟进中"
    return {"success": ("ok", "通过"), "running": ("run", "运行中"), "failed": ("fail", "失败")}.get(r["ci"], ("idle", "—"))


def ai(r):
    return ("ok", "通过") if r["ai"] == "approved" else ("idle", "—")


def human(r):
    if r["human"]:
        return "ok", "通过"
    blocking = r["group"] == "needs_human" and r["code"] != "ci_stuck"
    return ("warn" if blocking else "idle"), "未通过"


def cap(kind_text):
    kind, text = kind_text
    return '<span class="cap %s"><i></i>%s</span>' % (kind, text)


def rows_html():
    out = []
    groups = (("needs_human", "待人处理"), ("progressing", "推进中"))
    for key, label in groups:
        items = [r for r in ROWS if r["group"] == key]
        out.append('<tr class="grp"><td colspan="6"><span>%s</span><em>%d</em></td></tr>' % (label, len(items)))
        for r in items:
            flag = '<b class="flag" title="MR 上有未标记的提交，系统已停手"></b>' if r["code"] == "unrecognized_commit" else ""
            out.append(
                '<tr><td class="id">%s<span>%s</span></td><td class="tt"><span>%s</span></td>'
                "<td>%s</td><td>%s</td><td>%s</td><td class=\"w\">%s</td></tr>"
                % (flag, r["id"], title(r["title"]), cap(ci_status(r)), cap(ai(r)), cap(human(r)), waited(r["since"])))
    return "\n".join(out)


THEMES = [
    ("geist", "黑白极简", "参考 Vercel"),
    ("stripe", "柔和卡片", "参考 Stripe"),
    ("apple", "苹果 · 液态玻璃", "参考 iOS 26 与 macOS 26"),
    ("meta", "Meta", "参考 Facebook 与商务套件"),
]

html = (HERE / "template.html").read_text()
html = (html.replace("{{GEIST}}", font("Geist.woff2")).replace("{{GEISTMONO}}", font("GeistMono.woff2"))
        .replace("{{INTER}}", font("Inter.woff2")).replace("{{SERIF}}", font("InstrumentSerif.woff2"))
        .replace("{{ROWS}}", rows_html())
        .replace("{{SWITCH}}", "".join('<button data-t="%s"><b>%s</b><span>%s</span></button>' % t for t in THEMES)))
out = Path(sys.argv[1] if len(sys.argv) > 1 else "autopilot-styles.html")
out.write_text(html)
print("ok", len(html) // 1024, "KB")

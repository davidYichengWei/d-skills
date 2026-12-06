#!/usr/bin/env python3
"""Keyword search over WeChat 公众号 articles via 腾讯元宝 (through OpenCLI).

公众号后台 search is heavily rate-limited and Sogou WeChat search is dead, but
元宝's web search is backed by the 公众号 corpus. This uses 元宝 purely as a
search engine: it returns candidate articles with mp.weixin.qq.com links, which
you then read with `opencli weixin download` (no rate limit). Base conclusions
on the downloaded originals, never on 元宝's summary.

Usage:
  wxsearch.py "<what to look for>" [--n 5] [--window 最近一个月] [--raw]
  wxsearch.py "体制内用 AI 写材料的真实体验和吐槽" --n 8 --window 最近三个月

Prints 元宝's list (cleaned) followed by the deduplicated, unescaped links.
Takes ~20-30 s per call. Starts a fresh 元宝 conversation each time so earlier
questions don't bleed into the answer.
"""
import argparse
import json
import re
import subprocess
import sys

LINK = re.compile(r"https?://mp\.weixin\.qq\.com/s[^\s)\]>\"'（]*")


def run(args, timeout):
    p = subprocess.run(["opencli", *args, "-f", "json"], capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "error": {"message": (p.stdout + p.stderr)[:400]}}


def clean_link(u):
    u = u.replace("\\_", "_").replace("\\*", "*").replace("\\", "")
    return u.rstrip(".,;，。；")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("topic")
    ap.add_argument("--n", type=int, default=5, help="想要的文章数（默认 5，建议 ≤10）")
    ap.add_argument("--window", default="不限时间", help="时间范围，例如 最近一个月 / 最近三个月 / 2026年以来")
    ap.add_argument("--raw", action="store_true", help="打印元宝原始回答，不做清洗")
    a = ap.parse_args()

    prompt = (f"只搜索微信公众号文章（mp.weixin.qq.com）：{a.topic}。时间范围：{a.window}。"
              f"列出 {a.n} 篇最相关的文章，每篇给出：标题、公众号名、发布日期、一句话说明它讲了什么、"
              f"原文链接（必须是 mp.weixin.qq.com 链接）。不要编造，找不到就少列。"
              f"最后，把全部原文链接按顺序原样放进一个 ``` 代码块里，每行一个，不要加任何其他字符。")

    run(["yuanbao", "new"], timeout=60)
    r = run(["yuanbao", "ask", prompt, "--timeout", "200"], timeout=260)
    if not r.get("ok"):
        err = r.get("error") or {}
        msg = f"{err.get('code', '')} {err.get('message', '')}".strip()
        hint = ("→ 让用户在 Chrome 打开 https://yuanbao.tencent.com 重新登录" if "AUTH" in msg
                else "→ 稍后重试；或退回公众号后台（opencli weixin accounts/articles，注意限流）")
        sys.exit(f"ERROR: {msg}\n{hint}")

    text = next((m.get("Text", "") for m in reversed(r.get("data") or []) if m.get("Role") == "Assistant"), "")
    # Links rendered in 元宝's prose get mangled (e.g. "*" in Sogou-style signatures
    # shows up as "_"), so prefer the verbatim copies we asked for in a code block.
    blocks = re.findall(r"```[^\n]*\n(.*?)```", text, flags=re.S)
    source = "\n".join(blocks) if any(LINK.search(b) for b in blocks) else text.replace("\\_", "_")
    links = []
    for u in LINK.findall(source):
        u = clean_link(u)
        if u not in links:
            links.append(u)

    if a.raw:
        print(text)
    else:
        t = re.sub(r"!\[\]\([^)]*\)", "", text)            # inline icons
        t = re.sub(r"^[\s\-∙]+$", "", t, flags=re.M)         # bullet-only lines
        t = re.sub(r"^\s*\d+\.\s+\d+\.\s*$", "", t, flags=re.M)  # "1.  1." artifacts
        t = re.sub(r"\n{3,}", "\n\n", t)
        # drop 元宝's trailing "接下来可以…" follow-up suggestions
        t = re.split(r"\n\*\*[^\n]*(接下来|继续|可以选择|需要我)[^\n]*\*\*", t)[0]
        t = re.sub(r"\n[ \t]*-[ \t]*\n", "\n", t)
        t = re.sub(r"\n{3,}", "\n\n", t)
        print(t.strip())
    print(f"\n## 原文链接（{len(links)}）— 用 `opencli weixin download --url <链接> --output DIR --download-images false` 读原文")
    for u in links:
        print(u)
    if not links:
        print("(没有拿到 mp.weixin.qq.com 链接 —— 换个说法再试，或改用公众号后台路径)")


if __name__ == "__main__":
    main()

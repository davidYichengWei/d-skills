#!/usr/bin/env python3
"""Compact 小红书 reader on top of the local xiaohongshu-mcp HTTP API.

The MCP tools return huge payloads (avatars, cover URLs, tokens) that flood an
agent's context. This script calls the same local service and prints only what
research needs.

Usage:
  xhs.py status
  xhs.py search <keyword> [--sort 综合|最新|最多点赞|最多评论|最多收藏]
                          [--time 不限|一天内|一周内|半年内] [--type 不限|视频|图文]
                          [--limit N] [--json]
  xhs.py detail <feed_id> <xsec_token> [--comments N] [--replies]
                          [--images DIR] [--json]

Account safety (hard limits, enforced here): one request at a time machine-wide,
25-60 s randomized gap between requests, daily caps (15 search / 25 detail),
comments limited to the first screen (10). Usage: ~/.cache/social-intel/xhs-usage.json

Search prints one line per note: id, token, type, engagement, title, author.
Pass id + token to `detail` to read the body text and comments.
Note bodies on 小红书 often live in the images; use --images DIR to save them,
then view the image files if the text alone is not enough.
"""
import argparse
import fcntl
import random
import time
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

BASE = os.environ.get("XHS_MCP_URL", "http://localhost:18060")
# Local service: never route through the shell's HTTP proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---- Account-safety throttle -------------------------------------------------
# 小红书 aggressively flags parallel or high-frequency automated access.
# Every search/detail goes through this gate: local pause check, one request at
# a time machine-wide, a randomized gap between requests, and a daily cap.
STATE_DIR = os.path.expanduser("~/.cache/social-intel")
PAUSE_MARKERS = (
    os.path.expanduser("~/Library/LaunchAgents/com.xiaohongshu.mcp.plist.paused"),
    os.path.expanduser("~/.config/social-intel/xhs.paused"),
)
DAILY_CAP = {"search": int(os.environ.get("XHS_DAILY_SEARCH", 15)),
             "detail": int(os.environ.get("XHS_DAILY_DETAIL", 25))}
GAP = (25, 60)  # seconds between any two requests, randomized


def check_paused():
    for marker in PAUSE_MARKERS:
        if os.path.exists(marker):
            sys.exit(
                f"PAUSED: 本机已暂停小红书自动化通道（检测到 {marker}）。"
                "不要绕过、不要重启 xiaohongshu-mcp 服务；改用 web search 或请用户在 App 查看。"
                "恢复步骤见 references/xiaohongshu.md。"
            )


def throttle(kind):
    check_paused()
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(os.path.join(STATE_DIR, "xhs.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)          # queue behind other agents' calls
    path = os.path.join(STATE_DIR, "xhs-usage.json")
    try:
        st = json.load(open(path))
    except Exception:  # noqa: BLE001
        st = {}
    today = datetime.now().strftime("%Y-%m-%d")
    if st.get("day") != today:
        st = {"day": today, "search": 0, "detail": 0, "last": st.get("last", 0)}
    if st[kind] >= DAILY_CAP[kind]:
        sys.exit(f"STOP: 今天小红书 {kind} 已用 {st[kind]}/{DAILY_CAP[kind]} 次（账号安全上限）。"
                 "不要绕过；用已拿到的证据作答，或换其他平台，明天再继续。")
    wait = st.get("last", 0) + random.uniform(*GAP) - time.time()
    if wait > 0:
        print(f"（限速：等待 {wait:.0f} 秒后再请求小红书）", file=sys.stderr)
        time.sleep(wait)
    st[kind] += 1
    st["last"] = time.time()
    json.dump(st, open(path, "w"))
    print(f"（今日小红书用量：search {st['search']}/{DAILY_CAP['search']}，"
          f"detail {st['detail']}/{DAILY_CAP['detail']}）", file=sys.stderr)
    return lock  # keep the lock until this process exits


def call(method, path, body=None, timeout=180):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        hint = ("token 失效或笔记已删除/不可见 → 重新 search 拿新的 id/token；"
                "若所有调用都 500，服务可能忙（并发）或掉登录 → 等 30 秒重试一次，再跑 xhs.py status"
                if path.endswith("/detail") else "服务忙或掉登录 → 等 30 秒重试一次，再跑 xhs.py status")
        sys.exit(f"ERROR calling {path}: {e}\n{hint}")
    except Exception as e:  # noqa: BLE001
        sys.exit(f"ERROR calling {path}: {e}\n"
                 "Is xiaohongshu-mcp running? (launchctl list | grep xiaohongshu; "
                 "curl --noproxy '*' localhost:18060/health)")


def num(v):
    """'1.2万' / '356' / None -> int, for sorting."""
    try:
        v = str(v or 0).strip()
        return int(float(v[:-1]) * 10000) if v.endswith("万") else int(float(v))
    except ValueError:
        return 0


def ts(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return "?"


def note_url(fid, token):
    return f"https://www.xiaohongshu.com/explore/{fid}?xsec_token={token}&xsec_source=pc_search"


def cmd_status(_):
    check_paused()
    r = call("GET", "/api/v1/login/status", timeout=60)
    print(json.dumps(r.get("data", r), ensure_ascii=False))


def cmd_search(a):
    filters = {"sort_by": a.sort, "publish_time": a.time, "note_type": a.type}
    r = call("POST", "/api/v1/feeds/search", {"keyword": a.keyword, "filters": filters})
    feeds = (r.get("data") or {}).get("feeds") or []
    rows = []
    for f in feeds:
        nc = f.get("noteCard") or {}
        if not nc:
            continue
        ii = nc.get("interactInfo") or {}
        rows.append({
            "id": f.get("id"), "token": f.get("xsecToken"),
            "type": "视频" if nc.get("type") == "video" else "图文",
            "title": nc.get("displayTitle") or "(无标题)",
            "author": (nc.get("user") or {}).get("nickname"),
            "likes": ii.get("likedCount"), "comments": ii.get("commentCount"),
            "collects": ii.get("collectedCount"), "shares": ii.get("sharedCount"),
        })
    rows = rows[: a.limit]
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    print(f"# 小红书搜索「{a.keyword}」sort={a.sort} time={a.time} type={a.type} → {len(rows)} 条")
    for i, x in enumerate(rows, 1):
        print(f"{i}. [{x['type']}] {x['title']}  — @{x['author']}  "
              f"赞{x['likes']} 评{x['comments']} 藏{x['collects']}\n"
              f"   id={x['id']} token={x['token']}")


def cmd_detail(a):
    body = {"feed_id": a.feed_id, "xsec_token": a.xsec_token,
            "load_all_comments": False,  # no scroll-loading: it looks like a bot
            "comment_config": {"click_more_replies": a.replies,
                               "max_replies_threshold": 10,
                               "max_comment_items": a.comments,
                               "scroll_speed": "normal"}}
    r = call("POST", "/api/v1/feeds/detail", body, timeout=300)
    d = ((r.get("data") or {}).get("data")) or {}
    n = d.get("note") or {}
    ii = n.get("interactInfo") or {}
    comments = ((d.get("comments") or {}).get("list")) or []
    out = {
        "url": note_url(a.feed_id, a.xsec_token),
        "title": n.get("title"), "date": ts(n.get("time")), "ip": n.get("ipLocation"),
        "author": (n.get("user") or {}).get("nickname"),
        "type": n.get("type"), "desc": n.get("desc"),
        "likes": ii.get("likedCount"), "comments_total": ii.get("commentCount"),
        "collects": ii.get("collectedCount"), "shares": ii.get("sharedCount"),
        "image_count": len(n.get("imageList") or []),
        "comments": [{
            "text": c.get("content"), "likes": c.get("likeCount"), "date": ts(c.get("createTime")),
            "ip": c.get("ipLocation"), "is_author": "is_author" in (c.get("showTags") or []),
            "replies_total": c.get("subCommentCount"),
            "replies": [{"text": s.get("content"), "likes": s.get("likeCount")}
                        for s in (c.get("subComments") or [])],
        } for c in sorted(comments[: a.comments], key=lambda c: -num(c.get("likeCount")))],
    }
    if a.images:
        os.makedirs(a.images, exist_ok=True)
        saved = []
        for i, img in enumerate(n.get("imageList") or [], 1):
            u = img.get("urlDefault") or img.get("urlPre")
            if not u:
                continue
            p = os.path.join(a.images, f"{a.feed_id}_{i}.webp")
            try:
                with _OPENER.open(urllib.request.Request(u, headers={"Referer": "https://www.xiaohongshu.com/"}), timeout=60) as resp, open(p, "wb") as fh:
                    fh.write(resp.read())
                saved.append(p)
            except Exception as e:  # noqa: BLE001
                saved.append(f"FAILED {u[:60]}…: {e}")
        out["images_saved"] = saved
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    print(f"# {out['title']}  ({out['date']}, {out['ip']}, @{out['author']}, {out['type']})")
    print(f"{out['url']}")
    print(f"赞{out['likes']} 评{out['comments_total']} 藏{out['collects']} 转{out['shares']}  图片{out['image_count']}张")
    print(f"正文: {out['desc']}")
    if out.get("images_saved"):
        print("图片已保存: " + ", ".join(out["images_saved"]))
    print(f"## 评论（显示 {len(out['comments'])} / 共 {out['comments_total']}，按赞数排序）")
    for c in out["comments"]:
        tag = "[作者]" if c["is_author"] else ""
        print(f"- {tag}{c['text']}  (赞{c['likes']}, {c['date']}, {c['ip']}, 回复{c['replies_total'] or 0})")
        for s in c["replies"]:
            print(f"    ↳ {s['text']}  (赞{s['likes']})")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("status").set_defaults(fn=cmd_status)
    s = sp.add_parser("search")
    s.add_argument("keyword")
    s.add_argument("--sort", default="综合", choices=["综合", "最新", "最多点赞", "最多评论", "最多收藏"])
    s.add_argument("--time", default="不限", choices=["不限", "一天内", "一周内", "半年内"])
    s.add_argument("--type", default="不限", choices=["不限", "视频", "图文"])
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)
    d = sp.add_parser("detail")
    d.add_argument("feed_id")
    d.add_argument("xsec_token")
    d.add_argument("--comments", type=int, default=10, help="一级评论条数（最多 10，只读首屏，不滚动加载）")
    d.add_argument("--replies", action="store_true", help="展开楼中楼回复（更慢）")
    d.add_argument("--images", metavar="DIR", help="把笔记图片保存到 DIR（正文常在图里）")
    d.add_argument("--json", action="store_true")
    d.set_defaults(fn=cmd_detail)
    a = p.parse_args()
    if a.cmd in ("search", "detail"):
        if a.cmd == "detail" and a.comments > 10:
            print("（为账号安全，评论最多读首屏 10 条，不再滚动加载）", file=sys.stderr)
            a.comments = 10
        _lock = throttle(a.cmd)  # noqa: F841
    a.fn(a)


if __name__ == "__main__":
    main()

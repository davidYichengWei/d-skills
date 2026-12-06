#!/usr/bin/env python3
"""Compact Reddit reader that renders pages in the user's logged-in Chrome (via OpenCLI).

Reddit's JSON endpoints (/search.json, /r/x/hot.json, /by_id) answer 403 "blocked by
network security" from this network, and `opencli reddit search/read/subreddit` use
those endpoints. The normal HTML pages still load in the user's Chrome, so this script
opens them in a throwaway browser session and pulls the data out of the DOM.

Usage:
  reddit.py search "<query>" [--sort relevance|hot|top|new|comments]
                             [--time hour|day|week|month|year|all] [--sub NAME] [--limit 15]
  reddit.py sub NAME [--sort hot|new|top|rising] [--time day|week|month|year|all] [--limit 15]
  reddit.py read <post-url-or-path> [--sort top|best|new|controversial] [--comments 20]
                                    [--depth 2] [--more N]
  (add --json to any command for machine-readable output)

Each call takes ~5-15 s. Read-only: never comment, vote, subscribe or post.
Reddit search is fuzzy; put exact phrases in quotes ("\"T3 Code\"") and prefer --sub.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.parse

SESSION = f"si-reddit-{os.getpid()}"
BASE = "https://www.reddit.com"


def ob(*args, timeout=60):
    p = subprocess.run(["opencli", "browser", "--session", SESSION, *args],
                       capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "error": {"message": (p.stdout + p.stderr)[:400]}}


def load(url, selector):
    r = ob("open", url, timeout=90)
    if not r.get("ok", True) and r.get("error"):
        sys.exit(f"ERROR opening {url}: {r['error']}\n→ 检查 Chrome 是否打开、`opencli doctor` 是否 extensionConnected")
    ob("wait", "selector", selector, "--timeout", "15000", timeout=30)


def js(expr):
    r = ob("eval", expr, timeout=60)
    if not r.get("ok"):
        sys.exit(f"ERROR evaluating page: {r.get('error')}")
    data = r.get("data")
    return json.loads(data) if isinstance(data, str) else data


def page_blocked():
    t = js("JSON.stringify({t:document.title, b:document.body.innerText.slice(0,400)})")
    low = (t["t"] + t["b"]).lower()
    if "blocked" in low or "network security" in low:
        sys.exit("ERROR: Reddit 返回了 network-security 拦截页。等几分钟再试；仍不行就是当前网络出口被封，告诉用户。")
    if "log in" in low and "reddit" in t["t"].lower() and "search" not in t["t"].lower() and "/r/" not in t["t"]:
        print("（提示：页面可能要求登录；用户需在 Chrome 里登录 reddit.com）", file=sys.stderr)


def ago(iso):
    return (iso or "")[:10]


SEARCH_JS = r"""JSON.stringify([...document.querySelectorAll('[data-testid=search-post-unit]')].map(u=>{
 const a=u.querySelector('a[data-testid=post-title]'); let ctx={};
 try{ctx=JSON.parse(u.querySelector('search-telemetry-tracker').getAttribute('data-faceplate-tracking-context'))}catch(e){}
 const n=[...u.querySelectorAll('faceplate-number')].map(x=>x.getAttribute('number'));
 return {title:a?(a.getAttribute('aria-label')||a.textContent.trim()):'', url:a?new URL(a.getAttribute('href'),location.origin).href:'',
   sub:(ctx.subreddit||{}).name||'', author:(ctx.profile||{}).name||'', date:(u.querySelector('faceplate-timeago')||{getAttribute:()=>''}).getAttribute('ts'),
   score:n[0]||'', comments:n[1]||''}}))"""

LIST_JS = r"""JSON.stringify([...document.querySelectorAll('shreddit-post')].map(p=>({title:p.getAttribute('post-title'),
 url:new URL(p.getAttribute('permalink')||'',location.origin).href, sub:p.getAttribute('subreddit-prefixed-name'),
 author:p.getAttribute('author'), date:p.getAttribute('created-timestamp'), score:p.getAttribute('score'),
 comments:p.getAttribute('comment-count')})))"""

READ_JS = r"""JSON.stringify((()=>{const p=document.querySelector('shreddit-post');
 const post=p?{title:p.getAttribute('post-title'),sub:p.getAttribute('subreddit-prefixed-name'),author:p.getAttribute('author'),
  date:p.getAttribute('created-timestamp'),score:p.getAttribute('score'),comments:p.getAttribute('comment-count'),
  link:p.getAttribute('content-href'),body:((p.querySelector('[slot=text-body]')||{}).innerText||'').trim()}:null;
 const cs=[...document.querySelectorAll('shreddit-comment')].map(c=>{const own=sel=>[...c.querySelectorAll(sel)].find(e=>e.closest('shreddit-comment')===c);
  const t=own('[slot=comment]'); const ts=own('faceplate-timeago');
  return {author:c.getAttribute('author'),score:c.getAttribute('score'),depth:+(c.getAttribute('depth')||0),
   date:ts?ts.getAttribute('ts'):'',text:t?t.innerText.trim():''}});
 return {post, comments:cs}})())"""


def show_list(rows, header, as_json):
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    print(header)
    for i, x in enumerate(rows, 1):
        print(f"{i}. {x['title']}\n   {x.get('sub') and ('r/' + x['sub'].removeprefix('r/'))} · u/{x.get('author')} · {ago(x.get('date'))}"
              f" · ↑{x.get('score')} 评{x.get('comments')}\n   {x['url']}")


def cmd_search(a):
    q = {"q": a.query, "type": "posts", "sort": a.sort, "t": a.time}
    path = f"/r/{a.sub}/search/" if a.sub else "/search/"
    if a.sub:
        q["restrict_sr"] = "1"
    url = BASE + path + "?" + urllib.parse.urlencode(q)
    load(url, "[data-testid=search-post-unit]")
    page_blocked()
    rows = [r for r in js(SEARCH_JS) if r["title"]][: a.limit]
    show_list(rows, f"# Reddit 搜索「{a.query}」{('r/' + a.sub) if a.sub else ''} sort={a.sort} t={a.time} → {len(rows)} 条", a.json)


def cmd_sub(a):
    url = f"{BASE}/r/{a.name}/{a.sort}/" + (f"?t={a.time}" if a.sort == "top" else "")
    load(url, "shreddit-post")
    page_blocked()
    rows = [r for r in js(LIST_JS) if r["title"]][: a.limit]
    show_list(rows, f"# r/{a.name} {a.sort}{(' t=' + a.time) if a.sort == 'top' else ''} → {len(rows)} 条", a.json)


def cmd_read(a):
    url = a.post if a.post.startswith("http") else BASE + "/" + a.post.lstrip("/")
    url = url.split("?")[0] + f"?sort={a.sort}"
    load(url, "shreddit-post")
    page_blocked()
    # comments are lazy-loaded after the post renders
    ob("wait", "selector", "shreddit-comment", "--timeout", "15000", timeout=30)
    for _ in range(a.more):
        ob("scroll", "down", timeout=30)
        time.sleep(1.5)
    d = js(READ_JS)
    p, cs = d.get("post") or {}, d.get("comments") or []
    top = [c for c in cs if c["text"] and c["depth"] < a.depth]
    # keep the first N top-level threads (page order follows --sort), with their replies
    kept, n_top = [], 0
    for c in top:
        if c["depth"] == 0:
            n_top += 1
            if n_top > a.comments:
                break
        kept.append(c)
    out = {"url": url.split("?")[0], **p, "comments_shown": kept}
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    print(f"# {p.get('title')}  ({p.get('sub')}, u/{p.get('author')}, {ago(p.get('date'))})")
    print(out["url"])
    print(f"↑{p.get('score')} 评{p.get('comments')}" + (f"  外链: {p['link']}" if p.get("link") and "reddit.com" not in p["link"] else ""))
    if p.get("body"):
        print("正文: " + p["body"][:3000])
    print(f"## 评论（sort={a.sort}，前 {min(n_top, a.comments)} 个顶层讨论串，共 {p.get('comments')}）")
    for c in kept:
        ind = "    " * min(c["depth"], 4)
        txt = c["text"].replace("\n", " ")[:600]
        print(f"{ind}- {txt}  (u/{c['author']}, ↑{c['score']}, {ago(c['date'])})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("search")
    s.add_argument("query")
    s.add_argument("--sort", default="relevance", choices=["relevance", "hot", "top", "new", "comments"])
    s.add_argument("--time", default="all", choices=["hour", "day", "week", "month", "year", "all"])
    s.add_argument("--sub", help="只在某个 subreddit 里搜（不带 r/）")
    s.add_argument("--limit", type=int, default=15)
    s.set_defaults(fn=cmd_search)
    b = sp.add_parser("sub")
    b.add_argument("name")
    b.add_argument("--sort", default="hot", choices=["hot", "new", "top", "rising"])
    b.add_argument("--time", default="week", choices=["day", "week", "month", "year", "all"])
    b.add_argument("--limit", type=int, default=15)
    b.set_defaults(fn=cmd_sub)
    r = sp.add_parser("read")
    r.add_argument("post", help="帖子 URL 或 /r/x/comments/id/... 路径")
    r.add_argument("--sort", default="top", choices=["top", "best", "new", "controversial", "old"])
    r.add_argument("--comments", type=int, default=20, help="顶层讨论串数量（默认 20，含其楼中楼）")
    r.add_argument("--depth", type=int, default=2, help="显示几层（默认 2 = 顶层评论 + 一层回复）")
    r.add_argument("--more", type=int, default=0, help="向下滚动 N 次加载更多评论（每次约 2 秒）")
    r.set_defaults(fn=cmd_read)
    for p in (s, b, r):
        p.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        a.fn(a)
    finally:
        ob("close", timeout=30)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Strip noisy fields from JSON on stdin so platform results don't flood context.

Usage:  opencli douyin search "AI办公" -f json | python3 slim.py [--max-text N]

Drops media/avatar/cover/play URLs, tracking blobs and empty values; truncates
long strings (default 600 chars). Keeps ids, text, counts, dates and page URLs.
"""
import json
import re
import sys

DROP = re.compile(r"(avatar|cover|play_url|download|image_urls|_image_urls_json|images?$|"
                  r"thumbnail|music|round_head_img|profile_image|media_url|poster|"
                  r"xsec|token$|cursor|labels$|attributes$|bio$)", re.I)
KEEP_URL_KEYS = {"url", "share_url", "seller_url", "link", "article_url", "note_url"}


def slim(o, max_text):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k not in KEEP_URL_KEYS and DROP.search(k):
                continue
            v = slim(v, max_text)
            if v in (None, "", [], {}):
                continue
            out[k] = v
        return out
    if isinstance(o, list):
        return [slim(x, max_text) for x in o]
    if isinstance(o, str) and len(o) > max_text:
        return o[:max_text] + f"…(+{len(o) - max_text})"
    return o


def main():
    max_text = 600
    if "--max-text" in sys.argv:
        max_text = int(sys.argv[sys.argv.index("--max-text") + 1])
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.stdout.write(raw)  # not JSON (error text etc.) — pass through untouched
        return
    print(json.dumps(slim(data, max_text), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

#!/usr/bin/env bash
# One-shot status of every research channel. Read-only; safe to run any time.
# Prints one line per channel: OK / DOWN plus the recovery hint.
set -u
ok()   { printf '  %-22s OK    %s\n' "$1" "$2"; }
down() { printf '  %-22s DOWN  %s\n' "$1" "$2"; }

echo "social-intel channel check  ($(date '+%F %T'))"

if [ -f "$HOME/Library/LaunchAgents/com.xiaohongshu.mcp.plist.paused" ] || [ -f "$HOME/.config/social-intel/xhs.paused" ]; then
  printf "  %-22s PAUSED  %s\n" "小红书 (xhs-mcp)" "本机已暂停小红书通道；不要重启服务（恢复见 references/xiaohongshu.md）"
else
# 小红书 — xiaohongshu-mcp (LaunchAgent com.xiaohongshu.mcp, port 18060)
r=$(curl -s --noproxy '*' -m 30 http://localhost:18060/api/v1/login/status 2>/dev/null)
if echo "$r" | grep -q '"is_logged_in":true'; then
  ok "小红书 (xhs-mcp)" "$(echo "$r" | sed -E 's/.*"username":"([^"]*)".*/user=\1/')"
elif [ -n "$r" ]; then
  down "小红书 (xhs-mcp)" "service up but not logged in → 用户运行 ~/tools/xiaohongshu-mcp/xiaohongshu-login-darwin-arm64 扫码（研究号）"
else
  if [ -x "$HOME/tools/xiaohongshu-mcp/xiaohongshu-mcp-darwin-arm64" ]; then
    down "小红书 (xhs-mcp)" "service not responding → launchctl kickstart -k gui/\$(id -u)/com.xiaohongshu.mcp"
  else down "小红书 (xhs-mcp)" "not installed → 见 SETUP.md 第 2 节"; fi
fi
fi

# 闲鱼 — goofish-cli
if command -v goofish >/dev/null; then
  r=$(timeout 60 goofish auth status --format json 2>/dev/null || timeout 60 goofish auth status 2>/dev/null)
  if echo "$r" | grep -qiE '"valid": ?true|valid.*true|True'; then ok "闲鱼 (goofish)" "logged in"
  else down "闲鱼 (goofish)" "→ 让用户在终端运行: goofish auth login --qr"; fi
else down "闲鱼 (goofish)" "not installed → 见 SETUP.md 第 3 节"; fi

# OpenCLI-backed channels (Chrome browser bridge, user's own logins)
if command -v opencli >/dev/null; then
  if timeout 30 opencli doctor 2>/dev/null | grep -q '"extensionConnected":true'; then
    # --full does a real whoami request per site; the quick check only looks at cookies
    # and can say logged_in while the site is already throwing a login wall.
    # Full probes occasionally fail with browser errors ("Detached while handling
    # command"), so a site whose probe errors is retried once on its own.
    st=$(timeout 90 opencli auth status --site douyin,twitter,zhihu,bilibili --full --concurrency 1 --timeout 20 -f json 2>/dev/null)
    for site in douyin twitter zhihu bilibili; do
      row=$(echo "$st" | tr '}' '\n' | grep "\"site\":\"$site\"")
      if echo "$row" | grep -q '"status":"error"\|^$'; then
        row=$(timeout 40 opencli auth status --site "$site" --full --timeout 20 -f json 2>/dev/null)
      fi
      if echo "$row" | grep -q '"status":"logged_in"'; then ok "$site (opencli)" "logged in (full check)"
      elif echo "$row" | grep -q '"status":"error"'; then
        down "$site (opencli)" "探测出错（不一定是掉登录）→ 用到时再试；仍失败让用户在 Chrome 打开该站确认"
      else down "$site (opencli)" "→ opencli $site login（用户在 Chrome 里登录）"; fi
    done
    # Reddit: JSON API is network-blocked here, so probe the HTML path reddit.py uses.
    if timeout 60 "$(dirname "$0")/reddit.py" sub ClaudeAI --limit 1 2>/dev/null | grep -q 'reddit.com/r/'; then
      ok "Reddit (reddit.py)" "HTML pages readable"
    else down "Reddit (reddit.py)" "→ 确认 Chrome 已打开；若报 network-security 拦截，等几分钟或换网络出口"; fi
    # 公众号 article search goes through 腾讯元宝 (no tight rate limit).
    if timeout 60 opencli yuanbao whoami -f json 2>/dev/null | grep -q '"logged_in":true'; then
      ok "公众号搜索 (元宝)" "logged in"
    else down "公众号搜索 (元宝)" "→ 用户在 Chrome 打开 https://yuanbao.tencent.com 登录"; fi
    # 公众号后台 has a tight frequency limit, so it is only probed with --weixin.
    if [ "${1:-}" = "--weixin" ]; then
      if timeout 60 opencli weixin accounts AI --limit 1 -f json 2>/dev/null | grep -q '"ok":true'; then
        ok "公众号 (opencli weixin)" "公众号后台 session valid"
      else down "公众号 (opencli weixin)" "→ 登录失效则让用户在 Chrome 打开 https://mp.weixin.qq.com 扫码；若是 freq control 则等几分钟"; fi
    else
      printf "  %-22s SKIP  %s\n" "公众号后台 (备用)" "频率限制紧，默认不探测；需要时加 --weixin"
    fi
  else
    down "opencli bridge" "Chrome extension not connected → 打开 Chrome；opencli doctor 查看；没装扩展见 SETUP.md 第 4 节"
  fi
else down "opencli" "not installed → 见 SETUP.md 第 4 节"; fi

# X deep research — x-via-grokbot (Grok Bot quota; slow)
if [ -f "$HOME/x-via-grokbot/src/cli.ts" ]; then
  if timeout 60 node "$HOME/x-via-grokbot/src/cli.ts" doctor >/dev/null 2>&1; then ok "X (grokbot)" "doctor passed"
  else down "X (grokbot)" "→ node ~/x-via-grokbot/src/cli.ts doctor 查看详情"; fi
else down "X (grokbot)" "not installed（可选）→ 见 SETUP.md 第 5 节"; fi

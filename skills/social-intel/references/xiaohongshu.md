# 小红书

采用**双轨工作流**：先用官网「点点 ai」快速初筛与聚合正文，再用 `scripts/xhs.py` 深挖评论区、图文图片和原始链接。

## 通道 A：官网「点点 ai」（快速初筛，首选第一步）

- **入口**：`https://www.xiaohongshu.com/ai_chat`（走 ego-lite 后台任务空间，约 20–30 秒完成，不消耗 `xhs.py` 每日配额）。不要访问独立域名 `dots.ai`（网页端固定回复「请到小红书官网体验」）。
- **操作要点**：
  1. 每次新选题先点「新对话」（`button[aria-label="新对话"]`），避免旧对话串扰；
  2. 回答生成后（出现 `button[aria-label="复制回答"]`），点击顶部 `参考小红书与全网N篇内容`（`.xhs-spark-source-header`）或行内引用胶囊（`.xhs-ai-sentence-quote`），即可从右侧参考抽屉（`.xhs-sq-source-card`）提取被引用笔记的作者、标题、大段正文原话、日期与获赞数。
- **边界**：点点 ai 只给汇总与笔记正文片段，**没有评论区**，也没有直接的 `explore/<id>` 链接。拿到高频痛点和关键笔记标题后，挑最值得深挖的 2–3 条交给通道 B 看评论区原话。

## 通道 B：`scripts/xhs.py`（深挖评论区、图文与原始链接）

**底层**：本机 xiaohongshu-mcp 服务（LaunchAgent `com.xiaohongshu.mcp`，端口 18060），登录的是用户的**研究号**。
**首选**用 skill 自带的精简脚本（任何 agent 都能用 shell 调用）：

```bash
X=<本 skill 目录>/scripts/xhs.py
$X status
$X search "WorkBuddy 吐槽" --sort 最多评论 [--time 一周内] [--type 图文] [--limit 10]
$X detail <id> <token> [--replies] [--images /tmp/xhsimg]
```

- `search` 每行给出 `id` 和 `token`，原样传给 `detail`。token 有时效，过一段时间失效就重新搜。
- `--sort`：`最多评论` 找争议和痛点；`最多点赞`/`最多收藏` 找爆款和高价值内容；`最新` 加 `--time 一周内` 看当下动态。
- **账号安全限制（脚本强制）**：整机同一时间只发一个请求，其他调用自动排队；任意两次请求间隔随机 25–60 秒；
  每天最多 15 次 search、25 次 detail（`~/.cache/social-intel/xhs-usage.json` 记账）；评论只读首屏 10 条，不滚动加载。
  触发 `STOP` 就停：用已有证据作答或换平台，不要改环境变量、删记账文件来绕过。
  背景：小红书对并发和高频自动访问风控极严，多 agent 并行访问极易触发账号警告。
- `detail` 报 HTTP 500：多半是 token 过期或笔记不可见，重新 search 拿新 token；如果所有调用都 500，等 30 秒重试一次，再跑 `$X status`。
- **正文常在图片里**：`desc` 只有话题标签或一两句话时，加 `--images DIR` 把图片存下来，再用读图能力看（webp 格式）。

**不要用 MCP 工具**（`search_feeds`、`get_feed_detail` 等，宿主会加前缀，例如 `mcp__xiaohongshu-mcp__search_feeds`）：
返回里有大量头像和封面链接，一次搜索就超过 2 万字符；`get_feed_detail` 默认加载全部评论，一篇要几分钟。
只有脚本本身报错、且确认服务正常时，才临时用 MCP 工具兜底。

## 搜索技巧

- 用用户的原话造词：`XX 难用` `XX 避雷` `XX 值不值` `XX 怎么用` `XX 平替` `求推荐 XX` `XX 积分` `XX 会员`。
- 同一个产品试多种写法：大小写、简称、中英文。
- 搜索结果里的高评论帖往往是吐槽或争议帖，信息量最大。
- 评论区里高赞的「反驳」和「教程型回复」很有价值：它们说明了用户之间的认知差距。

## 坑

- **避免在多个网页端反复登录 `xiaohongshu-mcp` 同一个研究号**：同账号多端网页会话可能把 MCP 挤下线（如 `xhs.py` 突然掉登录优先排查这点）。
- OpenCLI 的 `opencli xiaohongshu ...` 走的是用户 Chrome 里的会话，目前**没有登录**（会遇到登录墙），不要用。
- 服务挂了：`launchctl kickstart -k gui/$(id -u)/com.xiaohongshu.mcp`；
  登录失效：让用户运行 `~/tools/xiaohongshu-mcp/xiaohongshu-login-darwin-arm64`，用研究号扫码。
- 偏差：用户以一二线城市、年轻人、女性居多，博主内容有「种草滤镜」。研究下沉市场或中小老板时，用抖音补充。

## 暂停 / 换新研究号恢复通道（只在用户要求时做）

暂停本机小红书通道：停掉服务并把 LaunchAgent 改名为 `.paused`（或 `mkdir -p ~/.config/social-intel && touch ~/.config/social-intel/xhs.paused`），`xhs.py` 和 `healthcheck.sh` 会自动拒绝访问。

换新研究号恢复：
1. 新号先在手机 App 上像正常人一样用几天（浏览、搜索、点赞），不要注册完立刻上自动化。
2. 用户在终端运行 `~/tools/xiaohongshu-mcp/xiaohongshu-login-darwin-arm64`，用**新号**扫码（会覆盖旧号的 cookies.json）。
3. 移除 `~/.config/social-intel/xhs.paused` 并恢复开机自启：`mv ~/Library/LaunchAgents/com.xiaohongshu.mcp.plist.paused ~/Library/LaunchAgents/com.xiaohongshu.mcp.plist && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.xiaohongshu.mcp.plist`
4. 跑 `<本 skill 目录>/scripts/healthcheck.sh` 确认 OK。
5. 头一周把每日上限再调低一半（`XHS_DAILY_SEARCH=8 XHS_DAILY_DETAIL=12`）。

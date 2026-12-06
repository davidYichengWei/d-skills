# 小红书

**通道**：本机 xiaohongshu-mcp 服务（LaunchAgent `com.xiaohongshu.mcp`，端口 18060），登录的是用户的**研究号**。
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

- **不要在任何网页端登录这个研究号**：同一账号只允许一个网页会话，会把 MCP 挤下线。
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

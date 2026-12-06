# social-intel 安装与首次连接

这份文档写给第一次在一台机器上配置 social-intel 的人（或替他配置的 agent）。
日常调研不需要读它；只有 `scripts/healthcheck.sh` 报某个渠道 **not installed / DOWN 且提示看 SETUP.md** 时才来这里。

**agent 能做的**：下载、安装、写配置、注册开机自启、跑验证。
**只能用户做的**：扫码 / 登录任何平台、在 Chrome 应用商店点安装扩展、在 Grok Bot App 里建 Routine、输入密钥。
遇到这些步骤，agent 停下来把操作写清楚交给用户，用户做完再继续。不要用接码平台注册账号。

全部免费，不用任何付费数据 API。只读调研用的都是用户自己的账号和浏览器登录态。

## 总览

| 渠道 | 依赖 | 用户需要做的一次性操作 |
|---|---|---|
| 小红书 | xiaohongshu-mcp 本地服务（开机自启，端口 18060） | 用**研究号**扫码登录 |
| 闲鱼 | goofish-cli（Python） | 扫码登录 |
| 抖音 / X / 知乎 / B站 / Reddit / 元宝 / 公众号后台 | OpenCLI + Chrome 扩展 | 安装扩展；在 Chrome 里登录这些网站 |
| X 深度综述（可选） | x-via-grokbot | 需要 Grok Bot 订阅；在 App 里建 Webhook Routine |

先装 0 和 1，其余渠道按需装：缺哪个，skill 就少哪个平台，其余照常工作。

---

## 0. 前提

- macOS（Apple 芯片已验证）。Linux / Windows 原理相同，但要换对应平台的二进制，开机自启也要换成 systemd / 计划任务。
- Google Chrome，日常使用的那个 profile 即可。
- Node.js ≥ 20.18（OpenCLI、grokbot 用）、Python ≥ 3.9（脚本用）、[uv](https://docs.astral.sh/uv/)（装 goofish-cli 用）。
- 如果终端设了 HTTP 代理：访问 GitHub 慢时，下载可以试 `curl --noproxy '*'`；本机服务（localhost）一律不要走代理，脚本已经处理好了。

## 1. 安装 skill 本身

从 `d-skills` 仓库安装后，脚本和参考文档都位于各 Agent 的 `skills/social-intel/` 目录内，命令一律按 `<本 skill 目录>/scripts/...` 相对定位，不绑定固定路径：

```bash
git clone https://github.com/davidYichengWei/d-skills ~/tools/d-skills
cd ~/tools/d-skills
./install.sh --only social-intel   # 或直接 ./install.sh 安装全部 skill
# 也可以用 npx skills add davidYichengWei/d-skills --skill social-intel
```

## 2. 小红书：xiaohongshu-mcp

开源项目 [xpzouying/xiaohongshu-mcp](https://github.com/xpzouying/xiaohongshu-mcp)（Go，Apache-2.0）。本机跑一个无头浏览器服务，
`scripts/xhs.py` 通过它的 HTTP API 读数据。

**账号**：用一个**专门的研究号**，不要用主号。一个手机号只能注册一个小红书号。
研究号登录给这个服务以后，**不要再在任何网页端登录它**（同一账号只允许一个网页会话，会把服务挤下线）。

```bash
mkdir -p ~/tools/xiaohongshu-mcp && cd ~/tools/xiaohongshu-mcp
V=v2.7.5   # 或 releases 页上的最新版本
for b in xiaohongshu-mcp xiaohongshu-login; do
  curl -L --fail -o $b-darwin-arm64 \
    https://github.com/xpzouying/xiaohongshu-mcp/releases/download/$V/$b-darwin-arm64
done
chmod +x xiaohongshu-*-darwin-arm64
xattr -d com.apple.quarantine xiaohongshu-*-darwin-arm64 2>/dev/null   # 否则 macOS 可能拦截运行
```

**首次登录（用户做）**：在终端运行 `~/tools/xiaohongshu-mcp/xiaohongshu-login-darwin-arm64`，会弹出二维码，用**研究号**的小红书 App 扫码。
登录态保存在同目录的 `cookies.json`。之后登录失效（healthcheck 报 not logged in）也是重新跑这一步。

**开机自启**（LaunchAgent，崩溃自动拉起）：

```bash
cat > ~/Library/LaunchAgents/com.xiaohongshu.mcp.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.xiaohongshu.mcp</string>
  <key>ProgramArguments</key><array><string>$HOME/tools/xiaohongshu-mcp/xiaohongshu-mcp-darwin-arm64</string></array>
  <key>WorkingDirectory</key><string>$HOME/tools/xiaohongshu-mcp</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/tools/xiaohongshu-mcp/mcp.log</string>
  <key>StandardErrorPath</key><string>$HOME/tools/xiaohongshu-mcp/mcp.log</string>
</dict></plist>
EOF
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.xiaohongshu.mcp.plist
```

注意服务必须在 `cookies.json` 所在目录启动（上面的 WorkingDirectory），否则读不到登录态。

**验证**：`<本 skill 目录>/scripts/xhs.py status` 返回 `"is_logged_in": true`。

**MCP 注册（可选）**：skill 只用 `xhs.py`，不需要 MCP。如果还想在其他场景直接用它的 MCP 工具，地址是 `http://localhost:18060/mcp`（HTTP 传输），
按用户的约定在四个 agent 里都注册。

## 3. 闲鱼：goofish-cli

```bash
uv tool install goofish-cli      # 提供 goofish、goofish-cli（MCP server）、goofish-mcp 三个命令，装在 ~/.local/bin
goofish --help
```

**首次登录（用户做）**：终端运行 `goofish auth login --qr`，用闲鱼 App 扫码。agent 不要自己调 `auth login`。

**验证**：`goofish auth status --format json` 显示 valid。

**MCP 注册（可选）**：命令是 `~/.local/bin/goofish-cli`（stdio）。它同时带写操作工具（发布、发消息），研究用途不需要注册。

## 4. OpenCLI + Chrome 扩展（抖音、X、知乎、B站、Reddit、元宝、公众号后台）

[OpenCLI](https://github.com/jackwener/opencli) 通过一个 Chrome 扩展借用 Chrome 里已有的登录态，自己不保存密码。

```bash
npm install -g @jackwener/opencli
```

**安装扩展（用户做）**：在 Chrome 打开 Chrome 应用商店的
[OpenCLI 扩展页](https://chromewebstore.google.com/detail/opencli/ildkmabpimmkaediidaifkhjpohdnifk) 点「添加至 Chrome」。

**验证桥接**：`opencli doctor` 输出里 `"extensionConnected": true`。Chrome 需要保持打开。

**在 Chrome 里登录各站（用户做）**：用日常的 Chrome，正常打开网站登录即可。按需登录：

| 渠道 | 登录哪里 | 备注 |
|---|---|---|
| 抖音 | douyin.com | |
| X | x.com | |
| 知乎 | zhihu.com | |
| B站 | bilibili.com | |
| Reddit | reddit.com | 不登录也能读大部分页面；Reddit 的 JSON 接口在部分网络出口会被 403，skill 用的是网页方式（`scripts/reddit.py`）|
| 公众号搜索 | yuanbao.tencent.com（腾讯元宝） | 用来搜公众号文章，`scripts/wxsearch.py` 依赖它 |
| 公众号后台（备用） | mp.weixin.qq.com | 需要一个公众号（免费个人订阅号即可），微信扫码；登录态几天就过期，限流很紧，只做兜底 |

**不要**在 Chrome 里登录小红书研究号（见第 2 节）。

**验证**：`opencli auth status --site douyin,twitter,zhihu,bilibili --full` 各站显示 `logged_in`；`opencli yuanbao whoami` 显示 `"logged_in": true`。

## 5. X 深度综述（可选）：x-via-grokbot

只在需要「让 Grok 综合 X 上的讨论」时才用；普通的 X 搜索走 OpenCLI（第 4 节）就够了。需要 Grok Bot 订阅。

```bash
git clone https://github.com/davidYichengWei/x-via-grokbot ~/x-via-grokbot
```

然后按仓库里的 `INSTALL.md` 逐步做。其中在 Grok Bot App 里创建 Webhook Routine、输入 webhook secret 需要用户本人操作。
它的 MCP server（`node ~/x-via-grokbot/src/server.ts`）按用户约定在四个 agent 里都注册。

**验证**：`node ~/x-via-grokbot/src/cli.ts doctor` 通过。

## 6. 最后：整体验证

```bash
bash <本 skill 目录>/scripts/healthcheck.sh            # 约 20–30 秒
bash <本 skill 目录>/scripts/healthcheck.sh --weixin   # 额外探测公众号后台（会占用一次限流额度）
```

每行 OK 即可用。DOWN 的行会给出恢复办法；没装的渠道会提示回到本文件对应的章节。

## 路径约定（换机器时检查）

| 路径 | 谁在用 |
|---|---|
| `<本 skill 目录>/scripts/` | `xhs.py`、`slim.py`、`wxsearch.py`、`reddit.py`、`healthcheck.sh` |
| `~/tools/xiaohongshu-mcp/` | 小红书服务二进制、`cookies.json`、日志；healthcheck 的恢复提示 |
| `~/Library/LaunchAgents/com.xiaohongshu.mcp.plist` | 小红书服务开机自启（改名加 `.paused` 或创建 `~/.config/social-intel/xhs.paused` 可本机暂停） |
| `localhost:18060` | 小红书服务端口（`xhs.py` 可用环境变量 `XHS_MCP_URL` 覆盖） |
| `~/.local/bin/goofish` | 闲鱼 CLI |
| `~/x-via-grokbot/` | Grok 综述（可选） |

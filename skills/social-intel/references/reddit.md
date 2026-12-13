# Reddit

默认用 ego-lite。**备用通道**：`scripts/reddit.py`。它在用户已登录的 Chrome 里打开 Reddit 的普通网页，再从页面里取数据（OpenCLI 浏览器桥）。

**为什么不用 `opencli reddit search/read/subreddit`**：这些命令走 Reddit 的 JSON 接口（`/search.json`、`/r/x/hot.json`、`/by_id`），
在当前网络出口下一律返回 403 `SECURITY_BLOCK`（"blocked by network security"）。重新登录没用，被拦的是网络，不是账号。
普通网页不受影响。`opencli reddit whoami` 能用，但它只能证明账号是登录的，不能证明数据读得到。

```bash
R=<本 skill 目录>/scripts/reddit.py
$R search '"T3 Code"' --sort top --time month --limit 10        # 全站搜帖子
$R search "credits running out" --sub ClaudeAI --sort comments    # 在某个 subreddit 里搜
$R sub LocalLLaMA --sort top --time week --limit 15               # 某版块的热门/最新
$R read <帖子 URL 或 /r/x/comments/id/...> [--comments 20] [--depth 2] [--sort top|controversial|new]
```

- 每次调用约 5–20 秒。每次调用开一个独立的浏览器会话，结束后自动关闭，可以并行。
- `read` 输出正文和评论树：默认取前 20 个顶层讨论串，每串带一层回复，按 `top` 排序。
  `--sort controversial` 适合找争议点；`--more N` 向下滚动 N 次，加载更多评论。
- 输出里的 ↑ 是净赞数（up − down），评论区的 ↑ 也是。

## 搜索技巧

- Reddit 搜索是模糊匹配，产品名要加引号：`'"T3 Code"'`，否则会混进大量无关的高赞帖。
- **优先在对的 subreddit 里搜**（`--sub`）。社区比关键词更能决定人群：
  - AI 编程：r/ClaudeAI、r/ChatGPTCoding、r/cursor、r/LocalLLaMA、r/singularity
  - 创业 / SaaS / 独立开发：r/SaaS、r/startups、r/Entrepreneur、r/indiehackers、r/sideproject
  - 办公 / 效率：r/productivity、r/Notion、r/ObsidianMD、r/sysadmin、r/msp
  - 某产品的官方或用户社区：先 `search` 产品名，看结果集中在哪个版块
- 找痛点用 `--sort comments` 或 `--sort top --time month`；看当下用 `--sort new` 或 `--time week`。
- 有用的英文用户说法：`"switched from" X`、`X alternative`、`X vs Y`、`X worth it`、`hate X`、`X pricing`、
  `X limits`、`cancel X`、`X refund`。

## 人群和偏差

- 以英语国家的开发者、技术从业者、重度互联网用户为主，男性偏多。对国内用户几乎没有代表性。
- 与 X 相比，Reddit 的长评论和楼中楼更多，有更多「我实际用了三个月」式的复盘；X 更快、更偏 KOL 和发布反应。
  做海外产品的口碑和替代品研究时，两者互补。
- 版主和社区规则会删帖；产品公司自己的员工和营销号也会出现在评论里，注意辨别。
- 只读：不评论、不投票、不订阅、不发帖（`opencli reddit comment/upvote/subscribe` 一律不用）。

## 故障

- 报 `network-security` 拦截页：等几分钟再试；仍然不行就是当前网络出口被封，告诉用户（换代理节点可以解决）。
- 页面提示登录：让用户在 Chrome 里登录 reddit.com，不要自己登录。
- 取不到结果（0 条）：可能是 Reddit 改了页面结构，用 `opencli browser --session x open <url>` 加 `eval` 检查 DOM。

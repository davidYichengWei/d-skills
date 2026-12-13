# X (Twitter)

默认用 ego-lite 检索和读帖。以下两条通道用于补充：

| | `opencli twitter`（用户 Chrome 里的 X 登录） | x-via-grokbot（用户的 Grok Bot） |
|---|---|---|
| 速度 | 秒级 | 1–5 分钟 |
| 成本 | 免费 | 消耗用户的 Grok 额度 |
| 输出 | 原始推文列表（文本、作者、互动数） | 综述答案 + 引用的源推文链接 |
| 适合 | 精确检索、看某人说了什么、读某条 thread、拉一批原话 | 开放式问题：「大家怎么看 X」「最近关于 Y 的讨论有哪些观点」 |

需要结构化检索时可用 OpenCLI；问题开放、需要大范围归纳时，再用 grokbot，并且把相关子问题合成**一个**详细的问题，不要拆成多次调用。

```bash
S=<本 skill 目录>/scripts/slim.py   # 可执行脚本，zsh/bash 都能直接 | $S
opencli twitter search "T3 Code" --limit 20 [--product live] [--from theo] [--exclude retweets] [--top-by-engagement 10] -f json | $S
opencli twitter thread <tweet-id> --limit 50 [--top-by-engagement 20] -f json | $S
opencli twitter tweets <user> ... / profile / trending        # 先看 opencli twitter <cmd> --help
```

grokbot：
- MCP 工具 `x_research`（宿主加前缀，例如 `mcp__x-via-grokbot__x_research`），参数：`query`、`since`/`until`、`language`、`max_posts`；
  返回 `run_id` 时用 `x_research_result` 继续等。
- CLI：`node ~/x-via-grokbot/src/cli.ts ask "<问题>" --wait 300 [--since YYYY-MM-DD] [--max-posts 20]`。

## 用法要点

- `--product live` = 最新；默认 `top`。`--top-by-engagement N` 会按互动重新排序，适合找最有影响力的观点。
- 中文 AI 圈也很活跃：可以用中文关键词，或者用 `language: zh`（grokbot）。
- 引用推文时，写明作者 handle、日期、互动数和链接。grokbot 返回的源推文链接要原样引用，不要编造。

## 偏差

X 上的人是开发者、创业者和尝鲜者，适合了解前沿和海外动态；不能代表国内大众用户。

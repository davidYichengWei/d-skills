# 补充渠道：知乎、B站（以及其他）

两者默认用 ego-lite。以下为 OpenCLI 备用方案，依赖 Chrome 的登录状态。

**知乎的 `AUTH_REQUIRED` 经常是假警报**：并发请求或风控时也会弹登录墙，实际登录态没丢。处理顺序：
1. `opencli auth status --site zhihu --full` 复核（约 4 秒，会真实请求一次个人信息）；
2. 显示 `logged_in` 就等 30 秒，重试一次；
3. 仍失败就跳过知乎，在报告里写明「知乎未覆盖」，不要反复重试，也不要自己去登录。
同一时间只让一个 agent 访问知乎。

```bash
S=<本 skill 目录>/scripts/slim.py   # 可执行脚本，zsh/bash 都能直接 | $S
# 知乎：长篇使用复盘、行业讨论、「如何评价 XX」
opencli zhihu search "如何评价 WorkBuddy" --type question --limit 10 -f json | $S
opencli zhihu question <question-id> ... -f json | $S       # 问题下的回答（先 --help）
opencli zhihu answer-comments <answer-id> ... -f json | $S

# B站：教程类视频；评论和弹幕能精确反映「卡在哪一步」
opencli bilibili search "WorkBuddy 教程" ... -f json | $S
opencli bilibili comments <bvid> --limit 30 -f json | $S
opencli bilibili subtitle <bvid> -f json | $S               # 字幕 = 视频内容的文本版
```

什么时候用：
- **知乎**：要深度复盘、理性对比，或者某个问题的高赞回答代表了「主流认知」时。
- **B站**：研究「学习成本」「卡在哪一步」，或者年轻人和学生群体时。

其他 OpenCLI 站点（`opencli list` 查看全部 171 个）：例如 `smzdm`（什么值得买，消费决策）、`maimai`（脉脉，职场）、
`jike`（即刻，AI 圈，注意 builder 偏差）、`taobao`/`jd`/`pinduoduo`/`1688`（电商，多数未登录）、`weibo`（未登录）。
用之前先跑 `opencli auth status` 看是否已登录；未登录就告诉用户，不要自己登录。

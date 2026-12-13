# 抖音

默认用 ego-lite。**备用通道**：OpenCLI，借用户 Chrome 里已登录的抖音会话（需要 Chrome 开着，OpenCLI 扩展已连接）。
输出用 `slim.py` 过滤，否则视频播放地址会占满上下文。

```bash
S=<本 skill 目录>/scripts/slim.py   # 可执行脚本，zsh/bash 都能直接 | $S
opencli douyin search "AI办公 智能体" --limit 15 -f json | $S        # 关键词搜视频
opencli douyin detail <视频URL或ID> -f json | $S                      # 真实的赞/评/藏/转、发布时间、作者 sec_uid
opencli douyin user-videos <author_sec_uid> --limit 10 --comment_limit 10 -f json | $S   # 作者近期视频 + 每条热评
opencli douyin hashtag ...                                             # 话题、热点词（先看 --help）
```

## 用法要点

- `search` 返回的 `plays`/`comments`/`shares` 常常是 0，**不可信**。要判断热度，对候选视频跑 `detail` 拿真实数据。
- 没有「按单条视频拉评论」的命令。要看评论：先用 `detail` 拿到 `author_sec_uid`，再用 `user-videos` 拉该作者近期视频的热评（每条最多 10 条）。
- 抖音搜索结果偏营销号和卖课账号。这本身就是信号：**卖课、带货在卖什么**，说明有人在为这件事付钱或被收割。
- 适合回答：大众层面的热度与叙事、下沉市场和中小老板关心什么、哪类教程能爆（看收藏/点赞比）。

## 坑

- 需要 Chrome 运行。`opencli doctor` 显示 `extensionConnected:false` 时，让用户打开 Chrome。
- 登录失效：让用户运行 `opencli douyin login`，在 Chrome 里登录。
- 只读：`publish`、`draft`、`delete`、`update` 都是写操作，研究任务里不要用。

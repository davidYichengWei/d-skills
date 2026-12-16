# 闲鱼

**通道**：goofish-cli（用户已登录，账号是用户本人的闲鱼）。CLI 和 MCP（`goofish` server）是同一套能力。

```bash
goofish search items "AI 做PPT 代做" --limit 20 [--pages 2] --format json
goofish item view <item_id> --format json      # 想要数、浏览数、收藏数、类目、卖家回复率
```

MCP 等价工具：`search_items`、`item_view`（宿主加前缀，例如 `mcp__goofish__search_items`）。

## 为什么闲鱼重要

闲鱼是**付费信号**最直接的地方：有人愿意花钱请别人替他做某件事，或者购买某种虚拟商品/次数/会员，
说明这个需求是真的，而且自己做不了或嫌麻烦。

可读的信号：
- `search items` 的 `reported_match_count`：这类商品的供给有多少（竞争程度）。
- 每个商品的 `extra`/`labels`：「N人想要」、降价记录。
- `item view`：`want_count`（想要）、`browse_count`（浏览）、`collect_count`（收藏）、`category`（平台类目，
  例如「AI办公工具/服务」）、`reply_ratio_24h`。想要/浏览比可以粗略反映转化意愿。
- 标题和描述里卖家怎么写卖点、怎么定价、怎么写售后条款：这就是**市场教育过的需求语言**。

## 搜索技巧

- `XX 代做` `XX 会员` `XX 次数` `XX 教程` `XX 模板` `XX 账号`：分别对应服务、权益、资料、账号这几类需求。
- 对头部几个商品跑 `item view` 拿想要数和浏览数，不要只看搜索列表。
- 比较同一需求的不同价位，看哪个价位的「想要」最多。

## 坑与边界

- 只读。上架、回消息、删除等运营动作交给 `goofish-*` 系列 skill，并且需要用户确认。
- `auth_status` 失效时，让用户在终端运行 `goofish auth login --qr`，不要自己调 `auth_login`。
- `goofish search items` / `item view` 默认拉起本机有头 Chrome（会弹窗）。**不要为了后台静默强加 `GOOFISH_HEADLESS=1`**，闲鱼会直接拦截为「非法访问」；需要全程后台查询时，改用 ego-lite 后台任务空间（真实有头浏览器）或 Docker 虚拟桌面沙箱（`GOOFISH_DESKTOP_SANDBOX=1`）。
- 闲鱼上能看到的只是「能被交易的需求」，无法反映不愿付费的大众需求。

# 国内垂类与补充渠道

公开搜索引擎几乎拿不到这些平台的实时讨论、小组贴、评论区和差评。按需选用，避免每次全开。

## 一、知乎 / B站（默认 ego-lite，OpenCLI 备用）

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

---

## 二、已实测免登录可用的国内垂类渠道

### 1. App Store 差评（纯 HTTP 官方 API，零风控）

适合挖「现有软件/竞品哪里让付费用户最痛、更新改烂了什么、缺什么刚需功能」。公开 web 搜索几乎不收录 App Store 实时差评。换 `country=us` / `/us/rss/...` 可直接查美区。

```bash
# ① 按品类/产品名搜 App ID（country=cn / us）
curl -sG "https://itunes.apple.com/search" --data-urlencode "term=记账" -d "country=cn&entity=software&limit=5"

# ② 拉最新 50 条用户评论（page=1..10 最多 500 条），过滤 1–2★ 差评
curl -s "https://itunes.apple.com/cn/rss/customerreviews/page=1/id=<trackId>/sortby=mostrecent/json"
```

### 2. V2EX（纯 HTTP JSON API，绕过网页 Cloudflare）

适合挖国内开发者/独立开发/效率工具买家的需求、吐槽与求助（`/go/ideas`、`/go/create`、`/go/qna`）。注意浏览器直开网页容易撞 Cloudflare 质询，优先直接走纯 HTTP JSON：

```bash
# ① 全文搜索帖子（sov2ex，实时索引）
curl -sG "https://www.sov2ex.com/api/search" --data-urlencode "q=独立开发 变现" -d "size=10&sort=created"

# ② 热门 / 节点帖子（node_name=create | ideas | qna | programmer）
curl -s "https://www.v2ex.com/api/topics/hot.json"
curl -s "https://www.v2ex.com/api/topics/show.json?node_name=create"

# ③ 单帖正文 + 全量回复
curl -s "https://www.v2ex.com/api/topics/show.json?id=<topic_id>"
curl -s "https://www.v2ex.com/api/replies/show.json?topic_id=<topic_id>"
```

### 3. 微博（`ego-lite` 访问 `m.weibo.cn` 同源接口，免登录）

适合抓大众实时吐槽、情绪宣泄、职场/学习/生活刚需痛点。桌面端 `s.weibo.com` 强制登录，纯 HTTP 调 `m.weibo.cn` 会 432；但用 **ego-lite 后台打开 `https://m.weibo.cn/search?containerid=100103type%3D1%26q%3D<关键词>` 后在页面内同源 `fetch`**，免登录即可拿到搜索结果、互动数和热评：

```js
// 在 ego-lite 已打开 m.weibo.cn 页面内 page.evaluate 执行
const r = await fetch("/api/container/getIndex?containerid=" + encodeURIComponent("100103type=1&q=AI PPT 吐槽"));
const cards = (await r.json()).data?.cards?.flatMap(c => c.card_group || [c]).filter(c => c.mblog) || [];
// 单条微博热评：
const cr = await fetch(`/comments/hotflow?id=${mblog.id}&mid=${mblog.mid}&max_id_type=0`);
```

### 4. 豆瓣小组（`ego-lite` 后台免登录）

适合抓细分生活、消费、职场、兴趣垂类人群的深度讨论（补足小红书博主滤镜）。搜索务必加 `sort=relevance`（默认按时间排序噪声大）：

- 搜索：`https://www.douban.com/group/search?cat=1013&sort=relevance&q=<关键词>`
- 帖子链接：`a[href*='/group/topic/']`，点开后直接读正文（`.topic-richtext, .topic-content`）与评论（`#comments .reply-content, .reply-doc p`）。

### 5. 虎扑社区 & 掘金（`ego-lite` 后台免登录）

- **虎扑**（男性用户、数码、职场、汽车、消费决策，与小红书人群互补）：
  `https://bbs.hupu.com/search?q=<关键词>&topicId=&sortby=general&page=1` → 打开 `bbs.hupu.com/<id>.html` 读主楼与亮评。
- **掘金**（国内程序员、独立开发复盘与工具选型）：
  `https://juejin.cn/search?query=<关键词>` → 打开 `/post/<id>` 读正文与评论。

---

## 三、已实测登录可用的高价值围墙花园（`ego-lite` 后台）

以下三个平台已在 `ego-lite` 中登录并实测可用。统一走 `ego-lite` 独立后台空间只读访问，**遇到滑块/验证码/登录墙立刻停止并提醒用户，不硬闯、不切 headless**。

### 1. 淘宝 / 天猫（付费规模 + 买家真实追评/问大家）

适合验证「某个需求是否已经跑出规模化付费市场（客单价、付款人数、回头客）」，以及挖真实付费买家的评价痛点与售前顾虑（「问大家」）。

- **搜索**：`https://s.taobao.com/search?q=<关键词>`
  - 提取商品卡片（`a[href*='item.taobao.com/item.htm'], a[href*='detail.tmall.com/item.htm']` 及其父级卡片文本），可得标题、价格、付款人数、评价标签、店铺名与商品链接。
- **详情 + 评价 + 问大家**：打开具体 `detail.tmall.com/item.htm?id=<id>` 或 `item.taobao.com/item.htm?id=<id>`，读取「用户评价」标签统计、买家真实长评与「问大家」。
- **风控注意**：阿里系反爬较严，单次任务控制低频慢读（≤5 次搜索、≤5 个详情页），不要并发猛刷。

### 2. 即刻（国内 AI / 独立开发 / 产品圈一手动态）

适合跟踪国内 builder、独立开发者和早期尝鲜者的项目发布、复盘与圈内讨论（搜索引擎完全不收录；注意其 builder 偏差，不代表大众用户）。

- **搜索**：`https://web.okjike.com/search?q=<关键词>`
  - 页面直接返回「主题（含关注人数，链接 `/topic/<id>`）」「用户（`/u/<id>`）」「动态」正文与互动数；动态卡片本身多由点击触发跳转（无直接 `a[href*='/originalPost/']`），需要看评论或原文链接时点击对应动态或进入相关主题页读取。

### 3. 雪球（行业 / 商业模式 / 公司深度讨论与评论）

适合看细分行业、SaaS/消费品公司商业模式与渠道/从业者复盘（少软文滤镜）。

- 在 `ego-lite` 打开 `https://xueqiu.com/` 后，可直接通过同源 `fetch` 拿结构化 JSON：
  - **搜索讨论**：`/query/v1/search/status.json?sortId=1&q=<关键词>&count=10&page=1`（返回正文、作者、`like_count`、`reply_count`、帖子相对路径 `target` → `https://xueqiu.com<target>`）。
  - **拉帖子评论**：`/statuses/comments.json?id=<statusId>&count=10&page=1&reply=true&asc=false&type=status`。

---

## 四、其他需登录的国内渠道（当前未登录，按需再补）

以下平台当前均未登录，**不要自己跑登录命令**；若调研方向强依赖这些圈层，请用户按需登录对应站点后再用：

- **脉脉**（`maimai.cn` / `opencli maimai`）：职场、B 端与企业内部真实吐槽。
- **LINUX DO**（`linux.do`）：AI/开发/效率工具重度极客社区（搜索接口 403 且高频 Cloudflare 质询，需登录）。
- **其他**：`zsxq`（知识星球）、`xiaoyuzhou`（小宇宙，已知单集/节目 ID 时可用 `opencli xiaoyuzhou episode/podcast`）、`1688`/`jd`/`pinduoduo`/`dianping`（供应链、电商与本地生活，均未登录）。用 OpenCLI 站点前先跑 `opencli auth status` 确认状态。

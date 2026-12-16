# 微信公众号

搜索引擎几乎不收录公众号，搜狗微信搜索也已失效（实测返回空白页）。现在有两条通道：

| | **A. 元宝搜索（首选）** | **B. 公众号后台（备用）** |
|---|---|---|
| 能做什么 | 按关键词搜全网公众号文章 | 按名字找号 → 翻这个号的历史文章 |
| 依赖 | 用户 Chrome 里登录的腾讯元宝（脚本全程 `--window background`，自动等待检索完成） | 用户 Chrome 里登录的公众号后台（mp.weixin.qq.com） |
| 速度 | 每次约 30–90 秒（含联网检索与流式等待） | 秒级 |
| 限流 | 实测连续 5 次没有被限 | **很紧**：连续 4–5 次就触发 `freq control` |
| 适合 | 主题调研：「某类人怎么用 X」「X 的吐槽」 | 已知某个号，想看它的全部文章 |

读正文统一用 `opencli weixin download`，它不走后台，**不受限流影响**。

## A. 元宝搜索 → 下载原文

```bash
W=<本 skill 目录>/scripts/wxsearch.py
$W "体制内用 AI 写材料的真实体验和吐槽" --n 8 --window 最近三个月
# → 元宝列出的标题/公众号/日期/一句话摘要 + 一组原文链接
opencli weixin download --url "<链接>" --output /tmp/wx --download-images false
# → /tmp/wx/<标题>/<标题>.md
```

**元宝只是搜索引擎，不是信源。** 它的一句话摘要可能概括错，结论必须来自下载下来的原文。

已知问题：
- 链接是元宝「抄写」出来的，长签名偶尔会抄错。脚本已经要求元宝把链接放进代码块，但实测仍约 **1/5 的链接下载失败**
  （`status: failed — no title`）。失败的那篇用下面的兜底办法：
  1. 再问一次元宝，只问这一篇：`$W "《<标题>》 公众号：<公众号名> 的原文链接" --n 1`；
  2. 还不行就走通道 B：`opencli weixin accounts "<公众号名>"` 拿 fakeid → `opencli weixin articles <fakeid> --query "<标题关键词>"` 拿永久链接。
- `__biz=...&mid=...&sn=...` 格式的链接是永久链接，最可靠；`src=11&timestamp=...&signature=...` 格式的是临时链接，最好在拿到后尽快下载。
- 元宝不知道的、太新的或冷门的文章搜不到。没结果时换几种说法（人群词、产品名、场景词）再试。
- 登录失效（报 `AUTH_REQUIRED`）：让用户在 Chrome 打开 https://yuanbao.tencent.com 重新登录。

## B. 公众号后台

```bash
S=<本 skill 目录>/scripts/slim.py
opencli weixin accounts "AI 办公" --limit 10 -f json | $S                       # 按关键词找公众号 → fakeid、名称、简介
opencli weixin articles <fakeid> --query "WorkBuddy" --limit 20 -f json | $S    # 某号的历史文章（永久链接），可按标题过滤
```

- **整个任务 ≤6 次调用。** 实测连续 4–5 次就返回 `ret=200013: freq control`，要等几分钟到几十分钟才恢复。
  遇到限流就停，告诉用户哪些号还没翻，不要重试。
- 登录态几天就过期，失效时让用户在 Chrome 打开 https://mp.weixin.qq.com 扫码。
- `create-draft` 是写操作，研究任务里不用。

## 用法要点

- 适合回答：行业深度分析、垂类人群（体制内写材料、老师做课件、财务）的真实工作方式、KOL 的观点和叙事、产品横评。
- 公众号是「说」这一层的信号，基本是创作者视角，而且很多作者本身在卖课、做导购。引用时注明作者立场。
- 文章末尾的留言区目前拿不到。

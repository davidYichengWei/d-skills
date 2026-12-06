# d-skills

> A curated collection of **34 battle-tested Agent Skills** for multi-model orchestration, high-taste engineering, TLA+ formal verification, UI/UX calibration, code archeology, technical writing, and real-world research — compatible with **Claude Code**, **Codex**, **Antigravity**, and **Cursor**.

一套经过大量真实工程与调研打磨的 **34 个 Agent Skills**，覆盖 T3 多模型协作编排、单 Agent 工程品味底座、TLA+ 形式化验证、界面品味与黑盒体验走查、代码考古、技术写作、社媒一手调研以及高频交互手势，开箱适配 **Claude Code、Codex、Antigravity、Cursor**。

---

## 快速安装 / Quick Install

### 方式一：一键同步到四端 Agent（推荐）

```bash
git clone https://github.com/davidYichengWei/d-skills.git ~/tools/d-skills
cd ~/tools/d-skills
./install.sh
```

安装目标目录（每个目录维护独立的 `.d-skills-manifest.json`，只清理 `d-skills` 自己管理的技能，**绝不触碰**你从其他来源安装的 skill）：
- **Claude Code**：`~/.claude/skills/`
- **Codex**：`~/.codex/skills/`
- **Antigravity**：`~/.gemini/config/skills/`
- **Cursor**：`~/.cursor/skills/`

常用选项：

```bash
./install.sh --agents claude,codex                 # 只装到指定 Agent
./install.sh --only t-mode,why,blast-radius        # 只装指定 skill
./install.sh --exclude social-intel                # 排除某个 skill（如无桌面环境的 Linux 服务器）
./install.sh --force                               # 覆盖并接管同名存量 skill
./install.sh --dry-run                             # 预览将要安装/清理的内容
./install.sh --uninstall                           # 仅卸载由 d-skills 管理的 skill
```

### 方式二：通过 `npx skills` 安装

仓库遵循标准的 `skills/<name>/SKILL.md` 布局，支持直接按需拉取全部或单个 skill：

```bash
npx skills add davidYichengWei/d-skills
npx skills add davidYichengWei/d-skills --skill t-mode
```

---

## 技能总览（34 个）

### 1. T3 多模型协作与控制面编排（6 个）

面向 [T3 Code](https://github.com/pingdotgg/t3code) 跨模型编排场景（支持 Claude / Codex / Gemini 等异构模型按产物分工、议事质证、Proof 实证打假与隔离 worktree 并发；`d-mode` / `dispatch` / `t3-council` / `t3-impl` / `t3-verify` 及其子 agent 默认自动挂载 [`t-mode/references/principles.md`](skills/t-mode/references/principles.md) 的 10 条工程品味原则）：

| Skill | 作用 |
|---|---|
| [`t3-setup`](skills/t3-setup/SKILL.md) | 生成/校验 `~/.config/t3-collab/config.json`，配置各厂商 `standard` / `heavy` 档位与默认分工 |
| [`t3-council`](skills/t3-council/SKILL.md) | 多模型并行只读议事与疑难会诊；首轮独立发散，有实质分歧时条件触发第 2 轮匿名交叉质证 |
| [`t3-impl`](skills/t3-impl/SKILL.md) | 按产物类型（代码 / UI / prompt）委派实现模型落地，混合任务锁契约并行，主控亲审 diff 并验测 |
| [`t3-verify`](skills/t3-verify/SKILL.md) | 先立 Proof 证据包，再派全员异构模型并行审 Proof 漏洞与轻量实证打假 |
| [`d-mode`](skills/d-mode/SKILL.md) | T3 多模型协作总入口，串联 `council → impl → verify → ship/PR → correct` 自主推进到底 |
| [`dispatch`](skills/dispatch/SKILL.md) | 持久化控制面编排模式：主会话不写代码，用独立 worktree 并发调度多任务并经 Merge Train 串行合入 |

### 2. 高品味工程与 Agent 元能力（9 个）

不依赖 T3 Code，任意单 Agent（Claude Code / Codex / Cursor / Antigravity）开箱即用：

| Skill | 作用 |
|---|---|
| [`t-mode`](skills/t-mode/SKILL.md) | 单 Agent 高品味工程执行底座：10 条工程品味与决策原则（减法阶梯、根因修复、先拆共享后加锁、连败攻击前提、数字归因等）+ 自主推进红线 |
| [`formal-verification`](skills/formal-verification/SKILL.md) | 用 TLA+（TLC）穷举并发/分布式协议交错找反例；自带跨平台 `scripts/fv.py`（支持 macOS/Linux，覆盖 C++/Go/Python/TS/JS/Rust 函数、Markdown spec 及整文件哈希防漂移） |
| [`blast-radius`](skills/blast-radius/SKILL.md) | 越过 `grep` 边界评估改动影响面与隐式契约，或按证据阶梯核实 CR 意见在生产配置下是否可达 |
| [`correct`](skills/correct/SKILL.md) | 纠正 Agent 犯错与环境摩擦：按「代码 → 检查拦截 → 测试 → 脚本工具 → skill 说明 → 知识库」从高到低立项修复 |
| [`harness-authoring`](skills/harness-authoring/SKILL.md) | 编写与评审 skill、`CLAUDE.md`/`AGENTS.md`、rules 与 agent 工具的判据（区分会过期与不会过期的内容） |
| [`rethink`](skills/rethink/SKILL.md) | 第一性原理系统重审：先质疑问题真伪，再从零重想架构与流程，最后回撞基线给演进/裁剪建议（全程只读） |
| [`gardening`](skills/gardening/SKILL.md) | 对指定仓库做一轮除草：找出写进代码里会反复长回来的坏样板，拔掉并固化为规则/检查 |
| [`triage`](skills/triage/SKILL.md) | 线上/页面/任务异常的只读现场取证，严格按「发生了什么 / 是否符合预期 / 根因层 / 最小修法」汇报，不动现场 |
| [`ship`](skills/ship/SKILL.md) | 仅提交并推送当前 Agent 自己产生的改动（保留他人/无关改动），并按仓库约定执行安装与收尾 |

### 3. 代码理解、考古与真实浏览器验证（5 个）

| Skill | 作用 |
|---|---|
| [`how`](skills/how/SKILL.md) | 资深工程师视角探索代码库，回答「X 是怎么工作的」，建立可操作的心智模型 |
| [`why`](skills/why/SKILL.md) | 从 `git blame/log` 与关联的 GitHub PR/Issue、GitLab MR 考证一段代码为什么写成这样，按证据强度分级并给出改动约束 |
| [`what-changed`](skills/what-changed/SKILL.md) | 带用户逐文件走一遍代码改动：改了什么、为什么改、是否都必要 |
| [`show-me`](skills/show-me/SKILL.md) | 用精炼图表、代码结构草图和聚焦 HTML 可视化讲清当前概念或机制 |
| [`ui-verify`](skills/ui-verify/SKILL.md) | 为数据驱动的 Web 控制台或交互应用创建并维护项目级真实浏览器验证技能（`.agents/skills/verify-<app>/`） |

### 4. 界面品味、技术写作与教学（5 个）

| Skill | 作用 |
|---|---|
| [`uiux-taste`](skills/uiux-taste/SKILL.md) | Web / IM 机器人 / CLI 界面品味准则、信息密度与用色预算、Fresh-Context 黑盒体验走查与 4 套风格参考样张（[风格 demo](skills/uiux-taste/assets/style-demo/)），含可自行 fork 校准的判例库 |
| [`made-to-stick`](skills/made-to-stick/SKILL.md) | 按《Made to Stick》原则打磨分享、演讲与说服材料，让听众记得住、能转述、愿行动 |
| [`technical-writing`](skills/technical-writing/SKILL.md) | 面向读者的技术写作（设计文档、PR 描述、性能报告、故障复盘、Runbook），去 AI 腔、口径与分母严谨 |
| [`technical-article-writing`](skills/technical-article-writing/SKILL.md) | 把工程实践提炼成深度技术文章，涵盖立意校准、结构迭代与互动图表配图节奏 |
| [`teach`](skills/teach/SKILL.md) | 在当前工作区里以交互式练习教授一项新技能或概念 |

### 5. 真实世界信息调研（1 个）

| Skill | 作用 |
|---|---|
| [`social-intel`](skills/social-intel/SKILL.md) | 跨平台收集真实用户声音、痛点与付费信号（小红书、抖音、闲鱼、公众号、X、Reddit、知乎/B 站），自带上下文精简脚本、健康检查与账号风控限流门禁；首次搭建见 [`SETUP.md`](skills/social-intel/SETUP.md) |

### 6. 高频交互手势（Workflow Shortcuts，8 个）

| Skill | 作用 |
|---|---|
| [`grill`](skills/grill/SKILL.md) | 决策树式穷尽追问，先自查事实再逐题向用户对齐未决分叉（跨 4 端 Agent 通用） |
| [`align`](skills/align/SKILL.md) | 动手前复述目标与问题边界，确认理解没偏 |
| [`go`](skills/go/SKILL.md) | 同意上一条回复里的推荐方案，直接执行并只汇报结果 |
| [`left`](skills/left/SKILL.md) | 回顾当前对话，列出没做完、被遗漏或值得补的事 |
| [`wait-what`](skills/wait-what/SKILL.md) | 把上一条没讲明白的输出换一种更清楚的方式重讲一遍 |
| [`handoff`](skills/handoff/SKILL.md) | 将当前长会话压缩成结构化交接文档，交给下一个 Agent 无缝接手 |
| [`side-task`](skills/side-task/SKILL.md) | 主线任务中顺手修一个旁路小问题并把结果汇回当前会话 |
| [`i-have-adhd`](skills/i-have-adhd/SKILL.md) | 面向 ADHD 读者的输出塑形：下一步动作前置、编号清晰、跨轮重述状态、抑制跑题 |

---

## 本地测试与安全门禁

```bash
python3 -m unittest discover -s tests -v   # 验证安装器、manifest 隔离与 fv.py 多语言指纹
python3 scripts/audit_public.py            # 公开发布脱敏扫描（0 违例通过）
```

## License

[MIT](LICENSE)

# d-skills

> A curated collection of **35 battle-tested Agent Skills** organized into **7 modular groups** — covering high-taste engineering, T3 multi-model orchestration, TLA+ formal verification, code archeology, UI/UX calibration, technical writing, workflow shortcuts, and real-world research — compatible with **Claude Code**, **Codex**, **Antigravity**, and **Cursor**.

一套经过大量真实工程与调研打磨的 **35 个 Agent Skills**，按装机场景拆为 **7 个可选分组**（见单一事实源 [`catalog.json`](catalog.json)），支持按组、按单个 skill 或通过本地配置文件选择性同步，开箱适配 **Claude Code、Codex、Antigravity、Cursor**，纯文件同步、零侵入全局配置或 hook。

---

## 快速安装 / Quick Install

### 方式一：交互向导 / 一键同步到多端 Agent（推荐）

```bash
git clone https://github.com/davidYichengWei/d-skills.git ~/tools/d-skills
cd ~/tools/d-skills
./install.sh            # 首次在终端运行自动进入 3 步交互向导；之后复用已保存配置静默同步
```

首次交互向导会：
1. **自动探测本机已安装的 Agent**（Claude Code / Codex / Antigravity / Cursor）并预勾选，不污染未安装 Agent 的目录；
2. **按场景选技能范围**（推荐开发套装——检测到 T3 Code 时自动纳入 `t3` 组 / 全量 7 组 / 自定义分组并可选单项微调）；
3. **展示安装摘要、冲突与清理提醒**，确认后同步并保存配置到 `~/.config/d-skills/config.json`。

安装目标目录（每个目录维护独立的 `.d-skills-manifest.json`，改小清单重跑会自动清理不再选中的 `d-skills` 技能，**绝不触碰**你从其他来源安装的 skill）：
- **Claude Code**：`~/.claude/skills/`
- **Codex**：`~/.codex/skills/`
- **Antigravity**：`~/.gemini/config/skills/`
- **Cursor**：`~/.cursor/skills/`

### 选择性安装、配置文件与非交互用法

```bash
./install.sh -i                                    # 重新打开交互向导（自动带入当前配置）
./install.sh --list                                # 按 7 个分组浏览全部 35 个 skill
./install.sh --update                              # 一键 git pull --ff-only 并按已保存配置重装（零 hook 侵入）
./install.sh -y                                    # 跳过交互向导，按默认或已有配置直接执行（脚本/CI 适用）

# 按分组 / 单项命令行安装，并保存为本机默认配置（~/.config/d-skills/config.json）
./install.sh --group core,code-intel,shortcuts --include uiux-taste --exclude formal-verification --save-config

# 其他常用选项
./install.sh --agents claude,codex                 # 只装到指定 Agent
./install.sh --only t-mode,why,blast-radius        # 只装精确指定的单个 skill
./install.sh --config ./my-skills.json             # 使用指定路径的配置文件
./install.sh --no-config --dry-run                 # 忽略本机默认配置并预览安装计划
./install.sh --force                               # 覆盖并接管同名存量 skill
./install.sh --uninstall                           # 仅卸载由 d-skills 管理的 skill
```

本地配置文件格式见 [`config.example.json`](config.example.json)（结算规则：`最终安装 = (groups 展开 ∪ include) - exclude`；`groups` 写 `["*"]` 表示全部分组）：

```json
{
  "agents": ["claude", "codex", "antigravity", "cursor"],
  "groups": ["core", "code-intel", "shortcuts"],
  "include": ["uiux-taste"],
  "exclude": ["formal-verification"]
}
```

### 方式二：通过 `npx skills` 安装

仓库保持标准的 `skills/<name>/SKILL.md` 一级平铺布局，支持直接按需拉取全部或单个 skill：

```bash
npx skills add davidYichengWei/d-skills
npx skills add davidYichengWei/d-skills --skill t-mode
```

---

## 技能总览（7 组，共 35 个）

分组清单定义在 [`catalog.json`](catalog.json)，`./install.sh --group <分组 ID>` 可按需选装。

| 分组 ID | 分组名 | 数量 | 适用场景 / 依赖 |
|---|---|---|---|
| `core` | 工程核心 | 9 | 任意单 Agent 写代码、排障、代码治理、提交流程与 TLA+ 验证（零特殊依赖） |
| `t3` | T3 多模型编排 | 6 | 面向 T3 Code 的跨模型议事、实现、打假与控制面并发（搭配 `core` 效果最全） |
| `code-intel` | 代码理解与讲解 | 4 | 读陌生代码、查 PR/commit 动机、逐文件看 diff、可视化讲解 |
| `ui` | 界面审美与验证 | 2 | Web / IM 卡片 / CLI 界面品味准则、风格样张与真实浏览器黑盒走查 |
| `writing` | 写作与教学 | 4 | 技术文档、深度技术文章、演讲表达打磨与交互式教学 |
| `shortcuts` | 对话手势与节奏 | 9 | 极短斜杠命令，用于穷尽澄清、对齐边界、控制推进节奏与交接上下文 |
| `research` | 社媒一手调研 | 1 | 跨平台社媒一手声音收集（依赖本机桌面采集工具，纯服务器可不装） |

### 1. `core` — 工程核心（9 个）

不依赖 T3 Code，任意单 Agent（Claude Code / Codex / Cursor / Antigravity）开箱即用：

| Skill | 作用 |
|---|---|
| [`t-mode`](skills/t-mode/SKILL.md) | 单 Agent 高品味工程执行底座：10 条工程品味与决策原则（抽离至 [`references/principles.md`](skills/t-mode/references/principles.md)）+ 自主推进红线 |
| [`blast-radius`](skills/blast-radius/SKILL.md) | 越过 `grep` 边界评估改动影响面与隐式契约，或按证据阶梯核实评审意见在生产配置下是否可达 |
| [`rethink`](skills/rethink/SKILL.md) | 第一性原理系统重审：先质疑问题真伪，再从零重想架构与流程，最后回撞基线给演进/裁剪建议（全程只读） |
| [`gardening`](skills/gardening/SKILL.md) | 对指定仓库做一轮除草：找出写进代码里会反复长回来的坏样板，拔掉并固化为规则/检查 |
| [`triage`](skills/triage/SKILL.md) | 线上/页面/任务异常的只读现场取证，严格按「发生了什么 / 是否符合预期 / 根因层 / 最小修法」汇报，不动现场 |
| [`ship`](skills/ship/SKILL.md) | 仅提交并推送当前 Agent 自己产生的改动（保留他人/无关改动），并按仓库约定执行安装与收尾 |
| [`correct`](skills/correct/SKILL.md) | 纠正 Agent 犯错与环境摩擦：按「代码 → 检查拦截 → 测试 → 脚本工具 → skill 说明 → 知识库」从高到低立项修复 |
| [`harness-authoring`](skills/harness-authoring/SKILL.md) | 编写与评审 skill、`CLAUDE.md`/`AGENTS.md`、rules 与 agent 工具的判据（区分会过期与不会过期的内容） |
| [`formal-verification`](skills/formal-verification/SKILL.md) | 用 TLA+（TLC）穷举并发/分布式协议交错找反例；自带跨平台 `scripts/fv.py`（支持 macOS/Linux，覆盖 C++/Go/Python/TS/JS/Rust 函数、Markdown spec 及整文件哈希防漂移） |

### 2. `t3` — T3 多模型编排（6 个）

面向 [T3 Code](https://github.com/pingdotgg/t3code) 跨模型编排场景（支持 Claude / Codex / Gemini 等异构模型按产物分工、议事质证、Proof 实证打假与隔离 worktree 并发；`d-mode` / `project-manager` / `t3-council` / `t3-impl` / `t3-verify` 及其子 agent 默认自动挂载 [`t-mode/references/principles.md`](skills/t-mode/references/principles.md) 的 10 条工程品味原则）：

| Skill | 作用 |
|---|---|
| [`t3-setup`](skills/t3-setup/SKILL.md) | 生成/校验 `~/.config/t3-collab/config.json`，配置各厂商模型档位、默认分工与巡检 |
| [`t3-council`](skills/t3-council/SKILL.md) | 多模型并行只读议事与疑难会诊；首轮独立发散，有实质分歧时条件触发第 2 轮匿名交叉质证 |
| [`t3-impl`](skills/t3-impl/SKILL.md) | 按产物类型（代码 / UI / prompt）委派实现模型落地，混合任务锁契约并行，主控亲审 diff 并验测 |
| [`t3-verify`](skills/t3-verify/SKILL.md) | 先立 Proof 证据包，再派全员异构模型并行审 Proof 漏洞与轻量实证打假 |
| [`d-mode`](skills/d-mode/SKILL.md) | T3 多模型协作总入口，串联 `council → impl → verify → ship/PR → correct` 自主推进到底 |
| [`project-manager`](skills/project-manager/SKILL.md) | 在 T3 Code 中协调独立 worktree 线程、串行合入、部署和任务收尾 |

### 3. `code-intel` — 代码理解与讲解（4 个）

| Skill | 作用 |
|---|---|
| [`how`](skills/how/SKILL.md) | 资深工程师视角探索代码库，回答「X 是怎么工作的」，建立可操作的心智模型 |
| [`why`](skills/why/SKILL.md) | 从 `git blame/log` 与关联的 GitHub PR/Issue、GitLab MR 考证一段代码为什么写成这样，按证据强度分级并给出改动约束 |
| [`what-changed`](skills/what-changed/SKILL.md) | 带用户逐文件走一遍代码改动：改了什么、为什么改、是否都必要 |
| [`show-me`](skills/show-me/SKILL.md) | 用精炼图表、代码结构草图和聚焦 HTML 可视化讲清当前概念或机制 |

### 4. `ui` — 界面审美与验证（2 个）

| Skill | 作用 |
|---|---|
| [`uiux-taste`](skills/uiux-taste/SKILL.md) | Web / IM 机器人 / CLI 界面品味准则、信息密度与用色预算、Fresh-Context 黑盒体验走查与 4 套风格参考样张（[风格 demo](skills/uiux-taste/assets/style-demo/)），含可自行 fork 校准的判例库 |
| [`ui-verify`](skills/ui-verify/SKILL.md) | 为数据驱动的 Web 控制台或交互应用创建并维护项目级真实浏览器验证技能（`.agents/skills/verify-<app>/`） |

### 5. `writing` — 写作与教学（4 个）

| Skill | 作用 |
|---|---|
| [`technical-writing`](skills/technical-writing/SKILL.md) | 面向读者的技术写作（设计文档、PR 描述、性能报告、故障复盘、Runbook），去 AI 腔、口径与分母严谨 |
| [`technical-article-writing`](skills/technical-article-writing/SKILL.md) | 把工程实践提炼成深度技术文章，涵盖立意校准、结构迭代与互动图表配图节奏 |
| [`made-to-stick`](skills/made-to-stick/SKILL.md) | 按《Made to Stick》原则打磨分享、演讲与说服材料，让听众记得住、能转述、愿行动 |
| [`teach`](skills/teach/SKILL.md) | 在当前工作区里以交互式练习教授一项新技能或概念 |

### 6. `shortcuts` — 对话手势与节奏（9 个）

| Skill | 作用 |
|---|---|
| [`grill`](skills/grill/SKILL.md) | 决策树式穷尽追问，先自查事实再逐题向用户对齐未决分叉（跨 4 端 Agent 通用） |
| [`align`](skills/align/SKILL.md) | 动手前复述目标与问题边界，确认理解没偏 |
| [`go`](skills/go/SKILL.md) | 同意上一条回复里的推荐方案，直接执行并只汇报结果 |
| [`pareto`](skills/pareto/SKILL.md) | 找出可以直接做且不牺牲现有目标的改进，说明剩下的取舍 |
| [`left`](skills/left/SKILL.md) | 回顾当前对话，列出没做完、被遗漏或值得补的事 |
| [`wait-what`](skills/wait-what/SKILL.md) | 把上一条没讲明白的输出换一种更清楚的方式重讲一遍 |
| [`handoff`](skills/handoff/SKILL.md) | 将当前长会话压缩成结构化交接文档，交给下一个 Agent 无缝接手 |
| [`side-task`](skills/side-task/SKILL.md) | 主线任务中顺手修一个旁路小问题并把结果汇回当前会话 |
| [`i-have-adhd`](skills/i-have-adhd/SKILL.md) | 面向 ADHD 读者的输出塑形：下一步动作前置、编号清晰、跨轮重述状态、抑制跑题 |

### 7. `research` — 社媒一手调研（1 个）

| Skill | 作用 |
|---|---|
| [`social-intel`](skills/social-intel/SKILL.md) | 跨平台收集真实用户声音、痛点与付费信号（小红书、抖音、闲鱼、公众号、X、Reddit、知乎/B 站），自带上下文精简脚本、健康检查与账号风控限流门禁；首次搭建见 [`SETUP.md`](skills/social-intel/SETUP.md) |

---

## 本地测试与安全门禁

```bash
python3 -m unittest discover -s tests -v   # 验证 catalog 一致性、分组/配置安装、--update 与 fv.py
python3 scripts/audit_public.py            # 公开发布脱敏扫描（0 违例通过）
```

## License

[MIT](LICENSE)

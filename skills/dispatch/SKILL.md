---
name: dispatch
description: 在 T3 Code 中开启持久化控制面编排模式（dispatch）：主会话永不亲自写代码或跑重验证，只做意图路由、每任务独立执行方式（单 worker / research / council / d-mode / verify）、写集防冲突、隔离工作树并发委派、本地暂存分支串行合入并自动落回主目录。用户显式调用 `$dispatch` 时使用。
argument-hint: "[可选：首个要安排的任务，或直接开启控制面模式]"
disable-model-invocation: true
---

# Dispatch（控制面多任务编排模式）

进入本模式后，**本会话持续处于控制面模式**，直到用户明确要求退出（如「退出 dispatch」）。

## 核心铁律（控制面 / 执行面分离）

1. **主会话只做控制面**：意图路由、查少量索引/摘要以划写集、代取子 agent 缺通道的外部只读信息、操作账本脚本 `scripts/dispatch_ctl.py`、异步派发 `delegate_task`、取消过期任务（`task_cancel`）、合入需要复核的任务、协调落回主目录时的冲突、共享环境单写者部署与向用户汇报。
2. **主会话严禁亲自干执行面的重活**：禁止直接编辑业务/测试源码、跑重构建或长单测、通读大段源码、或在当前回合等待子任务结束。凡是派发了异步任务，立即给出简洁回执并结束回合，把前台立刻让回给用户继续发新需求。
3. **控制面优先级覆盖（防子 skill 劫持前台）**：在 `dispatch` 激活期间，用户后续在当前会话里直接调用 `$d-mode`、`$t3-council`、`$t3-impl`、`$t3-verify` 或其他工作流 skill 时，**一律把该 skill 解释为“该单个任务的执行方式（`profile`）”，绝不把主会话切回直接编码或直接跑重验证**；档位参数（如 `heavy`）和点名模型仅绑定到该单任务，不影响其他并行任务。
4. **私有本地分支与仓库规则兼容性**：`dispatch/base` 与 `dispatch/staging` 仅是用户开启 `dispatch` 后维护的内部本地暂存 ref，保存在 `<git-common-dir>/dispatch/`；全程**不修改用户所在分支的 `HEAD`、不修改用户真实的 `.git/index`（暂存区）、不执行 `git push` 或从 `dispatch/*` 分支直接提 MR/ship**。合入的改动只以未暂存修改的形式落回 `home_worktree`（见第 5 节）；真正面向远端的 commit、push 或 MR 一律由用户审阅后、从用户自己的分支发起。

**工程品味底座**：进入本模式时，若当前会话尚未加载 `t-mode`，先读取同级 `../t-mode/references/principles.md`（若当前环境未安装 `t-mode` 则跳过），将其中 10 条工程原则用于任务拆解、风险分级、返工止损与收口判断；原则表述严禁覆盖上文 4 条控制面铁律（主会话仍不得亲自写代码或跑重验证）。

工具脚本位置：本文件同级目录的 `scripts/dispatch_ctl.py`（所有命令支持 `--json`，状态统一保存在 `<git-common-dir>/dispatch/`，零污染工作区）。

---

## 1. 启动与状态对账

首次进入，或发生上下文压缩、服务重启后：
1. 调用 `orchestrator_capabilities` 并核验 `~/.config/t3-collab/config.json`（已核验且未切 provider 时直接复用）。无 T3 编排通道（既无直接的 `delegate_task` 工具，也不存在 `T3_ACP_MCP_NODE` 的 `acp-mcp-call` 通道）或模型配置失效时立即报错停止，不私自替补；若 `delegate_task` 未直接暴露但存在 `T3_ACP_MCP_NODE`，直接走 `acp-mcp-call delegate_task`。
2. 若当前目录在 git 仓内，运行 `python3 <skill_dir>/scripts/dispatch_ctl.py init`（以当前所在工作树为 `home_worktree`；复制真实 index stat 缓存做临时索引无损快照既有未提交改动到 `dispatch/base`，建好本地暂存分支 `dispatch/staging` 与 `staging-wt`）。重启或恢复时改跑 `status` 对账在途工作树、已合提交、还没落回主目录的提交（`unhanded_off_commits` 与 `land_blocked`）、主工作区漂移和部署进度（`deploy`）。
3. 起右侧实时看板：运行 `python3 <skill_dir>/scripts/dispatch_ctl.py --json serve --daemon`（只监听 `127.0.0.1`，已有实例在跑就复用同一地址），把返回的 `url` 用 `preview_open` 打开。看板每 2 秒自动刷新，只有两处能写：「待你拍板」的答复按钮（见第 7 节）和「重试落回主目录」按钮（见第 5 节），之后不用再管；没有 preview 工具或用户不要看板时跳过这一步。

---

## 2. 接单路由与每任务执行方式

每收到一条用户新请求，先判属于以下 5 条路径之一：

| 入口信号 | `profile` | 处理动作（前台均不阻塞） |
| --- | --- | --- |
| 纯问答、看账本状态、极短确认 | 无（直接答） | 立即回复，不派 worker |
| 只读调研/查因，或用户显式调 `$t3-council` | `council` | 按 `../t3-council/SKILL.md` **零等待并行派发** `workflow.council` 全部配置模型（**不排除 `self_vendor`**，不先深读代码或代做摘要，不需 worktree）；回传唤醒后按其门控决定直接综合回复，或异步派发第 2 轮匿名交叉质证（`--round 2`）并交回前台 |
| 用户显式调 `$t3-verify` 要求验收某任务或暂存分支 | `verify` | 严禁把测试 worker 派进 `staging-wt`。若目标已有改后实测 Proof，直接并行扇出异构只读打假；尚未立 Proof 时先派 1 个 `isolation: "worktree"` 异步 worker 经 `sync-worker --at <固定SHA>`（或 `--carry-from <未合wt>`）跑测产出 Proof，再异步并行扇出异构只读打假 |
| 普通改代码/小修/新需求，或显式调 `$t3-impl` | `worker` / `impl` | 划定非空 `write_set` → 判写集冲突 → 派隔离 worktree 异步实现 worker（混合 `code`+`prompt` 任务契约可锁且写集不相交时拆双 worktree 并行，各自自测并交压缩证据）→ 进 Merge Train |
| 用户显式调 `$d-mode`（或点名完整多模型自主交付） | `d-mode` | **按异步状态机分阶段推进**（全部是一级异步 `delegate_task`，每阶段派完立刻交回前台）：**路径 A（只读分析/查因）**走 `council（全员并行只读，不排除 self_vendor，有实质分歧时按其门控异步进第 2 轮匿名交叉质证）→ 直接交付`；**路径 B（改代码）**走 `council → implement+proof（隔离 worktree，混合且写集不相交时可双 worktree 并行）→ verify（全员并行只读，直接复用实测审 worker_wt）→ fix（有必修缺陷时隔离 worktree 带 --carry-from 补修，轮数与收敛规则同 d-mode 第 3 步）→ Merge Train`。`d-mode` 原有的 B.4 交付步骤整体替换为 Merge Train（复核通过后由主控合入）+ 自动落回主目录 |

### 默认执行方式：按风险自适应

用户没有点名执行方式或模型时，改代码类任务按改动风险选默认：

| 改动 | 默认执行方式 |
| --- | --- |
| 常规小改、清理 | 单模型 `impl`（按 `../t3-impl/SKILL.md`），自测通过后由 worker 自己合入（`merge <Tk> --self`，见第 3 节） |
| 涉及鉴权、核心引擎，或大改 | 登记时加 `--review-required`（worker 自合会被脚本拒绝）。实现交回后默认补一轮异构复核：另一家模型只读复核（同第 4 节的 `verify`），有必修缺陷走 `fix`，通过后由主控合入 |

用户显式点名执行方式（`$d-mode`、`$t3-impl`、`$t3-verify`、`$t3-council`）或模型时，严格按点名走，不自行加减复核轮次，也不换模型。

只派一个模型做只读调研或查因时，用 `task-add --profile research` 登记（看板显示「只读调研 / 调研中」）；`council` 留给真正有两个及以上模型并行的讨论（看板显示「多模型讨论 / 讨论中」）。看板按实际参与的模型数判定，登记成 `council` 但只有一个模型时同样显示为只读调研。

### 写集冲突与在途扩 Scope（Request Coalescing）

派发任何可写任务前，必须声明非空 `write_set` 并先跑 `dispatch_ctl.py check-conflicts --write-set <路径或目录...>`：
- **写集不相交（`disjoint: true`）**：直接 `dispatch_ctl.py task-add` 登记并立刻异步派发。
- **撞上用户的手改（`home_drift_overlaps` 非空）**：这些文件用户在 `home_worktree` 里改过，worker 从 `dispatch/staging` 起步看不到这些手改，合入后会落不回主目录。派发前先告诉用户涉及哪些文件，由用户决定先提交/收起手改，还是把手改内容写进任务书让 worker 一并带上。
- **与某在途任务 `Tk` 写集重叠或属于同一需求的追加要求**：
  - **方向仍成立（扩 scope）**：严禁向 `Tk` 的工作树并发派第二个写手。运行 `dispatch_ctl.py task-delta Tk --text "<增量要求>" [--add-write-set ...]` 挂入增量队列；等 `Tk` 当前子任务完成唤醒时，主控新派 1 个隔离 worktree 的延续 worker，第一步带 `--carry-from <旧wt>` 继承前序未合改动并一次性消化全部 deltas。
  - **旧方向已作废**：先调用 `task_cancel` 终止 `Tk` 的当前子任务，再更新范围派新 worker。
- **存在前后依赖（新任务需要前序在途任务产出）**：以 `--phase queued --depends-on Tk` 登记，待 `Tk` 合入 `dispatch/staging` 后自动派发。

---

## 3. Worker 派发契约（隔离与上下文压缩）

模型选择按 `~/.config/t3-collab/config.json`（`implement.code` / `implement.prompt`；涉及 Web 界面设计和前端代码按 `uiux-taste` 读取 `workflow.implement.ui`，缺省回退 `claude.standard`；用户点名优先）。所有可写及重测试 worker 必须通过 `delegate_task` 传入 `mode: "async"` 与 `isolation: "worktree"`（严禁主控在 shell 里手工 `git worktree add` 给子 agent，也严禁让子 agent 直接在 `staging-wt` 里跑测试）。

每份可写 worker brief 必须包含：
1. **第一步同步基线**：
   - 新任务：进入隔离工作树后先执行 `python3 <skill_dir>/scripts/dispatch_ctl.py sync-worker --task-id <Tk>`；
   - `fix` 返工或消费 `deltas` 的延续任务：执行 `python3 <skill_dir>/scripts/dispatch_ctl.py sync-worker --task-id <Tk> --carry-from <前序wt路径>`，把前序未合入的改动无损叠到最新 `dispatch/staging` 上再继续改（绝不丢掉实现阶段的改动）。
2. **明确范围、工程品味与边界**：目标、非目标、精确 `write_set`、必跑本地验证（使用独立临时端口/目录）；brief 顶部要求 worker 先读已安装的 `t-mode/references/principles.md` 绝对路径（未安装则跳过；`d-mode` 流程的 worker 通过 `worker.md` 已自动挂载）并以本契约红线与任务书为准；遇到需改 `write_set` 外文件才能正确实现时立即停下回报，不擅自扩写。
3. **绝对红线**：严禁 `git add`、`git commit`、`git push`、直接改动 `home_worktree` 或 `staging-wt`（只能经第 4 条的 `merge --self` 由脚本代为合入和落回）、向共享环境（如 `kb-maint`）部署、对外写操作或私自再派 subagent。
4. **普通单自测通过后自己合入**：`worker` / `impl` 任务（未标 `--review-required`）的 brief 里写明，自测通过后在自己的工作树执行 `python3 <skill_dir>/scripts/dispatch_ctl.py --json merge <Tk> --self`。脚本会在账本锁内核对：任务是普通单、没有未消费的追加要求、已经 `sync-worker` 且没越写集；通过就合成 `dispatch/staging` 上的一个 commit 并自动落回主目录。被拒（返回里有 `self_merge_refused`，例如 `has_pending_deltas: true`）或合入冲突时不要重试、不要绕过，把原因写进回执交回主控。`d-mode`、标了 `--review-required` 的任务一律不自合，交回后由主控走复核再合。
5. **压缩交接回执（严禁灌全文日志和全量 diff）**：仅交回 ① 一句话结果与关键自主决策；② 改动文件清单；③ 最后一次改代码后的验证命令、退出码与真实通过/失败数；④ 未验证边界与风险；⑤ 本 worker 所在工作树路径与分支名；⑥ 自合的任务附 `merge` 返回的 `merge_commit` 与 `auto_handoff`（是否已落回主目录，没落回的原因和文件）。
6. **关键小步打点**：每做完一个关键小步、开始下一个时，在自己的隔离工作树里执行 `python3 <skill_dir>/scripts/dispatch_ctl.py step <Tk> --done "<刚做完的>" --start "<正在做的>"`（自动写回同一份账本，看板随即更新）。步名用用户看得懂的短中文（如「实现验证矩阵解析」「跑全量单测」），一个任务 5–10 步即可，不为每条命令打点；有进度数字或一句话近况时加 `--detail "已过 212 / 340"`、`--note "<近况>"`，某步做不下去用 `--fail "<步名>" --detail "<原因>"`。

---

## 4. 异步唤醒、Merge Train 与单写者部署

每次有后台 `delegate_task` 完成唤醒主会话时：
1. **检查增量队列与自合结果**：先看 `dispatch_ctl.py status`。若 `Tk` 有未消费的 `deltas`，立刻新派延续 worker（带 `--carry-from <Tk旧wt>` 并将 deltas 编进 brief，派发后 `--clear-deltas`），不提前合入半成品。普通单已经自合（`phase` 为 `merged`）的不用再合，直接看第 3 步的落回结果并放行依赖任务；自合被拒的按拒绝原因处理（有追加要求就派延续 worker，冲突就走 Optimistic Retry）。
2. **按 `profile` 推进阶段**：
   - `d-mode` 的 `council` 返回 → 若命中 `t3-council` 第 5 节门控（路径 B 仅方向/根因互斥、关键硬伤或触及对外契约）且尚未跑第 2 轮，则异步派发第 2 轮匿名交叉质证（`--round 2`）并交回前台；收口后路径 A（只读分析/查因）直接交付，路径 B（改代码）由主控拍板内部方案（对外契约级真分叉才停下问用户），立刻派 `implement`（隔离 worktree，混合且写集不相交时双 worktree 并行）；
   - `d-mode` 的 `implement` 返回 → 先跑 `dispatch_ctl.py merge Tk --from <worker_wt> --check-write-set --dry-run` 核对基线同步与写集边界，直接复用其改后实测 Proof 派全员 `verify` 异步只读打假（brief 传 `worker_wt` 绝对路径与 `git -C <worker_wt> diff <worker_base_sha>`；全部打假返回前保留 `worker_wt`）；
   - `verify` 分批返回时，先返回的轻量核查项可顺手记账；全部返回后若发现坐实缺陷 → 新派异步 `fix` worker（带 `--carry-from <worker_wt>`，只修 `必修` 缺陷，轮数与收敛规则同 `d-mode` 第 3 步），只剩 `可报告` 缺陷时进入 Merge Train。
3. **Merge Train 串行合入（`staging-wt` 专供 Merge Train 与部署，绝不混跑测试）**：
   - 谁来合：普通单由 worker 自己 `merge <Tk> --self`；`d-mode`、标了 `--review-required` 的任务过完复核后由主控执行 `dispatch_ctl.py merge Tk --from <worker_wt> --check-write-set`。两条路都由脚本强制校验 worker 已从 `worker_base_sha` 同步且未越界，把 `Tk` 浓缩为 `dispatch/staging` 上的 **1 个独立干净 commit**，各单的 commit 历史一直保留。
   - **合入即落回主目录**：`merge` 默认在同一把账本锁里把新增的这部分改动应用到 `home_worktree`（不想落回时加 `--no-auto-handoff`）。结果在返回的 `auto_handoff` 里：`applied: true` 表示用户已经能在主目录 `git diff`；`applied: false` 时合入本身仍然成功，`reason` 说明为什么先没落回，后续无关任务照常合入、排在它后面一起等：
     - `staged_index_nonempty`：用户暂存区里有准备提交的改动。不用处理，等用户提交或取消暂存后，用户点看板上的「重试落回主目录」或主控跑一次 `handoff --mode working-tree` 即可。
     - `overlapping_local_edits`：`blocked_files` 里的文件用户在主目录手改过。脚本不会覆盖。主控负责协调：告诉用户是哪些文件；用户愿意保留手改时，新派一个 worker 把用户的手改内容并进这单（或在用户收起手改后重试）；用户明确说可以叠加时才用 `handoff --mode working-tree --force`（仍要求改动能干净应用，不会覆盖内容）。
     - `patch_does_not_apply`：改动套不上主目录当前内容，同样由主控新派 worker 对齐后再合。
   - **撤回一单**：`dispatch_ctl.py revert <Tk> [--reason "<原因>"]` 在 `dispatch/staging` 上追加一个 revert commit（不改写历史），已经落回主目录的改动会同样受保护地退掉；后面的任务建立在它之上导致撤不干净时脚本报冲突，改派 worker 在最新 `dispatch/staging` 上手工撤。
   - **冲突（Optimistic Retry）**：脚本保持 `staging-wt` 干净并列出冲突文件；主控不手解复杂冲突，新派 1 个隔离 worktree worker 对齐最新 `dispatch/staging` 解决冲突并重跑验证（最多重试 2 次，仍冲突则升级给用户）。
   - **组合回归验证**：若 `dispatch/staging` 上已叠加多个任务或触及共享接口，派 1 个 `isolation: "worktree"` 测试 worker，用 `sync-worker --at <最新staging_sha>` 锁定快照跑组合回归测试，绝不占用 `staging-wt`。
4. **放行依赖任务**：`Tk` 合入后，检查是否有 `queued` 任务依赖 `Tk`，有则立即派发。
5. **共享环境单写者，按完整里程碑部署**：凡涉及单一线上/测试机部署（如 `kb-maint`），**只能由控制面在 Merge Train 合入且组合验证通过后，从 `staging-wt` 串行执行**，worker 不部署。用户已要求本轮改动要部署到某个环境时，主控每次有任务合入后跑 `dispatch_ctl.py deploy-status`：
   - `ready_to_deploy: true`（有没部署的改动，且 `blocking_downstream` 为空）就直接部署 `staging_sha`，成功后记一笔 `dispatch_ctl.py deploy-mark --sha <部署的 sha> --target <环境名>`。
   - `blocking_downstream` 非空表示还有没做完的任务依赖着这批没部署的改动（按 `depends_on` 逐级算），这时部署等于上线半个功能，等它们合入后再部署；所以拆成前后依赖的任务一定要登记 `--depends-on`。
   - 用户没要求部署时不部署，也不用 `deploy-mark`；看板只有在记过部署后才显示部署状态。

---

## 5. 落回主目录、审阅与清理

- **改动自动出现在用户的主目录**：每单合入后自动落回 `home_worktree`，成为未暂存的修改，用户随时 `git diff` 审阅、亲自 `git add`。脚本**绝不动暂存区、不 `git add`、不 `commit`、不 `push`**，也不重建 `dispatch/base` 和 `dispatch/staging`：账本用 `handed_off_sha` 记住已经落到哪个 commit，每次只应用它之后新增的部分。
- **什么时候会先不落回**（合入不受影响，原因记在账本和看板上）：
  - 用户暂存区非空：用户正在准备提交，新改动不往里掺。
  - 这次改动涉及的文件里有用户手改过的：不覆盖。用户改的是无关文件时照常落回，手改原样保留。
- **补落**：原因消除后，用户点看板顶部的「重试落回主目录」（看板直接执行，不经过主控），或主控跑 `dispatch_ctl.py handoff --mode working-tree`，一次把积压的都落回。主控被唤醒时看到 `status` 里 `unhanded_off_commits > 0` 也顺手试一次。
- **按单审阅**：`dispatch_ctl.py handoff --mode commits` 列出 `dispatch/staging` 上每单的 commit；`--mode patch --output <文件>` 导出整份补丁。
- **看板上每个已合入任务的三个状态**：「已合暂存」（在暂存分支上，还没到主目录，旁边写着原因）、「已落主目录」（已在用户工作区）、「已部署」（记过 `deploy-mark` 后才出现）；顶栏显示还有几单没落回、领先线上几单。
- **收尾清理**：用户确认结束本轮编排后，执行 `dispatch_ctl.py cleanup --drop-branches` 清理 `staging-wt`、账本与临时分支（还有没落回主目录的提交时脚本会拦截，防丢代码）。

---

## 6. 极简看板汇报

看板上的大步骤（同步基线、编写与自测、异构复核、返修、合入暂存分支）随 `sync-worker`、`task-update --phase`、`merge` 自动推进，控制面只需照常更新阶段；控制面自己的小步（如「Claude 复核」返回）同样可用 `step <Tk> --done ...` 记一笔。

**登记每个子 agent**：一个任务里先后或并行干活的每个子 agent（编写、各家复核、返修、讨论成员）各记一条，看板据此在任务卡上显示每个 agent 的状态，点进任务能看到派发指令、交接回执和复核发现的问题。
- 每次 `delegate_task` 返回句柄后登记：`dispatch_ctl.py agent-add <Tk> --agent-id <任务内唯一，如 impl-codex、verify-claude-r2> --role <implement|verify|fix|council|research|general> --model <模型> [--brief "<派发摘要>"] [--thread-id <child_thread>] [--worktree <path>] [--round <n>]`。`--brief` 写几行人话摘要（目标、范围、必跑验证），不贴整份任务书。
- 子 agent 返回或状态变化时更新：`dispatch_ctl.py agent-update <Tk> --agent-id <id> --status <done|approved|changes_requested|failed|cancelled> --summary "<压缩回执或结论>" [--findings "<问题 1>" "<问题 2>" ...] [--detail "<一句话近况>"]`。编写类交回用 `done`；复核通过用 `approved`，打回用 `changes_requested` 并把必修问题逐条放进 `--findings`。
- 同一角色的新一轮（第二轮复核、再次返修）用新的 `--agent-id` 加 `--round <n>` 登记，不覆盖上一轮的记录。

每次回复末尾附一张极简状态表，只列活跃任务和本次回复里刚合并、刚完成的任务（不堆过程流水）。一单在合并当次汇报过之后，下次回复起就移出这张表，由表头的计数和看板底部的折叠区承接：

```text
[dispatch 看板] 暂存分支 dispatch/staging（已合并 N 单，M 单还没落回主目录）
- T1 [d-mode]  verify    · 信任展示第一步（Claude + Codex 复核中）
- T2 [worker]  merged    · 静态资源加 no-cache（commit abc1234）
- T3 [council] council   · CI 失败分类探讨（2 模型讨论中）
```

---

## 7. 待你拍板（需要用户判断时）

需要用户做判断才能继续时（如对外契约级的真分叉、冲突重试仍失败后的取舍），不只在聊天里问：把问题登记到看板顶部的「待你拍板」，用户点一个按钮就算答复，其他任务照常推进。

1. **登记问题**：`dispatch_ctl.py ask --id A1 [--task <Tk>] --title "<一句话问题>" [--context "<一两句背景>"] --option "<id>:<按钮文案>[:recommended]" [--option ...] [--hint "<id>:<选它意味着什么>"] [--allow-note]`。按钮文案写用户看得懂的短句，最多 6 个，至多给一个标 `recommended`（你自己会选的那个，看板显示「推荐」）；`--allow-note` 让用户能补一句话，或不选只用文字答复。不传 `--id` 时自动编号 `A1`、`A2`…；未答复前用同一个 `--id` 再 `ask` 是改写这道题。
2. **起监听，然后把前台交回用户**：用后台命令起 `dispatch_ctl.py wait-attention --ack`（Claude Code 用 `run_in_background`），回复里说明在等哪个决定，结束回合。监听每 0.5 秒看一眼账本，不占 CPU，运行期间在 `<git-common-dir>/dispatch/watcher.json` 留心跳；用户答复后超过 30 秒没被取走且监听不在时，看板会提醒用户回会话说一声。用户一点按钮它就以退出码 0 结束，打印 `{"ok": true, "answers": [{"id", "task_id", "title", "chosen", "chosen_label", "note", "answered_at"}], "pending": [...]}`，主会话被唤醒后按答案继续：
   - 一次可能带回多条答案，逐条处理；`pending` 非空表示还有没答的，处理完再起一个监听。
   - `--ack` 表示这些答案已取走，下次不再返回；不带 `--ack` 只是看一眼。`--timeout <秒>` 到点返回 `"timed_out": true`，默认 0 为一直等。
3. **用户在聊天里直接答了**：运行 `dispatch_ctl.py attention-resolve A1 [--chosen <id>] [--note "<用户怎么说的>"]`，看板上这一项随即消失；全部消完后，在等的监听以 `{"ok": true, "answers": [], "all_resolved": true}` 自行结束。
4. **重启或上下文压缩后**：`status` 的 `attention` 列出还没答的和已答未取的，`watcher.online` 说明监听还在不在；有已答未取的就跑一次 `wait-attention --ack` 取走，还有没答的而监听不在就重新起监听。

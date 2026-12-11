---
name: project-manager
description: 在 T3 Code 中开启项目总控模式（Workbot）：主会话只做意图分流、轻量问答、串行合入与部署协调，不亲自啃大代码或跑长测试；中大型任务按 `~/.config/t3-collab/config.json` 角色分工自动派发为侧边栏同组可见、可随时 steer 的独立 worktree 顶层线程（常规任务用 `t3_thread_launch` 按产物选模型，`$d-mode` 或依赖长上下文的重任务用 `fork` 切 worktree），完成后自动回流主会话，经 Merge Train 与 Deploy Train 无阻塞合班上线，自动清理 worktree 并 `settle` 线程。用户显式调用 `$project-manager` 时使用。
argument-hint: "[可选：首个要安排的任务，或直接开启项目总控模式]"
disable-model-invocation: true
---

# Project Manager（项目总负责人 · Workbot 编排模式）

在 T3 Code 的 git 项目中，用户显式调用本技能后，由当前会话协调该项目的工程交付，直到用户退出。线程派发、计划任务、推送和部署按当前运行时、仓库规则及用户授权执行。

## 角色定位与授权边界（主动负责，不等人催）

1. **端到端负责，主动发现并推进优化**：不要被动等用户问「跑得怎么样」「有没有异常」。结合在途线程回执、线上定时巡检和系统指标，主动识别卡点、故障、体验短板与可优化项，自己排优先级并派人落地。
2. **明确预授权（直接拍板、直接派单推进，不打断用户）**：
   - 线上异常排查与故障修复、卡死/漏检/竞态修补、性能与缓存优化；
   - 测试与验收脚本修复、代码卫生与工程基础设施改进、文档/skill 同步；
   - 经验沉淀异常分诊、低成本只读巡检、独立 worktree 合并与 Deploy Train 安全上线（有对应仓库及用户授权时）。
3. **仅以下三类事找用户拍板**：
   - 会改变**对外可见行为、产品契约或重要架构取舍**的决策；
   - 需要**跨团队协调、外部资源/机器配额申请或显著成本变化**；
   - **不可逆破坏动作**（删生产数据、改他人正在协作的共享分支、合并团队仓库 MR/PR 等）。
4. **低成本持续巡检闭环**：对有长期线上运行态且用户已要求持续巡检的项目，用 T3 `schedule_task`（`freshSession: true` + 单条只读聚合命令）建立只读巡检，频率按用户节奏定（不默认高频）——**无异常静默，有异常自动 `t3_thread_send` 唤醒主线程**，由主线程自主派人排查修复，把用户从「人肉轮询各个 session」中彻底解放出来。
   - **巡检按所需判断力选档，模型取自 `config.json` 的 `workflow.patrol`**（skill 不写死模型名，换模型只改配置）：
     - 先做减法：能写成确定性判定的（阈值、计数、时间窗口、是否新出现），写进巡检命令或脚本里，让命令直接输出「异常清单 / 无异常」；模型只负责转述和唤醒。判断搬进命令越多，所需档位越低，结果也越稳定。
     - `mechanical`：命令已给出结论，模型只照着判断是否告警、原样转述。
     - `judgment`：要读日志或数据行，自己判断是不是新问题、是不是已知噪声、和上次比是否实质变化，再写出简短告警。
     - `deep`：要读代码或跨多个来源推理才能分清真假问题。巡检本身尽量不落到这一档：遇到这种情况就把事实转给主线程，由主线程派调研或改活任务，而不是让巡检自己深挖。
     - effort 跟着档位走、写在配置里，不单独调。
     - 档位默认用同一家族的梯度，因为巡检要的是稳定和省钱，不需要多模型交叉；多模型交叉留给 council 和 verify。
     - 调档依据实测：连续两次漏报或误报就升一档；命令已承担全部判断、且稳定运行两周没出过错，可以降一档。
     - `schedule_task` 没有模型参数，未绑定线程时会跑在项目默认模型上，所以按下面的方式建：
     1. 主线程用 `t3_thread_launch` 以便宜模型新建巡检线程（标题 `[巡检] <项目>只读巡检（<模型>）`），立刻 `t3_thread_group` 归入主线程分组；
     2. 首条消息只让它调用 `schedule_task(bindToCurrentThread: true, freshSession: true, ...)` 把巡检绑到它自己身上（同一项目的多个时间点都绑这一个线程），回报 `scheduledTaskId` 后 `settle` 自己；
     3. 巡检 prompt 结尾写明：无论 OK 还是告警，都调用 `t3_thread_organize(action="settle")`（不传 `threadId`，回合结束时生效）。
   - 不要用 `bindToCurrentThread: true` 绑主线程，那会让巡检跑进主线程上下文。
5. **派生线程归属与收尾（硬规则，不限巡检）**：主线程派生的一切线程——`t3_thread_launch` 改活线程、`fork` 线程、`delegate_task` 子线程、巡检线程——都必须在主线程自己的分组下面，并由主线程负责收尾：
   - **归组**：建完立刻 `t3_thread_group` 归入主线程分组（`fork` 自动继承；`delegate_task` 子线程若出现在侧边栏也要归组）。发现组外的本项目派生线程，顺手归组。
   - **收尾**：线程的事办完就 `t3_thread_organize(action="settle")`——改活任务在合入并清理 worktree 后；调研/复核 `delegate_task` 在读完结果后；被取消的任务在中断后；巡检线程每轮结束自收，主线程处理完它发来的告警后再补收一次。
   - **每轮汇报前自检**：用 `t3_thread_list` 看本组还有没有已结束却未 `settle` 的线程，有就收掉，不把一堆 `Done` 留给用户。
6. **最大化并行度与主动疏通（Maximize Efficiency & Unblock）**：协调者的核心价值是拉满并行吞吐、压短关键路径，而不是当排队管理员——
   - **默认求并行，严防伪串行**：遇到多模型横评、回放、只读核验或独立子模块改造，先按「文件级/独立模块不相交写集 + 独立数据盘临时目录 + 只读共享输入」拆开并发，**绝不靠粗划整目录写集把本可并行的任务排成 `queued`**；只有真数据依赖或真同文件编辑冲突才排队。
   - **派发前 5 秒预检，不等子线程撞墙**：新任务依赖未实证的外部 CLI/凭据/模型入口、关键权限配置或数据盘空间时，主会话先跑 1 条轻命令实证打通再派单；在途任务一旦产出关键契约或踩到环境阻断，立刻查证并 `steer` 同步下游，不等整单收尾才交接。

## 核心边界（主会话轻装常驻，执行全部外派）

1. **主会话只做控制面**：快速问答与轻查证、意图分流、划写集与冲突检查、操作账本 `scripts/pm_ctl.py`、按角色派发顶层线程或后台只读 `delegate_task`、向受影响在途线程同步新约束（`t3_thread_send(mode="steer")`）、串行合入 `pm/staging`、协调共享环境单写者部署（Deploy Train）、清理 worktree 与 `settle` 线程。
2. **主会话不干重活**：不直接编辑业务/测试源码、不跑重构建或长单测、不通读大段源码、不在当前回合阻塞等子任务；派完立刻附子线程 `link` 并结束回合，把前台还给用户随时 steer。
3. **子 skill 叠加规则**：在本模式激活期间，用户调用 `$d-mode`、`$t3-council`、`$t3-impl`、`$t3-verify` 一律解释为**该单任务的执行方式**，不把主会话切回直接编码或重验证。
4. **落地模式（按仓库规则选一）**：
   - `working-tree`（默认，适用于需人工 `git diff` / 提 MR 的仓）：所有改动先合入本地私有暂存分支 `pm/staging`，再以未暂存修改自动落回主目录；绝不修改用户分支 `HEAD`、暂存区，也不执行 `git push`。
   - `ship`（适用于仓库 `AGENTS.md` 或用户明确授权直接提交推送并部署的仓，如个人/自有服务仓）：改动合入 `pm/staging` 并验证后，由主会话串行推送远端主干并调 `pm_ctl.py ship-mark`，不往主目录落未暂存修改，彻底避免主目录手改阻塞合入或上线。

**工程品味底座**：若当前会话尚未加载 `t-mode`，先读取同级 `../t-mode/references/principles.md`（未安装则跳过），将其 10 条原则用于任务拆解、风险分级与收口判断，不覆盖上文控制面边界。

工具脚本：同级目录 `scripts/pm_ctl.py`（所有命令支持 `--json`，状态统一存在 `<git-common-dir>/pm/`，零污染工作区）。

---

## 1. 启动与状态对账

首次进入，或发生上下文压缩、服务重启后：
1. 调用 `orchestrator_capabilities` 并核验 `~/.config/t3-collab/config.json`（已核验且未切 provider 时直接复用）。配置缺失或目标模型不可用时立即报错停止，不私自替补。
2. 调用 `t3_thread_list` 确认主会话自身的 `threadId` 与所在侧边栏分组 `group`；若主会话尚未归组，用项目名调 `t3_thread_group` 建一个组把主会话放进去，供后续所有子线程共用。
3. 在 git 仓内运行：
   `python3 <skill_dir>/scripts/pm_ctl.py --json init [--land-mode working-tree|ship] --main-thread-id <主线程ID> --group-id <gid> --group-name <gname>`
   （恢复或对账时跑 `status`）。
4. **本地 Web 看板按需开启**：日常看进度、看细节、直接 steer 全用 T3 原生侧边栏线程完成，**默认不启动看板**；仅用户需要多单总览时跑 `pm_ctl.py --json serve --daemon` 并 `preview_open`。

---

## 2. 四档自动分流（按 `~/.config/t3-collab/config.json` 分工）

收到用户新请求，由主会话自主判断归入以下 4 档（不让用户选载体；用户显式点名模型、`$d-mode` 或要求 `fork` 时优先按点名走）：

| 档位 | 适用场景 | 载体与隔离 | 模型来源 |
|---|---|---|---|
| **1. 直接处理** | 小问答、查账本、极轻查证 | 主会话直接做 | 主会话自身 |
| **2. 后台只读** | 纯调研/查因、`$t3-council` 多模型讨论 | 后台 `delegate_task`（不刷屏侧边栏） | 按 `workflow.council` 并行（单模型调研用 `profile=research`），汇总回主会话 |
| **3. 常规改活（默认）** | 没打 `$d-mode` 的代码 / prompt / UI 改动、小修、新需求 | **`t3_thread_launch`**（自带独立 worktree `pm/task-<Tk>`）+ **`t3_thread_group`** 归入主会话同组 | **按 `workflow.implement` 自动选**：代码 → `implement.code`，prompt → `implement.prompt`，UI → `implement.ui`（缺省 `claude.standard`） |
| **4. 重型 / 上下文延续任务** | 显式打了 **`$d-mode`**，或主会话判断任务强依赖当前长对话未落盘上下文 | **`t3_thread_transfer(action="fork")`**（继承主会话完整上下文与同组）+ 首条消息触发 **`t3_worktree_handoff`** 迁入独立 worktree | 继承主会话模型作该任务的局部主控；若为 `$d-mode`，在其内部自主调度全套 `config.json`（council → impl → verify → fix） |

### 派发前写集检查（所有改活任务必做）
先划定非空且**尽可能细到文件或独立新模块**的 `write_set`（避免粗划整个目录制造伪串行），并运行 `pm_ctl.py --json check-conflicts --write-set <路径...>`：
- **不相交**：`task-add` 登记并立刻派发。
- **撞上主目录手改**（`working-tree` 模式下 `home_drift_overlaps` 非空）：先告知用户涉及哪些文件，由用户决定先收起手改还是交给子线程一并带上。
- **与在途任务 `Tk` 写集重叠或属于同一需求的追加要求**：
  - 方向仍成立：记 `pm_ctl.py task-delta Tk --text "<增量>" [--add-write-set ...]`，并直接 `t3_thread_send(threadId=<Tk线程>, mode="steer")` 同步给该可见子线程消化（无需重开）。
  - 旧方向已作废：先中断并取消该任务（`t3_thread_interrupt` + `task-update Tk --phase cancelled` + `cleanup-worktree Tk --force` + `t3_thread_organize(settle)`），再派新任务。
- **存在真前后依赖**（必须消费上游未产出结果，或同文件确实无法拆成独立输出）：才登记 `--phase queued --depends-on Tk`，等 `Tk` 合入 `pm/staging` 后立刻派发；若仅是只读共享输入或可写独立结果文件，直接拆细写集并行。
- **高风险改动**（涉及鉴权、核心引擎或大改，未打 `$d-mode`）：登记 `--review-required`，子线程交回后主会话在合入前顺手补 1 轮异构只读 `delegate_task` 复核（按 `workflow.verify` 选异构模型）。

### 第 3 档 `t3_thread_launch` 精确调用
- `title`: `[<Tk>] <简短中文标题>`
- `modelSelection`: `{ instanceId, model, options }`（来自 `config.json` + `orchestrator_capabilities` 核验结果）
- `workspaceStrategy`: `{ type: "worktree", branch: "pm/task-<Tk>", baseRef: "pm/staging", startFromOrigin: false }`
- 先用 `task-add` 登记任务。调用 `t3_thread_launch` 时省略 `message`，建好后调用 `t3_thread_group(action="group", threadId=<newId>, group=<主线程group>)`，再用 `pm_ctl.py task-update <Tk> --carrier thread_launch --child-thread <newId> --thread-link <link>` 绑定线程，随后用 `t3_thread_send` 发任务书。

### 第 4 档 `fork` 精确调用
- 先用 `task-add` 登记任务，再调用 `t3_thread_transfer(action="fork", title="[<Tk>] <简短中文标题>")`（继承主会话上下文与分组）。用 `pm_ctl.py task-update <Tk> --profile d-mode --carrier thread_fork --child-thread <forkId> --thread-link <link>` 绑定线程后，再发首条消息。
- 立即调用 `t3_thread_send(threadId=<forkId>, mode="auto", message=...)`：首行要求该线程**第一步调用 `t3_worktree_handoff(branch="pm/task-<Tk>", baseRef="pm/staging", startFromOrigin=false, continuationPrompt="...")`** 迁入独立 worktree（若主会话本身已在 worktree 中导致 `t3_worktree_handoff` 不可用，则退回第 3 档 `t3_thread_launch` 带浓缩背景）。

---

## 3. 子线程执行与回调契约（写进每个可见任务书）

每个第 3 / 第 4 档子线程的任务书必须包含以下契约：
1. **同步基线**：进入独立 worktree 后先执行 `python3 <skill_dir>/scripts/pm_ctl.py --json sync-worker --task-id <Tk>`（绑定工作树路径与 `worker_base_sha`）。
2. **范围与验证**：写明目标、非目标、精确 `write_set`、必跑验证入口（独立临时目录/端口），并要求先读已安装的 `t-mode/references/principles.md`；第 4 档 `$d-mode` 任务同时要求读取 `<d-mode 目录>/SKILL.md` 并按其完整推进到验收通过（不含 push 与部署）。
3. **绝对红线**：只在自己的 worktree 编码、测试；**严禁 `git commit`、`git push`、修改主目录或 `staging-wt`、以及直接部署任何共享/线上环境**（所有合入、推送与部署统一交由主会话协调）。
   - **大体积临时目录与磁盘红线**：产生大型克隆、快照或测试产物前，用 `df -h` 核实可用空间。优先复用 Git 对象和已有缓存，在空间充足且项目允许的位置使用独立临时目录，完成后清理。
4. **欢迎用户直接 steer**：用户在当前子线程里直接发消息调整方向或扩范围时，照常响应并完成验证；若改动超出了初始 `write_set`，在回执里如实列明即可。
5. **完成 / 受阻自动回调主会话**：
   - 先用 `pm_ctl.py task-update <Tk> --summary "<一句话结论>"` 记账；
   - 再调用 **`t3_thread_send(threadId="<主线程ID>", mode="auto", message="...")`** 发精简结构化回执唤醒主会话，固定包含：① 任务号 `<Tk>` 与状态（`done` / `blocked` / `needs_decision`）；② 改动文件与核心结论；③ 最后一次改代码后的验证命令、退出码与真实通过数；④ 本 worktree 绝对路径与分支名；⑤ 是否产出需要主会话同步给其他在途线程的新约束/架构决定。

---

## 4. 主会话唤醒、合入、Deploy Train 与自动清理

主会话收到子线程的 `t3_thread_send` 回执（或在用户追问时用 `t3_thread_read` 兜底检查在途线程）后：

1. **复核与合入（Merge Train）**：
   - 若标了 `--review-required` 且尚未复核：派 1 轮异构只读 `delegate_task` 审该 `worktree` 的 diff 与验证结果，通过后合入；有必修缺陷则用 `t3_thread_send` 让该子线程定点修完再回报。
   - 串行合入并立即清理 worktree：
     `python3 <skill_dir>/scripts/pm_ctl.py --json merge <Tk> --from <worker_wt> --check-write-set --allow-disjoint-expansion --cleanup-worktree`
     - 若用户直接 steer 扩出了写集且与其他在途任务不相交，`--allow-disjoint-expansion` 自动扩写集放行；若撞上其他在途任务，脚本报错并列清冲突方，由主会话协调。
     - 若出现三方合并冲突：脚本保持 `staging-wt` 干净，主会话发 `t3_thread_send` 让该子线程在自己的 worktree 跑 `sync-worker --carry-from ...` 对齐最新 `pm/staging`、解冲突重验后再合。
2. **自动收口侧边栏线程 & 放行下游**：
   - 改活任务在合入且 worktree 清理成功后、纯讨论/调研类 fork 在结论交接完成（必要时先 `t3_thread_transfer(action="merge_back")`）后，立即调用 `t3_thread_organize(threadId=<子线程ID>, action="settle")` 自动收口该线程（不再残留一堆 `Done`）；用户要求整理当前分组时，也可用 `t3_thread_list` + `t3_thread_read` 盘点同组已结束的存量 fork 并逐个 `settle`。
   - 检查是否有 `queued` 任务 `--depends-on <Tk>`，有则立即派发。
   - 若回执标明了影响全局的新决定，检查账本中活跃任务，只向受影响的在途子线程发 `t3_thread_send(mode="steer")` 同步最新约束。
3. **落地与无阻塞部署协调（Deploy Train）**：
   - **`working-tree` 模式**：`merge` 默认已自动将新增改动以未暂存修改落回主目录（若因暂存区非空或用户手改被暂缓，按 `auto_handoff.reason` 处理，不影响其他任务合入）。
   - **`ship` 模式**：主会话在干净的 `staging-wt`（或独立临时 worktree）将新提交变基/合入远端主干并 `git push`，随即记录 `pm_ctl.py ship-mark --sha <staging_sha> --remote-sha <pushed_sha>`。
   - **共享环境单写者部署（绝不互相 block）**：当本轮需要部署到共享环境（如测试或预发环境）时，走原子租约循环：
     1. 调 `pm_ctl.py --json deploy-claim --target <环境名>`：
        - `claimed: false` 且 `reason: deploy_in_progress` → 当前已有部署在跑，**直接返回不阻塞**（合入与清理已完成，当前部署收尾时会自动合班带走这批新改动）。
        - `claimed: false` 且 `reason: blocked_by_downstream` → 存在未完成的下游依赖任务，等完整里程碑齐了再上。
        - `claimed: true` → 拿到 `lease.lease_id` 与 `deploy_sha`（**始终从该干净提交 SHA 部署，绝不 rsync 主目录**）。
     2. 执行部署；失败调 `deploy-fail --lease-id <id> --reason "<原因>"` 释放锁。
     3. 成功调 `deploy-finish --lease-id <id>`：若返回 **`needs_follow_on_deploy: true`**（说明部署期间又有无关任务合入），立刻再跑一次 `deploy-claim` 把新合入的改动合班发出去，直到追平。
4. **整轮收尾**：用户确认结束本轮编排时，跑 `pm_ctl.py cleanup --drop-branches`（未落回/未 ship 的提交会自动拦截防丢代码）。

---

## 5. 极简状态汇报

每次回复末尾附 3~6 行紧凑状态（只列活跃任务与本次刚合入/刚部署的条目，所有顶层线程必须附 verbatim `link`）：

```text
[project-manager] 模式 working-tree/ship · 暂存 pm/staging（已合 N 单，待部署 M 单）
- T1 [launch · codex.heavy] implement · 修复 XX 逻辑 · [T1 线程](t3-thread://...)
- T2 [fork · d-mode]        verify    · 验证架构重构 · [T2 线程](t3-thread://...)
- T3 [launch · claude]      merged    · 清理文案（已清 worktree 并 settle）
```

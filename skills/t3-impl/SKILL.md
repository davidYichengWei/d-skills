---
name: t3-impl
description: 在 T3 Code 中将已确认的方案与改动边界按产物类型（代码 / agent prompt）委派给配置的实现模型落地并自测（混合任务契约可锁且写集不相交时并行），再由主控亲自审阅 diff、补齐并确认测试通过以完成实现验收。用户显式调用 `$t3-impl` 时使用。
argument-hint: "[light|mid|standard|heavy] [可选模型覆盖] [要实现的目标或补充约束]"
disable-model-invocation: true
---

# T3 定向实现委派（Implement）

把方案细节和边界讲清楚后，按产物类型（代码 vs agent prompt）交给对应实现模型落地并完成自测，再由主控亲自完成代码验收、测试闭环与后续推进。

**PM 模式**。按 `project-manager` 第 2 节交给独立工作树中的负责人。负责人自行规划、实现、自测，PM 统一验收与合入。不要对同一工作再次派实现者。

**工程品味底座**：若当前会话尚未加载 `t-mode`，先读取同级 `../t-mode/references/principles.md`（未安装 `t-mode` 则跳过），将其中 10 条工程原则用于主控拆解方案、目标一致时直接实现、审阅 diff 与验测闭环；不改变本文件的产物分流、工作区边界与控制面规则（子模型通过 `worker.md` 同步挂载同一份原则）。

## 1. 环境与配置前置检查

1. 调用 `orchestrator_capabilities`（本线程已有成功结果且未切换 provider 时可直接复用）。若当前会话无 T3 编排通道（既无直接的 `delegate_task` 工具，也不存在 `T3_ACP_MCP_NODE` 的 `acp-mcp-call` 通道），**立即报错停止**，提示该 skill 仅限 T3 Code 内使用，严禁回退去拼 `codex exec` / `claude -p` 等外部模型 CLI（若 `delegate_task` 未直接暴露为 MCP 工具但存在 `T3_ACP_MCP_NODE`，直接走 T3 官方 `acp-mcp-call delegate_task`）。
2. 读取 `~/.config/t3-collab/config.json`（确认 `version == 1`）。若配置缺失、格式无效，或本次需用到的目标 `(provider, model, options)` 不在 `orchestrator_capabilities` 可用清单（`canRunChildTask: true` 且选项合法）中，**立即停止并直接报告 `~/.config/t3-collab/config.json` 缺失或失效的具体条目与原因**，严禁私自替补其他模型或 provider。
3. 识别主控厂商 `self_vendor`：统一按 `inheritedModel` 前缀识别（`claude-*` → `claude`，`gpt-*`/`o1*`/`o3*`/`o4*` → `codex`，`gemini-*` → `gemini`，`grok-*` → `grok`，其余 → `unknown`）。

## 2. 解析执行模型与档位

- 用 `python3 <同级 t3-setup>/scripts/resolve.py implement.code` 解析对应工作流（按产物替换为 `implement.prompt` 或 `implement.ui`）。支持 `light / mid / standard / heavy`。只在用户明确覆盖档位时传 `--tier`，否则保留条目档位，裸别名取 standard。PM 已为本任务选定的目标优先于默认偏好，不向其他环节传递升档。
- **产物类型判定（`code` vs `prompt` vs `ui`）**：
  - **`ui` 类**：给人看的 Web 界面设计与前端代码（HTML / CSS / JS 与交互 Demo）→ 遵循 `uiux-taste` 读取 `workflow.implement.ui`（支持 `"<alias>.<tier>"` 如 `"claude.heavy"` / `"claude.standard"`、裸别名或 `{"provider", "model", "options"}`；缺省回退 `claude.standard`），与 `project-manager` 保持单一口径；
  - **`prompt` 类**：直接给 agent/LLM 消费的指令文本——如 `SKILL.md`、`AGENTS.md`/`CLAUDE.md`、`rules/*.mdc`、`agents/*.md`、专门的 system prompt / subagent brief / review 模板文件，或以撰写/重写 prompt 文案为主的改动；
  - **`code` 类**：业务逻辑、后端接口、脚本、CLI、测试、配置等；改代码顺带微调几句普通日志或报错文案仍归 `code` 类，不强行拆分。
- **执行模型与分流**：
  - 若用户显式点名某个已配别名，本次全按点名执行，不自动分流；
  - 否则按产物类型选模型（`code` → `implement.code`，`prompt` → `implement.prompt`，`ui` → `implement.ui` 缺省 `claude.standard`）：
    - **单一类型任务** → 直接派对应模型；
    - **混合任务**。同一功能共享大量接口细节或需要反复联调时，由一位负责人完成。能独立验收才拆开，先确定共享契约和不重叠的写集。
      - **后端 API/投影 + 消费它的前端（默认串行：先后端、再前端）**：先让后端落地并通过单测与真实数据投影核验，再把真实后端交给前端实现与浏览器回归，**禁止前端在并行期间用静态假字典长期覆写真实后端字段**；
      - **接口稳定且验证不互相依赖的混合任务（如 `code` + `prompt`）**：**并行推进**——将至少一方派到 `isolation: "worktree"`（非 `project-manager` 模式下若某一方与当前会话的 provider、模型、options 都一致，主控可在当前工作区直接推进该方，同时异步把另一方派往 `isolation: "worktree"` 并行；`project-manager` 模式下双方均走独立 worktree 线程并经 Merge Train 合入）。
- 只有 provider、模型和 options 均与目标一致，且未要求隔离或另派、当前会话也非 PM 主控时，才直接实现。目标不同要按配置派发，不能仅凭厂商相同就用主会话代做。

## 3. 准备交接上下文与基线

派发前，主控完成三件事：
1. 明确写出要落地的**目标与已定方案细节**，同时列出**明确不做**的范围；给出精确的**允许修改文件路径/模块边界**、关键代码锚点及必跑构建/测试入口。拆开并行时，先锁定代码与 prompt 之间的**接口契约**（占位符变量名、输出 schema、文件路径与加载方式），并确保两步的允许写入边界互不重叠。
2. 记录当前工作区基线：`git status --short` 与 `git diff --stat`（如有已有改动）。
3. 外部平台资料默认由子 agent 按需读取；仅当明确知道目标模型缺对应平台 MCP 权限或导出代价极高时，才代取为原始文本路径。

## 4. 派发可写 Delegate（无依赖则并行，有依赖才串行）

为每个需委派的步骤调用 `delegate_task`（传入配置中校验过的 `target: { providerInstanceId, model, options }`、`mode: "async"`、新的 `clientRequestId`；单步实现默认在当前工作区修改，混合任务并行或需要隔离实验时使用 `isolation: "worktree"`）。按返回的 `next` 等待完成，不轮询不 `sleep`；在当前工作区有子 agent 运行期间主控不修改工作区文件（子 agent 跑在独立 `worktree` 且写集不重叠时，主控可同步推进本工作区的另一半实现）。混合串行任务须等前一步返回并核对边界后再启动下一步；并行 `worktree` 子任务返回后由主控核对边界并将其增量干净合回当前工作区（`project-manager` 下走 Merge Train）。

brief 必须写明以下契约：
- **第一行**：brief 第一行写「先读 `<d-mode 目录绝对路径>/worker.md`」，那里是所有子 agent 共用的规则（门槛、阻断标准、模型限制、红线）；
- **数据形状**：涉及状态、分支多或跨文件重复判断的逻辑，主控在派发前写明数据结构和组织方式（状态机、表或注册表、按 id 配对的记录、写入方直接记下的事实），实现方照此写逻辑。实现中发现只能靠阈值或按文本句式去猜状态时，先停下报告缺的是哪个事实，不自行加启发式；
- **目标与方案细节**：做什么、明确不做什么、已锁定的接口/约束；
- **允许写入边界与锚点**：精确路径范围与相关源码/文档路径；
- **最小改动守卫**：只做满足已定方案的最小改动，优先删减或收窄逻辑；**严禁为过测试或防低概率边角自行添加方案未要求的防御分支、兼容层、多余抽象或顺手重构无关代码**；
- **必跑验证**：要求执行的构建、单测或受影响测试入口；
- **工作区红线**：直接在当前工作区修改；**严禁 `git add`、`git commit`、`git push`、触碰范围外的已有未提交改动、对外写操作或再发起跨模型委派**；
- **越界停止条件**：若发现方案前提不成立，或正确实现必须修改范围外文件/改变已定契约，先停下向主控报告原因与建议，不擅自扩写；
- **交接要素**：实际新增/修改/删除的文件与关键取舍 + **最后一次改代码后**执行的构建/测试命令、cwd、exit code 与输出摘要 + 未跑检查或残留风险。

## 5. 主控验收与收口

子 agent 返回后（混合任务在各步完成后统一复核），主控必须执行：
1. **核对工作区边界**：检查 `git status --short` 与 `git diff --stat`，确认暂存区为空、无新增 commit、改动文件未越界（若子 agent 因越界停止条件回报主控，属明确合理依赖且不改用户已定契约时主控可直接调整边界继续派发，仅在涉及需用户拍板的契约变更或风险取舍时才停下询问）。
2. **主控亲审代码与测试闭环**：**完整审阅 `git diff`** 核对实现是否忠实贴合已定方案、无逻辑漏洞，并**显式检查是否存在非必要 diff 膨胀、未要求的防御分支或顺手改动**（发现多余膨胀直接裁减并重验）；混合任务还须核对代码与 prompt 之间的变量名、输出 schema 与加载路径完全一致。核查 delegate 的构建与测试结果是否覆盖最后一次改代码后的状态且足够充分——**若覆盖充分、原始命令/退出码/通过数齐全且主控审后未再改代码，直接复用该实测结果（不重复跑同一套耗时构建/单测）**；若有未覆盖项、有需主控环境执行的验证，或主控补修了问题（含并行 `worktree` 合回后的联合验证），**由主控亲自补跑并确认测试通过**。发现小问题主控直接修并重验；发现较大偏差或未完成项直接新开 `delegate_task` 补修并重验（不向旧 `childThreadId` 发 `t3_thread_send`），不要把未验完的半成品停下来丢给用户。
3. **自主推进与简洁汇报**：若用户本次请求在实现之后还有已明确的其他步骤，验收通过后直接继续自主推进，**不要在此人为中断**；待本次请求完整收尾后再简洁汇报执行模型与档位（混合任务列清各步分工）、实际改动范围、主控代码复核与实测结果、残留风险。**严禁在输出中建议、提醒或引导用户调用任何 `$t3-*` skill。**

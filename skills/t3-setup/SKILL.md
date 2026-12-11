---
name: t3-setup
description: 生成或校验 T3 Code 跨模型协作共享配置（~/.config/t3-collab/config.json），为各厂商设置 standard / heavy 两档模型与默认分工。用户显式调用 `$t3-setup` 时使用。
argument-hint: "[可选：说明偏好调整，或直接运行检查与生成配置]"
disable-model-invocation: true
---

# T3 跨模型配置（Setup）

初始化或更新 `~/.config/t3-collab/config.json`，供 `$t3-council`、`$t3-impl`、`$t3-verify` 共用。

## 1. 环境检查（快失败）

调用 `orchestrator_capabilities`。若当前会话无 T3 编排通道（既无直接的 `delegate_task` 工具，也不存在 `T3_ACP_MCP_NODE` 的 `acp-mcp-call` 通道），**立即报错停止**，提示该 skill 仅限 T3 Code 内使用；严禁回退去修改其他配置文件或调用外部模型 CLI。

## 2. 读取已有配置

检查 `~/.config/t3-collab/config.json` 是否存在：
- 若存在，读取其中已有的 `models` 与 `workflow` 偏好；重跑时保留仍有效的用户选择，标出已下线、不可用或 `options` 不再合法的条目。
- 若不存在，准备按首次配置流程引导确认。

## 3. 盘点可用原生 Harness 与模型

从 `orchestrator_capabilities` 的 `providers` 中筛选已启用且 `canRunChildTask: true` 的原生 harness：
- `claudeAgent`（别名 `claude`）
- `codex`（别名 `codex`）
- `antigravity`（别名 `gemini`）

除非用户明确要求配置其他 provider（如 `cursor`），否则不展开重复暴露的模型列表。

逐个检查候选模型的 `options` 字段，记录真实的参数键与允许枚举（如 `effort`、`reasoningEffort`、`thought_level`）。同一 provider 下不同模型的最高档位上限可能不同，必须逐模型核对枚举值，不得凭经验猜。

## 4. 确认两档模型与默认工作流

基于本机实时可用的模型列表（与已有配置，如有），按厂商**逐个确认**，再确认默认工作流（使用结构化提问工具，推荐项放首位并标 `(Recommended)`）。**严禁把模型与思考档位、或 `standard` 与 `heavy` 打包成少量固定组合让用户二选一。**

- **逐厂商独立选择（每个厂商一轮，拆成 4 个独立问题）**：
  - `standard` 档（日常讨论、实现与常规验收）：先选模型、再选对应思考档位；
  - `heavy` 档（重要设计、疑难排查或显式升档）：先选模型、再选对应思考档位；
  - 模型选项列出该 provider 实时可用的全部原生候选模型，思考档位选项列出该 provider 真实的完整枚举（不同模型上限有差异时在选项中标明），允许自由组合任意「模型 × 思考档位」。
- **最后独立确认 `workflow` 映射（拆成 6 个独立问题）**：
  - `council`（多选，支持裸别名或 `"<alias>.<tier>"` 如 `"codex.heavy"`，默认推荐 `["claude", "codex", "gemini"]`，三家异构便于第 2 轮匿名交叉质证避免 1v1 僵局）
  - `implement.code`（单选，代码实现默认模型，默认推荐 `"codex"`）
  - `implement.prompt`（单选，agent prompt / skill / rules 撰写默认模型，默认推荐 `"claude"`）
  - `implement.ui`（单选，给人看的 Web 界面设计与前端代码默认模型，支持 `"<alias>.<tier>"`，默认推荐 `"claude.heavy"`）
  - `verify`（多选，支持裸别名或 `"<alias>.<tier>"` 如 `"codex.heavy"`，默认推荐 `["claude", "codex", "gemini"]`）
  - `patrol`（巡检三档，各单选：`mechanical` / `judgment` / `deep`，默认推荐同一家族的梯度 `"claude.light"` / `"claude.mid"` / `"claude.standard"`；`light`、`mid` 是可选 tier，用到时在对应别名下补上，如 Haiku 低档、Sonnet 中档）。重跑时保留已有的 `patrol` 和可选 tier。

## 5. 校验并写入配置

用户确认后，再次对照 `orchestrator_capabilities` 核验每一条 `(provider, model, options)` 均存在且枚举合法；确保 `~/.config/t3-collab/` 目录存在，写入 `~/.config/t3-collab/config.json`：

```json
{
  "version": 1,
  "models": {
    "gemini": {
      "provider": "antigravity",
      "standard": { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } },
      "heavy":    { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } }
    },
    "claude": {
      "provider": "claudeAgent",
      "standard": { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } },
      "heavy":    { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } },
      "light":    { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } },
      "mid":      { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } }
    },
    "codex": {
      "provider": "codex",
      "standard": { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } },
      "heavy":    { "model": "<model-id>", "options": { "<nativeKey>": "<value>" } }
    }
  },
  "workflow": {
    "council":   ["claude", "codex", "gemini"],
    "implement": {
      "code":   "codex",
      "prompt": "claude",
      "ui":     "claude.heavy"
    },
    "verify":    ["claude", "codex", "gemini"],
    "patrol":    { "mechanical": "claude.light", "judgment": "claude.mid", "deep": "claude.standard" }
  }
}
```

写入后直接输出文件路径与最终生效的模型、档位和默认分工摘要即可，**不附带任何调用其他 `$t3-*` skill 的建议**。

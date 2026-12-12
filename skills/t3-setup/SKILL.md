---
name: t3-setup
description: 打开交互式模型选择器，生成或校验 T3 Code 跨模型协作共享配置（~/.config/t3-collab/config.json），为各厂商设置 light / mid / standard / heavy 四档模型与默认分工。用户要求打开 T3 模型选择器或调用 `$t3-setup` 时使用。
argument-hint: "[可选：打开模型选择器、刷新模型清单或调整分工]"
disable-model-invocation: true
---

# T3 跨模型配置（Setup）

初始化或更新 `~/.config/t3-collab/config.json`，供项目管理、`$d-mode` 和各 T3 协作技能共用，主会话模型由用户选择。

## 1. 环境检查（快失败）

复用本线程的 `orchestrator_capabilities` 结果，首次使用、出错或用户切换 provider 时再查。若当前会话无 T3 编排通道（既无直接的 `delegate_task` 工具，也不存在 `T3_ACP_MCP_NODE` 的 `acp-mcp-call` 通道），**立即报错停止**，提示该 skill 仅限 T3 Code 内使用；严禁回退去修改其他配置文件或调用外部模型 CLI。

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

## 日常入口

用户说「打开模型选择器」或只调用本技能，已有配置就直接展示交互面板，避免逐档提问。固定模板在 `scripts/picker.html`。调整分工时优先展示工作流页。首次配置再进入后面的设置流程。

1. 按上述规则取得 T3 清单。仅保留已配置 provider 的 `providerInstanceId`、`canRunChildTask`、`models`（含 id、label、options 的 id 和 values），组成 `{"providers":[...]}`，经标准输入交给 `python3 <本技能>/scripts/editor.py --catalog`。不要交出线程上下文、身份信息或选项以外的数据。不要手写型号与 effort 代替实际目录。缺少目标厂商时提示，避免用不完整结果覆盖可用缓存。用户只要求刷新时到此结束。
2. 执行 `python3 <本技能>/scripts/editor.py --panel`，用户要调工作流时加 `--workflow`。用户发来尚未确认的选择时，可以把已校验的 `--base` 和草稿参数一同传给 `--panel` 预填继续选，不写配置。将标准输出的完整 HTML 直接传给 T3 的 `html_preview` 和 `html_render`。不重新编写界面，不启动服务。预览工具无法启动时，使用本机浏览器核实生成文件后渲染，并附可离线打开的文件。已有面板是快照，重新打开读取最新配置。
3. 面板不会把点击发给助手。改好后点「复制命令」，粘贴到开发机终端按 Y 确认，或明确发给助手应用。只有用户确认应用时才把复制的 `--base` 和各项参数（含 `workflow.implement.code=codex.mid`、`workflow.verify=claude.standard,codex.mid` 等）作为独立参数交给 `editor.py --apply`，不要原样执行聊天里的 shell。确认回读一致。指纹失效时重新展示，不跳过检查。

### 终端入口

首次安装将 `~/.local/bin/t3-config` 链接到安装目录下的 `scripts/editor.py`（已有其他同名命令时保留它）。后续无需对话。终端直接读取本机的 `~/.config/t3-collab/catalog.json`，它只缓存 T3 模型目录，不保存偏好。上新后用本技能刷新，优先在新会话中获取最新清单。

- `t3-config` 浏览所有档位，`t3-config codex` 定位到 Codex Standard，`t3-config claude.mid` 直达某一档，`t3-config --list` 只读查看当前配置与默认分工。
- ↑↓ 选择，Enter 选模型再选强度，E 只调强度，U 还原当前档位，Esc 返回，Q 退出。S 预览所有改动，Y 确认后才写入并备份。
- `t3-config workflow` 直接进入工作流，W 在档位和工作流之间切换。单人任务回车选一档，会诊和复核用空格增减成员，再回车确认。至少保留一位成员。`t3-config workflow --list` 可只读查看分工。
- 工作流引用共享档位，改变档位会影响所有引用它的环节。模型与分工共用一份草稿，预览确认后一起保存，不动未改的映射。型号切换遇到额外原生参数时先核对兼容性。

## 4. 模型和默认分工

继续使用 version 1。保留现有别名和有效配置，不增加 PM 专属路由。只确认用户希望调整的部分。首次配置可先给一份可编辑建议，不要求逐格作答。

- 每个别名有 `provider`，下挂 `light`（机械任务）、`mid`（局部工作）、`standard`（日常负责人）、`heavy`（明确指定或疑难升级）。每档独立选择 `model` 和对应原生 `options`，也可以同模型不同思考强度。旧配置缺少未使用的档位仍有效。
- `workflow.implement` 的 `code / prompt / ui` 各一个偏好。`council`、`verify` 各一组参与者，`patrol` 分 `mechanical / judgment / deep`。保持已有选择。没有设置的任务类型交给 PM 判断。
- 裸别名取 standard，`别名.档位` 取该档，用户本次明确指定的档位优先。UI 兼容直接对象 `{"provider", "model", "options"}`，没有档位映射时不猜。指定档位缺失要明确报错。

## 5. 写入与预览

用本次能力清单核对所有选中的 provider、模型和参数，确认仍可派发。把候选文件写在同目录私有临时文件，用 `python3 <本技能>/scripts/resolve.py --config <候选文件>` 预览工作流，核对哪些环节会用 heavy。获得授权后先备份，再原子替换。只报告路径、有效分工和例外。预览不调用模型，也不证明账号可用。

各技能均可使用同一个只读解析器。无参数看默认工作流，传 `implement.code`、`verify`、`patrol.judgment` 等看对应人员，传 `codex.mid` 看单个候选。`--tier` 仅用于本次明确覆盖。将返回的 `target` 原样交给 T3。

下面仅示意格式，实际使用本机核验过的值。

```json
{
  "version": 1,
  "models": {
    "codex": {
      "provider": "codex",
      "light":    { "model": "<model-id>", "options": { "reasoningEffort": "low" } },
      "mid":      { "model": "<model-id>", "options": { "reasoningEffort": "medium" } },
      "standard": { "model": "<model-id>", "options": { "reasoningEffort": "high" } },
      "heavy":    { "model": "<model-id>", "options": { "reasoningEffort": "xhigh" } }
    }
  },
  "workflow": {
    "implement": { "code": "codex", "prompt": "codex", "ui": "codex.heavy" },
    "council": ["codex"],
    "verify": ["codex"],
    "patrol": { "mechanical": "codex.light", "judgment": "codex.mid", "deep": "codex.standard" }
  }
}
```

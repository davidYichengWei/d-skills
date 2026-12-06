# manifest.json 格式

```json
{
  "models": [
    {
      "name": "LeaseHandoff",
      "phase": "implementation",
      "spec": "LeaseHandoff.tla",
      "configs": ["LeaseHandoff3.cfg"],
      "depth_configs": ["LeaseHandoff5.cfg"],
      "check_deadlock": false,
      "mutations": [
        {
          "name": "MutSkipEpochCheck",
          "config": "mutations/MutSkipEpochCheck.cfg",
          "breaks": "SingleActiveOwner",
          "patch": "mutations/MutSkipEpochCheck.patch",
          "edits": [
            {"file": "pkg/lease/manager.go",
             "find": "if req.Epoch < m.epoch { return ErrStaleEpoch }",
             "replace": "// epoch check omitted"}
          ]
        }
      ],
      "covers": [
        {"file": "pkg/lease/manager.go",
         "function": "Manager.Renew",
         "action": "RenewLease"},
        {"file": "src/coordinator/scheduler.py",
         "function": "Scheduler.dispatch",
         "action": "DispatchTask"},
        {"file": "docs/design-docs/lease/spec.md", "section": "4.2"},
        {"file": "config/protocol.yaml", "action": "ProtocolBounds"}
      ]
    }
  ]
}
```

| 字段 | 含义 |
|---|---|
| `name` | 模型名，`stamp.json` 按它记录 |
| `phase` | `design` 或 `implementation` |
| `spec` | 交给 TLC 的模块；用 MC 包装模块定义常量表时写包装模块 |
| `configs` | 主配置，必须全部穷举通过，决定盖戳；只放几分钟能跑完的规模 |
| `depth_configs` | 更大规模的深度配置，`run --depth` 才跑；超时记为有界，不决定盖戳，出现反例仍算失败；不计入模型哈希 |
| `check_deadlock` | 默认 `false`：模型允许系统停在没有可做之事的状态 |
| `mutations[].breaks` | 预期失败的性质名。TLC 对活性失败不报是哪一条，所以活性变体的 cfg 在 `PROPERTY` 下只列这一条，`run` 据此归属；列了多条时判为不符合预期 |
| `mutations[].patch` | 实现期的代码补丁，相对模型目录；`run` 会用 `git apply --check` 确认它仍能应用到当前代码 |
| `mutations[].edits` | 生成补丁的锚点编辑：`file` 相对仓库根，`find` 在文件里必须恰好出现一次，替换成 `replace`；同一文件的多条按顺序作用。`fv.py patch` 据此重写 `patch`，代码变了只需重跑它；锚点找不到或不唯一时报错，不猜位置 |
| `covers[].function` | 可选，按定义处写法指定函数级指纹。支持 C++（`Class::Method` / `Func`，重载加 `overload` 参数子串）、Go（`Type.Method` / `Func`）、Python（`Class.method` / `func`）、TypeScript/JS（`Class.method` / `func`）、Rust（`Type::method` / `func`） |
| `covers[].section` | 可选，spec 的 markdown 标题前缀，例如 `4.2`；哈希该标题到下一个同级或更高级标题之间的内容 |
| `covers[]`（仅 `file`） | 省略 `function` 与 `section` 时自动回退为整文件指纹（去注释/归一化空白），可用于配置、协议定义或任意语言源文件 |
| `covers[].action` | 对应的模型动作，只供读者对照 |
| `property_approvals` | 可选。`[{"property", "sha", "approval"}]`：用户批准某条性质改变含义（或删除）的记录。`sha` 取 `run` 报出的新哈希前 12 位，删除时写 `removed`；`approval` 写批准人、时间与理由。性质的含义哈希覆盖它的定义和它传递引用的状态谓词（带撇号的动作不算），记在 `stamp.json` 的 `properties` 里；与上次盖戳不同又没有匹配记录时，`run` 拒绝盖戳 |

函数指纹去掉注释、合并空白后取哈希，所以只改格式和注释不会触发复核。模型哈希包含 `spec` 及它在本目录内 `EXTENDS`、`INSTANCE` 的模块（递归），清单列出的主配置、变体 cfg 与补丁，以及清单里这个模型的条目（`depth_configs` 与 `description` 除外）。同目录的其他模型改动不会让它需要复核。

`stamp.json` 只记录本目录的文件。一个模型复制了另一个目录里模型的定义时，那些定义所抽象的函数也要列进它的 `covers`；否则代码改动只会提醒原模型复核，复制品不会被提醒。

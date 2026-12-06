# `verify-<app>` 结构与文件模板

供 `ui-verify` 创建与维护项目级验证 skill 时参照。每个具体项目落地时替换为真实路径、角色、命令与路由，不留占位符。

## 1. 标准目录布局

```text
<repo>/
  .agents/skills/verify-<app>/
    SKILL.md
    scripts/
      verify.py          # 统一入口：launch / doctor / reset / check / shot / stop
    features/
      README.md          # 索引、测试账号/角色、核心样本坐标、驱动约定
      <feature-1>.md     # 按用户功能面拆分，每文件 4 个固定小节
      <feature-2>.md
  .claude/skills/verify-<app> -> ../../.agents/skills/verify-<app>
  .verify/               # 加入 .gitignore；运行实例放 instance/，快照放 snapshot/，证据放 evidence/
```

## 2. `verify-<app>/SKILL.md` 必备章节

- **YAML frontmatter**：`name: verify-<app>`，`description` 写明应用名、界面表面与何时使用。
- **启动（Launch）**：`launch`（种子或复用本地快照）与 `launch --from <host>`（只读在线备份 + 凭据白名单 + 离线安全桩），写清就绪信号与实例目录。
- **体检（Doctor）**：`doctor` 只读检查进程归属、健康应答、源码指纹。
- **重置（Reset）**：有写操作时提供 `reset`，秒级从只读基线恢复可写副本。
- **驱动与检查（Check & Shot）**：`check`（视口、报错、横向溢出、静默截断、投影不变量）与 `shot`（角色、路由、宽度、动作），列出退出码语义（`0` 通过、`1` 发现问题或不可驱动、`2` 命令执行失败）。
- **面向黑盒走查的读者信息**：列出可用测试账号/角色、主要读者角色及其首要任务，指向 `features/README.md`，供 `uiux-taste` 黑盒走查 agent 直接消费（不泄源码实现细节）。
- **证据与清理（Evidence & Cleanup）**：写清 `.verify/evidence/` 落盘结构与 `stop` 只清实例、保留证据的边界。

## 3. `features/<feature>.md` 固定四小节（纯用户视角）

```markdown
# <功能名>

## 包含内容
- 用户在这里能看到什么信息、执行什么操作（不含代码函数名或内部表名）。

## 如何到达（用户视角）
- 登录角色与入口路径、点击顺序或前置数据条件（如「需至少一条失败状态任务」）。

## 驱动与观察
- 用 `verify.py shot` / `check` 或浏览器交互的具体命令与稳定定位线索（路由、按钮文案、`data-*` 属性）。
- 证明功能正常的可观察结果（含写操作后界面即时变化及刷新后持久化）。

## 易错点与边界
- 真实线上数据下的已知复杂形态（长文 Markdown、多分支、多轮重试、权限隔离、空态等）。
- 若种子或快照缺少前置条件，如实报告缺前置并记在这里，绝不放宽检查。
```

## 4. 线上快照凭据隔离红线

同步线上运行目录或日志时，采用**显式白名单**而非仅靠黑名单：
- 仅同步展示与审计真正读取的证据文件（元数据、结果摘要、事件流、审计摘要、diff 归档、脱敏日志）；
- 反向明示禁止同步任何 agent 隔离家目录（`home/`、`.claude`、`.gemini`、`.codex`、`.config`）、环境变量脚本（`env.sh`）、原始密钥/token 配置与线上有效 `sessions`；
- 本地副本库初始化时清空线上 `sessions`、重置本地统一测试密码，并重写绑定线上绝对路径的字段。

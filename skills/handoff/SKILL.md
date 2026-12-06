---
name: handoff
description: 把当前会话压缩成一份交接文档，交给另一个 agent 接手继续。
argument-hint: "下一个会话要做什么？"
disable-model-invocation: true
---

把当前会话整理成一份交接文档，让一个全新的 agent 能照着它继续把活干下去。文档写到操作系统的临时目录，不要放进当前工作区。

已经记录在其它产物里的内容——spec、plan、ADR、issue、commit、diff——不要再抄一遍，用路径或 URL 引过去就行。

如果用户传了参数，把它当作下一个会话的工作重点，据此调整文档的侧重。

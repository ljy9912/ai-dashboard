---
name: command-center
description: 用本地 cc 管理任务、拍板、收件箱、备忘录和统一事件总线。
---

# 看板工作流程

入口为本技能的 scripts/cc。它优先使用 CC_HOME，否则读 ~/.gemini/config/command-center.env；参数细节以 `cc 子命令 --help` 为准。下列命令在机主自己的项目中使用。

```sh
cc ns list
cc commander set --id dev-commander --ns work --name 研发总指挥
cc task upsert --id APP-1 --ns work --owner dev-commander --title "添加帮助页" --summary "验收：帮助页可从工具栏打开"
cc bus send --to dev-commander --from chief --kind dispatch --task APP-1 --summary "请实现帮助页并验证入口"
cc task upsert --id APP-1 --codex codex-dev
cc task log --id APP-1 --actor dev-commander --kind milestone --body "已验证工具栏入口"
```

要让用户选择方案，运行 `cc task choices --help`，选项包含 code、label 和 desc。网页上的选择或提问进入 inbox；Codex 完成通知进入 bus。两者的 ID 分开签收。回复用户追问用 `cc task reply`；补充过程信息用 `cc task log`。

```sh
cc wakeup dev-commander
cc watch --owner dev-commander --json
cc inbox list --owner dev-commander --unread
cc bus list --owner dev-commander
# 处理相应事项后，替换为刚收到的真实 ID
cc inbox ack 1
cc bus ack 2 --owner dev-commander
```

`cc memo` 管个人备忘录，`cc dossier` 管单个任务的长期约束；写入时用自己的身份。可用 `cc resource` 登记共享资源，`cc knowledge snapshot` 导出任务和资源 Markdown。生成的 SQLite、任务档案与快照均仅供本机使用。

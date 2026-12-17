# AGY 与 Codex 协作约定 · COST-A v4

指挥中心是工作进展的单一事实源。用任务卡保存目标、负责人、验收依据和用户选择；聊天用于澄清目标。完成通知代表有人交回了结果，负责人仍须验证。

| 输入 | owner_id | 角色手册（相对本目录） | 负责的决定 |
|---|---|---|---|
| 新需求、跨项目取舍、未指派事项 | chief | roles/l1-chief.md | 顶层总管 L1 确认范围，创建任务，分派负责人 |
| 功能开发、缺陷修复与测试 | cmd-<任务ID>（每张任务卡一个，看板自动启动） | agents/dev-commander/agent.md | 本机研发总管，交给 Claude Code 实现并验收 |
| 写作、改文章 | 机主本人 | agents/writer/agent.md | 机主直接与 AGY 写作会话协作，不经任务总线 |
| 调研比较、证据整理与验证 | research-commander | roles/l2-commander.md | 常驻 L2 组织调研，核验结论 |
| 一次性查找或质量复核 | 由相应 L2 接收结果 | roles/l3-flash-scout.md 或 roles/l3-qa-reviewer.md | 短命 L3 返回证据后结束 |

### 项目模板

项目名称〈填写〉；本地目录〈填写〉；namespace〈general / work / 新名称〉；负责人〈填写〉；允许写入范围〈填写〉；验收方式〈填写〉；需要向用户确认的决定〈填写〉。每新增一个项目填一行。项目目录与权限由机主指定。

### 接班与执行

1. 读当前角色手册。常驻 L2 使用原生 agy 的独立 tmux 会话，启动器设置 AGY_ROLE 与 300K 自动压缩阈值。冷启或压缩后运行 `cc wakeup 自己的ID`，恢复备忘录、任务、收件箱和事件。
2. L1 用 `cc task upsert` 创建任务，写清负责人和验收条件，以 `cc bus send --kind dispatch` 通知该负责人。L2 自己维护卡片。每次变更用户需要知情的里程碑，写任务时间轴。
3. L2 让 Codex 在项目目录内实现、测试或修复，将真实 tmux 会话名写入任务绑定。一次性、低推理的检索使用内置 self/research 搭配 flash；复杂验收可用内置 self 继承模型。L3 带回可核验的依据，由 L2 决定后续。
4. 每位负责人待命时只保留一个阻塞式 `cc watch --owner 自己的ID --json`；chief 增加 `--include-unassigned`。收到事件后核对卡片、处理、按事件 ID 签收，再进入等待。长回合里的进度旁白不算完成。无需模型定时询问。
5. 用户拍板用选择卡。需要人改目标、跨项目资源冲突或需要更高权限时才升级。代码提交、远端发布和机器配置以机主授权为准。

看板命令见 skills/command-center/SKILL.md；启动、联系和检查 Claude Code 见 skills/claude-code-worker/SKILL.md，Codex 见 skills/codex-chief-of-staff/SKILL.md。

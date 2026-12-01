---
name: codex-chief-of-staff
description: 在本机 tmux 中启动、联系与核对 Codex，向任务负责人交回结果。
---

# Codex 研发协作

在项目目录中执行下列命令。scripts 指本技能的 scripts 目录；首次登录与工作区授权请由机主在原生 Codex 界面完成。

```sh
tools="$HOME/.gemini/config/skills/codex-chief-of-staff/scripts"
cc task upsert --id APP-1 --ns work --owner dev-commander --title "添加帮助页" --codex codex-dev
"$tools/codex_spawn.sh" codex-dev "$PWD" "请按 APP-1 的验收条件完成帮助页"
tmux attach -t codex-dev
```

按 Ctrl-B，再按 D 可离开 tmux，任务继续运行。可用 `python3 "$tools/codex_board.py"` 查看会话和本机 Codex 账本。联系运行中的会话先试 `python3 "$tools/codex_msg.py" codex-dev --mode queue -m "请补充空输入测试" --dry-run`，确认目标、输入框为空、没有弹窗后去掉 --dry-run 发送。steer 用于当前回合纠偏；queue 在工作时排入后续。仅当本机 Codex 提供 queue 子命令时才用 --via cli。

`python3 "$tools/codex_tune.py" codex-dev --status-only` 读取设置。变更时按本机界面可用的模型名指定 --model 与 --effort；--default 和 --fast 可能改变全局偏好，请先问机主。首次登录、更新提示或不识别的界面请用 tmux attach 手工操作。

负责人用 cc watch 等待完成事件。可选 notify 对新会话生效；看板运行时也会检查已绑定的旧会话，结合活动标志和可用的回合记录识别完成。账本格式取决于本机 Codex 版本，找不到匹配时请到会话内核实。最终以项目文件和测试结果验收。

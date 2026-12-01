---
name: claude-code-worker
description: 在本机 tmux 中启动、联系与核对 Claude Code 会话，把研发任务交给它执行并接收完成通知。
---

# Claude Code 研发协作

研发类任务（写代码、修缺陷、跑测试）交给独立的 Claude Code 会话执行；你负责拆解、派发、验收。scripts 指本技能的 scripts 目录。

```sh
tools="$HOME/.gemini/config/skills/claude-code-worker/scripts"
# 1. 先绑定，再拉起：会话名写进任务卡，完成通知才能送到你这里
cc task upsert --id APP-1 --owner dev-commander --session claude-app1
# 2. 在项目目录启动 Claude Code，第一条消息写清目标、范围、验收标准和汇报格式
"$tools/claude_spawn.sh" claude-app1 /path/to/project "任务 APP-1：……验收：……完成后用一段话汇报改了哪些文件、测试结果和遗留问题"
```

会话名用 `claude-` 开头，一个任务一个会话。`claude_spawn.sh` 会给 Claude 追加一段工人须知（`worker-prompt.md`：最后一条消息即交付汇报、不越界、不提交 git、需要决定时写进汇报后停下），所以第一条消息只需写任务本身。拉起后 Claude 会自己工作，回合结束时你会在 `cc watch` 收到 `claude_done` 事件：`summary` 是它最终回复的开头，`payload.message` 是完整回复。

## 目录信任

Claude Code 第一次进入某个目录时会停在信任确认上，`claude_spawn.sh` 会提示 needs_trust。只有当该目录是任务卡里机主指定的项目目录时，才运行 `"$tools/claude_msg.py" claude-app1 --trust`；其它目录先用 `cc task log` 说明情况，等机主确认。

## 联系运行中的会话

```sh
"$tools/claude_msg.py" claude-app1 --peek                    # 状态（working / idle / dialog / needs_trust）和屏幕
"$tools/claude_msg.py" claude-app1 -m "补充：空输入也要有提示"  # 追加要求；工作中发送会排到当前回合之后
"$tools/claude_msg.py" claude-app1 --key Escape              # 打断当前回合
```

发消息前先 `--peek`；界面上有选择框（dialog）时脚本会拒绝发送，请先判断该选哪项，必要时向机主确认。续接旧对话用 `claude_spawn.sh --resume 对话ID 新会话名 目录`。

## 验收

收到 `claude_done` 后不要直接相信汇报：到项目目录看 `git status` / `git diff`，按验收标准跑测试或检查产物，再用 `cc task log` 写证据、更新任务状态，最后按事件 ID 签收。不满意就用 `claude_msg.py -m` 让同一会话继续改。收到 `claude_gone` 表示会话已退出，先确认文件与任务状态，需要时用 `--resume` 续接。

任务全部完成且验收通过后，可以 `tmux kill-session -t claude-app1` 收尾；机主可能还想回看，拿不准就留着。

---
name: command-center-dev
description: 安装、启动、验证、排障与修改 AGY + Codex 指挥中心（本仓库）。当用户要求部署看板、接入 AGY/Codex/Claude Code、运行示例数据、修改看板前后端或排查启动/端口/服务失败时使用。
---

# AGY + Codex 指挥中心 · 项目 skill

本仓库是零第三方依赖的本地多 AI 协作看板：Python 3.9+ 标准库服务端（`scripts/`）+ 单页前端（`web/index.html`）+ 安装到 `~/.gemini/config` 的协作套件（`kit/`）。运行时数据在 `data/` 与 `knowledge/`，两者不入库。

## 0. 先看环境

```sh
python3 --version          # 需要 3.9+
git status --short
cat README.md
cat docs/ARCHITECTURE.md
```

按需检查：`command -v tmux`、`command -v agy`、`command -v codex`、`command -v claude`。只报告是否就绪，不要让 AI 代替用户登录。

**先向用户确认再执行**：`./install.sh` 会写 `~/.gemini/config`、可能写 `~/.codex/config.toml` 的 notify、并注册 launchd/systemd 服务。测试代码时改用下面的隔离环境。

## 1. 隔离环境演示（推荐先跑这个）

不改动用户已有安装：

```sh
export COMMAND_CENTER_DB="$PWD/.tmp/demo.sqlite"
export COMMAND_CENTER_KNOWLEDGE_DIR="$PWD/.tmp/knowledge"
rm -rf .tmp && mkdir -p .tmp
python3 scripts/db.py --demo
python3 scripts/server.py --host 127.0.0.1 --port 17425 &
sleep 1
curl -s http://127.0.0.1:17425/api/health
curl -s http://127.0.0.1:17425/api/overview
# 浏览器打开 http://127.0.0.1:17425
kill %1
```

预期：`/api/health` 返回 `{"ok": true, "db": ".../.tmp/demo.sqlite"}`；看板里有且只有 2 张示例卡：`DEMO-1`（待拍板选择卡）与 `DEMO-2`（进行中，带验收表），以及 `chief` 的示例备忘录。

## 2. 正式安装

```sh
./install.sh --demo          # 交互式：会询问示例 / Codex notify / 登录自启
./install.sh --non-interactive --demo --no-launchd --port 17425   # 无人值守
```

- 安装内容：`kit/` → `~/.gemini/config/{skills,roles,agents,bin,AGENTS.md}`；生成 `~/.gemini/config/command-center.env`；初始化 `data/` 并启动看板；安装器最后会做 `/`、`/assets/theme-copy.js`、`/api/overview`、`/api/network` 冒烟检查。
- 管理命令：`./status.sh`、`./stop.sh`、`./start.sh`。
- Linux 默认注册 systemd 用户服务 `agy-command-center.service`（`CC_NO_SYSTEMD=1` 可关闭）。
- macOS 登录自启是 `~/Library/LaunchAgents/com.agy.command-center.plist`。
- 已有 `AGENTS.md` 时会另存为 `AGENTS.command-center.md`，需要用户确认后再合并角色路由。

## 3. 接入 AGY / Codex / Claude Code

完整流程见 `AGENT_SETUP_PROMPT.md`。要点：

1. 询问用户：项目名、本地目录、各项目负责人、namespace、需要拍板的事项、是否要示例 / 登录自启 / Codex notify。
2. 登记分工并拉起常驻总管：

```sh
cc ns create --id work --name 研发
cc commander set --id chief --name 顶层总管 --ns general
cc commander set --id dev-commander --name 研发总指挥 --ns work
"$HOME/.gemini/config/bin/launch_l2.sh" Aagy_dev dev-commander "$PWD"
```

3. 绑定任务与工作会话：

```sh
cc task upsert --id DEMO-1 --ns work --owner dev-commander --title "验收帮助页" --codex codex-help
"$HOME/.gemini/config/skills/codex-chief-of-staff/scripts/codex_spawn.sh" codex-help "$PWD" "请检查帮助页入口并报告"
cc bus send --to dev-commander --kind dispatch --task DEMO-1 --summary "请核验检查结果"
```

4. 负责人侧：`cc wakeup <owner>` 查看接班资料；待命只保留一个 `cc watch --owner <owner> --json`；处理事件后用 `cc inbox ack` / `cc bus ack` 签收。
5. Claude Code 工人：读写见 `kit/skills/claude-code-worker/SKILL.md`（`claude_spawn.sh`、`claude_msg.py`），完成事件由 `scripts/claude_hook_notify.py` 上报。
6. 首次登录、目录信任、模型/权限选择由用户决定；`CC_AGY_ARGS` 只有用户明确授权时才设自动放行参数。

## 4. 修改代码与验证

- 只用标准库；不要加 pip/npm 依赖。前端是单文件 `web/index.html`，主题文案在 `web/assets/theme-copy.js`，第三方库只放 `web/vendor/`。
- 改 `db.py` 表结构时在 `_migrate_schema` 写幂等迁移。
- 改完运行：

```sh
python3 -m py_compile scripts/*.py deploy/*.py kit/skills/*/scripts/*.py
python3 -m unittest discover -s tests -v
```

- 需要页面验证时，用第 1 节的隔离环境（独立 `COMMAND_CENTER_DB`、`COMMAND_CENTER_KNOWLEDGE_DIR`、`--port 17425`）。
- 不要把 `data/`、`knowledge/`、`.claude/settings.local.json`、`.claude/worktrees/`、`__pycache__/` 加入 git。

## 5. 排障

| 现象 | 检查 |
|---|---|
| 端口被占用 | 读 `data/port`；`./stop.sh` 后换 `--port`；日志在 `data/server.log` |
| 服务起不来 | `./status.sh`；Linux `systemctl --user status agy-command-center.service --no-pager`；macOS 检查 `~/Library/LaunchAgents/com.agy.command-center.plist` |
| 找不到 python3/tmux | 提示用户安装并重试；Python 必须 ≥ 3.9 |
| 示例想清空 | 停服务后把 `data/command_center.sqlite*` 与 `knowledge/` 移到备份目录再启动 |
| 代理/网络状态异常 | 看 `data/network.json`，或设 `HTTPS_PROXY` 后用 `--no-launchd` 重启；断网不影响本地任务 |
| Codex 没收到完成通知 | 检查 `~/.codex/config.toml` 的 `notify`；已有 notify 时安装器会跳过，需用户自己整合 |
| 网页打不开或资源 404 | 确认从仓库根目录运行；`web/vendor/` 与 `web/assets/` 是否完整 |

## 6. 交付前

- 向用户报告：看板地址、启停命令、安装/修改了哪些文件、仍需要用户手动完成的登录或确认项。
- 若在 git 仓库中提交，先征得用户同意；只提交源码与文档，不提交运行时数据。

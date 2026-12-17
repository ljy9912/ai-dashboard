# 架构说明

本仓库是一个**零第三方依赖**的本地 Web 应用：Python 标准库 + 单页 HTML。所有运行时状态都在本机的 `data/` 与 `knowledge/` 目录。

## 总览

```text
浏览器 web/index.html（单页应用，SSE 刷新 + WebSocket 终端）
        │ HTTP / SSE / WS
        ▼
scripts/server.py（ThreadingHTTPServer，默认 127.0.0.1:7425）
  ├── scripts/db.py              SQLite WAL 数据层（data/command_center.sqlite）
  ├── scripts/sessions.py        tmux 会话、Claude 状态钩子、env
  ├── scripts/commanders.py      每张任务卡一个 AGY 总管（Acmd_<task>）
  ├── scripts/direct_claude.py   claude_only 模式：任务卡直连 Claude Code
  ├── scripts/live_codex.py      Codex / Claude 会话与回合状态
  ├── scripts/workspace.py       写作工作台：LaTeX 项目识别、PDF、编译锁
  ├── scripts/memos.py           备忘录 knowledge/memos/<owner>.md
  ├── scripts/knowledge.py       任务档案 knowledge/tasks/<TASK>.md 与快照
  ├── scripts/ssh_fleet.py       远程 SSH 主机探测/执行（可选）
  ├── scripts/ws_pty.py          网页终端 PTY/WebSocket
  └── scripts/net_monitor.py     外网/端点连通性探测（可选）

cc CLI（scripts/cc.py）──HTTP RPC──▶ server.py（或本地直连 SQLite）
  安装后由 kit 复制到 ~/.gemini/config/skills/command-center/scripts/cc

钩子：
  scripts/codex_hook_notify.py     Codex notify → /api/rpc/codex_notify
  scripts/claude_hook_notify.py    Claude Code hooks → data/claude_state/*.json
```

## 关键文件

| 文件 | 作用 |
|---|---|
| `scripts/server.py` | HTTP 路由、SSE 事件流、WebSocket 终端、认证与后台线程 |
| `scripts/db.py` | 表结构、迁移、任务/事件/收件箱/总线/资源/项目等读写；`--demo` 写入 2 张示例卡 |
| `scripts/cc.py` | 面向 AGY / 脚本的完整 CLI：`ns`、`task`、`commander`、`inbox`、`memo`、`dossier`、`knowledge`、`resource`、`wakeup`、`bus`、`watch`、`host` |
| `scripts/service.py` | `start/stop/status`：macOS launchd 或 Linux systemd 用户服务、端口与健康检查 |
| `scripts/install_portable.py` | `install.sh` 入口：安装 `kit/` 到 `~/.gemini/config`、写 `command-center.env`、可选接 Codex notify、初始化 DB、启动并冒烟 |
| `scripts/sessions.py` | tmux 会话命名/状态、Claude hook 状态目录、启动环境 |
| `scripts/commanders.py` | 按任务卡拉起/复用/结束 AGY 总管会话，避免空壳会话 |
| `scripts/direct_claude.py` | `exec_mode=claude_only`：任务卡消息直接送入 Claude Code 并回收回复 |
| `scripts/workspace.py` | 写作项目检测（`\documentclass`）、多 PDF、`paper_compile.sh` 编译 |
| `scripts/ssh_fleet.py` | SSH 主机配置、探测 GPU/负载、远程 tmux/命令、审计日志 |
| `scripts/net_monitor.py` | 读 `data/network.json` 或环境代理，探测各服务端点延迟 |
| `web/index.html` | 全部前端逻辑与样式；主题通过 `data-skin` 切换 |
| `web/assets/theme-copy.js` | 各主题的文案/问候语 |
| `web/vendor/` | marked、DOMPurify、xterm、pdf.js（离线可用） |
| `kit/` | 安装到 `~/.gemini/config/` 的协作套件：`skills/`、`roles/`、`agents/`、`bin/`、`AGENTS.md` |
| `deploy/setup_worker_node.py` | 可选：把一台 Linux 计算节点接入中央看板（安装 kit 的远程 CLI、登记 host） |
| `deploy/ensure_jp_proxy.py` | 可选：把本地 Clash 控制器切到延迟最低的日本节点（仅配合 ShellCrash/Clash） |
| `tests/test_smoke.py` | 标准库 `unittest` 冒烟：示例数据、模式归一化、静态资源完整性 |

## 任务协作数据流

1. 用户在网页新建任务/提问 → 写入 `inbox`（用户动作）或 `tasks`。
2. 负责人（`owner_id`，如 `chief`、`dev-commander`、`cmd-<task-id>`）用 `cc wakeup <owner>` 恢复上下文，用 `cc watch --owner <owner> --json` 阻塞等待事件。
3. 负责人通过 `cc task upsert/log` 更新任务卡；需要用户决定时用 `cc task choices` 或 `cc task reply`。
4. 负责人用 `cc bus send --kind dispatch` 通知下一位负责人；实现类任务绑定 tmux 会话（Codex 用 `codex_spawn.sh`，Claude Code 用 `claude_spawn.sh`）。
5. 工作会话结束时，notify / hook 把 `codex_done` / `claude_done` 写入事件总线。
6. 负责人核验产物后 `cc bus ack <id> --owner <owner>`，并把结论写回任务卡。

## 运行时配置与数据

环境变量（`~/.gemini/config/command-center.env` 由安装器维护）：

- `CC_HOME`：本仓库路径
- `CC_PORT`：看板端口（默认 7425）
- `CC_PYTHON`：安装器使用的 Python 解释器
- 可选：`CC_AGY_ARGS`、`CC_AGY_MODEL`、`CC_COMMANDER_CWD`、`CC_COMMANDER_SESSION`、`CC_NO_SYSTEMD`、`COMMAND_CENTER_DB`、`COMMAND_CENTER_KNOWLEDGE_DIR`、`COMMAND_CENTER_HOST/PORT/BASE_PATH`、`CC_REQUIRE_AUTH`、`CC_API_TOKEN`、`CC_HOST_ID`

运行时目录（均不入库）：

- `data/command_center.sqlite`：任务、事件、收件箱、总线、负责人、项目、主机、资源、审计
- `data/hosts.json`、`data/workspaces.json`、`data/network.json`、`data/port`、`data/server.log`
- `knowledge/tasks/<TASK_ID>.md`、`knowledge/memos/<owner_id>.md`

## 本地验证（不改动本机安装）

在仓库副本里用独立数据目录和端口启动服务：

```sh
export COMMAND_CENTER_DB="$PWD/.tmp/demo.sqlite"
export COMMAND_CENTER_KNOWLEDGE_DIR="$PWD/.tmp/knowledge"
python3 scripts/db.py --demo
python3 scripts/server.py --host 127.0.0.1 --port 17425 &
curl -s http://127.0.0.1:17425/api/health
curl -s http://127.0.0.1:17425/api/overview | head -c 300
kill %1
```

静态检查与单元测试：

```sh
python3 -m py_compile scripts/*.py deploy/*.py kit/skills/*/scripts/*.py
python3 -m unittest discover -s tests -v
```

## 开发约定

- 只使用 Python 标准库；前端不引入构建步骤，新库放 `web/vendor/` 并在 `index.html` 引用。
- 不提交 `data/`、`knowledge/`、`.claude/settings.local.json`、`.claude/worktrees/`、`__pycache__/`。
- 改动数据库结构时在 `db.py` 的 `_migrate_schema` 中做幂等迁移。
- 默认只监听 `127.0.0.1`；对外暴露需显式 `--host` 并启用认证（`--require-auth` / `data/auth_token`）。
- `kit/` 下的文件会被安装器覆盖式安装到 `~/.gemini/config`；升级时请保留用户自己新增的文件并在备份目录里核对。

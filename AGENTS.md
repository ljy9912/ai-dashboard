# AGENTS.md — AI 协作指南

本仓库是 **AGY + Codex 指挥中心**：一个本机优先的多 AI 协作看板（Python 标准库 + 单页 HTML，无需 Node / pip）。如果用户让你“装起来 / 跑起来 / 配置 AGY 和 Codex / 改看板 / 排查启动问题”，按本文件执行。

## 先读什么

1. `README.md`：功能、安装、常见问题。
2. `docs/ARCHITECTURE.md`：模块、数据流、运行时路径。
3. `.claude/skills/command-center-dev/SKILL.md`：本仓库的项目 skill，包含可复制的安装/验证/排障步骤。
4. `AGENT_SETUP_PROMPT.md`：要在用户机器上接通 AGY / Codex / Claude Code 时的完整配置流程。
5. `kit/AGENTS.md` 与 `kit/skills/*/SKILL.md`：安装进 `~/.gemini/config` 后给 AGY / Claude Code / Codex 用的协作规程。

## 硬性边界

- 只使用 Python 3.9+ 标准库，不新增 pip / npm 依赖；前端保持单文件 `web/index.html` + `web/vendor/`。
- **不要提交运行时数据**：`data/`、`knowledge/`、`.claude/settings.local.json`、`.claude/worktrees/`、`__pycache__/`、`*.sqlite*`、`auth_token`、`*.env`。仓库里只保留源码和 2 张示例任务卡（由 `python3 scripts/db.py --demo` 生成）。
- `./install.sh` 会写入 `~/.gemini/config`（skills / roles / agents / bin / AGENTS.md / command-center.env），可能写 `~/.codex/config.toml` 的 notify，并启动 launchd/systemd 服务。**先向用户确认再改动这些位置**；测试代码时用隔离环境（见下文）。
- 默认只监听 `127.0.0.1`。不要把服务暴露到公网，不要在日志或聊天里打印用户凭证、token、真实数据内容。
- 不要提交或推送 git、不要杀用户的 tmux/agent 会话，除非用户明确要求。

## 本地验证（不碰用户安装）

在仓库根目录：

```sh
export COMMAND_CENTER_DB="$PWD/.tmp/demo.sqlite"
export COMMAND_CENTER_KNOWLEDGE_DIR="$PWD/.tmp/knowledge"
rm -rf .tmp && mkdir -p .tmp
python3 scripts/db.py --demo
python3 scripts/server.py --host 127.0.0.1 --port 17425 &
sleep 1
curl -s http://127.0.0.1:17425/api/health
curl -s http://127.0.0.1:17425/api/overview
kill %1
```

改代码后至少运行：

```sh
python3 -m py_compile scripts/*.py deploy/*.py kit/skills/*/scripts/*.py
python3 -m unittest discover -s tests -v
```

## 模块速查

- `scripts/server.py`：HTTP 路由、SSE、WebSocket 终端、认证、后台线程。
- `scripts/db.py`：SQLite WAL 表结构与读写；`seed_demo()` 写 2 张示例卡。
- `scripts/cc.py`：`cc` CLI（`task` / `commander` / `inbox` / `bus` / `memo` / `dossier` / `watch` 等）。
- `scripts/install_portable.py` + `scripts/service.py`：安装与服务生命周期。
- `scripts/sessions.py` / `commanders.py` / `direct_claude.py`：tmux 会话与 AGY/Claude 协调。
- `scripts/live_codex.py` + `claude_hook_notify.py` / `codex_hook_notify.py`：会话状态与完成通知。
- `scripts/workspace.py`：写作工作台与 LaTeX 编译。
- `scripts/ssh_fleet.py` / `ws_pty.py` / `net_monitor.py`：远程主机、网页终端、网络探测。
- `web/index.html`：前端全部逻辑；主题通过 `data-skin` 切换，文案在 `web/assets/theme-copy.js`。
- `kit/`：安装到 `~/.gemini/config/` 的协作套件。

## 用户要接通 AGY / Codex 时

先读 `AGENT_SETUP_PROMPT.md`，按顺序：

1. 检查 `python3 --version`、`tmux -V`、`agy --version`、`codex --version`、端口占用与 `./status.sh`；只报告就绪情况，登录由用户自己完成。
2. 询问项目名、目录、负责人、namespace、需要拍板的事项，以及是否需要示例 / 登录自启 / Codex notify。
3. 运行 `./install.sh`（按用户选择传 `--demo`、`--no-launchd`、`--wire-codex-notify`、`--port`）。
4. 用 `cc ns create` / `cc commander set` 登记分工；需要常驻 L2 时用 `kit/bin/launch_l2.sh` 拉起。
5. 用 `cc wakeup` / `cc task upsert` / `cc bus send` / `cc watch` 做一次端到端核对，最后向用户汇报看板地址、启停命令和仍需用户操作的登录项。

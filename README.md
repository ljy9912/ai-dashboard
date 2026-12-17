# AGY + Codex 指挥中心 · Command Center

一个**本机优先**的多 AI 协作看板：把任务卡、拍板选择、追问、收件箱、事件总线、备忘录、AGY / Codex / Claude Code 会话和写作工作台收在同一个网页里。网页、Markdown 渲染器、PDF 查看器和终端都随仓库提供，**不需要 Node 或 pip 安装**，只需要 Python 3.9+。

默认只监听本机回环地址 `127.0.0.1:7425`。运行时数据（SQLite、日志、任务档案、备忘录）全部留在本机的 `data/` 与 `knowledge/` 目录，已在 `.gitignore` 中排除。

## 功能一览

- **任务卡与时间轴**：任务状态、负责人、验收说明、Markdown 汇报、里程碑记录；支持按 namespace 分组。
- **拍板与提问**：选择卡、批复和追问进入收件箱；AGY 负责人用 `cc` 命令签收和回复。
- **多 AI 协作**：
  - AGY（Antigravity CLI）作为顶层总管 / 项目总管；
  - 每张研发任务卡可自动拉起一个独立 AGY 总管（`Acmd_<task>`）；
  - 研发实现交给独立的 Claude Code 会话，Codex 同样可在 tmux 中拉起、联系和验收；
  - 完成通知通过 Codex notify 与 Claude Code hooks 进入事件总线（bus）。
- **写作工作台**：识别 LaTeX 项目，把 AGY 写作会话与编译出的 PDF 并排显示；多次编译共用一把 `flock` 锁。
- **会话与终端**：网页内查看/接管 tmux 会话，WebSocket 终端；可选 SSH 远程主机探测。
- **备忘录与任务档案**：Markdown 存于 `knowledge/`，可导出快照。
- **主题**：内置 14 套主题（默认 `warm-paper`），可在页面切换。

## 快速开始（30 秒体验）

```sh
git clone <你的仓库地址> agy-codex-command-center
cd agy-codex-command-center
./install.sh --demo
```

然后在浏览器打开 <http://127.0.0.1:7425>（macOS 可用 `open`，Linux 可用 `xdg-open`）。

`--demo` 只会在空工作区写入 **2 张示例任务卡**，方便试拍板、Markdown 表格和收件箱：

- `DEMO-1`：待拍板的选择卡（两种帮助页入口）
- `DEMO-2`：进行中的任务，带 Markdown 验收表

同时会为 `chief` 写一条示例备忘录。安装器会把协作套件（skills / roles / agents / bin）安装到 `~/.gemini/config`，写入 `~/.gemini/config/command-center.env`，并启动看板服务。

无人值守安装示例：

```sh
./install.sh --non-interactive --demo --no-launchd --port 17425
```

- `--no-launchd`：不注册登录自启（macOS 用普通后台进程；Linux 配合 `CC_NO_SYSTEMD=1` 可完全不用 systemd）。
- `--port`：换端口。
- Linux 默认把看板注册为 systemd 用户服务 `agy-command-center.service`；设 `CC_NO_SYSTEMD=1` 可关闭。`./status.sh`、`./stop.sh`、`./start.sh` 管理本安装的服务。

## 接入 AGY / Codex / Claude Code

基础看板只需要 Python 3.9+。完整协作还需要 `tmux`、`agy`、`codex`（可选 `claude`）：

```sh
# macOS
brew install python tmux
brew install --cask antigravity-cli
brew install --cask codex

# Ubuntu / Debian
sudo apt install python3 tmux
# agy / codex / claude 按各自官方方式安装，并先在终端里完成登录与工作区授权
```

把下面两行加入 `~/.zshrc` 或 `~/.bashrc`，然后打开新终端：

```sh
export AGY_CLI_AUTO_COMPACT_OVERRIDE="300K"
export PATH="$HOME/.gemini/config/skills/command-center/scripts:$PATH"
```

### 推荐方式：让 AI 帮你配置

在准备协作的项目目录里用 AGY 打开 [`AGENT_SETUP_PROMPT.md`](AGENT_SETUP_PROMPT.md)，它会先检查环境，再向你确认项目分工，然后在授权范围内完成登记和测试。也可以用 Claude Code / Codex 打开本仓库，按 [`AGENTS.md`](AGENTS.md) 和 `.claude/skills/command-center-dev/SKILL.md` 操作。

### 手动最小示例

```sh
cc commander set --id chief --name 顶层总管 --ns general
cc commander set --id dev-commander --name 研发总指挥 --ns work
"$HOME/.gemini/config/bin/launch_l2.sh" Aagy_dev dev-commander "$PWD"
cc task upsert --id DEMO-1 --ns work --owner dev-commander --title "验收帮助页" --codex codex-help
"$HOME/.gemini/config/skills/codex-chief-of-staff/scripts/codex_spawn.sh" codex-help "$PWD" "请检查项目的帮助页入口，报告结果"
cc bus send --to dev-commander --kind dispatch --task DEMO-1 --summary "请核验帮助页检查结果"
```

用 `cc wakeup <owner>` 查看接班资料；负责人待命时只保留一个阻塞式 `cc watch --owner <owner> --json`。

## 目录结构

```text
install.sh / start.sh / stop.sh / status.sh  安装与服务生命周期
scripts/       看板服务、cc CLI、SQLite 数据层、会话/总管/写作/SSH 模块
web/           单页前端（index.html）、vendor 库与主题图片资源
kit/           安装到 ~/.gemini/config 的协作套件（skills/roles/agents/bin/AGENTS.md）
deploy/        macOS launchd 模板、计算节点安装脚本、代理辅助脚本
docs/          架构说明与开发/排障指南
tests/         不依赖第三方库的冒烟测试
.claude/skills/ 给 AI 编程助手的项目 skill（command-center-dev）
AGENT_SETUP_PROMPT.md  给 AGY / 其他 AI 的本机配置提示词
AGENTS.md / CLAUDE.md  AI 协作入口说明
```

## 运行数据与隐私

以下目录/文件**只属于本机，不要提交**（已在 `.gitignore` 中）：

- `data/`：`command_center.sqlite`、`server.log`、`port`、`hosts.json`、`workspaces.json`、`network.json`、`auth_token`、`claude_state/`
- `knowledge/`：任务档案 `tasks/`、备忘录 `memos/` 与导出的快照
- `.claude/settings.local.json`、`.claude/worktrees/`

不同用户各自在自己的机器上配置 AGY / Codex 登录与凭证，不要共享 `data/` 或 `knowledge/`。

## 常见问题

- **找不到 python3 或 tmux**：安装后分别用 `python3 --version`、`tmux -V` 检查。首次安装请在图形桌面终端运行。
- **端口被占用**：先 `./stop.sh`，再用 `./install.sh --port 17425` 选择空闲端口；日志在 `data/server.log`。
- **代理**：网络探测优先读 `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`，其次读系统代理。登录项不会加载 shell 配置；需要代理时优先配置系统代理，或在已设代理的终端里用 `--no-launchd` 启动。断网不影响本地任务看板。
- **清空示例数据**：停止服务后把 `data/command_center.sqlite*` 与 `knowledge/` 移到备份目录，再 `./start.sh`：

  ```sh
  ./stop.sh
  backup=$(mktemp -d "$HOME/command-center-backup.XXXXXX")
  mv data/command_center.sqlite* "$backup/" 2>/dev/null || true
  [ -d knowledge ] && mv knowledge "$backup/"
  ./start.sh
  ```

- **修改代码前**：先读 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)，再运行 `python3 -m unittest discover -s tests -v`。

## 更多文档

- [`AGENT_SETUP_PROMPT.md`](AGENT_SETUP_PROMPT.md) — 让 AI 在你的机器上接通的提示词
- [`AGENTS.md`](AGENTS.md) — 通用 AI 协作指南（Claude Code 通过 `CLAUDE.md` 读取）
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — 架构、模块、数据流与验证方式
- [`kit/AGENTS.md`](kit/AGENTS.md) — 安装到 AGY 配置里的角色路由与协作约定
- [`kit/skills/command-center/SKILL.md`](kit/skills/command-center/SKILL.md) — `cc` 命令用法
- [`kit/skills/claude-code-worker/SKILL.md`](kit/skills/claude-code-worker/SKILL.md) — Claude Code 会话协作
- [`kit/skills/codex-chief-of-staff/SKILL.md`](kit/skills/codex-chief-of-staff/SKILL.md) — Codex 会话协作

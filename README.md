# AGY + Codex 指挥中心 · macOS 分享版 v4

一个本机看板，集中查看任务、拍板选择、追问、研发会话和完成通知。网页、Markdown 渲染器和 11 套主题随包提供，无需 Node 或 pip。可先体验看板，再登录自己的 AGY 和 Codex。上游版本为 `2f7ec0cd5aacdb4698dd9c348a5b6b4c2325e91a`。

## 30 秒打开看板

把压缩包放在下载目录。在终端执行以下命令。第一次安装请把文件夹放在准备长期保留的位置，登录项和工具会记住此路径。

```sh
mkdir -p "$HOME/Applications"
tar -xzf "$HOME/Downloads/agy-codex-command-center-macos.tar.gz" -C "$HOME/Applications"
cd "$HOME/Applications/agy-codex-command-center-macos"
./install.sh --demo
open http://127.0.0.1:7425
```

安装时会询问是否接入 Codex 完成通知、是否登录自启。示例中的三张卡可以试拍板、打开 Markdown 表格、查看已完成事项。要从空白开始，运行 `./install.sh` 并在示例提示处按回车。服务只监听本机回环地址。日常使用 `./status.sh`、`./stop.sh`、`./start.sh`。

无人值守安装示例为 `./install.sh --non-interactive --demo --no-launchd --port 17425`。在 Mac 登录会话中，非交互默认安装登录项；--no-launchd 改用普通后台进程。指定其他端口时以安装器打印的网址为准。

## 3 分钟接通 AGY 和 Codex

1. 按安装器提示补齐缺项。基础看板只需要 Python 3.9+。完整协作还需要 tmux、agy、codex。可分别运行 `brew install python tmux`、`brew install --cask antigravity-cli` 和 `brew install --cask codex`。在终端分别打开 `agy`、`codex`，完成自己的登录与项目授权。[AGY 的 Homebrew 页面](https://formulae.brew.sh/cask/antigravity-cli)
2. 将下面两行加入 ~/.zshrc，然后打开新终端。直接在包内使用 ./bin/cc 也可以。

```sh
export AGY_CLI_AUTO_COMPACT_OVERRIDE="300K"
export PATH="$HOME/.gemini/config/skills/command-center/scripts:$PATH"
```

3. 在自己的项目目录用 agy 打开 **AGENT_SETUP_PROMPT.md**，回答项目分工问题。也可以手动登记负责人、拉起原生 L2，再绑定 Codex。下面给出一个完整的小例子，APP-1 是新建的测试任务。

```sh
cc commander set --id chief --name 顶层总管 --ns general
cc commander set --id dev-commander --name 研发总指挥 --ns work
"$HOME/.gemini/config/bin/launch_l2.sh" Aagy_dev dev-commander "$PWD"
cc task upsert --id APP-1 --ns work --owner dev-commander --title "验收帮助页" --codex codex-help
"$HOME/.gemini/config/skills/codex-chief-of-staff/scripts/codex_spawn.sh" codex-help "$PWD" "请检查项目的帮助页入口，报告结果"
cc bus send --to dev-commander --kind dispatch --task APP-1 --summary "请核验帮助页检查结果"
```

4. 在新终端运行 `cc wakeup chief` 查看接班资料。L2 在自己的 tmux 会话中用 `cc watch --owner dev-commander --json` 阻塞等待消息；常驻 L2 已经在监听时，无需另起监听。打开 `tmux attach -t Aagy_dev` 可以看到接班过程，Ctrl-B 后按 D 离开。

### 切换上层总管：AGY 或 OpenCode

研发总管（上层 commander）默认由 AGY（Antigravity）运行。若想改用自己的 OpenCode + Gemini 中转，先在 `~/.config/opencode/opencode.json` 配好 provider：

1. 打开看板「会话」页，右上角「上层总管」下拉框选 `OpenCode（Company Gemini）`；也可以直接在 `~/.gemini/config/command-center.env` 写 `CC_COMMANDER_HARNESS=opencode`（改回 `agy` 即恢复，默认 agy）。
2. 切换只影响之后新建或重启的总管（正在跑的 `Acmd_*` / `Aagy_dev` 需在看板点「重启总管」或结束会话后重开）；写作会话仍走 AGY。
3. 可选覆盖：`CC_OPENCODE_MODEL`（默认取 opencode.json 的 `model`，其次 `company/gemini-4-carbon`）、`CC_OPENCODE_BIN`（默认 `command -v opencode` 或 `~/.opencode/bin/opencode`）。OpenCode 总管的模型与用量从 `~/.local/share/opencode/opencode.db` 读取并显示在「模型与用量」面板。

### 哪些配置会改变

工具和角色安装到 ~/.gemini/config 下的 skills、roles、bin。command-center.env 保存安装路径、Python 和端口。遇到同名且内容不同的文件会在 command-center-backups 下备份。若已有 AGENTS.md，安装器会另存 AGENTS.command-center.md，请把适合自己的角色表合并进去。

选择 `--wire-codex-notify` 会在 Codex 的 config.toml 顶部加入完成回调并备份旧配置；已有 notify 会跳过。原有通知程序或钩子由机主维护。若要同时调用两个通知程序，可在自己现有的通知分发器中把原 JSON 参数原样交给本包 scripts/codex_hook_notify.py。新开 Codex 会话后生效；已运行的绑定会话由看板的后台桥接检查。未绑定的个人会话不会收到任务推送。

登录项位于 ~/Library/LaunchAgents/com.agy.command-center.plist。./stop.sh 停止本次服务，./start.sh 可再次启动；要取消后续登录自启，先停止，再将该 plist 移到自己的备份目录。

Linux 上 ./start.sh 把看板注册为 systemd 用户服务 `agy-command-center.service`（开机自启，异常退出 3 秒后自动拉起，日志仍写 data/server.log），所以关掉启动它的终端或编辑器不影响看板。./stop.sh 只停这个服务，不影响 tmux 里的 agy、Claude 会话。不想用 systemd 时设环境变量 `CC_NO_SYSTEMD=1` 再启动；要取消开机自启运行 `systemctl --user disable agy-command-center.service`。

## 常见问题

- **找不到 python3 或 tmux**。运行 `brew install python tmux`，再分别用 `python3 --version` 和 `tmux -V` 检查。启动器支持 Apple Silicon 和 Intel 的 Homebrew 目录。首次使用请在 Mac 图形桌面的终端运行安装器。
- **代理如何设置？** 网络探测优先读当前进程的 HTTPS_PROXY、HTTP_PROXY、ALL_PROXY；其次读取 macOS 系统手动代理，最后直连。自动代理配置脚本（PAC）可通过显式代理地址替代。登录项不会加载 ~/.zshrc；需要代理时优先使用系统网络设置，也可以从已设置代理的终端用 --no-launchd 安装和启动。网页中的网络状态反映真实外网连通性；断网也能使用本地任务看板。
- **端口已占用？** 停止本包已启动的实例，然后使用 `./install.sh --port 17425` 选择空闲端口。诊断日志在 data/server.log。
- **怎样清空 demo？** 如果仍是纯示例工作区，运行下面的命令把整套示例数据移到备份，再启动得到空白看板。若已经录入真实工作，请在看板中单独归档示例卡，保留现有资料。重新安装时 --demo 会跳过已有任务或负责人的工作区。

```sh
./stop.sh
backup=$(mktemp -d "$HOME/command-center-demo.XXXXXX")
mv data/command_center.sqlite* "$backup/"
if [ -d knowledge ]; then mv knowledge "$backup/"; fi
./start.sh
```

- **文件夹能转发吗？** 请转发原始压缩包。使用后的 data 和 knowledge 目录会存放本机的任务、通知和备忘录；技能、账号和凭证请各自在自己的 Mac 上配置。

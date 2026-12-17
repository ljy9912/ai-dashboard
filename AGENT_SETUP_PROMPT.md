# 给本机 AGY 的配置任务

请帮我把这台 Mac 的 AGY、Codex 和本地指挥中心接通。先告诉我已检测到什么，再用一次简短提问确认我的项目分工，然后在我确认的范围内完成配置。

1. 从本文所在目录读取 README.md 和 kit/AGENTS.md，检查 python3 版本、tmux、agy、codex、端口可用性和 ./status.sh。若已安装，读 ~/.gemini/config/command-center.env 定位目录。只报告工具是否就绪，账号登录由我自己完成。
2. 询问我的项目名和本地目录、各项目负责人、希望用的 namespace，以及哪些操作需要我拍板。给出 chief、dev-commander、research-commander 作为可选起点。一起确认是否需要示例、登录自启和 Codex notify。目录或权限未明确时先问我。
3. 从固定目录运行 ./install.sh，按我的选择传入参数。读取已有 AGENTS.md；已有约定时，先展示 AGENTS.command-center.md 中拟合并的角色表，取得同意后合并。按确认的分工用 cc ns create 和 cc commander set 登记，并从 roles/l2-commander.md 为每个常驻 L2 写一份以 owner_id 命名的角色手册，填入项目范围、验收方法和升级条件。
4. 用 cc wakeup chief 核对手册和名册。如果我授权启动会话，再用 kit 安装好的 launch_l2.sh 在合适目录拉起原生 L2；首个小任务用 Codex 执行并绑定真实会话名。让 L2 用 cc watch 接收一条测试 note 并按 ID 签收。只有在我授权实际模型调用后，才用一次小 Codex 回合验证完成通知。
5. 给我看本机看板地址、可执行的启动和停止命令、每个角色与目录的对应表，以及哪些登录或设置仍需我操作。保留原配置备份。

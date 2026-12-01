"""Install the bundled collaboration kit and start its local dashboard."""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import service

ROOT = service.ROOT
CONFIG = Path.home() / ".gemini/config"


def confirm(prompt):
    return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")


def notify_exists(text):
    try:
        import tomllib
    except ImportError:
        # Conservative check on Python 3.9/3.10. Uncertain keys are left to the owner.
        return bool(re.search(r'''(?m)^\s*(?:notify|"notify"|'notify')\s*(?:=|\.)''', text))
    return "notify" in tomllib.loads(text)


def main():
    parser = argparse.ArgumentParser(description="安装本地指挥中心")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--no-launchd", action="store_true")
    parser.add_argument("--wire-codex-notify", action="store_true")
    parser.add_argument("--port", type=int, default=service.configured_port())
    opts = parser.parse_args()
    if not 1 <= opts.port <= 65535:
        parser.error("端口必须在 1 至 65535 之间")
    interactive = sys.stdin.isatty() and not opts.non_interactive
    demo = opts.demo or (interactive and confirm("填入三张示例任务卡？"))
    wire = opts.wire_codex_notify or (interactive and confirm("为新 Codex 会话接入完成通知？"))
    login = sys.platform == "darwin" and not opts.no_launchd and (not interactive or confirm("登录时自动启动看板？"))
    for tool, install in (("tmux", "brew install tmux"), ("agy", "brew install --cask antigravity-cli"),
                          ("codex", "brew install --cask codex")):
        print(tool, shutil.which(tool) or f"未找到；协作前运行 {install}")
    current = service.configured_port()
    if service.healthy(current) and current != opts.port:
        sys.exit("请先运行 ./stop.sh，再更改端口")
    if not service.healthy(opts.port):
        service.check_port(opts.port)
    if sys.platform == "darwin" and service.PLIST.exists():
        if login and not service.owns_plist():
            sys.exit("同名 LaunchAgent 已属于其他安装，请检查后再安装登录项")
        if not login and service.owns_plist():
            sys.exit("已有此安装的登录项。如需手动启动，请先 ./stop.sh 并移走原 plist")

    CONFIG.mkdir(parents=True, exist_ok=True)
    backup_dir = None

    def install(path, content, mode, backup_name=None):
        nonlocal backup_dir
        if path.is_symlink():
            sys.exit(f"请手工处理现有符号链接 {path}")
        if path.exists() and path.read_bytes() == content:
            if mode & 0o111 and not os.access(path, os.X_OK):
                path.chmod(mode)
            return
        if path.exists():
            if backup_dir is None:
                root = CONFIG / "command-center-backups"
                root.mkdir(exist_ok=True)
                backup_dir = Path(tempfile.mkdtemp(prefix="install-", dir=root))
            backup = backup_dir / (backup_name or path.relative_to(CONFIG))
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temp.write(content)
            os.fchmod(temp.fileno(), mode)
        os.replace(temp.name, path)

    for source in sorted((ROOT / "kit").rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(ROOT / "kit")
        dst = CONFIG / relative
        if relative == Path("AGENTS.md") and dst.exists():
            dst = CONFIG / "AGENTS.command-center.md"
            print("已有 AGENTS.md。请将 AGENTS.command-center.md 的角色路由合并到现有说明。")
        mode = 0o755 if source.suffix in (".sh", ".py") or source.name == "cc" else 0o644
        install(dst, source.read_bytes(), mode)
    config_text = (f"CC_HOME={shlex.quote(str(ROOT))}\nCC_PORT={opts.port}\n"
                   f"CC_PYTHON={shlex.quote(sys.executable)}\n")
    # Keep settings the owner added (CC_AGY_ARGS, CC_COMMANDER_CWD, ...); only refresh the managed keys.
    env_path = CONFIG / "command-center.env"
    if env_path.is_file():
        managed = re.compile(r"^\s*(?:export\s+)?(CC_HOME|CC_PORT|CC_PYTHON)=")
        extra = [line for line in env_path.read_text().splitlines() if line.strip() and not managed.match(line)]
        if extra:
            config_text += "\n".join(extra) + "\n"
    install(env_path, config_text.encode(), 0o600)
    if wire:
        cfg = Path.home() / ".codex/config.toml"
        original = cfg.read_text() if cfg.exists() else ""
        if notify_exists(original):
            print("已有 notify，保留现有配置；可按 README 手动整合。")
        else:
            line = "notify = " + json.dumps(["python3", str(ROOT / "scripts/codex_hook_notify.py")],
                                           ensure_ascii=False) + "\n"
            install(cfg, line.encode() + (cfg.read_bytes() if cfg.exists() else b""), 0o600, "codex/config.toml")
    if backup_dir:
        print("备份目录", backup_dir)
    service.DATA.mkdir(exist_ok=True)
    service.PORT_FILE.write_text(str(opts.port) + "\n")
    subprocess.run([sys.executable, str(ROOT / "scripts/db.py")] + (["--demo"] if demo else []), check=True)

    if login:
        template = plistlib.loads((ROOT / "deploy/com.agy.command-center.plist.template").read_bytes())
        values = dict(root=str(ROOT), python=sys.executable, port=str(opts.port), home=str(Path.home()),
                      path=os.environ.get("PATH", os.defpath))
        def expand(obj):
            if isinstance(obj, list):
                return [expand(value) for value in obj]
            if isinstance(obj, dict):
                return {k: expand(v) for k, v in obj.items()}
            return obj.format_map(values) if isinstance(obj, str) else obj
        # Unload an existing owned job before changing its arguments.
        if service.owned_pid() or (service.owns_plist() and service.loaded()):
            service.stop()
        install(service.PLIST, plistlib.dumps(expand(template)), 0o644, "launchd/" + service.PLIST.name)
    service.start(opts.port)
    for route in ("/", "/assets/theme-copy.js", "/api/overview", "/api/network"):
        with service.LOCAL.open(service.url(opts.port) + route, timeout=8) as response:
            if response.status != 200:
                sys.exit(f"冒烟检查失败 {route} HTTP {response.status}")
    print("冒烟通过", service.url(opts.port))
    print('可将以下两行加入 ~/.zshrc：\nexport AGY_CLI_AUTO_COMPACT_OVERRIDE="300K"\n'
          'export PATH="$HOME/.gemini/config/skills/command-center/scripts:$PATH"')


if __name__ == "__main__":
    main()

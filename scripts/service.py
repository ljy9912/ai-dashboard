"""Local service lifecycle for the portable installation."""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
PORT_FILE = DATA / "port"
PID_FILE = DATA / "server.pid"
SERVER = ROOT / "scripts/server.py"
LABEL = "com.agy.command-center"
PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"
LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# Linux: run as a systemd user service in its own cgroup, so the dashboard is restarted if it
# dies and is not killed along with whatever terminal or editor happened to start it.
UNIT = "agy-command-center.service"
UNIT_FILE = Path.home() / ".config/systemd/user" / UNIT


def use_systemd():
    if not sys.platform.startswith("linux") or os.environ.get("CC_NO_SYSTEMD"):
        return False
    return subprocess.run(["systemctl", "--user", "show-environment"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def write_unit(port):
    text = f"""[Unit]
Description=AGY Command Center dashboard ({ROOT})
After=default.target

[Service]
WorkingDirectory={ROOT}
ExecStart={sys.executable} {SERVER} --host 127.0.0.1 --port {port}
Restart=on-failure
RestartSec=3
# Stop only the server; tmux sessions and agents it started live in their own scopes.
KillMode=mixed
StandardOutput=append:{DATA / "server.log"}
StandardError=append:{DATA / "server.log"}
Environment=PATH={os.environ.get("PATH", os.defpath)}
Environment=HOME={Path.home()}

[Install]
WantedBy=default.target
"""
    UNIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not UNIT_FILE.exists() or UNIT_FILE.read_text() != text:
        UNIT_FILE.write_text(text)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)


def unit_active():
    return subprocess.run(["systemctl", "--user", "is-active", "--quiet", UNIT]).returncode == 0


def configured_port():
    return int(PORT_FILE.read_text().strip()) if PORT_FILE.exists() else 7425


def url(port):
    return f"http://127.0.0.1:{port}"


def healthy(port):
    try:
        with LOCAL.open(url(port) + "/api/health", timeout=.6) as response:
            health = json.load(response)
        return health.get("ok") and Path(health["db"]).resolve() == DATA / "command_center.sqlite"
    except (OSError, ValueError, KeyError):
        return False


def check_port(port):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise SystemExit(f"端口 {port} 正在使用，请选择其他端口") from exc


def owned_pid():
    if PID_FILE.exists():
        pid = int(PID_FILE.read_text())
        command = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                                 text=True, capture_output=True).stdout
        if pid > 1 and str(SERVER) + " --host 127.0.0.1 --port " in command:
            return pid
    return None


def owns_plist():
    return PLIST.exists() and plistlib.loads(PLIST.read_bytes()).get("WorkingDirectory") == str(ROOT)


def loaded():
    return subprocess.run(["launchctl", "print", DOMAIN + "/" + LABEL],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def start(port):
    if healthy(port):
        print("运行中", url(port))
        return
    check_port(port)
    DATA.mkdir(exist_ok=True)
    process = None
    if sys.platform == "darwin" and owns_plist():
        if loaded():
            subprocess.run(["launchctl", "kickstart", DOMAIN + "/" + LABEL], check=True)
        else:
            subprocess.run(["launchctl", "bootstrap", DOMAIN, str(PLIST)], check=True)
    elif use_systemd():
        write_unit(port)
        subprocess.run(["systemctl", "--user", "enable", "--now", UNIT], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        with (DATA / "server.log").open("ab") as log:
            process = subprocess.Popen([sys.executable, str(SERVER), "--host", "127.0.0.1", "--port", str(port)],
                                       cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        PID_FILE.write_text(str(process.pid))
    for _ in range(60):
        if healthy(port):
            print("运行中", url(port))
            return
        if process and process.poll() is not None:
            break
        time.sleep(.1)
    stop()
    raise SystemExit("服务未就绪，详情见 data/server.log")


def stop():
    if sys.platform == "darwin" and owns_plist() and loaded():
        subprocess.run(["launchctl", "bootout", DOMAIN + "/" + LABEL], check=True)
    if sys.platform.startswith("linux") and UNIT_FILE.exists() and use_systemd() and unit_active():
        subprocess.run(["systemctl", "--user", "stop", UNIT], check=True)
    pid = owned_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not owned_pid():
                break
            time.sleep(.1)
        else:
            # An external network probe can outlive the HTTP server at interpreter exit.
            # Re-check the command before terminating this installation's remaining process.
            if owned_pid() == pid:
                os.kill(pid, signal.SIGKILL)
            for _ in range(20):
                if not owned_pid():
                    break
                time.sleep(.1)
            else:
                raise SystemExit("进程尚未退出，请检查 data/server.log")
    PID_FILE.unlink(missing_ok=True)
    print("已停止")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "stop", "status"])
    action = parser.parse_args().action
    port = configured_port()
    if action == "start":
        start(port)
    elif action == "stop":
        stop()
    elif healthy(port):
        print("运行中", url(port))
    else:
        raise SystemExit("未运行")

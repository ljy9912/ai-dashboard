#!/usr/bin/env python3
"""Zero-dependency OpenSSH ControlMaster fleet monitor & remote controller.

Supports multi-host health/GPU telemetry (nvidia-smi), remote tmux/Codex/AGY
session discovery & control, and audited remote command execution.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import db

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_HOSTS_FILE = BASE_DIR / "data" / "hosts.json"

HOST_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}$")
SSH_TARGET_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.@:-]{0,127}$")
TMUX_SESSION_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")

ALLOWED_SPECIAL_KEYS = {"Enter", "Tab", "Escape", "C-c", "C-d", "C-z", "Up", "Down", "Space"}

SSH_BIN = shutil.which("ssh") or "/usr/bin/ssh"

# Optional caution shown on a local host card; set "local_warning" per host in data/hosts.json.
DEFAULT_LOCAL_WARNING = ""
LOCAL_HOST_ID = "local"


def is_local_target(ssh_target: str | None) -> bool:
    return str(ssh_target or "").strip().lower() in ("local", "localhost", "127.0.0.1")


DEFAULT_HOSTS: list[dict[str, Any]] = [
    {
        "id": LOCAL_HOST_ID,
        "name": "本机工作站",
        "ssh_target": "local",
        "role": "本机工作站 · AGY 研发总管指挥 Claude Code；写作会话直接与 AGY 协作",
        "gpu": False,
        "enabled": True,
        "is_local": True,
        "exec_mode": "agy_claude",
        "local_warning": "",
        "default_cwd": "~",
        "scan_roots": [str(Path.home())],
    },
]

# Self-contained Python 3 probe script executed on remote hosts via `python3 -` stdin.
REMOTE_PROBE_PY = r'''
import concurrent.futures, json, os, platform, re, shutil, subprocess, sys, time

probe_cfg = {}
if len(sys.argv) > 1 and sys.argv[1].strip():
    try:
        probe_cfg = json.loads(sys.argv[1])
    except Exception:
        probe_cfg = {}

out = {
    "hostname": platform.node(),
    "system": f"{platform.system()} {platform.release()}",
    "arch": platform.machine(),
    "uptime_sec": 0,
    "loadavg": [0.0, 0.0, 0.0],
    "cpu_cores": os.cpu_count() or 1,
    "mem_total_mb": 0,
    "mem_used_mb": 0,
    "mem_pct": 0.0,
    "disk_total_gb": 0.0,
    "disk_used_gb": 0.0,
    "disk_pct": 0.0,
    "gpus": [],
    "gpu_procs": [],
    "tmux_sessions": [],
    "tools": {},
    "cluster_gpu": None,
    "diag": None,
}

try:
    out["loadavg"] = [round(x, 2) for x in os.getloadavg()]
except Exception:
    pass

try:
    with open("/proc/uptime", "r") as f:
        out["uptime_sec"] = int(float(f.read().split()[0]))
except Exception:
    pass

try:
    mem = {}
    with open("/proc/meminfo", "r") as f:
        for line in f:
            parts = line.split(":")
            if len(parts) == 2:
                k = parts[0].strip()
                v = int(parts[1].strip().split()[0])
                mem[k] = v
    tot = mem.get("MemTotal", 0) // 1024
    avail = mem.get("MemAvailable", mem.get("MemFree", 0)) // 1024
    used = max(0, tot - avail)
    out["mem_total_mb"] = tot
    out["mem_used_mb"] = used
    out["mem_pct"] = round(used * 100.0 / tot, 1) if tot > 0 else 0.0
except Exception:
    pass

try:
    st = shutil.disk_usage("/")
    out["disk_total_gb"] = round(st.total / (1024 ** 3), 1)
    out["disk_used_gb"] = round(st.used / (1024 ** 3), 1)
    out["disk_pct"] = round(st.used * 100.0 / st.total, 1) if st.total > 0 else 0.0
except Exception:
    pass

extra_path = os.path.expanduser("~/.local/bin") + ":" + os.path.expanduser("~/.opencode/bin") + ":" + os.path.expanduser("~/.npm-global/bin") + ":/usr/local/bin:/usr/bin:/bin"
probe_env = {**os.environ, "PATH": extra_path + ":" + os.environ.get("PATH", ""), "LC_ALL": "C"}

for t in ("tmux", "nvidia-smi", "codex", "claude", "agy", "opencode"):
    out["tools"][t] = bool(shutil.which(t, path=probe_env["PATH"]))

if out["tools"].get("nvidia-smi"):
    try:
        raw = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            env=probe_env,
        )
        for line in raw.splitlines():
            cols = [c.strip() for c in line.split(",")]
            if len(cols) < 6:
                continue
            def _num(s, tp=float):
                try:
                    return tp(s)
                except Exception:
                    return 0
            idx = _num(cols[0], int)
            m_used = _num(cols[3], int)
            m_tot = _num(cols[4], int)
            out["gpus"].append({
                "index": idx,
                "name": cols[1],
                "util_pct": _num(cols[2], int),
                "mem_used_mb": m_used,
                "mem_total_mb": m_tot,
                "mem_pct": round(m_used * 100.0 / m_tot, 1) if m_tot > 0 else 0.0,
                "temp_c": _num(cols[5], int),
                "power_w": round(_num(cols[6], float), 1) if len(cols) > 6 else None,
            })
    except Exception:
        pass

    try:
        praw = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,process_name,used_memory",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            env=probe_env,
        )
        for line in praw.splitlines():
            cols = [c.strip() for c in line.split(",")]
            if len(cols) >= 3 and cols[0].isdigit():
                out["gpu_procs"].append({
                    "pid": int(cols[0]),
                    "name": os.path.basename(cols[1]),
                    "mem_mb": int(float(cols[2])) if cols[2].replace(".", "", 1).isdigit() else 0,
                })
    except Exception:
        pass

if out["tools"].get("tmux"):
    try:
        sraw = subprocess.check_output(
            ["tmux", "list-sessions", "-F", "#{session_name}|||#{session_windows}|||#{session_attached}"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            env=probe_env,
        )
        for sline in sraw.splitlines()[:24]:
            if not sline.strip():
                continue
            sparts = sline.split("|||")
            sname = sparts[0].strip()
            wins = int(sparts[1]) if len(sparts) > 1 and sparts[1].strip().isdigit() else 1
            attached = sparts[2].strip() == "1" if len(sparts) > 2 else False
            cmd, cwd, target_pane = "", "", sname
            try:
                pm = subprocess.check_output(
                    ["tmux", "list-panes", "-s", "-t", sname, "-F", "#{window_active}|||#{pane_active}|||#{pane_id}|||#{pane_current_command}|||#{pane_current_path}"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    env=probe_env,
                ).splitlines()
                chosen_p = None
                for pl in pm:
                    pp = pl.split("|||")
                    if len(pp) >= 5:
                        if pp[3] in ("codex", "agy"):
                            chosen_p = pp
                            break
                        if pp[0] == "1" and pp[1] == "1" and chosen_p is None:
                            chosen_p = pp
                if chosen_p is None and pm:
                    chosen_p = pm[0].split("|||")
                if chosen_p and len(chosen_p) >= 5:
                    target_pane = chosen_p[2] or sname
                    cmd = chosen_p[3]
                    cwd = chosen_p[4]
            except Exception:
                pass
            pane_text = ""
            try:
                pane_text = subprocess.check_output(
                    ["tmux", "capture-pane", "-p", "-S", "-45", "-t", target_pane],
                    text=True,
                    errors="replace",
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    env=probe_env,
                )
            except Exception:
                pass
            lines = [l.strip() for l in pane_text.splitlines() if l.strip()]
            joined = "\n".join(lines[-25:])
            low_name = sname.lower()
            kind = "other"
            if cmd == "codex" or "codex" in low_name:
                kind = "codex"
            elif cmd in ("opencode", "opencode2") or low_name.startswith("opencode"):
                kind = "opencode"
            elif cmd == "agy" or "agy" in low_name or sname.startswith(("Aagy_", "Bagy_", "Cagy_", "Acmd_")) or sname == "chief":
                kind = "agy"
            state = "Active"
            is_working = False
            ctx_pct = None
            model = cmd or "-"
            m_ctx = re.search(r"Context\s+(\d+)%\s+used", joined)
            if m_ctx:
                ctx_pct = int(m_ctx.group(1))
            m_mod = re.search(r"(GPT-[0-9A-Za-z.\- ]+?)\s+·", joined)
            if m_mod:
                model = m_mod.group(1).strip()
            if kind == "codex":
                if re.search(r"•\s*(?:Working|Compacting context|Thinking|Running)\s*\(", joined) or "esc to interrupt" in joined.lower():
                    state = "Working"
                    is_working = True
                else:
                    state = "Idle"
            elif kind == "opencode":
                m_oc = re.search(r"·\s*([^·\n]+?)\s+Company Gemini", joined)
                if m_oc:
                    model = m_oc.group(1).strip()
                if "esc to interrupt" in joined.lower():
                    state = "Working"
                    is_working = True
                else:
                    state = "Idle"
            body_lines = [l for l in lines if not l.startswith("› ") and "Context " not in l and not l.startswith("└ Tip:")]
            tail = " | ".join(body_lines[-3:])[-220:] if body_lines else ""
            out["tmux_sessions"].append({
                "session": sname,
                "kind": kind,
                "cmd": cmd,
                "cwd": cwd,
                "windows": wins,
                "attached": attached,
                "state": state,
                "is_working": is_working,
                "context_pct": ctx_pct,
                "model": model,
                "pane_tail": tail,
                "_pane_joined": joined,
            })
    except Exception:
        pass

# ---------------- Fine-Grained AGY / Codex / Commander Diagnostics ----------------
home_dir = os.path.expanduser("~")
cc_env_map = {}
cc_env_file = os.path.join(home_dir, ".gemini/config/command-center.env")
if os.path.isfile(cc_env_file):
    try:
        for raw_ln in open(cc_env_file, encoding="utf-8", errors="replace"):
            ln = raw_ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                cc_env_map[k] = v.strip().strip('"').strip("'")
    except Exception:
        pass

agy_installed = bool(out["tools"].get("agy"))
def _agy_cli_signed_in(home):
    # Linux builds keep the OAuth token in the system keyring; the CLI log of the latest run records the sign-in.
    try:
        with open(os.path.join(home, ".gemini/antigravity-cli/cli.log"), "rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 524288))
            tail = stream.read()
    except OSError:
        return False
    return b"authenticated successfully" in tail or b"authenticated via keyring" in tail

agy_token_p = os.path.join(home_dir, ".gemini/antigravity-cli/antigravity-oauth-token")
agy_logged_in = (os.path.isfile(agy_token_p) and os.path.getsize(agy_token_p) > 10) or _agy_cli_signed_in(home_dir)

codex_installed = bool(out["tools"].get("codex"))
codex_auth_p = os.path.join(home_dir, ".codex/auth.json")
codex_logged_in = (os.path.isfile(codex_auth_p) and os.path.getsize(codex_auth_p) > 10) or bool(os.environ.get("OPENAI_API_KEY"))

commander_harness = (cc_env_map.get("CC_COMMANDER_HARNESS") or "agy").strip().lower()
if commander_harness not in ("agy", "opencode"):
    commander_harness = "agy"
opencode_installed = bool(out["tools"].get("opencode"))
opencode_cfg_p = os.path.join(home_dir, ".config/opencode/opencode.json")
opencode_configured = False
if os.path.isfile(opencode_cfg_p):
    try:
        _oc_cfg = json.load(open(opencode_cfg_p, encoding="utf-8"))
        opencode_configured = bool(_oc_cfg.get("providers") or _oc_cfg.get("provider"))
    except Exception:
        opencode_configured = False

launcher_p = os.path.join(home_dir, ".gemini/config/bin/launch_commander.sh")
launcher_exists = os.path.isfile(launcher_p) and os.access(launcher_p, os.X_OK)
hid = str(probe_cfg.get("id") or "")
default_sess = "Aagy_dev" if hid == "local" else f"Aagy_{re.sub(r'[^a-z0-9]', '_', hid.lower())}"
cmdr_session = cc_env_map.get("CC_COMMANDER_SESSION") or default_sess

matched_sess = None
for s in out["tmux_sessions"]:
    if s["session"] == cmdr_session:
        matched_sess = s
        break

cmdr_state = "not_configured"
if launcher_exists:
    if matched_sess is None:
        cmdr_state = "stopped"
    else:
        pj = matched_sess.get("_pane_joined") or ""
        scmd = (matched_sess.get("cmd") or "").lower()
        if commander_harness == "agy" and ("not signed in" in pj.lower() or "select login method" in pj.lower()):
            cmdr_state = "stuck_login_stale" if agy_logged_in else "stuck_login"
        elif commander_harness == "agy" and "do you trust the contents of this project" in pj.lower():
            cmdr_state = "stuck_trust"
        elif scmd in ("bash", "zsh", "sh", "fish"):
            cmdr_state = "shell_exited"
        else:
            cmdr_state = "running"

cmdr_mismatch = ""
if matched_sess is not None and cmdr_state == "running":
    _mkind = str(matched_sess.get("kind") or "").lower()
    _mcmd = str(matched_sess.get("cmd") or "").lower()
    if commander_harness == "opencode" and _mkind != "opencode" and _mcmd not in ("opencode", "opencode2"):
        cmdr_mismatch = "agy"
    elif commander_harness == "agy" and (_mkind == "opencode" or _mcmd in ("opencode", "opencode2")):
        cmdr_mismatch = "opencode"

# Strip internal _pane_joined before serializing
for s in out["tmux_sessions"]:
    s.pop("_pane_joined", None)

issues = []
if launcher_exists:
    if commander_harness == "opencode":
        if not opencode_installed:
            issues.append({
                "code": "opencode_not_installed",
                "severity": "error",
                "agent": "OpenCode",
                "message": "OpenCode 总管 CLI 未安装（找不到 opencode 命令），无法接单执行任务。",
                "action": "open_term",
            })
        elif not opencode_configured:
            issues.append({
                "code": "opencode_not_configured",
                "severity": "error",
                "agent": "OpenCode",
                "message": "OpenCode 尚未配置 provider（~/.config/opencode/opencode.json），无法使用 Company Gemini 模型。",
                "action": "open_term",
            })
        elif cmdr_state == "shell_exited":
            issues.append({
                "code": "cmdr_shell_exited",
                "severity": "warn",
                "agent": "OpenCode",
                "message": f"总管会话 ({cmdr_session}) 内的 OpenCode 进程已退出回落到 Shell，点「重启总管」即可拉起。",
                "action": "restart_cmdr",
            })
        elif cmdr_mismatch:
            issues.append({
                "code": "cmdr_harness_mismatch",
                "severity": "warn",
                "agent": "OpenCode",
                "message": f"总管会话 ({cmdr_session}) 仍在用 {cmdr_mismatch.upper()} 运行，配置已切换为 OpenCode；点「重启总管」后生效。",
                "action": "restart_cmdr",
            })
    elif not agy_installed:
        issues.append({
            "code": "agy_not_installed",
            "severity": "error",
            "agent": "AGY",
            "message": "AGY 总管 CLI 未安装（找不到 agy 命令），无法接单执行任务。",
            "action": "open_term",
        })
    elif not agy_logged_in:
        issues.append({
            "code": "agy_not_logged_in",
            "severity": "error",
            "agent": "AGY",
            "message": "AGY 总管尚未登录 Google 账号（缺少 OAuth 凭证），请打开终端完成登录。",
            "action": "open_cmdr",
        })
    elif cmdr_state == "stuck_login_stale":
        issues.append({
            "code": "cmdr_stuck_login_stale",
            "severity": "warn",
            "agent": "AGY",
            "message": f"AGY 账号已登录，但旧的总管会话 ({cmdr_session}) 仍停留在登录前的欢迎页，点击「重启总管」即可恢复接单。",
            "action": "restart_cmdr",
        })
    elif cmdr_state == "stuck_login":
        issues.append({
            "code": "cmdr_stuck_login",
            "severity": "error",
            "agent": "AGY",
            "message": f"总管会话 ({cmdr_session}) 卡在 AGY 登录引导界面，尚未完成登录。",
            "action": "open_cmdr",
        })
    elif cmdr_state == "stuck_trust":
        issues.append({
            "code": "cmdr_stuck_trust",
            "severity": "warn",
            "agent": "AGY",
            "message": f"总管会话 ({cmdr_session}) 卡在工作区目录信任确认提示，点「一键修复/重启」即可自动放行。",
            "action": "restart_cmdr",
        })
    elif cmdr_state == "shell_exited":
        issues.append({
            "code": "cmdr_shell_exited",
            "severity": "warn",
            "agent": "AGY",
            "message": f"总管会话 ({cmdr_session}) 内的 AGY 进程已退出回落到 Shell，点「重启总管」即可拉起。",
            "action": "restart_cmdr",
        })
    elif cmdr_mismatch:
        issues.append({
            "code": "cmdr_harness_mismatch",
            "severity": "warn",
            "agent": "AGY",
            "message": f"总管会话 ({cmdr_session}) 仍在用 {cmdr_mismatch.upper()} 运行，配置已切换为 AGY；点「重启总管」后生效。",
            "action": "restart_cmdr",
        })

exec_mode_cfg = str(probe_cfg.get("exec_mode") or ("agy_claude" if hid == "local" else "agy_codex"))
if exec_mode_cfg == "agy_codex":
    if launcher_exists and not codex_installed:
        issues.append({
            "code": "codex_not_installed",
            "severity": "warn",
            "agent": "Codex",
            "message": "当前节点配置为「AGY 指挥 Codex 模式」，但未安装 Codex CLI（找不到 codex 命令）。",
            "action": "open_term",
        })
    elif codex_installed and not codex_logged_in:
        issues.append({
            "code": "codex_not_logged_in",
            "severity": "warn",
            "agent": "Codex",
            "message": "当前节点为「AGY 指挥 Codex 模式」，已安装 Codex CLI 但尚未登录（缺少 ~/.codex/auth.json），AGY 总管无法委派 Codex 子代理。",
            "action": "open_term",
        })
elif exec_mode_cfg == "agy_claude" and launcher_exists and not out["tools"].get("claude"):
    issues.append({
        "code": "claude_not_installed",
        "severity": "warn",
        "agent": "Claude",
        "message": "当前节点配置为「AGY 指挥 Claude Code 模式」，但找不到 claude 命令，总管无法派发研发任务。",
        "action": "open_term",
    })

out["diag"] = {
    "exec_mode": exec_mode_cfg,
    "commander_harness": commander_harness,
    "agy_installed": agy_installed,
    "agy_logged_in": agy_logged_in,
    "opencode_installed": opencode_installed,
    "opencode_configured": opencode_configured,
    "codex_installed": codex_installed,
    "codex_logged_in": codex_logged_in,
    "launcher_exists": launcher_exists,
    "commander_session": cmdr_session,
    "commander_state": cmdr_state,
    "commander_running_harness": cmdr_mismatch,
    "ready": bool(
        launcher_exists
        and ((agy_installed and agy_logged_in) if commander_harness == "agy"
             else (opencode_installed and opencode_configured))
        and cmdr_state in ("running", "stopped")
    ),
    "issues": issues,
}

# ---------------- Cluster Gateway Multi-Node GPU Fan-Out (Ported from manage.py / gpu_status.py) ----------------
if probe_cfg.get("host_mode") == "cluster":
    env_file_p = os.path.expanduser(str(probe_cfg.get("cluster_env_path") or "").strip())
    env_vars = {}
    if env_file_p and os.path.isfile(env_file_p):
        try:
            for raw_ln in open(env_file_p, encoding="utf-8", errors="replace"):
                ln = raw_ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                if k in ("FDX_CLUSTER_HOSTS", "CLUSTER_HOSTS", "FDX_SSH_USER", "SSH_USER"):
                    env_vars[k] = v.strip().strip('"').strip("'")
        except Exception:
            pass

    raw_nodes_str = str(probe_cfg.get("cluster_nodes") or "").strip() or env_vars.get("FDX_CLUSTER_HOSTS") or env_vars.get("CLUSTER_HOSTS") or ""
    ssh_user = str(probe_cfg.get("cluster_ssh_user") or "").strip() or env_vars.get("FDX_SSH_USER") or env_vars.get("SSH_USER") or ""

    parsed_nodes = []
    for tok in re.split(r"[,\n;]+", raw_nodes_str):
        item = tok.strip()
        if not item:
            continue
        name, sep, addr = item.partition("=")
        n_clean = name.strip()
        a_clean = addr.strip() if sep else n_clean
        if a_clean and re.fullmatch(r"[A-Za-z0-9_.-]+", a_clean):
            parsed_nodes.append((n_clean, a_clean))

    # Sort naturally (node1, node2, ..., node12)
    def _nat_key(pair):
        return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", pair[0])]
    parsed_nodes.sort(key=_nat_key)

    def _query_cluster_node(pair):
        n_name, n_addr = pair
        ssh_cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=4",
            *(["-l", ssh_user] if ssh_user else []),
            n_addr,
            "nvidia-smi",
            "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,temperature.gpu",
            "--format=csv,noheader,nounits",
        ]
        try:
            r = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=7, env=probe_env)
        except Exception as exc:
            return {"name": n_name, "address": n_addr, "ok": False, "error": str(exc)[:120], "gpus": [], "total_gpus": 0, "busy_gpus": 0, "free_gpus": 0}
        if r.returncode != 0:
            err_lines = (r.stderr or "").strip().splitlines()
            return {
                "name": n_name,
                "address": n_addr,
                "ok": False,
                "error": (err_lines[-1] if err_lines else f"ssh exited {r.returncode}")[:120],
                "gpus": [],
                "total_gpus": 0,
                "busy_gpus": 0,
                "free_gpus": 0,
            }
        node_gpus = []
        busy_n = 0
        for gl in (r.stdout or "").splitlines():
            cols = [c.strip() for c in gl.split(",")]
            if len(cols) >= 6:
                try:
                    idx = int(cols[0])
                    gname = cols[1]
                    used_m = int(float(cols[2]))
                    tot_m = int(float(cols[3]))
                    util_p = int(float(cols[4]))
                    temp_c = int(float(cols[5]))
                except ValueError:
                    continue
                free_m = max(0, tot_m - used_m)
                is_free = (used_m < 1024 and util_p < 10)
                if not is_free:
                    busy_n += 1
                node_gpus.append({
                    "index": idx,
                    "name": gname,
                    "mem_used_mb": used_m,
                    "mem_total_mb": tot_m,
                    "mem_free_mb": free_m,
                    "mem_pct": round(used_m * 100.0 / tot_m, 1) if tot_m > 0 else 0.0,
                    "util_pct": util_p,
                    "temp_c": temp_c,
                    "state": "FREE" if is_free else "BUSY",
                })
        tot_n = len(node_gpus)
        return {
            "name": n_name,
            "address": n_addr,
            "ok": True,
            "error": "",
            "gpus": node_gpus,
            "total_gpus": tot_n,
            "busy_gpus": busy_n,
            "free_gpus": max(0, tot_n - busy_n),
        }

    if parsed_nodes:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(20, len(parsed_nodes))) as ex:
            node_results = list(ex.map(_query_cluster_node, parsed_nodes))
        tot_g = sum(x["total_gpus"] for x in node_results)
        busy_g = sum(x["busy_gpus"] for x in node_results)
        ok_n = sum(1 for x in node_results if x["ok"])
        out["cluster_gpu"] = {
            "source_env": env_file_p if (env_file_p and env_vars) else "",
            "ssh_user": ssh_user,
            "total_nodes": len(node_results),
            "online_nodes": ok_n,
            "unreachable_nodes": len(node_results) - ok_n,
            "total_gpus": tot_g,
            "busy_gpus": busy_g,
            "free_gpus": max(0, tot_g - busy_g),
            "nodes": node_results,
        }
    else:
        out["cluster_gpu"] = {
            "source_env": env_file_p,
            "ssh_user": ssh_user,
            "total_nodes": 0,
            "online_nodes": 0,
            "unreachable_nodes": 0,
            "total_gpus": 0,
            "busy_gpus": 0,
            "free_gpus": 0,
            "nodes": [],
            "config_hint": "尚未解析到集群节点 IP（请在节点配置中填写 .env 路径或 node1=IP 列表）",
        }

print(json.dumps(out, ensure_ascii=False))
'''


def get_hosts_file() -> Path:
    env_p = os.environ.get("COMMAND_CENTER_HOSTS_FILE", "").strip()
    return Path(env_p) if env_p else DEFAULT_HOSTS_FILE


def _control_dir() -> Path:
    d = Path(f"/tmp/agy-cc-ssh-{os.getuid()}")
    d.mkdir(parents=True, exist_ok=True)
    try:
        d.chmod(0o700)
    except OSError:
        pass
    return d


def _ssh_cmd(ssh_target: str, *, connect_timeout: int = 6) -> list[str]:
    if is_local_target(ssh_target):
        return ["/bin/bash", "-lc"]
    if not SSH_TARGET_RE.fullmatch(ssh_target) or ssh_target.startswith("-"):
        raise ValueError(f"非法 SSH 目标名: {ssh_target}")
    ctrl_path = str(_control_dir() / "%C")
    return [
        SSH_BIN,
        "-T",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=300",
        "-o", f"ControlPath={ctrl_path}",
        "-o", "ServerAliveInterval=25",
        "-o", "ServerAliveCountMax=2",
        "-o", "StrictHostKeyChecking=accept-new",
        ssh_target,
    ]


def _simplify_ssh_error(stderr: str, code: int) -> str:
    msg = (stderr or "").strip()
    low = msg.lower()
    if "permission denied" in low:
        return "SSH 公钥未授权 (Permission denied)"
    if "could not resolve hostname" in low or "name or service not known" in low:
        return "主机名无法解析（请检查 ~/.ssh/config）"
    if "timed out" in low or "operation timed out" in low:
        return "SSH 连接超时"
    if "connection refused" in low:
        return "目标 SSH 端口拒绝连接"
    if "no route to host" in low or "network is unreachable" in low:
        return "目标网络不可达"
    if "host key verification failed" in low:
        return "Host Key 校验失败"
    lines = [l.strip() for l in msg.splitlines() if l.strip()]
    return (lines[-1] if lines else f"SSH 退出码 {code}")[:160]


def _normalize_host_entry(raw: dict[str, Any]) -> dict[str, Any]:
    hid = str(raw.get("id") or "").strip()
    if not HOST_ID_RE.fullmatch(hid):
        raise ValueError(f"无效节点 ID '{hid}'（仅限字母、数字、连字符、下划线与点）")
    target = str(raw.get("ssh_target") or hid).strip()
    if not SSH_TARGET_RE.fullmatch(target) or target.startswith("-"):
        raise ValueError(f"无效 ssh_target '{target}'")
    raw_roots = raw.get("scan_roots")
    if isinstance(raw_roots, str):
        scan_roots = [x.strip() for x in raw_roots.split(",") if x.strip()]
    elif isinstance(raw_roots, list):
        scan_roots = [str(x).strip() for x in raw_roots if str(x).strip()]
    else:
        scan_roots = []
    local_flag = bool(raw.get("is_local", is_local_target(target)))
    raw_exec_mode = str(raw.get("exec_mode") or "").strip().lower()
    if local_flag:
        exec_mode = raw_exec_mode if raw_exec_mode in ("agy_only", "agy_claude") else "agy_only"
    else:
        exec_mode = raw_exec_mode if raw_exec_mode in ("agy_codex", "agy_only", "agy_claude") else "agy_codex"
    raw_mode = str(raw.get("host_mode") or "single").strip().lower()
    host_mode = "cluster" if raw_mode == "cluster" else "single"
    default_env_p = ""
    return {
        "id": hid,
        "name": str(raw.get("name") or hid).strip() or hid,
        "ssh_target": target,
        "role": str(raw.get("role") or "").strip(),
        "gpu": bool(raw.get("gpu", False)),
        "enabled": bool(raw.get("enabled", True)),
        "is_local": local_flag,
        "exec_mode": exec_mode,
        "local_warning": str(raw["local_warning"] if "local_warning" in raw
                             else (DEFAULT_LOCAL_WARNING if local_flag else "")).strip(),
        "host_mode": host_mode,
        "cluster_env_path": str(raw.get("cluster_env_path") if raw.get("cluster_env_path") is not None else default_env_p).strip(),
        "cluster_nodes": str(raw.get("cluster_nodes") or "").strip(),
        "cluster_ssh_user": str(raw.get("cluster_ssh_user") or "").strip(),
        "default_cwd": str(raw.get("default_cwd") or "~").strip() or "~",
        "scan_roots": scan_roots,
    }


_HOSTS_LOCK = threading.Lock()


def load_hosts() -> list[dict[str, Any]]:
    path = get_hosts_file()
    with _HOSTS_LOCK:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            normalized = [_normalize_host_entry(x) for x in DEFAULT_HOSTS]
            path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return normalized
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return [_normalize_host_entry(x) for x in DEFAULT_HOSTS]
            out = []
            for item in data:
                if isinstance(item, dict):
                    try:
                        out.append(_normalize_host_entry(item))
                    except ValueError:
                        continue
            return out
        except Exception:
            return [_normalize_host_entry(x) for x in DEFAULT_HOSTS]


def save_hosts(hosts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = [_normalize_host_entry(x) for x in hosts]
    path = get_hosts_file()
    with _HOSTS_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    return normalized


def upsert_host(entry: dict[str, Any]) -> dict[str, Any]:
    item = _normalize_host_entry(entry)
    hosts = load_hosts()
    replaced = False
    for idx, existing in enumerate(hosts):
        if existing["id"] == item["id"]:
            hosts[idx] = item
            replaced = True
            break
    if not replaced:
        hosts.append(item)
    save_hosts(hosts)
    return item


def delete_host(host_id: str) -> dict[str, Any]:
    hosts = load_hosts()
    kept = []
    removed = None
    for h in hosts:
        if h["id"] == host_id:
            removed = h
        else:
            kept.append(h)
    if removed is None:
        raise KeyError(f"Host not found: {host_id}")
    save_hosts(kept)
    return removed


def get_host_config(host_id: str) -> dict[str, Any]:
    for h in load_hosts():
        if h["id"] == host_id:
            return h
    raise KeyError(f"未注册的远端节点: {host_id}")


def probe_single_host(cfg: dict[str, Any], timeout_sec: float = 10.0) -> dict[str, Any]:
    checked_at = db.now_iso()
    if not cfg.get("enabled", True):
        return {
            **cfg,
            "status": "disabled",
            "ok": False,
            "rtt_ms": None,
            "checked_at": checked_at,
            "error": "节点已停用",
            "metrics": None,
            "gpus": [],
            "gpu_procs": [],
            "tmux_sessions": [],
        }

    t0 = time.monotonic()
    effective_timeout = max(timeout_sec, 18.0) if cfg.get("host_mode") == "cluster" else timeout_sec
    probe_arg = json.dumps({
        "id": cfg.get("id", ""),
        "exec_mode": cfg.get("exec_mode", "agy_only" if cfg.get("is_local") else "agy_codex"),
        "host_mode": cfg.get("host_mode", "single"),
        "cluster_env_path": cfg.get("cluster_env_path", ""),
        "cluster_nodes": cfg.get("cluster_nodes", ""),
        "cluster_ssh_user": cfg.get("cluster_ssh_user", ""),
    }, ensure_ascii=False)
    try:
        cmd = [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), f"python3 - {shlex.quote(probe_arg)}"]
        proc = subprocess.run(
            cmd,
            input=REMOTE_PROBE_PY,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
        )
        rtt_ms = round((time.monotonic() - t0) * 1000)
        if proc.returncode != 0:
            err = _simplify_ssh_error(proc.stderr, proc.returncode)
            status = "auth_error" if "公钥" in err or "permission" in err.lower() else "offline"
            return {
                **cfg,
                "status": status,
                "ok": False,
                "rtt_ms": rtt_ms,
                "checked_at": checked_at,
                "error": err,
                "metrics": None,
                "gpus": [],
                "gpu_procs": [],
                "tmux_sessions": [],
            }
        lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
        payload = json.loads(lines[-1]) if lines else {}
        return {
            **cfg,
            "status": "online",
            "ok": True,
            "self_git": get_self_git_status() if cfg.get("is_local") else None,
            "rtt_ms": rtt_ms,
            "checked_at": checked_at,
            "error": "",
            "metrics": {
                "hostname": payload.get("hostname", ""),
                "system": payload.get("system", ""),
                "arch": payload.get("arch", ""),
                "uptime_sec": payload.get("uptime_sec", 0),
                "loadavg": payload.get("loadavg", [0, 0, 0]),
                "cpu_cores": payload.get("cpu_cores", 1),
                "mem_total_mb": payload.get("mem_total_mb", 0),
                "mem_used_mb": payload.get("mem_used_mb", 0),
                "mem_pct": payload.get("mem_pct", 0.0),
                "disk_total_gb": payload.get("disk_total_gb", 0.0),
                "disk_used_gb": payload.get("disk_used_gb", 0.0),
                "disk_pct": payload.get("disk_pct", 0.0),
                "tools": payload.get("tools", {}),
            },
            "gpus": payload.get("gpus", []),
            "gpu_procs": payload.get("gpu_procs", []),
            "tmux_sessions": payload.get("tmux_sessions", []),
            "cluster_gpu": payload.get("cluster_gpu"),
            "diag": payload.get("diag"),
        }
    except subprocess.TimeoutExpired:
        rtt_ms = round((time.monotonic() - t0) * 1000)
        return {
            **cfg,
            "status": "offline",
            "ok": False,
            "rtt_ms": rtt_ms,
            "checked_at": checked_at,
            "error": f"SSH 探测超时 (>{int(timeout_sec)}s)",
            "metrics": None,
            "gpus": [],
            "gpu_procs": [],
            "tmux_sessions": [],
        }
    except Exception as exc:
        rtt_ms = round((time.monotonic() - t0) * 1000)
        return {
            **cfg,
            "status": "offline",
            "ok": False,
            "rtt_ms": rtt_ms,
            "checked_at": checked_at,
            "error": str(exc)[:160],
            "metrics": None,
            "gpus": [],
            "gpu_procs": [],
            "tmux_sessions": [],
        }


def _build_cd_prefix(cwd: str) -> str:
    c = (cwd or "").strip()
    if not c or c == "~":
        return ""
    if c.startswith("~/"):
        rest = shlex.quote(c[2:])
        return f'cd "$HOME"/{rest} && '
    return f"cd {shlex.quote(c)} && "


def exec_remote_command(
    host_id: str,
    command: str,
    *,
    cwd: str = "",
    timeout_sec: float = 30.0,
    actor: str = "user",
) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    cmd_str = (command or "").strip()
    if not cmd_str:
        raise ValueError("command 不能为空")
    bounded_timeout = max(2.0, min(float(timeout_sec or 30.0), 180.0))
    script = (
        "export PATH=\"$HOME/.local/bin:$HOME/.npm-global/bin:/usr/local/bin:/usr/bin:/bin:$PATH\"\n"
        + _build_cd_prefix(cwd or cfg.get("default_cwd", "~"))
        + cmd_str
        + "\n"
    )
    t0 = time.monotonic()
    exit_code = -1
    stdout = ""
    stderr = ""
    timed_out = False
    try:
        proc = subprocess.run(
            [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), "bash -s"],
            input=script,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=bounded_timeout,
        )
        exit_code = int(proc.returncode)
        stdout = (proc.stdout or "")[:131072]
        stderr = (proc.stderr or "")[:65536]
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = ((exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout) or "")[:65536]
        stderr = f"命令执行超时（超过 {int(bounded_timeout)} 秒）"
    duration_ms = round((time.monotonic() - t0) * 1000)

    preview_src = (stdout.strip() or stderr.strip()).splitlines()
    preview = " | ".join(l.strip() for l in preview_src[:3])[:240]
    with closing(db.connect()) as conn:
        db.record_ssh_audit(
            conn,
            host_id=host_id,
            actor=actor,
            action="exec",
            command=cmd_str[:1000],
            cwd=cwd or cfg.get("default_cwd", "~"),
            exit_code=exit_code,
            duration_ms=duration_ms,
            output_preview=preview,
        )

    return {
        "host_id": host_id,
        "ssh_target": cfg["ssh_target"],
        "command": cmd_str,
        "cwd": cwd or cfg.get("default_cwd", "~"),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "stdout": stdout,
        "stderr": stderr,
        "ran_at": db.now_iso(),
    }


def capture_remote_tmux(host_id: str, session: str, *, lines: int = 120) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    if not TMUX_SESSION_RE.fullmatch(session):
        raise ValueError(f"无效 tmux 会话名: {session}")
    nlines = max(20, min(int(lines or 120), 600))
    remote_cmd = (
        "export PATH=\"$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH\"; "
        f"tmux capture-pane -p -S -{nlines} -t {shlex.quote(session)}"
    )
    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), remote_cmd],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=8.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(_simplify_ssh_error(proc.stderr, proc.returncode))
    return {
        "host_id": host_id,
        "session": session,
        "lines": nlines,
        "content": proc.stdout or "",
        "captured_at": db.now_iso(),
    }


def control_remote_tmux(
    host_id: str,
    action: str,
    *,
    session: str,
    text: str = "",
    submit_mode: str = "enter",
    key: str = "",
    cwd: str = "",
    command: str = "",
    actor: str = "user",
) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    if not TMUX_SESSION_RE.fullmatch(session):
        raise ValueError(f"无效 tmux 会话名: {session}")

    t0 = time.monotonic()
    if action == "new":
        c_arg = ""
        if cwd and cwd != "~":
            if cwd.startswith("~/"):
                c_arg = f' -c "$HOME"/{shlex.quote(cwd[2:])}'
            else:
                c_arg = f" -c {shlex.quote(cwd)}"
        cmd_tail = f" {command}" if command.strip() else ""
        remote_script = (
            "export PATH=\"$HOME/.local/bin:$HOME/.npm-global/bin:/usr/local/bin:/usr/bin:/bin:$PATH\"\n"
            f"tmux new-session -d -s {shlex.quote(session)}{c_arg}{cmd_tail}\n"
        )
        proc = subprocess.run(
            [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), "bash -s"],
            input=remote_script,
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        audit_desc = f"tmux new-session -s {session}" + (f" ({command[:80]})" if command else "")
    elif action == "send":
        if not text.strip():
            raise ValueError("发送内容不能为空")
        submit_key = "Tab" if submit_mode == "queue" else "Enter"
        buf_name = f"cc_remote_{int(time.time() * 1000) % 1000000}"
        tgt = shlex.quote(session)
        remote_cmd = (
            "export PATH=\"$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH\"; "
            f"tmux load-buffer -b {buf_name} - && "
            f"(tmux paste-buffer -p -b {buf_name} -t {tgt} 2>/dev/null || tmux paste-buffer -b {buf_name} -t {tgt}) && "
            f"(tmux delete-buffer -b {buf_name} 2>/dev/null || true) && "
            f"sleep 0.3 && tmux send-keys -t {tgt} {submit_key}"
        )
        proc = subprocess.run(
            [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), remote_cmd],
            input=text.rstrip("\n"),
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        audit_desc = f"tmux send ({submit_mode}) -> {session}: {text.strip()[:120]}"
    elif action == "keys":
        if key not in ALLOWED_SPECIAL_KEYS:
            raise ValueError(f"不支持的控制键: {key}（允许: {', '.join(sorted(ALLOWED_SPECIAL_KEYS))}）")
        remote_cmd = (
            "export PATH=\"$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH\"; "
            f"tmux send-keys -t {shlex.quote(session)} {shlex.quote(key)}"
        )
        proc = subprocess.run(
            [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), remote_cmd],
            capture_output=True,
            text=True,
            timeout=8.0,
        )
        audit_desc = f"tmux send-keys {key} -> {session}"
    elif action == "kill":
        remote_cmd = (
            "export PATH=\"$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH\"; "
            f"tmux kill-session -t {shlex.quote(session)}"
        )
        proc = subprocess.run(
            [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), remote_cmd],
            capture_output=True,
            text=True,
            timeout=8.0,
        )
        audit_desc = f"tmux kill-session -> {session}"
    else:
        raise ValueError(f"未知 tmux 操作: {action}")

    duration_ms = round((time.monotonic() - t0) * 1000)
    err_msg = _simplify_ssh_error(proc.stderr, proc.returncode) if proc.returncode != 0 else ""
    with closing(db.connect()) as conn:
        db.record_ssh_audit(
            conn,
            host_id=host_id,
            actor=actor,
            action=f"tmux_{action}",
            command=audit_desc,
            cwd=cwd,
            exit_code=int(proc.returncode),
            duration_ms=duration_ms,
            output_preview=err_msg or "OK",
        )

    if proc.returncode != 0:
        raise RuntimeError(err_msg or f"远端 tmux 操作失败 (exit {proc.returncode})")

    return {
        "host_id": host_id,
        "session": session,
        "action": action,
        "duration_ms": duration_ms,
        "updated_at": db.now_iso(),
    }


REMOTE_SCAN_PROJECTS_PY = r'''
import getpass, json, os, sqlite3, subprocess, sys

extra_roots = json.loads(sys.argv[1]) if len(sys.argv) > 1 else []
user = getpass.getuser()
home = os.path.expanduser("~")

IGNORE_NAMES = {
    "node_modules", "__pycache__", "venv", ".venv", "env", "miniconda3", "anaconda3",
    "mambaforge", "conda", "go", "snap", "Desktop", "Downloads", "Documents", "Music",
    "Pictures", "Videos", "Public", "Templates", "lost+found",
}
PROJECT_MARKERS = (
    ".git", "pyproject.toml", "setup.py", "package.json", "Cargo.toml",
    "go.mod", "Makefile", "CMakeLists.txt", "README.md", "AGENTS.md",
    "requirements.txt", "Dockerfile",
)

def norm_root(r):
    p = os.path.expanduser(str(r or "").strip())
    if not p:
        return ""
    return p.rstrip("/") if len(p) > 1 else p

candidate_roots = []
for r in [
    *extra_roots,
    f"/data/workspace/{user}",
    f"/data/{user}",
    f"/workspace/{user}",
    os.path.join(home, "projects"),
    os.path.join(home, "workspace"),
    os.path.join(home, "work"),
    os.path.join(home, "code"),
    home,
]:
    nr = norm_root(r)
    if nr and nr not in candidate_roots and os.path.isdir(nr):
        candidate_roots.append(nr)

seen_real = {}
items = []

def inspect_dir(display_path, *, require_marker=False):
    if not display_path or not os.path.isdir(display_path):
        return
    rp = os.path.realpath(display_path)
    if rp == os.path.realpath(home) or rp == "/":
        return
    if any(seg in rp for seg in ("/.codex/worktrees/", "/.lark-channel-workspaces/", "/tmp/")):
        return
    if rp in seen_real:
        return
    try:
        entries = set(os.listdir(display_path))
    except OSError:
        return
    markers = [m for m in PROJECT_MARKERS if m in entries]
    if require_marker and not markers:
        return
    seen_real[rp] = display_path
    items.append({
        "name": os.path.basename(display_path) or display_path,
        "path": display_path,
        "has_git": ".git" in markers,
        "markers": markers[:6],
    })

# 1. Scan immediate child directories under candidate roots
for root in candidate_roots:
    is_home = (os.path.realpath(root) == os.path.realpath(home))
    try:
        names = sorted(os.listdir(root))
    except OSError:
        continue
    for name in names[:80]:
        if name.startswith(".") or name in IGNORE_NAMES:
            continue
        full = os.path.join(root, name)
        if not os.path.isdir(full):
            continue
        # Under dedicated workspace roots (/data/workspace/<user>, ~/projects, etc.), include all non-hidden folders;
        # under raw $HOME, include folders (if it has markers OR non-system folder)
        inspect_dir(full, require_marker=False)

# 2. Enrich with recent Codex thread cwds (if not already captured under a symlinked /data path)
codex_db = os.path.join(home, ".codex", "state_5.sqlite")
if os.path.isfile(codex_db):
    try:
        con = sqlite3.connect(f"file:{codex_db}?mode=ro", uri=True, timeout=0.5)
        for (cwd,) in con.execute("SELECT DISTINCT cwd FROM threads WHERE cwd != '' ORDER BY updated_at DESC LIMIT 20"):
            inspect_dir(cwd.rstrip("/"), require_marker=True)
        con.close()
    except Exception:
        pass

print(json.dumps({"roots": candidate_roots, "projects": items[:80]}, ensure_ascii=False))
'''


def scan_host_projects(host_id: str, *, extra_roots: list[str] | None = None) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    roots = list(dict.fromkeys([*(cfg.get("scan_roots") or []), *(extra_roots or [])]))
    if cfg.get("default_cwd") and cfg["default_cwd"] != "~":
        roots.insert(0, cfg["default_cwd"])
    roots = list(dict.fromkeys(roots))

    remote_cmd = f"python3 - {shlex.quote(json.dumps(roots, ensure_ascii=False))}"
    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), remote_cmd],
        input=REMOTE_SCAN_PROJECTS_PY,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=12.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(_simplify_ssh_error(proc.stderr, proc.returncode))
    lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
    data = json.loads(lines[-1]) if lines else {"roots": [], "projects": []}

    saved: list[dict[str, Any]] = []
    with closing(db.connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for item in data.get("projects") or []:
            saved.append(
                db.upsert_project(
                    conn,
                    host=host_id,
                    path=item["path"],
                    name=item.get("name"),
                    has_git=bool(item.get("has_git")),
                    markers=item.get("markers") or [],
                    source="discovered",
                )
            )
        conn.commit()
        all_host_projects = db.list_projects(conn, host=host_id)

    return {
        "host_id": host_id,
        "roots": data.get("roots") or [],
        "scanned": len(saved),
        "projects": all_host_projects,
    }


def create_or_register_project(
    host_id: str,
    *,
    path: str,
    name: str = "",
    description: str = "",
    namespace: str = "general",
    mkdir: bool = True,
    git_init: bool = False,
    actor: str = "user",
) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    raw_path = db._normalize_project_path(path)

    # Expand ~ on remote host, optionally mkdir -p and git init, and probe markers
    helper_py = r'''
import json, os, subprocess, sys
raw_path, do_mkdir, do_git = sys.argv[1], sys.argv[2] == "1", sys.argv[3] == "1"
p = os.path.expanduser(raw_path).rstrip("/") or "/"
if do_mkdir:
    os.makedirs(p, exist_ok=True)
if not os.path.isdir(p):
    sys.stderr.write(f"远端目录不存在: {p}\n")
    sys.exit(2)
if do_git and not os.path.exists(os.path.join(p, ".git")):
    subprocess.run(["git", "init"], cwd=p, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
entries = set(os.listdir(p))
markers = [m for m in (".git","pyproject.toml","setup.py","package.json","Cargo.toml","go.mod","Makefile","README.md","AGENTS.md","requirements.txt","Dockerfile") if m in entries]
print(json.dumps({"path": p, "has_git": ".git" in markers, "markers": markers[:6]}, ensure_ascii=False))
'''
    t0 = time.monotonic()
    remote_cmd = (
        f"python3 - {shlex.quote(raw_path)} {'1' if mkdir else '0'} {'1' if git_init else '0'}"
    )
    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), remote_cmd],
        input=helper_py,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=12.0,
    )
    duration_ms = round((time.monotonic() - t0) * 1000)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or _simplify_ssh_error(proc.stderr, proc.returncode)
        raise RuntimeError(err)

    lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
    meta = json.loads(lines[-1]) if lines else {"path": raw_path, "has_git": False, "markers": []}
    final_path = meta.get("path") or raw_path

    with closing(db.connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        proj = db.upsert_project(
            conn,
            host=host_id,
            path=final_path,
            name=name or Path(final_path).name,
            description=description,
            namespace=namespace or "general",
            has_git=bool(meta.get("has_git")),
            markers=meta.get("markers") or [],
            source="manual",
            pinned=True,
        )
        db.record_ssh_audit(
            conn,
            host_id=host_id,
            actor=actor,
            action="project_create" if mkdir else "project_register",
            command=f"{'mkdir -p ' if mkdir else 'register '}{final_path}" + (" && git init" if git_init else ""),
            cwd=final_path,
            exit_code=0,
            duration_ms=duration_ms,
            output_preview=proj["name"],
        )
        conn.commit()
        all_host_projects = db.list_projects(conn, host=host_id)

    return {
        "host_id": host_id,
        "project": proj,
        "projects": all_host_projects,
    }


REMOTE_AI_STATUS_PY = r'''
import datetime, glob, json, os, re, shutil, sqlite3, subprocess, sys, time

fetch_agy_models = (len(sys.argv) > 1 and sys.argv[1] == "1")
home = os.path.expanduser("~")
extra_path = os.path.join(home, ".local/bin") + ":" + os.path.join(home, ".opencode/bin") + ":" + os.path.join(home, ".npm-global/bin") + ":/usr/local/bin:/usr/bin:/bin"
env = {**os.environ, "PATH": extra_path + ":" + os.environ.get("PATH", ""), "LC_ALL": "C"}

now_ts = time.time()
today_start = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
week_start = now_ts - 7 * 86400

def parse_iso(s):
    if not s:
        return None
    s = str(s).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None

def load_cc_env():
    out = {}
    p = os.path.join(home, ".gemini/config/command-center.env")
    if os.path.isfile(p):
        for raw in open(p, encoding="utf-8", errors="replace"):
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            out[k] = v.strip().strip('"').strip("'")
    return out

cc_env = load_cc_env()

commander_harness = (cc_env.get("CC_COMMANDER_HARNESS") or "agy").strip().lower()
if commander_harness not in ("agy", "opencode"):
    commander_harness = "agy"

# ---------------- 1. AGY Model Config & Usage ----------------
agy_bin = shutil.which("agy", path=env["PATH"])
agy_settings_path = os.path.join(home, ".gemini/antigravity-cli/settings.json")
agy_settings = {}
if os.path.isfile(agy_settings_path):
    try:
        agy_settings = json.load(open(agy_settings_path, encoding="utf-8"))
    except Exception:
        pass

agy_models_list = []
if fetch_agy_models and agy_bin:
    try:
        raw_m = subprocess.check_output([agy_bin, "models"], text=True, stderr=subprocess.DEVNULL, timeout=8.0, env=env)
        for line in raw_m.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("fetching"):
                continue
            parts = line.split("\t", 1)
            if len(parts) == 2:
                agy_models_list.append({"id": parts[0].strip(), "name": parts[1].strip()})
            else:
                sp = line.split(None, 1)
                if sp:
                    agy_models_list.append({"id": sp[0], "name": sp[1].strip() if len(sp) > 1 else sp[0]})
    except Exception:
        pass

agy_today = {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0}
agy_7d = {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0}
agy_by_model = {}
agy_latest_model = ""
agy_latest_ts = 0.0

brain_glob = os.path.join(home, ".gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl")
for tpath in glob.glob(brain_glob):
    try:
        if os.path.getmtime(tpath) < week_start - 3600:
            continue
        with open(tpath, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"input_tokens"' not in line and '"output_tokens"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                in_t = int(obj.get("input_tokens") or 0)
                cr_t = int(obj.get("cache_read_tokens") or 0)
                out_t = int(obj.get("output_tokens") or 0)
                # In AGY transcripts, input_tokens is uncached fresh input and cache_read_tokens is cached input.
                tot_t = in_t + cr_t + out_t
                if tot_t <= 0:
                    continue
                ts = parse_iso(obj.get("created_at")) or os.path.getmtime(tpath)
                if ts < week_start:
                    continue
                mname = str(obj.get("model") or "unknown")
                if ts >= agy_latest_ts:
                    agy_latest_ts = ts
                    agy_latest_model = mname
                agy_7d["turns"] += 1
                agy_7d["input_tokens"] += in_t
                agy_7d["cache_read_tokens"] += cr_t
                agy_7d["output_tokens"] += out_t
                agy_7d["total_tokens"] += tot_t
                bm = agy_by_model.setdefault(mname, {"turns": 0, "total_tokens": 0})
                bm["turns"] += 1
                bm["total_tokens"] += tot_t
                if ts >= today_start:
                    agy_today["turns"] += 1
                    agy_today["input_tokens"] += in_t
                    agy_today["cache_read_tokens"] += cr_t
                    agy_today["output_tokens"] += out_t
                    agy_today["total_tokens"] += tot_t
    except Exception:
        continue

agy_current_model = cc_env.get("CC_AGY_MODEL") or agy_settings.get("model") or agy_latest_model or ""

if commander_harness == "opencode":
    # Upper-layer commander runs on OpenCode + Company Gemini: report its model/usage instead of AGY's.
    oc_model = cc_env.get("CC_OPENCODE_MODEL", "")
    oc_cfg_p = os.path.join(home, ".config/opencode/opencode.json")
    agy_models_list = []
    if os.path.isfile(oc_cfg_p):
        try:
            oc_cfg = json.load(open(oc_cfg_p, encoding="utf-8"))
            if not oc_model:
                m0 = oc_cfg.get("model")
                if isinstance(m0, str):
                    oc_model = m0
                elif isinstance(m0, dict) and m0.get("providerID") and m0.get("model"):
                    oc_model = f"{m0['providerID']}/{m0['model']}"
            for prov_id, prov in (oc_cfg.get("providers") or {}).items():
                for mid, md in (prov.get("models") or {}).items():
                    agy_models_list.append({"id": f"{prov_id}/{mid}", "name": (md or {}).get("name") or mid})
        except Exception:
            pass
    agy_today = {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    agy_7d = {"turns": 0, "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    agy_by_model = {}
    agy_latest_model = oc_model or ""
    agy_latest_ts = 0.0
    oc_db = os.path.join(home, ".local/share/opencode/opencode.db")
    if os.path.isfile(oc_db):
        try:
            con = sqlite3.connect(f"file:{oc_db}?mode=ro", uri=True, timeout=0.5)
            for mid, t_upd, tin, tout, tcr in con.execute(
                "SELECT model, time_updated, tokens_input, tokens_output, tokens_cache_read FROM session_v2"
            ):
                try:
                    ts = float(t_upd) / 1000.0
                except Exception:
                    continue
                if ts < week_start:
                    continue
                in_t = int(tin or 0)
                cr_t = int(tcr or 0)
                out_t = int(tout or 0)
                tot_t = in_t + cr_t + out_t
                if tot_t <= 0:
                    continue
                mname = oc_model or "unknown"
                try:
                    mj = json.loads(mid) if mid else None
                    if isinstance(mj, dict) and mj.get("providerID") and mj.get("id"):
                        mname = f"{mj['providerID']}/{mj['id']}"
                except Exception:
                    pass
                if ts >= agy_latest_ts:
                    agy_latest_ts = ts
                    agy_latest_model = mname
                agy_7d["turns"] += 1
                agy_7d["input_tokens"] += in_t
                agy_7d["cache_read_tokens"] += cr_t
                agy_7d["output_tokens"] += out_t
                agy_7d["total_tokens"] += tot_t
                bm = agy_by_model.setdefault(mname, {"turns": 0, "total_tokens": 0})
                bm["turns"] += 1
                bm["total_tokens"] += tot_t
                if ts >= today_start:
                    agy_today["turns"] += 1
                    agy_today["input_tokens"] += in_t
                    agy_today["cache_read_tokens"] += cr_t
                    agy_today["output_tokens"] += out_t
                    agy_today["total_tokens"] += tot_t
            con.close()
        except Exception:
            pass
    agy_current_model = oc_model or agy_current_model

# ---------------- 2. Codex Model Config, Models Cache & Usage/Quota ----------------
codex_dir = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
codex_cfg_path = os.path.join(codex_dir, "config.toml")
codex_model = cc_env.get("CC_CODEX_MODEL", "")
codex_effort = cc_env.get("CC_CODEX_EFFORT", "")
codex_service_tier = ""
if os.path.isfile(codex_cfg_path):
    try:
        cfg_txt = open(codex_cfg_path, encoding="utf-8", errors="replace").read()
        # Only parse top-level keys before first [section]
        top_part = cfg_txt.split("\n[", 1)[0]
        m1 = re.search(r'(?m)^\s*model\s*=\s*"([^"]+)"', top_part)
        if m1:
            codex_model = m1.group(1)
        m2 = re.search(r'(?m)^\s*model_reasoning_effort\s*=\s*"([^"]+)"', top_part)
        if m2:
            codex_effort = m2.group(1)
        m3 = re.search(r'(?m)^\s*service_tier\s*=\s*"([^"]+)"', top_part)
        if m3:
            codex_service_tier = m3.group(1)
    except Exception:
        pass

codex_models_list = []
models_cache_path = os.path.join(codex_dir, "models_cache.json")
if os.path.isfile(models_cache_path):
    try:
        mc = json.load(open(models_cache_path, encoding="utf-8"))
        arr = mc.get("models", mc if isinstance(mc, list) else [])
        for m in arr:
            if not isinstance(m, dict):
                continue
            if m.get("visibility") == "hide":
                continue
            slug = str(m.get("slug") or m.get("id") or "").strip()
            if not slug:
                continue
            effs = [
                (e.get("effort") if isinstance(e, dict) else str(e))
                for e in (m.get("supported_reasoning_levels") or [])
            ]
            codex_models_list.append({
                "id": slug,
                "name": str(m.get("display_name") or m.get("name") or slug),
                "efforts": [e for e in effs if e],
            })
    except Exception:
        pass

codex_rate_limits = None
codex_rate_ts = 0.0
codex_today = {"sessions": 0, "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0, "total_tokens": 0}
codex_7d = {"sessions": 0, "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0, "total_tokens": 0}

rollout_files = sorted(
    glob.glob(os.path.join(codex_dir, "sessions/*/*/*/rollout-*.jsonl")),
    key=os.path.getmtime,
    reverse=True,
)
for rf in rollout_files[:80]:
    try:
        mt = os.path.getmtime(rf)
        if mt < week_start - 3600 and codex_rate_limits is not None:
            break
        with open(rf, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            sz = fp.tell()
            fp.seek(max(0, sz - 131072))
            tail_lines = fp.read().decode("utf-8", "replace").splitlines()
        last_tc = None
        last_tc_ts = mt
        for line in reversed(tail_lines):
            if '"token_count"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            pl = obj.get("payload")
            if isinstance(pl, dict) and pl.get("type") == "token_count":
                ts = parse_iso(obj.get("timestamp")) or mt
                if pl.get("rate_limits") and ts >= codex_rate_ts:
                    codex_rate_limits = pl["rate_limits"]
                    codex_rate_ts = ts
                if last_tc is None and isinstance(pl.get("info"), dict) and isinstance(pl["info"].get("total_token_usage"), dict):
                    last_tc = pl["info"]["total_token_usage"]
                    last_tc_ts = ts
                if last_tc is not None and codex_rate_limits is not None:
                    break
        if last_tc and last_tc_ts >= week_start:
            in_t = int(last_tc.get("input_tokens") or 0)
            ci_t = int(last_tc.get("cached_input_tokens") or 0)
            out_t = int(last_tc.get("output_tokens") or 0)
            ro_t = int(last_tc.get("reasoning_output_tokens") or 0)
            tot_t = int(last_tc.get("total_tokens") or (in_t + out_t))
            codex_7d["sessions"] += 1
            codex_7d["input_tokens"] += in_t
            codex_7d["cached_input_tokens"] += ci_t
            codex_7d["output_tokens"] += out_t
            codex_7d["reasoning_output_tokens"] += ro_t
            codex_7d["total_tokens"] += tot_t
            if last_tc_ts >= today_start:
                codex_today["sessions"] += 1
                codex_today["input_tokens"] += in_t
                codex_today["cached_input_tokens"] += ci_t
                codex_today["output_tokens"] += out_t
                codex_today["reasoning_output_tokens"] += ro_t
                codex_today["total_tokens"] += tot_t
    except Exception:
        continue

# Also aggregate total tokens across state_5.sqlite threads if available
codex_threads_count = 0
codex_threads_tokens_7d = 0
state_db = os.path.join(codex_dir, "state_5.sqlite")
if os.path.isfile(state_db):
    try:
        con = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=0.5)
        row = con.execute("SELECT COUNT(*), COALESCE(SUM(tokens_used), 0) FROM threads WHERE updated_at >= ?", (int(week_start),)).fetchone()
        if row:
            codex_threads_count = int(row[0] or 0)
            codex_threads_tokens_7d = int(row[1] or 0)
        con.close()
    except Exception:
        pass

out = {
    "commander_harness": commander_harness,
    "agy": {
        "installed": bool(agy_bin) if commander_harness == "agy" else bool(
            shutil.which("opencode", path=env["PATH"]) or os.path.isfile(os.path.join(home, ".opencode/bin/opencode"))
        ),
        "current_model": agy_current_model,
        "latest_model": agy_latest_model,
        "latest_at": datetime.datetime.fromtimestamp(agy_latest_ts, datetime.timezone.utc).isoformat(timespec="seconds") if agy_latest_ts else "",
        "models": agy_models_list,
        "usage": {
            "today": agy_today,
            "days_7": agy_7d,
            "by_model": [
                {"model": k, "turns": v["turns"], "total_tokens": v["total_tokens"]}
                for k, v in sorted(agy_by_model.items(), key=lambda kv: kv[1]["total_tokens"], reverse=True)[:8]
            ],
        },
    },
    "codex": {
        "installed": bool(shutil.which("codex", path=env["PATH"])),
        "current_model": codex_model,
        "current_effort": codex_effort or "medium",
        "service_tier": codex_service_tier,
        "models": codex_models_list,
        "rate_limits": codex_rate_limits,
        "rate_limits_at": datetime.datetime.fromtimestamp(codex_rate_ts, datetime.timezone.utc).isoformat(timespec="seconds") if codex_rate_ts else "",
        "usage": {
            "today": codex_today,
            "days_7": codex_7d,
            "threads_7d": codex_threads_count,
            "threads_tokens_7d": codex_threads_tokens_7d,
        },
    },
}
print(json.dumps(out, ensure_ascii=False))
'''

_AI_CACHE_LOCK = threading.Lock()
_AI_CACHE: dict[str, dict[str, Any]] = {}
_AGY_MODELS_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}


def get_cached_ai_status(host_id: str) -> dict[str, Any] | None:
    with _AI_CACHE_LOCK:
        return _AI_CACHE.get(host_id)


def collect_host_ai_status(host_id: str, *, force_models: bool = False) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    now = time.monotonic()
    with _AI_CACHE_LOCK:
        cached_models_entry = _AGY_MODELS_CACHE.get(host_id)
    need_agy_models = force_models or not cached_models_entry or (now - cached_models_entry[0] > 1800.0)

    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), f"python3 - {'1' if need_agy_models else '0'}"],
        input=REMOTE_AI_STATUS_PY,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(_simplify_ssh_error(proc.stderr, proc.returncode))
    lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
    data = json.loads(lines[-1]) if lines else {}
    agy_models = data.get("agy", {}).get("models") or []
    with _AI_CACHE_LOCK:
        if agy_models:
            _AGY_MODELS_CACHE[host_id] = (now, agy_models)
        elif host_id in _AGY_MODELS_CACHE:
            data.setdefault("agy", {})["models"] = _AGY_MODELS_CACHE[host_id][1]
        data["host_id"] = host_id
        data["checked_at"] = db.now_iso()
        _AI_CACHE[host_id] = data
    return data


def update_host_ai_models(
    host_id: str,
    *,
    agy_model: str | None = None,
    opencode_model: str | None = None,
    codex_model: str | None = None,
    codex_effort: str | None = None,
    actor: str = "web-user",
) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    safe_re = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,79}$")
    model_re = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,119}$")
    am = (agy_model or "").strip() if agy_model is not None else None
    om = (opencode_model or "").strip() if opencode_model is not None else None
    cm = (codex_model or "").strip() if codex_model is not None else None
    ce = (codex_effort or "").strip() if codex_effort is not None else None
    for val, label in ((am, "agy_model"), (cm, "codex_model"), (ce, "codex_effort")):
        if val and not safe_re.fullmatch(val):
            raise ValueError(f"非法 {label}: {val}")
    if om and not model_re.fullmatch(om):
        raise ValueError(f"非法 opencode_model: {om}")

    helper_py = r'''
import json, os, re, shlex, shutil, sys
from pathlib import Path

payload = json.loads(sys.argv[1])
am, om, cm, ce = payload.get("agy_model"), payload.get("opencode_model"), payload.get("codex_model"), payload.get("codex_effort")
home = Path.home()

# 1. Update ~/.gemini/config/command-center.env
env_p = home / ".gemini/config/command-center.env"
env_p.parent.mkdir(parents=True, exist_ok=True)
lines = env_p.read_text(encoding="utf-8", errors="replace").splitlines() if env_p.exists() else []

def set_env_key(lines_in, key, val):
    if val is None:
        return lines_in
    new_line = f"{key}={shlex.quote(val)}" if val else ""
    out = []
    replaced = False
    for ln in lines_in:
        if re.match(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=", ln):
            if new_line and not replaced:
                out.append(new_line)
                replaced = True
            continue
        out.append(ln)
    if new_line and not replaced:
        out.append(new_line)
    return out

if am is not None:
    lines = set_env_key(lines, "CC_AGY_MODEL", am)
if om is not None:
    lines = set_env_key(lines, "CC_OPENCODE_MODEL", om)
if cm is not None:
    lines = set_env_key(lines, "CC_CODEX_MODEL", cm)
if ce is not None:
    lines = set_env_key(lines, "CC_CODEX_EFFORT", ce)
env_p.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
os.chmod(env_p, 0o600)

# 2. Update ~/.gemini/antigravity-cli/settings.json if AGY model specified
if am is not None:
    sp = home / ".gemini/antigravity-cli/settings.json"
    if sp.parent.exists():
        try:
            sdata = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
        except Exception:
            sdata = {}
        if am:
            sdata["model"] = am
        else:
            sdata.pop("model", None)
        sp.write_text(json.dumps(sdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

# 3. Update top-level model & model_reasoning_effort in ~/.codex/config.toml
if cm is not None or ce is not None:
    cp = home / ".codex/config.toml"
    cp.parent.mkdir(parents=True, exist_ok=True)
    orig = cp.read_text(encoding="utf-8", errors="replace") if cp.exists() else ""
    if cp.exists() and not cp.with_suffix(".toml.bak.model").exists():
        shutil.copy2(cp, cp.with_suffix(".toml.bak.model"))
    if "\n[" in orig:
        top, rest = orig.split("\n[", 1)
        rest = "\n[" + rest
    elif orig.startswith("["):
        top, rest = "", orig
    else:
        top, rest = orig, ""
    top_lines = top.splitlines()
    def set_toml_top(tlines, key, val):
        if val is None or val == "":
            return tlines
        pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
        out = []
        done = False
        for ln in tlines:
            if pat.match(ln):
                if not done:
                    out.append(f'{key} = "{val}"')
                    done = True
                continue
            out.append(ln)
        if not done:
            out.append(f'{key} = "{val}"')
        return out
    top_lines = set_toml_top(top_lines, "model", cm)
    top_lines = set_toml_top(top_lines, "model_reasoning_effort", ce)
    top_block = "\n".join(top_lines).rstrip("\n")
    rest_block = rest.lstrip("\n")
    if top_block and rest_block:
        new_toml = top_block + "\n\n" + rest_block
    elif top_block:
        new_toml = top_block + "\n"
    else:
        new_toml = rest_block
    if new_toml and not new_toml.endswith("\n"):
        new_toml += "\n"
    cp.write_text(new_toml, encoding="utf-8")
    os.chmod(cp, 0o600)

print(json.dumps({"ok": True, "agy_model": am, "opencode_model": om, "codex_model": cm, "codex_effort": ce}, ensure_ascii=False))
'''
    t0 = time.monotonic()
    arg_json = json.dumps({"agy_model": am, "opencode_model": om, "codex_model": cm, "codex_effort": ce}, ensure_ascii=False)
    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), f"python3 - {shlex.quote(arg_json)}"],
        input=helper_py,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=12.0,
    )
    dur_ms = round((time.monotonic() - t0) * 1000)
    if proc.returncode != 0:
        raise RuntimeError(_simplify_ssh_error(proc.stderr, proc.returncode))

    desc_parts = []
    if am is not None:
        desc_parts.append(f"agy={am or 'default'}")
    if om is not None:
        desc_parts.append(f"opencode={om or 'default'}")
    if cm is not None:
        desc_parts.append(f"codex={cm}")
    if ce is not None:
        desc_parts.append(f"effort={ce}")
    with closing(db.connect()) as conn:
        db.record_ssh_audit(
            conn,
            host_id=host_id,
            actor=actor,
            action="ai_model_set",
            command=" ".join(desc_parts) or "ai_model_set",
            cwd="~",
            exit_code=0,
            duration_ms=dur_ms,
            output_preview="updated",
        )

    return collect_host_ai_status(host_id, force_models=False)


_CMDR_WAKE_LOCK = threading.Lock()
_CMDR_WAKE_TS: dict[str, float] = {}


def parse_remote_cluster_env(host_id: str, env_path: str) -> dict[str, Any]:
    """Read ONLY cluster node/user vars (FDX_CLUSTER_HOSTS / FDX_SSH_USER) from a remote .env file."""
    cfg = get_host_config(host_id)
    helper = r'''
import json, os, sys
p = os.path.expanduser(sys.argv[1].strip())
if not p or not os.path.isfile(p):
    print(json.dumps({"ok": False, "error": f"远端未找到 .env 文件: {p}"}, ensure_ascii=False))
    sys.exit(0)
found = {}
for raw in open(p, encoding="utf-8", errors="replace"):
    ln = raw.strip()
    if not ln or ln.startswith("#") or "=" not in ln:
        continue
    k, v = ln.split("=", 1)
    k = k.strip()
    if k.startswith("export "):
        k = k[7:].strip()
    if k in ("FDX_CLUSTER_HOSTS", "CLUSTER_HOSTS", "FDX_SSH_USER", "SSH_USER"):
        found[k] = v.strip().strip('"').strip("'")
nodes = found.get("FDX_CLUSTER_HOSTS") or found.get("CLUSTER_HOSTS") or ""
user = found.get("FDX_SSH_USER") or found.get("SSH_USER") or ""
print(json.dumps({"ok": True, "env_path": p, "cluster_nodes": nodes, "cluster_ssh_user": user}, ensure_ascii=False))
'''
    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), f"python3 - {shlex.quote(env_path)}"],
        input=helper,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=10.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(_simplify_ssh_error(proc.stderr, proc.returncode))
    lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
    return json.loads(lines[-1]) if lines else {"ok": False, "error": "解析失败"}


def ensure_host_commander_running(
    host_id: str,
    *,
    reason: str = "task_dispatch",
    actor: str = "system",
    force: bool = False,
    force_restart: bool = False,
) -> dict[str, Any]:
    """Ensure the remote host's AGY commander is running & healthy, with auto-healing and clear diagnostics."""
    if not host_id:
        return {"ok": False, "skipped": True, "code": "empty_host", "message": "未指定目标服务器"}
    try:
        cfg = get_host_config(host_id)
    except KeyError:
        return {"ok": False, "skipped": True, "code": "unknown_host", "message": f"未知服务器节点: {host_id}"}
    if not cfg.get("enabled", True):
        return {"ok": False, "skipped": True, "code": "disabled", "message": f"服务器 {host_id} 已停用"}

    now = time.monotonic()
    with _CMDR_WAKE_LOCK:
        last = _CMDR_WAKE_TS.get(host_id, 0.0)
        if not force and not force_restart and (now - last) < 8.0:
            return {"ok": True, "skipped": True, "code": "cooldown", "message": "总管唤醒冷却中"}
        _CMDR_WAKE_TS[host_id] = now

    healer_py = r'''
import json, os, re, shutil, subprocess, sys, time

force_restart = (len(sys.argv) > 1 and sys.argv[1] == "1")
host_id = sys.argv[2] if len(sys.argv) > 2 else ""
home = os.path.expanduser("~")
env = {**os.environ, "PATH": f"{home}/.local/bin:{home}/.opencode/bin:{home}/.npm-global/bin:/usr/local/bin:/usr/bin:/bin:" + os.environ.get("PATH", "")}

cc_env = {}
env_f = os.path.join(home, ".gemini/config/command-center.env")
if os.path.isfile(env_f):
    for raw in open(env_f, encoding="utf-8", errors="replace"):
        ln = raw.strip()
        if ln and not ln.startswith("#") and "=" in ln:
            k, v = ln.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            cc_env[k] = v.strip().strip('"').strip("'")

default_sess = "Aagy_dev" if host_id == "local" else f"Aagy_{re.sub(r'[^a-z0-9]', '_', host_id.lower())}"
sess = cc_env.get("CC_COMMANDER_SESSION") or default_sess
launcher = os.path.join(home, ".gemini/config/bin/launch_commander.sh")
agy_bin = shutil.which("agy", path=env["PATH"])
def _agy_cli_signed_in(home):
    # Linux builds keep the OAuth token in the system keyring; the CLI log of the latest run records the sign-in.
    try:
        with open(os.path.join(home, ".gemini/antigravity-cli/cli.log"), "rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 524288))
            tail = stream.read()
    except OSError:
        return False
    return b"authenticated successfully" in tail or b"authenticated via keyring" in tail

token_p = os.path.join(home, ".gemini/antigravity-cli/antigravity-oauth-token")
agy_logged_in = (os.path.isfile(token_p) and os.path.getsize(token_p) > 10) or _agy_cli_signed_in(home)
harness = (cc_env.get("CC_COMMANDER_HARNESS") or "agy").strip().lower()
if harness not in ("agy", "opencode"):
    harness = "agy"
harness_label = "OpenCode" if harness == "opencode" else "AGY"
oc_bin = shutil.which("opencode", path=env["PATH"])
if not oc_bin:
    _oc_p = os.path.join(home, ".opencode/bin/opencode")
    if os.path.isfile(_oc_p) and os.access(_oc_p, os.X_OK):
        oc_bin = _oc_p
oc_cfg_p = os.path.join(home, ".config/opencode/opencode.json")
oc_configured = False
if os.path.isfile(oc_cfg_p):
    try:
        _oc_d = json.load(open(oc_cfg_p, encoding="utf-8"))
        oc_configured = bool(_oc_d.get("providers") or _oc_d.get("provider"))
    except Exception:
        pass
codex_bin = shutil.which("codex", path=env["PATH"])
codex_auth = os.path.join(home, ".codex/auth.json")
codex_logged_in = os.path.isfile(codex_auth) and os.path.getsize(codex_auth) > 10

if not os.path.isfile(launcher) or not os.access(launcher, os.X_OK):
    print(json.dumps({"ok": False, "code": "no_launcher", "started": False, "healed": "", "message": f"{host_id} 尚未配置总管启动脚本 launch_commander.sh"}, ensure_ascii=False))
    sys.exit(0)
if harness == "opencode":
    if not oc_bin:
        print(json.dumps({"ok": False, "code": "opencode_not_installed", "started": False, "healed": "", "message": f"{host_id} 未安装 OpenCode CLI（找不到 opencode 命令），无法启动总管"}, ensure_ascii=False))
        sys.exit(0)
    if not oc_configured:
        print(json.dumps({"ok": False, "code": "opencode_not_configured", "started": False, "healed": "", "message": f"{host_id} 的 OpenCode 尚未配置 provider（~/.config/opencode/opencode.json）"}, ensure_ascii=False))
        sys.exit(0)
elif not agy_bin:
    print(json.dumps({"ok": False, "code": "agy_not_installed", "started": False, "healed": "", "message": f"{host_id} 未安装 AGY CLI（找不到 agy 命令），无法启动总管"}, ensure_ascii=False))
    sys.exit(0)

has_sess = subprocess.run(["tmux", "has-session", "-t", sess], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
healed = ""

if has_sess and force_restart:
    subprocess.run(["tmux", "kill-session", "-t", sess], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    has_sess = False
    healed = "force_restarted"

if has_sess:
    pane_txt = ""
    pane_cmd = ""
    try:
        pane_txt = subprocess.check_output(["tmux", "capture-pane", "-p", "-S", "-35", "-t", sess], text=True, errors="replace", env=env, stderr=subprocess.DEVNULL, timeout=2.0)
        pinfo = subprocess.check_output(["tmux", "list-panes", "-t", sess, "-F", "#{pane_current_command}"], text=True, env=env, stderr=subprocess.DEVNULL, timeout=2.0).splitlines()
        pane_cmd = (pinfo[0].strip().lower() if pinfo else "")
    except Exception:
        pass
    low = pane_txt.lower()
    if harness == "agy" and "do you trust the contents of this project" in low:
        subprocess.run(["tmux", "send-keys", "-t", sess, "Enter"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        healed = "auto_trusted_workspace"
        print(json.dumps({"ok": True, "code": "healed_trust", "started": True, "already_running": True, "healed": healed, "session": sess, "message": f"已自动放行 {host_id} ({sess}) 的目录信任提示，总管开始接单"}, ensure_ascii=False))
        sys.exit(0)
    if harness == "agy" and ("not signed in" in low or "select login method" in low):
        if agy_logged_in:
            # Stale session from BEFORE the user completed OAuth login! Kill & restart cleanly!
            subprocess.run(["tmux", "kill-session", "-t", sess], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            has_sess = False
            healed = "restarted_stale_login_session"
        else:
            print(json.dumps({"ok": False, "code": "agy_not_logged_in", "started": False, "already_running": True, "healed": "", "session": sess, "message": f"{host_id} 上的 AGY 总管尚未登录 Google 账号（会话 {sess} 停留在登录引导页），请点击「⚡ AGY 总管」完成登录"}, ensure_ascii=False))
            sys.exit(0)
    elif pane_cmd in ("bash", "zsh", "sh", "fish"):
        subprocess.run(["tmux", "kill-session", "-t", sess], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        has_sess = False
        healed = "restarted_exited_shell"
    else:
        note_cdx = "" if codex_bin else "（注：本机未安装 Codex，任务由总管直接执行）"
        print(json.dumps({"ok": True, "code": "running", "started": False, "already_running": True, "healed": "", "session": sess, "message": f"{host_id} 总管 ({sess}) 在线运行中{note_cdx}"}, ensure_ascii=False))
        sys.exit(0)

if harness == "agy" and not agy_logged_in:
    # Still launch session so user can click ⚡ AGY 总管 and see login prompt, while returning explicit error!
    subprocess.run([launcher], env=env, capture_output=True, text=True, timeout=8.0)
    print(json.dumps({"ok": False, "code": "agy_not_logged_in", "started": True, "already_running": False, "healed": "", "session": sess, "message": f"{host_id} 上的 AGY CLI 尚未登录 Google 账号！已为您打开登录引导会话 ({sess})，请点击「⚡ AGY 总管」完成登录"}, ensure_ascii=False))
    sys.exit(0)

p_launch = subprocess.run([launcher], env=env, capture_output=True, text=True, timeout=10.0)
if p_launch.returncode != 0:
    err_s = (p_launch.stderr or p_launch.stdout or "").strip()[:180]
    print(json.dumps({"ok": False, "code": "launch_failed", "started": False, "healed": healed, "session": sess, "message": f"启动 {host_id} 总管失败: {err_s}"}, ensure_ascii=False))
    sys.exit(0)

# Give agy ~2.2s to render initial workspace trust prompt or surface any immediate auth/exit state
time.sleep(2.2)
try:
    if subprocess.run(["tmux", "has-session", "-t", sess], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        print(json.dumps({"ok": False, "code": "exited_immediately", "started": False, "healed": healed, "session": sess, "message": f"{host_id} 总管会话 ({sess}) 启动后立即退出，请打开终端核查环境"}, ensure_ascii=False))
        sys.exit(0)
    pt = subprocess.check_output(["tmux", "capture-pane", "-p", "-S", "-30", "-t", sess], text=True, errors="replace", env=env, stderr=subprocess.DEVNULL, timeout=2.0)
    pt_low = pt.lower()
    if harness == "agy" and "do you trust the contents of this project" in pt_low:
        subprocess.run(["tmux", "send-keys", "-t", sess, "Enter"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        healed = (healed + "+auto_trusted").strip("+")
    elif harness == "agy" and ("not signed in" in pt_low or "select login method" in pt_low):
        print(json.dumps({"ok": False, "code": "agy_auth_unreachable", "started": True, "already_running": False, "healed": healed, "session": sess, "message": f"{host_id} 总管 ({sess}) 启动后未能完成账号校验（请检查代理或登录状态）"}, ensure_ascii=False))
        sys.exit(0)
except Exception:
    pass

msg = f"已自动重启卡在旧登录页的 {host_id} 总管 ({sess}) 并开始接单" if "stale_login" in healed else f"已在 {host_id} 启动 {harness_label} 总管 ({sess})"
print(json.dumps({"ok": True, "code": "started", "started": True, "already_running": False, "healed": healed, "session": sess, "message": msg}, ensure_ascii=False))
'''
    t0 = time.monotonic()
    remote_cmd = f"python3 - {'1' if force_restart else '0'} {shlex.quote(host_id)}"
    try:
        proc = subprocess.run(
            [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), remote_cmd],
            input=healer_py,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=16.0,
        )
    except Exception as exc:
        return {"ok": False, "host_id": host_id, "code": "ssh_error", "message": f"连接 {host_id} 失败: {exc}"}

    dur_ms = round((time.monotonic() - t0) * 1000)
    if proc.returncode != 0:
        err = _simplify_ssh_error(proc.stderr, proc.returncode)
        return {"ok": False, "host_id": host_id, "code": "ssh_error", "error": err, "message": f"{host_id} 指令发送失败: {err}", "duration_ms": dur_ms}

    lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
    res = json.loads(lines[-1]) if lines else {"ok": False, "code": "empty_output", "message": "远端未返回状态"}
    res["host_id"] = host_id
    res["duration_ms"] = dur_ms

    if res.get("started") or res.get("healed") or not res.get("ok"):
        try:
            with closing(db.connect()) as conn:
                db.record_ssh_audit(
                    conn,
                    host_id=host_id,
                    actor=actor,
                    action="commander_heal" if res.get("healed") else "commander_auto_start",
                    command=f"ensure_commander ({reason}) -> {res.get('code')}",
                    cwd="~",
                    exit_code=0 if res.get("ok") else 1,
                    duration_ms=dur_ms,
                    output_preview=str(res.get("message") or "")[:200],
                )
        except Exception:
            pass

    return res


def trigger_host_commander_async(
    host_id: str,
    *,
    reason: str = "task_dispatch",
    force: bool = True,
    on_done=None,
) -> None:
    """Fire-and-forget background check that auto-launches/heals the remote host's AGY commander."""
    if not host_id:
        return

    def _run() -> None:
        try:
            res = ensure_host_commander_running(host_id, reason=reason, actor="auto-dispatch", force=force)
            if callable(on_done):
                on_done(host_id, res)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name=f"cmdr-wake-{host_id}").start()


REMOTE_FILE_OPS_PY = r'''
import collections, json, mimetypes, os, re, sys

SENSITIVE_BASENAMES = {
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "authorized_keys",
    "auth.json", "command-center.env", "antigravity-oauth-token", "shadow", "gshadow",
}
SENSITIVE_EXTS = {".pem", ".key", ".p12", ".pfx", ".jks"}

EXT_KIND_MAP = {
    ".md": ("markdown", "markdown"), ".markdown": ("markdown", "markdown"), ".mdx": ("markdown", "markdown"),
    ".pdf": ("pdf", "pdf"),
    ".png": ("image", "image"), ".jpg": ("image", "image"), ".jpeg": ("image", "image"),
    ".gif": ("image", "image"), ".webp": ("image", "image"), ".bmp": ("image", "image"),
    ".ico": ("image", "image"), ".svg": ("image", "svg"),
    ".mp3": ("audio", "audio"), ".wav": ("audio", "audio"), ".ogg": ("audio", "audio"),
    ".flac": ("audio", "audio"), ".m4a": ("audio", "audio"), ".aac": ("audio", "audio"),
    ".mp4": ("video", "video"), ".webm": ("video", "video"), ".mov": ("video", "video"),
    ".json": ("json", "json"), ".jsonl": ("jsonl", "jsonl"), ".ndjson": ("jsonl", "jsonl"),
    ".csv": ("csv", "csv"), ".tsv": ("csv", "tsv"),
    ".html": ("html", "html"), ".htm": ("html", "html"),
    ".tex": ("code", "latex"), ".sty": ("code", "latex"), ".cls": ("code", "latex"), ".bib": ("code", "bibtex"),
    ".py": ("code", "python"), ".pyi": ("code", "python"),
    ".js": ("code", "javascript"), ".mjs": ("code", "javascript"), ".cjs": ("code", "javascript"),
    ".ts": ("code", "typescript"), ".tsx": ("code", "typescript"), ".jsx": ("code", "javascript"),
    ".sh": ("code", "bash"), ".bash": ("code", "bash"), ".zsh": ("code", "bash"),
    ".yaml": ("code", "yaml"), ".yml": ("code", "yaml"), ".toml": ("code", "toml"),
    ".ini": ("code", "ini"), ".cfg": ("code", "ini"), ".conf": ("code", "ini"),
    ".c": ("code", "c"), ".h": ("code", "c"), ".cpp": ("code", "cpp"), ".hpp": ("code", "cpp"), ".cc": ("code", "cpp"),
    ".cu": ("code", "cpp"), ".cuh": ("code", "cpp"),
    ".rs": ("code", "rust"), ".go": ("code", "go"), ".java": ("code", "java"),
    ".sql": ("code", "sql"), ".css": ("code", "css"), ".scss": ("code", "css"), ".xml": ("code", "xml"),
    ".dockerfile": ("code", "dockerfile"), ".makefile": ("code", "makefile"),
    ".txt": ("text", "text"), ".log": ("text", "text"), ".out": ("text", "text"), ".err": ("text", "text"),
    ".rst": ("text", "text"), ".diff": ("code", "diff"), ".patch": ("code", "diff"),
}

def is_sensitive(path):
    rp = os.path.realpath(path)
    bn = os.path.basename(rp).lower()
    if bn in SENSITIVE_BASENAMES:
        return True
    _, ext = os.path.splitext(bn)
    if ext in SENSITIVE_EXTS:
        return True
    if "/.ssh/" in rp and (bn.startswith("id_") or bn.endswith(".key")):
        return True
    if rp in ("/etc/shadow", "/etc/gshadow", "/etc/sudoers"):
        return True
    return False

def classify_file(path):
    bn = os.path.basename(path)
    low = bn.lower()
    _, ext = os.path.splitext(low)
    if low in ("makefile", "dockerfile", "cmakelists.txt", "readme", "license"):
        return "code", low.split(".")[0]
    if ext in EXT_KIND_MAP:
        return EXT_KIND_MAP[ext]
    mime, _ = mimetypes.guess_type(path)
    if mime:
        if mime.startswith("image/"):
            return "image", "image"
        if mime.startswith("audio/"):
            return "audio", "audio"
        if mime.startswith("video/"):
            return "video", "video"
        if mime == "application/pdf":
            return "pdf", "pdf"
        if mime.startswith("text/"):
            return "text", "text"
    return "unknown", ext.lstrip(".") or "text"

def list_dir_payload(target, show_hidden=False, limit=500):
    p = os.path.expanduser(target or "~")
    if not os.path.exists(p):
        return {"ok": False, "error": f"目录不存在: {p}"}
    if not os.path.isdir(p):
        p = os.path.dirname(p) or "/"
    p_norm = os.path.normpath(p)
    rp = os.path.realpath(p_norm)
    parent = os.path.dirname(p_norm) if p_norm != "/" else ""
    entries = []
    truncated = False
    try:
        names = os.listdir(p_norm)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    for name in names:
        if not show_hidden and name.startswith("."):
            continue
        full = os.path.join(p_norm, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        is_dir = os.path.isdir(full)
        kind, lang = ("dir", "dir") if is_dir else classify_file(full)
        entries.append({
            "name": name,
            "path": full,
            "is_dir": is_dir,
            "size": 0 if is_dir else int(st.st_size),
            "mtime": int(st.st_mtime),
            "ext": "" if is_dir else os.path.splitext(name)[1].lower(),
            "kind": kind,
            "lang": lang,
            "sensitive": is_sensitive(full) if not is_dir else False,
        })
    entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
    if len(entries) > limit:
        entries = entries[:limit]
        truncated = True
    return {
        "ok": True,
        "is_dir": True,
        "path": p_norm,
        "real_path": rp,
        "parent": parent,
        "name": os.path.basename(p_norm) or "/",
        "entries": entries,
        "truncated": truncated,
    }

def strip_line_spec(raw):
    s = str(raw or "").strip()
    if s.startswith("file://"):
        s = s[7:]
    line_start = None
    line_end = None
    m = re.search(r"#L(\d+)(?:-L?(\d+))?$", s)
    if m:
        line_start = int(m.group(1))
        line_end = int(m.group(2)) if m.group(2) else line_start
        s = s[:m.start()]
    else:
        m2 = re.search(r":(\d+)(?:-(\d+))?$", s)
        if m2 and not s.startswith("http"):
            line_start = int(m2.group(1))
            line_end = int(m2.group(2)) if m2.group(2) else line_start
            s = s[:m2.start()]
    return s, line_start, line_end

def resolve_path(raw_path, base_dir="", hints=None):
    clean, line_start, line_end = strip_line_spec(raw_path)
    if not clean:
        return None, line_start, line_end
    expanded = os.path.expanduser(clean)
    if os.path.isabs(expanded) and os.path.exists(expanded):
        return os.path.normpath(expanded), line_start, line_end

    clean_rel = clean.lstrip("./")
    base_exp = os.path.expanduser(base_dir) if base_dir else ""
    hint_dirs = []
    for h in (hints or []):
        hs = str(h or "").strip()
        if not hs:
            continue
        hs = os.path.expanduser(hs)
        if not os.path.isabs(hs) and base_exp:
            hs = os.path.join(base_exp, hs)
        if os.path.isfile(hs):
            hs = os.path.dirname(hs)
        if os.path.isdir(hs) and hs not in hint_dirs:
            hint_dirs.append(os.path.normpath(hs))

    candidates = []
    for hd in hint_dirs:
        candidates.append(os.path.join(hd, clean_rel))
    if base_exp and os.path.isdir(base_exp):
        candidates.append(os.path.join(base_exp, clean_rel))
    for cand in candidates:
        if os.path.exists(cand):
            return os.path.normpath(cand), line_start, line_end

    # Fast bounded BFS inside hint_dirs + base_dir for relative paths / bare filenames
    search_roots = list(dict.fromkeys([*hint_dirs, *([os.path.normpath(base_exp)] if base_exp and os.path.isdir(base_exp) else [])]))
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "wandb", ".tox"}
    want_suffix = "/" + clean_rel.strip("/")
    want_base = os.path.basename(clean_rel.rstrip("/"))
    best_base_match = None
    visited = 0
    for root in search_roots:
        q = collections.deque([(root, 0)])
        while q and visited < 600:
            cur, depth = q.popleft()
            visited += 1
            try:
                with os.scandir(cur) as it:
                    for ent in it:
                        ep = ent.path
                        if ep.endswith(want_suffix):
                            return os.path.normpath(ep), line_start, line_end
                        if best_base_match is None and ent.name == want_base:
                            best_base_match = os.path.normpath(ep)
                        if depth < 4 and ent.is_dir(follow_symlinks=False):
                            if not ent.name.startswith(".") and ent.name not in skip_dirs:
                                q.append((ep, depth + 1))
            except OSError:
                continue
    if best_base_match:
        return best_base_match, line_start, line_end
    return None, line_start, line_end

req = json.loads(sys.argv[1])
op = req.get("op")

if op == "list":
    print(json.dumps(list_dir_payload(req.get("path") or "~", bool(req.get("show_hidden"))), ensure_ascii=False))
elif op == "stat":
    target, _, _ = resolve_path(req.get("path"), req.get("base_dir") or "", req.get("hints") or [])
    if not target or not os.path.isfile(target):
        print(json.dumps({"ok": False, "error": f"文件不存在: {req.get('path')}"}, ensure_ascii=False))
    elif is_sensitive(target):
        print(json.dumps({"ok": False, "error": "安全限制：不允许读取敏感凭证或私钥文件"}, ensure_ascii=False))
    else:
        st = os.stat(target)
        mime, _ = mimetypes.guess_type(target)
        print(json.dumps({
            "ok": True,
            "path": target,
            "real_path": os.path.realpath(target),
            "name": os.path.basename(target),
            "size": int(st.st_size),
            "mtime": int(st.st_mtime),
            "mime": mime or "application/octet-stream",
        }, ensure_ascii=False))
elif op == "view":
    target, line_start, line_end = resolve_path(req.get("path"), req.get("base_dir") or "", req.get("hints") or [])
    if not target:
        print(json.dumps({"ok": False, "error": f"未找到路径: {req.get('path')}"}, ensure_ascii=False))
        sys.exit(0)
    if os.path.isdir(target):
        res = list_dir_payload(target, bool(req.get("show_hidden")))
        res["resolved_from"] = req.get("path")
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0)
    if is_sensitive(target):
        print(json.dumps({"ok": False, "error": "安全限制：不允许预览敏感凭证或私钥文件"}, ensure_ascii=False))
        sys.exit(0)
    st = os.stat(target)
    size = int(st.st_size)
    kind, lang = classify_file(target)
    mime, _ = mimetypes.guess_type(target)
    max_bytes = int(req.get("max_bytes") or 524288)
    text_kinds = {"markdown", "json", "jsonl", "csv", "html", "code", "text"}
    content = None
    truncated = False
    lines_count = 0
    if kind in text_kinds or kind == "unknown" or lang == "svg":
        try:
            with open(target, "rb") as fp:
                raw_b = fp.read(max_bytes + 1)
            truncated = len(raw_b) > max_bytes
            if truncated:
                raw_b = raw_b[:max_bytes]
            # Detect binary if NUL byte present
            if b"\x00" in raw_b[:8192] and kind == "unknown":
                kind = "binary"
            else:
                if kind == "unknown":
                    kind = "text"
                content = raw_b.decode("utf-8", errors="replace")
                lines_count = content.count("\n") + (1 if content else 0)
        except OSError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            sys.exit(0)
    print(json.dumps({
        "ok": True,
        "is_dir": False,
        "path": target,
        "real_path": os.path.realpath(target),
        "parent": os.path.dirname(target),
        "name": os.path.basename(target),
        "ext": os.path.splitext(target)[1].lower(),
        "size": size,
        "mtime": int(st.st_mtime),
        "kind": kind,
        "lang": lang,
        "mime": mime or "application/octet-stream",
        "content": content,
        "truncated": truncated,
        "lines_count": lines_count,
        "line_start": line_start,
        "line_end": line_end,
        "resolved_from": req.get("path"),
    }, ensure_ascii=False))
'''


def _run_remote_file_op(host_id: str, req: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    arg_json = json.dumps(req, ensure_ascii=False)
    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), f"python3 - {shlex.quote(arg_json)}"],
        input=REMOTE_FILE_OPS_PY,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(_simplify_ssh_error(proc.stderr, proc.returncode))
    lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
    if not lines:
        raise RuntimeError("远端文件服务未返回结果")
    data = json.loads(lines[-1])
    data["host_id"] = host_id
    return data


def list_remote_dir(host_id: str, *, path: str = "", show_hidden: bool = False) -> dict[str, Any]:
    cfg = get_host_config(host_id)
    target = (path or "").strip()
    if not target:
        roots = cfg.get("scan_roots") or []
        target = roots[0] if roots else (cfg.get("default_cwd") or "~")
    return _run_remote_file_op(host_id, {"op": "list", "path": target, "show_hidden": show_hidden})


def view_remote_file(
    host_id: str,
    *,
    path: str,
    base_dir: str = "",
    hints: list[str] | None = None,
    show_hidden: bool = False,
    max_bytes: int = 524288,
) -> dict[str, Any]:
    return _run_remote_file_op(
        host_id,
        {
            "op": "view",
            "path": path,
            "base_dir": base_dir,
            "hints": hints or [],
            "show_hidden": show_hidden,
            "max_bytes": max_bytes,
        },
        timeout=18.0,
    )


FILE_CACHE_DIR = BASE_DIR / "data" / "file_cache"
FILE_CACHE_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB LRU SSD cache
_FILE_STAGE_LOCK_GUARD = threading.Lock()
_FILE_STAGE_LOCKS: dict[str, threading.Lock] = {}
_FILE_STAT_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_FILE_STAT_TTL_SEC = 15.0


def _stage_lock_for(key: str) -> threading.Lock:
    with _FILE_STAGE_LOCK_GUARD:
        lk = _FILE_STAGE_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _FILE_STAGE_LOCKS[key] = lk
        return lk


def file_cache_path(key: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise ValueError("invalid cache key")
    FILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return FILE_CACHE_DIR / f"{key}.bin"


def evict_file_cache_if_needed() -> None:
    try:
        if not FILE_CACHE_DIR.exists():
            return
        files = []
        total = 0
        for p in FILE_CACHE_DIR.glob("*.bin"):
            try:
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
                total += st.st_size
            except OSError:
                continue
        if total <= FILE_CACHE_MAX_BYTES:
            return
        files.sort(key=lambda x: x[0])  # oldest first
        for _, sz, p in files:
            try:
                p.unlink(missing_ok=True)
                total -= sz
            except OSError:
                pass
            if total <= int(FILE_CACHE_MAX_BYTES * 0.8):
                break
    except Exception:
        pass


def ensure_remote_file_cached(
    host_id: str,
    *,
    path: str,
    base_dir: str = "",
    hints: list[str] | None = None,
    max_stream_bytes: int = 67108864,
) -> tuple[dict[str, Any], Path, str]:
    """Stat remote file and ensure it is cached on local SSD (prefers direct HTTPS push, falls back to SSH)."""
    stat_key = (host_id, path, base_dir)
    now_m = time.monotonic()
    meta = None
    with _FILE_STAGE_LOCK_GUARD:
        cached_st = _FILE_STAT_CACHE.get(stat_key)
        if cached_st and (now_m - cached_st[0]) < _FILE_STAT_TTL_SEC:
            meta = cached_st[1]
    if meta is None:
        meta = _run_remote_file_op(
            host_id,
            {"op": "stat", "path": path, "base_dir": base_dir, "hints": hints or []},
            timeout=12.0,
        )
        if meta.get("ok"):
            with _FILE_STAGE_LOCK_GUARD:
                _FILE_STAT_CACHE[stat_key] = (now_m, meta)
                if len(_FILE_STAT_CACHE) > 256:
                    _FILE_STAT_CACHE.pop(next(iter(_FILE_STAT_CACHE)))
    if not meta.get("ok"):
        raise FileNotFoundError(meta.get("error") or f"文件不存在: {path}")
    size = int(meta.get("size") or 0)
    if size > max_stream_bytes:
        raise ValueError(f"文件过大（>{max_stream_bytes // (1024 * 1024)} MB），请使用终端下载")

    key_src = f"{host_id}|{meta['real_path']}|{meta.get('mtime', 0)}|{size}"
    cache_key = hashlib.sha256(key_src.encode("utf-8")).hexdigest()
    cfg = get_host_config(host_id)
    if is_local_target(cfg.get("ssh_target")):
        return meta, Path(meta["real_path"]), cache_key
    target_file = file_cache_path(cache_key)

    if target_file.exists() and target_file.stat().st_size == size:
        try:
            os.utime(target_file, None)
        except OSError:
            pass
        return meta, target_file, cache_key

    with _stage_lock_for(cache_key):
        if target_file.exists() and target_file.stat().st_size == size:
            return meta, target_file, cache_key

        cfg = get_host_config(host_id)
        # 1. Fast path: ask remote host to push directly over HTTPS to CC_API_URL/api/rpc/file_stage (bypasses slow SSH jump hosts!)
        push_script = (
            'set -e; '
            'CFG="$HOME/.gemini/config/command-center.env"; '
            'if [ -r "$CFG" ] && command -v curl >/dev/null 2>&1; then '
            '  set -a; . "$CFG"; set +a; '
            '  if [ -n "${CC_API_URL:-}" ] && [ -n "${CC_API_TOKEN:-}" ]; then '
            f'    curl -fsS --connect-timeout 6 --max-time 90 -X POST '
            f'--data-binary @{shlex.quote(meta["real_path"])} '
            f'-H "Authorization: Bearer $CC_API_TOKEN" '
            f'-H "Content-Type: application/octet-stream" '
            f'"${{CC_API_URL%/}}/api/rpc/file_stage?key={cache_key}" >/dev/null && echo "PUSH_OK" && exit 0; '
            '  fi; '
            'fi; '
            'echo "PUSH_SKIP"'
        )
        try:
            p_push = subprocess.run(
                [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), push_script],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=95.0,
            )
            if (
                p_push.returncode == 0
                and "PUSH_OK" in (p_push.stdout or "")
                and target_file.exists()
                and target_file.stat().st_size == size
            ):
                evict_file_cache_if_needed()
                return meta, target_file, cache_key
        except Exception:
            pass

        # 2. Fallback path: stream via compressed SSH directly into local cache file
        tmp_file = target_file.with_suffix(".bin.tmp")
        ssh_args = _ssh_cmd(cfg["ssh_target"], connect_timeout=6)
        ssh_args = [ssh_args[0], "-C", *ssh_args[1:]]
        proc = subprocess.Popen(
            [*ssh_args, f"cat -- {shlex.quote(meta['real_path'])}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdout is not None
            with open(tmp_file, "wb") as fp:
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    fp.write(chunk)
            rc = proc.wait(timeout=180)
            if rc != 0:
                err_txt = (proc.stderr.read().decode("utf-8", "replace") if proc.stderr else "").strip()
                tmp_file.unlink(missing_ok=True)
                raise RuntimeError(_simplify_ssh_error(err_txt, rc))
            os.replace(tmp_file, target_file)
            evict_file_cache_if_needed()
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
            tmp_file.unlink(missing_ok=True)
            raise

    return meta, target_file, cache_key


def get_self_git_status() -> dict[str, Any]:
    repo = BASE_DIR
    if not (repo / ".git").exists():
        return {"ok": True, "is_git": False, "repo_path": str(repo)}

    def _git(*args: str, timeout: float = 8.0) -> tuple[int, str, str]:
        p = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()

    _, branch, _ = _git("rev-parse", "--abbrev-ref", "HEAD")
    _, commit, _ = _git("rev-parse", "--short", "HEAD")
    _, subject, _ = _git("log", "-1", "--pretty=%s")
    _, committed_at, _ = _git("log", "-1", "--pretty=%ci")
    _, remote_url, _ = _git("remote", "get-url", "origin")
    _, porcelain, _ = _git("status", "--porcelain")
    dirty_files = [ln for ln in porcelain.splitlines() if ln.strip()]
    return {
        "ok": True,
        "is_git": True,
        "repo_path": str(repo),
        "branch": branch or "master",
        "commit": commit or "",
        "subject": subject or "",
        "committed_at": committed_at or "",
        "remote_url": remote_url or "",
        "dirty_count": len(dirty_files),
        "dirty_files": dirty_files[:20],
    }


def pull_self_repo(*, actor: str = "web-user") -> dict[str, Any]:
    repo = BASE_DIR
    if not (repo / ".git").exists():
        raise RuntimeError(f"当前目录尚未初始化 Git 仓库: {repo}")
    t0 = time.monotonic()
    st_before = get_self_git_status()
    branch = st_before.get("branch") or "master"
    proc = subprocess.run(
        ["git", "pull", "--ff-only", "origin", branch],
        cwd=str(repo),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30.0,
    )
    dur_ms = round((time.monotonic() - t0) * 1000)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    st_after = get_self_git_status()
    changed = st_before.get("commit") != st_after.get("commit")
    try:
        with closing(db.connect()) as conn:
            db.record_ssh_audit(
                conn,
                host_id=LOCAL_HOST_ID,
                actor=actor,
                action="self_git_pull",
                command=f"git pull --ff-only origin {branch}",
                cwd=str(repo),
                exit_code=int(proc.returncode),
                duration_ms=dur_ms,
                output_preview=(out or err)[:200],
            )
    except Exception:
        pass
    if proc.returncode != 0:
        raise RuntimeError(err or out or f"git pull 失败 (exit {proc.returncode})")
    return {
        "ok": True,
        "changed": changed,
        "before_commit": st_before.get("commit", ""),
        "after_commit": st_after.get("commit", ""),
        "output": out or err or "Already up to date.",
        "duration_ms": dur_ms,
        "git": st_after,
    }


def schedule_self_restart(*, delay_sec: float = 0.8) -> None:
    def _do_restart() -> None:
        time.sleep(delay_sec)
        try:
            subprocess.Popen(
                ["systemctl", "restart", "agy-command-center"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    threading.Thread(target=_do_restart, daemon=True, name="self-restart").start()


REMOTE_TRANSCRIPTS_PY = r'''
import datetime, glob, json, os, re, sqlite3, sys

req = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
task_id = str(req.get("task_id") or "").strip()
workdir = str(req.get("workdir") or "").strip()
codex_sessions = [str(s).split(":")[-1].strip() for s in (req.get("codex_sessions") or []) if str(s).strip()]
exec_mode = str(req.get("exec_mode") or "agy_codex").strip()
created_at_iso = str(req.get("created_at") or "").strip()
limit_turns = max(8, min(120, int(req.get("limit_turns") or 40)))

home = os.path.expanduser("~")
tid_low = task_id.lower()
compact_tid = re.sub(r"[^a-z0-9]", "", tid_low)

def parse_iso_epoch(s):
    if not s:
        return 0.0
    try:
        v = str(s).strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(v).timestamp()
    except Exception:
        return 0.0

task_created_ts = parse_iso_epoch(created_at_iso)

def norm_real(p):
    if not p:
        return ""
    ep = os.path.expanduser(str(p).strip())
    try:
        return os.path.realpath(ep).rstrip("/")
    except Exception:
        return ep.rstrip("/")

real_workdir = norm_real(workdir) if workdir and workdir != "~" else ""
real_home = norm_real(home)
is_specific_workdir = bool(real_workdir and real_workdir != real_home and real_workdir.count("/") >= 2)

def matches_workdir(cand_cwd):
    rc = norm_real(cand_cwd)
    if not rc or not is_specific_workdir:
        return False
    return rc == real_workdir or rc.startswith(real_workdir + "/") or real_workdir.startswith(rc + "/")

def strip_user_tags(txt):
    s = str(txt or "").strip()
    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", s)
    if m:
        return m.group(1).strip()
    return s

def summarize_agy_tool(tc):
    if not isinstance(tc, dict):
        return None
    name = str(tc.get("name") or "tool")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    summary = ""
    if name == "run_command":
        summary = str(args.get("CommandLine") or args.get("toolSummary") or "")
    elif name in ("read_file", "edit_file", "write_file"):
        summary = str(args.get("Path") or "")
    elif name == "schedule":
        summary = str(args.get("Prompt") or "")
    elif name == "manage_task":
        summary = f"{args.get('Action', '')} {args.get('TaskId', '')}".strip()
    else:
        for k in ("path", "Path", "query", "CommandLine", "Prompt", "Role"):
            if args.get(k):
                summary = str(args[k])
                break
        if not summary and args:
            try:
                summary = json.dumps(args, ensure_ascii=False)
            except Exception:
                summary = ""
    summary = re.sub(r"\s+", " ", summary).strip()[:220]
    return {"name": name, "summary": summary}

def is_standby_noise(content_txt, tools_list):
    c = (content_txt or "").strip()
    if not c and not tools_list:
        return True
    if ("cc watch --once" in c or "阻塞监听" in c or "阻塞式监听" in c) and len(c) < 220:
        return True
    if not c and len(tools_list) == 1:
        tn = tools_list[0].get("name", "")
        tsum = tools_list[0].get("summary", "")
        if "cc watch --once" in tsum or (tn in ("manage_task", "schedule") and "watch" in tsum.lower()):
            return True
    return False

# ---------------- 1. Scan AGY Conversations ----------------
agy_convs = []
brain_glob = os.path.join(home, ".gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl")
brain_files = sorted(glob.glob(brain_glob), key=os.path.getmtime, reverse=True)[:25]

def parse_agy_file(tpath, match_kind):
    conv_id = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(tpath))))
    raw_turns = []
    match_indices = []
    latest_model = ""
    try:
        with open(tpath, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            sz = fp.tell()
            if sz > 8 * 1024 * 1024:
                fp.seek(sz - 8 * 1024 * 1024)
                fp.readline()
            else:
                fp.seek(0)
            lines = fp.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return None

    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        tp = obj.get("type")
        if tp not in ("USER_INPUT", "PLANNER_RESPONSE"):
            continue
        line_low = line.lower()
        hit = bool(tid_low and (tid_low in line_low or (len(compact_tid) >= 5 and compact_tid in line_low)))
        if tp == "USER_INPUT":
            txt = strip_user_tags(obj.get("content") or "")
            if not txt:
                continue
            raw_turns.append({
                "step": obj.get("step_index"),
                "role": "user",
                "time": str(obj.get("created_at") or ""),
                "text": txt[:4000],
                "thinking": "",
                "tools": [],
                "_hit": hit,
            })
        elif tp == "PLANNER_RESPONSE":
            mname = str(obj.get("model") or "")
            if mname:
                latest_model = mname
            content = str(obj.get("content") or "").strip()
            thinking = str(obj.get("thinking") or "").strip()
            tcalls_raw = obj.get("tool_calls") if isinstance(obj.get("tool_calls"), list) else []
            tools = [x for x in (summarize_agy_tool(tc) for tc in tcalls_raw[:12]) if x]
            if not hit and is_standby_noise(content, tools):
                continue
            if not content and not thinking and not tools:
                continue
            in_t = int(obj.get("input_tokens") or 0) + int(obj.get("cache_read_tokens") or 0)
            out_t = int(obj.get("output_tokens") or 0)
            raw_turns.append({
                "step": obj.get("step_index"),
                "role": "assistant",
                "time": str(obj.get("created_at") or ""),
                "model": mname,
                "text": content[:5000],
                "thinking": thinking[:1200],
                "tools": tools,
                "tokens": in_t + out_t if (in_t + out_t) > 0 else 0,
                "_hit": hit,
            })

    if not raw_turns:
        return None
    for idx, tr in enumerate(raw_turns):
        if tr.get("_hit"):
            match_indices.append(idx)
        tr.pop("_hit", None)

    total_turns = len(raw_turns)
    if match_indices:
        s_idx = max(0, match_indices[0] - 1)
        e_idx = min(total_turns, match_indices[-1] + 5)
        window = raw_turns[s_idx:e_idx]
    else:
        window = raw_turns

    sliced = window[-limit_turns:]
    return {
        "conversation_id": conv_id,
        "file_path": tpath,
        "updated_at": datetime.datetime.fromtimestamp(os.path.getmtime(tpath), datetime.timezone.utc).isoformat(timespec="seconds"),
        "model": latest_model,
        "match_kind": match_kind,
        "total_turns": total_turns,
        "matched_turns": len(window),
        "turns": sliced,
    }

exact_agy = []
workdir_agy = []
fallback_agy = None

for idx, tpath in enumerate(brain_files):
    try:
        with open(tpath, "rb") as fp:
            sz = fp.tell()
            raw_bytes = fp.read(10 * 1024 * 1024)
        raw_low = raw_bytes.decode("utf-8", "replace").lower()
    except Exception:
        continue
    if tid_low and (tid_low in raw_low or (len(compact_tid) >= 5 and compact_tid in raw_low)):
        parsed = parse_agy_file(tpath, "exact_task")
        if parsed:
            exact_agy.append(parsed)
            if len(exact_agy) >= 2:
                break
    elif is_specific_workdir and os.path.basename(real_workdir).lower() in raw_low and len(workdir_agy) < 1:
        parsed = parse_agy_file(tpath, "workdir_mention")
        if parsed:
            workdir_agy.append(parsed)
    elif idx == 0 and fallback_agy is None:
        fallback_agy = parse_agy_file(tpath, "latest_commander")

if exact_agy:
    agy_convs = exact_agy
elif workdir_agy:
    agy_convs = workdir_agy
elif fallback_agy:
    agy_convs = [fallback_agy]

# ---------------- 2. Scan Codex Sessions ----------------
codex_dir = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
codex_sessions_out = []
codex_installed = os.path.isdir(codex_dir)

thread_meta_by_id = {}
state_db = os.path.join(codex_dir, "state_5.sqlite")
if os.path.isfile(state_db):
    try:
        con = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=0.6)
        con.row_factory = sqlite3.Row
        for r in con.execute("SELECT id, cwd, title, model, updated_at, rollout_path FROM threads ORDER BY updated_at DESC LIMIT 80"):
            thread_meta_by_id[str(r["id"])] = dict(r)
        con.close()
    except Exception:
        pass

def extract_text_parts(content_arr):
    if isinstance(content_arr, str):
        return content_arr.strip()
    if not isinstance(content_arr, list):
        return ""
    parts = []
    for c in content_arr:
        if isinstance(c, dict):
            tx = str(c.get("text") or c.get("output_text") or c.get("input_text") or "").strip()
            if tx:
                parts.append(tx)
        elif isinstance(c, str) and c.strip():
            parts.append(c.strip())
    return "\n".join(parts).strip()

def is_codex_boilerplate_user(txt):
    t = txt.lstrip()
    return (
        t.startswith("<environment_context>")
        or t.startswith("<permissions instructions>")
        or t.startswith("<INSTRUCTIONS>")
        or t.startswith("# AGENTS.md instructions")
    )

def parse_codex_rollout(rf, match_kind, score):
    mt = os.path.getmtime(rf)
    try:
        with open(rf, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            sz = fp.tell()
            if sz > 8 * 1024 * 1024:
                fp.seek(sz - 8 * 1024 * 1024)
                fp.readline()
            else:
                fp.seek(0)
            lines = fp.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return None

    sess_id = ""
    cwd = ""
    model = ""
    has_item_completed = any('"item_completed"' in ln for ln in lines[:120]) or any('"item_completed"' in ln for ln in lines[-120:])
    turns = []
    seen_msg_ids = set()

    def ensure_assistant_turn(ts_str):
        if turns and turns[-1]["role"] == "assistant" and not turns[-1].get("_sealed"):
            return turns[-1]
        t_obj = {
            "role": "assistant",
            "time": ts_str,
            "model": model,
            "text": "",
            "thinking": "",
            "tools": [],
        }
        turns.append(t_obj)
        return t_obj

    for ln in lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        ts_str = str(obj.get("timestamp") or "")
        tp = obj.get("type")
        pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

        if tp == "session_meta":
            sess_id = str(pl.get("session_id") or pl.get("id") or sess_id)
            if pl.get("cwd") and not cwd:
                cwd = str(pl.get("cwd"))
        elif tp == "turn_context":
            if pl.get("cwd"):
                cwd = str(pl.get("cwd"))
            if pl.get("model") and not model:
                model = str(pl.get("model"))
        elif tp == "event_msg":
            pt = pl.get("type")
            if pt == "thread_settings_applied":
                sess_id = str(pl.get("thread_id") or sess_id)
                tset = pl.get("thread_settings") if isinstance(pl.get("thread_settings"), dict) else {}
                if tset.get("model"):
                    model = str(tset.get("model"))
            elif pt == "item_completed":
                it = pl.get("item") if isinstance(pl.get("item"), dict) else {}
                itype = it.get("type")
                iid = str(it.get("id") or "")
                if iid and iid in seen_msg_ids:
                    continue
                if iid:
                    seen_msg_ids.add(iid)
                if itype == "UserMessage":
                    utxt = extract_text_parts(it.get("content"))
                    if utxt and not is_codex_boilerplate_user(utxt):
                        if turns:
                            turns[-1]["_sealed"] = True
                        turns.append({
                            "role": "user",
                            "time": ts_str,
                            "text": utxt[:4000],
                            "thinking": "",
                            "tools": [],
                            "_sealed": True,
                        })
                elif itype == "AgentMessage":
                    atxt = extract_text_parts(it.get("content"))
                    if atxt:
                        cur = ensure_assistant_turn(ts_str)
                        cur["text"] = (cur["text"] + ("\n\n" if cur["text"] else "") + atxt)[:5000]
                        cur["time"] = ts_str or cur["time"]
                        if model:
                            cur["model"] = model
                elif itype == "CommandExecution":
                    cmd_val = it.get("command")
                    if isinstance(cmd_val, list):
                        cmd_str = cmd_val[-1] if len(cmd_val) >= 3 and cmd_val[1] in ("-lc", "-c") else " ".join(str(x) for x in cmd_val)
                    else:
                        cmd_str = str(cmd_val or "")
                    cmd_str = re.sub(r"\s+", " ", cmd_str).strip()[:220]
                    if cmd_str:
                        cur = ensure_assistant_turn(ts_str)
                        if len(cur["tools"]) < 24:
                            cur["tools"].append({"name": "bash", "summary": cmd_str})
                elif itype == "McpToolCall":
                    t_lbl = f"{it.get('server', '')}.{it.get('tool', '')}".strip(".")
                    arg_s = ""
                    if it.get("arguments"):
                        try:
                            arg_s = json.dumps(it["arguments"], ensure_ascii=False)[:180]
                        except Exception:
                            arg_s = str(it["arguments"])[:180]
                    if t_lbl != "codex_app.update_running_summary":
                        cur = ensure_assistant_turn(ts_str)
                        if len(cur["tools"]) < 24:
                            cur["tools"].append({"name": t_lbl or "mcp", "summary": arg_s})
                elif itype == "Reasoning":
                    st_arr = it.get("summary_text")
                    if isinstance(st_arr, list) and st_arr:
                        rtxt = "\n".join(str(x) for x in st_arr if x).strip()
                        if rtxt:
                            cur = ensure_assistant_turn(ts_str)
                            cur["thinking"] = (cur["thinking"] + ("\n" if cur["thinking"] else "") + rtxt)[:1200]
            elif not has_item_completed and pt in ("user_message", "agent_message"):
                mtxt = str(pl.get("message") or "").strip()
                if mtxt:
                    turns.append({
                        "role": "user" if pt == "user_message" else "assistant",
                        "time": ts_str,
                        "model": model if pt == "agent_message" else "",
                        "text": mtxt[:4500],
                        "thinking": "",
                        "tools": [],
                        "_sealed": True,
                    })
        elif tp == "response_item" and not has_item_completed:
            pt = pl.get("type")
            iid = str(pl.get("id") or "")
            if iid and iid in seen_msg_ids:
                continue
            if pt == "message":
                role = pl.get("role")
                if role in ("user", "assistant"):
                    txt = extract_text_parts(pl.get("content"))
                    if not txt or (role == "user" and is_codex_boilerplate_user(txt)):
                        continue
                    if iid:
                        seen_msg_ids.add(iid)
                    if role == "user":
                        if turns:
                            turns[-1]["_sealed"] = True
                        turns.append({"role": "user", "time": ts_str, "text": txt[:4000], "thinking": "", "tools": [], "_sealed": True})
                    else:
                        cur = ensure_assistant_turn(ts_str)
                        cur["text"] = (cur["text"] + ("\n\n" if cur["text"] else "") + txt)[:5000]
            elif pt in ("custom_tool_call", "function_call", "local_shell_call"):
                tname = str(pl.get("name") or pt)
                tsum = str(pl.get("input") or pl.get("arguments") or "")
                tsum = re.sub(r"\s+", " ", tsum).strip()[:200]
                cur = ensure_assistant_turn(ts_str)
                if len(cur["tools"]) < 24:
                    cur["tools"].append({"name": tname, "summary": tsum})

    for t_obj in turns:
        t_obj.pop("_sealed", None)
    turns = [t_obj for t_obj in turns if t_obj.get("text") or t_obj.get("tools") or t_obj.get("thinking")]
    if not turns:
        return None

    if not sess_id:
        m_id = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", os.path.basename(rf))
        sess_id = m_id.group(1) if m_id else os.path.basename(rf)
    tmeta = thread_meta_by_id.get(sess_id) or {}
    if not cwd and tmeta.get("cwd"):
        cwd = str(tmeta["cwd"])
    if not model and tmeta.get("model"):
        model = str(tmeta["model"])
    title = str(tmeta.get("title") or "")
    if not title:
        first_u = next((x["text"] for x in turns if x["role"] == "user" and x.get("text")), "")
        title = re.sub(r"\s+", " ", first_u).strip()[:90]

    return {
        "session_id": sess_id,
        "title": title,
        "cwd": cwd,
        "model": model,
        "file_path": rf,
        "updated_at": datetime.datetime.fromtimestamp(mt, datetime.timezone.utc).isoformat(timespec="seconds"),
        "match_kind": match_kind,
        "score": score,
        "total_turns": len(turns),
        "turns": turns[-limit_turns:],
    }

# ---- Claude Code transcripts (sessions bound to the task, for AGY -> Claude Code tasks) ----
claude_hints = [h for h in (req.get("claude_hints") or []) if isinstance(h, dict)]
claude_dir = os.path.join(home, ".claude", "projects")
claude_sessions_out = []

def summarize_claude_tool(name, inp):
    if not isinstance(inp, dict):
        return ""
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt"):
        val = inp.get(key)
        if val:
            return re.sub(r"\s+", " ", str(val)).strip()[:220]
    try:
        return json.dumps(inp, ensure_ascii=False)[:180]
    except Exception:
        return ""

def parse_claude_transcript(path, match_kind, score, tmux_session):
    try:
        mt = os.path.getmtime(path)
        with open(path, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            sz = fp.tell()
            if sz > 8 * 1024 * 1024:
                fp.seek(sz - 8 * 1024 * 1024)
                fp.readline()
            else:
                fp.seek(0)
            lines = fp.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return None
    turns, sess_id, cwd, model, title = [], "", "", "", ""
    for ln in lines:
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        tp = obj.get("type")
        if tp == "custom-title":
            title = str(obj.get("customTitle") or title)
            continue
        if tp not in ("user", "assistant") or obj.get("isSidechain") or obj.get("isMeta"):
            continue
        sess_id = str(obj.get("sessionId") or obj.get("session_id") or sess_id)
        cwd = str(obj.get("cwd") or cwd)
        ts = str(obj.get("timestamp") or "")
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = msg.get("content")
        if tp == "user":
            if isinstance(content, list):
                text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
            else:
                text = str(content or "")
            text = text.strip()
            # Tool results and slash-command/system echoes are not conversation turns.
            if not text or text.startswith("<") or text.startswith("Caveat:"):
                continue
            turns.append({"role": "user", "time": ts, "text": text[:5000], "tools": []})
            continue
        if msg.get("model"):
            model = str(msg["model"])
        if not turns or turns[-1]["role"] != "assistant":
            turns.append({"role": "assistant", "time": ts, "model": model, "text": "", "thinking": "", "tools": []})
        cur = turns[-1]
        cur["time"] = ts or cur["time"]
        for c in content if isinstance(content, list) else []:
            if not isinstance(c, dict):
                continue
            # Long turns end with the delivery report, so keep the latest text and tool calls.
            if c.get("type") == "text" and c.get("text", "").strip():
                cur["text"] = (cur["text"] + ("\n\n" if cur["text"] else "") + c["text"].strip())[-6000:]
            elif c.get("type") == "thinking" and c.get("thinking", "").strip():
                cur["thinking"] = (cur["thinking"] + ("\n\n" if cur["thinking"] else "") + c["thinking"].strip())[-3000:]
            elif c.get("type") == "tool_use":
                cur["tools"] = (cur["tools"] + [{"name": str(c.get("name") or "tool"),
                                                 "summary": summarize_claude_tool(c.get("name"), c.get("input"))}])[-30:]
    turns = [t for t in turns if t["role"] == "user" or t["text"] or t["tools"] or t["thinking"]]
    if not turns:
        return None
    if not title:
        first_u = next((x["text"] for x in turns if x["role"] == "user"), "")
        title = re.sub(r"\s+", " ", first_u).strip()[:90]
    return {
        "session_id": sess_id or os.path.splitext(os.path.basename(path))[0],
        "tmux_session": tmux_session,
        "title": title,
        "cwd": cwd,
        "model": model,
        "file_path": path,
        "updated_at": datetime.datetime.fromtimestamp(mt, datetime.timezone.utc).isoformat(timespec="seconds"),
        "match_kind": match_kind,
        "score": score,
        "total_turns": len(turns),
        "turns": turns[-limit_turns:],
    }

if exec_mode == "agy_claude" or claude_hints:
    found = {}
    for h in claude_hints:
        p = str(h.get("transcript_path") or "")
        sid = re.sub(r"[^0-9a-fA-F-]", "", str(h.get("claude_session_id") or ""))
        if not os.path.isfile(p) and sid:
            hit = glob.glob(os.path.join(claude_dir, "*", sid + ".jsonl"))
            p = hit[0] if hit else ""
        if p and os.path.isfile(p) and p not in found:
            found[p] = str(h.get("session") or "")
    # Sessions started by claude_spawn.sh carry their tmux name as the Claude session title.
    if codex_sessions and os.path.isdir(claude_dir):
        recent = sorted(glob.glob(os.path.join(claude_dir, "*", "*.jsonl")), key=os.path.getmtime, reverse=True)[:40]
        for p in recent:
            if p in found or (task_created_ts and os.path.getmtime(p) < task_created_ts - 900):
                continue
            try:
                with open(p, "rb") as fp:
                    fp.seek(max(0, fp.seek(0, os.SEEK_END) - 262144))
                    tail = fp.read().decode("utf-8", "replace")
            except Exception:
                continue
            for name in codex_sessions:
                if re.search(r'"customTitle"\s*:\s*"' + re.escape(name) + '"', tail):
                    found[p] = name
                    break
    for p, name in sorted(found.items(), key=lambda kv: os.path.getmtime(kv[0]), reverse=True)[:6]:
        parsed = parse_claude_transcript(p, "exact_task", 100, name)
        if parsed:
            claude_sessions_out.append(parsed)

# Codex history is matched by workdir, which only adds noise when the task's executor is Claude Code.
if codex_installed and exec_mode != "agy_claude":
    rollout_files = sorted(
        glob.glob(os.path.join(codex_dir, "sessions/*/*/*/rollout-*.jsonl")),
        key=os.path.getmtime,
        reverse=True,
    )[:45]
    candidates = []
    for rf in rollout_files:
        try:
            mt = os.path.getmtime(rf)
            with open(rf, "rb") as fp:
                head_chunk = fp.read(262144).decode("utf-8", "replace")
                fp.seek(0, os.SEEK_END)
                sz = fp.tell()
                tail_chunk = ""
                if sz > 262144:
                    fp.seek(max(262144, sz - 524288))
                    tail_chunk = fp.read().decode("utf-8", "replace")
            sample_low = (head_chunk + "\n" + tail_chunk).lower()
        except Exception:
            continue

        # Extract cwd quickly from head_chunk
        m_cwd = re.search(r'"cwd"\s*:\s*"([^"]+)"', head_chunk)
        rf_cwd = m_cwd.group(1) if m_cwd else ""

        hit_task = bool(tid_low and (tid_low in sample_low or (len(compact_tid) >= 5 and compact_tid in sample_low)))
        hit_sess = any(cs.lower() in sample_low for cs in codex_sessions if len(cs) >= 4)
        hit_wd = matches_workdir(rf_cwd)

        if hit_task or hit_sess:
            candidates.append((100, mt, rf, "exact_task"))
        elif hit_wd and task_created_ts > 0 and mt >= (task_created_ts - 900):
            candidates.append((75, mt, rf, "workdir_during_task"))
        elif hit_wd:
            candidates.append((45, mt, rf, "workdir_recent"))

    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for sc, _mt, rf, mk in candidates[:4]:
        parsed = parse_codex_rollout(rf, mk, sc)
        if parsed:
            codex_sessions_out.append(parsed)

print(json.dumps({
    "ok": True,
    "task_id": task_id,
    "exec_mode": exec_mode,
    "agy_conversations": agy_convs,
    "codex_installed": codex_installed,
    "codex_sessions": codex_sessions_out,
    "claude_sessions": claude_sessions_out,
}, ensure_ascii=False))
'''


def fetch_task_agent_transcripts(
    host_id: str,
    *,
    task_id: str,
    workdir: str = "",
    codex_sessions: list[str] | None = None,
    exec_mode: str = "agy_codex",
    created_at: str = "",
    limit_turns: int = 40,
    claude_hints: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch on-demand AGY, Codex and Claude Code transcripts associated with a task from its target host."""
    cfg = get_host_config(host_id)
    req_json = json.dumps(
        {
            "task_id": task_id,
            "workdir": workdir or cfg.get("default_cwd", ""),
            "codex_sessions": codex_sessions or [],
            "exec_mode": exec_mode,
            "created_at": created_at,
            "limit_turns": max(8, min(120, int(limit_turns or 40))),
            "claude_hints": claude_hints or [],
        },
        ensure_ascii=False,
    )
    t0 = time.monotonic()
    proc = subprocess.run(
        [*_ssh_cmd(cfg["ssh_target"], connect_timeout=6), f"python3 - {shlex.quote(req_json)}"],
        input=REMOTE_TRANSCRIPTS_PY,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=18.0,
    )
    dur_ms = round((time.monotonic() - t0) * 1000)
    if proc.returncode != 0:
        raise RuntimeError(_simplify_ssh_error(proc.stderr, proc.returncode))
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    data = json.loads(lines[-1]) if lines else {"ok": False, "error": "未收到远端对话解析结果"}
    data["host_id"] = host_id
    data["duration_ms"] = dur_ms
    data["fetched_at"] = db.now_iso()
    return data


class FleetMonitor:
    """Thread-safe periodic & on-demand SSH fleet monitor."""

    def __init__(self, interval_sec: float = 30.0) -> None:
        self.interval_sec = interval_sec
        self._lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._by_id: dict[str, dict[str, Any]] = {}
        self._updated_at: str = ""

    def probe_all(self) -> dict[str, Any]:
        hosts = load_hosts()
        if not hosts:
            with self._lock:
                self._by_id = {}
                self._updated_at = db.now_iso()
            return self.get_snapshot()

        with self._probe_lock:
            results: dict[str, dict[str, Any]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, max(1, len(hosts)))) as pool:
                fmap = {pool.submit(probe_single_host, h): h["id"] for h in hosts}
                for fut, hid in fmap.items():
                    try:
                        results[hid] = fut.result()
                    except Exception as exc:
                        results[hid] = {
                            "id": hid,
                            "status": "offline",
                            "ok": False,
                            "error": str(exc)[:160],
                            "checked_at": db.now_iso(),
                            "gpus": [],
                            "tmux_sessions": [],
                        }
            with self._lock:
                self._by_id = results
                self._updated_at = db.now_iso()
        return self.get_snapshot()

    def probe_one(self, host_id: str) -> dict[str, Any]:
        cfg = get_host_config(host_id)
        snap = probe_single_host(cfg)
        with self._lock:
            self._by_id[host_id] = snap
            self._updated_at = db.now_iso()
        return snap

    def get_snapshot(self) -> dict[str, Any]:
        hosts = load_hosts()
        with self._lock:
            cached = dict(self._by_id)
            updated_at = self._updated_at

        items: list[dict[str, Any]] = []
        online = 0
        total_gpus = 0
        busy_gpus = 0
        remote_sessions = 0
        for h in hosts:
            snap = cached.get(h["id"])
            if snap is None:
                snap = {
                    **h,
                    "status": "pending" if h.get("enabled", True) else "disabled",
                    "ok": False,
                    "rtt_ms": None,
                    "checked_at": "",
                    "error": "等待首次探测…" if h.get("enabled", True) else "节点已停用",
                    "metrics": None,
                    "gpus": [],
                    "gpu_procs": [],
                    "tmux_sessions": [],
                }
            else:
                snap = {**snap, **{k: h[k] for k in ("name", "ssh_target", "role", "gpu", "enabled", "is_local", "exec_mode", "local_warning", "host_mode", "cluster_env_path", "cluster_nodes", "cluster_ssh_user", "default_cwd", "scan_roots")}}
            snap["ai"] = get_cached_ai_status(h["id"])
            if snap.get("ok"):
                online += 1
            cg = snap.get("cluster_gpu")
            if snap.get("host_mode") == "cluster" and isinstance(cg, dict) and cg.get("total_gpus", 0) > 0:
                total_gpus += int(cg.get("total_gpus") or 0)
                busy_gpus += int(cg.get("busy_gpus") or 0)
            else:
                gpus = snap.get("gpus") or []
                total_gpus += len(gpus)
                busy_gpus += sum(1 for g in gpus if (g.get("util_pct") or 0) >= 10 or (g.get("mem_pct") or 0) >= 15)
            remote_sessions += len(snap.get("tmux_sessions") or [])
            items.append(snap)

        return {
            "updated_at": updated_at,
            "summary": {
                "total_hosts": len(items),
                "online_hosts": online,
                "total_gpus": total_gpus,
                "busy_gpus": busy_gpus,
                "remote_sessions": remote_sessions,
            },
            "hosts": items,
        }

    def get_live_codex_overlay(self) -> list[dict[str, Any]]:
        """Expose remote tmux sessions in live_codex-compatible shape (`<host>:<session>`)."""
        snap = self.get_snapshot()
        overlay: list[dict[str, Any]] = []
        for h in snap["hosts"]:
            if not h.get("ok"):
                continue
            hid = h["id"]
            for s in h.get("tmux_sessions") or []:
                sname = s["session"]
                kind = s.get("kind", "other")
                native_agy = kind == "agy" or sname.startswith(("Aagy_", "Bagy_", "Cagy_", "Acmd_")) or sname == "chief"
                overlay.append({
                    "session": f"{hid}:{sname}",
                    "raw_session": sname,
                    "host": hid,
                    "kind": kind,
                    "native_commander": native_agy,
                    "sid": f"remote@{hid}",
                    "state": s.get("state", "Active"),
                    "state_detail": f"{hid} · {s.get('state', 'Active')}",
                    "is_working": bool(s.get("is_working")),
                    "model": s.get("model") or s.get("cmd") or "-",
                    "context_pct": s.get("context_pct"),
                    "warn_ctx": bool(s.get("context_pct") is not None and s["context_pct"] >= 80),
                    "in_progress": 1 if s.get("is_working") else 0,
                    "queued": 0,
                    "goal": False,
                    "title": f"[{hid}]",
                    "cwd": s.get("cwd", ""),
                    "last_user_ts": 0,
                    "last_user_fmt": "",
                    "last_user_text": "",
                    "pane_tail": s.get("pane_tail", ""),
                    "updated_at": 0,
                    "updated_fmt": "",
                })
        return overlay

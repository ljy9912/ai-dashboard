#!/usr/bin/env python3
"""Idempotent setup script for AGY Command Center on app.openlens.icu (Ubuntu 24.04).

1. Switches ShellCrash proxy to the fastest Japan node + installs 10m keep-JP timer.
2. Creates 2 GiB /swapfile if Swap is 0.
3. Inspects/prepares ~/.ssh/config and ~/.ssh/id_ed25519.pub for Fleet-Root, A100x4, A100-40G.
4. Initializes SQLite DB + Auth Token + systemd service (127.0.0.1:7425, --base-path /cc).
5. Safely injects /cc/ reverse-proxy block into /etc/nginx/sites-available/openlens.icu
   without touching existing `/` or `/api/` (litellm) routes, validates with `nginx -t`, and reloads.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
NGINX_SITE = Path("/etc/nginx/sites-available/openlens.icu")
SYSTEMD_DIR = Path("/etc/systemd/system")


def run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, text=True, capture_output=True, check=check)


def step_proxy() -> None:
    print("=== [1/5] Switching ShellCrash proxy to Japan node ===")
    subprocess.run([sys.executable, str(APP_ROOT / "deploy" / "ensure_jp_proxy.py"), "--force"], check=False)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}))
        info = json.loads(opener.open("https://ipinfo.io/json", timeout=6).read().decode("utf-8", "replace"))
        print(f"Proxy egress: ip={info.get('ip')} country={info.get('country')} city={info.get('city')}")
    except Exception as exc:
        print(f"Egress check warning: {exc}")


def step_swap() -> None:
    print("=== [2/5] Checking Swap ===")
    meminfo = Path("/proc/meminfo").read_text()
    m = re.search(r"^SwapTotal:\s+(\d+)", meminfo, re.M)
    swap_kb = int(m.group(1)) if m else 0
    if swap_kb > 0:
        print(f"Swap already active ({swap_kb // 1024} MiB)")
        return
    swapfile = Path("/swapfile")
    if not swapfile.exists():
        run(["fallocate", "-l", "2G", "/swapfile"])
        os.chmod("/swapfile", 0o600)
        run(["mkswap", "/swapfile"])
    run(["swapon", "/swapfile"])
    fstab = Path("/etc/fstab").read_text()
    if "/swapfile" not in fstab:
        Path("/etc/fstab").write_text(fstab.rstrip("\n") + "\n/swapfile none swap sw 0 0\n")
    print("Enabled 2 GiB /swapfile")


def parse_existing_ssh_hosts(cfg_text: str) -> dict[str, dict[str, str]]:
    """Map HostName -> existing Host block metadata so we reuse working keys/jumps if present."""
    by_ip: dict[str, dict[str, str]] = {}
    cur_host = ""
    cur: dict[str, str] = {}
    for raw_line in cfg_text.replace("\r\n", "\n").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        k, v = parts[0].lower(), parts[1].strip()
        if k == "host":
            if cur_host and "hostname" in cur:
                by_ip[cur["hostname"]] = {"alias": cur_host, **cur}
            cur_host = v.split()[0]
            cur = {}
        else:
            cur[k] = v
    if cur_host and "hostname" in cur:
        by_ip[cur["hostname"]] = {"alias": cur_host, **cur}
    return by_ip


def tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def step_ssh_prepare() -> None:
    print("=== [3/5] Preparing SSH key & ~/.ssh/config ===")
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    pub_files = sorted(ssh_dir.glob("id_*.pub"))
    if not pub_files:
        key_path = ssh_dir / "id_ed25519"
        run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key_path)])
        pub_files = [Path(str(key_path) + ".pub")]
    pub_key = pub_files[0].read_text().strip()

    cfg_path = ssh_dir / "config"
    raw_cfg = cfg_path.read_text(errors="replace") if cfg_path.exists() else ""
    clean_cfg = raw_cfg.replace("\r\n", "\n")
    if cfg_path.exists() and not (ssh_dir / "config.bak.cc").exists():
        shutil.copy2(cfg_path, ssh_dir / "config.bak.cc")

    by_ip = parse_existing_ssh_hosts(clean_cfg)
    print("Existing matched IPs in server ~/.ssh/config:", json.dumps({
        ip: by_ip[ip]["alias"] for ip in ("101.47.22.140", "166.111.74.73", "166.111.74.189", "166.111.72.159") if ip in by_ip
    }, ensure_ascii=False))

    direct_189 = tcp_reachable("166.111.74.189", 22)
    direct_159 = tcp_reachable("166.111.72.159", 22)
    print(f"Direct TCP :22 reachability from app.openlens.icu -> 166.111.74.189={direct_189}, 166.111.72.159={direct_159}")

    existing_aliases = set(re.findall(r"(?im)^\s*Host\s+(\S+)", clean_cfg))
    additions: list[str] = []

    if "cyx825" not in existing_aliases and (not direct_189 or not direct_159):
        additions.append(
            "Host cyx825\n"
            "  HostName 166.111.74.73\n"
            "  User admin\n"
            "  Port 22222\n"
        )

    def build_block(alias: str, ip: str, default_user: str, need_jump: bool) -> str:
        ex = by_ip.get(ip, {})
        user = ex.get("user") or default_user
        port = ex.get("port") or "22"
        ident = ex.get("identityfile")
        jump = ex.get("proxyjump") or ("cyx825" if need_jump else "")
        lines = [f"Host {alias}", f"  HostName {ip}", f"  User {user}", f"  Port {port}"]
        if jump:
            lines.append(f"  ProxyJump {jump}")
        if ident:
            lines.append(f"  IdentityFile {ident}")
        return "\n".join(lines) + "\n"

    if "Fleet-Root" not in existing_aliases:
        additions.append(build_block("Fleet-Root", "101.47.22.140", "chengyuxiao", True))
    if "A100x4" not in existing_aliases:
        additions.append(build_block("A100x4", "166.111.74.189", "cyx", True))
    if "A100-40G" not in existing_aliases:
        additions.append(build_block("A100-40G", "166.111.72.159", "cyx", True))

    if additions:
        new_cfg = clean_cfg.rstrip("\n") + "\n\n# --- AGY Command Center Managed Hosts ---\n" + "\n".join(additions)
        cfg_path.write_text(new_cfg, encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        print(f"Added {len(additions)} SSH Host block(s) to ~/.ssh/config")
    elif raw_cfg != clean_cfg:
        cfg_path.write_text(clean_cfg, encoding="utf-8")
        os.chmod(cfg_path, 0o600)

    print(f"SERVER_PUBKEY: {pub_key}")


def step_service() -> str:
    print("=== [4/5] Installing systemd services & initializing DB ===")
    data_dir = APP_ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "port").write_text("7425\n", encoding="utf-8")

    # Initialize DB (seed demo only if completely empty)
    run([sys.executable, str(APP_ROOT / "scripts" / "db.py"), "--demo"])

    # Ensure auth token exists
    token_file = data_dir / "auth_token"
    if not token_file.exists() or not token_file.read_text().strip():
        import secrets
        tok = secrets.token_urlsafe(16)
        token_file.write_text(tok + "\n", encoding="utf-8")
        os.chmod(token_file, 0o600)
    token = token_file.read_text().strip()

    # Install CLI symlink to /usr/local/bin/cc
    cc_bin = APP_ROOT / "bin" / "cc"
    os.chmod(cc_bin, 0o755)
    os.chmod(APP_ROOT / "scripts" / "cc.py", 0o755)
    os.chmod(APP_ROOT / "scripts" / "server.py", 0o755)
    usr_cc = Path("/usr/local/bin/cc")
    if usr_cc.is_symlink() or not usr_cc.exists():
        usr_cc.unlink(missing_ok=True)
        usr_cc.symlink_to(cc_bin)

    unit_text = f"""[Unit]
Description=AGY Multi-Namespace Command Center & SSH Fleet Gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory={APP_ROOT}
Environment="HOME=/root"
Environment="PATH=/root/.local/bin:/usr/local/bin:/usr/bin:/bin"
Environment="CC_PROXY_URL=http://127.0.0.1:7890"
Environment="HTTP_PROXY=http://127.0.0.1:7890"
Environment="HTTPS_PROXY=http://127.0.0.1:7890"
Environment="NO_PROXY=127.0.0.1,localhost"
Environment="CC_REQUIRE_AUTH=1"
KillMode=process
ExecStartPre=-/usr/bin/python3 {APP_ROOT}/deploy/ensure_jp_proxy.py
ExecStart=/usr/bin/python3 {APP_ROOT}/scripts/server.py --host 127.0.0.1 --port 7425 --base-path /cc --require-auth
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""
    (SYSTEMD_DIR / "agy-command-center.service").write_text(unit_text, encoding="utf-8")

    jp_svc = f"""[Unit]
Description=Keep ShellCrash proxy pinned to Japan node for AGY/Codex

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 {APP_ROOT}/deploy/ensure_jp_proxy.py
"""
    jp_timer = """[Unit]
Description=Periodic check keeping ShellCrash proxy on Japan node

[Timer]
OnBootSec=2min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
"""
    (SYSTEMD_DIR / "agy-jp-proxy.service").write_text(jp_svc, encoding="utf-8")
    (SYSTEMD_DIR / "agy-jp-proxy.timer").write_text(jp_timer, encoding="utf-8")

    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "agy-command-center.service"])
    run(["systemctl", "enable", "--now", "agy-jp-proxy.timer"])
    print("agy-command-center.service active on 127.0.0.1:7425")
    return token


NGINX_CC_BLOCK = """
    # --- AGY Command Center (/cc/) ---
    location = /cc {
        return 301 https://$host/cc/;
    }

    location /cc/ {
        proxy_pass http://127.0.0.1:7425/;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
    }
    # --- END AGY Command Center ---
"""


def step_nginx() -> None:
    print("=== [5/5] Updating Nginx /cc/ reverse proxy ===")
    if not NGINX_SITE.exists():
        raise RuntimeError(f"Nginx config not found: {NGINX_SITE}")
    orig = NGINX_SITE.read_text(encoding="utf-8")
    bak = NGINX_SITE.with_suffix(".icu.bak.cc")
    if not bak.exists():
        bak.write_text(orig, encoding="utf-8")

    cleaned = re.sub(
        r"\n?\s*# --- AGY Command Center \(/cc/\) ---[\s\S]*?# --- END AGY Command Center ---\n?",
        "\n",
        orig,
    )

    # Insert inside the HTTPS 443 server block right before `location / {`
    idx_443 = cleaned.find("listen 443")
    if idx_443 < 0:
        raise RuntimeError("Could not locate `listen 443` block in openlens.icu nginx config")
    m_root_loc = re.search(r"\n(\s*location\s+/\s*\{)", cleaned[idx_443:])
    if not m_root_loc:
        raise RuntimeError("Could not locate `location / {` inside 443 block")
    insert_pos = idx_443 + m_root_loc.start()
    updated = cleaned[:insert_pos] + "\n" + NGINX_CC_BLOCK.strip("\n") + "\n" + cleaned[insert_pos:]

    NGINX_SITE.write_text(updated, encoding="utf-8")
    test = subprocess.run(["nginx", "-t"], text=True, capture_output=True)
    if test.returncode != 0:
        NGINX_SITE.write_text(orig, encoding="utf-8")
        raise RuntimeError(f"nginx -t failed, rolled back! stderr: {test.stderr}")
    run(["systemctl", "reload", "nginx"])
    print("Nginx reloaded cleanly with /cc/ route!")


def main() -> int:
    step_proxy()
    step_swap()
    step_ssh_prepare()
    token = step_service()
    step_nginx()
    print(f"SETUP_COMPLETE token={token}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

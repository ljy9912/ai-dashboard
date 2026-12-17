#!/usr/bin/env python3
"""Zero-dependency RFC 6455 WebSocket + POSIX PTY interactive SSH terminal server.

Streams raw PTY bytes as WebSocket binary frames (0x2) so split multi-byte UTF-8
sequences (Chinese text, tmux/Codex/AGY TUI box-drawing characters) never fail
browser frame decoding; xterm.js decodes Uint8Array chunks statefully.
"""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import pty
import select
import shlex
import signal
import socket
import struct
import subprocess
import termios
import time
from contextlib import closing
from typing import Any

import db
import ssh_fleet

WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    r = max(5, min(int(rows or 30), 300))
    c = max(20, min(int(cols or 100), 500))
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
    except OSError:
        pass


def _encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    n = len(payload)
    b0 = 0x80 | (opcode & 0x0F)
    if n < 126:
        header = struct.pack("!BB", b0, n)
    elif n < 65536:
        header = struct.pack("!BBH", b0, 126, n)
    else:
        header = struct.pack("!BBQ", b0, 127, n)
    return header + payload


def _try_decode_ws_frame(buf: bytearray) -> tuple[int, bytes] | None:
    """Parse one complete WebSocket frame from `buf` in-place, or return None if incomplete."""
    blen = len(buf)
    if blen < 2:
        return None
    b0, b1 = buf[0], buf[1]
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    plen = b1 & 0x7F
    idx = 2
    if plen == 126:
        if blen < 4:
            return None
        plen = struct.unpack("!H", buf[2:4])[0]
        idx = 4
    elif plen == 127:
        if blen < 10:
            return None
        plen = struct.unpack("!Q", buf[2:10])[0]
        idx = 10
    if plen > 4 * 1024 * 1024:
        raise ValueError("WebSocket frame too large")
    mask_len = 4 if masked else 0
    total = idx + mask_len + plen
    if blen < total:
        return None
    if masked:
        mask = buf[idx : idx + 4]
        raw = bytearray(buf[idx + 4 : total])
        for i in range(plen):
            raw[i] ^= mask[i & 3]
        payload = bytes(raw)
    else:
        payload = bytes(buf[idx:total])
    del buf[:total]
    return opcode, payload


def _sendall(sock: socket.socket, data: bytes) -> None:
    sock.sendall(data)


def build_remote_shell_command(*, tmux_session: str = "", cwd: str = "", init_cmd: str = "") -> str:
    """Construct the remote interactive command executed inside the SSH PTY."""
    path_setup = 'export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:/usr/local/bin:$PATH"; export TERM=xterm-256color'
    cd_part = ""
    c = (cwd or "").strip()
    if c and c != "~":
        if c.startswith("~/"):
            cd_part = f'cd "$HOME"/{shlex.quote(c[2:])} 2>/dev/null || true; '
        else:
            cd_part = f"cd {shlex.quote(c)} 2>/dev/null || true; "

    if tmux_session:
        if not ssh_fleet.TMUX_SESSION_RE.fullmatch(tmux_session):
            raise ValueError(f"非法 tmux 会话名: {tmux_session}")
        q_sess = shlex.quote(tmux_session)
        if init_cmd.strip():
            return f"{path_setup}; {cd_part}tmux has-session -t ={q_sess} 2>/dev/null && exec tmux attach-session -t {q_sess} || exec tmux new-session -s {q_sess} {init_cmd}"
        return f"{path_setup}; {cd_part}exec tmux new-session -A -s {q_sess}"

    if init_cmd.strip():
        return f"{path_setup}; {cd_part}{init_cmd}"
    if cd_part:
        return f'{path_setup}; {cd_part}exec "${{SHELL:-/bin/bash}}" -l'
    return ""


def handle_websocket_pty(
    handler: Any,
    *,
    host_id: str,
    cols: int = 110,
    rows: int = 32,
    tmux_session: str = "",
    cwd: str = "",
    init_cmd: str = "",
    actor: str = "web-pty",
    shutdown_event: Any = None,
) -> None:
    """Upgrade HTTP connection to RFC 6455 WebSocket and bridge to an SSH PTY."""
    ws_key = (handler.headers.get("Sec-WebSocket-Key") or "").strip()
    if not ws_key:
        handler._send_error(400, "Missing Sec-WebSocket-Key")
        return

    try:
        cfg = ssh_fleet.get_host_config(host_id)
        remote_cmd = build_remote_shell_command(tmux_session=tmux_session, cwd=cwd, init_cmd=init_cmd)
    except (KeyError, ValueError) as exc:
        handler._send_error(400, str(exc))
        return

    accept_val = base64.b64encode(hashlib.sha1((ws_key + WS_MAGIC).encode("ascii")).digest()).decode("ascii")
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept_val)
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    handler.wfile.flush()

    sock: socket.socket = handler.connection
    sock.settimeout(None)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass

    master_fd, slave_fd = pty.openpty()
    _set_winsize(slave_fd, rows, cols)

    is_local = ssh_fleet.is_local_target(cfg["ssh_target"])
    if is_local:
        if remote_cmd:
            spawn_args = ["/bin/bash", "-lc", remote_cmd]
        else:
            spawn_args = ["/bin/bash", "-l"]
    else:
        spawn_args = [
            ssh_fleet.SSH_BIN,
            "-tt",
            "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=8",
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=300",
            "-o", f"ControlPath={ssh_fleet._control_dir() / '%C'}",
            "-o", "ServerAliveInterval=20",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
            cfg["ssh_target"],
        ]
        if remote_cmd:
            spawn_args.append(remote_cmd)

    env = {
        **os.environ,
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    if is_local:
        proxy_url = (os.environ.get("HTTP_PROXY") or os.environ.get("CC_PROXY_URL") or "").strip()
        if proxy_url:
            env.setdefault("HTTP_PROXY", proxy_url)
            env.setdefault("HTTPS_PROXY", os.environ.get("HTTPS_PROXY") or proxy_url)
            env.setdefault("NO_PROXY", os.environ.get("NO_PROXY") or "127.0.0.1,localhost")

    t0 = time.monotonic()
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            spawn_args,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=os.path.expanduser(cwd or cfg.get("default_cwd") or "~") if is_local and os.path.isdir(os.path.expanduser(cwd or cfg.get("default_cwd") or "~")) else None,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    except Exception as exc:
        os.close(slave_fd)
        os.close(master_fd)
        try:
            _sendall(sock, _encode_ws_frame(OP_BINARY, f"\r\n[PTY 启动失败: {exc}]\r\n".encode("utf-8")))
            _sendall(sock, _encode_ws_frame(OP_CLOSE, b""))
        except OSError:
            pass
        handler.close_connection = True
        return

    os.close(slave_fd)
    os.set_blocking(master_fd, False)

    desc = f"pty ssh {cfg['ssh_target']}" + (f" (tmux:{tmux_session})" if tmux_session else "")
    with closing(db.connect()) as conn:
        db.record_ssh_audit(
            conn,
            host_id=host_id,
            actor=actor,
            action="pty_open",
            command=desc,
            cwd=cwd or cfg.get("default_cwd", "~"),
            exit_code=0,
            duration_ms=0,
            output_preview=f"{cols}x{rows}",
        )

    ws_buf = bytearray()
    last_ping = time.monotonic()

    try:
        while True:
            if shutdown_event is not None and shutdown_event.is_set():
                break
            if proc.poll() is not None:
                # Drain any remaining PTY output before closing
                try:
                    while True:
                        tail = os.read(master_fd, 16384)
                        if not tail:
                            break
                        _sendall(sock, _encode_ws_frame(OP_BINARY, tail))
                except OSError:
                    pass
                exit_msg = f"\r\n\x1b[90m[远端会话已结束，退出码 {proc.returncode}]\x1b[0m\r\n".encode("utf-8")
                try:
                    _sendall(sock, _encode_ws_frame(OP_BINARY, exit_msg))
                except OSError:
                    pass
                break

            rlist, _, _ = select.select([sock, master_fd], [], [], 10.0)

            now = time.monotonic()
            if now - last_ping >= 20.0:
                last_ping = now
                _sendall(sock, _encode_ws_frame(OP_PING, b"ka"))

            if master_fd in rlist:
                try:
                    chunk = os.read(master_fd, 16384)
                    if not chunk:
                        break
                    _sendall(sock, _encode_ws_frame(OP_BINARY, chunk))
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        pass
                    else:
                        break

            if sock in rlist:
                raw_net = sock.recv(16384)
                if not raw_net:
                    break
                ws_buf.extend(raw_net)
                while True:
                    frame = _try_decode_ws_frame(ws_buf)
                    if frame is None:
                        break
                    opcode, payload = frame
                    if opcode == OP_CLOSE:
                        return
                    if opcode == OP_PING:
                        _sendall(sock, _encode_ws_frame(OP_PONG, payload[:125]))
                        continue
                    if opcode == OP_PONG:
                        continue
                    if opcode == OP_TEXT and payload.startswith(b"\x00"):
                        try:
                            ctrl = json.loads(payload[1:].decode("utf-8", "replace"))
                            if ctrl.get("type") == "resize":
                                _set_winsize(master_fd, int(ctrl.get("rows", 30)), int(ctrl.get("cols", 100)))
                                try:
                                    os.killpg(proc.pid, signal.SIGWINCH)
                                except OSError:
                                    pass
                            elif ctrl.get("type") == "ping":
                                _sendall(sock, _encode_ws_frame(OP_TEXT, b'\x00{"type":"pong"}'))
                        except Exception:
                            pass
                        continue
                    if opcode in (OP_TEXT, OP_BINARY) and payload:
                        view = memoryview(payload)
                        written = 0
                        while written < len(view):
                            try:
                                n = os.write(master_fd, view[written:])
                                written += n
                            except BlockingIOError:
                                select.select([], [master_fd], [], 0.2)
    except (OSError, ValueError):
        pass
    finally:
        try:
            _sendall(sock, _encode_ws_frame(OP_CLOSE, b""))
        except OSError:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGHUP)
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        dur_ms = round((time.monotonic() - t0) * 1000)
        try:
            with closing(db.connect()) as conn:
                db.record_ssh_audit(
                    conn,
                    host_id=host_id,
                    actor=actor,
                    action="pty_close",
                    command=desc,
                    cwd=cwd or cfg.get("default_cwd", "~"),
                    exit_code=int(proc.returncode if proc and proc.returncode is not None else 0),
                    duration_ms=dur_ms,
                    output_preview="closed",
                )
        except Exception:
            pass
        handler.close_connection = True

#!/usr/bin/env python3
"""Pure Python stdlib HTTP server for the multi-namespace AGY Command Center."""

from __future__ import annotations

import argparse
import faulthandler
import hashlib
import hmac
import http.cookies
import io
import json
import mimetypes
import os
import queue
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = SCRIPT_DIR.parent
WEB_INDEX = BASE_DIR / "web" / "index.html"
WEB_ASSETS = BASE_DIR / "web" / "assets"
WEB_VENDOR = BASE_DIR / "web" / "vendor"

STATIC_MIME_OVERRIDES = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
}

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import cc as cc_cli  # noqa: E402
import commanders  # noqa: E402
import direct_claude  # noqa: E402
import db  # noqa: E402
import knowledge  # noqa: E402
import live_codex  # noqa: E402
import memos  # noqa: E402
import net_monitor  # noqa: E402
import sessions  # noqa: E402
import workspace  # noqa: E402
import ssh_fleet  # noqa: E402
import ws_pty  # noqa: E402

_CC_RPC_LOCK = threading.Lock()


class AuthManager:
    """Optional Bearer + signed HttpOnly cookie authentication with brute-force protection."""

    COOKIE_NAME = "cc_session"
    SESSION_TTL_SEC = 30 * 86400

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.token: str = ""
        self.base_path: str = ""
        self._signing_key: bytes = secrets.token_bytes(32)
        self._failures: dict[str, list[float]] = {}

    def configure(self, *, base_path: str = "", require_auth: bool = False) -> None:
        bp = (base_path or "").strip()
        if bp and not bp.startswith("/"):
            bp = "/" + bp
        self.base_path = bp.rstrip("/") if bp != "/" else ""

        tok = os.environ.get("CC_AUTH_TOKEN", "").strip()
        token_file = BASE_DIR / "data" / "auth_token"
        if not tok and token_file.exists():
            try:
                tok = token_file.read_text(encoding="utf-8").strip()
            except OSError:
                tok = ""
        if not tok and require_auth:
            tok = secrets.token_urlsafe(18)
            token_file.parent.mkdir(parents=True, exist_ok=True)
            token_file.write_text(tok + "\n", encoding="utf-8")
            try:
                token_file.chmod(0o600)
            except OSError:
                pass
        self.token = tok
        if self.token:
            # Deterministic signing key derived from token so restarts keep browser sessions valid.
            self._signing_key = hashlib.sha256(("agy-cc-session-v1:" + self.token).encode("utf-8")).digest()

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def make_cookie_value(self) -> str:
        exp = int(time.time()) + self.SESSION_TTL_SEC
        msg = f"{exp}".encode("ascii")
        sig = hmac.new(self._signing_key, msg, hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def verify_cookie_value(self, val: str) -> bool:
        if not self.enabled or not val or "." not in val:
            return False
        exp_str, sig = val.split(".", 1)
        if not exp_str.isdigit():
            return False
        if int(exp_str) < int(time.time()):
            return False
        expected = hmac.new(self._signing_key, exp_str.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def verify_token(self, candidate: str) -> bool:
        if not self.enabled:
            return True
        if not candidate:
            return False
        return hmac.compare_digest(candidate.strip(), self.token)

    def check_rate_limit(self, client_ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._failures.get(client_ip, []) if now - t < 300.0]
            self._failures[client_ip] = arr
            return len(arr) < 8

    def record_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._failures.get(client_ip, []) if now - t < 300.0]
            arr.append(now)
            self._failures[client_ip] = arr

    def clear_failures(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)


AUTH = AuthManager()


class LiveCodexCache:
    """Serve the last complete snapshot while a single collector refreshes it."""

    def __init__(self):
        self._snapshot = ([], "")
        self._lock = threading.Lock()
        self._collecting = threading.Lock()
        self._collected_at = 0.0

    def refresh(self):
        requested = time.monotonic()
        if not self._collecting.acquire(timeout=4):
            return None
        try:
            if self._collected_at >= requested:
                return self._snapshot[0]
            items = live_codex.collect_snapshot()
            with self._lock:
                self._snapshot = (items, db.now_iso())
                self._collected_at = time.monotonic()
            return items
        finally:
            self._collecting.release()

    def get(self, force=False):
        if force:
            try:
                self.refresh()
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                print(f"Live Codex refresh failed: {exc}", file=sys.stderr, flush=True)
        with self._lock:
            return self._snapshot


LIVE_CACHE = LiveCodexCache()
NET_MONITOR = net_monitor.NetworkMonitor(interval_sec=45.0)
FLEET_MONITOR = ssh_fleet.FleetMonitor(interval_sec=30.0)
SHUTDOWN_EVENT = threading.Event()
# Set in main(): when serving only on loopback without a login token, also pin the Host header.
LOOPBACK_ONLY = False


def _merged_live_codex(force: bool = False) -> tuple[list[dict[str, Any]], str]:
    local_items, cached_at = LIVE_CACHE.get(force=force)
    remote_items = FLEET_MONITOR.get_live_codex_overlay()
    return [*local_items, *remote_items], cached_at


LONG_TURN_SEC = 1800  # 30 minutes; push a cc_long_turn event to the task's commander when exceeded


@dataclass
class BridgeSession:
    binding: tuple[str, str]
    tail: list[str]
    active_turn: str | None = None
    idle_samples: int = 0
    turn_start: float | None = None   # monotonic time when the current turn first went inProgress
    check_in_sent: bool = False       # True once we've pushed the cc_long_turn event for this turn


class CodexEventBridge(threading.Thread):
    def __init__(self):
        super().__init__(name="CodexEventBridge", daemon=True)
        self.prev_state = {}
        self.prev_claude: dict[str, list[str]] = {}
        # session → (turn_started_at_ms, check_in_sent)
        self._claude_check_in: dict[str, tuple[int, bool]] = {}

    @staticmethod
    def _session_missing(name):
        check = subprocess.run([live_codex.TMUX_BIN, "has-session", "-t", "=" + name], capture_output=True,
                               text=True, timeout=1, env={**os.environ, "LC_ALL": "C"})
        missing = ("can't find session", "no server running", "No such file or directory")
        return check.returncode == 1 and any(reason in check.stderr for reason in missing)

    @staticmethod
    def _publish(name, binding, kind, tail, turn_id=None):
        with closing(db.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if db.resolve_session_owner(conn, name) == binding:
                live_codex.push_pane_event(conn, name, binding, kind, "codex_bridge", tail, turn_id=turn_id)
            conn.commit()

    def poll(self, items):
        with closing(db.connect()) as conn:
            bindings = db.session_bindings(conn)
        live = {item["session"]: item for item in items if item["kind"] == "codex"}
        # A live non-Codex terminal with valid pane metadata is also evidence that Codex left.
        other = {item["session"] for item in items if item["kind"] != "codex" and item.get("model") not in ("-", "", None)}
        for name in live.keys() | self.prev_state.keys():
            binding = bindings.get(name)
            previous = self.prev_state.get(name)
            if not binding or (previous and previous.binding != binding):
                self.prev_state.pop(name, None)
                previous = None
            if not binding:
                continue
            if name not in live:
                if not previous:
                    continue
                previous.idle_samples = 0
                # A failed board read also yields an empty list. Confirm actual disappearance.
                if name not in other:
                    check = subprocess.run([live_codex.TMUX_BIN, "has-session", "-t", "=" + name], capture_output=True,
                                           text=True, timeout=1, env={**os.environ, "LC_ALL": "C"})
                    missing = ("can't find session", "no server running", "No such file or directory")
                    if check.returncode != 1 or not any(reason in check.stderr for reason in missing):
                        continue
                self._publish(name, binding, "codex_gone", previous.tail)
                del self.prev_state[name]
                continue
            item = live[name]
            try:
                tail = live_codex.capture_tail("=" + name + ":")
            except (OSError, subprocess.SubprocessError):
                if previous:
                    previous.idle_samples = 0
                continue
            if previous is None:
                previous = self.prev_state[name] = BridgeSession(binding, tail)
            previous.tail = tail
            turn = live_codex.latest_turn(item.get("sid"))
            if turn and turn["status"] == "inProgress":
                if turn["turn_id"] != previous.active_turn:
                    # New turn just started — reset the long-turn clock.
                    previous.active_turn = turn["turn_id"]
                    previous.turn_start = time.monotonic()
                    previous.check_in_sent = False
            if (not turn or not previous.active_turn or turn["turn_id"] != previous.active_turn
                    or turn["status"] != "completed" or turn["completed_at"] is None or turn["busy"]
                    or item["state"] != "Idle" or item.get("in_progress") or live_codex.pane_busy(tail)
                    or not live_codex.rollout_caught_up(item.get("rollout_path"), turn["rollout_end_byte_offset"])):
                # Still running — check whether we should prod the commander.
                if (previous.active_turn and previous.turn_start is not None
                        and not previous.check_in_sent
                        and time.monotonic() - previous.turn_start >= LONG_TURN_SEC):
                    elapsed_min = int((time.monotonic() - previous.turn_start) / 60)
                    with closing(db.connect()) as _conn:
                        db.push_agent_event(
                            _conn,
                            target_owner=binding[0],
                            task_id=binding[1],
                            kind="cc_long_turn",
                            source="codex_bridge",
                            session_name=name,
                            summary=f"CC 单次推进已超过 {elapsed_min} 分钟，请检查进度并向任务卡汇报",
                            payload={
                                "session": name,
                                "turn_id": previous.active_turn,
                                "elapsed_min": elapsed_min,
                                "pane_tail": tail[-10:],
                            },
                            fingerprint=previous.active_turn,
                            dedupe_sec=LONG_TURN_SEC,
                        )
                        _conn.commit()
                    previous.check_in_sent = True
                previous.idle_samples = 0
                continue
            previous.idle_samples += 1
            if previous.idle_samples >= 2:
                self._publish(name, binding, "codex_done", tail, previous.active_turn)
                previous.active_turn = None
                previous.turn_start = None
                previous.check_in_sent = False
                previous.idle_samples = 0

        # Claude Code reports finished turns through its Stop hook (claude_hook_notify.py);
        # the bridge only reports a bound Claude session that went away.
        claude_live = {item["session"]: item for item in items if item["kind"] == "claude"}
        for name, item in claude_live.items():
            self.prev_claude[name] = [part for part in str(item.get("pane_tail") or "").split(" | ") if part]
            # Long-turn check for Claude Code sessions (mirrors the Codex path above).
            if item.get("is_working") and item.get("turn_started_at_ms"):
                ts_ms = int(item["turn_started_at_ms"])
                prev_ts, prev_sent = self._claude_check_in.get(name, (0, False))
                if prev_ts != ts_ms:
                    # New turn — reset.
                    self._claude_check_in[name] = (ts_ms, False)
                    prev_sent = False
                if not prev_sent:
                    elapsed_ms = time.time() * 1000 - ts_ms
                    if elapsed_ms >= LONG_TURN_SEC * 1000:
                        elapsed_min = int(elapsed_ms / 60000)
                        binding = bindings.get(name)
                        if binding:
                            tail = self.prev_claude.get(name, [])
                            with closing(db.connect()) as _conn:
                                db.push_agent_event(
                                    _conn,
                                    target_owner=binding[0],
                                    task_id=binding[1],
                                    kind="cc_long_turn",
                                    source="codex_bridge",
                                    session_name=name,
                                    summary=f"CC 单次推进已超过 {elapsed_min} 分钟，请检查进度并向任务卡汇报",
                                    payload={
                                        "session": name,
                                        "turn_started_at_ms": ts_ms,
                                        "elapsed_min": elapsed_min,
                                        "pane_tail": tail[-10:],
                                    },
                                    fingerprint=f"claude-{name}-{ts_ms}",
                                    dedupe_sec=LONG_TURN_SEC,
                                )
                                _conn.commit()
                        self._claude_check_in[name] = (ts_ms, True)
            else:
                # Session idle or no timestamp — clear state so next working turn starts fresh.
                self._claude_check_in.pop(name, None)
        for name in list(self.prev_claude.keys() - claude_live.keys()):
            try:
                if name not in other and not self._session_missing(name):
                    continue  # Possibly a failed board read; look again next round.
            except (OSError, subprocess.SubprocessError):
                continue
            tail = self.prev_claude.pop(name)
            self._claude_check_in.pop(name, None)
            sessions.forget_claude_state(name)
            binding = bindings.get(name)
            if binding:
                self._publish(name, binding, "claude_gone", tail)

    def run(self):
        tick = 0
        while not SHUTDOWN_EVENT.is_set():
            try:
                items = LIVE_CACHE.refresh()
                if items is not None:
                    self.poll(items)
            except Exception as exc:
                print(f"CodexEventBridge: {exc}", file=sys.stderr, flush=True)
            if tick % 3 == 0:
                try:
                    commanders.tend()
                except Exception as exc:
                    print(f"commanders.tend: {exc}", file=sys.stderr, flush=True)
            try:
                if direct_claude.tend():
                    SSE_BROKER.publish("refresh", {"reason": "claude_direct"})
            except Exception as exc:
                print(f"direct_claude.tend: {exc}", file=sys.stderr, flush=True)
            tick += 1
            SHUTDOWN_EVENT.wait(10)


def _dispatch_task(task_id: str, *, reason: str, background: bool = False) -> dict[str, Any] | None:
    """Wake whoever works on a task: its own local commander, or the commander of a remote host."""
    with closing(db.connect()) as conn:
        task = db.get_task(conn, task_id)
        direct = direct_claude.handles(conn, task)
        local = commanders.handles(conn, task)
        target_host = "" if local else db.resolve_task_target_host(conn, task)
    def after(res: dict[str, Any]) -> None:
        SSE_BROKER.publish("refresh", {"reason": "commander", "task_id": task_id})
    if direct:
        # 独立 Claude Code: no AGY commander; the task's own Claude Code session gets the message.
        if background:
            direct_claude.ensure_async(task_id, reason=reason, on_done=after)
            return None
        res = direct_claude.ensure(task_id, reason=reason)
        after(res)
        return res
    if local:
        if background:
            commanders.ensure_async(task_id, reason=reason, on_done=after)
            return None
        res = commanders.ensure(task_id, reason=reason)
        after(res)
        return res
    if not target_host:
        return None
    def probe(hid: str, r: dict[str, Any]) -> None:
        if r.get("started") or r.get("healed") or not r.get("ok"):
            FLEET_MONITOR.probe_one(hid)
            SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
    if background:
        ssh_fleet.trigger_host_commander_async(target_host, reason=reason, force=True, on_done=probe)
        return None
    res = ssh_fleet.ensure_host_commander_running(target_host, reason=reason, actor="auto-dispatch", force=True)
    threading.Thread(target=probe, args=(target_host, res), daemon=True).start()
    return res


class SSEBroker:
    """Thread-safe Server-Sent Events pub/sub broker for real-time dashboard notifications."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[queue.Queue[tuple[str, dict[str, Any]] | None]] = set()
        self._published_reply_ids: set[int] = set()

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]] | None]:
        q: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue(maxsize=64)
        with self._lock:
            self._clients.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]] | None]) -> None:
        with self._lock:
            self._clients.discard(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        if event_type == "reply":
            ev_id = data.get("event_id")
            if isinstance(ev_id, int):
                with self._lock:
                    if ev_id in self._published_reply_ids:
                        return
                    self._published_reply_ids.add(ev_id)
                    if len(self._published_reply_ids) > 512:
                        self._published_reply_ids = set(sorted(self._published_reply_ids)[-256:])
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait((event_type, data))
            except queue.Full:
                pass

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass


SSE_BROKER = SSEBroker()


def _publish_reply_sse(task: dict[str, Any], event: dict[str, Any]) -> None:
    SSE_BROKER.publish(
        "reply",
        {
            "task_id": task["id"],
            "task_title": task.get("title", ""),
            "namespace": task.get("namespace", "general"),
            "event_id": event["id"],
            "actor": event.get("actor", ""),
            "title": event.get("title", ""),
            "preview": db._text_preview(event.get("body", ""), limit=120),
            "created_at": event.get("created_at", ""),
        },
    )


def _db_file_stamp(path):
    def stamp(file):
        try:
            st = file.stat()
            return st.st_mtime_ns, st.st_size
        except FileNotFoundError:
            return None
    return stamp(path), stamp(Path(str(path) + "-wal"))


def _db_watcher_loop() -> None:
    """Read SQLite watermarks only when the database or its WAL changes."""
    path = db.get_db_path()
    last_files = None
    last_reply_id = 0
    last_sig = ""
    try:
        baseline = _db_file_stamp(path)
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS mid FROM task_events WHERE kind = 'reply'"
            ).fetchone()
            last_reply_id = int(row["mid"]) if row else 0
            wrow = conn.execute(
                """
                SELECT
                    (SELECT COALESCE(MAX(id), 0) FROM task_events) AS max_ev,
                    (SELECT COALESCE(MAX(id), 0) FROM inbox) AS max_inb,
                    (SELECT COALESCE(SUM(user_seen_reply_id), 0) FROM tasks) AS sum_seen,
                    (SELECT COALESCE(MAX(updated_at), '') FROM tasks) AS max_upd,
                    (SELECT COUNT(*) || ':' || COALESCE(MAX(updated_at), '') FROM resources) AS res_sig
                """
            ).fetchone()
            if wrow:
                last_files = baseline
                last_sig = f"{wrow['max_ev']}:{wrow['max_inb']}:{wrow['sum_seen']}:{wrow['max_upd']}:{wrow['res_sig']}"
        finally:
            conn.close()
    except Exception:
        pass

    while not SHUTDOWN_EVENT.wait(0.8):
        try:
            files = _db_file_stamp(path)
            if files == last_files:
                continue
            conn = db.connect()
            try:
                new_replies = conn.execute(
                    """
                    SELECT e.id, e.task_id, e.actor, e.title, e.body, e.created_at,
                           t.title AS task_title, t.namespace AS task_namespace
                    FROM task_events e
                    JOIN tasks t ON t.id = e.task_id
                    WHERE e.kind = 'reply' AND e.id > ?
                    ORDER BY e.id ASC
                    """,
                    (last_reply_id,),
                ).fetchall()
                for r in new_replies:
                    eid = int(r["id"])
                    if eid > last_reply_id:
                        last_reply_id = eid
                    SSE_BROKER.publish(
                        "reply",
                        {
                            "task_id": r["task_id"],
                            "task_title": r["task_title"] or "",
                            "namespace": r["task_namespace"] or "general",
                            "event_id": eid,
                            "actor": r["actor"] or "",
                            "title": r["title"] or "",
                            "preview": db._text_preview(r["body"] or "", limit=120),
                            "created_at": r["created_at"] or "",
                        },
                    )
                wrow = conn.execute(
                    """
                    SELECT
                        (SELECT COALESCE(MAX(id), 0) FROM task_events) AS max_ev,
                        (SELECT COALESCE(MAX(id), 0) FROM inbox) AS max_inb,
                        (SELECT COALESCE(SUM(user_seen_reply_id), 0) FROM tasks) AS sum_seen,
                        (SELECT COALESCE(MAX(updated_at), '') FROM tasks) AS max_upd,
                        (SELECT COUNT(*) || ':' || COALESCE(MAX(updated_at), '') FROM resources) AS res_sig
                    """
                ).fetchone()
                sig = (
                    f"{wrow['max_ev']}:{wrow['max_inb']}:{wrow['sum_seen']}:{wrow['max_upd']}:{wrow['res_sig']}"
                    if wrow
                    else ""
                )
                if sig and sig != last_sig:
                    last_sig = sig
                    if not new_replies:
                        SSE_BROKER.publish("refresh", {"reason": "db_change"})
                # A concurrent commit after this pre-read stamp will trigger the next poll.
                last_files = files
            finally:
                conn.close()
        except Exception:
            pass


def _network_monitor_loop() -> None:
    """Periodically probe proxy, Antigravity, and Codex availability in background."""
    # First probe immediately on startup without blocking HTTP listen
    try:
        NET_MONITOR.run_probe()
        SSE_BROKER.publish("network", NET_MONITOR.get_summary())
    except Exception:
        pass
    while not SHUTDOWN_EVENT.wait(NET_MONITOR.interval_sec):
        try:
            NET_MONITOR.run_probe()
            SSE_BROKER.publish("network", NET_MONITOR.get_summary())
        except Exception:
            pass


def _auto_heal_pending_commanders(snap: dict[str, Any], heal_cooldown_ts: dict[str, float]) -> bool:
    """If a host has pending unread inbox/bus/dispatch work and its logged-in commander is stopped or stuck, auto-heal it."""
    try:
        with closing(db.connect()) as conn:
            pending_hosts = db.hosts_with_pending_work(conn)
    except Exception:
        return False
    if not pending_hosts:
        return False
    now = time.monotonic()
    healed_any = False
    for h in snap.get("hosts") or []:
        hid = h.get("id") or ""
        if hid not in pending_hosts or not h.get("ok") or h.get("is_local") or db.is_local_host_id(hid):
            continue  # Local task commanders are tended by commanders.tend().
        dg = h.get("diag") or {}
        if not (dg.get("launcher_exists") and dg.get("agy_installed") and dg.get("agy_logged_in")):
            continue
        cstate = dg.get("commander_state") or ""
        if cstate not in ("stopped", "stuck_login_stale", "stuck_trust", "shell_exited"):
            continue
        if now - heal_cooldown_ts.get(hid, 0.0) < 45.0:
            continue
        heal_cooldown_ts[hid] = now
        try:
            res = ssh_fleet.ensure_host_commander_running(
                hid, reason=f"watchdog:{cstate}", actor="watchdog", force=True
            )
            if res.get("started") or res.get("healed"):
                FLEET_MONITOR.probe_one(hid)
                healed_any = True
        except Exception:
            pass
    return healed_any


def _fleet_monitor_loop() -> None:
    """Periodically probe configured SSH remote hosts & AI usage in background."""
    tick = 0
    heal_cooldown_ts: dict[str, float] = {}
    try:
        snap = FLEET_MONITOR.probe_all()
        _auto_heal_pending_commanders(snap, heal_cooldown_ts)
        with closing(db.connect()) as conn:
            existing_hosts = {p["host"] for p in db.list_projects(conn)}
        for h in snap.get("hosts") or []:
            if not h.get("ok"):
                continue
            if h["id"] not in existing_hosts:
                try:
                    ssh_fleet.scan_host_projects(h["id"])
                except Exception:
                    pass
            try:
                ssh_fleet.collect_host_ai_status(h["id"], force_models=True)
            except Exception:
                pass
        SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
        SSE_BROKER.publish("refresh", {"reason": "projects_ai_init"})
    except Exception:
        pass
    while not SHUTDOWN_EVENT.wait(FLEET_MONITOR.interval_sec):
        tick += 1
        try:
            snap = FLEET_MONITOR.probe_all()
            _auto_heal_pending_commanders(snap, heal_cooldown_ts)
            if tick % 2 == 0:
                for h in snap.get("hosts") or []:
                    if h.get("ok"):
                        try:
                            ssh_fleet.collect_host_ai_status(h["id"], force_models=False)
                        except Exception:
                            pass
            SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
        except Exception:
            pass


def _compute_counts(tasks: list[dict[str, Any]], unread_count: int) -> dict[str, int]:
    counts = {
        "pending_approval": 0,
        "blocked": 0,
        "in_progress": 0,
        "done": 0,
        "archived": 0,
        "total": len(tasks),
        "unread_inbox": unread_count,
        "new_replies": 0,
        "awaiting_reply": 0,
    }
    for t in tasks:
        st = t.get("status", "")
        if st in counts:
            counts[st] += 1
        if t.get("unread_reply_count", 0) > 0:
            counts["new_replies"] += 1
        if t.get("qa_state") == "awaiting_reply":
            counts["awaiting_reply"] += 1
    return counts


class CommandCenterHandler(BaseHTTPRequestHandler):
    timeout = 10  # bound idle keep-alives, incomplete requests and blocked socket writes
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Quiet normal 200 polling logs unless verbose env is set
        if os.environ.get("COMMAND_CENTER_VERBOSE"):
            super().log_message(format, *args)

    def _send_bytes(
        self,
        body: bytes,
        status: int = 200,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(
        self,
        data: Any,
        status: int = 200,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(raw, status=status, content_type="application/json; charset=utf-8", extra_headers=extra_headers)

    def _send_error(self, status: int, message: str, *, auth_required: bool = False) -> None:
        payload: dict[str, Any] = {"ok": False, "error": message}
        if auth_required:
            payload["auth_required"] = True
        self._send_json(payload, status=status)

    def _client_ip(self) -> str:
        xff = (self.headers.get("X-Real-IP") or self.headers.get("X-Forwarded-For") or "").strip()
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def _is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
        return proto == "https"

    def _resolve_route(self) -> tuple[str, dict[str, list[str]], bool]:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        bp = AUTH.base_path
        if bp:
            if path == bp:
                target = bp + "/" + (f"?{parsed.query}" if parsed.query else "")
                self.send_response(HTTPStatus.MOVED_PERMANENTLY)
                self.send_header("Location", target)
                self.end_headers()
                return "", qs, True
            if path.startswith(bp + "/"):
                path = path[len(bp):] or "/"
        return path, qs, False

    def _is_authenticated(self) -> bool:
        if not AUTH.enabled:
            return True
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            if AUTH.verify_token(auth_hdr[7:].strip()):
                return True
        raw_cookie = self.headers.get("Cookie") or ""
        if raw_cookie:
            try:
                jar = http.cookies.SimpleCookie()
                jar.load(raw_cookie)
                morsel = jar.get(AUTH.COOKIE_NAME)
                if morsel and AUTH.verify_cookie_value(morsel.value):
                    return True
            except http.cookies.CookieError:
                pass
        return False

    def _same_origin(self) -> bool:
        """Reject cross-site requests and DNS rebinding.

        Browsers attach Origin to cross-site fetches and to every WebSocket handshake, so a page
        on another site could otherwise drive the API or open the shell WebSocket on this machine.
        """
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if LOOPBACK_ONLY:
            hostname = host_hdr.split("]")[0] + "]" if host_hdr.startswith("[") else host_hdr.rsplit(":", 1)[0]
            if hostname not in ("127.0.0.1", "localhost", "[::1]"):
                return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            return urllib.parse.urlsplit(origin).netloc == host_hdr
        return True

    def _require_auth(self, path: str) -> bool:
        if not self._same_origin():
            self._send_error(HTTPStatus.FORBIDDEN, "拒绝跨站请求")
            return False
        if not AUTH.enabled:
            return True
        if path in ("/", "/index.html", "/api/auth/status", "/api/auth/login", "/api/auth/logout"):
            return True
        if path.startswith(("/assets/", "/vendor/")):
            return True
        if (
            path == "/api/health"
            and self.client_address
            and self.client_address[0] in ("127.0.0.1", "::1")
            and not self.headers.get("X-Forwarded-For")
            and not self.headers.get("X-Real-IP")
        ):
            return True
        if self._is_authenticated():
            return True
        self._send_error(HTTPStatus.UNAUTHORIZED, "需要验证访问口令", auth_required=True)
        return False

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        if not raw.strip():
            return {}
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("JSON body must be an object")
        return obj

    def _send_static_file(self, root_dir: Path, raw_name: str) -> None:
        name = urllib.parse.unquote(raw_name).strip()
        if (
            not name
            or "/" in name
            or "\\" in name
            or ".." in name
            or "\x00" in name
            or name.startswith(".")
        ):
            self._send_error(HTTPStatus.BAD_REQUEST, "Invalid static file path")
            return
        try:
            root_resolved = root_dir.resolve()
            target = (root_resolved / name).resolve()
            if target.parent != root_resolved or not target.is_file():
                self._send_error(HTTPStatus.NOT_FOUND, f"Static file not found: {name}")
                return
            ext = target.suffix.lower()
            ctype = STATIC_MIME_OVERRIDES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self._send_bytes(target.read_bytes(), status=200, content_type=ctype)
        except Exception as exc:
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def _handle_sse(self) -> None:
        self.connection.settimeout(None)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = SSE_BROKER.subscribe()
        try:
            self.wfile.write(f": connected {db.now_iso()}\n\n".encode("utf-8"))
            self.wfile.flush()
            while not SHUTDOWN_EVENT.is_set():
                try:
                    item = q.get(timeout=10.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                ev_type, payload = item
                msg = f"event: {ev_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                self.wfile.write(msg.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            SSE_BROKER.unsubscribe(q)
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        path, qs, redirected = self._resolve_route()
        if redirected:
            return
        if not self._require_auth(path):
            return

        try:
            if path in ("/", "/index.html"):
                if not WEB_INDEX.exists():
                    self._send_error(HTTPStatus.NOT_FOUND, "web/index.html missing")
                    return
                self._send_bytes(
                    WEB_INDEX.read_bytes(),
                    status=200,
                    content_type="text/html; charset=utf-8",
                )
                return

            if path.startswith("/assets/"):
                self._send_static_file(WEB_ASSETS, path[len("/assets/") :])
                return

            if path.startswith("/vendor/"):
                self._send_static_file(WEB_VENDOR, path[len("/vendor/") :])
                return

            if path == "/api/auth/status":
                self._send_json(
                    {
                        "ok": True,
                        "auth_required": AUTH.enabled,
                        "authenticated": self._is_authenticated(),
                    }
                )
                return

            if path == "/api/health":
                self._send_json(
                    {
                        "ok": True,
                        "db": str(db.get_db_path()),
                        "time": db.now_iso(),
                    }
                )
                return

            if path == "/api/bus":
                with closing(db.connect()) as conn:
                    try:
                        items = db.list_agent_events(conn, target_owner=qs.get("owner", [None])[0],
                                                     status=qs.get("status", ["all"])[0],
                                                     limit=int(qs.get("limit", ["30"])[0]))
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                self._send_json({"ok": True, "items": items})
                return

            if path == "/api/network":
                self._send_json({"ok": True, **NET_MONITOR.get_snapshot()})
                return

            if path == "/api/workspace":
                ns = (qs.get("ns", [""])[0] or "").strip()
                self._send_json({"ok": True, **workspace.status(ns)})
                return

            if path == "/api/workspace/settings":
                ns = (qs.get("ns", [""])[0] or "").strip()
                self._send_json({"ok": True, **workspace.settings(ns)})
                return

            if path == "/api/workspace/scan":
                # Documents under a directory the owner is about to make a project.
                target = Path(os.path.expanduser((qs.get("path", [""])[0] or "").strip() or "~"))
                if not target.is_dir():
                    self._send_error(HTTPStatus.NOT_FOUND, f"目录不存在: {target}")
                    return
                self._send_json({"ok": True, "path": str(target.resolve()),
                                 "candidates": workspace.tex_roots(target.resolve())})
                return

            if path == "/api/workspace/pdf":
                try:
                    doc_index = int(qs.get("doc", ["0"])[0] or "0")
                except ValueError:
                    doc_index = 0
                pdf = workspace.pdf_path((qs.get("ns", [""])[0] or "").strip(), doc_index)
                if not pdf:
                    self._send_error(HTTPStatus.NOT_FOUND, "该项目还没有编译出的 PDF")
                    return
                data = pdf.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + urllib.parse.quote(pdf.name))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/sessions":
                items, cached_at = LIVE_CACHE.get(force=qs.get("refresh", ["0"])[0] == "1")
                with closing(db.connect()) as conn:
                    bindings = db.session_bindings(conn)
                    titles = {t["id"]: t["title"] for t in db.list_tasks(conn)}
                listed = sessions.describe(items or [], bindings, titles)
                claude_names = {x["session"] for x in listed if x["kind"] == "claude"}
                self._send_json({
                    "ok": True,
                    "sessions": listed,
                    "cached_at": cached_at,
                    "recent_claude": sessions.recent_claude_conversations(running_names=claude_names),
                    "home": str(Path.home()),
                })
                return

            if path == "/api/events":
                self._handle_sse()
                return

            if path == "/api/ws/terminal":
                host_id = (qs.get("host", [ssh_fleet.LOCAL_HOST_ID])[0] or ssh_fleet.LOCAL_HOST_ID).strip()
                tmux_sess = (qs.get("tmux", [""])[0] or "").strip()
                cwd = (qs.get("cwd", [""])[0] or "").strip()
                init_cmd = (qs.get("cmd", [""])[0] or "").strip()
                # “打开已有会话”只附着、不新建：会话已被关掉时拒绝连接，避免原地建出空 shell
                if (qs.get("attach", [""])[0] or "").strip() == "1" and tmux_sess and db.is_local_host_id(host_id):
                    if subprocess.run([live_codex.TMUX_BIN, "has-session", "-t", "=" + tmux_sess],
                                      capture_output=True, timeout=3).returncode != 0:
                        self._send_error(HTTPStatus.NOT_FOUND, f"会话 {tmux_sess} 已不存在")
                        return
                try:
                    cols = int(qs.get("cols", ["110"])[0] or "110")
                except ValueError:
                    cols = 110
                try:
                    rows = int(qs.get("rows", ["32"])[0] or "32")
                except ValueError:
                    rows = 32
                ws_pty.handle_websocket_pty(
                    self,
                    host_id=host_id,
                    cols=cols,
                    rows=rows,
                    tmux_session=tmux_sess,
                    cwd=cwd,
                    init_cmd=init_cmd,
                    actor="web-pty",
                    shutdown_event=SHUTDOWN_EVENT,
                )
                return

            if path == "/api/tasks":
                ns = (qs.get("namespace", ["all"])[0] or "all").strip()
                st = (qs.get("status", ["all"])[0] or "all").strip()
                dom = (qs.get("domain", ["all"])[0] or "all").strip()
                owner = (qs.get("owner", ["all"])[0] or "all").strip()
                conn = db.connect()
                try:
                    tasks = db.list_tasks(conn, namespace=ns, status=st, domain=dom, owner_id=owner)
                finally:
                    conn.close()
                self._send_json({"ok": True, "tasks": tasks})
                return

            if path == "/api/digest":
                ns = (qs.get("namespace", ["all"])[0] or "all").strip()
                try:
                    hours = int(qs.get("hours", ["24"])[0] or "24")
                except ValueError:
                    hours = 24
                try:
                    limit_events = int(qs.get("limit", ["30"])[0] or "30")
                except ValueError:
                    limit_events = 30
                conn = db.connect()
                try:
                    digest = db.get_digest(conn, namespace=ns, hours=hours, limit_events=limit_events)
                finally:
                    conn.close()
                live_items, cached_at = _merged_live_codex(force=False)
                self._send_json(
                    {
                        "ok": True,
                        **digest,
                        "live_codex": live_items,
                        "live_codex_cached_at": cached_at,
                        "network": NET_MONITOR.get_summary(),
                        "fleet": FLEET_MONITOR.get_snapshot(),
                    }
                )
                return

            if path == "/api/timeline":
                ns = (qs.get("namespace", qs.get("ns", ["all"]))[0] or "all").strip()
                raw_hours = (qs.get("hours", [""])[0] or "").strip()
                try:
                    hours_val = int(raw_hours) if raw_hours else None
                except ValueError:
                    hours_val = None
                try:
                    lim = int(qs.get("limit", ["30"])[0] or "30")
                except ValueError:
                    lim = 30
                try:
                    off = int(qs.get("offset", ["0"])[0] or "0")
                except ValueError:
                    off = 0
                conn = db.connect()
                try:
                    page = db.list_timeline(conn, namespace=ns, hours=hours_val, limit=lim, offset=off)
                finally:
                    conn.close()
                self._send_json({"ok": True, **page})
                return

            if path == "/api/namespaces":
                conn = db.connect()
                try:
                    nss = db.list_namespaces(conn)
                finally:
                    conn.close()
                self._send_json({"ok": True, "namespaces": nss})
                return

            if path == "/api/overview":
                ns = (qs.get("namespace", ["all"])[0] or "all").strip()
                force = qs.get("refresh_live", ["0"])[0] == "1"
                conn = db.connect()
                try:
                    namespaces = db.list_namespaces(conn)
                    tasks = db.list_tasks(conn, namespace=ns)
                    commanders = db.list_commanders(conn, namespace=ns)
                    unread = db.list_inbox(conn, namespace=ns, unread_only=True)
                    memo_list = memos.list_memos(conn)
                    resources = db.list_resources(conn)
                    projects = db.list_projects(conn)
                finally:
                    conn.close()

                live_items, cached_at = _merged_live_codex(force=force)
                self._send_json(
                    {
                        "ok": True,
                        "server_time": db.now_iso(),
                        "auth_required": AUTH.enabled,
                        "namespace": ns,
                        "namespaces": namespaces,
                        "counts": _compute_counts(tasks, len(unread)),
                        "tasks": tasks,
                        "commanders": commanders,
                        "memos": memo_list,
                        "workspaces": workspace.kinds([str(n["id"]) for n in namespaces]),
                        "resources": resources,
                        "projects": projects,
                        "unread_inbox": unread,
                        "live_codex": live_items,
                        "live_codex_cached_at": cached_at,
                        "network": NET_MONITOR.get_summary(),
                        "fleet": FLEET_MONITOR.get_snapshot(),
                    }
                )
                return

            if path == "/api/self/git":
                self._send_json(ssh_fleet.get_self_git_status())
                return

            if path == "/api/projects":
                host_f = (qs.get("host", ["all"])[0] or "all").strip()
                with closing(db.connect()) as conn:
                    items = db.list_projects(conn, host=host_f)
                self._send_json({"ok": True, "projects": items})
                return

            if path == "/api/hosts":
                self._send_json({"ok": True, **FLEET_MONITOR.get_snapshot()})
                return

            if path == "/api/hosts/audit":
                host_filter = (qs.get("host", ["all"])[0] or "all").strip()
                try:
                    lim = int(qs.get("limit", ["40"])[0] or "40")
                except ValueError:
                    lim = 40
                with closing(db.connect()) as conn:
                    items = db.list_ssh_audit(conn, host_id=host_filter, limit=lim)
                self._send_json({"ok": True, "items": items})
                return

            if path.startswith("/api/hosts/"):
                hparts = [urllib.parse.unquote(p) for p in path[len("/api/hosts/") :].strip("/").split("/") if p]
                if len(hparts) == 2 and hparts[1] == "projects":
                    with closing(db.connect()) as conn:
                        items = db.list_projects(conn, host=hparts[0])
                    self._send_json({"ok": True, "host_id": hparts[0], "projects": items})
                    return
                if len(hparts) == 2 and hparts[1] == "ai":
                    force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                    try:
                        ai_data = (
                            ssh_fleet.collect_host_ai_status(hparts[0], force_models=force_refresh)
                            if force_refresh or ssh_fleet.get_cached_ai_status(hparts[0]) is None
                            else ssh_fleet.get_cached_ai_status(hparts[0])
                        )
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    self._send_json({"ok": True, **(ai_data or {})})
                    return
                if len(hparts) == 3 and hparts[1] == "files" and hparts[2] == "list":
                    fpath = (qs.get("path", [""])[0] or "").strip()
                    show_hidden = qs.get("show_hidden", ["0"])[0] in ("1", "true", "yes")
                    try:
                        res = ssh_fleet.list_remote_dir(hparts[0], path=fpath, show_hidden=show_hidden)
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    self._send_json(res, status=200 if res.get("ok") else 404)
                    return
                if len(hparts) == 3 and hparts[1] == "files" and hparts[2] == "view":
                    fpath = (qs.get("path", [""])[0] or "").strip()
                    base_dir = (qs.get("base_dir", [""])[0] or "").strip()
                    show_hidden = qs.get("show_hidden", ["0"])[0] in ("1", "true", "yes")
                    raw_hints = qs.get("hints", [""])[0] or ""
                    hints = [x.strip() for x in raw_hints.split("|") if x.strip()][:12]
                    if not fpath:
                        self._send_error(HTTPStatus.BAD_REQUEST, "path is required")
                        return
                    try:
                        res = ssh_fleet.view_remote_file(
                            hparts[0],
                            path=fpath,
                            base_dir=base_dir,
                            hints=hints,
                            show_hidden=show_hidden,
                        )
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    self._send_json(res, status=200 if res.get("ok") else 404)
                    return
                if len(hparts) == 3 and hparts[1] == "files" and hparts[2] == "raw":
                    self._serve_remote_file_raw(hparts[0], qs, head_only=False)
                    return
                if len(hparts) == 3 and hparts[1] == "tmux":
                    try:
                        lines_n = int(qs.get("lines", ["120"])[0] or "120")
                    except ValueError:
                        lines_n = 120
                    try:
                        cap = ssh_fleet.capture_remote_tmux(hparts[0], hparts[2], lines=lines_n)
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    self._send_json({"ok": True, **cap})
                    return

            if path == "/api/resources":
                host = (qs.get("host", ["all"])[0] or "all").strip()
                owner = (qs.get("owner", ["all"])[0] or "all").strip()
                conn = db.connect()
                try:
                    items = db.list_resources(conn, host=host, owner_id=owner)
                finally:
                    conn.close()
                self._send_json({"ok": True, "resources": items})
                return

            if path == "/api/dossiers":
                conn = db.connect()
                try:
                    items = knowledge.list_dossiers(conn)
                finally:
                    conn.close()
                self._send_json({"ok": True, "dossiers": items})
                return

            if path == "/api/memos":
                conn = db.connect()
                try:
                    memo_list = memos.list_memos(conn)
                finally:
                    conn.close()
                self._send_json({"ok": True, "memos": memo_list})
                return

            if path.startswith("/api/memos/"):
                raw_owner = urllib.parse.unquote(path[len("/api/memos/") :])
                if raw_owner.endswith("/") and "/" not in raw_owner[:-1]:
                    raw_owner = raw_owner[:-1]
                conn = db.connect()
                try:
                    memo = memos.read_memo(raw_owner, conn=conn)
                except ValueError as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                finally:
                    conn.close()
                self._send_json({"ok": True, **memo})
                return

            if path.startswith("/api/tasks/"):
                parts = [urllib.parse.unquote(p) for p in path[len("/api/tasks/") :].strip("/").split("/") if p]
                if len(parts) == 2 and parts[1] == "dossier":
                    task_id = parts[0]
                    conn = db.connect()
                    try:
                        dossier = knowledge.read_dossier(task_id, conn=conn)
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    finally:
                        conn.close()
                    self._send_json({"ok": True, **dossier})
                    return
                if len(parts) == 2 and parts[1] == "transcripts":
                    task_id = parts[0]
                    try:
                        limit_turns = int(qs.get("limit", ["40"])[0] or "40")
                    except ValueError:
                        limit_turns = 40
                    conn = db.connect()
                    try:
                        task = db.get_task(conn, task_id)
                        if not task:
                            self._send_error(HTTPStatus.NOT_FOUND, f"Task not found: {task_id}")
                            return
                        host_id = (task.get("host") or "").strip()
                        if not host_id and task.get("owner_id"):
                            crow = conn.execute(
                                "SELECT host FROM commanders WHERE id = ?", (task["owner_id"],)
                            ).fetchone()
                            if crow and crow["host"]:
                                host_id = str(crow["host"]).strip()
                    finally:
                        conn.close()
                    if not host_id:
                        # Fallback to the first configured host (normally this machine)
                        hosts_cfg = ssh_fleet.load_hosts()
                        host_id = hosts_cfg[0]["id"] if hosts_cfg else ""
                    if not host_id:
                        self._send_json({
                            "ok": True,
                            "task_id": task_id,
                            "host_id": "",
                            "exec_mode": task.get("exec_mode") or "agy_codex",
                            "agy_conversations": [],
                            "codex_installed": False,
                            "codex_sessions": [],
                            "claude_sessions": [],
                            "note": "该任务未关联目标运算服务器，无远端会话日志。",
                        })
                        return
                    # Where Claude Code wrote this task's conversations: completion events record the
                    # transcript path; hook state files record the Claude session id of bound sessions.
                    claude_hints = []
                    with closing(db.connect()) as hconn:
                        for row in hconn.execute(
                            "SELECT session_name, payload_json FROM agent_events "
                            "WHERE task_id = ? AND kind = 'claude_done' ORDER BY id DESC LIMIT 30", (task_id,)
                        ):
                            try:
                                payload = json.loads(row["payload_json"] or "{}")
                            except ValueError:
                                payload = {}
                            claude_hints.append({"session": row["session_name"],
                                                 "transcript_path": payload.get("transcript_path") or "",
                                                 "claude_session_id": payload.get("claude_session_id") or ""})
                    for name in task.get("codex_sessions") or []:
                        try:
                            hook_state = json.loads((live_codex.CLAUDE_STATE_DIR / f"{name}.json").read_text())
                        except (OSError, ValueError):
                            continue
                        claude_hints.append({"session": name, "transcript_path": "",
                                             "claude_session_id": hook_state.get("claude_session_id") or ""})
                    try:
                        res = ssh_fleet.fetch_task_agent_transcripts(
                            host_id,
                            task_id=task_id,
                            workdir=task.get("workdir") or "",
                            codex_sessions=task.get("codex_sessions") or [],
                            exec_mode=task.get("exec_mode") or "agy_codex",
                            created_at=task.get("created_at") or "",
                            limit_turns=limit_turns,
                            claude_hints=claude_hints,
                        )
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    self._send_json(res)
                    return
                if len(parts) != 1:
                    self._send_error(HTTPStatus.NOT_FOUND, "Not found")
                    return
                task_id = parts[0]
                conn = db.connect()
                try:
                    task = db.get_task(conn, task_id)
                    if not task:
                        self._send_error(HTTPStatus.NOT_FOUND, f"Task not found: {task_id}")
                        return
                    events = db.get_task_events(conn, task_id)
                    dossier = (
                        knowledge.read_dossier(task_id, conn=conn)
                        if knowledge.DOSSIER_TASK_ID_RE.fullmatch(task_id)
                        else None
                    )
                finally:
                    conn.close()
                live_items, _ = _merged_live_codex(force=False)
                attached = set(task.get("codex_sessions") or [])
                matched_live = [x for x in live_items if x.get("session") in attached or x.get("raw_session") in attached]
                self._send_json(
                    {
                        "ok": True,
                        "task": task,
                        "events": events,
                        "dossier": dossier,
                        "live_codex": matched_live,
                    }
                )
                return

            if path == "/api/inbox":
                ns = (qs.get("namespace", ["all"])[0] or "all").strip()
                unread_only = qs.get("unread", ["0"])[0] in ("1", "true", "yes")
                owner = (qs.get("owner", [""])[0] or "").strip() or None
                include_unassigned = qs.get("include_unassigned", ["0"])[0] in ("1", "true", "yes")
                conn = db.connect()
                try:
                    items = db.list_inbox(
                        conn,
                        namespace=ns,
                        unread_only=unread_only,
                        owner=owner,
                        include_unassigned=include_unassigned,
                    )
                finally:
                    conn.close()
                self._send_json({"ok": True, "items": items})
                return

            self._send_error(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def _serve_remote_file_raw(self, host_id: str, qs: dict[str, list[str]], *, head_only: bool = False) -> None:
        fpath = (qs.get("path", [""])[0] or "").strip()
        base_dir = (qs.get("base_dir", [""])[0] or "").strip()
        raw_hints = qs.get("hints", [""])[0] or ""
        hints = [x.strip() for x in raw_hints.split("|") if x.strip()][:12]
        download = qs.get("download", ["0"])[0] in ("1", "true", "yes")
        if not fpath:
            self._send_error(HTTPStatus.BAD_REQUEST, "path is required")
            return
        try:
            self.connection.settimeout(None)
        except Exception:
            pass
        try:
            meta, cached_path, cache_key = ssh_fleet.ensure_remote_file_cached(
                host_id, path=fpath, base_dir=base_dir, hints=hints
            )
        except (KeyError, FileNotFoundError) as exc:
            self._send_error(HTTPStatus.NOT_FOUND, str(exc))
            return
        except ValueError as exc:
            self._send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
            return
        except RuntimeError as exc:
            self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

        total_size = cached_path.stat().st_size
        etag = f'"{cache_key[:24]}"'
        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm == etag and not download:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, max-age=120")
            self.end_headers()
            return

        fname = meta.get("name") or "file"
        mime = meta.get("mime") or "application/octet-stream"
        ext = Path(fname).suffix.lower()
        if ext == ".pdf":
            mime = "application/pdf"
        elif ext == ".svg":
            mime = "image/svg+xml"
        elif ext == ".webp":
            mime = "image/webp"
        elif ext in (".md", ".tex", ".bib", ".py", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".sh", ".log", ".txt", ".csv", ".tsv"):
            mime = "text/plain; charset=utf-8"

        disp = "attachment" if download else "inline"
        ascii_name = re.sub(r'[^A-Za-z0-9._ -]', '_', fname) or "file"
        fname_enc = urllib.parse.quote(fname)
        disp_hdr = f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{fname_enc}'

        # Parse HTTP Range header for instant PDF/media seeking & partial content
        start = 0
        end = total_size - 1
        status_code = HTTPStatus.OK
        range_hdr = (self.headers.get("Range") or "").strip()
        if range_hdr.startswith("bytes=") and total_size > 0:
            spec = range_hdr[6:].split(",", 1)[0].strip()
            m_rng = re.fullmatch(r"(\d*)-(\d*)", spec)
            if m_rng:
                s_str, e_str = m_rng.group(1), m_rng.group(2)
                if s_str and e_str:
                    start, end = int(s_str), min(int(e_str), total_size - 1)
                elif s_str:
                    start, end = int(s_str), total_size - 1
                elif e_str:
                    n_tail = int(e_str)
                    start, end = max(0, total_size - n_tail), total_size - 1
                if start >= total_size or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.end_headers()
                    return
                status_code = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1) if total_size > 0 else 0
        self.send_response(status_code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status_code == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        self.send_header("Content-Disposition", disp_hdr)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, max-age=120")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if head_only or length == 0:
            return
        try:
            with open(cached_path, "rb") as fp:
                fp.seek(start)
                rem = length
                while rem > 0:
                    chunk = fp.read(min(65536, rem))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    rem -= len(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self) -> None:  # noqa: N802
        path, qs, redirected = self._resolve_route()
        if redirected:
            return
        if not self._require_auth(path):
            return
        if path.startswith("/api/hosts/"):
            hparts = [urllib.parse.unquote(p) for p in path[len("/api/hosts/") :].strip("/").split("/") if p]
            if len(hparts) == 3 and hparts[1] == "files" and hparts[2] == "raw":
                self._serve_remote_file_raw(hparts[0], qs, head_only=True)
                return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        path, qs, redirected = self._resolve_route()
        if redirected:
            return
        if not self._require_auth(path):
            return

        # Fast binary staging endpoint for remote compute nodes pushing files over direct HTTPS
        if path == "/api/rpc/file_stage":
            key = (qs.get("key", [""])[0] or "").strip()
            try:
                target = ssh_fleet.file_cache_path(key)
            except ValueError as exc:
                self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_error(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
                return
            if content_len <= 0 or content_len > 67108864:
                self._send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "File size out of bounds")
                return
            try:
                self.connection.settimeout(None)
            except Exception:
                pass
            tmp = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                rem = content_len
                with open(tmp, "wb") as fp:
                    while rem > 0:
                        chunk = self.rfile.read(min(65536, rem))
                        if not chunk:
                            break
                        fp.write(chunk)
                        rem -= len(chunk)
                if rem != 0:
                    tmp.unlink(missing_ok=True)
                    self._send_error(HTTPStatus.BAD_REQUEST, "Incomplete upload")
                    return
                os.replace(tmp, target)
                ssh_fleet.evict_file_cache_if_needed()
                self._send_json({"ok": True, "bytes": content_len})
            except Exception as exc:
                tmp.unlink(missing_ok=True)
                self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
            return

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, f"Invalid JSON body: {exc}")
            return

        try:
            if path == "/api/auth/login":
                if not AUTH.enabled:
                    self._send_json({"ok": True, "authenticated": True, "auth_required": False})
                    return
                cip = self._client_ip()
                if not AUTH.check_rate_limit(cip):
                    self._send_error(HTTPStatus.TOO_MANY_REQUESTS, "登录尝试过于频繁，请 5 分钟后再试")
                    return
                candidate = str(body.get("token") or body.get("password") or "").strip()
                if not AUTH.verify_token(candidate):
                    AUTH.record_failure(cip)
                    self._send_error(HTTPStatus.UNAUTHORIZED, "访问口令错误")
                    return
                AUTH.clear_failures(cip)
                cval = AUTH.make_cookie_value()
                secure_flag = "; Secure" if self._is_https() else ""
                cookie_hdr = (
                    f"{AUTH.COOKIE_NAME}={cval}; Path=/; Max-Age={AUTH.SESSION_TTL_SEC}; "
                    f"HttpOnly; SameSite=Lax{secure_flag}"
                )
                self._send_json(
                    {"ok": True, "authenticated": True, "auth_required": True},
                    extra_headers=[("Set-Cookie", cookie_hdr)],
                )
                return

            if path == "/api/auth/logout":
                secure_flag = "; Secure" if self._is_https() else ""
                cookie_hdr = f"{AUTH.COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure_flag}"
                self._send_json({"ok": True}, extra_headers=[("Set-Cookie", cookie_hdr)])
                return

            if path == "/api/rpc/cc":
                argv = body.get("argv")
                if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                    self._send_error(HTTPStatus.BAD_REQUEST, "argv must be a list of strings")
                    return
                if argv and argv[0] == "host":
                    self._send_error(HTTPStatus.FORBIDDEN, "remote rpc cannot invoke host subcommands")
                    return
                buf_out = io.StringIO()
                buf_err = io.StringIO()
                rc = 0
                with _CC_RPC_LOCK:
                    with redirect_stdout(buf_out), redirect_stderr(buf_err):
                        try:
                            rc = int(cc_cli.main(argv))
                        except SystemExit as exc:
                            code = exc.code
                            rc = int(code) if isinstance(code, int) else (0 if code is None else 1)
                        except Exception as exc:
                            print(f"Error: {exc}", file=sys.stderr)
                            rc = 1
                read_only = (
                    (argv and argv[0] in ("watch", "wakeup"))
                    or (len(argv) >= 2 and argv[1] in ("list", "show", "read", "context"))
                )
                if rc == 0 and not read_only:
                    SSE_BROKER.publish("refresh", {"reason": "remote_cc", "cmd": argv[0] if argv else ""})
                self._send_json(
                    {
                        "ok": True,
                        "returncode": rc,
                        "stdout": buf_out.getvalue(),
                        "stderr": buf_err.getvalue(),
                    }
                )
                return

            if path == "/api/rpc/codex_notify":
                host = str(body.get("host") or "").strip()
                session = str(body.get("session") or "").strip()
                if not session:
                    self._send_error(HTTPStatus.BAD_REQUEST, "session is required")
                    return
                raw_tail = body.get("tail") or []
                lines = [str(x) for x in raw_tail] if isinstance(raw_tail, list) else str(raw_tail).splitlines()
                message = str(body.get("message") or "")
                turn_id = body.get("turn_id")
                full_sess = f"{host}:{session}" if host and ":" not in session else session
                pushed = None
                with closing(db.connect()) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    binding = (
                        db.resolve_session_owner(conn, full_sess)
                        or db.resolve_session_owner(conn, session)
                    )
                    if not binding and host:
                        cmdr = conn.execute(
                            "SELECT id FROM commanders WHERE host = ? ORDER BY rowid ASC LIMIT 1",
                            (host,),
                        ).fetchone()
                        if cmdr:
                            binding = (str(cmdr["id"]), "")
                    if binding:
                        pushed = live_codex.push_pane_event(
                            conn,
                            full_sess,
                            binding,
                            "codex_done",
                            f"codex_hook@{host}" if host else "codex_hook",
                            lines,
                            message=message,
                            turn_id=turn_id,
                        )
                    conn.commit()
                if pushed:
                    SSE_BROKER.publish("refresh", {"reason": "codex_done", "session": full_sess})
                self._send_json({"ok": True, "pushed": pushed})
                return

            if path == "/api/bus/send":
                with closing(db.connect()) as conn:
                    ev = db.push_agent_event(
                        conn,
                        target_owner=str(body.get("target_owner") or body.get("to") or ""),
                        kind=str(body.get("kind") or "note"),
                        source=str(body.get("source") or body.get("from") or ""),
                        task_id=str(body.get("task_id") or body.get("task") or ""),
                        session_name=str(body.get("session_name") or body.get("session") or ""),
                        summary=str(body.get("summary") or ""),
                        payload=body.get("payload") if isinstance(body.get("payload"), dict) else {},
                    )
                SSE_BROKER.publish("refresh", {"reason": "bus_send"})
                self._send_json({"ok": True, "event": ev}, status=201)
                return

            if path == "/api/bus/ack":
                with closing(db.connect()) as conn:
                    count = db.ack_agent_events(conn, event_id=body.get("event_id"),
                                                target_owner=body.get("owner"), ack_all=body.get("all", False))
                self._send_json({"ok": True, "acked": count})
                return

            if path == "/api/commanders":
                cid = str(body.get("id") or "").strip()
                if not cid:
                    self._send_error(HTTPStatus.BAD_REQUEST, "id is required")
                    return
                with closing(db.connect()) as conn:
                    cm = db.set_commander(
                        conn,
                        commander_id=cid,
                        namespace=body.get("namespace") or "general",
                        name=body.get("name"),
                        host=body.get("host"),
                        role=body.get("role"),
                        status=body.get("status"),
                        current_focus=body.get("current_focus") if "current_focus" in body else body.get("focus"),
                        codex_sessions=body.get("codex_sessions"),
                    )
                SSE_BROKER.publish("refresh", {"reason": "commander_updated", "id": cid})
                self._send_json({"ok": True, "commander": cm})
                return

            if path == "/api/hosts":
                item = ssh_fleet.upsert_host(body)
                snap_one = FLEET_MONITOR.probe_one(item["id"])
                SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
                self._send_json({"ok": True, "host": snap_one}, status=201)
                return

            if path == "/api/hosts/probe":
                snap = FLEET_MONITOR.probe_all()
                SSE_BROKER.publish("fleet", snap)
                self._send_json({"ok": True, **snap})
                return

            if path.startswith("/api/hosts/"):
                hparts = [urllib.parse.unquote(p) for p in path[len("/api/hosts/") :].strip("/").split("/") if p]
                if len(hparts) == 2 and hparts[1] == "probe":
                    try:
                        snap_one = FLEET_MONITOR.probe_one(hparts[0])
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
                    self._send_json({"ok": True, "host": snap_one})
                    return
                if len(hparts) == 2 and hparts[1] == "exec":
                    try:
                        res = ssh_fleet.exec_remote_command(
                            hparts[0],
                            str(body.get("command") or ""),
                            cwd=str(body.get("cwd") or ""),
                            timeout_sec=float(body.get("timeout_sec") or 30.0),
                            actor=str(body.get("actor") or "user"),
                        )
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    self._send_json({"ok": True, **res})
                    return
                if len(hparts) == 2 and hparts[1] == "tmux":
                    try:
                        res = ssh_fleet.control_remote_tmux(
                            hparts[0],
                            str(body.get("action") or ""),
                            session=str(body.get("session") or ""),
                            text=str(body.get("text") or ""),
                            submit_mode=str(body.get("submit_mode") or "enter"),
                            key=str(body.get("key") or ""),
                            cwd=str(body.get("cwd") or ""),
                            command=str(body.get("command") or ""),
                            actor=str(body.get("actor") or "user"),
                        )
                        snap_one = FLEET_MONITOR.probe_one(hparts[0])
                        SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    self._send_json({"ok": True, **res, "host": snap_one})
                    return
                if len(hparts) == 3 and hparts[1] == "projects" and hparts[2] == "scan":
                    raw_roots = body.get("roots")
                    extra_roots = [str(r).strip() for r in raw_roots if str(r).strip()] if isinstance(raw_roots, list) else None
                    try:
                        res = ssh_fleet.scan_host_projects(hparts[0], extra_roots=extra_roots)
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    SSE_BROKER.publish("refresh", {"reason": "projects_scanned", "host": hparts[0]})
                    self._send_json({"ok": True, **res})
                    return
                if len(hparts) == 2 and hparts[1] == "projects":
                    try:
                        res = ssh_fleet.create_or_register_project(
                            hparts[0],
                            path=str(body.get("path") or ""),
                            name=str(body.get("name") or ""),
                            description=str(body.get("description") or ""),
                            namespace=str(body.get("namespace") or "general"),
                            mkdir=bool(body.get("mkdir", True)),
                            git_init=bool(body.get("git_init", False)),
                            actor=str(body.get("actor") or "web-user"),
                        )
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    SSE_BROKER.publish("refresh", {"reason": "project_added", "host": hparts[0]})
                    self._send_json({"ok": True, **res}, status=201)
                    return
                if len(hparts) == 3 and hparts[1] == "ai" and hparts[2] == "models":
                    try:
                        ai_data = ssh_fleet.update_host_ai_models(
                            hparts[0],
                            agy_model=body.get("agy_model") if "agy_model" in body else None,
                            codex_model=body.get("codex_model") if "codex_model" in body else None,
                            codex_effort=body.get("codex_effort") if "codex_effort" in body else None,
                            actor=str(body.get("actor") or "web-user"),
                        )
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
                    self._send_json({"ok": True, **ai_data})
                    return
                if len(hparts) == 3 and hparts[1] == "commander" and hparts[2] in ("start", "restart"):
                    res = ssh_fleet.ensure_host_commander_running(
                        hparts[0],
                        reason=str(body.get("reason") or f"manual_{hparts[2]}"),
                        actor=str(body.get("actor") or "web-user"),
                        force=True,
                        force_restart=(hparts[2] == "restart" or bool(body.get("restart", False))),
                    )
                    FLEET_MONITOR.probe_one(hparts[0])
                    SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
                    self._send_json(res, status=200 if res.get("ok") else 409)
                    return
                if len(hparts) == 3 and hparts[1] == "cluster" and hparts[2] == "parse_env":
                    env_p = str(body.get("env_path") or "").strip()
                    if not env_p:
                        self._send_error(HTTPStatus.BAD_REQUEST, "env_path is required")
                        return
                    try:
                        parsed = ssh_fleet.parse_remote_cluster_env(hparts[0], env_p)
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    except RuntimeError as exc:
                        self._send_error(HTTPStatus.BAD_GATEWAY, str(exc))
                        return
                    self._send_json(parsed, status=200 if parsed.get("ok") else 404)
                    return

            if path == "/api/self/git/pull":
                try:
                    res = ssh_fleet.pull_self_repo(actor=str(body.get("actor") or "web-user"))
                except RuntimeError as exc:
                    self._send_error(HTTPStatus.CONFLICT, str(exc))
                    return
                auto_restart = bool(body.get("restart", False))
                if auto_restart and res.get("changed"):
                    ssh_fleet.schedule_self_restart(delay_sec=0.8)
                    res["restarting"] = True
                self._send_json(res)
                return

            if path == "/api/self/restart":
                ssh_fleet.schedule_self_restart(delay_sec=0.8)
                self._send_json({"ok": True, "restarting": True, "message": "服务将在 1 秒内平滑重启"})
                return

            if path == "/api/sessions":
                try:
                    res = sessions.spawn(
                        str(body.get("kind") or ""),
                        name=str(body.get("name") or ""),
                        cwd=str(body.get("cwd") or ""),
                        prompt=str(body.get("prompt") or ""),
                        resume=str(body.get("resume") or ""),
                    )
                except (ValueError, FileNotFoundError) as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
                    return
                LIVE_CACHE.get(force=True)
                SSE_BROKER.publish("refresh", {"reason": "session_started", "session": res.get("session", "")})
                self._send_json({"ok": True, **res}, status=201)
                return

            if path == "/api/workspace/settings":
                try:
                    res = workspace.save_settings(
                        str(body.get("ns") or "").strip(),
                        name=str(body["name"]) if "name" in body else None,
                        path=str(body.get("path") or ""),
                        kind=str(body.get("kind") or "auto"),
                        main_tex=str(body.get("main_tex") or ""),
                        extra_tex=[str(x) for x in body.get("extra_tex") or []],
                        color=str(body.get("color") or ""),
                        create=bool(body.get("create")),
                    )
                except ValueError as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                SSE_BROKER.publish("refresh", {"reason": "project_settings", "ns": res["ns"]})
                self._send_json({"ok": True, **res})
                return

            if path == "/api/workspace/agent":
                try:
                    res = workspace.create_agent(str(body.get("ns") or "").strip(), str(body.get("label") or ""))
                except (ValueError, FileNotFoundError) as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
                    return
                LIVE_CACHE.get(force=True)
                SSE_BROKER.publish("refresh", {"reason": "session_started", "session": res["session"]})
                self._send_json({"ok": True, **res}, status=201)
                return

            if path == "/api/workspace/agent/label":
                try:
                    workspace.set_label(str(body.get("session") or ""), str(body.get("label") or ""))
                except ValueError as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                self._send_json({"ok": True})
                return

            if path == "/api/workspace/compile":
                ns = str(body.get("ns") or "").strip()
                try:
                    res = workspace.compile_pdf(ns, None if body.get("doc") is None else int(body["doc"]))
                except (ValueError, FileNotFoundError) as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                except RuntimeError as exc:
                    self._send_error(HTTPStatus.CONFLICT, str(exc))
                    return
                self._send_json({"ok": True, "ns": ns, "compile": res})
                return

            if path.startswith("/api/sessions/") and path.endswith("/kill"):
                name = urllib.parse.unquote(path[len("/api/sessions/"):-len("/kill")])
                try:
                    sessions.kill(name)
                except ValueError as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                LIVE_CACHE.get(force=True)
                SSE_BROKER.publish("refresh", {"reason": "session_killed", "session": name})
                self._send_json({"ok": True, "session": name})
                return

            if path == "/api/network/check":
                snap = NET_MONITOR.run_probe()
                SSE_BROKER.publish("network", NET_MONITOR.get_summary())
                self._send_json({"ok": True, **snap})
                return

            if path == "/api/namespaces":
                ns_id = str(body.get("id") or "").strip()
                name = str(body.get("name") or ns_id).strip()
                desc = str(body.get("description") or "").strip()
                color = str(body.get("color") or "#3b82f6").strip()
                if not ns_id:
                    self._send_error(HTTPStatus.BAD_REQUEST, "id is required")
                    return
                conn = db.connect()
                try:
                    ns = db.create_or_update_namespace(
                        conn, ns_id=ns_id, name=name, description=desc, color=color
                    )
                finally:
                    conn.close()
                self._send_json({"ok": True, "namespace": ns}, status=201)
                return

            if path == "/api/questions":
                title = str(body.get("title") or "").strip()
                ns = str(body.get("namespace") or "general").strip()
                domain = str(body.get("domain") or "顶层总管").strip()
                qbody = str(body.get("body") or "").strip()
                prio = int(body.get("priority") or 1)
                qhost = str(body.get("host") or "").strip()
                qworkdir = str(body.get("workdir") or "").strip()
                qowner = str(body.get("owner_id") or "").strip()
                qexec_mode = str(body.get("exec_mode") or "").strip()
                if not title:
                    self._send_error(HTTPStatus.BAD_REQUEST, "title is required")
                    return
                if not qexec_mode and qhost:
                    try:
                        qexec_mode = ssh_fleet.get_host_config(qhost).get("exec_mode", "")
                    except KeyError:
                        qexec_mode = ""
                conn = db.connect()
                try:
                    res = db.create_question(
                        conn,
                        title=title,
                        namespace=ns,
                        domain=domain,
                        body=qbody,
                        priority=prio,
                        owner_id=qowner,
                        host=qhost,
                        workdir=qworkdir,
                        exec_mode=qexec_mode,
                    )
                finally:
                    conn.close()
                SSE_BROKER.publish("refresh", {"reason": "new_question", "task_id": res["task"]["id"]})
                dispatch_info = _dispatch_task(res["task"]["id"], reason=f"question:{res['task']['id']}")
                self._send_json({"ok": True, **res, "dispatch": dispatch_info}, status=201)
                return

            if path.startswith("/api/tasks/"):
                parts = [urllib.parse.unquote(p) for p in path[len("/api/tasks/") :].strip("/").split("/") if p]
                if len(parts) == 1 or (len(parts) == 2 and parts[1] in ("update", "detail")):
                    task_id = parts[0]
                    conn = db.connect()
                    try:
                        task = db.upsert_task(
                            conn,
                            task_id=task_id,
                            namespace=body.get("namespace"),
                            title=body.get("title"),
                            domain=body.get("domain"),
                            owner_id=body.get("owner_id"),
                            host=body.get("host"),
                            workdir=body.get("workdir"),
                            exec_mode=body.get("exec_mode"),
                            status=body.get("status"),
                            priority=int(body["priority"]) if body.get("priority") is not None else None,
                            pinned=bool(body["pinned"]) if body.get("pinned") is not None else None,
                            codex_sessions=body.get("codex_sessions"),
                            summary=body.get("summary"),
                            detail_md=body.get("detail_md"),
                            choices=body.get("choices"),
                            links=body.get("links"),
                            actor=str(body.get("actor") or "chief"),
                            log_body=body.get("log_body"),
                            clear_dispatch=bool(body.get("clear_dispatch", False)),
                            record_event=bool(body.get("record_event", True)),
                        )
                        self._send_json({"ok": True, "task": task})
                        return
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    finally:
                        conn.close()
                if len(parts) != 2:
                    self._send_error(HTTPStatus.NOT_FOUND, "Not found")
                    return
                task_id, action = parts
                conn = db.connect()
                try:
                    if action == "approve":
                        res = db.approve_task(
                            conn,
                            task_id=task_id,
                            choice_code=str(body.get("choice_code") or ""),
                            comment=str(body.get("comment") or ""),
                        )
                        SSE_BROKER.publish("refresh", {"reason": "approve", "task_id": task_id})
                        _dispatch_task(task_id, reason=f"approve:{task_id}", background=True)
                        self._send_json({"ok": True, **res})
                        return
                    if action == "comment":
                        res = db.comment_task(
                            conn,
                            task_id=task_id,
                            comment=str(body.get("comment") or ""),
                        )
                        SSE_BROKER.publish("refresh", {"reason": "comment", "task_id": task_id})
                        _dispatch_task(task_id, reason=f"comment:{task_id}", background=True)
                        self._send_json({"ok": True, **res})
                        return
                    if action == "reply":
                        raw_reply_to = body.get("reply_to_inbox_id")
                        if raw_reply_to is None and body.get("reply_to") is not None:
                            raw_reply_to = body.get("reply_to")
                        reply_to_id = int(raw_reply_to) if raw_reply_to not in (None, "") else None
                        raw_meta = body.get("meta")
                        meta_dict = raw_meta if isinstance(raw_meta, dict) else None
                        res = db.reply_task(
                            conn,
                            task_id=task_id,
                            actor=str(body.get("actor") or "chief"),
                            body=str(body.get("body") or ""),
                            title=str(body.get("title") or ""),
                            reply_to_inbox_id=reply_to_id,
                            meta=meta_dict,
                        )
                        _publish_reply_sse(res["task"], res["event"])
                        self._send_json({"ok": True, **res})
                        return
                    if action == "mark_replies_read":
                        task = db.mark_replies_read(conn, task_id=task_id)
                        SSE_BROKER.publish("refresh", {"reason": "mark_replies_read", "task_id": task_id})
                        self._send_json({"ok": True, "task": task})
                        return
                    if action == "clear_pending":
                        raw_iid = body.get("inbox_id")
                        iid = int(raw_iid) if raw_iid not in (None, "") else None
                        task = db.clear_task_pending(
                            conn,
                            task_id=task_id,
                            inbox_id=iid,
                            note=str(body.get("note") or "用户手动结束追问"),
                        )
                        SSE_BROKER.publish("refresh", {"reason": "clear_pending", "task_id": task_id})
                        self._send_json({"ok": True, "task": task})
                        return
                    if action == "status":
                        task = db.update_task_status_light(
                            conn,
                            task_id=task_id,
                            status=body.get("status"),
                            pinned=body.get("pinned"),
                            actor="User",
                            note=str(body.get("note") or ""),
                        )
                        SSE_BROKER.publish("refresh", {"reason": "status", "task_id": task_id})
                        self._send_json({"ok": True, "task": task})
                        return
                    if action == "assign":
                        task = db.assign_task(
                            conn,
                            task_id=task_id,
                            owner_id=str(body.get("owner_id") or body.get("owner") or ""),
                            domain=body.get("domain"),
                            host=body.get("host"),
                            workdir=body.get("workdir"),
                            note=str(body.get("note") or ""),
                            actor=str(body.get("actor") or "chief"),
                        )
                        SSE_BROKER.publish("refresh", {"reason": "assign", "task_id": task_id})
                        dispatch_info = _dispatch_task(task_id, reason=f"assign:{task_id}")
                        self._send_json({"ok": True, "task": task, "dispatch": dispatch_info})
                        return
                    if action == "takeover":
                        res_tk = db.takeover_task(
                            conn,
                            task_id=task_id,
                            owner_id=body.get("owner_id") or body.get("owner"),
                            host=body.get("host"),
                            workdir=body.get("workdir"),
                            note=str(body.get("note") or ""),
                            actor=str(body.get("actor") or "User"),
                        )
                        task = res_tk["task"]
                        SSE_BROKER.publish("refresh", {"reason": "takeover", "task_id": task_id})
                        dispatch_info = _dispatch_task(task_id, reason=f"takeover:{task_id}")
                        self._send_json({"ok": True, **res_tk, "dispatch": dispatch_info})
                        return
                    if action == "log":
                        ev = db.add_task_event(
                            conn,
                            task_id=task_id,
                            actor=str(body.get("actor") or "chief"),
                            kind=str(body.get("kind") or "update"),
                            title=str(body.get("title") or ""),
                            body=str(body.get("body") or ""),
                            meta=body.get("meta") if isinstance(body.get("meta"), dict) else None,
                        )
                        SSE_BROKER.publish("refresh", {"reason": "log", "task_id": task_id})
                        self._send_json({"ok": True, "event": ev}, status=201)
                        return
                except KeyError as exc:
                    self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                    return
                except ValueError as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                finally:
                    conn.close()

            if path.startswith("/api/inbox/"):
                parts = [p for p in path[len("/api/inbox/") :].strip("/").split("/")]
                if len(parts) == 2 and parts[1] == "ack" and parts[0].isdigit():
                    conn = db.connect()
                    try:
                        acked = db.ack_inbox(
                            conn,
                            inbox_id=int(parts[0]),
                            note=str(body.get("note") or ""),
                        )
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                    finally:
                        conn.close()
                    self._send_json({"ok": True, "acked": acked})
                    return

            self._send_error(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")
        except ValueError as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_PUT(self) -> None:  # noqa: N802
        path, _qs, redirected = self._resolve_route()
        if redirected:
            return
        if not self._require_auth(path):
            return

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, f"Invalid JSON body: {exc}")
            return

        try:
            if path.startswith("/api/memos/"):
                raw_owner = urllib.parse.unquote(path[len("/api/memos/") :])
                if raw_owner.endswith("/") and "/" not in raw_owner[:-1]:
                    raw_owner = raw_owner[:-1]
                actor_id = body.get("actor_id")
                content = body.get("content")
                mode = str(body.get("mode") or "replace").strip()
                if actor_id is not None and not isinstance(actor_id, str):
                    self._send_error(HTTPStatus.BAD_REQUEST, "actor_id 必须为字符串")
                    return
                if not isinstance(content, str):
                    self._send_error(HTTPStatus.BAD_REQUEST, "content 必须为字符串")
                    return
                conn = db.connect()
                try:
                    memo = memos.write_memo(
                        raw_owner,
                        actor_id=actor_id,
                        content=content,
                        mode=mode,
                        conn=conn,
                    )
                except memos.MemoPermissionError as exc:
                    self._send_error(HTTPStatus.FORBIDDEN, str(exc))
                    return
                except ValueError as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                finally:
                    conn.close()
                SSE_BROKER.publish("refresh", {"reason": "memo_updated", "owner_id": memo["owner_id"]})
                self._send_json({"ok": True, **memo})
                return

            if path.startswith("/api/tasks/"):
                parts = [urllib.parse.unquote(p) for p in path[len("/api/tasks/") :].strip("/").split("/") if p]
                if len(parts) == 2 and parts[1] == "dossier":
                    task_id = parts[0]
                    actor_id = body.get("actor_id")
                    content = body.get("content")
                    mode = str(body.get("mode") or "replace").strip()
                    if actor_id is not None and not isinstance(actor_id, str):
                        self._send_error(HTTPStatus.BAD_REQUEST, "actor_id 必须为字符串")
                        return
                    if not isinstance(content, str):
                        self._send_error(HTTPStatus.BAD_REQUEST, "content 必须为字符串")
                        return
                    conn = db.connect()
                    try:
                        dossier = knowledge.write_dossier(
                            task_id,
                            actor_id=actor_id,
                            content=content,
                            mode=mode,
                            conn=conn,
                        )
                    except knowledge.DossierPermissionError as exc:
                        self._send_error(HTTPStatus.FORBIDDEN, str(exc))
                        return
                    except ValueError as exc:
                        self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                        return
                    finally:
                        conn.close()
                    SSE_BROKER.publish("refresh", {"reason": "dossier_updated", "task_id": dossier["task_id"]})
                    self._send_json({"ok": True, **dossier})
                    return

            if path.startswith("/api/resources/"):
                raw_id = urllib.parse.unquote(path[len("/api/resources/") :]).strip("/")
                if not raw_id or "/" in raw_id:
                    self._send_error(HTTPStatus.BAD_REQUEST, "Invalid resource id")
                    return
                conn = db.connect()
                try:
                    res = db.set_resource(
                        conn,
                        resource_id=raw_id,
                        host=str(body.get("host") or ""),
                        resource=str(body.get("resource") or ""),
                        owner_id=str(body.get("owner_id") or body.get("owner") or ""),
                        owner_name=body.get("owner_name"),
                        task_id=str(body.get("task_id") or body.get("task") or ""),
                        note=str(body.get("note") or ""),
                    )
                except ValueError as exc:
                    self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                finally:
                    conn.close()
                SSE_BROKER.publish("refresh", {"reason": "resource_updated", "id": res["id"]})
                self._send_json({"ok": True, "resource": res})
                return

            self._send_error(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")
        except ValueError as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_DELETE(self) -> None:  # noqa: N802
        path, _qs, redirected = self._resolve_route()
        if redirected:
            return
        if not self._require_auth(path):
            return
        try:
            if path.startswith("/api/tasks/"):
                raw_tid = urllib.parse.unquote(path[len("/api/tasks/") :]).strip("/")
                if not raw_tid or "/" in raw_tid:
                    self._send_error(HTTPStatus.BAD_REQUEST, "Invalid task id")
                    return
                with closing(db.connect()) as conn:
                    try:
                        deleted = db.delete_task(conn, raw_tid)
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                SSE_BROKER.publish("refresh", {"reason": "task_deleted", "task_id": deleted["id"]})
                self._send_json({"ok": True, "deleted": deleted})
                return

            if path.startswith("/api/projects/"):
                raw_pid = urllib.parse.unquote(path[len("/api/projects/") :]).strip("/")
                if not raw_pid or "/" in raw_pid:
                    self._send_error(HTTPStatus.BAD_REQUEST, "Invalid project id")
                    return
                with closing(db.connect()) as conn:
                    try:
                        deleted = db.delete_project(conn, raw_pid)
                    except KeyError as exc:
                        self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                        return
                SSE_BROKER.publish("refresh", {"reason": "project_deleted", "id": deleted["id"]})
                self._send_json({"ok": True, "deleted": deleted})
                return

            if path.startswith("/api/hosts/"):
                raw_hid = urllib.parse.unquote(path[len("/api/hosts/") :]).strip("/")
                if not raw_hid or "/" in raw_hid:
                    self._send_error(HTTPStatus.BAD_REQUEST, "Invalid host id")
                    return
                try:
                    removed = ssh_fleet.delete_host(raw_hid)
                except KeyError as exc:
                    self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                    return
                SSE_BROKER.publish("fleet", FLEET_MONITOR.get_snapshot())
                self._send_json({"ok": True, "deleted": removed})
                return

            if path.startswith("/api/resources/"):
                raw_id = urllib.parse.unquote(path[len("/api/resources/") :]).strip("/")
                if not raw_id or "/" in raw_id:
                    self._send_error(HTTPStatus.BAD_REQUEST, "Invalid resource id")
                    return
                conn = db.connect()
                try:
                    deleted = db.delete_resource(conn, raw_id)
                except KeyError as exc:
                    self._send_error(HTTPStatus.NOT_FOUND, str(exc))
                    return
                finally:
                    conn.close()
                SSE_BROKER.publish("refresh", {"reason": "resource_deleted", "id": deleted["id"]})
                self._send_json({"ok": True, "deleted": deleted})
                return

            self._send_error(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}")
        except Exception as exc:
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))


class CommandCenterServer(ThreadingHTTPServer):
    request_queue_size = 64
    allow_reuse_address = True
    daemon_threads = True


def main() -> int:
    parser = argparse.ArgumentParser(description="AGY Command Center HTTP server")
    parser.add_argument("--host", default=os.environ.get("COMMAND_CENTER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("COMMAND_CENTER_PORT", "7425")))
    parser.add_argument("--base-path", default=os.environ.get("COMMAND_CENTER_BASE_PATH", ""))
    parser.add_argument(
        "--require-auth",
        action="store_true",
        default=os.environ.get("CC_REQUIRE_AUTH", "").strip() in ("1", "true", "yes"),
    )
    args = parser.parse_args()

    # The raw asynchronous frame walk crashed in PyCode_Addr2Line on this CPython 3.12.2 host.
    # A Python signal handler runs on the main interpreter thread with the GIL held.
    signal.signal(signal.SIGUSR1, lambda *_: faulthandler.dump_traceback(file=2, all_threads=True))
    db.init_db()
    AUTH.configure(base_path=args.base_path, require_auth=args.require_auth)
    SHUTDOWN_EVENT.clear()
    CodexEventBridge().start()
    watcher = threading.Thread(target=_db_watcher_loop, name="db-sse-watcher", daemon=True)
    watcher.start()
    net_watcher = threading.Thread(target=_network_monitor_loop, name="network-monitor", daemon=True)
    net_watcher.start()
    fleet_watcher = threading.Thread(target=_fleet_monitor_loop, name="ssh-fleet-monitor", daemon=True)
    fleet_watcher.start()

    global LOOPBACK_ONLY
    LOOPBACK_ONLY = args.host in ("127.0.0.1", "localhost", "::1") and not AUTH.enabled
    srv = CommandCenterServer((args.host, args.port), CommandCenterHandler)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        SHUTDOWN_EVENT.set()
        SSE_BROKER.close_all()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    print(f"AGY Command Center listening on http://{args.host}:{args.port} (db={db.get_db_path()})", flush=True)
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        SHUTDOWN_EVENT.set()
        SSE_BROKER.close_all()
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

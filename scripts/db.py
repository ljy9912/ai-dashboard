#!/usr/bin/env python3
"""SQLite WAL data layer for the multi-namespace AGY Command Center."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "command_center.sqlite"

TZ_UTC = timezone.utc

VALID_TASK_STATUSES = (
    "pending_approval",
    "blocked",
    "in_progress",
    "done",
    "archived",
)

VALID_EVENT_KINDS = (
    "update",
    "milestone",
    "decision_prompt",
    "approval",
    "comment",
    "question",
    "alert",
    "reply",
)

USER_QUESTION_INBOX_KINDS = ("comment", "question", "new_question")

VALID_EXEC_MODES = ("agy_codex", "agy_only", "agy_claude", "claude_only")  # claude_only: local only


def is_local_host_id(host: str | None) -> bool:
    h = (host or "").strip().lower()
    return h in ("local", "localhost", "127.0.0.1") or h.endswith("-local")


def normalize_exec_mode(exec_mode: str | None, host: str | None = None) -> str:
    """Local machine: AGY alone, AGY directing Claude Code, or Claude Code alone; compute hosts default to AGY+Codex."""
    em = (exec_mode or "").strip().lower()
    if is_local_host_id(host):
        return em if em in ("agy_only", "agy_claude", "claude_only") else "agy_claude"
    if em in VALID_EXEC_MODES and em != "claude_only":
        return em
    if not (host or "").strip() and em == "claude_only":
        return em  # no host means this machine
    # Tasks without a host are handled by the local dev commander, which delegates to Claude Code.
    return "agy_codex" if (host or "").strip() else "agy_claude"


VALID_COMMANDER_STATUSES = ("active", "busy", "standby")
NS_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")
TASK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
RESOURCE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")

DOMAIN_TO_OWNER_ID: dict[str, str] = {
    "顶层总管": "chief",
    "chief": "chief",
    "l1-chief": "chief",
    "研究区总指挥": "research-commander",
    "research-commander": "research-commander",
    "研发总指挥": "dev-commander",
    "dev-commander": "dev-commander",
    "运维负责人": "ops-commander",
    "ops-commander": "ops-commander",
}

OWNER_ID_TO_DOMAIN: dict[str, str] = {
    "chief": "顶层总管",
    "research-commander": "研究区总指挥",
    "dev-commander": "研发总指挥",
    "ops-commander": "运维负责人",
}


def infer_owner_id(domain: str | None) -> str:
    if not domain:
        return ""
    return DOMAIN_TO_OWNER_ID.get(domain.strip(), "")


def now_iso() -> str:
    """Return current timestamp in UTC ISO-8601 format (lexicographically sortable)."""
    return datetime.now(TZ_UTC).isoformat(timespec="seconds")


def get_db_path() -> Path:
    env_path = os.environ.get("COMMAND_CENTER_DB", "").strip()
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS namespaces (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#3b82f6',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL DEFAULT 'general',
    title TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '通用',
    owner_id TEXT NOT NULL DEFAULT '',
    host TEXT NOT NULL DEFAULT '',
    workdir TEXT NOT NULL DEFAULT '',
    exec_mode TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'in_progress',
    priority INTEGER NOT NULL DEFAULT 2,
    pinned INTEGER NOT NULL DEFAULT 0,
    dispatch_pending INTEGER NOT NULL DEFAULT 0,
    last_decision TEXT NOT NULL DEFAULT '',
    codex_sessions_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    detail_md TEXT NOT NULL DEFAULT '',
    choices_json TEXT NOT NULL DEFAULT '[]',
    links_json TEXT NOT NULL DEFAULT '[]',
    user_seen_reply_at TEXT NOT NULL DEFAULT '',
    user_seen_reply_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_ns_status ON tasks(namespace, status, priority, updated_at);
CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at DESC);

CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id, id);

CREATE TABLE IF NOT EXISTS commanders (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL DEFAULT 'general',
    name TEXT NOT NULL,
    host TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    current_focus TEXT NOT NULL DEFAULT '',
    codex_sessions_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_commanders_ns ON commanders(namespace);

CREATE TABLE IF NOT EXISTS agent_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_owner TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    session_name TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'unread' CHECK(status IN ('unread','acked')),
    fingerprint TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    acked_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_agent_events_owner_status ON agent_events(target_owner, status, id);

CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    namespace TEXT NOT NULL DEFAULT 'general',
    status TEXT NOT NULL DEFAULT 'unread',
    kind TEXT NOT NULL,
    task_id TEXT NOT NULL,
    choice_code TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    acked_at TEXT NOT NULL DEFAULT '',
    ack_note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox(status, namespace, id);

CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    host TEXT NOT NULL DEFAULT '',
    resource TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL DEFAULT '',
    owner_name TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_resources_host ON resources(host, id);

CREATE TABLE IF NOT EXISTS ssh_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host_id TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'user',
    action TEXT NOT NULL DEFAULT 'exec',
    command TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    exit_code INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    output_preview TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ssh_audit_host ON ssh_audit_logs(host_id, id DESC);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    namespace TEXT NOT NULL DEFAULT 'general',
    has_git INTEGER NOT NULL DEFAULT 0,
    markers_json TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'manual',
    pinned INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_host_path ON projects(host, path);
CREATE INDEX IF NOT EXISTS idx_projects_host ON projects(host, pinned DESC, has_git DESC, name ASC);
"""


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply additive, zero-loss migrations to existing databases."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "detail_md" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN detail_md TEXT NOT NULL DEFAULT ''")
    if "user_seen_reply_at" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN user_seen_reply_at TEXT NOT NULL DEFAULT ''")
    if "user_seen_reply_id" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN user_seen_reply_id INTEGER NOT NULL DEFAULT 0")
    if "owner_id" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN owner_id TEXT NOT NULL DEFAULT ''")
    if "host" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN host TEXT NOT NULL DEFAULT ''")
    if "workdir" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN workdir TEXT NOT NULL DEFAULT ''")
    if "exec_mode" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN exec_mode TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "UPDATE tasks SET exec_mode = 'agy_only' WHERE (exec_mode = '' OR host = 'local') AND host = 'local'"
    )
    conn.execute(
        "UPDATE tasks SET exec_mode = 'agy_codex' WHERE exec_mode = '' AND host != '' AND host != 'local'"
    )
    ccols = {r["name"] for r in conn.execute("PRAGMA table_info(commanders)").fetchall()}
    if "host" not in ccols:
        conn.execute("ALTER TABLE commanders ADD COLUMN host TEXT NOT NULL DEFAULT ''")
    # Backfill default owner_id from known domain names where owner_id is empty
    for dom_label, oid in (
        ("顶层总管", "chief"),
        ("研究区总指挥", "research-commander"),
        ("研发总指挥", "dev-commander"),
        ("运维负责人", "ops-commander"),
    ):
        conn.execute(
            "UPDATE tasks SET owner_id = ? WHERE owner_id = '' AND domain = ?",
            (oid, dom_label),
        )


def init_db(db_path: Path | None = None) -> Path:
    path = db_path or get_db_path()
    conn = connect(path)
    try:
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA_SQL)
        _migrate_schema(conn)
        ensure_namespace(conn, "general", "通用")
    finally:
        conn.close()
    return path


def _json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        return fallback


def _normalize_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        items = [x.strip() for x in val.split(",") if x.strip()]
        return list(dict.fromkeys(items))
    if isinstance(val, list):
        items = [str(x).strip() for x in val if str(x).strip()]
        return list(dict.fromkeys(items))
    return []


def _normalize_links(val: Any) -> list[dict[str, str]]:
    if not val:
        return []
    if isinstance(val, str):
        val = _json_loads(val, [])
    out: list[dict[str, str]] = []
    if isinstance(val, list):
        for item in val:
            if isinstance(item, str) and item.strip():
                p = item.strip()
                out.append({"label": Path(p).name or p, "path": p})
            elif isinstance(item, dict):
                p = str(item.get("path") or item.get("url") or "").strip()
                lbl = str(item.get("label") or item.get("title") or Path(p).name or p).strip()
                if p:
                    out.append({"label": lbl, "path": p})
    return out


def _normalize_choices(val: Any) -> list[dict[str, Any]]:
    if not val:
        return []
    if isinstance(val, str):
        val = _json_loads(val, [])
    out: list[dict[str, Any]] = []
    if isinstance(val, list):
        for item in val:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            label = str(item.get("label") or code).strip()
            if not code:
                continue
            out.append(
                {
                    "code": code,
                    "label": label,
                    "desc": str(item.get("desc") or "").strip(),
                    "detail": str(item.get("detail") or "").strip(),
                    "recommended": bool(item.get("recommended", False)),
                }
            )
    return out


def row_to_namespace(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "color": row["color"],
        "created_at": row["created_at"],
    }


def row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    host_val = row["host"] if "host" in keys else ""
    raw_exec_mode = row["exec_mode"] if "exec_mode" in keys else ""
    return {
        "id": row["id"],
        "namespace": row["namespace"],
        "title": row["title"],
        "domain": row["domain"],
        "owner_id": row["owner_id"] if "owner_id" in keys else "",
        "host": host_val,
        "workdir": row["workdir"] if "workdir" in keys else "",
        "exec_mode": normalize_exec_mode(raw_exec_mode, host_val),
        "status": row["status"],
        "priority": int(row["priority"]),
        "pinned": bool(row["pinned"]),
        "dispatch_pending": bool(row["dispatch_pending"]),
        "last_decision": row["last_decision"],
        "codex_sessions": _json_loads(row["codex_sessions_json"], []),
        "summary": row["summary"],
        "detail_md": row["detail_md"] if "detail_md" in keys else "",
        "choices": _json_loads(row["choices_json"], []),
        "links": _json_loads(row["links_json"], []),
        "user_seen_reply_at": row["user_seen_reply_at"] if "user_seen_reply_at" in keys else "",
        "user_seen_reply_id": int(row["user_seen_reply_id"]) if "user_seen_reply_id" in keys else 0,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _text_preview(raw: str | None, limit: int = 140) -> str:
    """Collapse Markdown/multiline text into a clean single-line preview snippet."""
    if not raw:
        return ""
    s = str(raw).replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"```[\s\S]*?```", " [代码块] ", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"[#>*`_~|]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip() + "…"


def _attach_qa_states(conn: sqlite3.Connection, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute deterministic qa_state and reply/question tracking fields for a batch of tasks."""
    if not tasks:
        return tasks

    task_ids = [t["id"] for t in tasks]
    placeholders = ",".join("?" for _ in task_ids)

    reply_rows = conn.execute(
        f"""
        SELECT id, task_id, actor, title, body, meta_json, created_at
        FROM task_events
        WHERE task_id IN ({placeholders}) AND kind = 'reply'
        ORDER BY id ASC
        """,
        task_ids,
    ).fetchall()

    # Map inbox_id -> task_events.id for same-second deterministic ordering
    q_ev_rows = conn.execute(
        f"""
        SELECT id, task_id, meta_json, created_at
        FROM task_events
        WHERE task_id IN ({placeholders}) AND kind IN ('comment', 'question')
        ORDER BY id ASC
        """,
        task_ids,
    ).fetchall()

    inbox_q_rows = conn.execute(
        f"""
        SELECT id, task_id, kind, status, message, created_at, acked_at, ack_note
        FROM inbox
        WHERE task_id IN ({placeholders}) AND kind IN ('comment', 'question', 'new_question')
        ORDER BY id ASC
        """,
        task_ids,
    ).fetchall()

    replies_by_task: dict[str, list[dict[str, Any]]] = {}
    for r in reply_rows:
        replies_by_task.setdefault(r["task_id"], []).append(
            {
                "id": int(r["id"]),
                "actor": r["actor"],
                "title": r["title"],
                "body": r["body"],
                "meta": _json_loads(r["meta_json"], {}),
                "created_at": r["created_at"],
            }
        )

    inbox_ev_id: dict[int, int] = {}
    for r in q_ev_rows:
        meta = _json_loads(r["meta_json"], {})
        iid = meta.get("inbox_id")
        if isinstance(iid, int):
            inbox_ev_id[iid] = int(r["id"])

    inbox_by_task: dict[str, list[dict[str, Any]]] = {}
    for r in inbox_q_rows:
        inbox_by_task.setdefault(r["task_id"], []).append(
            {
                "id": int(r["id"]),
                "kind": r["kind"],
                "status": r["status"],
                "message": r["message"],
                "created_at": r["created_at"],
                "acked_at": r["acked_at"],
                "ack_note": r["ack_note"],
            }
        )

    for t in tasks:
        tid = t["id"]
        replies = replies_by_task.get(tid, [])
        questions = inbox_by_task.get(tid, [])
        seen_at = str(t.get("user_seen_reply_at") or "")
        seen_id = int(t.get("user_seen_reply_id") or 0)

        if seen_id > 0:
            unread_replies = [r for r in replies if r["id"] > seen_id]
        elif seen_at:
            unread_replies = [r for r in replies if r["created_at"] > seen_at]
        else:
            unread_replies = list(replies)

        latest_reply = replies[-1] if replies else None
        answered_inbox_ids = {
            int(r["meta"]["reply_to_inbox_id"])
            for r in replies
            if isinstance(r.get("meta", {}).get("reply_to_inbox_id"), int)
        }

        pending_questions: list[dict[str, Any]] = []
        if t.get("status") != "archived":
            for q in questions:
                if q["status"] == "dismissed":
                    continue
                if q["id"] in answered_inbox_ids:
                    continue
                if latest_reply is None:
                    pending_questions.append(q)
                    continue
                q_ts = q["created_at"]
                r_ts = latest_reply["created_at"]
                if q_ts > r_ts:
                    pending_questions.append(q)
                elif q_ts == r_ts:
                    q_eid = inbox_ev_id.get(q["id"])
                    if q_eid is not None and q_eid > latest_reply["id"]:
                        pending_questions.append(q)

        unread_reply_count = len(unread_replies)
        pending_question_count = len(pending_questions)

        if pending_question_count > 0:
            # Latest pending question is strictly newer than latest reply
            qa_state = "awaiting_reply"
        elif unread_reply_count > 0:
            qa_state = "has_new_reply"
        else:
            qa_state = "none"

        latest_pending_q = pending_questions[-1] if pending_questions else None
        t["qa_state"] = qa_state
        t["unread_reply_count"] = unread_reply_count
        t["latest_reply_id"] = latest_reply["id"] if latest_reply else None
        t["latest_reply_at"] = latest_reply["created_at"] if latest_reply else ""
        t["latest_reply_actor"] = latest_reply["actor"] if latest_reply else ""
        t["latest_reply_title"] = latest_reply["title"] if latest_reply else ""
        t["latest_reply_preview"] = _text_preview(latest_reply["body"]) if latest_reply else ""
        t["pending_question_count"] = pending_question_count
        t["latest_question_id"] = latest_pending_q["id"] if latest_pending_q else None
        t["latest_question_at"] = latest_pending_q["created_at"] if latest_pending_q else ""
        t["latest_question_preview"] = _text_preview(latest_pending_q["message"]) if latest_pending_q else ""
        t["pending_questions"] = [
            {
                "id": q["id"],
                "kind": q["kind"],
                "status": q["status"],
                "message": q["message"],
                "created_at": q["created_at"],
            }
            for q in pending_questions
        ]

    return tasks


def row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "task_id": row["task_id"],
        "actor": row["actor"],
        "kind": row["kind"],
        "title": row["title"],
        "body": row["body"],
        "meta": _json_loads(row["meta_json"], {}),
        "created_at": row["created_at"],
    }


def row_to_commander(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "namespace": row["namespace"],
        "name": row["name"],
        "host": row["host"] if "host" in keys else "",
        "role": row["role"],
        "status": row["status"],
        "current_focus": row["current_focus"],
        "codex_sessions": _json_loads(row["codex_sessions_json"], []),
        "updated_at": row["updated_at"],
    }


def row_to_inbox(row: sqlite3.Row) -> dict[str, Any]:
    d = {
        "id": int(row["id"]),
        "namespace": row["namespace"],
        "status": row["status"],
        "kind": row["kind"],
        "task_id": row["task_id"],
        "choice_code": row["choice_code"],
        "message": row["message"],
        "created_at": row["created_at"],
        "acked_at": row["acked_at"],
        "ack_note": row["ack_note"],
    }
    if "task_title" in row.keys():
        d["task_title"] = row["task_title"] or ""
    if "task_domain" in row.keys():
        d["task_domain"] = row["task_domain"] or ""
    if "task_owner_id" in row.keys():
        d["task_owner_id"] = row["task_owner_id"] or ""
    return d


def row_to_resource(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "host": row["host"],
        "resource": row["resource"],
        "owner_id": row["owner_id"],
        "owner_name": row["owner_name"],
        "task_id": row["task_id"],
        "note": row["note"],
        "updated_at": row["updated_at"],
    }


def ensure_namespace(
    conn: sqlite3.Connection,
    ns_id: str,
    name: str | None = None,
    description: str = "",
    color: str = "#3b82f6",
) -> dict[str, Any]:
    ns_id = (ns_id or "general").strip()
    if not NS_ID_RE.match(ns_id):
        raise ValueError(f"Invalid namespace id: {ns_id!r}")
    row = conn.execute("SELECT * FROM namespaces WHERE id = ?", (ns_id,)).fetchone()
    if row:
        return row_to_namespace(row)
    ts = now_iso()
    display = (name or ns_id.capitalize()).strip()
    conn.execute(
        "INSERT OR IGNORE INTO namespaces (id, name, description, color, created_at) VALUES (?, ?, ?, ?, ?)",
        (ns_id, display, description, color, ts),
    )
    row = conn.execute("SELECT * FROM namespaces WHERE id = ?", (ns_id,)).fetchone()
    return row_to_namespace(row)


def create_or_update_namespace(
    conn: sqlite3.Connection,
    ns_id: str,
    name: str,
    description: str = "",
    color: str = "#3b82f6",
) -> dict[str, Any]:
    ns_id = ns_id.strip()
    if not NS_ID_RE.match(ns_id):
        raise ValueError("Namespace id must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")
    name = name.strip() or ns_id
    color = color.strip() or "#3b82f6"
    row = conn.execute("SELECT * FROM namespaces WHERE id = ?", (ns_id,)).fetchone()
    if row:
        conn.execute(
            "UPDATE namespaces SET name = ?, description = ?, color = ? WHERE id = ?",
            (name, description.strip(), color, ns_id),
        )
    else:
        conn.execute(
            "INSERT INTO namespaces (id, name, description, color, created_at) VALUES (?, ?, ?, ?, ?)",
            (ns_id, name, description.strip(), color, now_iso()),
        )
    return row_to_namespace(conn.execute("SELECT * FROM namespaces WHERE id = ?", (ns_id,)).fetchone())


def list_namespaces(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM namespaces ORDER BY created_at ASC, id ASC").fetchall()
    counts_rows = conn.execute(
        """
        SELECT namespace,
               SUM(CASE WHEN status = 'pending_approval' THEN 1 ELSE 0 END) AS pending_approval,
               SUM(CASE WHEN status = 'blocked' THEN 1 ELSE 0 END) AS blocked,
               SUM(CASE WHEN status = 'in_progress' THEN 1 ELSE 0 END) AS in_progress,
               SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done,
               SUM(CASE WHEN status = 'archived' THEN 1 ELSE 0 END) AS archived,
               COUNT(*) AS total
        FROM tasks
        GROUP BY namespace
        """
    ).fetchall()
    cmap = {r["namespace"]: dict(r) for r in counts_rows}

    unread_rows = conn.execute(
        "SELECT namespace, COUNT(*) AS cnt FROM inbox WHERE status = 'unread' GROUP BY namespace"
    ).fetchall()
    umap = {r["namespace"]: int(r["cnt"]) for r in unread_rows}

    all_tasks = list_tasks(conn)
    qa_map: dict[str, dict[str, int]] = {}
    for t in all_tasks:
        b = qa_map.setdefault(t["namespace"], {"new_replies": 0, "awaiting_reply": 0})
        if t.get("unread_reply_count", 0) > 0:
            b["new_replies"] += 1
        if t.get("qa_state") == "awaiting_reply":
            b["awaiting_reply"] += 1

    out = []
    for r in rows:
        item = row_to_namespace(r)
        c = cmap.get(item["id"], {})
        q = qa_map.get(item["id"], {})
        item["counts"] = {
            "pending_approval": int(c.get("pending_approval") or 0),
            "blocked": int(c.get("blocked") or 0),
            "in_progress": int(c.get("in_progress") or 0),
            "done": int(c.get("done") or 0),
            "archived": int(c.get("archived") or 0),
            "total": int(c.get("total") or 0),
            "unread_inbox": umap.get(item["id"], 0),
            "new_replies": int(q.get("new_replies") or 0),
            "awaiting_reply": int(q.get("awaiting_reply") or 0),
        }
        out.append(item)
    return out


def upsert_task(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    namespace: str | None = None,
    title: str | None = None,
    domain: str | None = None,
    owner_id: str | None = None,
    host: str | None = None,
    workdir: str | None = None,
    exec_mode: str | None = None,
    status: str | None = None,
    priority: int | None = None,
    pinned: bool | None = None,
    codex_sessions: Any = None,
    summary: str | None = None,
    detail_md: str | None = None,
    choices: Any = None,
    links: Any = None,
    actor: str = "chief",
    log_body: str | None = None,
    clear_dispatch: bool = False,
    record_event: bool = True,
) -> dict[str, Any]:
    task_id = task_id.strip()
    if not TASK_ID_RE.match(task_id):
        raise ValueError(f"Invalid task id: {task_id!r}")

    existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    ts = now_iso()

    if existing is None:
        ns = (namespace or "general").strip()
        ensure_namespace(conn, ns)
        final_title = (title or task_id).strip()
        final_domain = (domain or "通用").strip()
        final_owner_id = (
            owner_id.strip() if owner_id is not None and owner_id.strip() else infer_owner_id(final_domain)
        )
        final_host = (host or "").strip()
        final_workdir = (workdir or "").strip()
        final_exec_mode = normalize_exec_mode(exec_mode, final_host)
        final_status = (status or "in_progress").strip()
        if final_status not in VALID_TASK_STATUSES:
            raise ValueError(f"Invalid status: {final_status!r}")
        final_prio = int(priority if priority is not None else 2)
        final_pinned = 1 if pinned else 0
        final_codex = _normalize_str_list(codex_sessions)
        final_summary = (summary or "").strip()
        final_detail_md = (detail_md or "").strip()
        final_choices = _normalize_choices(choices)
        final_links = _normalize_links(links)
        if final_choices and status is None:
            final_status = "pending_approval"

        conn.execute(
            """
            INSERT INTO tasks (
                id, namespace, title, domain, owner_id, host, workdir, exec_mode, status, priority, pinned,
                dispatch_pending, last_decision, codex_sessions_json,
                summary, detail_md, choices_json, links_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                ns,
                final_title,
                final_domain,
                final_owner_id,
                final_host,
                final_workdir,
                final_exec_mode,
                final_status,
                final_prio,
                final_pinned,
                json.dumps(final_codex, ensure_ascii=False),
                final_summary,
                final_detail_md,
                json.dumps(final_choices, ensure_ascii=False),
                json.dumps(final_links, ensure_ascii=False),
                ts,
                ts,
            ),
        )
        if record_event:
            ev_kind = "decision_prompt" if final_choices else "update"
            ev_body = (log_body or final_summary or f"创建任务 {final_title}").strip()
            conn.execute(
                """
                INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    actor,
                    ev_kind,
                    f"创建任务：{final_title}",
                    ev_body,
                    json.dumps({"status": final_status}, ensure_ascii=False),
                    ts,
                ),
            )
    else:
        ns = (namespace or existing["namespace"]).strip()
        ensure_namespace(conn, ns)
        final_title = title.strip() if title is not None else existing["title"]
        final_domain = domain.strip() if domain is not None else existing["domain"]
        existing_owner = existing["owner_id"] if "owner_id" in existing.keys() else ""
        final_owner_id = owner_id.strip() if owner_id is not None else existing_owner
        existing_host = existing["host"] if "host" in existing.keys() else ""
        final_host = host.strip() if host is not None else existing_host
        existing_workdir = existing["workdir"] if "workdir" in existing.keys() else ""
        final_workdir = workdir.strip() if workdir is not None else existing_workdir
        existing_exec_mode = existing["exec_mode"] if "exec_mode" in existing.keys() else ""
        final_exec_mode = normalize_exec_mode(
            exec_mode if exec_mode is not None else existing_exec_mode, final_host
        )
        final_status = status.strip() if status is not None else existing["status"]
        if final_status not in VALID_TASK_STATUSES:
            raise ValueError(f"Invalid status: {final_status!r}")
        final_prio = int(priority) if priority is not None else int(existing["priority"])
        final_pinned = (1 if pinned else 0) if pinned is not None else int(existing["pinned"])
        final_codex = (
            _normalize_str_list(codex_sessions)
            if codex_sessions is not None
            else _json_loads(existing["codex_sessions_json"], [])
        )
        final_summary = summary.strip() if summary is not None else existing["summary"]
        existing_detail = existing["detail_md"] if "detail_md" in existing.keys() else ""
        final_detail_md = detail_md.strip() if detail_md is not None else existing_detail
        final_choices = (
            _normalize_choices(choices)
            if choices is not None
            else _json_loads(existing["choices_json"], [])
        )
        final_links = (
            _normalize_links(links)
            if links is not None
            else _json_loads(existing["links_json"], [])
        )
        dispatch_pending = 0 if clear_dispatch else int(existing["dispatch_pending"])
        last_decision = "" if (final_choices or final_status in ("done", "archived")) else existing["last_decision"]
        if final_status == "pending_approval":
            dispatch_pending = 0

        conn.execute(
            """
            UPDATE tasks
            SET namespace = ?, title = ?, domain = ?, owner_id = ?, host = ?, workdir = ?, exec_mode = ?, status = ?, priority = ?, pinned = ?,
                dispatch_pending = ?, last_decision = ?, codex_sessions_json = ?,
                summary = ?, detail_md = ?, choices_json = ?, links_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                ns,
                final_title,
                final_domain,
                final_owner_id,
                final_host,
                final_workdir,
                final_exec_mode,
                final_status,
                final_prio,
                final_pinned,
                dispatch_pending,
                last_decision,
                json.dumps(final_codex, ensure_ascii=False),
                final_summary,
                final_detail_md,
                json.dumps(final_choices, ensure_ascii=False),
                json.dumps(final_links, ensure_ascii=False),
                ts,
                task_id,
            ),
        )
        detail_changed = detail_md is not None and final_detail_md != existing_detail
        if record_event and (log_body or status != existing["status"] or summary != existing["summary"] or detail_changed):
            ev_body = (log_body or (summary if summary != existing["summary"] else None) or ("更新完整汇报（Markdown 报告）" if detail_changed else f"状态更新为 {final_status}")).strip()
            conn.execute(
                """
                INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    actor,
                    "update",
                    f"更新：{final_status}",
                    ev_body,
                    json.dumps({"status": final_status}, ensure_ascii=False),
                    ts,
                ),
            )

    return get_task(conn, task_id)  # type: ignore[return-value]


def resolve_task_target_host(conn: sqlite3.Connection, task: Any) -> str:
    """Resolve the execution host for a task, falling back to its commander's bound host."""
    if not task:
        return ""
    raw_host = str((task["host"] if isinstance(task, sqlite3.Row) else task.get("host")) or "").strip()
    if raw_host:
        return raw_host
    owner_id = str((task["owner_id"] if isinstance(task, sqlite3.Row) else task.get("owner_id")) or "").strip()
    if owner_id:
        row = conn.execute("SELECT host FROM commanders WHERE id = ?", (owner_id,)).fetchone()
        if row and row["host"]:
            return str(row["host"]).strip()
    return ""


def hosts_with_pending_work(conn: sqlite3.Connection) -> set[str]:
    """Return host IDs that currently have unread inbox items, unread bus events, or dispatch_pending tasks."""
    hosts: set[str] = set()
    rows_inb = conn.execute(
        """
        SELECT COALESCE(NULLIF(t.host, ''), c.host, '') AS h
        FROM inbox i
        LEFT JOIN tasks t ON t.id = i.task_id
        LEFT JOIN commanders c ON c.id = t.owner_id
        WHERE i.status = 'unread'
        """
    ).fetchall()
    for r in rows_inb:
        if r["h"]:
            hosts.add(str(r["h"]).strip())

    rows_bus = conn.execute(
        """
        SELECT COALESCE(c.host, NULLIF(t.host, ''), '') AS h
        FROM agent_events e
        LEFT JOIN commanders c ON c.id = e.target_owner
        LEFT JOIN tasks t ON t.id = e.task_id
        WHERE e.status = 'unread'
        """
    ).fetchall()
    for r in rows_bus:
        if r["h"]:
            hosts.add(str(r["h"]).strip())

    rows_pend = conn.execute(
        """
        SELECT COALESCE(NULLIF(t.host, ''), c.host, '') AS h
        FROM tasks t
        LEFT JOIN commanders c ON c.id = t.owner_id
        WHERE t.dispatch_pending = 1 AND t.status NOT IN ('done', 'archived')
        """
    ).fetchall()
    for r in rows_pend:
        if r["h"]:
            hosts.add(str(r["h"]).strip())
    return hosts


def assign_task(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    owner_id: str,
    domain: str | None = None,
    host: str | None = None,
    workdir: str | None = None,
    note: str = "",
    actor: str = "chief",
    wake_bus: bool = True,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    new_owner = (owner_id or "").strip()
    if not new_owner:
        raise ValueError("owner_id cannot be empty")

    old_owner = row["owner_id"] if "owner_id" in row.keys() else ""
    old_domain = row["domain"] or ""
    old_host = row["host"] if "host" in row.keys() else ""
    old_workdir = row["workdir"] if "workdir" in row.keys() else ""
    old_exec_mode = row["exec_mode"] if "exec_mode" in row.keys() else ""

    cmdr = conn.execute("SELECT name, host FROM commanders WHERE id = ?", (new_owner,)).fetchone()
    if domain is not None and domain.strip():
        new_domain = domain.strip()
    elif cmdr and cmdr["name"]:
        new_domain = str(cmdr["name"]).strip()
    elif new_owner in OWNER_ID_TO_DOMAIN:
        new_domain = OWNER_ID_TO_DOMAIN[new_owner]
    else:
        new_domain = old_domain

    if host is not None and host.strip():
        new_host = host.strip()
    elif cmdr and cmdr["host"]:
        new_host = str(cmdr["host"]).strip()
    else:
        new_host = old_host

    if workdir is not None:
        new_workdir = workdir.strip()
    elif new_host != old_host:
        new_workdir = ""
    else:
        new_workdir = old_workdir

    new_exec_mode = normalize_exec_mode(None if new_host != old_host else old_exec_mode, new_host)
    new_status = "in_progress" if row["status"] in ("done", "archived") else row["status"]

    ts = now_iso()
    conn.execute(
        """
        UPDATE tasks
        SET owner_id = ?, domain = ?, host = ?, workdir = ?, exec_mode = ?,
            status = ?, dispatch_pending = 1, updated_at = ?
        WHERE id = ?
        """,
        (new_owner, new_domain, new_host, new_workdir, new_exec_mode, new_status, ts, task_id),
    )
    ev_title = f"任务交接：{old_owner or '未指派'} → {new_owner}"
    host_tag = f" · 节点 `{new_host}`" if new_host else ""
    ev_body = f"负责人变更：`{old_owner or '未指派'}` → **`{new_owner}`**（领域：{new_domain}{host_tag}）"
    if note.strip():
        ev_body += f"\n\n交接说明：{note.strip()}"
    conn.execute(
        """
        INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
        VALUES (?, ?, 'update', ?, ?, ?, ?)
        """,
        (
            task_id,
            (actor or "chief").strip(),
            ev_title,
            ev_body,
            json.dumps(
                {
                    "from_owner": old_owner,
                    "to_owner": new_owner,
                    "from_domain": old_domain,
                    "to_domain": new_domain,
                    "from_host": old_host,
                    "to_host": new_host,
                },
                ensure_ascii=False,
            ),
            ts,
        ),
    )
    if wake_bus:
        summary_msg = f"请接管任务 [{task_id}] {row['title']}"
        if note.strip():
            summary_msg += f"（{note.strip()[:160]}）"
        push_agent_event(
            conn,
            target_owner=new_owner,
            kind="dispatch",
            source=(actor or "chief").strip(),
            task_id=task_id,
            summary=summary_msg,
            payload={"from_owner": old_owner, "host": new_host, "workdir": new_workdir},
            fingerprint=f"assign:{task_id}:{new_owner}:{ts}",
            dedupe_sec=0,
        )
    conn.commit()
    return get_task(conn, task_id)  # type: ignore[return-value]


def takeover_task(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    owner_id: str | None = None,
    host: str | None = None,
    workdir: str | None = None,
    note: str = "",
    actor: str = "User",
) -> dict[str, Any]:
    """Explicitly wake or reassign a commander to take over a task immediately."""
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")

    old_owner = (row["owner_id"] or "").strip()
    old_host = (row["host"] or "").strip()
    req_owner = (owner_id or "").strip()
    req_host = (host or "").strip()

    target_owner = req_owner
    if not target_owner and req_host:
        c_by_host = conn.execute(
            "SELECT id FROM commanders WHERE host = ? ORDER BY rowid ASC LIMIT 1", (req_host,)
        ).fetchone()
        if c_by_host:
            target_owner = str(c_by_host["id"]).strip()
    if not target_owner:
        target_owner = old_owner
    if not target_owner and old_host:
        c_by_old_host = conn.execute(
            "SELECT id FROM commanders WHERE host = ? ORDER BY rowid ASC LIMIT 1", (old_host,)
        ).fetchone()
        if c_by_old_host:
            target_owner = str(c_by_old_host["id"]).strip()
    if not target_owner:
        target_owner = infer_owner_id(row["domain"] or "")

    if target_owner != old_owner or (req_host and req_host != old_host):
        task = assign_task(
            conn,
            task_id=task_id,
            owner_id=target_owner,
            host=req_host or None,
            workdir=workdir,
            note=note,
            actor=actor,
            wake_bus=True,
        )
        return {"task": task, "reassigned": True, "target_owner": target_owner}

    target_host = resolve_task_target_host(conn, row)
    new_status = "in_progress" if row["status"] in ("done", "archived") else row["status"]
    ts = now_iso()
    conn.execute(
        "UPDATE tasks SET owner_id = ?, host = ?, status = ?, dispatch_pending = 1, updated_at = ? WHERE id = ?",
        (target_owner, target_host or old_host, new_status, ts, task_id),
    )

    latest_q = conn.execute(
        """
        SELECT id, status, message FROM inbox
        WHERE task_id = ? AND kind IN ('comment', 'question', 'new_question', 'approval')
        ORDER BY CASE WHEN status = 'unread' THEN 0 ELSE 1 END, id DESC
        LIMIT 1
        """,
        (task_id,),
    ).fetchone()
    q_hint = f"｜最新消息：{_text_preview(latest_q['message'], limit=140)}" if latest_q else ""
    extra_note = f"｜说明：{note.strip()[:140]}" if note.strip() else ""
    bus_ev = push_agent_event(
        conn,
        target_owner=target_owner,
        kind="dispatch",
        source=(actor or "User").strip(),
        task_id=task_id,
        summary=f"用户触发任务接管/唤醒 [{task_id}] {row['title']}{extra_note}{q_hint}",
        payload={"takeover": True, "host": target_host},
        fingerprint=f"takeover:{task_id}:{ts}",
        dedupe_sec=0,
    )
    if note.strip() or row["status"] != new_status:
        conn.execute(
            """
            INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
            VALUES (?, ?, 'update', '触发总管唤醒接单', ?, ?, ?)
            """,
            (
                task_id,
                (actor or "User").strip(),
                note.strip() or f"已通知 `{target_owner}` 立即接管跟进（状态：{new_status}）",
                json.dumps({"owner_id": target_owner, "host": target_host}, ensure_ascii=False),
                ts,
            ),
        )
    conn.commit()
    return {"task": get_task(conn, task_id), "reassigned": False, "target_owner": target_owner, "bus_event": bus_ev}


def log_task_event(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    actor: str,
    kind: str,
    body: str,
    title: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if kind not in VALID_EVENT_KINDS:
        raise ValueError(f"Invalid event kind: {kind!r}")
    row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    ts = now_iso()
    cur = conn.execute(
        """
        INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id,
            actor.strip(),
            kind,
            title.strip(),
            body.strip(),
            json.dumps(meta or {}, ensure_ascii=False),
            ts,
        ),
    )
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ts, task_id))
    ev_row = conn.execute("SELECT * FROM task_events WHERE id = ?", (cur.lastrowid,)).fetchone()
    return row_to_event(ev_row)


def publish_task_choices(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    choices: Any,
    actor: str = "chief",
    prompt: str = "",
    summary: str | None = None,
    detail_md: str | None = None,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    norm_choices = _normalize_choices(choices)
    if not norm_choices:
        raise ValueError("Choices list cannot be empty")
    ts = now_iso()
    new_summary = summary.strip() if summary is not None else row["summary"]
    existing_detail = row["detail_md"] if "detail_md" in row.keys() else ""
    new_detail_md = detail_md.strip() if detail_md is not None else existing_detail
    conn.execute(
        """
        UPDATE tasks
        SET status = 'pending_approval',
            dispatch_pending = 0,
            last_decision = '',
            choices_json = ?,
            summary = ?,
            detail_md = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (json.dumps(norm_choices, ensure_ascii=False), new_summary, new_detail_md, ts, task_id),
    )
    codes_str = " / ".join(
        f"{c['code']}{'（推荐）' if c['recommended'] else ''}" for c in norm_choices
    )
    body = (prompt or f"挂出待拍板选项：{codes_str}").strip()
    conn.execute(
        """
        INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
        VALUES (?, ?, 'decision_prompt', '请求用户拍板', ?, ?, ?)
        """,
        (
            task_id,
            actor,
            body,
            json.dumps({"choices": norm_choices}, ensure_ascii=False),
            ts,
        ),
    )
    return get_task(conn, task_id)  # type: ignore[return-value]


def get_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        return None
    task = row_to_task(row)
    _attach_qa_states(conn, [task])
    return task


def get_task_events(conn: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM task_events WHERE task_id = ? ORDER BY id ASC", (task_id,)
    ).fetchall()
    return [row_to_event(r) for r in rows]


def list_tasks(
    conn: sqlite3.Connection,
    *,
    namespace: str | None = None,
    status: str | None = None,
    domain: str | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if namespace and namespace != "all":
        clauses.append("namespace = ?")
        params.append(namespace)
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    if domain and domain != "all":
        clauses.append("domain = ?")
        params.append(domain)
    if owner_id and owner_id != "all":
        clauses.append("owner_id = ?")
        params.append(owner_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM tasks {where} ORDER BY pinned DESC, priority ASC, updated_at DESC",
        params,
    ).fetchall()
    tasks = [row_to_task(r) for r in rows]
    return _attach_qa_states(conn, tasks)


def set_commander(
    conn: sqlite3.Connection,
    *,
    commander_id: str,
    namespace: str = "general",
    name: str | None = None,
    host: str | None = None,
    role: str | None = None,
    status: str | None = None,
    current_focus: str | None = None,
    codex_sessions: Any = None,
) -> dict[str, Any]:
    cid = commander_id.strip()
    ns = (namespace or "general").strip()
    ensure_namespace(conn, ns)
    existing = conn.execute("SELECT * FROM commanders WHERE id = ?", (cid,)).fetchone()
    ts = now_iso()
    if existing is None:
        st = (status or "active").strip()
        if st not in VALID_COMMANDER_STATUSES:
            raise ValueError(f"Invalid commander status: {st!r}")
        conn.execute(
            """
            INSERT INTO commanders (id, namespace, name, host, role, status, current_focus, codex_sessions_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                ns,
                (name or cid).strip(),
                (host or "").strip(),
                (role or "").strip(),
                st,
                (current_focus or "").strip(),
                json.dumps(_normalize_str_list(codex_sessions), ensure_ascii=False),
                ts,
            ),
        )
    else:
        st = (status or existing["status"]).strip()
        if st not in VALID_COMMANDER_STATUSES:
            raise ValueError(f"Invalid commander status: {st!r}")
        final_codex = (
            _normalize_str_list(codex_sessions)
            if codex_sessions is not None
            else _json_loads(existing["codex_sessions_json"], [])
        )
        ex_host = existing["host"] if "host" in existing.keys() else ""
        conn.execute(
            """
            UPDATE commanders
            SET namespace = ?, name = ?, host = ?, role = ?, status = ?, current_focus = ?,
                codex_sessions_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                ns if namespace else existing["namespace"],
                name.strip() if name is not None else existing["name"],
                host.strip() if host is not None else ex_host,
                role.strip() if role is not None else existing["role"],
                st,
                current_focus.strip() if current_focus is not None else existing["current_focus"],
                json.dumps(final_codex, ensure_ascii=False),
                ts,
                cid,
            ),
        )
    row = conn.execute("SELECT * FROM commanders WHERE id = ?", (cid,)).fetchone()
    return row_to_commander(row)


def list_commanders(
    conn: sqlite3.Connection, *, namespace: str | None = None
) -> list[dict[str, Any]]:
    if namespace and namespace != "all":
        rows = conn.execute(
            "SELECT * FROM commanders WHERE namespace = ? ORDER BY rowid ASC", (namespace,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM commanders ORDER BY rowid ASC").fetchall()
    return [row_to_commander(r) for r in rows]


def approve_task(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    choice_code: str,
    comment: str = "",
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    code = choice_code.strip()
    if not code:
        raise ValueError("choice_code cannot be empty")
    choices = _json_loads(row["choices_json"], [])
    matched_label = ""
    for c in choices:
        if c.get("code") == code:
            matched_label = c.get("label", "")
            break

    ts = now_iso()
    msg = comment.strip()
    inbox_msg = f"[{code}] {matched_label}".strip()
    if msg:
        inbox_msg = f"{inbox_msg}\n补充说明：{msg}" if inbox_msg else msg

    cur = conn.execute(
        """
        INSERT INTO inbox (namespace, status, kind, task_id, choice_code, message, created_at)
        VALUES (?, 'unread', 'approval', ?, ?, ?, ?)
        """,
        (row["namespace"], task_id, code, inbox_msg, ts),
    )
    ev_body = f"选择方案 **`{code}`**" + (f"（{matched_label}）" if matched_label else "")
    if msg:
        ev_body += f"\n\n补充说明：{msg}"
    conn.execute(
        """
        INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
        VALUES (?, 'User', 'approval', ?, ?, ?, ?)
        """,
        (
            task_id,
            f"用户拍板：{code}",
            ev_body,
            json.dumps(
                {"choice_code": code, "choice_label": matched_label, "comment": msg},
                ensure_ascii=False,
            ),
            ts,
        ),
    )
    conn.execute(
        """
        UPDATE tasks
        SET status = 'in_progress',
            dispatch_pending = 1,
            last_decision = ?,
            choices_json = '[]',
            updated_at = ?
        WHERE id = ?
        """,
        (code, ts, task_id),
    )
    return {
        "task": get_task(conn, task_id),
        "inbox_id": int(cur.lastrowid),
    }


def comment_task(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    comment: str,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    msg = comment.strip()
    if not msg:
        raise ValueError("comment cannot be empty")
    ts = now_iso()
    cur_inbox = conn.execute(
        """
        INSERT INTO inbox (namespace, status, kind, task_id, choice_code, message, created_at)
        VALUES (?, 'unread', 'comment', ?, '', ?, ?)
        """,
        (row["namespace"], task_id, msg, ts),
    )
    inbox_id = int(cur_inbox.lastrowid)
    cur_ev = conn.execute(
        """
        INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
        VALUES (?, 'User', 'comment', '用户评论 / 追问', ?, ?, ?)
        """,
        (task_id, msg, json.dumps({"inbox_id": inbox_id}, ensure_ascii=False), ts),
    )
    # Re-open completed/archived tasks on follow-up and ensure owner_id & dispatch_pending are active
    cur_owner = (row["owner_id"] or "").strip()
    cur_host = (row["host"] or "").strip()
    if not cur_owner and cur_host:
        c_row = conn.execute(
            "SELECT id FROM commanders WHERE host = ? ORDER BY rowid ASC LIMIT 1", (cur_host,)
        ).fetchone()
        if c_row:
            cur_owner = str(c_row["id"]).strip()
    new_status = "in_progress" if row["status"] in ("done", "archived") else row["status"]
    conn.execute(
        "UPDATE tasks SET owner_id = ?, status = ?, dispatch_pending = 1, updated_at = ? WHERE id = ?",
        (cur_owner, new_status, ts, task_id),
    )
    conn.commit()
    ev_row = conn.execute("SELECT * FROM task_events WHERE id = ?", (cur_ev.lastrowid,)).fetchone()
    return {
        "task": get_task(conn, task_id),
        "event": row_to_event(ev_row),
        "inbox_id": inbox_id,
    }


def reply_task(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    actor: str = "chief",
    body: str,
    title: str = "",
    reply_to_inbox_id: int | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Post a formal Markdown reply (kind='reply') to a user's question/comment on a task."""
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    clean_body = body.strip()
    if not clean_body:
        raise ValueError("reply body cannot be empty")
    clean_actor = (actor or "chief").strip()
    clean_title = (title or "回复用户追问").strip()

    ev_meta: dict[str, Any] = dict(meta or {})
    target_inbox = None
    if reply_to_inbox_id is not None:
        target_inbox = conn.execute(
            "SELECT * FROM inbox WHERE id = ?", (int(reply_to_inbox_id),)
        ).fetchone()
        ev_meta["reply_to_inbox_id"] = int(reply_to_inbox_id)
    else:
        # Prefer latest unread user question/comment on this task, else latest question/comment overall
        target_inbox = conn.execute(
            """
            SELECT * FROM inbox
            WHERE task_id = ? AND kind IN ('comment', 'question', 'new_question')
            ORDER BY CASE WHEN status = 'unread' THEN 0 ELSE 1 END, id DESC
            LIMIT 1
            """,
            (task_id,),
        ).fetchone()
        if target_inbox:
            ev_meta["reply_to_inbox_id"] = int(target_inbox["id"])

    if target_inbox and "question_excerpt" not in ev_meta:
        ev_meta["question_excerpt"] = _text_preview(target_inbox["message"], limit=220)

    ts = now_iso()
    cur = conn.execute(
        """
        INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
        VALUES (?, ?, 'reply', ?, ?, ?, ?)
        """,
        (
            task_id,
            clean_actor,
            clean_title,
            clean_body,
            json.dumps(ev_meta, ensure_ascii=False),
            ts,
        ),
    )
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ts, task_id))
    ev_row = conn.execute("SELECT * FROM task_events WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {
        "task": get_task(conn, task_id),
        "event": row_to_event(ev_row),
    }


def mark_replies_read(conn: sqlite3.Connection, *, task_id: str) -> dict[str, Any]:
    """Mark all existing reply events on a task as read by the user."""
    row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    max_reply_id = int(
        conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS mid FROM task_events WHERE task_id = ? AND kind = 'reply'",
            (task_id,),
        ).fetchone()["mid"]
    )
    ts = now_iso()
    conn.execute(
        "UPDATE tasks SET user_seen_reply_at = ?, user_seen_reply_id = ? WHERE id = ?",
        (ts, max_reply_id, task_id),
    )
    return get_task(conn, task_id)  # type: ignore[return-value]


def create_question(
    conn: sqlite3.Connection,
    *,
    title: str,
    namespace: str = "general",
    domain: str = "顶层总管",
    body: str = "",
    priority: int = 1,
    owner_id: str = "",
    host: str = "",
    workdir: str = "",
    exec_mode: str = "",
) -> dict[str, Any]:
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("title cannot be empty")
    ns = (namespace or "general").strip()
    ensure_namespace(conn, ns)
    clean_domain = (domain or "顶层总管").strip()
    clean_body = (body or clean_title).strip()
    clean_owner = (owner_id or "").strip()
    clean_host = (host or "").strip()
    clean_workdir = (workdir or "").strip()
    final_exec_mode = normalize_exec_mode(exec_mode, clean_host)
    prio = max(1, min(3, int(priority)))

    if clean_host and not clean_owner:
        cmdr = conn.execute(
            "SELECT id, name FROM commanders WHERE host = ? ORDER BY rowid ASC LIMIT 1",
            (clean_host,),
        ).fetchone()
        if cmdr:
            clean_owner = str(cmdr["id"])
            if clean_domain in ("顶层总管", "通用", ""):
                clean_domain = str(cmdr["name"])
        else:
            slug = clean_host.lower().replace("_", "-")
            clean_owner = "fleet-commander" if slug == "fleet-root" else f"{slug}-commander"
            if clean_domain in ("顶层总管", "通用", ""):
                clean_domain = f"{clean_host} 总管"

    # Generate clean unique ASK-NNN ID
    existing_ids = {
        r["id"]
        for r in conn.execute("SELECT id FROM tasks WHERE id LIKE 'ASK-%'").fetchall()
    }
    seq = 1
    while f"ASK-{seq:03d}" in existing_ids:
        seq += 1
    new_id = f"ASK-{seq:03d}"

    ts = now_iso()
    summary_line = clean_body.splitlines()[0][:240] if clean_body else clean_title
    detail_text = clean_body if ("\n" in clean_body or len(clean_body) > 200) else ""
    conn.execute(
        """
        INSERT INTO tasks (
            id, namespace, title, domain, owner_id, host, workdir, exec_mode, status, priority, pinned,
            dispatch_pending, last_decision, codex_sessions_json,
            summary, detail_md, choices_json, links_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_progress', ?, 1, 1, 'NEW_QUESTION', '[]', ?, ?, '[]', '[]', ?, ?)
        """,
        (new_id, ns, clean_title, clean_domain, clean_owner, clean_host, clean_workdir, final_exec_mode, prio, summary_line, detail_text, ts, ts),
    )
    if final_exec_mode == "claude_only":
        mode_directive = "独立 Claude Code 模式 (claude_only · 没有 AGY 总管，机主直接和你对话)"
    elif final_exec_mode == "agy_only":
        mode_directive = "单 AGY 模式 (agy_only · 不调用 Codex，请 AGY 总管直接独立完成阅读、修改与验证)"
    else:
        mode_directive = "AGY 指挥 Codex 模式 (agy_codex · 请 AGY 总管负责统筹拆解与把关，调遣本机 Codex 执行编码/实验)"
    meta_parts = []
    if clean_host:
        meta_parts.append(f"目标机器: {clean_host}")
    if clean_workdir:
        meta_parts.append(f"目录: {clean_workdir}")
    meta_parts.append(f"协作模式: {mode_directive}")
    meta_prefix = f"[{' | '.join(meta_parts)}]\n"
    cur_inbox = conn.execute(
        """
        INSERT INTO inbox (namespace, status, kind, task_id, choice_code, message, created_at)
        VALUES (?, 'unread', 'new_question', ?, '', ?, ?)
        """,
        (ns, new_id, f"{meta_prefix}{clean_title}\n{clean_body}", ts),
    )
    inbox_id = int(cur_inbox.lastrowid)
    conn.execute(
        """
        INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
        VALUES (?, 'User', 'question', ?, ?, ?, ?)
        """,
        (
            new_id,
            f"用户发起新问题：{clean_title}",
            clean_body,
            json.dumps(
                {
                    "namespace": ns,
                    "domain": clean_domain,
                    "priority": prio,
                    "exec_mode": final_exec_mode,
                    "inbox_id": inbox_id,
                },
                ensure_ascii=False,
            ),
            ts,
        ),
    )
    return {
        "task": get_task(conn, new_id),
        "inbox_id": inbox_id,
    }


def update_task_status_light(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    status: str | None = None,
    pinned: bool | None = None,
    actor: str = "User",
    note: str = "",
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    new_status = status.strip() if status is not None else row["status"]
    if new_status not in VALID_TASK_STATUSES:
        raise ValueError(f"Invalid status: {new_status!r}")
    new_pinned = (1 if pinned else 0) if pinned is not None else (0 if new_status == "archived" else int(row["pinned"]))
    ts = now_iso()
    dispatch_pending = 0 if new_status in ("done", "archived") else int(row["dispatch_pending"])
    conn.execute(
        "UPDATE tasks SET status = ?, pinned = ?, dispatch_pending = ?, updated_at = ? WHERE id = ?",
        (new_status, new_pinned, dispatch_pending, ts, task_id),
    )
    if new_status == "archived":
        conn.execute(
            "UPDATE inbox SET status = 'dismissed', acked_at = ?, ack_note = ? WHERE task_id = ? AND status IN ('unread', 'acked')",
            (ts, "task archived", task_id),
        )
    elif new_status == "done":
        conn.execute(
            "UPDATE inbox SET status = 'acked', acked_at = ?, ack_note = ? WHERE task_id = ? AND status = 'unread'",
            (ts, "task marked done", task_id),
        )
    if status is not None and new_status != row["status"]:
        conn.execute(
            """
            INSERT INTO task_events (task_id, actor, kind, title, body, meta_json, created_at)
            VALUES (?, ?, 'update', ?, ?, ?, ?)
            """,
            (
                task_id,
                actor,
                f"状态变更为 {new_status}",
                note.strip() or f"{row['status']} → {new_status}",
                json.dumps({"from": row["status"], "to": new_status}, ensure_ascii=False),
                ts,
            ),
        )
    conn.commit()
    return get_task(conn, task_id)  # type: ignore[return-value]


def clear_task_pending(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    inbox_id: int | None = None,
    note: str = "用户手动结束追问",
) -> dict[str, Any]:
    row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(f"Task not found: {task_id}")
    ts = now_iso()
    if inbox_id is not None:
        conn.execute(
            "UPDATE inbox SET status = 'dismissed', acked_at = ?, ack_note = ? WHERE id = ? AND task_id = ? AND status IN ('unread', 'acked')",
            (ts, note, int(inbox_id), task_id),
        )
    else:
        conn.execute(
            "UPDATE inbox SET status = 'dismissed', acked_at = ?, ack_note = ? WHERE task_id = ? AND status IN ('unread', 'acked')",
            (ts, note, task_id),
        )
    rem = conn.execute(
        "SELECT COUNT(*) AS n FROM inbox WHERE task_id = ? AND status = 'unread'", (task_id,)
    ).fetchone()["n"]
    if rem == 0:
        conn.execute(
            "UPDATE tasks SET dispatch_pending = 0, updated_at = ? WHERE id = ?",
            (ts, task_id),
        )
    conn.commit()
    return get_task(conn, task_id)  # type: ignore[return-value]


def delete_task(conn: sqlite3.Connection, task_id: str) -> dict[str, Any]:
    tid = (task_id or "").strip()
    existing = get_task(conn, tid)
    if not existing:
        raise KeyError(f"Task not found: {tid}")
    conn.execute("DELETE FROM inbox WHERE task_id = ?", (tid,))
    conn.execute("DELETE FROM task_events WHERE task_id = ?", (tid,))
    conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    conn.commit()
    return existing


def list_inbox(
    conn: sqlite3.Connection,
    *,
    namespace: str | None = None,
    unread_only: bool = False,
    owner: str | None = None,
    include_unassigned: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if namespace and namespace != "all":
        clauses.append("i.namespace = ?")
        params.append(namespace)
    if unread_only:
        clauses.append("i.status = 'unread'")
    clean_owner = (owner or "").strip()
    if clean_owner and clean_owner != "all":
        assigned_expr = "(i.kind != 'new_task' AND COALESCE(i.task_id, '') != '' AND COALESCE(t.owner_id, '') = ?)"
        unassigned_expr = "(i.kind = 'new_task' OR COALESCE(i.task_id, '') = '' OR COALESCE(t.owner_id, '') = '')"
        if include_unassigned:
            clauses.append(f"({assigned_expr} OR {unassigned_expr})")
            params.append(clean_owner)
        else:
            clauses.append(assigned_expr)
            params.append(clean_owner)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT i.*, t.title AS task_title, t.domain AS task_domain, t.owner_id AS task_owner_id
        FROM inbox i
        LEFT JOIN tasks t ON t.id = i.task_id
        {where}
        ORDER BY i.id ASC
        """,
        params,
    ).fetchall()
    return [row_to_inbox(r) for r in rows]


def ack_inbox(
    conn: sqlite3.Connection,
    *,
    inbox_id: int | None = None,
    ack_all: bool = False,
    namespace: str | None = None,
    note: str = "",
    clear_dispatch: bool = True,
) -> list[dict[str, Any]]:
    ts = now_iso()
    clean_note = note.strip()
    if ack_all:
        if namespace and namespace != "all":
            rows = conn.execute(
                "SELECT * FROM inbox WHERE status = 'unread' AND namespace = ?", (namespace,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM inbox WHERE status = 'unread'").fetchall()
    else:
        if inbox_id is None:
            raise ValueError("inbox_id or ack_all required")
        rows = conn.execute("SELECT * FROM inbox WHERE id = ?", (inbox_id,)).fetchall()
        if not rows:
            raise KeyError(f"Inbox item not found: {inbox_id}")

    acked_ids = [int(r["id"]) for r in rows]
    task_ids = {r["task_id"] for r in rows if r["task_id"]}
    for iid in acked_ids:
        conn.execute(
            "UPDATE inbox SET status = 'acked', acked_at = ?, ack_note = ? WHERE id = ?",
            (ts, clean_note, iid),
        )
    if clear_dispatch:
        for tid in task_ids:
            # Only clear dispatch_pending if no remaining unread inbox items for this task
            rem = conn.execute(
                "SELECT COUNT(*) AS cnt FROM inbox WHERE task_id = ? AND status = 'unread'",
                (tid,),
            ).fetchone()["cnt"]
            if int(rem) == 0:
                conn.execute("UPDATE tasks SET dispatch_pending = 0 WHERE id = ?", (tid,))
    if not acked_ids:
        return []
    placeholders = ",".join("?" for _ in acked_ids)
    out_rows = conn.execute(
        f"""
        SELECT i.*, t.title AS task_title, t.domain AS task_domain, t.owner_id AS task_owner_id
        FROM inbox i LEFT JOIN tasks t ON t.id = i.task_id
        WHERE i.id IN ({placeholders})
        ORDER BY i.id ASC
        """,
        acked_ids,
    ).fetchall()
    return [row_to_inbox(r) for r in out_rows]


def set_resource(
    conn: sqlite3.Connection,
    *,
    resource_id: str,
    host: str,
    resource: str,
    owner_id: str,
    owner_name: str | None = None,
    task_id: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Upsert an advisory (non-exclusive) compute resource announcement."""
    rid = (resource_id or "").strip()
    if not RESOURCE_ID_RE.match(rid):
        raise ValueError(f"Invalid resource id: {rid!r}")
    clean_host = (host or "").strip()
    clean_res = (resource or "").strip()
    clean_owner = (owner_id or "").strip()
    if not clean_host or not clean_res or not clean_owner:
        raise ValueError("host, resource, and owner_id are required")

    resolved_name = (owner_name or "").strip()
    if not resolved_name:
        cmdr = conn.execute("SELECT name FROM commanders WHERE id = ?", (clean_owner,)).fetchone()
        if cmdr and cmdr["name"]:
            resolved_name = str(cmdr["name"]).strip()
        else:
            resolved_name = OWNER_ID_TO_DOMAIN.get(clean_owner, clean_owner)

    ts = now_iso()
    conn.execute(
        """
        INSERT INTO resources (id, host, resource, owner_id, owner_name, task_id, note, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            host = excluded.host,
            resource = excluded.resource,
            owner_id = excluded.owner_id,
            owner_name = excluded.owner_name,
            task_id = excluded.task_id,
            note = excluded.note,
            updated_at = excluded.updated_at
        """,
        (
            rid,
            clean_host,
            clean_res,
            clean_owner,
            resolved_name,
            (task_id or "").strip(),
            (note or "").strip(),
            ts,
        ),
    )
    row = conn.execute("SELECT * FROM resources WHERE id = ?", (rid,)).fetchone()
    return row_to_resource(row)


def list_resources(
    conn: sqlite3.Connection,
    *,
    host: str | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if host and host != "all":
        clauses.append("host = ?")
        params.append(host)
    if owner_id and owner_id != "all":
        clauses.append("owner_id = ?")
        params.append(owner_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM resources {where} ORDER BY host ASC, id ASC",
        params,
    ).fetchall()
    return [row_to_resource(r) for r in rows]


def delete_resource(conn: sqlite3.Connection, resource_id: str) -> dict[str, Any]:
    rid = (resource_id or "").strip()
    row = conn.execute("SELECT * FROM resources WHERE id = ?", (rid,)).fetchone()
    if not row:
        raise KeyError(f"Resource not found: {rid}")
    deleted = row_to_resource(row)
    conn.execute("DELETE FROM resources WHERE id = ?", (rid,))
    return deleted


def list_timeline(
    conn: sqlite3.Connection,
    *,
    namespace: str | None = None,
    hours: int | None = None,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Paginated global/namespace task event timeline (newest first)."""
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))
    clauses: list[str] = []
    params: list[Any] = []
    if hours is not None and int(hours) > 0:
        h = max(1, min(8760, int(hours)))
        cutoff = (datetime.now(TZ_UTC) - timedelta(hours=h)).isoformat(timespec="seconds")
        clauses.append("e.created_at >= ?")
        params.append(cutoff)
    if namespace and namespace != "all":
        clauses.append("t.namespace = ?")
        params.append(namespace)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    total = int(
        conn.execute(
            f"SELECT COUNT(*) AS cnt FROM task_events e JOIN tasks t ON t.id = e.task_id {where}",
            params,
        ).fetchone()["cnt"]
    )
    rows = conn.execute(
        f"""
        SELECT e.*, t.title AS task_title, t.domain AS task_domain,
               t.namespace AS task_namespace, t.status AS task_status,
               t.owner_id AS task_owner_id
        FROM task_events e
        JOIN tasks t ON t.id = e.task_id
        {where}
        ORDER BY e.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, lim, off],
    ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        item = row_to_event(r)
        item["task_title"] = r["task_title"]
        item["task_domain"] = r["task_domain"]
        item["task_namespace"] = r["task_namespace"]
        item["task_status"] = r["task_status"]
        item["task_owner_id"] = r["task_owner_id"] if "task_owner_id" in r.keys() else ""
        items.append(item)
    return {
        "items": items,
        "total": total,
        "limit": lim,
        "offset": off,
        "has_more": (off + len(items)) < total,
    }


def get_digest(
    conn: sqlite3.Connection,
    *,
    namespace: str | None = None,
    hours: int = 24,
    limit_events: int = 30,
) -> dict[str, Any]:
    """Aggregate pending decisions, recent events, updated tasks, and commander status for morning digest."""
    raw_h = int(hours)
    h = 0 if raw_h <= 0 else max(1, min(8760, raw_h))
    cutoff = (
        (datetime.now(TZ_UTC) - timedelta(hours=h)).isoformat(timespec="seconds")
        if h > 0
        else ""
    )

    tasks = list_tasks(conn, namespace=namespace)
    pending_tasks = [t for t in tasks if t["status"] == "pending_approval"]
    blocked_tasks = [t for t in tasks if t["status"] == "blocked"]
    new_reply_tasks = [t for t in tasks if t.get("unread_reply_count", 0) > 0]
    awaiting_reply_tasks = [t for t in tasks if t.get("qa_state") == "awaiting_reply"]
    recently_updated = sorted(
        [t for t in tasks if (not cutoff or t["updated_at"] >= cutoff)],
        key=lambda x: x["updated_at"],
        reverse=True,
    )

    tl_page = list_timeline(
        conn,
        namespace=namespace,
        hours=h if h > 0 else None,
        limit=limit_events,
        offset=0,
    )
    recent_events = tl_page["items"]
    total_events = tl_page["total"]
    if h > 0:
        all_where = "WHERE t.namespace = ?" if (namespace and namespace != "all") else ""
        all_params = [namespace] if (namespace and namespace != "all") else []
        total_events_all = int(
            conn.execute(
                f"SELECT COUNT(*) AS cnt FROM task_events e JOIN tasks t ON t.id = e.task_id {all_where}",
                all_params,
            ).fetchone()["cnt"]
        )
    else:
        total_events_all = total_events

    commanders = list_commanders(conn, namespace=namespace)
    unread = list_inbox(conn, namespace=namespace, unread_only=True)

    return {
        "hours": h,
        "since": cutoff,
        "generated_at": now_iso(),
        "namespace": namespace or "all",
        "counts": {
            "pending_approval": len(pending_tasks),
            "blocked": len(blocked_tasks),
            "new_replies": len(new_reply_tasks),
            "awaiting_reply": len(awaiting_reply_tasks),
            "recently_updated": len(recently_updated),
            "recent_events": len(recent_events),
            "total_events": total_events,
            "total_events_all": total_events_all,
            "unread_inbox": len(unread),
            "total_tasks": len(tasks),
        },
        "total_events": total_events,
        "has_more_events": tl_page["has_more"],
        "pending_tasks": pending_tasks,
        "blocked_tasks": blocked_tasks,
        "new_reply_tasks": new_reply_tasks,
        "awaiting_reply_tasks": awaiting_reply_tasks,
        "recently_updated_tasks": recently_updated,
        "recent_events": recent_events,
        "commanders": commanders,
        "unread_inbox": unread,
    }


def session_bindings(conn, session_name=None):
    """Return each session's preferred binding from one SQLite snapshot."""
    rows = conn.execute("""
        SELECT session, owner, task FROM (
            SELECT j.value AS session, t.owner_id AS owner, t.id AS task, t.updated_at,
                   CASE WHEN t.status IN ('done','archived') THEN 2 ELSE 0 END AS priority
            FROM tasks t, json_each(t.codex_sessions_json) j WHERE t.owner_id != ''
            UNION ALL
            SELECT j.value, c.id, '', c.updated_at, 1 FROM commanders c, json_each(c.codex_sessions_json) j
        ) WHERE ? IS NULL OR session=? ORDER BY priority, updated_at DESC, task, owner
    """, (session_name, session_name))
    bindings = {}
    for session, owner, task in rows:
        bindings.setdefault(session, (owner, task))
    return bindings


def resolve_session_owner(conn, session_name):
    return session_bindings(conn, session_name).get(session_name)


def _agent_event(row):
    item = dict(row)
    item["payload"] = json.loads(item.pop("payload_json"))
    return item


def push_agent_event(conn, *, target_owner, kind, source="", task_id="", session_name="",
                     summary="", payload=None, fingerprint="", dedupe_sec=30):
    if not target_owner.strip() or not kind.strip():
        raise ValueError("target_owner and kind are required")
    payload = {} if payload is None else payload
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    turn = payload.get("turn_id") if kind == "codex_done" else None
    if turn:
        fingerprint = turn
    cutoff = (datetime.now(TZ_UTC) - timedelta(seconds=dedupe_sec)).isoformat(timespec="seconds")
    cursor = conn.execute("""
        INSERT INTO agent_events(target_owner,kind,source,task_id,session_name,summary,
                                 payload_json,fingerprint,created_at)
        SELECT ?,?,?,?,?,?,?,?,? WHERE NOT EXISTS (
            SELECT 1 FROM agent_events WHERE target_owner=? AND kind=? AND session_name=?
            AND ((? != '' AND json_extract(payload_json,'$.turn_id') = ?)
                 OR (? = '' AND ?>0 AND created_at>=? AND fingerprint=?))
        )
    """, (target_owner, kind, source, task_id, session_name, summary, json.dumps(payload, ensure_ascii=False),
          fingerprint, now_iso(), target_owner, kind, session_name, turn or "", turn or "",
          turn or "", dedupe_sec, cutoff, fingerprint))
    if not cursor.rowcount:
        return None
    return _agent_event(conn.execute("SELECT * FROM agent_events WHERE id=?", (cursor.lastrowid,)).fetchone())


def list_agent_events(conn, *, target_owner=None, status="unread", limit=50):
    if status not in ("all", "acked", "unread") or (limit is not None and limit < 0):
        raise ValueError("expected unread, acked or all and a non-negative limit")
    filters, values = [], []
    if target_owner is not None:
        filters.append("target_owner=?")
        values.append(target_owner)
    if status != "all":
        filters.append("status=?")
        values.append(status)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    rows = conn.execute("SELECT * FROM agent_events" + where + " ORDER BY id DESC LIMIT ?",
                        [*values, -1 if limit is None else limit])
    return [_agent_event(row) for row in rows]


def ack_agent_events(conn, *, event_id=None, target_owner=None, ack_all=False):
    if type(ack_all) is not bool or ack_all == (event_id is not None):
        raise ValueError("specify exactly one event id or all=true")
    if event_id is not None and (type(event_id) is not int or event_id < 1):
        raise ValueError("event id must be a positive integer")
    if target_owner is not None and not isinstance(target_owner, str):
        raise ValueError("owner must be a string")
    where = ["status='unread'"]
    args = [now_iso()]
    if event_id is not None:
        where.append("id=?")
        args.append(event_id)
    if target_owner is not None:
        where.append("target_owner=?")
        args.append(target_owner)
    return conn.execute("UPDATE agent_events SET status='acked', acked_at=? WHERE " +
                        " AND ".join(where), args).rowcount


def record_ssh_audit(
    conn: sqlite3.Connection,
    *,
    host_id: str,
    actor: str = "user",
    action: str = "exec",
    command: str = "",
    cwd: str = "",
    exit_code: int = 0,
    duration_ms: int = 0,
    output_preview: str = "",
) -> dict[str, Any]:
    created = now_iso()
    cur = conn.execute(
        """
        INSERT INTO ssh_audit_logs(host_id, actor, action, command, cwd, exit_code, duration_ms, output_preview, created_at)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(host_id).strip(),
            str(actor or "user").strip()[:64],
            str(action or "exec").strip()[:32],
            str(command or "")[:2000],
            str(cwd or "")[:256],
            int(exit_code),
            int(duration_ms),
            str(output_preview or "")[:500],
            created,
        ),
    )
    row = conn.execute("SELECT * FROM ssh_audit_logs WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row) if row else {}


def list_ssh_audit(
    conn: sqlite3.Connection,
    *,
    host_id: str | None = None,
    limit: int = 40,
) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit or 40), 200))
    if host_id and host_id != "all":
        rows = conn.execute(
            "SELECT * FROM ssh_audit_logs WHERE host_id=? ORDER BY id DESC LIMIT ?",
            (host_id, lim),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM ssh_audit_logs ORDER BY id DESC LIMIT ?",
            (lim,),
        ).fetchall()
    return [dict(r) for r in rows]


def _normalize_project_path(raw: str) -> str:
    p = (raw or "").strip()
    if not p:
        raise ValueError("项目路径不能为空")
    if "\n" in p or "\r" in p or "\x00" in p:
        raise ValueError("项目路径包含非法控制字符")
    if len(p) > 1 and p.endswith("/"):
        p = p.rstrip("/")
    return p


def row_to_project(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "host": row["host"],
        "name": row["name"],
        "path": row["path"],
        "description": row["description"],
        "namespace": row["namespace"],
        "has_git": bool(row["has_git"]),
        "markers": _json_loads(row["markers_json"], []),
        "source": row["source"],
        "pinned": bool(row["pinned"]),
        "updated_at": row["updated_at"],
    }


def list_projects(conn: sqlite3.Connection, *, host: str | None = None) -> list[dict[str, Any]]:
    if host and host != "all":
        rows = conn.execute(
            "SELECT * FROM projects WHERE host = ? ORDER BY pinned DESC, has_git DESC, name COLLATE NOCASE ASC",
            (host.strip(),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM projects ORDER BY host ASC, pinned DESC, has_git DESC, name COLLATE NOCASE ASC"
        ).fetchall()
    return [row_to_project(r) for r in rows]


def upsert_project(
    conn: sqlite3.Connection,
    *,
    host: str,
    path: str,
    name: str | None = None,
    description: str | None = None,
    namespace: str | None = None,
    has_git: bool | None = None,
    markers: list[str] | None = None,
    source: str | None = None,
    pinned: bool | None = None,
) -> dict[str, Any]:
    import hashlib
    clean_host = (host or "").strip()
    if not clean_host:
        raise ValueError("host 不能为空")
    clean_path = _normalize_project_path(path)
    base_name = Path(clean_path).name or clean_path
    clean_name = (name or "").strip() or base_name
    ts = now_iso()

    existing = conn.execute(
        "SELECT * FROM projects WHERE host = ? AND path = ?",
        (clean_host, clean_path),
    ).fetchone()

    if existing is None:
        slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", clean_name).strip("-")[:32] or "proj"
        digest = hashlib.sha1(f"{clean_host}:{clean_path}".encode("utf-8")).hexdigest()[:6]
        pid = f"{clean_host}:{slug}-{digest}"
        ns = (namespace or "general").strip() or "general"
        ensure_namespace(conn, ns)
        conn.execute(
            """
            INSERT INTO projects(id, host, name, path, description, namespace, has_git, markers_json, source, pinned, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pid,
                clean_host,
                clean_name,
                clean_path,
                (description or "").strip(),
                ns,
                1 if has_git else 0,
                json.dumps(list(markers or []), ensure_ascii=False),
                (source or "manual").strip(),
                1 if pinned else 0,
                ts,
            ),
        )
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        return row_to_project(row)

    # Preserve manual edits when re-discovered automatically
    is_auto = (source == "discovered")
    final_name = existing["name"] if (is_auto and existing["source"] == "manual") else (clean_name if name else existing["name"])
    final_desc = existing["description"] if (description is None or (is_auto and existing["description"])) else description.strip()
    final_ns = existing["namespace"] if (namespace is None or is_auto) else ((namespace.strip()) or existing["namespace"])
    final_git = int(existing["has_git"]) if has_git is None else (1 if has_git else 0)
    final_markers = _json_loads(existing["markers_json"], []) if markers is None else list(markers)
    final_source = existing["source"] if (is_auto and existing["source"] == "manual") else ((source or existing["source"]).strip())
    final_pinned = int(existing["pinned"]) if pinned is None else (1 if pinned else 0)

    conn.execute(
        """
        UPDATE projects
        SET name = ?, description = ?, namespace = ?, has_git = ?, markers_json = ?, source = ?, pinned = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            final_name,
            final_desc,
            final_ns,
            final_git,
            json.dumps(final_markers, ensure_ascii=False),
            final_source,
            final_pinned,
            ts,
            existing["id"],
        ),
    )
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (existing["id"],)).fetchone()
    return row_to_project(row)


def delete_project(conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    pid = (project_id or "").strip()
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
    if not row:
        raise KeyError(f"Project not found: {pid}")
    deleted = row_to_project(row)
    conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
    return deleted


def seed_demo(conn):
    """Seed a blank workspace without modifying existing tasks, roster or notes."""
    import memos
    conn.execute("BEGIN IMMEDIATE")
    try:
        if any(conn.execute("SELECT 1 FROM " + table + " LIMIT 1").fetchone()
               for table in ("tasks", "commanders")):
            conn.rollback()
            return False
        set_commander(conn, commander_id="chief", name="顶层总管", role="统筹项目与拍板事项")
        set_commander(conn, commander_id="dev-commander", namespace="work", name="研发总指挥", role="研发与验收")
        upsert_task(conn, task_id="DEMO-1", namespace="work", owner_id="chief", title="选择帮助页入口",
                    status="pending_approval", summary="两种入口均已完成草图，请选择一种。",
                    choices=[{"code":"A","label":"放在工具栏","desc":"随时可用","recommended":True},
                             {"code":"B","label":"放在菜单内","desc":"节省空间"}])
        upsert_task(conn, task_id="DEMO-2", namespace="work", owner_id="dev-commander", title="完善文件导入",
                    status="in_progress", summary="格式识别已就绪，正在验证空文件。",
                    detail_md="| 验收项 | 结果 |\n|---|---|\n| 格式识别 | 通过 |\n| 空文件提示 | 进行中 |")
        if not (memos.get_memos_dir() / "chief.md").exists():
            memos.write_memo("chief", "chief", "# 接班备忘\n\n先看 DEMO-1 的入口选择，再看 DEMO-2 的验收表。\n", conn=conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return True


if __name__ == "__main__":
    import argparse
    from contextlib import closing
    parser = argparse.ArgumentParser(description="初始化工作空间")
    parser.add_argument("--demo", action="store_true", help="仅为空工作空间写入示例")
    options = parser.parse_args()
    init_db()
    if options.demo:
        with closing(connect()) as connection:
            print("示例已创建" if seed_demo(connection) else "已有项目，跳过示例")

#!/usr/bin/env python3
"""Lightweight Markdown personal memos for AGY Command Center commanders.

Policy:
- Read: everyone (all commanders, chief, web UI).
- Write: strictly owner-only (actor_id == owner_id) or human user (actor_id == "user").
- Storage: atomic UTF-8 Markdown files at <knowledge_dir>/memos/<owner_id>.md.
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import db

MEMO_OWNER_RE = re.compile(r"^[a-z0-9_-]{1,48}$", re.ASCII)

BUILTIN_OWNER_NAMES: dict[str, str] = {
    "chief": "顶层总管",
    "research-commander": "研究区总指挥",
    "dev-commander": "研发总指挥",
    "ops-commander": "运维负责人",
}

# Commander DB rows that map to canonical memo owner "chief"
CHIEF_ALIASES = frozenset({"l1-chief", "chief"})


class MemoPermissionError(PermissionError):
    """Raised when an unauthorized actor attempts to write another owner's memo."""


def get_knowledge_dir() -> Path:
    env_dir = os.environ.get("COMMAND_CENTER_KNOWLEDGE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if os.environ.get("COMMAND_CENTER_DB", "").strip():
        return db.get_db_path().parent / "knowledge"
    return db.BASE_DIR / "knowledge"


def get_memos_dir() -> Path:
    env_dir = os.environ.get("COMMAND_CENTER_MEMOS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return get_knowledge_dir() / "memos"


def validate_owner_id(owner_id: str) -> str:
    if not isinstance(owner_id, str) or not MEMO_OWNER_RE.fullmatch(owner_id):
        raise ValueError(
            f"非法的备忘录 owner_id：{owner_id!r}（仅允许 1–48 位小写字母、数字、下划线或连字符）"
        )
    return owner_id


def check_write_permission(owner_id: str, actor_id: str | None) -> str:
    valid_owner = validate_owner_id(owner_id)
    actor = actor_id.strip() if isinstance(actor_id, str) else ""
    if not actor or (actor != valid_owner and actor != "user"):
        actor_disp = actor or "未提供"
        raise MemoPermissionError(
            f"权限拒绝：备忘录仅允许本人写入，其他人仅只读（目标={valid_owner}，操作者={actor_disp}）"
        )
    return actor


def _memo_path(owner_id: str, memos_dir: Path | None = None) -> Path:
    valid_owner = validate_owner_id(owner_id)
    root = (memos_dir or get_memos_dir()).resolve()
    target = (root / f"{valid_owner}.md").resolve()
    if target.parent != root:
        raise ValueError(f"非法的备忘录路径：{owner_id!r}")
    return target


def _load_commander_roster(conn: sqlite3.Connection | None = None) -> tuple[list[str], dict[str, str]]:
    """Return (ordered commander IDs, id->name map) from SQLite commanders table."""
    own_conn = conn is None
    active_conn = conn
    try:
        if own_conn:
            db.init_db()
            active_conn = db.connect()
        assert active_conn is not None
        rows = active_conn.execute(
            "SELECT id, name FROM commanders ORDER BY rowid ASC"
        ).fetchall()
        ordered_ids: list[str] = []
        name_map: dict[str, str] = {}
        for r in rows:
            cid = str(r["id"] or "").strip()
            cname = str(r["name"] or "").strip()
            if cid:
                ordered_ids.append(cid)
                if cname:
                    name_map[cid] = cname
        return ordered_ids, name_map
    except Exception:
        return [], {}
    finally:
        if own_conn and active_conn is not None:
            active_conn.close()


def resolve_owner_name(owner_id: str, cmdr_names: dict[str, str] | None = None) -> str:
    names = cmdr_names or {}
    if owner_id == "chief":
        return names.get("chief") or BUILTIN_OWNER_NAMES["chief"]
    return names.get(owner_id) or BUILTIN_OWNER_NAMES.get(owner_id) or owner_id


def _stat_memo_file(
    owner_id: str,
    owner_name: str,
    path: Path,
    *,
    include_content: bool = False,
) -> dict[str, Any]:
    if path.is_file():
        raw_bytes = path.read_bytes()
        content = raw_bytes.decode("utf-8", errors="replace")
        st = path.stat()
        updated_at = datetime.fromtimestamp(st.st_mtime, tz=db.TZ_UTC).isoformat(timespec="seconds")
        lines = len(content.splitlines())
        byte_len = len(raw_bytes)
        exists = True
    else:
        content = ""
        updated_at = ""
        lines = 0
        byte_len = 0
        exists = False

    item: dict[str, Any] = {
        "owner_id": owner_id,
        "owner_name": owner_name,
        "exists": exists,
        "updated_at": updated_at,
        "lines": lines,
        "bytes": byte_len,
    }
    if include_content:
        item["content"] = content
    else:
        item["preview"] = db._text_preview(content, limit=140) if exists else ""
    return item


def list_memos(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    memos_dir = get_memos_dir()
    ordered_cmdrs, cmdr_names = _load_commander_roster(conn)

    # Scan existing .md files on disk
    disk_owners: list[str] = []
    if memos_dir.is_dir():
        for p in sorted(memos_dir.iterdir(), key=lambda x: x.name):
            if p.is_file() and p.suffix == ".md":
                stem = p.stem
                if MEMO_OWNER_RE.fullmatch(stem):
                    disk_owners.append(stem)
    disk_set = set(disk_owners)

    seen: set[str] = set()
    owner_ids: list[str] = []

    def _add(oid: str) -> None:
        if oid not in seen and MEMO_OWNER_RE.fullmatch(oid):
            seen.add(oid)
            owner_ids.append(oid)

    # 1. Always include chief first
    _add("chief")

    # 2. Registered commanders in SQLite (map l1-chief -> chief unless l1-chief.md explicitly exists)
    for cid in ordered_cmdrs:
        if cid in CHIEF_ALIASES and cid != "chief" and cid not in disk_set:
            continue
        _add(cid)

    # 3. Any additional existing memo files on disk
    for stem in disk_owners:
        _add(stem)

    out: list[dict[str, Any]] = []
    for oid in owner_ids:
        path = _memo_path(oid, memos_dir)
        out.append(_stat_memo_file(oid, resolve_owner_name(oid, cmdr_names), path, include_content=False))
    return out


def read_memo(owner_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    valid_owner = validate_owner_id(owner_id)
    _, cmdr_names = _load_commander_roster(conn)
    path = _memo_path(valid_owner)
    return _stat_memo_file(
        valid_owner,
        resolve_owner_name(valid_owner, cmdr_names),
        path,
        include_content=True,
    )


def write_memo(
    owner_id: str,
    actor_id: str | None,
    content: str,
    mode: str = "replace",
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    valid_owner = validate_owner_id(owner_id)
    check_write_permission(valid_owner, actor_id)
    if not isinstance(content, str):
        raise ValueError("content 必须为字符串")
    clean_mode = (mode or "replace").strip().lower()
    if clean_mode not in ("replace", "append"):
        raise ValueError(f"非法的写入模式：{mode!r}（仅支持 replace 或 append）")

    memos_dir = get_memos_dir()
    memos_dir.mkdir(parents=True, exist_ok=True)
    target = _memo_path(valid_owner, memos_dir)

    if clean_mode == "append" and target.is_file():
        existing = target.read_bytes().decode("utf-8", errors="replace")
        if existing and content:
            sep = "" if existing.endswith("\n") else "\n"
            final_text = f"{existing}{sep}{content}"
        else:
            final_text = existing + content
    else:
        final_text = content

    payload = final_text.encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(memos_dir),
            prefix=f".{valid_owner}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(str(tmp_path), str(target))
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return read_memo(valid_owner, conn=conn)

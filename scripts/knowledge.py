#!/usr/bin/env python3
"""Git-tracked knowledge files for AGY Command Center v3:
- Task-bound dossiers & standing rules: <knowledge_dir>/tasks/<TASK_ID>.md
- Markdown snapshots of tasks & compute resources: tasks_snapshot.md, resources.md
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import db
import memos

DOSSIER_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$", re.ASCII)


class DossierPermissionError(PermissionError):
    """Raised when an unauthorized actor attempts to write a task dossier."""


def get_dossiers_dir() -> Path:
    env_dir = os.environ.get("COMMAND_CENTER_DOSSIERS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return memos.get_knowledge_dir() / "tasks"


def validate_dossier_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not DOSSIER_TASK_ID_RE.fullmatch(task_id):
        raise ValueError(
            f"非法的任务档案 task_id：{task_id!r}（仅允许 1–48 位字母、数字、下划线或连字符）"
        )
    return task_id


def dossier_path(task_id: str, dossiers_dir: Path | None = None) -> Path:
    valid_id = validate_dossier_task_id(task_id)
    root = (dossiers_dir or get_dossiers_dir()).resolve()
    target = (root / f"{valid_id}.md").resolve()
    if target.parent != root:
        raise ValueError(f"非法的任务档案路径：{task_id!r}")
    return target


def _load_task_meta(task_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    own_conn = conn is None
    active_conn = conn
    try:
        if own_conn:
            db.init_db()
            active_conn = db.connect()
        assert active_conn is not None
        row = active_conn.execute(
            "SELECT id, title, domain, owner_id, status, namespace FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "title": row["title"] or "",
            "domain": row["domain"] or "",
            "owner_id": row["owner_id"] or "",
            "status": row["status"] or "",
            "namespace": row["namespace"] or "",
        }
    finally:
        if own_conn and active_conn is not None:
            active_conn.close()


def check_dossier_write_permission(
    task_id: str,
    actor_id: str | None,
    conn: sqlite3.Connection | None = None,
) -> str:
    valid_id = validate_dossier_task_id(task_id)
    actor = actor_id.strip() if isinstance(actor_id, str) else ""
    if not actor:
        raise DossierPermissionError(
            f"权限拒绝：写入任务档案必须提供 actor_id（目标={valid_id}）"
        )
    if actor in ("chief", "user"):
        return actor
    meta = _load_task_meta(valid_id, conn=conn)
    task_owner = (meta or {}).get("owner_id", "")
    if task_owner and actor == task_owner:
        return actor
    raise DossierPermissionError(
        f"权限拒绝：任务档案仅允许负责人（{task_owner or '未指派'}）、chief 或 user 写入（目标={valid_id}，操作者={actor}）"
    )


def _stat_dossier(
    task_id: str,
    path: Path,
    meta: dict[str, Any] | None,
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

    m = meta or {}
    item: dict[str, Any] = {
        "task_id": task_id,
        "task_title": m.get("title", ""),
        "owner_id": m.get("owner_id", ""),
        "domain": m.get("domain", ""),
        "status": m.get("status", ""),
        "namespace": m.get("namespace", ""),
        "path": str(path),
        "rel_path": f"knowledge/tasks/{task_id}.md",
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


def list_dossiers(conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    d_dir = get_dossiers_dir()
    own_conn = conn is None
    active_conn = conn
    task_map: dict[str, dict[str, Any]] = {}
    try:
        if own_conn:
            db.init_db()
            active_conn = db.connect()
        assert active_conn is not None
        rows = active_conn.execute(
            "SELECT id, title, domain, owner_id, status, namespace FROM tasks ORDER BY updated_at DESC"
        ).fetchall()
        for r in rows:
            task_map[r["id"]] = {
                "id": r["id"],
                "title": r["title"] or "",
                "domain": r["domain"] or "",
                "owner_id": r["owner_id"] or "",
                "status": r["status"] or "",
                "namespace": r["namespace"] or "",
            }
    except Exception:
        pass
    finally:
        if own_conn and active_conn is not None:
            active_conn.close()

    disk_ids: list[str] = []
    if d_dir.is_dir():
        for p in sorted(d_dir.iterdir(), key=lambda x: x.name):
            if p.is_file() and p.suffix == ".md" and DOSSIER_TASK_ID_RE.fullmatch(p.stem):
                disk_ids.append(p.stem)

    out: list[dict[str, Any]] = []
    for tid in disk_ids:
        p = dossier_path(tid, d_dir)
        out.append(_stat_dossier(tid, p, task_map.get(tid), include_content=False))
    return out


def read_dossier(task_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    valid_id = validate_dossier_task_id(task_id)
    meta = _load_task_meta(valid_id, conn=conn)
    p = dossier_path(valid_id)
    return _stat_dossier(valid_id, p, meta, include_content=True)


def write_dossier(
    task_id: str,
    actor_id: str | None,
    content: str,
    mode: str = "replace",
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    valid_id = validate_dossier_task_id(task_id)
    check_dossier_write_permission(valid_id, actor_id, conn=conn)
    if not isinstance(content, str):
        raise ValueError("content 必须为字符串")
    clean_mode = (mode or "replace").strip().lower()
    if clean_mode not in ("replace", "append"):
        raise ValueError(f"非法的写入模式：{mode!r}（仅支持 replace 或 append）")

    d_dir = get_dossiers_dir()
    d_dir.mkdir(parents=True, exist_ok=True)
    target = dossier_path(valid_id, d_dir)

    if clean_mode == "append" and target.is_file():
        existing = target.read_bytes().decode("utf-8", errors="replace")
        if existing and content:
            sep = "" if existing.endswith("\n") else "\n"
            final_text = f"{existing}{sep}{content}"
        else:
            final_text = existing + content
    else:
        final_text = content

    _atomic_write_text(target, final_text, prefix=f".{valid_id}.")
    return read_dossier(valid_id, conn=conn)


def _atomic_write_text(target: Path, text: str, prefix: str = ".tmp.") -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = text.encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=prefix,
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


def _md_cell(val: Any, limit: int | None = None) -> str:
    s = str(val or "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ").strip()
    s = re.sub(r"\s+", " ", s)
    if limit is not None and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s.replace("|", "\\|")


def export_knowledge_snapshot(
    conn: sqlite3.Connection,
    *,
    commit: bool = False,
    message: str | None = None,
) -> dict[str, Any]:
    k_dir = memos.get_knowledge_dir()
    k_dir.mkdir(parents=True, exist_ok=True)

    tasks = db.list_tasks(conn)
    resources = db.list_resources(conn)
    ts = db.now_iso()

    # 1. tasks_snapshot.md
    t_lines = [
        "# AGY 指挥中心任务总览快照",
        "",
        f"> 导出时间：`{ts}` ｜ 共 `{len(tasks)}` 个任务（自动生成，Git 历史可追溯）",
        "",
        "| id | ns | status | owner_id | domain | title | summary | updated_at |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for t in tasks:
        t_lines.append(
            f"| `{_md_cell(t['id'])}` | `{_md_cell(t['namespace'])}` | `{_md_cell(t['status'])}` "
            f"| `{_md_cell(t.get('owner_id') or '-')}` | {_md_cell(t['domain'])} "
            f"| {_md_cell(t['title'], 80)} | {_md_cell(t['summary'], 160)} | `{_md_cell(t['updated_at'])}` |"
        )
    t_lines.append("")
    tasks_path = k_dir / "tasks_snapshot.md"
    _atomic_write_text(tasks_path, "\n".join(t_lines), prefix=".tasks_snapshot.")

    # 2. resources.md
    r_lines = [
        "# 共享算力资源通告板快照（通知性 · 非互斥）",
        "",
        f"> 导出时间：`{ts}` ｜ 共 `{len(resources)}` 条通告（声明仅供各总指挥避让协同，绝不做排他锁）",
        "",
        "| id | host | resource | owner_id | owner_name | task_id | note | updated_at |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in resources:
        r_lines.append(
            f"| `{_md_cell(r['id'])}` | `{_md_cell(r['host'])}` | `{_md_cell(r['resource'])}` "
            f"| `{_md_cell(r['owner_id'])}` | {_md_cell(r['owner_name'])} "
            f"| `{_md_cell(r['task_id'] or '-')}` | {_md_cell(r['note'], 160)} | `{_md_cell(r['updated_at'])}` |"
        )
    if not resources:
        r_lines.append("| *(空)* | - | - | - | - | - | 当前无算力占用通告 | - |")
    r_lines.append("")
    res_path = k_dir / "resources.md"
    _atomic_write_text(res_path, "\n".join(r_lines), prefix=".resources.")

    result: dict[str, Any] = {
        "exported_at": ts,
        "knowledge_dir": str(k_dir),
        "tasks_snapshot": str(tasks_path),
        "resources_snapshot": str(res_path),
        "task_count": len(tasks),
        "resource_count": len(resources),
        "committed": False,
        "commit_hash": "",
        "commit_note": "",
    }

    if commit:
        repo_root = k_dir.parent
        git_dir = repo_root / ".git"
        if not git_dir.exists():
            result["commit_note"] = f"skipped: {repo_root} is not a git repository"
            return result
        rel_k = k_dir.name
        subprocess.run(["git", "add", rel_k], cwd=str(repo_root), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        diff_chk = subprocess.run(
            ["git", "diff", "--cached", "--quiet", "--", rel_k],
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if diff_chk.returncode == 0:
            result["commit_note"] = "no changes in knowledge/ to commit"
        else:
            commit_msg = (message or f"knowledge snapshot @ {ts}").strip()
            subprocess.run(
                ["git", "commit", "-m", commit_msg, "--", rel_k],
                cwd=str(repo_root),
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            rev = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=str(repo_root),
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ).stdout.strip()
            result["committed"] = True
            result["commit_hash"] = rev
            result["commit_note"] = commit_msg

    return result

#!/usr/bin/env python3
"""Shared CLI & zero-token inbox sentinel for the multi-namespace AGY Command Center."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402
import knowledge  # noqa: E402
import memos  # noqa: E402
import ssh_fleet  # noqa: E402



# Commanders run with AGY_ROLE set, so their writes are attributed to them without --actor.
DEFAULT_ACTOR = os.environ.get("AGY_ROLE", "").strip() or "user"

def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _read_text_arg(inline_val: str | None, file_arg: str | None) -> str | None:
    if file_arg is not None:
        if file_arg == "-":
            return sys.stdin.read()
        return Path(file_arg).read_text(encoding="utf-8")
    return inline_val


def cmd_ns_create(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        ns = db.create_or_update_namespace(
            conn,
            ns_id=args.id,
            name=args.name,
            description=args.desc,
            color=args.color,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(ns)
    else:
        print(f"[ns] {ns['id']} ({ns['name']}) color={ns['color']}")
    return 0


def cmd_ns_list(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        items = db.list_namespaces(conn)
    finally:
        conn.close()
    if args.json:
        _print_json(items)
    else:
        if not items:
            print("(no namespaces)")
        for ns in items:
            c = ns["counts"]
            print(
                f"{ns['id']:14s} | {ns['name']:20s} | pending={c['pending_approval']} "
                f"blocked={c['blocked']} active={c['in_progress']} done={c['done']} unread={c['unread_inbox']}"
            )
    return 0


def cmd_task_upsert(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        pinned = None if args.pinned is None else bool(int(args.pinned))
        detail_md = _read_text_arg(args.detail_md, args.detail_file)
        task = db.upsert_task(
            conn,
            task_id=args.id,
            namespace=args.ns,
            title=args.title,
            domain=args.domain,
            owner_id=args.owner,
            host=args.host,
            workdir=args.workdir,
            status=args.status,
            priority=args.priority,
            pinned=pinned,
            codex_sessions=args.codex,
            summary=args.summary,
            detail_md=detail_md,
            choices=args.choices_json,
            links=args.links_json,
            actor=args.actor,
            log_body=args.log_body,
            clear_dispatch=args.clear_dispatch,
            record_event=not args.no_log,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(task)
    else:
        owner_tag = f", owner={task['owner_id']}" if task.get("owner_id") else ""
        print(
            f"[task] {task['id']} (ns={task['namespace']}, {task['domain']}{owner_tag}, {task['status']}, P{task['priority']}) — {task['title']}"
        )
    return 0


def cmd_task_assign(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        task = db.assign_task(
            conn,
            task_id=args.id,
            owner_id=args.owner,
            domain=args.domain,
            host=args.host,
            workdir=args.workdir,
            note=args.note,
            actor=args.actor,
        )
        target_host = db.resolve_task_target_host(conn, task)
    except (KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if target_host and not args.no_wake:
        try:
            ssh_fleet.ensure_host_commander_running(
                target_host, reason=f"cli_assign:{args.id}", actor=args.actor, force=True
            )
        except Exception:
            pass
    if args.json:
        _print_json(task)
    else:
        print(f"[assign] {task['id']} -> owner={task['owner_id']} host={task.get('host') or '-'} ({task['domain']})")
    return 0


def cmd_task_context(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        task = db.get_task(conn, args.id)
        if not task:
            print(f"Task not found: {args.id}", file=sys.stderr)
            return 1
        events = db.get_task_events(conn, args.id)
        recent_events = events[-10:]
        dossier = (
            knowledge.read_dossier(args.id, conn=conn)
            if knowledge.DOSSIER_TASK_ID_RE.fullmatch(args.id)
            else None
        )
        owner_id = task.get("owner_id") or ""
        owner_memo_path = ""
        if owner_id and memos.MEMO_OWNER_RE.fullmatch(owner_id):
            owner_memo_path = str(memos.get_memos_dir().resolve() / f"{owner_id}.md")
    finally:
        conn.close()

    payload = {
        "task": task,
        "dossier": dossier,
        "detail_md": task.get("detail_md", ""),
        "recent_events": recent_events,
        "total_events": len(events),
        "owner_memo_path": owner_memo_path,
    }
    if args.json:
        _print_json(payload)
        return 0

    print(f"# Task Context: {task['id']} — {task['title']}")
    print(
        f"- namespace: `{task['namespace']}` | status: `{task['status']}` | priority: `P{task['priority']}` "
        f"| owner_id: `{owner_id or '-'}` | domain: {task['domain']}"
    )
    if task["codex_sessions"]:
        print(f"- codex_sessions: {', '.join(task['codex_sessions'])}")
    if owner_memo_path:
        print(f"- owner_memo_path: `{owner_memo_path}`")
    if task["summary"]:
        print(f"- summary: {task['summary']}")
    print("\n## 1. 绑定独立档案与硬叮嘱 (knowledge/tasks)")
    if dossier and dossier.get("exists"):
        print(dossier["content"].rstrip())
    else:
        print("*(尚未建立独立档案)*")
    print("\n## 2. 当前完整汇报 (detail_md)")
    print((task.get("detail_md") or "*(暂无)*").rstrip())
    print(f"\n## 3. 最近 {len(recent_events)}/{len(events)} 条进展时间轴")
    if not recent_events:
        print("*(暂无事件)*")
    for ev in recent_events:
        body_one = ev["body"].replace("\n", " ").strip()
        print(f"- [{ev['created_at']}] ({ev['actor']} / {ev['kind']}) {ev['title']}: {body_one[:280]}")
    return 0


def cmd_task_log(args: argparse.Namespace) -> int:
    db.init_db()
    body_text = _read_text_arg(args.body, args.body_file)
    if not body_text or not body_text.strip():
        raise SystemExit("Error: provide event body via --body or --body-file")
    conn = db.connect()
    try:
        meta = json.loads(args.meta_json) if args.meta_json else {}
        ev = db.log_task_event(
            conn,
            task_id=args.id,
            actor=args.actor,
            kind=args.kind,
            title=args.title,
            body=body_text,
            meta=meta,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(ev)
    else:
        print(f"[event #{ev['id']}] {ev['task_id']} ({ev['actor']} / {ev['kind']}): {ev['body'][:100]}")
    return 0


def cmd_task_reply(args: argparse.Namespace) -> int:
    db.init_db()
    body_text = _read_text_arg(args.body, args.body_file)
    if not body_text or not body_text.strip():
        raise SystemExit("Error: provide reply Markdown via --body or --body-file")
    conn = db.connect()
    try:
        meta = json.loads(args.meta_json) if args.meta_json else None
        res = db.reply_task(
            conn,
            task_id=args.id,
            actor=args.actor,
            body=body_text,
            title=args.title,
            reply_to_inbox_id=args.reply_to,
            meta=meta,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(res)
    else:
        ev = res["event"]
        t = res["task"]
        rto = ev.get("meta", {}).get("reply_to_inbox_id")
        rto_s = f" reply_to=#{rto}" if rto is not None else ""
        print(
            f"[reply event #{ev['id']}] {ev['task_id']} ({ev['actor']}{rto_s}) -> "
            f"qa_state={t['qa_state']} unread_replies={t['unread_reply_count']}"
        )
    return 0


def cmd_task_choices(args: argparse.Namespace) -> int:
    db.init_db()
    payload = args.choices_json if args.choices_json is not None else args.json
    if not payload:
        raise SystemExit("Error: provide choices JSON via --json '[...]' or --choices-json '[...]'")
    prompt_text = _read_text_arg(args.prompt, args.prompt_file) or ""
    detail_md = _read_text_arg(None, args.detail_file)
    conn = db.connect()
    try:
        task = db.publish_task_choices(
            conn,
            task_id=args.id,
            choices=payload,
            actor=args.actor,
            prompt=prompt_text,
            summary=args.summary,
            detail_md=detail_md,
        )
    finally:
        conn.close()
    if args.out_json:
        _print_json(task)
    else:
        codes = ", ".join(c["code"] for c in task["choices"])
        print(f"[choices] {task['id']} -> pending_approval ({codes})")
    return 0


def cmd_task_list(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        tasks = db.list_tasks(
            conn,
            namespace=args.ns,
            status=args.status,
            domain=args.domain,
            owner_id=args.owner,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(tasks)
    else:
        if not tasks:
            print("(no tasks)")
        for t in tasks:
            codex_str = ",".join(t["codex_sessions"]) or "-"
            dp = " [DISPATCH_PENDING]" if t["dispatch_pending"] else ""
            qa_tag = ""
            if t.get("unread_reply_count", 0) > 0:
                qa_tag += f" [NEW_REPLY:{t['unread_reply_count']}]"
            if t.get("qa_state") == "awaiting_reply":
                qa_tag += f" [AWAITING_REPLY:{t.get('pending_question_count', 1)}]"
            owner_str = t.get("owner_id") or "-"
            print(
                f"{t['id']:12s} | ns={t['namespace']:8s} | P{t['priority']} | {t['status']:16s} | "
                f"owner={owner_str:18s} | {t['domain']:14s} | codex={codex_str}{dp}{qa_tag} | {t['title']}"
            )
    return 0


def cmd_task_show(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        task = db.get_task(conn, args.id)
        if not task:
            print(f"Task not found: {args.id}", file=sys.stderr)
            return 1
        events = db.get_task_events(conn, args.id)
    finally:
        conn.close()
    if args.json:
        _print_json({"task": task, "events": events})
    else:
        print(f"=== {task['id']}: {task['title']} ===")
        print(
            f"ns={task['namespace']} | domain={task['domain']} | status={task['status']} | "
            f"priority=P{task['priority']} | updated={task['updated_at']}"
        )
        if task["codex_sessions"]:
            print(f"codex: {', '.join(task['codex_sessions'])}")
        if task["summary"]:
            print(f"summary: {task['summary']}")
        if task.get("detail_md"):
            print(f"detail_md ({len(task['detail_md'])} chars):\n{task['detail_md'][:400]}")
        if task["choices"]:
            print("choices:")
            for c in task["choices"]:
                rec = " [推荐]" if c.get("recommended") else ""
                print(f"  - {c['code']}{rec}: {c['label']} ({c.get('desc','')})")
        print(f"timeline ({len(events)}):")
        for ev in events:
            print(f"  [{ev['created_at']}] ({ev['actor']} / {ev['kind']}) {ev['title']}: {ev['body']}")
    return 0


def cmd_task_status(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        pinned = None if args.pinned is None else bool(int(args.pinned))
        task = db.update_task_status_light(
            conn,
            task_id=args.id,
            status=args.status,
            pinned=pinned,
            actor=args.actor,
            note=args.note,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(task)
    else:
        print(f"[status] {task['id']} -> {task['status']} (pinned={task['pinned']})")
    return 0


def cmd_commander_set(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        cmdr = db.set_commander(
            conn,
            commander_id=args.id,
            namespace=args.ns,
            name=args.name,
            host=args.host,
            role=args.role,
            status=args.status,
            current_focus=args.focus,
            codex_sessions=args.codex,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(cmdr)
    else:
        print(
            f"[commander] {cmdr['id']} (ns={cmdr['namespace']}, {cmdr['status']}) {cmdr['name']} — {cmdr['current_focus']}"
        )
    return 0


def cmd_commander_list(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        items = db.list_commanders(conn, namespace=args.ns)
    finally:
        conn.close()
    if args.json:
        _print_json(items)
    else:
        for c in items:
            sess = ",".join(c["codex_sessions"]) or "-"
            print(
                f"{c['id']:22s} | ns={c['namespace']:8s} | {c['status']:7s} | {c['name']:18s} | "
                f"codex={sess} | {c['current_focus']}"
            )
    return 0


def cmd_inbox_list(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        items = db.list_inbox(
            conn,
            namespace=args.ns,
            unread_only=args.unread,
            owner=args.owner,
            include_unassigned=args.include_unassigned,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(items)
    else:
        if not items:
            print("(inbox empty)")
        for it in items:
            ch = f" choice={it['choice_code']}" if it["choice_code"] else ""
            ow = f" owner={it['task_owner_id']}" if it.get("task_owner_id") else ""
            print(
                f"#{it['id']} [{it['status']}] ns={it['namespace']} {it['kind']} task={it['task_id']}{ow}{ch} "
                f"@ {it['created_at']} :: {it['message']}"
            )
    return 0


def cmd_inbox_ack(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        inbox_id = int(args.id) if args.id is not None else None
        acked = db.ack_inbox(
            conn,
            inbox_id=inbox_id,
            ack_all=args.all,
            namespace=args.ns,
            note=args.note,
            clear_dispatch=not args.no_clear_dispatch,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(acked)
    else:
        print(f"[inbox ack] acknowledged {len(acked)} item(s)")
    return 0


def cmd_memo_list(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        items = memos.list_memos(conn)
    finally:
        conn.close()
    if args.json:
        _print_json(items)
    else:
        if not items:
            print("(no memos)")
        for it in items:
            meta = f"{it['lines']} lines / {it['bytes']}B @ {it['updated_at']}" if it["exists"] else "(empty)"
            prev = f" | {it['preview']}" if it["preview"] else ""
            print(f"{it['owner_id']:20s} | {it['owner_name']:16s} | {meta}{prev}")
    return 0


def cmd_memo_read(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        memo = memos.read_memo(args.owner_id, conn=conn)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        _print_json(memo)
    else:
        if not memo["exists"]:
            print(f"({memo['owner_name']} [{memo['owner_id']}] 尚未创建备忘录)")
        else:
            print(
                f"=== {memo['owner_name']} ({memo['owner_id']}) | "
                f"{memo['lines']} lines | {memo['bytes']}B | updated={memo['updated_at']} ==="
            )
            print(memo["content"], end="" if memo["content"].endswith("\n") else "\n")
    return 0


def cmd_memo_write(args: argparse.Namespace) -> int:
    if args.file is not None and args.content is not None:
        print("Error: specify either --content or --file, not both", file=sys.stderr)
        return 1
    content = _read_text_arg(args.content, args.file)
    if content is None:
        print("Error: provide memo content via --content or --file", file=sys.stderr)
        return 1
    db.init_db()
    conn = db.connect()
    try:
        memo = memos.write_memo(
            owner_id=args.owner,
            actor_id=args.actor,
            content=content,
            mode="append" if args.append else "replace",
            conn=conn,
        )
    except (memos.MemoPermissionError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        _print_json(memo)
    else:
        action = "appended" if args.append else "updated"
        print(
            f"[memo {action}] {memo['owner_id']} ({memo['owner_name']}) | "
            f"{memo['lines']} lines | {memo['bytes']}B | updated={memo['updated_at']}"
        )
    return 0


def cmd_dossier_list(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        items = knowledge.list_dossiers(conn)
    finally:
        conn.close()
    if args.json:
        _print_json(items)
    else:
        if not items:
            print("(no task dossiers)")
        for it in items:
            ow = it.get("owner_id") or "-"
            print(
                f"{it['task_id']:14s} | owner={ow:18s} | {it['lines']:3d} lines / {it['bytes']}B "
                f"@ {it['updated_at']} | {it['task_title'] or it['preview']}"
            )
    return 0


def cmd_dossier_read(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        d = knowledge.read_dossier(args.task_id, conn=conn)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        _print_json(d)
    else:
        if not d["exists"]:
            print(f"(任务 {d['task_id']} 尚未创建独立档案 {d['rel_path']})")
        else:
            print(
                f"=== Dossier: {d['task_id']} ({d['rel_path']}) | owner={d['owner_id'] or '-'} | "
                f"{d['lines']} lines | updated={d['updated_at']} ==="
            )
            print(d["content"], end="" if d["content"].endswith("\n") else "\n")
    return 0


def cmd_dossier_write(args: argparse.Namespace) -> int:
    if args.file is not None and args.content is not None:
        print("Error: specify either --content or --file, not both", file=sys.stderr)
        return 1
    content = _read_text_arg(args.content, args.file)
    if content is None:
        print("Error: provide dossier content via --content or --file", file=sys.stderr)
        return 1
    db.init_db()
    conn = db.connect()
    try:
        d = knowledge.write_dossier(
            task_id=args.task_id,
            actor_id=args.actor,
            content=content,
            mode="append" if args.append else "replace",
            conn=conn,
        )
    except (knowledge.DossierPermissionError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        _print_json(d)
    else:
        action = "appended" if args.append else "updated"
        print(
            f"[dossier {action}] {d['task_id']} ({d['rel_path']}) | "
            f"{d['lines']} lines | {d['bytes']}B | updated={d['updated_at']}"
        )
    return 0


def cmd_knowledge_snapshot(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        res = knowledge.export_knowledge_snapshot(
            conn,
            commit=args.commit,
            message=args.message,
        )
    finally:
        conn.close()
    if args.json:
        _print_json(res)
    else:
        print(
            f"[snapshot] tasks={res['task_count']} -> {res['tasks_snapshot']}\n"
            f"[snapshot] resources={res['resource_count']} -> {res['resources_snapshot']}"
        )
        if args.commit:
            if res["committed"]:
                print(f"[git commit] {res['commit_hash']} — {res['commit_note']}")
            else:
                print(f"[git commit] {res['commit_note']}")
    return 0


def cmd_resource_list(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        items = db.list_resources(conn, host=args.host, owner_id=args.owner)
    finally:
        conn.close()
    if args.json:
        _print_json(items)
    else:
        if not items:
            print("(no compute resource announcements)")
        for r in items:
            task_s = f" task={r['task_id']}" if r["task_id"] else ""
            note_s = f" | {r['note']}" if r["note"] else ""
            print(
                f"{r['id']:16s} | host={r['host']:10s} | {r['resource']:24s} | "
                f"owner={r['owner_id']} ({r['owner_name']}){task_s}{note_s}"
            )
    return 0


def cmd_resource_set(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        res = db.set_resource(
            conn,
            resource_id=args.id,
            host=args.host,
            resource=args.resource,
            owner_id=args.owner,
            owner_name=args.owner_name,
            task_id=args.task,
            note=args.note,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        _print_json(res)
    else:
        print(
            f"[resource] {res['id']} @ {res['host']}: {res['resource']} "
            f"(owner={res['owner_id']}, task={res['task_id'] or '-'})"
        )
    return 0


def cmd_resource_clear(args: argparse.Namespace) -> int:
    db.init_db()
    conn = db.connect()
    try:
        deleted = db.delete_resource(conn, args.id)
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        _print_json({"deleted": deleted})
    else:
        print(f"[resource cleared] {deleted['id']} ({deleted['host']} {deleted['resource']})")
    return 0


def _print_bus_item(item):
    print(f"- [#{item['id']}] {item['kind']} → {item['target_owner']} "
          f"task={item['task_id'] or '-'} session={item['session_name'] or '-'} "
          f"{item['summary'] or item['payload'].get('message', '')}")


def cmd_bus(args):
    db.init_db()
    conn = db.connect()
    try:
        if args.action == "send":
            payload = json.loads(args.payload_json)
            if not isinstance(payload, dict):
                raise ValueError("--payload-json must contain an object")
            if args.message is not None:
                payload["message"] = args.message
            content = json.dumps([args.sender, args.task, args.summary, payload], sort_keys=True)
            event = db.push_agent_event(
                conn, target_owner=args.to, kind=args.kind, source=args.sender, task_id=args.task,
                session_name=args.session, summary=args.summary, payload=payload,
                fingerprint=hashlib.sha256(content.encode()).hexdigest(),
            )
            result = {"event": event, "deduplicated": event is None}
        elif args.action == "ack":
            result = {"acked": db.ack_agent_events(conn, event_id=args.event_id,
                                                   target_owner=args.owner, ack_all=args.all)}
        else:
            result = {"items": db.list_agent_events(conn, target_owner=args.owner,
                                                    status=args.status, limit=args.limit)}
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        conn.close()
    if args.json:
        _print_json(result)
    elif args.action == "ack":
        print(f"{result['acked']} acknowledged")
    elif args.action == "send":
        if event:
            _print_bus_item(event)
        else:
            print("Duplicate event skipped")
    else:
        for item in result["items"]:
            _print_bus_item(item)
    return 0


def cmd_wakeup(args: argparse.Namespace) -> int:
    """One-shot anti-amnesia context recovery bundle for a commander after compaction or cold start."""
    owner_id = args.owner_id.strip()
    db.init_db()
    conn = db.connect()
    try:
        memo = memos.read_memo(owner_id, conn=conn) if memos.MEMO_OWNER_RE.fullmatch(owner_id) else None
        unread_events = db.list_agent_events(conn, target_owner=owner_id, limit=None)
        role = (Path.home() / ".gemini/config/roles") / f"{owner_id}.md"
        if not role.is_file() and (owner_id == "chief" or owner_id.endswith("-commander")):
            role = role.parent / ("l1-chief.md" if owner_id == "chief" else "l2-commander.md")
        role_path = str(role) if memos.MEMO_OWNER_RE.fullmatch(owner_id) and role.is_file() else None
        include_unassigned = owner_id == "chief"
        unread_inbox = db.list_inbox(
            conn,
            unread_only=True,
            owner=owner_id,
            include_unassigned=include_unassigned,
        )
        unread_task_ids = {
            str(it.get("task_id") or "")
            for it in unread_inbox
            if it.get("task_id")
        } | {
            str(ev.get("task_id") or "")
            for ev in unread_events
            if ev.get("task_id")
        }
        all_owned = db.list_tasks(conn, owner_id=owner_id)
        active_tasks = []
        for t in all_owned:
            if t["status"] in ("done", "archived") and t["id"] not in unread_task_ids:
                continue
            evs = db.get_task_events(conn, t["id"])
            dos = (
                knowledge.read_dossier(t["id"], conn=conn)
                if knowledge.DOSSIER_TASK_ID_RE.fullmatch(t["id"])
                else None
            )
            active_tasks.append(
                {
                    "id": t["id"],
                    "namespace": t["namespace"],
                    "title": t["title"],
                    "status": t["status"],
                    "priority": t["priority"],
                    "domain": t["domain"],
                    "owner_id": t["owner_id"],
                    "codex_sessions": t["codex_sessions"],
                    "summary": t["summary"],
                    "updated_at": t["updated_at"],
                    "dossier": dos,
                    "recent_events": evs[-5:],
                }
            )
        resources = db.list_resources(conn)
    finally:
        conn.close()

    payload = {
        "generated_at": db.now_iso(),
        "owner_id": owner_id,
        "memo": memo,
        "role_manual": role_path,
        "unread_events": unread_events,
        "unread_event_count": len(unread_events),
        "active_task_count": len(active_tasks),
        "active_tasks": active_tasks,
        "resources": resources,
        "unread_inbox_count": len(unread_inbox),
        "unread_inbox": unread_inbox,
    }
    if args.json:
        _print_json(payload)
        return 0

    print(f"# Wakeup Bundle: `{owner_id}` @ {payload['generated_at']}")
    if role_path:
        print(f"**压缩或冷启后请先核对角色与 Skill 路由**  \n`{role_path}`")
    print("\n## 1. 个人备忘录")
    if memo and memo.get("exists"):
        print(memo["content"].rstrip())
    else:
        print(f"*(尚未建立 `knowledge/memos/{owner_id}.md`)*")

    print(f"\n## 2. 名下活跃任务 ({len(active_tasks)}/3)")
    if len(active_tasks) > 3:
        print("> 提示：当前名下活跃任务超过 3 个，可考虑按细分方向分裂或交接（`cc task assign`）。")
    if not active_tasks:
        print("*(当前无活跃任务)*")
    for t in active_tasks:
        codex_s = ", ".join(t["codex_sessions"]) or "-"
        print(f"\n### [{t['id']}] {t['title']}")
        print(f"- status: `{t['status']}` | ns: `{t['namespace']}` | P{t['priority']} | codex: `{codex_s}` | updated: `{t['updated_at']}`")
        if t["summary"]:
            print(f"- summary: {t['summary']}")
        dos = t.get("dossier")
        if dos and dos.get("exists"):
            print("#### 项目叮嘱与独立档案")
            print(dos["content"].rstrip())
        else:
            print("#### 项目叮嘱与独立档案\n*(暂无)*")
        print(f"#### 最近 {len(t['recent_events'])} 条进展")
        for ev in t["recent_events"]:
            b = ev["body"].replace("\n", " ").strip()
            print(f"- [{ev['created_at']}] ({ev['actor']} / {ev['kind']}) {ev['title']}: {b[:220]}")

    print(f"\n## 3. 共享算力资源通告板（通知性 · 非互斥，共 {len(resources)} 条）")
    if not resources:
        print("*(空)*")
    for r in resources:
        print(f"- `{r['id']}` @ `{r['host']}`: `{r['resource']}` — {r['owner_name']} (`{r['owner_id']}`) | task=`{r['task_id'] or '-'}` | {r['note']}")

    print(f"\n## 4. 名下未读 Inbox ({len(unread_inbox)})")
    if not unread_inbox:
        print("*(0 条未读)*")
    for it in unread_inbox:
        ch = f" choice={it['choice_code']}" if it["choice_code"] else ""
        msg = it["message"].replace("\n", " ").strip()
        print(f"- [#{it['id']}] {it['kind']} task={it['task_id']}{ch} @ {it['created_at']}: {msg[:180]}")
    print(f"\n## 5. 名下未读事件总线 ({len(unread_events)})")
    for item in unread_events:
        _print_bus_item(item)
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """Wait for unread inbox items or agent events."""
    db.init_db()
    while True:
        conn = db.connect()
        try:
            unread = db.list_inbox(
                conn,
                namespace=args.ns,
                unread_only=True,
                owner=args.owner,
                include_unassigned=args.include_unassigned,
            )
            owner = (args.owner or "").strip()
            bus = [] if args.no_bus else db.list_agent_events(
                conn, target_owner=None if owner in ("", "all") else owner, limit=None
            )
        finally:
            conn.close()

        if unread or bus:
            if args.json:
                _print_json({"event": "wakeup" if bus else "inbox_unread", "count": len(unread),
                             "items": unread, "bus_count": len(bus), "bus_items": bus})
            else:
                owner_tag = f" owner={args.owner}" if args.owner else ""
                print(f"=== Command Center Inbox Alert ({len(unread)} unread{owner_tag}) @ {db.now_iso()} ===")
                for item in bus:
                    _print_bus_item(item)
                for it in unread:
                    ch = f" choice={it['choice_code']}" if it["choice_code"] else ""
                    title = f" ({it['task_title']})" if it.get("task_title") else ""
                    ow = f" owner={it['task_owner_id']}" if it.get("task_owner_id") else ""
                    print(
                        f"- [#{it['id']}] ns={it['namespace']} | kind={it['kind']} | "
                        f"task={it['task_id']}{title}{ow}{ch} | @ {it['created_at']}\n"
                        f"  message: {it['message']}"
                    )
            return 0

        if args.once:
            if args.json:
                _print_json({"event": "empty", "count": 0, "items": []})
            else:
                print(f"[{db.now_iso()}] No unread inbox items.")
            return 0

        time.sleep(max(0.5, float(args.interval)))


def cmd_host(args: argparse.Namespace) -> int:
    db.init_db()
    act = args.action or "list"
    if act == "list":
        hosts = ssh_fleet.load_hosts()
        if args.json:
            _print_json(hosts)
        else:
            for h in hosts:
                en = "enabled" if h.get("enabled", True) else "disabled"
                gpu = "GPU" if h.get("gpu") else "CPU"
                print(f"{h['id']:14s} | ssh={h['ssh_target']:16s} | {gpu} | {en:8s} | {h.get('role', '')}")
        return 0
    if act == "probe":
        if args.host:
            snap = ssh_fleet.probe_single_host(ssh_fleet.get_host_config(args.host))
            if args.json:
                _print_json(snap)
            else:
                st = "ONLINE" if snap["ok"] else snap["status"].upper()
                print(f"[{snap['id']}] {st} rtt={snap.get('rtt_ms')}ms {snap.get('error', '')}")
                if snap.get("metrics"):
                    m = snap["metrics"]
                    print(f"  host={m['hostname']} load={m['loadavg']} mem={m['mem_used_mb']}/{m['mem_total_mb']}MB disk={m['disk_pct']}%")
                for g in snap.get("gpus") or []:
                    print(f"  GPU#{g['index']} {g['name']}: util={g['util_pct']}% mem={g['mem_used_mb']}/{g['mem_total_mb']}MB {g['temp_c']}C")
                for s in snap.get("tmux_sessions") or []:
                    print(f"  tmux [{s['session']}] ({s['kind']}) {s['state']} cwd={s['cwd']}")
        else:
            mon = ssh_fleet.FleetMonitor()
            snap = mon.probe_all()
            if args.json:
                _print_json(snap)
            else:
                for h in snap["hosts"]:
                    st = "ONLINE" if h["ok"] else h["status"].upper()
                    gpus = len(h.get("gpus") or [])
                    sess = len(h.get("tmux_sessions") or [])
                    print(f"{h['id']:14s} | {st:10s} | rtt={str(h.get('rtt_ms') or '-'):>5s}ms | gpus={gpus} | tmux={sess} | {h.get('error', '')}")
        return 0
    if act == "exec":
        res = ssh_fleet.exec_remote_command(
            args.host,
            args.cmd,
            cwd=args.cwd or "",
            timeout_sec=args.timeout,
            actor=args.actor,
        )
        if args.json:
            _print_json(res)
        else:
            if res["stdout"]:
                sys.stdout.write(res["stdout"])
                if not res["stdout"].endswith("\n"):
                    sys.stdout.write("\n")
            if res["stderr"]:
                sys.stderr.write(res["stderr"])
                if not res["stderr"].endswith("\n"):
                    sys.stderr.write("\n")
        return 0 if res["exit_code"] == 0 else (res["exit_code"] if 0 < res["exit_code"] < 255 else 1)
    if act == "tmux":
        t_act = args.tmux_action
        if t_act == "capture":
            cap = ssh_fleet.capture_remote_tmux(args.host, args.session, lines=args.lines)
            if args.json:
                _print_json(cap)
            else:
                print(cap["content"])
            return 0
        res = ssh_fleet.control_remote_tmux(
            args.host,
            t_act,
            session=args.session,
            text=args.text or "",
            submit_mode=args.mode,
            key=args.key or "",
            cwd=args.cwd or "",
            command=args.cmd or "",
            actor=args.actor,
        )
        if args.json:
            _print_json(res)
        else:
            print(f"[tmux:{t_act}] {args.host}:{args.session} ok ({res['duration_ms']}ms)")
        return 0
    if act == "audit":
        conn = db.connect()
        try:
            items = db.list_ssh_audit(conn, host_id=args.host, limit=args.limit)
        finally:
            conn.close()
        if args.json:
            _print_json(items)
        else:
            for r in items:
                print(f"#{r['id']} {r['created_at']} [{r['host_id']}] ({r['actor']}) {r['action']} exit={r['exit_code']} {r['duration_ms']}ms | {r['command'][:90]}")
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="cc.py",
        description="Multi-namespace AGY Command Center CLI & zero-token inbox sentinel.",
    )
    sub = ap.add_subparsers(dest="group", required=True)

    # ns
    ns_p = sub.add_parser("ns", help="Manage namespaces")
    ns_sub = ns_p.add_subparsers(dest="action", required=True)
    ns_c = ns_sub.add_parser("create", help="Create or update a namespace")
    ns_c.add_argument("--id", required=True)
    ns_c.add_argument("--name", required=True)
    ns_c.add_argument("--desc", default="")
    ns_c.add_argument("--color", default="#3b82f6")
    ns_c.add_argument("--json", action="store_true")
    ns_c.set_defaults(func=cmd_ns_create)

    ns_l = ns_sub.add_parser("list", help="List namespaces")
    ns_l.add_argument("--json", action="store_true")
    ns_l.set_defaults(func=cmd_ns_list)

    # task
    t_p = sub.add_parser("task", help="Manage tasks, choices, and timeline events")
    t_sub = t_p.add_subparsers(dest="action", required=True)

    t_u = t_sub.add_parser("upsert", help="Create or update a task")
    t_u.add_argument("--id", required=True)
    t_u.add_argument("--ns", "--namespace", dest="ns", default=None, help="Namespace (default: general on create)")
    t_u.add_argument("--title", default=None)
    t_u.add_argument("--domain", default=None)
    t_u.add_argument("--owner", default=None, help="Task owner_id for zero-crosstalk inbox routing")
    t_u.add_argument("--host", default=None, help="Target compute host (e.g., Fleet-Root, A100x4)")
    t_u.add_argument("--workdir", default=None, help="Remote project working directory")
    t_u.add_argument("--status", default=None, choices=db.VALID_TASK_STATUSES)
    t_u.add_argument("--priority", type=int, default=None, choices=[1, 2, 3])
    t_u.add_argument("--pinned", default=None, choices=["0", "1"])
    t_u.add_argument("--codex", "--session", dest="codex", default=None,
                     help="Comma-separated tmux session names bound to this task (Codex or Claude Code)")
    t_u.add_argument("--summary", default=None)
    t_u.add_argument("--detail-md", default=None, help="Full Markdown report for wide detail view")
    t_u.add_argument("--detail-file", default=None, help="Read full Markdown report from file (or '-' for stdin)")
    t_u.add_argument("--choices-json", default=None)
    t_u.add_argument("--links-json", default=None)
    t_u.add_argument("--actor", default=DEFAULT_ACTOR)
    t_u.add_argument("--log-body", default=None)
    t_u.add_argument("--clear-dispatch", action="store_true")
    t_u.add_argument("--no-log", action="store_true")
    t_u.add_argument("--json", action="store_true")
    t_u.set_defaults(func=cmd_task_upsert)

    t_log = t_sub.add_parser("log", help="Append a timeline event to a task")
    t_log.add_argument("--id", required=True)
    t_log.add_argument("--actor", required=True)
    t_log.add_argument("--kind", default="update", choices=db.VALID_EVENT_KINDS)
    t_log.add_argument("--title", default="")
    t_log.add_argument("--body", default=None)
    t_log.add_argument("--body-file", default=None, help="Read Markdown event body from file (or '-' for stdin)")
    t_log.add_argument("--meta-json", default=None)
    t_log.add_argument("--json", action="store_true")
    t_log.set_defaults(func=cmd_task_log)

    t_rep = t_sub.add_parser("reply", help="Post a formal Markdown reply to a user's question/comment")
    t_rep.add_argument("--id", required=True)
    t_rep.add_argument("--actor", default=DEFAULT_ACTOR)
    t_rep.add_argument("--title", default="")
    t_rep.add_argument("--body", default=None)
    t_rep.add_argument("--body-file", default=None, help="Read Markdown reply body from file (or '-' for stdin)")
    t_rep.add_argument("--reply-to", type=int, default=None, help="Target inbox ID (auto-links latest question if omitted)")
    t_rep.add_argument("--meta-json", default=None)
    t_rep.add_argument("--json", action="store_true")
    t_rep.set_defaults(func=cmd_task_reply)

    t_ch = t_sub.add_parser("choices", help="Publish approval choices and set status=pending_approval")
    t_ch.add_argument("--id", required=True)
    t_ch.add_argument("--json", default=None, help="Choices JSON array string")
    t_ch.add_argument("--choices-json", default=None, help="Choices JSON array string")
    t_ch.add_argument("--actor", default=DEFAULT_ACTOR)
    t_ch.add_argument("--prompt", default="")
    t_ch.add_argument("--prompt-file", default=None, help="Read Markdown decision prompt from file (or '-' for stdin)")
    t_ch.add_argument("--summary", default=None)
    t_ch.add_argument("--detail-file", default=None, help="Optionally update task detail_md from file (or '-' for stdin)")
    t_ch.add_argument("--out-json", action="store_true", help="Print updated task as JSON")
    t_ch.set_defaults(func=cmd_task_choices)

    t_l = t_sub.add_parser("list", help="List tasks")
    t_l.add_argument("--ns", "--namespace", dest="ns", default=None)
    t_l.add_argument("--status", default=None)
    t_l.add_argument("--domain", default=None)
    t_l.add_argument("--owner", default=None)
    t_l.add_argument("--json", action="store_true")
    t_l.set_defaults(func=cmd_task_list)

    t_s = t_sub.add_parser("show", help="Show task detail and timeline")
    t_s.add_argument("id")
    t_s.add_argument("--json", action="store_true")
    t_s.set_defaults(func=cmd_task_show)

    t_as = t_sub.add_parser("assign", help="Assign/hand over a task to another commander owner_id")
    t_as.add_argument("id")
    t_as.add_argument("--owner", required=True, help="Target commander owner_id")
    t_as.add_argument("--domain", default=None, help="Optional display domain name")
    t_as.add_argument("--host", default=None, help="Optional target host ID")
    t_as.add_argument("--workdir", default=None, help="Optional target project workdir")
    t_as.add_argument("--note", default="", help="Optional handoff note")
    t_as.add_argument("--no-wake", action="store_true", help="Skip auto-waking target host commander")
    t_as.add_argument("--actor", default=DEFAULT_ACTOR)
    t_as.add_argument("--json", action="store_true")
    t_as.set_defaults(func=cmd_task_assign)

    t_ctx = t_sub.add_parser("context", help="One-shot task context bundle (metadata + dossier + detail_md + recent timeline)")
    t_ctx.add_argument("id")
    t_ctx.add_argument("--json", action="store_true")
    t_ctx.set_defaults(func=cmd_task_context)

    t_st = t_sub.add_parser("status", help="Update task status or pin state")
    t_st.add_argument("id")
    t_st.add_argument("--status", default=None, choices=db.VALID_TASK_STATUSES)
    t_st.add_argument("--pinned", default=None, choices=["0", "1"])
    t_st.add_argument("--actor", default=DEFAULT_ACTOR)
    t_st.add_argument("--note", default="")
    t_st.add_argument("--json", action="store_true")
    t_st.set_defaults(func=cmd_task_status)

    # update (convenient alias for task log supporting --body-file)
    u_p = sub.add_parser("update", help="Append long Markdown progress updates to a task")
    u_sub = u_p.add_subparsers(dest="action", required=True)
    u_add = u_sub.add_parser("add", help="Add a progress update event")
    u_add.add_argument("--id", required=True)
    u_add.add_argument("--actor", default=DEFAULT_ACTOR)
    u_add.add_argument("--kind", default="update", choices=db.VALID_EVENT_KINDS)
    u_add.add_argument("--title", default="")
    u_add.add_argument("--body", default=None)
    u_add.add_argument("--body-file", default=None, help="Read Markdown update body from file (or '-' for stdin)")
    u_add.add_argument("--meta-json", default=None)
    u_add.add_argument("--json", action="store_true")
    u_add.set_defaults(func=cmd_task_log)

    # commander
    c_p = sub.add_parser("commander", help="Manage commanders roster")
    c_sub = c_p.add_subparsers(dest="action", required=True)
    c_s = c_sub.add_parser("set", help="Create or update a commander")
    c_s.add_argument("--id", required=True)
    c_s.add_argument("--ns", "--namespace", dest="ns", default="general")
    c_s.add_argument("--name", default=None)
    c_s.add_argument("--host", default=None, help="Host machine where this commander runs (e.g., Fleet-Root)")
    c_s.add_argument("--role", default=None)
    c_s.add_argument("--status", default=None, choices=db.VALID_COMMANDER_STATUSES)
    c_s.add_argument("--focus", default=None)
    c_s.add_argument("--codex", "--session", dest="codex", default=None,
                     help="Comma-separated tmux session names bound to this commander")
    c_s.add_argument("--json", action="store_true")
    c_s.set_defaults(func=cmd_commander_set)

    c_l = c_sub.add_parser("list", help="List commanders")
    c_l.add_argument("--ns", "--namespace", dest="ns", default=None)
    c_l.add_argument("--json", action="store_true")
    c_l.set_defaults(func=cmd_commander_list)

    # inbox
    i_p = sub.add_parser("inbox", help="Inspect and acknowledge user actions")
    i_sub = i_p.add_subparsers(dest="action", required=True)
    i_l = i_sub.add_parser("list", help="List inbox items")
    i_l.add_argument("--ns", "--namespace", dest="ns", default=None)
    i_l.add_argument("--unread", action="store_true")
    i_l.add_argument("--owner", default=None, help="Filter inbox items routed to owner_id")
    i_l.add_argument("--include-unassigned", action="store_true", help="Include unassigned / new_task / new_question items")
    i_l.add_argument("--json", action="store_true")
    i_l.set_defaults(func=cmd_inbox_list)

    i_a = i_sub.add_parser("ack", help="Acknowledge an inbox item (or --all)")
    i_a.add_argument("id", nargs="?", default=None)
    i_a.add_argument("--all", action="store_true")
    i_a.add_argument("--ns", "--namespace", dest="ns", default=None)
    i_a.add_argument("--note", default="")
    i_a.add_argument("--no-clear-dispatch", action="store_true")
    i_a.add_argument("--json", action="store_true")
    i_a.set_defaults(func=cmd_inbox_ack)

    # memo
    m_p = sub.add_parser("memo", help="Read and write personal commander Markdown memos")
    m_sub = m_p.add_subparsers(dest="action", required=True)

    m_l = m_sub.add_parser("list", help="List all commander memos")
    m_l.add_argument("--json", action="store_true")
    m_l.set_defaults(func=cmd_memo_list)

    m_r = m_sub.add_parser("read", help="Read a commander's memo (read-only for everyone)")
    m_r.add_argument("owner_id")
    m_r.add_argument("--json", action="store_true")
    m_r.set_defaults(func=cmd_memo_read)

    m_w = m_sub.add_parser("write", help="Write a commander's memo (strictly owner or user)")
    m_w.add_argument("--owner", required=True, help="Target memo owner_id")
    m_w.add_argument("--actor", required=True, help="Caller actor_id (must match --owner or be 'user')")
    m_w.add_argument("--file", default=None, help="Read Markdown content from file (or '-' for stdin)")
    m_w.add_argument("--content", default=None, help="Inline Markdown content")
    m_w.add_argument("--append", action="store_true", help="Append to existing memo instead of replacing")
    m_w.add_argument("--json", action="store_true")
    m_w.set_defaults(func=cmd_memo_write)

    # dossier
    d_p = sub.add_parser("dossier", help="Manage Git-tracked task dossiers & standing rules (knowledge/tasks/<TASK_ID>.md)")
    d_sub = d_p.add_subparsers(dest="action", required=True)

    d_l = d_sub.add_parser("list", help="List all task dossiers")
    d_l.add_argument("--json", action="store_true")
    d_l.set_defaults(func=cmd_dossier_list)

    d_r = d_sub.add_parser("read", help="Read a task dossier (readable by everyone)")
    d_r.add_argument("task_id")
    d_r.add_argument("--json", action="store_true")
    d_r.set_defaults(func=cmd_dossier_read)

    d_w = d_sub.add_parser("write", help="Write a task dossier (allowed: task owner, chief, or user)")
    d_w.add_argument("task_id")
    d_w.add_argument("--actor", required=True, help="Caller actor_id")
    d_w.add_argument("--file", default=None, help="Read Markdown content from file (or '-' for stdin)")
    d_w.add_argument("--content", default=None, help="Inline Markdown content")
    d_w.add_argument("--append", action="store_true", help="Append instead of replacing")
    d_w.add_argument("--json", action="store_true")
    d_w.set_defaults(func=cmd_dossier_write)

    # knowledge
    k_p = sub.add_parser("knowledge", help="Git-tracked knowledge exports and snapshots")
    k_sub = k_p.add_subparsers(dest="action", required=True)
    k_s = k_sub.add_parser("snapshot", help="Export tasks_snapshot.md and resources.md (and optionally git commit)")
    k_s.add_argument("--commit", action="store_true", help="Run git add knowledge/ && git commit if changed")
    k_s.add_argument("--message", default=None, help="Optional git commit message")
    k_s.add_argument("--json", action="store_true")
    k_s.set_defaults(func=cmd_knowledge_snapshot)

    # resource
    r_p = sub.add_parser("resource", help="Advisory (non-exclusive) shared compute resource announcements")
    r_sub = r_p.add_subparsers(dest="action", required=True)

    r_l = r_sub.add_parser("list", help="List compute resource announcements")
    r_l.add_argument("--host", default=None)
    r_l.add_argument("--owner", default=None)
    r_l.add_argument("--json", action="store_true")
    r_l.set_defaults(func=cmd_resource_list)

    r_s = r_sub.add_parser("set", help="Declare or update a compute resource announcement (non-exclusive)")
    r_s.add_argument("--id", required=True, help="Unique slug id (e.g., research-pwl)")
    r_s.add_argument("--host", required=True, help="Host name (e.g., research)")
    r_s.add_argument("--resource", required=True, help="Resource slice description (e.g., gpu:0-1 + cpu:108-127)")
    r_s.add_argument("--owner", required=True, help="Commander owner_id")
    r_s.add_argument("--owner-name", default=None, help="Optional commander display name")
    r_s.add_argument("--task", default="", help="Associated task_id")
    r_s.add_argument("--note", default="", help="Short note")
    r_s.add_argument("--json", action="store_true")
    r_s.set_defaults(func=cmd_resource_set)

    r_c = r_sub.add_parser("clear", help="Remove a compute resource announcement")
    r_c.add_argument("id")
    r_c.add_argument("--json", action="store_true")
    r_c.set_defaults(func=cmd_resource_clear)

    # wakeup
    wk_p = sub.add_parser("wakeup", help="One-shot anti-amnesia context recovery bundle for a commander")
    wk_p.add_argument("owner_id")
    wk_p.add_argument("--json", action="store_true")
    wk_p.set_defaults(func=cmd_wakeup)

    bus_p = sub.add_parser("bus", help="Send, inspect and acknowledge agent events")
    bus_p.set_defaults(func=cmd_bus, owner=None, status="unread", limit=30, json=False)
    actions = bus_p.add_subparsers(dest="action")
    send = actions.add_parser("send")
    send.add_argument("--to", required=True)
    send.add_argument("--kind", required=True, choices=("dispatch", "escalate", "codex_done", "codex_gone",
                                                                 "claude_done", "claude_gone", "note"))
    send.add_argument("--from", dest="sender", default="")
    send.add_argument("--task", default="")
    send.add_argument("--session", default="")
    send.add_argument("--summary", default="")
    send.add_argument("--message")
    send.add_argument("--payload-json", default="{}")
    listing = actions.add_parser("list")
    listing.add_argument("--owner")
    listing.add_argument("--status", choices=("unread", "acked", "all"), default="unread")
    listing.add_argument("--limit", type=int, default=30)
    ack = actions.add_parser("ack")
    ack.add_argument("event_id", nargs="?", type=int)
    ack.add_argument("--owner")
    ack.add_argument("--all", action="store_true")
    for action in (send, listing, ack):
        action.add_argument("--json", action="store_true")
        action.set_defaults(func=cmd_bus)

    # host (SSH remote fleet control)
    h_p = sub.add_parser("host", help="Inspect and control remote SSH fleet hosts (Fleet-Root, A100x4, A100-40G, ...)")
    h_p.set_defaults(func=cmd_host, action="list", json=False)
    h_sub = h_p.add_subparsers(dest="action")

    hl = h_sub.add_parser("list", help="List registered remote SSH hosts")
    hl.add_argument("--json", action="store_true")
    hl.set_defaults(func=cmd_host)

    hp = h_sub.add_parser("probe", help="Probe health, GPUs, and tmux sessions on remote host(s)")
    hp.add_argument("host", nargs="?", default=None)
    hp.add_argument("--json", action="store_true")
    hp.set_defaults(func=cmd_host)

    hx = h_sub.add_parser("exec", help="Execute a shell command on a remote SSH host")
    hx.add_argument("host")
    hx.add_argument("--cmd", "-c", required=True, help="Shell command to execute")
    hx.add_argument("--cwd", default="", help="Remote working directory")
    hx.add_argument("--timeout", type=float, default=30.0)
    hx.add_argument("--actor", default="cli")
    hx.add_argument("--json", action="store_true")
    hx.set_defaults(func=cmd_host)

    ht = h_sub.add_parser("tmux", help="Capture or control remote tmux sessions")
    ht.add_argument("host")
    ht.add_argument("tmux_action", choices=("capture", "new", "send", "keys", "kill"))
    ht.add_argument("session")
    ht.add_argument("--text", "-m", default="")
    ht.add_argument("--mode", choices=("enter", "queue"), default="enter")
    ht.add_argument("--key", default="")
    ht.add_argument("--cwd", default="")
    ht.add_argument("--cmd", default="")
    ht.add_argument("--lines", type=int, default=120)
    ht.add_argument("--actor", default="cli")
    ht.add_argument("--json", action="store_true")
    ht.set_defaults(func=cmd_host)

    ha = h_sub.add_parser("audit", help="View recent SSH remote execution audit logs")
    ha.add_argument("--host", default=None)
    ha.add_argument("--limit", type=int, default=30)
    ha.add_argument("--json", action="store_true")
    ha.set_defaults(func=cmd_host)

    # watch
    w_p = sub.add_parser("watch", help="Watch unread inbox and agent bus events")
    w_p.add_argument("--ns", "--namespace", dest="ns", default=None)
    w_p.add_argument("--owner", default=None, help="Route only unread items belonging to this owner_id")
    w_p.add_argument("--include-unassigned", action="store_true", help="Also match unassigned / new_task / new_question items")
    w_p.add_argument("--interval", type=float, default=3.0)
    w_p.add_argument("--no-bus", action="store_true", help="Watch the inbox only")
    w_p.add_argument("--once", action="store_true")
    w_p.add_argument("--json", action="store_true")
    w_p.set_defaults(func=cmd_watch)

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

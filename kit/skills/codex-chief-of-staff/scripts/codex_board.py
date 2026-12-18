#!/usr/bin/env python3
"""Read-only dashboard combining tmux sessions with Codex SQLite/JSONL ground truth."""

import argparse
import collections
import datetime
import json
import os
import re
import sqlite3
import shutil
import subprocess
import sys


CODEX_DIR = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


TMUX_BIN = shutil.which("tmux", path="/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)) or "tmux"

def fmt_ts(ts_sec):
    if not ts_sec:
        return "-"
    try:
        if ts_sec > 1e12:
            ts_sec = ts_sec / 1000.0
        return datetime.datetime.fromtimestamp(ts_sec).strftime("%m-%d %H:%M")
    except Exception:
        return "-"


def ro_connect(filename):
    path = os.path.join(CODEX_DIR, filename)
    if not os.path.exists(path):
        return None
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def load_codex_state():
    threads = {}
    con = ro_connect("state_5.sqlite")
    if con:
        try:
            cur = con.cursor()
            fields = {r[1] for r in cur.execute("PRAGMA table_info(threads)")}
            names = ("id", "title", "name", "cwd", "model", "reasoning_effort", "updated_at",
                     "archived", "tokens_used", "rollout_path")
            select = ", ".join(name if name in fields else "NULL" for name in names)
            filters = ["archived=0"] if "archived" in fields else []
            if "source" in fields:
                filters.append("""COALESCE(source,'') NOT LIKE '{"subagent"%'""")
            where = " WHERE " + " AND ".join(filters) if filters else ""
            order = " ORDER BY updated_at DESC" if "updated_at" in fields else ""
            rows = cur.execute("SELECT " + select + " FROM threads" + where + order + " LIMIT 200")
            for r in rows:
                threads[r[0]] = {
                    "id": r[0],
                    "title": (r[2] or r[1] or "").strip().replace("\n", " "),
                    "cwd": r[3] or "",
                    "model": r[4] or "",
                    "effort": r[5] or "",
                    "updated_at": r[6] or 0,
                    "tokens_used": r[8] or 0,
                    "rollout_path": r[9] or "",
                }
        except sqlite3.Error:
            pass
        finally:
            con.close()

    in_progress = collections.Counter()
    con = ro_connect("thread_history_1.sqlite")
    if con:
        try:
            for (tid,) in con.execute(
                "SELECT thread_id FROM thread_turns WHERE status = 'inProgress'"
            ).fetchall():
                in_progress[tid] += 1
        except sqlite3.Error:
            pass
        finally:
            con.close()

    queued = collections.Counter()
    con = ro_connect("queue_1.sqlite")
    if con:
        try:
            for (tid,) in con.execute("SELECT thread_id FROM queued_items").fetchall():
                queued[tid] += 1
        except sqlite3.Error:
            pass
        finally:
            con.close()

    goals = {}
    con = ro_connect("goals_1.sqlite")
    if con:
        try:
            for tid, obj, status in con.execute(
                "SELECT thread_id, objective, status FROM thread_goals WHERE status = 'active'"
            ).fetchall():
                goals[tid] = (obj or "").strip().replace("\n", " ")
        except sqlite3.Error:
            pass
        finally:
            con.close()

    last_user = {}
    hist_path = os.path.join(CODEX_DIR, "history.jsonl")
    if os.path.exists(hist_path):
        try:
            with open(hist_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                # Read tail ~2MB for fast lookup of recent sessions
                f.seek(max(0, size - 2 * 1024 * 1024))
                data = f.read().decode("utf-8", errors="replace")
            for line in data.splitlines():
                if not line.startswith("{"):
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                sid = d.get("session_id")
                ts = d.get("ts", 0)
                if sid and (sid not in last_user or ts >= last_user[sid][0]):
                    last_user[sid] = (ts, (d.get("text") or "").strip().replace("\n", " "))
        except Exception:
            pass

    return threads, in_progress, queued, goals, last_user


def inspect_tmux():
    try:
        out = subprocess.check_output(
            [TMUX_BIN, "list-sessions", "-F", "#{session_name}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []

    sessions = sorted(s.strip() for s in out.splitlines() if s.strip())
    results = []
    for name in sessions:
        info = {"session": name, "kind": "other"}
        try:
            pane_meta = subprocess.check_output(
                [
                    TMUX_BIN,
                    "list-panes",
                    "-t",
                    name,
                    "-F",
                    "#{pane_pid}\t#{pane_current_command}\t#{pane_current_path}",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
            ).splitlines()[0]
            pid, cmd, cwd = pane_meta.split("\t")
            info["pid"] = pid
            info["cmd"] = cmd
            info["cwd"] = cwd
        except Exception:
            results.append(info)
            continue

        try:
            pane_text = subprocess.check_output(
                [TMUX_BIN, "capture-pane", "-p", "-S", "-300", "-t", name],
                text=True,
                errors="replace",
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pane_text = ""

        lines = [l.strip() for l in pane_text.splitlines() if l.strip()]
        joined = "\n".join(lines[-50:])

        if cmd == "codex" or "codex" in name.lower():
            info["kind"] = "codex"
        elif cmd == "claude" or name.lower().startswith("claude"):
            info["kind"] = "claude"
        elif cmd in ("opencode", "opencode2") or name.lower().startswith("opencode"):
            info["kind"] = "opencode"
        elif cmd == "agy" or "agy" in name.lower():
            info["kind"] = "agy"
        elif "dsh" in name.lower():
            info["kind"] = "dsh"

        # Parse Codex TUI status bar
        m_model = re.search(r"(GPT-[0-9A-Za-z.\- ]+?)\s+·\s+([^\s·]+)\s+·\s+Context\s+(\d+)%\s+used", joined)
        if m_model:
            info["tui_model"] = m_model.group(1).strip()
            info["context_pct"] = int(m_model.group(3))
        else:
            m_ctx = re.search(r"Context\s+(\d+)%\s+used", joined)
            if m_ctx:
                info["context_pct"] = int(m_ctx.group(1))
            m_m2 = re.search(r"(GPT-[0-9A-Za-z.\-]+(?:\s+(?:Terra|Sol|Astra))?(?:\s+(?:low|medium|high|xhigh|max))?)", joined)
            if m_m2:
                info["tui_model"] = m_m2.group(1).strip()
        if info["kind"] == "opencode":
            m_oc = re.search(r"·\s*([^·\n]+?)\s+Company Gemini", joined)
            if m_oc:
                info["tui_model"] = m_oc.group(1).strip()

        footer_joined = "\n".join(lines[-45:])
        if info["kind"] == "claude":
            # Claude Code draws in the normal screen, so stale prompts linger in scrollback.
            # Judge its state from the visible screen only.
            try:
                visible = subprocess.check_output([TMUX_BIN, "capture-pane", "-p", "-t", name], text=True,
                                                  errors="replace", stderr=subprocess.DEVNULL)
                footer_joined = "\n".join(l.strip() for l in visible.splitlines() if l.strip())
            except Exception:
                pass
        m_work = re.findall(r"•\s*(?:Working|Compacting context|Thinking|Running)\s*\(([^)]+)\)", footer_joined)
        m_worked = re.findall(r"Worked for\s+([^\n•]+?)(?:\s*•\s*([A-Za-z0-9: ]+))?(?:\n|$)", joined)
        if info["kind"] == "claude" and ("trust this folder" in footer_joined or "Do you trust" in footer_joined):
            info["state"] = "Waiting (trust folder)"
        elif info["kind"] == "claude" and re.search(r"(?m)^\s*❯\s*\d*\.?\s*(Yes|No)\b|Do you want to", footer_joined):
            info["state"] = "Waiting (choice)"
        elif m_work:
            info["state"] = f"Working ({m_work[-1].split('•')[0].strip()})"
        elif "esc to interrupt" in footer_joined:
            info["state"] = "Working (active)"
        elif m_worked:
            dur, when = m_worked[-1]
            when = when.strip()
            info["state"] = f"Idle (last {dur.strip()}" + (f" @ {when})" if when else ")")
        else:
            info["state"] = "Idle" if info["kind"] in ("codex", "claude", "opencode") else "Active"

        info["goal_flag"] = "Goal active" in joined or "Goal ac" in joined

        # Extract candidate matching text from pane (exclude footer lines)
        body_lines = [
            l for l in lines
            if not l.startswith("› ")
            and "Context " not in l
            and "for agents" not in l
            and not l.startswith("└ Tip:")
        ]
        info["pane_tail"] = " | ".join(body_lines[-3:])[-200:] if body_lines else ""
        info["pane_text"] = pane_text
        results.append(info)
    attach_open_rollouts(results)
    return results


def attach_open_rollouts(panes):
    """Inspect process ancestry and open files once for the whole tmux snapshot."""
    by_pid = {str(p["pid"]): p for p in panes if p.get("kind") == "codex" and p.get("pid")}
    if not by_pid:
        return
    try:
        tree = subprocess.check_output(["ps", "-ax", "-o", "pid=,ppid="], text=True, timeout=.5)
        children = collections.defaultdict(list)
        for line in tree.splitlines():
            pid, parent = line.split()
            children[parent].append(pid)
        roots = {}
        for pane_pid in by_pid:
            stack = [pane_pid]
            while stack:
                pid = stack.pop()
                roots[pid] = pane_pid
                stack.extend(children[pid])
        report = subprocess.run(["lsof", "-nP", "-p", ",".join(roots), "-Fpn"],
                                capture_output=True, text=True, timeout=1.5)
        owner = None
        for line in report.stdout.splitlines():
            if line.startswith("p"):
                owner = roots.get(line[1:])
            elif owner and line.startswith("n") and line.endswith(".jsonl"):
                by_pid[owner].setdefault("open_rollouts", set()).add(line[1:])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def rollout_tail_text(rollout_path, max_bytes=32768):
    if not rollout_path or not os.path.exists(rollout_path):
        return ""
    try:
        with open(rollout_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", errors="replace").lower()
    except Exception:
        return ""


def match_thread(tmux_info, threads, last_user, tail_cache, in_progress):
    """Identify the rollout opened by the pane process or its children."""
    if tmux_info.get("kind") != "codex" or not threads:
        return None
    opened = tmux_info.get("open_rollouts", ())
    if opened:
        matches = [tid for tid, info in threads.items() if info.get("rollout_path") in opened]
        if len(matches) == 1:
            return matches[0]
    pane = tmux_info.get("pane_text", "")
    # 2. Direct UUID hit in pane
    uuids = re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", pane)
    for u in reversed(uuids):
        if u in threads:
            return u

    cwd = tmux_info.get("cwd", "")
    candidates = [t for t in threads.values() if (not cwd or t["cwd"] == cwd)]
    candidates.sort(key=lambda x: x["updated_at"], reverse=True)

    pane_low = pane.lower()
    is_working = tmux_info.get("state", "").startswith("Working")
    # Extract distinctive tokens from the bottom of the pane (paths, commits, identifiers)
    pane_bottom = "\n".join(pane.splitlines()[-35:])
    pane_tokens = set(
        tok.lower()
        for tok in re.findall(r"[A-Za-z0-9_.-]{7,}", pane_bottom)
        if tok.lower() not in {"context", "working", "interrupt", "default", "shortcuts", "compacted"}
    )

    best = None
    best_score = 0
    for t in candidates[:35]:
        tid = t["id"]
        score = 0
        if tid in last_user:
            utxt = last_user[tid][1]
            clean = re.sub(r"\s+", " ", utxt).strip()
            if len(clean) >= 10 and clean[:18].lower() in pane_low:
                score += 12
            for tok in re.findall(r"[A-Za-z0-9_./-]{6,}", clean):
                if tok.lower() in pane_low:
                    score += 3
        # Also cross-check distinctive pane tokens against rollout tail
        if pane_tokens and t.get("rollout_path"):
            if tid not in tail_cache:
                tail_cache[tid] = rollout_tail_text(t["rollout_path"])
            rtail = tail_cache[tid]
            hits = sum(1 for tok in pane_tokens if tok in rtail)
            score += min(hits, 6) * 4
        tm = (tmux_info.get("tui_model") or "").lower()
        if t["model"] and t["model"].lower().replace("-", " ") in tm.replace("-", " "):
            score += 3
        if is_working and in_progress.get(tid, 0) > 0:
            score += 8
        if score > best_score:
            best_score = score
            best = tid

    return best if best_score >= 4 else None


def main():
    parser = argparse.ArgumentParser(description="Inspect active tmux & Codex sessions.")
    parser.add_argument("--threads", type=int, default=12, help="Also show top N recent Codex threads")
    args = parser.parse_args()

    threads, in_progress, queued, goals, last_user = load_codex_state()
    tmux_list = inspect_tmux()
    tail_cache = {}

    print(f"=== tmux & Codex Board ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}) ===")
    if not tmux_list:
        print("(no active tmux sessions)")
    else:
        for item in tmux_list:
            sname = item["session"]
            kind = item["kind"]
            if kind != "codex":
                print(f"[{sname}] ({kind}) cmd={item.get('cmd','-')} cwd={item.get('cwd','-')}")
                continue
            tid = match_thread(item, threads, last_user, tail_cache, in_progress)
            tinfo = threads.get(tid) if tid else None
            ctx = item.get("context_pct")
            ctx_str = f"{ctx}%" if ctx is not None else "?"
            warn = " [WARN:CTX>=80%]" if (ctx is not None and ctx >= 80) else ""
            flags = []
            if tid and in_progress.get(tid, 0):
                flags.append(f"inProgress={in_progress[tid]}")
            if tid and queued.get(tid, 0):
                flags.append(f"queued={queued[tid]}")
            if (tid and tid in goals) or item.get("goal_flag"):
                flags.append("GOAL")
            flag_str = (" {" + ", ".join(flags) + "}") if flags else ""
            model_str = item.get("tui_model") or (f"{tinfo['model']} {tinfo['effort']}" if tinfo else "?")
            sid_str = tid[:18] if tid else "unmapped"
            title = tinfo["title"][:60] if tinfo else ""
            print(f"[{sname}] sid={sid_str} | {model_str} | ctx={ctx_str}{warn} | {item.get('state','')}{flag_str}")
            if title:
                print(f"    title: {title}")
            if tid and tid in last_user:
                uts, utxt = last_user[tid]
                print(f"    last_user ({fmt_ts(uts)}): {utxt[:130]}")
            if item.get("pane_tail"):
                print(f"    pane_tail: {item['pane_tail'][:140]}")

    print(f"\n=== Top {args.threads} Recent Non-Archived Codex Threads ===")
    recent = sorted(threads.values(), key=lambda x: x["updated_at"], reverse=True)[: args.threads]
    for t in recent:
        tid = t["id"]
        flags = []
        if in_progress.get(tid, 0):
            flags.append(f"inProgress={in_progress[tid]}")
        if queued.get(tid, 0):
            flags.append(f"queued={queued[tid]}")
        if tid in goals:
            flags.append("GOAL")
        fstr = (" [" + ",".join(flags) + "]") if flags else ""
        uts = fmt_ts(last_user[tid][0]) if tid in last_user else fmt_ts(t["updated_at"])
        print(f"  {tid} | {uts} | {t['model'] or '-':14s} {t['effort'] or '-':6s} | {t['title'][:58]}{fstr}")


if __name__ == "__main__":
    main()

"""Writing workspaces: a project space whose directory holds a LaTeX paper.

A namespace is a writing project when its local project directory has a root-level .tex
file with \\documentclass that has been built (PDF or latexmk record present). The workspace
view shows the project's AGY writer session next to the compiled PDF. Optional overrides in
data/workspaces.json ("writing" also covers a paper that has not been compiled yet):

    {"demo-paper": {"kind": "writing", "main_tex": "manuscript.tex"}, "demo-app": {"kind": "code"},
     "thesis": {"kind": "writing", "main_tex": "draft/root.tex", "extra_tex": ["response/response.tex"]}}

main_tex is the manuscript; extra_tex lists companion documents (response letter, cover
letter, supplement) shown as further PDF tabs and compiled alongside it.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import db
import sessions
import ssh_fleet

ROOT = Path(__file__).resolve().parents[1]
OVERRIDES = ROOT / "data" / "workspaces.json"
MAX_AGENTS = 6
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 30.0
_COMPILE_LOCKS: dict[str, threading.Lock] = {}


def _overrides() -> dict[str, Any]:
    try:
        data = json.loads(OVERRIDES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _project_dir(ns: str) -> Path | None:
    with closing(db.connect()) as conn:
        for project in db.list_projects(conn, host=ssh_fleet.LOCAL_HOST_ID):
            if project.get("namespace") == ns and project.get("path"):
                path = Path(project["path"]).expanduser()
                if path.is_dir():
                    return path
    return None


DOCCLASS_RE = re.compile(r"^[ \t]*\\documentclass[ \t]*(?:\[[^\]]*\])?[ \t]*\{([^}]+)\}", re.M)
SKIP_DIRS = {"node_modules", "build", "_minted", "__pycache__", "venv", ".venv"}


def _document_class(path: Path) -> str:
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:20000]
    except OSError:
        return ""
    found = DOCCLASS_RE.search(head)
    return found.group(1).strip() if found else ""


def _pdf_mtime(tex: Path) -> float:
    try:
        return tex.with_suffix(".pdf").stat().st_mtime
    except OSError:
        return 0.0


def tex_roots(project: Path, max_depth: int = 3, limit: int = 80) -> list[dict[str, Any]]:
    """Compilable documents under a project: .tex files with \\documentclass (standalone figures
    excluded), built ones first (newest PDF first), then shallower paths."""
    found = []
    base_depth = len(project.parts)
    for root, dirs, files in os.walk(project):
        depth = len(Path(root).parts) - base_depth
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS] if depth < max_depth else []
        for name in files:
            if not name.endswith(".tex"):
                continue
            tex = Path(root) / name
            doc_class = _document_class(tex)
            if not doc_class or doc_class == "standalone":
                continue
            built = _pdf_mtime(tex) > 0 or tex.with_suffix(".fdb_latexmk").exists()
            found.append({"path": str(tex.relative_to(project)), "class": doc_class, "built": built,
                          "pdf_mtime": int(_pdf_mtime(tex)), "depth": depth})
            if len(found) >= limit:
                break
    found.sort(key=lambda t: (not t["built"], -t["pdf_mtime"], t["depth"], t["path"]))
    return found


def _engine(tex: Path) -> str:
    """The engine latexmk used last time (from <name>.fdb_latexmk), pdflatex by default."""
    try:
        record = tex.with_suffix(".fdb_latexmk").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "pdflatex"
    found = re.search(r'(?m)^\["(pdflatex|xelatex|lualatex)"\]', record)
    return found.group(1) if found else "pdflatex"


def _doc_label(rel: str, index: int) -> str:
    low = rel.lower()
    for keys, label in ((("response", "rebuttal", "reply"), "回复审稿"), (("cover",), "Cover letter"),
                        (("supp", "appendix"), "附录"), (("slide", "beamer"), "Slides")):
        if any(k in low for k in keys):
            return label
    return "正文" if index == 0 else Path(rel).stem


def _doc_info(project: Path, rel: str, index: int) -> dict[str, Any]:
    tex = project / rel
    return {"tex": rel, "pdf": str(Path(rel).with_suffix(".pdf")), "dir": str(tex.parent),
            "label": _doc_label(rel, index), "engine": _engine(tex)}


def detect(ns: str, *, fresh: bool = False) -> dict[str, Any]:
    """kind is "writing" when the owner says so (data/workspaces.json) and a document exists, or
    automatically when the project root holds a built paper; anything else is "code"."""
    cached = _CACHE.get(ns)
    if cached and not fresh and time.monotonic() - cached[0] < _CACHE_TTL:
        return dict(cached[1])
    info: dict[str, Any] = {"ns": ns, "kind": "code", "path": "", "main_tex": "", "pdf": "", "engine": "",
                            "paper_dir": "", "setting": "auto", "docs": []}
    override = _overrides().get(ns) or {}
    setting = override.get("kind") if override.get("kind") in ("writing", "code") else "auto"
    info["setting"] = setting
    project = _project_dir(ns)
    if project and setting != "code":
        info["path"] = str(project)
        main = None
        if override.get("main_tex"):
            candidate = (project / str(override["main_tex"])).resolve()
            if candidate.is_file() and candidate.is_relative_to(project.resolve()):
                main = candidate
        if main is None:
            roots = tex_roots(project, max_depth=0 if setting == "auto" else 3)
            # Automatic detection only trusts a built paper at the root, so stray notes stay code.
            if roots and (setting == "writing" or roots[0]["built"]):
                main = project / roots[0]["path"]
        if main is not None:
            rel = main.relative_to(project.resolve()) if main.is_absolute() and main.is_relative_to(project.resolve()) \
                else main.relative_to(project)
            info.update(kind="writing", main_tex=str(rel), pdf=str(rel.with_suffix(".pdf")),
                        paper_dir=str(main.parent), engine=_engine(main))
            docs = [str(rel)]
            for extra in override.get("extra_tex") or []:
                candidate = (project / str(extra)).resolve()
                if candidate.is_file() and candidate.suffix == ".tex" and candidate.is_relative_to(project.resolve()) \
                        and str(candidate.relative_to(project.resolve())) not in docs:
                    docs.append(str(candidate.relative_to(project.resolve())))
            info["docs"] = [_doc_info(project, d, i) for i, d in enumerate(docs)]
    elif project:
        info["path"] = str(project)
    _CACHE[ns] = (time.monotonic(), info)
    return dict(info)


def settings(ns: str) -> dict[str, Any]:
    info = detect(ns, fresh=True)
    project = Path(info["path"]) if info["path"] else None
    with closing(db.connect()) as conn:
        row = conn.execute("SELECT name FROM namespaces WHERE id = ?", (ns,)).fetchone()
    return {
        **info,
        "name": row["name"] if row else ns,
        "main_override": str((_overrides().get(ns) or {}).get("main_tex") or ""),
        "extra_override": [str(x) for x in (_overrides().get(ns) or {}).get("extra_tex") or []],
        "candidates": tex_roots(project) if project else [],
    }


def save_settings(ns: str, *, name: str | None = None, path: str = "", kind: str = "auto",
                  main_tex: str = "", extra_tex: list[str] | None = None, color: str = "",
                  create: bool = False) -> dict[str, Any]:
    if kind not in ("auto", "writing", "code"):
        raise ValueError("类型只能是 auto / writing / code")
    directory = Path(os.path.expanduser(path.strip())) if path.strip() else None
    if directory is not None:
        if not directory.is_dir():
            raise ValueError(f"目录不存在: {directory}")
        directory = directory.resolve()
    extra_tex = [str(x).strip() for x in (extra_tex or []) if str(x).strip() and str(x).strip() != main_tex]
    if len(extra_tex) > 3:
        raise ValueError("附加文档最多 3 个")
    for doc in ([main_tex] if main_tex else []) + extra_tex:
        if directory is None and not _project_dir(ns):
            raise ValueError("先设置项目目录，才能选文档")
        base = directory or _project_dir(ns).resolve()
        target = (base / doc).resolve()
        if not (target.is_file() and target.is_relative_to(base) and target.suffix == ".tex"):
            raise ValueError(f"文档不在项目目录里: {doc}")
    with closing(db.connect()) as conn:
        exists = conn.execute("SELECT 1 FROM namespaces WHERE id = ?", (ns,)).fetchone()
        if create and exists:
            raise ValueError(f"项目 ID {ns} 已存在，换一个")
        if not create and not exists:
            raise ValueError(f"找不到项目 {ns}")
        if create or name is not None or color:
            row = conn.execute("SELECT * FROM namespaces WHERE id = ?", (ns,)).fetchone()
            db.create_or_update_namespace(conn, ns, (name if name is not None else (row["name"] if row else ns)) or ns,
                                          row["description"] if row else "",
                                          color or (row["color"] if row else "#3b82f6"))
        if directory is not None:
            # One directory per project space: release whatever the space pointed at before.
            conn.execute("UPDATE projects SET namespace = 'general' WHERE host = ? AND namespace = ? AND path != ?",
                         (ssh_fleet.LOCAL_HOST_ID, ns, str(directory)))
            db.upsert_project(conn, host=ssh_fleet.LOCAL_HOST_ID, path=str(directory), name=directory.name,
                              namespace=ns, has_git=(directory / ".git").exists(), source="manual")
        conn.commit()
    overrides = _overrides()
    entry = {k: v for k, v in (overrides.get(ns) or {}).items() if k not in ("kind", "main_tex", "extra_tex")}
    if kind != "auto":
        entry["kind"] = kind
    if main_tex and kind != "code":
        entry["main_tex"] = main_tex
    if extra_tex and kind != "code":
        entry["extra_tex"] = extra_tex
    if entry:
        overrides[ns] = entry
    else:
        overrides.pop(ns, None)
    OVERRIDES.parent.mkdir(parents=True, exist_ok=True)
    tmp = OVERRIDES.with_suffix(".tmp")
    tmp.write_text(json.dumps(overrides, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, OVERRIDES)
    _CACHE.pop(ns, None)
    return settings(ns)


def kinds(namespaces: list[str]) -> dict[str, str]:
    return {ns: detect(ns)["kind"] for ns in namespaces}


def _doc(info: dict[str, Any], index: int) -> dict[str, Any] | None:
    docs = info.get("docs") or []
    return docs[index] if 0 <= index < len(docs) else None


def pdf_path(ns: str, doc: int = 0) -> Path | None:
    info = detect(ns)
    entry = _doc(info, doc) if info["kind"] == "writing" else None
    if not entry:
        return None
    path = Path(info["path"]) / entry["pdf"]
    return path if path.is_file() else None


def _agy_working(session: str) -> bool:
    try:
        screen = subprocess.run(["tmux", "capture-pane", "-p", "-t", f"={session}:"], capture_output=True,
                                text=True, errors="replace", timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    footer = "\n".join([line for line in screen.splitlines() if line.strip()][-6:])
    return "esc to cancel" in footer or "esc to interrupt" in footer


def _tmux_sessions() -> dict[str, dict[str, Any]]:
    """session name -> {activity, label}, in one tmux round trip. activity is the unix time of the
    session's last output, which is how the workspace knows which AGY the owner was just using."""
    try:
        out = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}\t#{session_activity}\t#{@cc_label}"],
                             capture_output=True, text=True, errors="replace", timeout=3)
    except (OSError, subprocess.SubprocessError):
        return {}
    found: dict[str, dict[str, Any]] = {}
    for line in out.stdout.splitlines() if out.returncode == 0 else []:
        name, _, rest = line.partition("\t")
        stamp, _, label = rest.partition("\t")
        try:
            activity = int(stamp)
        except ValueError:
            activity = 0
        found[name] = {"activity": activity, "label": label.strip()}
    return found


def agents(ns: str, meta: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Writer sessions of a project: write-<ns> is agent 1, write-<ns>-<n> are the others.
    The tab label lives with the session as the tmux user option @cc_label."""
    meta = _tmux_sessions() if meta is None else meta
    pattern = re.compile(r"^write-" + re.escape(ns) + r"(?:-(\d+))?$")
    found = []
    for name, info in meta.items():
        match = pattern.match(name)
        if match:
            index = int(match.group(1) or 1)
            found.append({"session": name, "index": index, "label": info["label"] or f"agent {index}",
                          "working": _agy_working(name), "closable": True})
    return sorted(found, key=lambda a: a["index"])


MAX_CONSOLE_COMMANDERS = 4


def console_sessions(ns: str) -> tuple[list[dict[str, Any]], str]:
    """What the writing console may attach to for this project, plus which one to attach to first.

    The owner works on the paper through the task cards, so the AGY they were last using is usually
    a task commander (Acmd_<task-id>), not one of the project's own write-<ns> sessions. Ordering is
    stable (commanders, then writers) so tabs don't jump around between 4 s polls; `recommended` is
    the most recently active session of the project, which is what a fresh page should re-attach to
    instead of spawning another writer.
    """
    meta = _tmux_sessions()
    writers = agents(ns, meta)
    taken = {a["session"] for a in writers}
    try:
        with closing(db.connect()) as conn:
            tasks = [t for t in db.list_tasks(conn)
                     if t.get("namespace") == ns and str(t.get("status") or "") != "archived"]
    except Exception:
        tasks = []
    commanders = []
    for task in tasks:
        name = "Acmd_" + str(task.get("id") or "").lower()
        if not name or name in taken or name not in meta:
            continue
        commanders.append({
            "session": name,
            "index": 0,
            "label": f"总管·{task['id']}",
            "title": str(task.get("title") or "")[:40],
            "working": _agy_working(name),
            "closable": False,
        })
    commanders.sort(key=lambda a: -meta[a["session"]]["activity"])
    commanders = sorted(commanders[:MAX_CONSOLE_COMMANDERS], key=lambda a: a["session"])
    ordered = commanders + writers
    if not ordered:
        return [], ""
    best = max(ordered, key=lambda a: meta.get(a["session"], {}).get("activity", 0))
    return ordered, best["session"]


def create_agent(ns: str, label: str = "") -> dict[str, Any]:
    info = detect(ns, fresh=True)
    if info["kind"] != "writing":
        raise ValueError(f"{ns} 不是写作项目")
    taken = {a["index"] for a in agents(ns)}
    if len(taken) >= MAX_AGENTS:
        raise ValueError(f"一个项目最多同时开 {MAX_AGENTS} 个写作 agent")
    index = next(i for i in range(1, MAX_AGENTS + 2) if i not in taken)
    name = f"write-{ns}" if index == 1 else f"write-{ns}-{index}"
    res = sessions.spawn("writer", name=name, cwd=info["paper_dir"] or info["path"])
    if label.strip():
        try:
            set_label(name, label)
        except ValueError:
            pass  # The agent is running; it just keeps its default tab name.
    return {**res, "session": name}


def set_label(session: str, label: str) -> None:
    if not session.startswith("write-") or not sessions.SESSION_RE.fullmatch(session):
        raise ValueError("只能给写作会话改名")
    label = " ".join(str(label or "").split())[:24]
    # set-option takes a pane target, so the exact-match form needs the trailing colon.
    target = f"={session}:"
    args = ["set-option", "-t", target, "@cc_label", label] if label else ["set-option", "-u", "-t", target, "@cc_label"]
    proc = subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=3)
    if proc.returncode != 0:
        raise ValueError(proc.stderr.strip() or f"找不到会话 {session}")


def status(ns: str) -> dict[str, Any]:
    """Detection plus live bits the workspace polls: PDF freshness and the writer agents."""
    info = detect(ns)
    for i, entry in enumerate(info["docs"]):
        pdf = pdf_path(ns, i)
        entry["pdf_mtime"] = int(pdf.stat().st_mtime) if pdf else 0
    info["pdf_mtime"] = info["docs"][0]["pdf_mtime"] if info["docs"] else 0
    if info["kind"] == "writing":
        info["agents"], info["recommended"] = console_sessions(ns)
    else:
        info["agents"], info["recommended"] = [], ""
    info["compiling"] = _COMPILE_LOCKS.get(ns, threading.Lock()).locked()
    return info


def _compile_script() -> Path:
    for base in (sessions.CONFIG, ROOT / "kit"):
        path = base / "bin" / "paper_compile.sh"
        if path.is_file():
            return path
    raise FileNotFoundError("缺少 paper_compile.sh，请重新运行 ./install.sh")


def _compile_one(project: Path, entry: dict[str, Any], timeout: float) -> dict[str, Any]:
    started = time.monotonic()
    # Shares a lock with the writer agents, so concurrent builds queue instead of clobbering .aux files.
    cmd = [str(_compile_script()), entry["dir"], Path(entry["tex"]).name]
    try:
        proc = subprocess.run(cmd, cwd=entry["dir"], capture_output=True, text=True, errors="replace", timeout=timeout)
        output, code = proc.stdout + proc.stderr, proc.returncode
    except subprocess.TimeoutExpired:
        output, code = f"编译超过 {int(timeout)} 秒，已停止", 124
    errors = [line for line in output.splitlines() if re.match(r"^\S+\.tex:\d+:", line) or line.startswith("! ")]
    return {
        "doc": entry["tex"],
        "label": entry["label"],
        "ok": code == 0,
        "seconds": round(time.monotonic() - started, 1),
        "errors": errors[:20],
        "log_tail": "\n".join(output.splitlines()[-40:]),
    }


def compile_pdf(ns: str, doc: int | None = None, timeout: float = 600.0) -> dict[str, Any]:
    """Compile one document (index into docs) or, with doc=None, all of them in order."""
    info = detect(ns, fresh=True)
    if info["kind"] != "writing":
        raise ValueError(f"{ns} 不是写作项目")
    targets = info["docs"] if doc is None else [d for d in [_doc(info, doc)] if d]
    if not targets:
        raise ValueError("没有这个文档")
    lock = _COMPILE_LOCKS.setdefault(ns, threading.Lock())
    if not lock.acquire(blocking=False):
        raise RuntimeError("正在编译中，请稍候")
    try:
        started = time.monotonic()
        results = [_compile_one(Path(info["path"]), entry, timeout) for entry in targets]
        failed = [r for r in results if not r["ok"]]
        return {
            "ok": not failed,
            "seconds": round(time.monotonic() - started, 1),
            "results": results,
            "errors": failed[0]["errors"] if failed else [],
            "log_tail": failed[0]["log_tail"] if failed else results[-1]["log_tail"],
        }
    finally:
        lock.release()

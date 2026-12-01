"""Writing workspaces: a project space whose directory holds a LaTeX paper.

A namespace is a writing project when its local project directory has a root-level .tex
file with \\documentclass that has been built (PDF or latexmk record present). The workspace
view shows the project's AGY writer session next to the compiled PDF. Optional overrides in
data/workspaces.json ("writing" also covers a paper that has not been compiled yet):

    {"rss-mk": {"kind": "writing", "main_tex": "manuscript.tex"}, "openpi": {"kind": "code"}}
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import db
import ssh_fleet

ROOT = Path(__file__).resolve().parents[1]
OVERRIDES = ROOT / "data" / "workspaces.json"
ENGINE_FLAGS = {"pdflatex": "-pdf", "xelatex": "-xelatex", "lualatex": "-lualatex"}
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


def _has_documentclass(path: Path) -> bool:
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:20000]
    except OSError:
        return False
    return any(line.lstrip().startswith("\\documentclass") for line in head.splitlines())


def _engine(tex: Path) -> str:
    """The engine latexmk used last time (from <name>.fdb_latexmk), pdflatex by default."""
    try:
        record = tex.with_suffix(".fdb_latexmk").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "pdflatex"
    found = re.search(r'(?m)^\["(pdflatex|xelatex|lualatex)"\]', record)
    return found.group(1) if found else "pdflatex"


def detect(ns: str, *, fresh: bool = False) -> dict[str, Any]:
    cached = _CACHE.get(ns)
    if cached and not fresh and time.monotonic() - cached[0] < _CACHE_TTL:
        return dict(cached[1])
    info: dict[str, Any] = {"ns": ns, "kind": "code", "path": "", "main_tex": "", "pdf": "",
                            "engine": "", "session": f"write-{ns}"}
    override = _overrides().get(ns) or {}
    project = _project_dir(ns)
    if project:
        info["path"] = str(project)
        main = None
        if override.get("main_tex"):
            candidate = (project / str(override["main_tex"])).resolve()
            if candidate.is_file() and candidate.is_relative_to(project.resolve()):
                main = candidate
        if main is None:
            mains = [p for p in sorted(project.glob("*.tex")) if _has_documentclass(p)]
            # Several roots: prefer the one whose PDF was built most recently.
            mains.sort(key=lambda p: p.with_suffix(".pdf").stat().st_mtime if p.with_suffix(".pdf").exists() else 0,
                       reverse=True)
            main = mains[0] if mains else None
        # A stray .tex note in a code repo is not a paper: require a build, or an explicit override.
        built = main is not None and (main.with_suffix(".pdf").exists() or main.with_suffix(".fdb_latexmk").exists())
        if main is not None and (built or override.get("kind") == "writing"):
            info.update(kind="writing", main_tex=main.name, pdf=main.with_suffix(".pdf").name, engine=_engine(main))
    if override.get("kind") == "code":
        info["kind"] = "code"
    _CACHE[ns] = (time.monotonic(), info)
    return dict(info)


def kinds(namespaces: list[str]) -> dict[str, str]:
    return {ns: detect(ns)["kind"] for ns in namespaces}


def pdf_path(ns: str) -> Path | None:
    info = detect(ns)
    if info["kind"] != "writing" or not info["pdf"]:
        return None
    path = Path(info["path"]) / info["pdf"]
    return path if path.is_file() else None


def status(ns: str) -> dict[str, Any]:
    """Detection plus live bits the workspace polls: PDF freshness and writer session state."""
    info = detect(ns)
    pdf = pdf_path(ns)
    stat = pdf.stat() if pdf else None
    info["pdf_mtime"] = int(stat.st_mtime) if stat else 0
    info["pdf_size"] = stat.st_size if stat else 0
    running = subprocess.run(["tmux", "has-session", "-t", "=" + info["session"]],
                             capture_output=True, timeout=3).returncode == 0
    info["session_running"] = running
    info["compiling"] = _COMPILE_LOCKS.get(ns, threading.Lock()).locked()
    return info


def compile_pdf(ns: str, timeout: float = 300.0) -> dict[str, Any]:
    info = detect(ns, fresh=True)
    if info["kind"] != "writing":
        raise ValueError(f"{ns} 不是写作项目")
    lock = _COMPILE_LOCKS.setdefault(ns, threading.Lock())
    if not lock.acquire(blocking=False):
        raise RuntimeError("正在编译中，请稍候")
    try:
        started = time.monotonic()
        cmd = ["latexmk", ENGINE_FLAGS.get(info["engine"], "-pdf"), "-interaction=nonstopmode",
               "-halt-on-error", "-file-line-error", info["main_tex"]]
        try:
            proc = subprocess.run(cmd, cwd=info["path"], capture_output=True, text=True,
                                  errors="replace", timeout=timeout)
            output, code = proc.stdout + proc.stderr, proc.returncode
        except subprocess.TimeoutExpired:
            output, code = f"编译超过 {int(timeout)} 秒，已停止", 124
        errors = [line for line in output.splitlines() if re.match(r"^\S+\.tex:\d+:", line) or line.startswith("! ")]
        return {
            "ok": code == 0,
            "seconds": round(time.monotonic() - started, 1),
            "command": " ".join(cmd),
            "errors": errors[:20],
            "log_tail": "\n".join(output.splitlines()[-40:]),
        }
    finally:
        lock.release()

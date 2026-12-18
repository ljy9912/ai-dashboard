"""Select which agent harness runs the upper-layer (commander) sessions.

The dashboard's commanders can run on either:
  - ``agy``      Antigravity CLI (Google OAuth, the original default)
  - ``opencode`` OpenCode CLI backed by the company Gemini relay

The choice is stored as ``CC_COMMANDER_HARNESS=agy|opencode`` in
``~/.gemini/config/command-center.env`` so both the dashboard and the shell
launchers (``launch_commander.sh`` / ``launch_l2.sh``) read the same switch.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

HARNESSES = ("agy", "opencode")
DEFAULT_HARNESS = "agy"
ENV_KEY = "CC_COMMANDER_HARNESS"
DEFAULT_OPENCODE_MODEL = "company/gemini-4-carbon"


def env_path() -> Path:
    """Path to command-center.env (COMMAND_CENTER_ENV overrides it, for tests)."""
    override = os.environ.get("COMMAND_CENTER_ENV", "").strip()
    return Path(override) if override else Path.home() / ".gemini" / "config" / "command-center.env"


def parse_env_file(path: Path | str | None = None) -> dict[str, str]:
    """Parse simple KEY=VALUE lines (comments and an optional ``export`` prefix ignored)."""
    p = Path(path) if path is not None else env_path()
    out: dict[str, str] = {}
    try:
        raw_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        out[key] = value.strip().strip('"').strip("'")
    return out


def normalize(value: str | None) -> str:
    v = (value or "").strip().lower()
    return v if v in HARNESSES else DEFAULT_HARNESS


def read_harness(path: Path | str | None = None) -> str:
    return normalize(parse_env_file(path).get(ENV_KEY))


def set_harness(value: str, path: Path | str | None = None) -> str:
    """Persist the harness choice, preserving all other lines in command-center.env."""
    harness = (value or "").strip().lower()
    if harness not in HARNESSES:
        raise ValueError(f"未知的总管 harness: {value!r}（可选: {', '.join(HARNESSES)}）")
    p = Path(path) if path is not None else env_path()
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines() if p.exists() else []
    except OSError:
        lines = []
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(ENV_KEY)}\s*=")
    new_line = f"{ENV_KEY}={harness}"
    out: list[str] = []
    replaced = False
    for ln in lines:
        if pattern.match(ln):
            if not replaced:
                out.append(new_line)
                replaced = True
            continue
        out.append(ln)
    if not replaced:
        out.append(new_line)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".command-center.env.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write("\n".join(out).rstrip("\n") + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return harness


def opencode_bin() -> str:
    candidates = [
        shutil.which("opencode"),
        str(Path.home() / ".opencode" / "bin" / "opencode"),
        str(Path.home() / ".local" / "bin" / "opencode"),
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def opencode_config_path() -> Path:
    override = os.environ.get("OPENCODE_CONFIG", "").strip()
    return Path(override) if override else Path.home() / ".config" / "opencode" / "opencode.json"


def _opencode_config() -> dict[str, Any]:
    try:
        data = json.loads(opencode_config_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def opencode_model(env: dict[str, str] | None = None) -> str:
    values = parse_env_file() if env is None else env
    explicit = (values.get("CC_OPENCODE_MODEL") or "").strip()
    if explicit:
        return explicit
    model = _opencode_config().get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    if isinstance(model, dict) and model.get("providerID") and model.get("model"):
        return f"{model['providerID']}/{model['model']}"
    return DEFAULT_OPENCODE_MODEL


def opencode_status(env: dict[str, str] | None = None) -> dict[str, Any]:
    cfg = _opencode_config()
    configured = bool(cfg.get("providers") or cfg.get("provider"))
    return {
        "installed": bool(opencode_bin()),
        "configured": configured,
        "binary": opencode_bin(),
        "config": str(opencode_config_path()),
        "model": opencode_model(env),
    }


def build_opencode_config_content(prompt: str = "", model: str = "") -> str:
    """OPENCODE_CONFIG_CONTENT JSON: force the model and (optionally) the build-agent prompt."""
    cfg: dict[str, Any] = {"model": model or DEFAULT_OPENCODE_MODEL}
    if (prompt or "").strip():
        cfg["agent"] = {"build": {"prompt": prompt}}
    return json.dumps(cfg, ensure_ascii=False)


def _agy_available() -> bool:
    if shutil.which("agy"):
        return True
    for cand in (Path.home() / ".local" / "bin" / "agy", Path.home() / ".gemini" / "bin" / "agy"):
        if cand.is_file() and os.access(cand, os.X_OK):
            return True
    return False


def status() -> dict[str, Any]:
    """Current harness plus the options the web UI can offer."""
    env = parse_env_file()
    oc = opencode_status(env)
    agy_ok = _agy_available()
    return {
        "current": normalize(env.get(ENV_KEY)),
        "options": [
            {
                "id": "agy",
                "label": "AGY（Antigravity）",
                "available": agy_ok,
                "detail": "Google OAuth / agy CLI",
            },
            {
                "id": "opencode",
                "label": "OpenCode（Company Gemini）",
                "available": bool(oc["installed"] and oc["configured"]),
                "detail": oc["model"],
            },
        ],
        "env_path": str(env_path()),
    }

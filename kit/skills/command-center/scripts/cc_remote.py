#!/usr/bin/env python3
"""Zero-dependency remote HTTPS client for `cc` on compute servers (e.g. Fleet-Root).

Talks to the central AGY Command Center board (`CC_API_URL`, e.g.
https://app.openlens.icu/cc) via Bearer token (`CC_API_TOKEN`).
Supports all `cc` commands including local `--*-file` resolution and blocking `cc watch`.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _load_env_file() -> None:
    cfg = Path.home() / ".gemini/config/command-center.env"
    if not cfg.is_file():
        return
    for raw in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _resolve_file_flags(argv: list[str]) -> list[str]:
    """Read local `--detail-file`, `--body-file`, `--prompt-file`, `--file` on the client host."""
    mapping = {
        "--detail-file": "--detail-md",
        "--body-file": "--body",
        "--prompt-file": "--prompt",
        "--file": "--content",
    }
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        matched_key = None
        file_val = None
        if tok in mapping and i + 1 < len(argv):
            matched_key = tok
            file_val = argv[i + 1]
            i += 2
        else:
            for k in mapping:
                if tok.startswith(k + "="):
                    matched_key = k
                    file_val = tok.split("=", 1)[1]
                    i += 1
                    break
        if matched_key is not None and file_val is not None:
            content = sys.stdin.read() if file_val == "-" else Path(file_val).read_text(encoding="utf-8")
            out.extend([mapping[matched_key], content])
            continue
        out.append(tok)
        i += 1
    return out


def _auto_tag_host(argv: list[str], host_id: str) -> list[str]:
    """Tag `task upsert` / `commander set` with local CC_HOST_ID if not explicitly passed."""
    if not host_id or len(argv) < 2:
        return argv
    is_task_upsert = argv[0] == "task" and argv[1] == "upsert"
    is_cmdr_set = argv[0] == "commander" and argv[1] == "set"
    if (is_task_upsert or is_cmdr_set) and not any(a == "--host" or a.startswith("--host=") for a in argv):
        return [*argv, "--host", host_id]
    return argv


def _rpc_call(api_url: str, token: str, argv: list[str], timeout: float = 25.0) -> dict:
    url = api_url.rstrip("/") + "/api/rpc/cc"
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url,
        data=json.dumps({"argv": argv}, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(body)
            msg = data.get("error") or body
        except Exception:
            msg = body or str(exc)
        raise RuntimeError(f"HTTP {exc.code}: {msg}") from exc


def _extract_watch_interval(argv: list[str]) -> float:
    for i, tok in enumerate(argv):
        if tok == "--interval" and i + 1 < len(argv):
            try:
                return max(1.0, float(argv[i + 1]))
            except ValueError:
                pass
        if tok.startswith("--interval="):
            try:
                return max(1.0, float(tok.split("=", 1)[1]))
            except ValueError:
                pass
    return 3.0


def main(raw_argv: list[str] | None = None) -> int:
    _load_env_file()
    api_url = os.environ.get("CC_API_URL", "").strip()
    token = os.environ.get("CC_API_TOKEN", "").strip()
    host_id = os.environ.get("CC_HOST_ID", "").strip()
    if not api_url:
        print("Error: CC_API_URL is not configured in ~/.gemini/config/command-center.env", file=sys.stderr)
        return 1

    argv = list(sys.argv[1:] if raw_argv is None else raw_argv)
    if not argv:
        argv = ["--help"]

    # Blocking `cc watch` polls via short `--once` RPCs so HTTP proxies never time out
    if argv[0] == "watch" and "--once" not in argv and "-h" not in argv and "--help" not in argv:
        interval = _extract_watch_interval(argv)
        poll_argv = [*argv, "--once"]
        is_json = "--json" in argv
        while True:
            try:
                res = _rpc_call(api_url, token, poll_argv, timeout=15.0)
                stdout = res.get("stdout", "")
                stderr = res.get("stderr", "")
                has_items = False
                if is_json and stdout.strip():
                    try:
                        parsed = json.loads(stdout)
                        has_items = parsed.get("event") != "empty" and bool(
                            parsed.get("count") or parsed.get("bus_count") or parsed.get("items") or parsed.get("bus_items")
                        )
                    except Exception:
                        has_items = bool(stdout.strip())
                elif stdout.strip() and "no unread inbox items" not in stdout.lower():
                    has_items = True
                if has_items:
                    if stdout:
                        sys.stdout.write(stdout)
                        sys.stdout.flush()
                    if stderr:
                        sys.stderr.write(stderr)
                        sys.stderr.flush()
                    return int(res.get("returncode", 0))
            except KeyboardInterrupt:
                return 130
            except Exception as exc:
                print(f"[cc watch retry] {exc}", file=sys.stderr, flush=True)
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                return 130

    try:
        resolved = _auto_tag_host(_resolve_file_flags(argv), host_id)
        res = _rpc_call(api_url, token, resolved)
    except Exception as exc:
        print(f"Error calling {api_url}: {exc}", file=sys.stderr)
        return 1

    if res.get("stdout"):
        sys.stdout.write(res["stdout"])
        sys.stdout.flush()
    if res.get("stderr"):
        sys.stderr.write(res["stderr"])
        sys.stderr.flush()
    return int(res.get("returncode", 0))


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Ensure ShellCrash / Clash selector groups stay on a healthy Japan (JP) node."""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request

CONTROLLER = "http://127.0.0.1:9999"
TARGET_GROUPS = ("Proxy", "GLOBAL", "OpenAI")
JP_KEYWORDS = ("日本", "jp", "japan", "tokyo", "osaka", "东京", "大阪")


def is_jp(name: str) -> bool:
    low = (name or "").lower()
    return any(k in low for k in JP_KEYWORDS)


def main() -> int:
    force_retest = "--force" in sys.argv
    try:
        raw = urllib.request.urlopen(f"{CONTROLLER}/proxies", timeout=4).read()
        proxies = json.loads(raw).get("proxies", {})
    except Exception as exc:
        print(f"Clash controller unreachable: {exc}", file=sys.stderr)
        return 1

    proxy_grp = proxies.get("Proxy") or {}
    current = proxy_grp.get("now") or ""
    if not force_retest and is_jp(current):
        # Verify GLOBAL is also aligned if it's a selector
        glob = proxies.get("GLOBAL") or {}
        if not (glob.get("type") == "Selector" and not is_jp(glob.get("now", "")) and current in glob.get("all", [])):
            print(f"Already on JP node: {current}")
            return 0

    candidates = [n for n in proxy_grp.get("all", []) if is_jp(n)]
    if not candidates:
        print("No Japan nodes found in Proxy group", file=sys.stderr)
        return 2

    best_node = None
    best_ms = 999999
    for name in candidates:
        q = urllib.parse.quote(name, safe="")
        url = f"{CONTROLLER}/proxies/{q}/delay?timeout=3500&url=https://www.gstatic.com/generate_204"
        try:
            r = json.loads(urllib.request.urlopen(url, timeout=5).read())
            ms = int(r.get("delay") or 0)
            print(f"  probe {name}: {ms}ms")
            if 0 < ms < best_ms:
                best_ms = ms
                best_node = name
        except Exception as exc:
            print(f"  probe {name}: failed ({exc})")

    chosen = best_node or candidates[0]
    for grp in TARGET_GROUPS:
        ginfo = proxies.get(grp) or {}
        if ginfo.get("type") == "Selector" and chosen in ginfo.get("all", []):
            g_enc = urllib.parse.quote(grp, safe="")
            req = urllib.request.Request(
                f"{CONTROLLER}/proxies/{g_enc}",
                data=json.dumps({"name": chosen}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="PUT",
            )
            urllib.request.urlopen(req, timeout=4).read()
            print(f"Switched [{grp}] -> {chosen} ({best_ms if best_node else '?'}ms)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

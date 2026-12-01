#!/usr/bin/env python3
"""Lightweight, non-blocking Antigravity + Codex proxy/network availability monitor.

Probes:
  1. Local proxy port reachability (auto-discovered from environment or macOS system proxy).
  2. Proxy egress IP / region (to spot geo-restricted nodes before AGY/Codex fail).
  3. Antigravity endpoint reachability & latency (daily-cloudcode-pa + generativelanguage).
  4. Codex endpoint reachability & latency (chatgpt.com codex backend + api.openai.com).
  5. Recent local AGY transcript & Codex rollout network/geo/EOF errors (last 60 min).

Never reads, logs, or returns any API keys, auth headers, or credentials.
"""

from __future__ import annotations

import collections
import concurrent.futures
import datetime as _dt
import http.client
import json
import os
import re
import socket
import ssl
import sys
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

RESTRICTED_COUNTRIES = {"CN", "HK", "MO", "RU", "BY", "IR", "KP", "SY", "CU", "VE"}

AGY_PRIMARY_URL = "https://daily-cloudcode-pa.googleapis.com"
AGY_SECONDARY_URL = "https://generativelanguage.googleapis.com"
CODEX_PRIMARY_URL = "https://chatgpt.com/backend-api/codex/responses"
CODEX_SECONDARY_URL = "https://api.openai.com/v1/models"
CLAUDE_DEFAULT_BASE_URL = "https://api.anthropic.com"

# The agy CLI keeps data in ~/.gemini/antigravity-cli; the Antigravity desktop app's agy uses
# ~/.gemini/antigravity. Scan both so CLI commanders and app sessions are covered.
AGY_BRAIN_DIRS = [Path.home() / ".gemini" / name / "brain" for name in ("antigravity-cli", "antigravity")]
CODEX_SESSIONS_DIR = Path.home() / ".codex" / "sessions"

# Per-service routing. Example data/network.json:
#   {"antigravity": {"proxy": "http://127.0.0.1:7890"}, "codex": {"proxy": "direct"}, "claude": {"proxy": "direct"}}
# A service without a "proxy" key falls back to discover_proxy(). Optional keys: "primary", "secondary"
# (override probe URLs) and "enabled": false (hide the service).
NETWORK_CONFIG = Path(__file__).resolve().parents[1] / "data" / "network.json"
SERVICE_KEYS = ("antigravity", "codex", "claude")

MAX_HISTORY = 24
RECENT_ERROR_WINDOW_SEC = 3600  # 60 min lookback for recent dialogue errors
ACTIVE_ERROR_ALERT_SEC = 1200   # 20 min window degrades live health badge

_ERROR_PATTERNS = [
    ("geo_blocked", re.compile(r"user location is not supported|unsupported_country|region.*not supported|country.*not supported", re.I)),
    ("eof_reset", re.compile(r"unexpected eof|:\s*eof\b|connection reset|broken pipe|stream reading error|stream closed|remote closed", re.I)),
    ("rate_limit", re.compile(r"\b429\b|resource_exhausted|too many requests|rate limit", re.I)),
    ("timeout", re.compile(r"deadline exceeded|timed out|context deadline|i/o timeout|connect timeout", re.I)),
    ("upstream_5xx", re.compile(r"\b50[0234]\b|bad gateway|service unavailable|internal server error|overloaded", re.I)),
]


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _parse_iso_ts(raw: str) -> float | None:
    if not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return _dt.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def discover_proxy() -> dict[str, Any]:
    """Read explicit proxy settings, then macOS manual proxy preferences."""
    for key in ("CC_PROXY_URL", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = os.environ.get(key, "").strip()
        if value:
            url = value if "://" in value else "http://" + value
            host, port = _parse_host_port(url)
            return dict(url=url, host=host, port=port, source="env")
    if sys.platform == "darwin":
        try:
            output = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True,
                                    text=True, timeout=1, check=True).stdout
            values = dict(re.findall(r"^\s*(\w+)\s*:\s*(.*?)\s*$", output, re.M))
            for key, scheme in (("HTTPS", "http"), ("HTTP", "http"), ("SOCKS", "socks5h")):
                host, port = values.get(key + "Proxy", ""), values.get(key + "Port", "")
                if values.get(key + "Enable") == "1" and host and port.isdigit() and 0 < int(port) < 65536:
                    address = f"[{host}]" if ":" in host and not host.startswith("[") else host
                    return dict(url=f"{scheme}://{address}:{port}", host=host.strip("[]"), port=int(port), source="macOS")
        except (OSError, subprocess.SubprocessError):
            pass
    return dict(url="", host="", port=0, source="direct")


def _parse_host_port(proxy_url):
    parsed = urllib.parse.urlsplit(proxy_url)
    return parsed.hostname or "", parsed.port or {"https": 443, "http": 80}.get(parsed.scheme, 1080)


def public_proxy(info):
    return {**info, "url": (f"{info['host']}:{info['port']}" if info['host'] else "")}


def load_network_config() -> dict[str, Any]:
    try:
        data = json.loads(NETWORK_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _normalize_proxy(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text.lower() == "direct":
        return ""
    return text if "://" in text else "http://" + text


def _codex_base_url() -> str:
    """Base URL of the active Codex model provider; "" means the built-in OpenAI endpoints."""
    try:
        text = (Path.home() / ".codex" / "config.toml").read_text(encoding="utf-8")
    except OSError:
        return ""
    top_level = re.split(r"(?m)^\s*\[", text, maxsplit=1)[0]
    provider = re.search(r'''(?m)^\s*model_provider\s*=\s*["']([^"']+)["']''', top_level)
    if not provider:
        return ""
    name = re.escape(provider.group(1))
    section = re.search(rf'''(?ms)^\s*\[model_providers\.(?:{name}|"{name}")\]\s*$(.*?)(?=^\s*\[|\Z)''', text)
    base = re.search(r'''(?m)^\s*base_url\s*=\s*["']([^"']+)["']''', section.group(1)) if section else None
    return base.group(1).strip().rstrip("/") if base else ""


def _claude_base_url() -> str:
    try:
        env = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8")).get("env") or {}
    except (OSError, ValueError, AttributeError):
        env = {}
    base = str(env.get("ANTHROPIC_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL") or "").strip()
    return (base or CLAUDE_DEFAULT_BASE_URL).rstrip("/")


def _api_url(base: str, path: str) -> str:
    # OpenAI-style base URLs often already end with /v1.
    return base + (path[3:] if base.endswith("/v1") and path.startswith("/v1/") else path)


def resolve_services() -> list[dict[str, Any]]:
    """Probe targets and route (proxy URL or "" for direct) of each monitored service."""
    cfg = load_network_config()
    fallback = discover_proxy()["url"]
    codex_base = _codex_base_url()
    claude_base = _claude_base_url()
    defaults = {
        "antigravity": ("Antigravity (Gemini)", AGY_PRIMARY_URL, AGY_SECONDARY_URL, 2200),
        "codex": ("Codex (OpenAI)",
                  _api_url(codex_base, "/v1/models") if codex_base else CODEX_PRIMARY_URL,
                  codex_base or CODEX_SECONDARY_URL, 2500),
        "claude": ("Claude Code (Anthropic)", _api_url(claude_base, "/v1/models"), claude_base, 2500),
    }
    services = []
    for key in SERVICE_KEYS:
        name, primary, secondary, warn_rtt_ms = defaults[key]
        entry = cfg.get(key) if isinstance(cfg.get(key), dict) else {}
        if entry.get("enabled") is False:
            continue
        services.append(dict(
            key=key, name=name,
            proxy=_normalize_proxy(entry["proxy"]) if "proxy" in entry else fallback,
            primary=str(entry.get("primary") or primary),
            secondary=str(entry.get("secondary") or secondary),
            warn_rtt_ms=warn_rtt_ms,
        ))
    return services


def _probe_proxy_tcp(host: str, port: int, timeout: float = 1.5) -> dict[str, Any]:
    if not host or not port:
        return {"ok": False, "rtt_ms": None, "error": "未检测到代理地址"}
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            rtt = round((time.monotonic() - t0) * 1000, 1)
            return {"ok": True, "rtt_ms": rtt, "error": ""}
    except Exception as exc:
        rtt = round((time.monotonic() - t0) * 1000, 1)
        return {"ok": False, "rtt_ms": rtt, "error": str(exc)}


def _python_http_probe(url: str, proxy_url: str, timeout: float = 6.0, read_body: bool = False) -> dict[str, Any]:
    """Probe HTTP/HTTPS directly via Python's modern OpenSSL (avoids old system curl/OpenSSL 1.1 TLS bugs)."""
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    path_q = parsed.path or "/"
    if parsed.query:
        path_q = f"{path_q}?{parsed.query}"

    p_host, p_port = _parse_host_port(proxy_url) if proxy_url else ("", 0)
    use_proxy = bool(p_host and p_port)
    conn: http.client.HTTPConnection | None = None
    t0 = time.monotonic()
    tls_ms: int | None = None
    try:
        if scheme == "https":
            ctx = ssl.create_default_context()
            if use_proxy:
                conn = http.client.HTTPSConnection(p_host, p_port, timeout=timeout, context=ctx)
                conn.set_tunnel(host, port)
            else:
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
            conn.connect()
            tls_ms = round((time.monotonic() - t0) * 1000)
            req_target = path_q
        else:
            if use_proxy:
                conn = http.client.HTTPConnection(p_host, p_port, timeout=timeout)
                req_target = url
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
                req_target = path_q
            conn.connect()

        conn.request(
            "GET",
            req_target,
            headers={
                "Host": host if (port in (80, 443)) else f"{host}:{port}",
                "User-Agent": "agy-command-center/3",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read(2048 if read_body else 128)
        total_ms = round((time.monotonic() - t0) * 1000)
        body = raw.decode("utf-8", errors="replace").strip() if read_body else ""
        return {
            "ok": resp.status > 0,
            "http_code": int(resp.status),
            "rtt_ms": total_ms,
            "tls_ms": tls_ms,
            "body": body,
            "error": "",
        }
    except Exception as exc:
        total_ms = round((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "http_code": 0,
            "rtt_ms": total_ms,
            "tls_ms": tls_ms,
            "body": "",
            "error": _simplify_curl_error(str(exc)),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _curl_probe(url: str, proxy_url: str, timeout: float = 6.0, read_body: bool = False) -> dict[str, Any]:
    """Run lightweight HTTP/HTTPS probe through proxy; prefers Python's modern OpenSSL for HTTP proxies."""
    proxy_scheme = (urllib.parse.urlparse(proxy_url).scheme or "http").lower() if proxy_url else ""
    if not proxy_url or (proxy_scheme == "http" and not urllib.parse.urlsplit(proxy_url).username):
        return _python_http_probe(url, proxy_url, timeout=timeout, read_body=read_body)

    cmd = [
        "curl",
        "-sS",
        "--connect-timeout",
        f"{min(timeout, 4.0):.1f}",
        "--max-time",
        f"{timeout:.1f}",
        "-w",
        "\n__CC_PROBE__%{http_code}|%{time_connect}|%{time_appconnect}|%{time_total}",
    ]
    if proxy_url:
        cmd.extend(["--proxy", proxy_url])
    if not read_body:
        cmd.extend(["-o", "/dev/null"])
    cmd.append(url)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 1.5,
        )
    except FileNotFoundError:
        return _urllib_probe_fallback(url, proxy_url, timeout=timeout, read_body=read_body)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "http_code": 0,
            "rtt_ms": round((time.monotonic() - t0) * 1000),
            "tls_ms": None,
            "body": "",
            "error": "请求超时",
        }
    except Exception as exc:
        return {
            "ok": False,
            "http_code": 0,
            "rtt_ms": round((time.monotonic() - t0) * 1000),
            "tls_ms": None,
            "body": "",
            "error": str(exc),
        }

    stdout = proc.stdout or ""
    stderr = (proc.stderr or "").strip()
    marker = "__CC_PROBE__"
    body = ""
    meta = ""
    if marker in stdout:
        body, meta = stdout.rsplit(marker, 1)
    parts = meta.strip().split("|")
    http_code = 0
    tls_ms = None
    total_ms = round((time.monotonic() - t0) * 1000)
    if len(parts) == 4:
        try:
            http_code = int(parts[0])
        except ValueError:
            http_code = 0
        try:
            app_s = float(parts[2])
            if app_s > 0:
                tls_ms = round(app_s * 1000)
        except ValueError:
            pass
        try:
            tot_s = float(parts[3])
            if tot_s > 0:
                total_ms = round(tot_s * 1000)
        except ValueError:
            pass

    if proc.returncode != 0 and http_code == 0:
        err_msg = _simplify_curl_error(stderr or f"curl exit {proc.returncode}")
        return {
            "ok": False,
            "http_code": 0,
            "rtt_ms": total_ms,
            "tls_ms": tls_ms,
            "body": "",
            "error": err_msg,
        }

    return {
        "ok": http_code > 0,
        "http_code": http_code,
        "rtt_ms": total_ms,
        "tls_ms": tls_ms,
        "body": body.strip()[:2048] if read_body else "",
        "error": "" if http_code > 0 else _simplify_curl_error(stderr),
    }


def _urllib_probe_fallback(url: str, proxy_url: str, timeout: float = 6.0, read_body: bool = False) -> dict[str, Any]:
    handlers: list[Any] = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "agy-command-center/3"})
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 200))
            body = resp.read(2048).decode("utf-8", errors="replace") if read_body else ""
            return {
                "ok": True,
                "http_code": code,
                "rtt_ms": round((time.monotonic() - t0) * 1000),
                "tls_ms": None,
                "body": body,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        body = ""
        if read_body:
            try:
                body = exc.read(1024).decode("utf-8", errors="replace")
            except Exception:
                pass
        return {
            "ok": True,
            "http_code": int(exc.code),
            "rtt_ms": round((time.monotonic() - t0) * 1000),
            "tls_ms": None,
            "body": body,
            "error": "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "http_code": 0,
            "rtt_ms": round((time.monotonic() - t0) * 1000),
            "tls_ms": None,
            "body": "",
            "error": str(exc)[:140],
        }


def _simplify_curl_error(err: str) -> str:
    low = err.lower()
    if "timed out" in low or "timeout" in low:
        return "连接/响应超时"
    if "could not resolve" in low:
        return "DNS 解析失败"
    if "connection refused" in low or "failed to connect" in low:
        return "代理或目标端口拒绝连接"
    if "ssl" in low or "tls" in low or "handshake" in low:
        return "TLS 握手失败/断流"
    if "empty reply" in low or "reset" in low or "eof" in low:
        return "连接中途重置 (EOF)"
    if "proxy" in low:
        return "代理隧道建立失败"
    return (err.splitlines()[-1] if err else "未知网络错误")[:120]


def _probe_egress(proxy_url: str) -> dict[str, Any]:
    """Identify current proxy egress IP, country/city, and ISP."""
    endpoints = [
        ("ipinfo", "https://ipinfo.io/json"),
        ("ipapi", "http://ip-api.com/json/?fields=status,country,countryCode,regionName,city,isp,org,query"),
        ("ipsb", "https://api.ip.sb/geoip"),
    ]
    for kind, url in endpoints:
        res = _curl_probe(url, proxy_url, timeout=5.0, read_body=True)
        if res["ok"] and res["http_code"] == 200 and res["body"]:
            try:
                data = json.loads(res["body"])
            except Exception:
                continue
            if kind == "ipinfo":
                country = str(data.get("country") or "").upper()
                city = str(data.get("city") or "")
                region = str(data.get("region") or "")
                org = str(data.get("org") or "")
                ip = str(data.get("ip") or "")
            elif kind == "ipapi":
                if data.get("status") != "success":
                    continue
                country = str(data.get("countryCode") or "").upper()
                city = str(data.get("city") or "")
                region = str(data.get("regionName") or "")
                org = str(data.get("org") or data.get("isp") or "")
                ip = str(data.get("query") or "")
            else:
                country = str(data.get("country_code") or "").upper()
                city = str(data.get("city") or "")
                region = str(data.get("region") or "")
                org = str(data.get("organization") or data.get("isp") or "")
                ip = str(data.get("ip") or "")
            restricted = country in RESTRICTED_COUNTRIES
            label_parts = [p for p in (country, city or region) if p]
            return {
                "ok": True,
                "ip": ip,
                "country": country,
                "region": region,
                "city": city,
                "org": org,
                "label": " · ".join(label_parts) if label_parts else (ip or "未知地区"),
                "geo_restricted": restricted,
                "geo_note": (
                    f"出口地区 {country} 极易触发 AGY/Codex 地区限制 (400)，建议切换美/日/新节点"
                    if restricted
                    else ""
                ),
                "rtt_ms": res["rtt_ms"],
                "error": "",
            }
    return {
        "ok": False,
        "ip": "",
        "country": "",
        "region": "",
        "city": "",
        "org": "",
        "label": "无法识别出口",
        "geo_restricted": False,
        "geo_note": "",
        "rtt_ms": None,
        "error": "出口 IP 查询超时或受阻",
    }


def _evaluate_service_probe(
    name: str,
    primary_url: str,
    secondary_url: str,
    proxy_url: str,
    *,
    ok_codes: set[int],
    warn_rtt_ms: int,
    slow_rtt_ms: int,
) -> dict[str, Any]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_pri = pool.submit(_curl_probe, primary_url, proxy_url, 6.0, False)
        f_sec = pool.submit(_curl_probe, secondary_url, proxy_url, 6.0, False)
        pri = f_pri.result()
        sec = f_sec.result()

    pri_code = pri["http_code"]
    sec_code = sec["http_code"]
    pri_rtt = pri["rtt_ms"]
    sec_rtt = sec["rtt_ms"]

    status = "ok"
    reason = "链路通畅"

    if not pri["ok"] or pri_code == 0:
        if sec["ok"] and sec_code in ok_codes:
            status = "degraded"
            reason = f"主域名异常（{pri['error'] or '不可达'}），备用域名可达"
        else:
            status = "down"
            reason = pri["error"] or "主备域名均不可达"
    elif pri_code == 403:
        status = "degraded"
        reason = "返回 HTTP 403（出口 IP 可能被风控/地区拦截）"
    elif pri_code == 429:
        status = "degraded"
        reason = "返回 HTTP 429（当前出口节点触发限流）"
    elif pri_code >= 500:
        status = "degraded"
        reason = f"上游返回 HTTP {pri_code}"
    elif pri_code not in ok_codes:
        status = "degraded"
        reason = f"异常状态码 HTTP {pri_code}"
    elif pri_rtt is not None and pri_rtt >= slow_rtt_ms:
        status = "degraded"
        reason = f"响应过慢 ({pri_rtt}ms)，易卡顿断流"
    elif pri_rtt is not None and pri_rtt >= warn_rtt_ms:
        status = "degraded"
        reason = f"延迟偏高 ({pri_rtt}ms)"
    elif not sec["ok"] or sec_code == 0:
        status = "degraded"
        reason = f"主域名正常 ({pri_rtt}ms)，备用探测超时"

    return {
        "name": name,
        "status": status,
        "reason": reason,
        "rtt_ms": pri_rtt if pri["ok"] else sec_rtt,
        "tls_ms": pri["tls_ms"],
        "http_code": pri_code,
        "primary": {
            "url": primary_url,
            "ok": pri["ok"] and pri_code in ok_codes,
            "http_code": pri_code,
            "rtt_ms": pri_rtt,
            "tls_ms": pri["tls_ms"],
            "error": pri["error"],
        },
        "secondary": {
            "url": secondary_url,
            "ok": sec["ok"] and sec_code in ok_codes,
            "http_code": sec_code,
            "rtt_ms": sec_rtt,
            "tls_ms": sec["tls_ms"],
            "error": sec["error"],
        },
    }


def _classify_error(text: str) -> str:
    for kind, pat in _ERROR_PATTERNS:
        if pat.search(text):
            return kind
    return "other"


def _tail_lines(path: Path, max_bytes: int = 65536) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # discard partial line
            raw = f.read()
        return raw.decode("utf-8", errors="replace").splitlines()
    except Exception:
        return []


def scan_recent_local_errors(now_ts: float | None = None) -> dict[str, Any]:
    """Read-only scan of recent AGY transcript & Codex rollout logs for real network/geo errors."""
    now_ts = now_ts or time.time()
    cutoff = now_ts - RECENT_ERROR_WINDOW_SEC
    agy_errors: list[dict[str, Any]] = []
    codex_errors: list[dict[str, Any]] = []

    # 1. Antigravity transcripts (only files modified within lookback window)
    agy_brains = [d for d in AGY_BRAIN_DIRS if d.is_dir()]
    if agy_brains:
        try:
            for conv_dir in (c for brain in agy_brains for c in brain.iterdir()):
                tlog = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    st = tlog.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff:
                    continue
                for line in _tail_lines(tlog, max_bytes=98304):
                    if '"ERROR' not in line and '"error"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    err_txt = str(obj.get("error") or "")
                    if not err_txt:
                        continue
                    if obj.get("type") != "ERROR_MESSAGE" and obj.get("status") != "ERROR":
                        continue
                    ts = _parse_iso_ts(str(obj.get("created_at") or ""))
                    if ts is None or ts < cutoff:
                        continue
                    kind = _classify_error(err_txt)
                    low_err = err_txt.lower()
                    is_net_err = kind != "other" or any(
                        tok in low_err
                        for tok in (
                            "api error",
                            "transport error",
                            "failed_precondition",
                            "unavailable",
                            "stream reading",
                            "proxy",
                            "tls",
                            "ssl",
                            "dns",
                            "http 4",
                            "http 5",
                            "connection",
                            "dial tcp",
                        )
                    )
                    if not is_net_err:
                        continue
                    agy_errors.append(
                        {
                            "service": "antigravity",
                            "kind": kind,
                            "ts": ts,
                            "time": _dt.datetime.fromtimestamp(ts).astimezone().strftime("%H:%M:%S"),
                            "age_sec": max(0, int(now_ts - ts)),
                            "conv_id": conv_dir.name[:8],
                            "message": err_txt[:180],
                        }
                    )
        except Exception:
            pass

    # 2. Codex rollouts (today & yesterday folders, only recently modified files)
    if CODEX_SESSIONS_DIR.is_dir():
        try:
            today = _dt.date.today()
            candidate_dirs = [
                CODEX_SESSIONS_DIR / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}"
                for d in (today, today - _dt.timedelta(days=1))
            ]
            for ddir in candidate_dirs:
                if not ddir.is_dir():
                    continue
                for rfile in ddir.glob("rollout-*.jsonl"):
                    try:
                        st = rfile.stat()
                    except OSError:
                        continue
                    if st.st_mtime < cutoff:
                        continue
                    for line in _tail_lines(rfile, max_bytes=65536):
                        low = line.lower()
                        if not any(
                            k in low
                            for k in (
                                "stream_error",
                                "reconnecting",
                                "unexpected eof",
                                "connection reset",
                                "429",
                                "502 bad gateway",
                                "503 service",
                                "timed out",
                                "unsupported_country",
                            )
                        ):
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        ts = _parse_iso_ts(str(obj.get("timestamp") or ""))
                        if ts is None or ts < cutoff:
                            continue
                        payload = obj.get("payload")
                        ev_type = payload.get("type") if isinstance(payload, dict) else ""
                        if ev_type not in ("error", "stream_error", "warning") and obj.get("type") != "error":
                            continue
                        msg = ""
                        if isinstance(payload, dict):
                            msg = str(payload.get("message") or payload.get("error") or "")
                        if not msg:
                            msg = str(obj.get("message") or obj.get("error") or "")
                        if not msg:
                            continue
                        kind = _classify_error(msg)
                        if kind == "other" and "reconnect" not in msg.lower():
                            continue
                        codex_errors.append(
                            {
                                "service": "codex",
                                "kind": kind,
                                "ts": ts,
                                "time": _dt.datetime.fromtimestamp(ts).astimezone().strftime("%H:%M:%S"),
                                "age_sec": max(0, int(now_ts - ts)),
                                "conv_id": rfile.stem[-8:],
                                "message": msg[:180],
                            }
                        )
        except Exception:
            pass

    agy_errors.sort(key=lambda x: x["ts"], reverse=True)
    codex_errors.sort(key=lambda x: x["ts"], reverse=True)
    combined = sorted(agy_errors + codex_errors, key=lambda x: x["ts"], reverse=True)[:12]

    def _summarize(errs: list[dict[str, Any]]) -> dict[str, Any]:
        recent_20m = [e for e in errs if e["age_sec"] <= ACTIVE_ERROR_ALERT_SEC]
        geo_recent = [e for e in recent_20m if e["kind"] == "geo_blocked"]
        return {
            "count_60m": len(errs),
            "count_20m": len(recent_20m),
            "geo_blocked_20m": len(geo_recent),
            "latest": errs[0] if errs else None,
        }

    return {
        "antigravity": _summarize(agy_errors),
        "codex": _summarize(codex_errors),
        "recent": combined,
    }


def _history_stats(items: list[dict[str, Any]]) -> dict[str, Any]:
    if not items:
        return {"samples": 0, "ok_rate": None, "avg_rtt_ms": None, "max_rtt_ms": None}
    ok_n = sum(1 for x in items if x.get("status") == "ok")
    rtts = [x["rtt_ms"] for x in items if isinstance(x.get("rtt_ms"), (int, float)) and x["rtt_ms"] > 0]
    return {
        "samples": len(items),
        "ok_rate": round(ok_n * 100.0 / len(items), 1),
        "avg_rtt_ms": round(sum(rtts) / len(rtts)) if rtts else None,
        "max_rtt_ms": round(max(rtts)) if rtts else None,
    }


_SHORT_NAMES = {"antigravity": "AGY", "codex": "Codex", "claude": "Claude"}
_EMPTY_ERRORS = {"count_60m": 0, "count_20m": 0, "geo_blocked_20m": 0, "latest": None}
_OK_CODES = {200, 301, 302, 400, 401, 404, 405}


def _proxy_down_result(svc: dict[str, Any], tcp: dict[str, Any]) -> dict[str, Any]:
    host, port = _parse_host_port(svc["proxy"])
    endpoint = lambda url: {"url": url, "ok": False, "http_code": 0, "rtt_ms": None, "tls_ms": None, "error": tcp["error"]}
    return {
        "name": svc["name"],
        "status": "down",
        "reason": f"本地代理 {host}:{port} 不可达",
        "rtt_ms": None,
        "tls_ms": None,
        "http_code": 0,
        "primary": endpoint(svc["primary"]),
        "secondary": endpoint(svc["secondary"]),
    }


def _route_info(proxy_url: str) -> dict[str, Any]:
    if not proxy_url:
        return {"mode": "direct", "proxy": "", "label": "直连"}
    host, port = _parse_host_port(proxy_url)
    return {"mode": "proxy", "proxy": f"{host}:{port}", "label": f"经代理 {host}:{port}"}


class NetworkMonitor:
    """Thread-safe background + on-demand network availability monitor."""

    def __init__(self, interval_sec: float = 45.0) -> None:
        self.interval_sec = interval_sec
        self._lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._snapshot: dict[str, Any] | None = None
        self._history: dict[str, collections.deque[dict[str, Any]]] = {
            key: collections.deque(maxlen=MAX_HISTORY) for key in SERVICE_KEYS
        }
        self._last_overall: str = ""

    def run_probe(self) -> dict[str, Any]:
        with self._probe_lock:
            checked_at = _now_iso()
            ts_short = _dt.datetime.now().strftime("%H:%M:%S")
            services = resolve_services()
            # The egress box describes the AGY route, the one that needs a foreign exit node.
            lead = next((s for s in services if s["key"] == "antigravity"), services[0] if services else None)
            egress_proxy = lead["proxy"] if lead else ""
            proxy_tcp: dict[str, dict[str, Any]] = {}
            for svc in services:
                if svc["proxy"] and svc["proxy"] not in proxy_tcp:
                    proxy_tcp[svc["proxy"]] = _probe_proxy_tcp(*_parse_host_port(svc["proxy"]))
            local_errors = scan_recent_local_errors()

            egress_down = bool(egress_proxy) and not proxy_tcp[egress_proxy]["ok"]
            if egress_down:
                egress = {
                    "ok": False, "ip": "", "country": "", "region": "", "city": "", "org": "",
                    "label": "代理未响应", "geo_restricted": False, "geo_note": "", "rtt_ms": None,
                    "error": proxy_tcp[egress_proxy]["error"],
                }
            results: dict[str, dict[str, Any]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(services) + 1) as pool:
                f_geo = None if egress_down else pool.submit(_probe_egress, egress_proxy)
                futures = {}
                for svc in services:
                    if svc["proxy"] and not proxy_tcp[svc["proxy"]]["ok"]:
                        results[svc["key"]] = _proxy_down_result(svc, proxy_tcp[svc["proxy"]])
                        continue
                    futures[svc["key"]] = pool.submit(
                        _evaluate_service_probe,
                        svc["name"],
                        svc["primary"],
                        svc["secondary"],
                        svc["proxy"],
                        ok_codes=_OK_CODES,
                        warn_rtt_ms=svc["warn_rtt_ms"],
                        slow_rtt_ms=4500,
                    )
                if f_geo is not None:
                    egress = f_geo.result()
                for key, future in futures.items():
                    results[key] = future.result()
            # Behind domain-split gateways, IP-check sites exit differently from Google/OpenAI,
            # so "geo_check": false keeps the egress display but trusts real dialogue errors instead.
            if load_network_config().get("geo_check") is False and egress.get("geo_restricted"):
                egress["geo_restricted"] = False
                egress["geo_note"] = "已关闭地区判定：分流网络下测 IP 站的出口不代表模型服务看到的出口，以实际对话报错为准"

            # Combine live probe with real recent dialogue errors & geo-restriction check
            for svc in services:
                res = results[svc["key"]]
                res["route"] = _route_info(svc["proxy"])
                if egress.get("geo_restricted") and svc["proxy"] == egress_proxy and res["status"] == "ok":
                    res["status"] = "degraded"
                    res["reason"] = f"出口地区 {egress['country']} 可能受地区限制"
                errs = local_errors.get(svc["key"]) or dict(_EMPTY_ERRORS)
                if errs["geo_blocked_20m"] > 0:
                    res["status"] = "down"
                    res["reason"] = f"近 20 分钟实测触发地区限制 ({errs['geo_blocked_20m']} 次)"
                elif errs["count_20m"] >= 2 and res["status"] == "ok":
                    res["status"] = "degraded"
                    res["reason"] = f"链路可达，但近 20 分钟出现 {errs['count_20m']} 次对话报错/断流"
                res["recent_errors"] = errs

            # Append to ring history
            with self._lock:
                for svc in services:
                    res = results[svc["key"]]
                    history = self._history[svc["key"]]
                    history.append({"time": ts_short, "status": res["status"],
                                    "rtt_ms": res["rtt_ms"], "http_code": res["http_code"]})
                    res["history"] = list(history)
                    res["stats"] = _history_stats(res["history"])

            # Overall status & plain-Chinese switching advice
            statuses = [r["status"] for r in results.values()]
            down_proxies = [url for url, tcp in proxy_tcp.items() if not tcp["ok"]]
            if down_proxies or "down" in statuses:
                overall = "down"
            elif "degraded" in statuses or egress.get("geo_restricted"):
                overall = "degraded"
            else:
                overall = "ok"

            agy_err = local_errors.get("antigravity") or _EMPTY_ERRORS
            if down_proxies:
                host, port = _parse_host_port(down_proxies[0])
                advice = f"本地代理 {host}:{port} 未响应，请检查代理服务与系统网络设置。"
            elif agy_err["geo_blocked_20m"] > 0 or egress.get("geo_restricted"):
                advice = f"当前出口（{egress['label']}）存在地区限制风险，强烈建议切换到美/日/新等稳定节点后点「立即复测」。"
            elif overall == "down":
                bad = [s for s in services if results[s["key"]]["status"] == "down"]
                tips = []
                if any(s["proxy"] for s in bad):
                    tips.append("经代理的服务建议切换备用代理节点")
                if any(not s["proxy"] for s in bad):
                    tips.append("直连的服务请检查服务地址或本机网络")
                advice = f"{'、'.join(s['name'] for s in bad)} 当前不可用，{'；'.join(tips)}，处理后点「立即复测」。"
            elif overall == "degraded":
                advice = "检测到延迟偏高、风控或近期对话断流波动，若对话明显卡顿建议切换备用代理节点并复测。"
            else:
                via = [_SHORT_NAMES[s["key"]] for s in services if s["proxy"]]
                direct = [_SHORT_NAMES[s["key"]] for s in services if not s["proxy"]]
                parts = []
                if via:
                    parts.append(f"{' / '.join(via)} 经代理（出口 {egress['label']}）")
                if direct:
                    parts.append(f"{' / '.join(direct)} 直连")
                advice = "，".join(parts) + "，链路均畅通，当前无需切换代理。"

            if egress_proxy:
                host, port = _parse_host_port(egress_proxy)
                proxy_box = {"url": f"{host}:{port}", "host": host, "port": port, **proxy_tcp[egress_proxy]}
            else:
                proxy_box = {"url": "", "host": "", "port": 0, "ok": False, "rtt_ms": None, "error": ""}
            proxy_box["used_by"] = [s["name"] for s in services if s["proxy"] and s["proxy"] == egress_proxy]

            snap = {
                "checked_at": checked_at,
                "interval_sec": self.interval_sec,
                "overall": overall,
                "advice": advice,
                "proxy": proxy_box,
                "egress": egress,
                **results,
                "recent_errors": local_errors["recent"],
            }
            with self._lock:
                prev_overall = self._last_overall
                self._last_overall = overall
                self._snapshot = snap
            snap["changed_from"] = prev_overall if prev_overall and prev_overall != overall else ""
            return snap

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            if self._snapshot is not None:
                return dict(self._snapshot)
        pending = {
            svc["key"]: {"name": svc["name"], "status": "pending", "reason": "探测中…", "rtt_ms": None,
                         "route": _route_info(svc["proxy"]), "history": [], "stats": {},
                         "recent_errors": {"count_60m": 0, "count_20m": 0}}
            for svc in resolve_services()
        }
        return {
            "checked_at": "",
            "interval_sec": self.interval_sec,
            "overall": "pending",
            "advice": "正在首次探测代理与 AGY / Codex / Claude 连通性…",
            "proxy": public_proxy(discover_proxy()),
            "egress": {"ok": False, "label": "探测中…", "geo_restricted": False},
            **pending,
            "recent_errors": [],
        }

    def get_summary(self) -> dict[str, Any]:
        snap = self.get_snapshot()
        egress = snap.get("egress") or {}
        summary = {
            "checked_at": snap.get("checked_at", ""),
            "overall": snap.get("overall", "pending"),
            "advice": snap.get("advice", ""),
            "egress_label": egress.get("label", ""),
            "geo_restricted": bool(egress.get("geo_restricted", False)),
            "recent_err_20m": 0,
        }
        for key, prefix in (("antigravity", "agy"), ("codex", "codex"), ("claude", "claude")):
            svc = snap.get(key) or {}
            summary[f"{prefix}_status"] = svc.get("status", "disabled" if not svc else "pending")
            summary[f"{prefix}_rtt_ms"] = svc.get("rtt_ms")
            summary["recent_err_20m"] += int((svc.get("recent_errors") or {}).get("count_20m", 0))
        return summary


if __name__ == "__main__":
    mon = NetworkMonitor()
    print(json.dumps(mon.run_probe(), ensure_ascii=False, indent=2))

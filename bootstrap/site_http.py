"""Unauthenticated website reader. Never dispatch browser parameters as admin operations."""
import base64
import gzip
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

from bootstrap import console
from bootstrap.api import SetupError

_LINK = re.compile(r"/s/([0-9a-f]{40})/")
# Limit peak memory when the internal JSON transfer contains a large page.
_SLOTS = threading.BoundedSemaphore(1)
_BASE = ("default-src 'none'; object-src 'none'; base-uri 'none'; worker-src 'none'; connect-src 'none'; "
         "style-src 'unsafe-inline' data:; ")
_PAGE = (_BASE + "frame-src 'none'; script-src 'unsafe-inline' data:; img-src data:; font-src data:; "
         "form-action 'none'; ")
_ISOLATED = _PAGE + "frame-ancestors 'self'; sandbox allow-scripts"
# Only a published site on its own origin can use browser storage. The CSP
# sandbox stays on the HTTP response and the live page cannot be embedded.
_PUBLISHED = _PAGE + "frame-ancestors 'none'; sandbox allow-scripts allow-same-origin"
_LOCKED = _BASE + "frame-ancestors 'self'; form-action 'self'"
_LOCK_FORM = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>访问群网站</title>
<style>body{margin:0;background:#f4f6f5;display:grid;place-items:center;min-height:100dvh;color:#203830;
font:16px system-ui}form{display:grid;gap:18px;padding:30px;border-radius:18px;background:white}
input,button{font:inherit;border-radius:9px;padding:12px;border:1px solid #bcc7c0}
button{background:#186a4f;border:none;color:white;cursor:pointer}</style>
<form method="post"><strong>这个群网站需要密码</strong>{error}
<input type="password" name="password" placeholder="访问密码" required maxlength="96" autocomplete="off">
<button>进入网站</button></form></html>"""


def domain_status(state, host):
    report = state.read("site-domains.json", {})
    if isinstance(report, dict) and isinstance(report.get("hosts"), dict):
        hosts = report["hosts"]
        fresh = time.time() - report.get("updated", 0) < 240
        status = hosts.get(host, "pending") if fresh else "offline"
        return {"hosts": sorted(h for h in hosts if hosts[h] == "ready"),
                "domain_status": status, "server_ip": report.get("address", "")}
    hosts = state.read("site-hosts.json", [])
    hosts = hosts if isinstance(hosts, list) else []
    return {"hosts": hosts, "domain_status": "ready" if host in hosts else "manual"}


def _accepts_gzip(value):
    for entry in value.lower().split(","):
        coding, _, options = entry.partition(";")
        if coding.strip() == "gzip":
            return not re.fullmatch(r"\s*q\s*=\s*0(?:\.0*)?\s*", options)
    return False


def _respond(handler, body, policy, status=200, *, compressed=False):
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if compressed:
        handler.send_header("Content-Encoding", "gzip")
    handler.send_header("Vary", "Accept-Encoding")
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("X-Robots-Tag", "noindex, nofollow")
    handler.send_header("Content-Security-Policy", policy)
    if policy == _PUBLISHED:
        handler.send_header("Cross-Origin-Opener-Policy", "same-origin")
        handler.send_header("Origin-Agent-Cluster", "?1")
    handler.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def website(handler):
    # Return False for *all* non-site paths so normal auth and Host validation still run.
    trusted = handler._trusted_host()
    path = handler.path.partition("?")[0]
    embedded = path.startswith("/api/sites/s/") and trusted
    match = _LINK.fullmatch(path.removeprefix("/api/sites") if embedded else path)
    if not match and (path != "/" or trusted):
        return False
    try:
        host = "" if trusted else urlsplit("//" + handler.headers.get("Host", "")).hostname
    except ValueError:
        return False
    if not trusted and not host:
        return False
    if embedded and (handler.command not in ("GET", "HEAD") or not handler._authorized()):
        handler._reject_post(403, {"error": "未授权。"})
        return True
    if not _SLOTS.acquire(timeout=8):
        handler._reject_post(503, {"error": "请稍后重试。"})
        return True
    try:
        password = ""
        if handler.command == "POST":
            peer = handler.server.access.client(handler.client_address[0], handler.headers)
            if not handler.server.sessions.allow_attempt("site:" + peer):
                handler._reject_post(429, {"error": "尝试过于频繁，请一分钟后重试。"})
                return True
            size = handler.headers.get("Content-Length", "")
            if (handler.headers.get_content_type() != "application/x-www-form-urlencoded"
                    or not re.fullmatch("[0-9]{1,4}", size) or not 0 < int(size) <= 2048
                    or handler.headers.get("Transfer-Encoding")):
                handler._reject_post(400, {"error": "请求无效。"})
                return True
            handler.connection.settimeout(8)
            body = parse_qs(handler.rfile.read(int(size)).decode(), max_num_fields=1)
            password = body.get("password", [""])[0]
        query = parse_qs(handler.path.partition("?")[2], keep_blank_values=True, max_num_fields=64)
        names = query.get("page", ["index.html"])
        if len(names) != 1:
            handler._send(404, {"error": "页面不存在。"})
            return True
        data = console.sites(handler.server.manager, {
            "action": "resource", "link": match[1] if match else "", "host": host,
            "password": password, "console": embedded, "path": names[0],
        })
        if data.get("locked"):
            text = _LOCK_FORM.replace("{error}", "<small>密码不正确</small>" if password else "")
            _respond(handler, text.encode(), _LOCKED, 403 if password else 200)
        else:
            # Decode only the internal JSON transport. Browsers receive ordinary HTML.
            raw = base64.b64decode(data["html_gzip"], validate=True)
            compressed = _accepts_gzip(handler.headers.get("Accept-Encoding", ""))
            # Sites.page has checked the exact host binding and any password.
            # Keep /s/ links, console previews and unknown responses opaque.
            published = not trusted and bool(host) and path == "/" and data.get("draft") is False
            _respond(handler, raw if compressed else gzip.decompress(raw),
                     _PUBLISHED if published else _ISOLATED, compressed=compressed)
    except (ValueError, SetupError, KeyError, OSError) as exc:
        status = 404 if getattr(exc, "status", 503) in (400, 403, 404) else 503
        handler._send(status, {"error": "页面不存在。" if status == 404 else "页面暂不可用。"})
    finally:
        _SLOTS.release()
    return True

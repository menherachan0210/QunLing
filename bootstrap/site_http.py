"""Unauthenticated website reader. Never dispatch browser parameters as admin operations."""
import base64
import json
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

from bootstrap import console
from bootstrap.api import SetupError

_LINK = re.compile(r"/s/([0-9a-f]{40})/")
# A full response can contain 27 MiB of base64 before HTTP framing.
_SLOTS = threading.BoundedSemaphore(1)
_BASE = ("default-src 'none'; object-src 'none'; base-uri 'none'; worker-src 'none'; connect-src 'none'; "
         "frame-ancestors 'self'; style-src 'unsafe-inline' data:; ")
_ISOLATED = (_BASE + "sandbox allow-scripts; frame-src blob:; script-src 'unsafe-inline' data:; "
             "img-src data:; font-src data:; form-action 'none'")
_LOCKED = _BASE + "form-action 'self'"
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


def _parts(pages, draft):
    from qunling.site_files import NAME

    # Only restricted paths and base64 cross the outer script boundary. Navigating
    # to the whole page as a data URL fails in Chromium for larger image uploads.
    if not pages.get("index.html"):
        raise ValueError("Missing homepage")
    for name, content in pages.items():
        if not NAME.fullmatch(name) or not name.endswith(".html"):
            raise ValueError("Invalid page name")
        base64.b64decode(content, validate=True)
    title = "群网站 · 预览" if draft else "群网站"
    return ("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>""" + title + """</title>
<style>body{margin:0}iframe{width:100%;height:100vh;height:100dvh;border:0;display:block}
#opening{position:fixed;inset:0;align-content:center;text-align:center;font:15px system-ui;
color:#445369;background:#f7f8fa}</style>
<div role="status" id="opening">正在打开群网站…</div>
<iframe title="群网站内容" sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe>
<script>
const pages=""", json.dumps(pages), """;
const frame = document.querySelector("iframe");
const opening = document.getElementById("opening");
let current;
function show(name) {
  if (!Object.prototype.hasOwnProperty.call(pages, name)) return;
  try {
    const binary = atob(pages[name]);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    const next = URL.createObjectURL(new Blob([bytes], {type: "text/html;charset=utf-8"}));
    frame.src = next;
    if (current) URL.revokeObjectURL(current);
    current = next;
  } catch {
    opening.hidden = false;
    opening.textContent = "页面加载失败，请刷新重试。";
  }
}
frame.onload = () => { opening.hidden = true; };
addEventListener("message", event => {
  if (event.source === frame.contentWindow && typeof event.data?.sitePage === "string")
    show(event.data.sitePage);
});
show("index.html");
</script></html>""")


def _document(pages, draft):
    return "".join(_parts(pages, draft))


def _respond(handler, text, policy, status=200):
    parts = text if isinstance(text, tuple) else (text,)
    length = sum(len(p) if p.isascii() else len(p.encode()) for p in parts)
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(length))
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("X-Robots-Tag", "noindex, nofollow")
    handler.send_header("Content-Security-Policy", policy)
    handler.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
    handler.end_headers()
    for part in parts:
        for index in range(0, len(part), 65536):
            handler.wfile.write(part[index:index + 65536].encode())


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
    if embedded and (handler.command != "GET" or not handler._authorized()):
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
        data = console.sites(handler.server.manager, {
            "action": "resource", "link": match[1] if match else "", "host": host,
            "password": password, "console": embedded,
        })
        if data.get("locked"):
            text = _LOCK_FORM.replace("{error}", "<small>密码不正确</small>" if password else "")
            _respond(handler, text, _LOCKED, 403 if password else 200)
        else:
            _respond(handler, _parts(data["pages"], data.get("draft")), _ISOLATED)
    except (ValueError, SetupError, KeyError, OSError) as exc:
        status = 404 if getattr(exc, "status", 503) in (400, 403, 404) else 503
        handler._send(status, {"error": "页面不存在。" if status == 404 else "页面暂不可用。"})
    finally:
        _SLOTS.release()
    return True

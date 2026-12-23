"""Local onboarding page and background provisioning for the public distribution."""

from __future__ import annotations

import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

from bootstrap.api import LangBotAPI, NapCatAPI, SetupError
from bootstrap import console, diagnostics, proactive, knowledge, runtime
from bootstrap.configure import (
    adopt_tool_settings,
    configure,
    ensure_plugins,
    link_napcat,
    public_settings,
    settings_from_input,
    enabled_plugins, FEATURE_PLUGINS, plugin_identity,
)
from bootstrap.state import State
from bootstrap.update_client import REVISION, UpdateClient, UpdateError
from bootstrap.capabilities import Checks
from bootstrap.sessions import Sessions, cookie as session_cookie
from bootstrap.access import Access
from bootstrap.site_http import website

ROOT = Path(__file__).resolve().parents[1]
QQ_STATUS_TTL = 30


class SetupManager:
    def __init__(self, state, langbot_url, napcat_url, packages, archive):
        self.state = state
        self.secrets = state.read("secrets.json")
        if not self.secrets:
            raise SetupError("请先运行部署初始化服务。")
        self.api = LangBotAPI(langbot_url, state)
        self.napcat = NapCatAPI(napcat_url, self.secrets["napcat_token"])
        self.langbot_url = langbot_url
        self.packages, self.archive = Path(packages), archive
        self.lock = threading.RLock()
        self.capability_checks = Checks()
        self.updater = UpdateClient(
            os.environ.get("QQBOT_UPDATER_URL", ""), self.secrets["setup_token"]
        )
        self.update_pending = False
        self.update_inflight = False
        self.pending = None
        self.stopping = threading.Event()
        self.qq_sampled_at = None
        self.plugin_sampled_at = None
        self.status = {
            "stage": "starting",
            "message": "正在启动服务，首次安装依赖可能需要数分钟。",
            "plugins_ready": False,
            "plugin_runtime_state": "unknown",
            "configured": False,
            "qq_logged_in": False,
            "qq_connected": False,
            "qq_state": "unknown",
            "qq_checked_at": None,
            "qq_status_fresh": False,
            "qr_image": "",
            "settings": {},
        }

    def update(self, **values):
        with self.lock:
            self.status.update(values)

    def snapshot(self):
        with self.lock:
            result = dict(self.status)
            plugin_sampled_at = getattr(self, "plugin_sampled_at", None)
            plugin_fresh = (plugin_sampled_at is not None
                            and 0 <= time.monotonic() - plugin_sampled_at <= QQ_STATUS_TTL)
            if not plugin_fresh:
                result["plugin_runtime_state"] = "unknown"
                result["plugin_runtime_probe"] = None
            result["plugin_runtime_healthy"] = (plugin_fresh and result.get("plugin_runtime_state") == "ready")
            fresh = (self.qq_sampled_at is not None
                     and 0 <= time.monotonic() - self.qq_sampled_at <= QQ_STATUS_TTL)
            result["qq_status_fresh"] = fresh
            if not fresh:
                result.update(qq_state="unknown", qq_logged_in=False,
                              qq_connected=False, qr_image="")
                if result["stage"] == "ready":
                    result.update(stage="waiting_qq", message="QQ 状态检查已过期，正在重新确认连接。")
            if (result["configured"]
                    and result["stage"] in {"ready", "waiting_qq"}
                    and (not result["plugin_runtime_healthy"] or not result["plugins_ready"])):
                result.update(stage="recovering", message="功能组件暂时没有响应，正在检测并自动恢复；QQ 登录状态单独显示。")
            return result

    def _record_qq(self, state, logged_in=False, connected=False, image="", *, sampled_at=None):
        messages = {
            "online": "机器人已连接。群聊 @ 机器人或输入 /ai，私聊可直接发送。",
            "offline": "QQ 已离线，请检查 QQ 登录状态并重新登录。",
            "disconnected": "QQ 消息通道已断开，正在等待重新连接。",
            "unknown": "暂时无法确认 QQ 在线状态，正在自动重试。",
            "connecting": "QQ 登录已确认，正在等待消息通道连接。",
            "waiting_login": "等待 QQ 登录并连接；二维码失效时可以刷新。",
        }
        with self.lock:
            self.qq_sampled_at = time.monotonic() if sampled_at is None else sampled_at
            self.status.update(qq_state=state, qq_logged_in=logged_in,
                               qq_connected=connected, qr_image=image,
                               qq_checked_at=time.time(), qq_status_fresh=True)
            if self.status["stage"] in {"ready", "waiting_qq"}:
                self.status.update(
                    stage="ready" if connected and self.status["configured"] else "waiting_qq",
                    message=messages[state],
                )

    def submit(self, values):
        if not isinstance(values, dict):
            raise SetupError("请填写 AI 配置。")
        values = dict(values)
        expected = values.pop("settings_revision", None)
        with self.lock:
            if self.update_inflight or self.update_status()["busy"]:
                raise SetupError("版本更新正在进行，完成后再保存 AI 配置。")
            if self.status["stage"] in {"starting", "configuring"} or self.pending:
                raise SetupError("初始化或配置仍在进行，请稍候。")
            previous = self.state.read("ai.json", {})
            if expected is not None and expected != self.settings_revision(previous):
                error = SetupError("AI 配置已在其他页面修改，请重新载入后再保存。当前草稿已保留。")
                error.status = 409
                raise error
            config = settings_from_input(values, adopt_tool_settings(self.api, previous) if previous else {})
            self.pending = config
            self.status.update(
                stage="configuring", message="正在统一配置模型、工具和记忆。"
            )
            return self.settings_revision(config)

    def settings_revision(self, config):
        import hashlib
        import hmac
        # A keyed revision detects secret rotations without publishing a key hash.
        return hmac.new(self.secrets["setup_token"].encode(),
                        json.dumps(config, sort_keys=True).encode(), hashlib.sha256).hexdigest()

    def proactive_settings(self):
        return proactive.settings(self)

    def test_capabilities(self, values):
        with self.lock:
            if self.pending or self.update_inflight or self.update_status()["busy"]:
                raise SetupError("服务正在变更，请完成后再测试。")
            config = self.state.read("ai.json", {})
            if not self.status.get("configured") or not config.get("api_key"):
                raise SetupError("请先保存 AI 配置，再主动测试能力。")
            return self.capability_checks.start(config, values)

    def request_diagnostics(self, filters):
        return diagnostics.requests(self, filters)

    def console_tasks(self, filters):
        return console.tasks(self, filters)

    def console_memory(self, values):
        return console.memory(self, values)

    def proactive_groups(self):
        return proactive.groups(self)

    def save_proactive(self, values):
        return proactive.save(self, values)

    def clear_group_memory(self, values):
        return proactive.clear_memory(self, values)

    def update_status(self):
        with self.lock:
            value = self.updater.status()
            if self.update_inflight:
                value.update(busy=True, message="正在提交更新任务。")
                return value
            if value["available"]:
                self.update_pending = value["busy"]
            elif self.update_pending:
                value.update(
                    busy=True,
                    message="更新状态暂不可用，正在等待服务恢复；尚未确认更新完成。",
                )
            return value

    def check_update(self, values):
        if values != {}:
            raise SetupError("检查更新不接受额外参数。")
        with self.lock:
            if self.update_status()["busy"]:
                raise SetupError("更新正在进行，请等待完成。")
            return self.updater.check()

    def apply_update(self, values):
        if (
            not isinstance(values, dict)
            or set(values) != {"revision"}
            or not isinstance(values["revision"], str)
            or not REVISION.fullmatch(values["revision"])
        ):
            raise SetupError("请先检查更新，再选择页面显示的版本。")
        with self.lock:
            if self.status["stage"] in {"starting", "configuring"} or self.pending:
                raise SetupError("初始化或配置正在进行，完成后再更新。")
            current = self.update_status()
            if current["busy"]:
                raise SetupError("更新正在进行，请等待完成。")
            if not current["available"]:
                raise SetupError(current["message"])
            if (
                not current["update_available"]
                or current["latest_revision"] != values["revision"].lower()
            ):
                raise SetupError("可更新版本已变化，请重新检查更新。")
            self.update_pending = True
            self.update_inflight = True
        # The updater rechecks this wizard's readiness before accepting a job.
        # Do not hold the snapshot lock across that callback round trip.
        try:
            value = self.updater.apply(values["revision"])
        except UpdateError as exc:
            with self.lock:
                self.update_pending = exc.uncertain
                self.update_inflight = False
            raise
        except Exception:
            with self.lock:
                self.update_inflight = False
                self.update_pending = True
            raise
        with self.lock:
            self.update_pending = value["busy"]
            self.update_inflight = False
            return value

    def refresh_qr(self):
        # Recheck the login service, not a possibly stale dashboard snapshot.
        # Network I/O must not hold the snapshot lock and block its TTL check.
        status = self.napcat.call("/QQLogin/CheckLoginStatus")
        if (isinstance(status, dict) and status.get("isLogin") is True
                and status.get("isOffline") is not True):
            return
        self.napcat.call("/QQLogin/RefreshQRcode")
        self._record_qq("waiting_login")

    def _apply(self, config):
        saved_config = config
        config = settings_from_input(adopt_tool_settings(self.api, config))
        record = self.state.read(default={})
        selected = enabled_plugins(config)
        ensure_plugins(self.api, self.packages, lambda text: self.update(message=text), identities=selected)
        result = configure(
            self.api,
            config,
            record,
            self.state.write,
            self.secrets["onebot_token"],
            self.langbot_url,
            self.archive,
        )
        # Startup validates/migrates in memory while preserving the saved format
        # so an old service can still read it after a failed image update. An
        # explicit UI submission is already normalized by submit().
        self.state.write(saved_config, "ai.json")
        self.update(
            configured=True,
            plugins_ready=True,
            capabilities={name: "ready" if name in config.get("features", FEATURE_PLUGINS) else "disabled"
                          for name in FEATURE_PLUGINS},
            settings=public_settings(config),
            settings_revision=self.settings_revision(saved_config),
            stage="waiting_qq",
            message="聊天与所选功能已配置，请用 QQ 扫码登录。",
        )
        return result

    def _qq_status(self, record):
        import qrcode

        sampled_at = time.monotonic()
        status = self.napcat.call("/QQLogin/CheckLoginStatus")
        if not isinstance(status, dict) or not isinstance(status.get("isLogin"), bool):
            raise SetupError("QQ 登录状态无效。")
        offline = status.get("isOffline") is True
        logged_in = status["isLogin"] and not offline
        state = "offline" if offline else "connecting" if logged_in else "waiting_login"
        if status.get("qrLoginAccepted") is True and not offline:
            state = "connecting"
        image = ""
        if (
            state == "waiting_login"
            and isinstance(status.get("qrcodeurl"), str)
            and len(status["qrcodeurl"]) <= 4096
        ):
            if status["qrcodeurl"]:
                buffer = io.BytesIO()
                qrcode.make(status["qrcodeurl"]).save(buffer, format="PNG")
                image = (
                    "data:image/png;base64,"
                    + base64.b64encode(buffer.getvalue()).decode()
                )
        connected = False
        if logged_in and record.get("configured"):
            link_napcat(self.napcat, record["onebot_url"], self.secrets["onebot_token"])
            bot = self.api.call("GET", "/api/v1/platform/bots/" + record["bot_uuid"])[
                "bot"
            ]
            probe = bot.get("adapter_runtime_values", {}).get("qq_status", {})
            checked = probe.get("checked_at") if isinstance(probe, dict) else None
            # Account IDs survive disconnects. Only a fresh, successful OneBot
            # round trip proves the transport and QQ account are both online.
            if (not isinstance(checked, (int, float)) or isinstance(checked, bool)
                    or not -5 <= time.time() - checked <= QQ_STATUS_TTL):
                state, logged_in = "unknown", False
            elif probe.get("state") == "online" and probe.get("online") is True and probe.get("transport_connected") is True:
                state, connected = "online", True
            elif probe.get("state") == "offline" and probe.get("online") is False:
                state, logged_in = "offline", False
            elif probe.get("state") == "disconnected" and probe.get("transport_connected") is False:
                state = "disconnected"
            else:
                state, logged_in = "unknown", False
        self._record_qq(state, logged_in, connected, image, sampled_at=sampled_at)

    def run(self):
        # Retrying readiness is safe; API/model requests that cost money are not
        # made by this wizard.
        while not self.stopping.is_set():
            try:
                self.api.login()
                self.api.call("GET", "/api/v1/plugins")
                break
            except SetupError as exc:
                self.update(message=str(exc))
                self.stopping.wait(5)
        if self.stopping.is_set():
            return
        try:
            ensure_plugins(
                self.api, self.packages, lambda text: self.update(message=text),
                identities={"langbot-team/LocalAgent"},
            )
            self.update(
                plugins_ready=True,
                stage="waiting_ai",
                message="插件已安装，填写 AI 配置即可启用。",
            )
        except Exception as exc:
            self.update(
                stage="error",
                message=str(exc)
                if isinstance(exc, SetupError)
                else "初始化失败，请查看部署日志并重启设置服务。",
            )
            return
        saved = self.state.read("ai.json")
        if saved:
            # A recoverable API failure on restart must not disable the worker
            # and make all later submissions wait forever.
            try:
                self.update(stage="configuring", settings=public_settings(saved))
                self._apply(saved)
            except Exception as exc:
                self.update(
                    stage="error",
                    message=str(exc)
                    if isinstance(exc, SetupError)
                    else "恢复配置未完成，请重新保存配置重试。",
                )
        while not self.stopping.is_set():
            with self.lock:
                pending, self.pending = self.pending, None
            if pending is not None:
                try:
                    self._apply(pending)
                except Exception as exc:
                    self.update(
                        stage="error",
                        message=str(exc)
                        if isinstance(exc, SetupError)
                        else "配置未完成，已保留进度；检查服务后重新保存即可继续。",
                    )
            try:
                self._qq_status(self.state.read(default={}))
            except Exception:
                self._record_qq("unknown")
            runtime_state = self.api.runtime_health()
            saved = self.state.read("ai.json")
            feature_status = None
            if saved:
                try:
                    plugins = {plugin_identity(p): p for p in self.api.call("GET", "/api/v1/plugins")["plugins"]}
                    healthy = {identity for identity, p in plugins.items()
                               if p.get("status") == "initialized" and p.get("enabled") is not False}
                    selected = enabled_plugins(saved)
                    feature_status = {name: "disabled" if name not in saved.get("features", FEATURE_PLUGINS)
                                      else "ready" if required <= healthy else "error"
                                      for name, required in FEATURE_PLUGINS.items()}
                    plugins_ready = selected <= healthy
                except Exception:
                    plugins_ready = False
            with self.lock:
                self.status["plugin_runtime_state"] = runtime_state
                self.status["plugin_runtime_probe"] = getattr(self.api, "runtime_probe", None)
                self.plugin_sampled_at = time.monotonic()
                if saved:
                    self.status["plugins_ready"] = plugins_ready
                if feature_status is not None:
                    self.status["capabilities"] = feature_status
            self.stopping.wait(4)


class SetupHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, manager):
        super().__init__(address, Handler)
        self.manager = manager
        self.sessions = Sessions(manager.state, manager.secrets["setup_token"])
        self.access = Access.read(manager.state)


class Handler(BaseHTTPRequestHandler):
    server_version = "QQBotSetup/1"

    def log_message(self, format, *args):
        # URLs may contain a user-pasted token; do not log request paths.
        pass

    def _trusted_host(self):
        try:
            host = urlsplit("//" + self.headers.get("Host", "")).hostname
            allowed = {"localhost", "127.0.0.1", "::1"}
            if self.server.access.hostname:
                allowed.add(self.server.access.hostname)
            allowed.update(
                filter(None, os.environ.get("QQBOT_ALLOWED_HOSTS", "").split(","))
            )
            return host in allowed
        except ValueError:
            return False

    def _authorized(self):
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.manager.secrets["setup_token"]
        return (secrets.compare_digest(supplied.encode(), expected.encode())
                or self.server.sessions.valid(self.headers.get("Cookie")))

    def _reject_post(self, status, value):
        # Closing a socket with an unread POST body can replace the HTTP error
        # with a TCP reset on Windows. Consume only a small, declared body with
        # a total deadline; authorization has already failed and no data is
        # parsed or passed to the manager.
        previous_timeout = self.connection.gettimeout()
        try:
            lengths = self.headers.get_all("Content-Length", [])
            size = int(lengths[0]) if len(lengths) == 1 else 0
            if 0 < size <= 64 * 1024 and not self.headers.get("Transfer-Encoding"):
                deadline = time.monotonic() + .25
                while size:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.connection.settimeout(remaining)
                    chunk = self.rfile.read1(min(size, 16 * 1024))
                    if not chunk:
                        break
                    size -= len(chunk)
        except (OSError, ValueError):
            pass
        finally:
            self.connection.settimeout(previous_timeout)
        return self._send(status, value)

    def _send(self, status, value, content_type="application/json; charset=utf-8", *, cookie=None, immutable=False):
        raw = (
            value
            if isinstance(value, bytes)
            else json.dumps(value, ensure_ascii=False).encode()
        )
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable" if immutable else "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def do_HEAD(self):
        if not website(self):
            self.send_error(404)

    def do_GET(self):
        if website(self):
            return
        if not self._trusted_host():
            return self._send(403, {"error": "请使用已配置的管理网址访问。"})
        path = urlsplit(self.path).path
        web_root = ROOT / "bootstrap/web"
        if path == "/" and (web_root / "index.html").is_file():
            return self._send(200, (web_root / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/licenses.txt" and (web_root / "licenses.txt").is_file():
            return self._send(200, (web_root / "licenses.txt").read_bytes(), "text/plain; charset=utf-8")
        if path.startswith("/assets/"):
            import mimetypes
            candidate = web_root / path.lstrip("/")
            if (candidate.resolve().is_relative_to((web_root / "assets").resolve())
                    and not candidate.is_symlink() and candidate.is_file()):
                return self._send(200, candidate.read_bytes(), mimetypes.guess_type(str(candidate))[0] or "application/octet-stream", immutable=True)
            return self._send(404, {"error": "文件不存在。"})
        if path == "/api/session":
            return self._send(200, {"authenticated": self._authorized()})
        static = {
            "/": ("index.html", "text/html"),
            "/legacy": ("index.html", "text/html"),
            "/app.js": ("app.js", "text/javascript"),
            "/knowledge.js": ("knowledge.js", "text/javascript"),
            "/capabilities.js": ("capabilities.js", "text/javascript"),
            "/style.css": ("style.css", "text/css"),
        }
        if path in static:
            filename, kind = static[path]
            return self._send(
                200,
                (ROOT / "bootstrap/static" / filename).read_bytes(),
                kind + "; charset=utf-8",
            )
        if path == "/healthz":
            return self._send(200, {"status": "ok"})
        if not self._authorized():
            return self._send(
                401, {"error": "请使用启动命令显示的专属设置链接打开此页面。"}
            )
        if path == "/api/status":
            value = self.server.manager.snapshot()
            if self.server.access.origin:
                value = {**value, "management_url": self.server.access.origin}
            return self._send(200, value)
        if path == '/api/voice':
            try:
                return self._send(200, console.voice(self.server.manager))
            except SetupError as exc:
                return self._send(getattr(exc, 'status', 503), {'error': str(exc)})
            except Exception:
                return self._send(503, {'error': '语音配置暂时无法读取。'})
        if path in {"/api/runtime", "/api/system", "/api/site-reasoning"}:
            try:
                if path == "/api/site-reasoning":
                    return self._send(200, console.sites(self.server.manager, {"action": "coder_settings"}))
                operation = runtime.settings if path == "/api/runtime" else runtime.health
                return self._send(200, operation(self.server.manager))
            except SetupError as exc:
                return self._send(getattr(exc, 'status', 503), {"error": str(exc)})
            except Exception:
                return self._send(503, {"error": "运行配置暂时无法读取，请稍后重试。"})
        if path == "/api/update":
            return self._send(200, self.server.manager.update_status())
        if path == "/api/capabilities":
            return self._send(200, self.server.manager.capability_checks.snapshot())
        if path == "/api/knowledge":
            try:
                return self._send(200, knowledge.settings(self.server.manager))
            except SetupError as exc:
                return self._send(getattr(exc, "status", 503), {"error": str(exc)})
            except Exception:
                return self._send(503, {"error": "知识库设置暂时无法读取。"})
        if path in {"/api/requests", "/api/tasks"}:
            try:
                query = urlsplit(self.path).query
                if len(query) > 1024:
                    raise ValueError('Query too long')
                values = parse_qs(query, keep_blank_values=True, max_num_fields=5)
                if any(len(value) != 1 for value in values.values()):
                    raise ValueError('Duplicate filter')
                if path == "/api/tasks":
                    from qunling.console_tasks import parse_filters
                else:
                    from qunling.request_journal import parse_filters
                filters = parse_filters({key: value[0] for key, value in values.items()})
            except ValueError:
                return self._send(400, {"error": "诊断筛选条件无效。"})
            try:
                method = self.server.manager.console_tasks if path == "/api/tasks" else self.server.manager.request_diagnostics
                return self._send(200, method(filters))
            except Exception:
                return self._send(503, {"error": "请求记录暂时无法读取，请稍后刷新。"})
        if path in {"/api/proactive", "/api/proactive/groups"}:
            try:
                method = (self.server.manager.proactive_settings if path == "/api/proactive"
                          else self.server.manager.proactive_groups)
                return self._send(200, method())
            except SetupError as exc:
                return self._send(getattr(exc, "status", 503), {"error": str(exc)})
            except Exception:
                return self._send(503, {"error": "自由对话设置暂不可用，请稍后重试。"})
        if path == "/api/admin":
            return self._send(
                200, self.server.manager.state.read("langbot-admin.json", {})
            )
        return self._send(404, {"error": "Not found"})

    def do_POST(self):
        if website(self):
            return
        if not self._trusted_host() or (self.path != "/api/session" and not self._authorized()):
            return self._reject_post(403, {"error": "未授权。"})
        origin = self.headers.get("Origin")
        if not self.server.access.valid_origin(self.headers.get("Host", ""), origin):
            return self._reject_post(403, {"error": "来源校验失败，请从设置页操作。"})
        if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json":
            return self._reject_post(415, {"error": "需要 JSON 请求。"})
        try:
            size = int(self.headers.get("Content-Length", ""))
            maximum = {"/api/sites": 2048, "/api/preview": 384, "/api/proactive": 256,
                       "/api/memory": 256}.get(self.path, 16) * 1024
            if not 0 < size <= maximum:
                return self._reject_post(413, {"error": "请求过大。"})
            self.connection.settimeout(10)
            body = json.loads(self.rfile.read(size))
            if self.path == "/api/session":
                peer = self.server.access.client(self.client_address[0], self.headers)
                if not self.server.sessions.allow_attempt(peer):
                    return self._send(429, {"error": "尝试过于频繁，请一分钟后重试。"})
                if not isinstance(body, dict) or set(body) != {"token"} or not isinstance(body["token"], str):
                    return self._send(400, {"error": "请输入管理口令。"})
                if not secrets.compare_digest(body["token"].encode(), self.server.manager.secrets["setup_token"].encode()):
                    return self._send(401, {"error": "管理口令不正确。"})
                value = self.server.sessions.issue(self.headers.get("Cookie"))
                return self._send(200, {"authenticated": True}, cookie=session_cookie(value, secure=origin.startswith("https://")))
            elif self.path == "/api/session/logout":
                self.server.sessions.revoke(self.headers.get("Cookie"))
                return self._send(200, {"authenticated": False}, cookie=session_cookie("", clear=True, secure=origin.startswith("https://")))
            elif self.path == "/api/preview":
                return self._send(200, console.preview(self.server.manager, body))
            elif self.path in {'/api/voice', '/api/voice/test'}:
                return self._send(200, console.voice(self.server.manager, body, test=self.path.endswith('/test')))
            elif self.path == "/api/runtime":
                return self._send(200, runtime.save(self.server.manager, body))
            elif self.path == "/api/site-reasoning":
                manager = self.server.manager
                with manager.lock:
                    if manager.pending or manager.update_inflight or manager.update_status()["busy"]:
                        raise SetupError("配置或版本更新正在进行，请稍后重试。")
                    return self._send(200, console.sites(manager, {"action": "coder_settings", "config": body}))
            elif self.path == "/api/configure":
                revision = self.server.manager.submit(body)
                return self._send(202, {"status": "accepted", **({"target_revision": revision} if revision else {})})
            elif self.path == "/api/proactive":
                return self._send(200, self.server.manager.save_proactive(body))
            elif self.path == "/api/knowledge":
                return self._send(200, knowledge.save(self.server.manager, body))
            elif self.path == "/api/capabilities":
                return self._send(202, self.server.manager.test_capabilities(body))
            elif self.path == "/api/proactive/memory/reset":
                return self._send(200, self.server.manager.clear_group_memory(body))
            elif self.path == "/api/memory":
                return self._send(200, self.server.manager.console_memory(body))
            elif self.path == "/api/sites":
                from bootstrap.site_http import domain_status
                if not isinstance(body, dict) or body.get("action") in ("resource", "coder_settings"):
                    return self._send(400, {"error": "请求格式无效。"})
                if body.get("action") == "domain_status" and isinstance(body.get("host"), str):
                    return self._send(200, domain_status(self.server.manager.state, body["host"]))
                if body.get("action") == "starter":
                    from bootstrap.site_demo import starter
                    body = starter(body)
                result = console.sites(self.server.manager, {
                    **body, "origin": self.server.access.origin, "console": False,
                })
                if "revision" in result:
                    result.update(domain_status(self.server.manager.state, result.get("host")))
                return self._send(200, result)
            elif self.path == "/api/qr/refresh":
                self.server.manager.refresh_qr()
            elif self.path == "/api/update/check":
                return self._send(200, self.server.manager.check_update(body))
            elif self.path == "/api/update/apply":
                return self._send(202, self.server.manager.apply_update(body))
            else:
                return self._send(404, {"error": "Not found"})
            return self._send(202, {"status": "accepted"})
        except (ValueError, UnicodeError):
            return self._send(400, {"error": "请求格式不正确。"})
        except UpdateError as exc:
            return self._send(503 if exc.uncertain else 409, {"error": str(exc)})
        except SetupError as exc:
            return self._send(getattr(exc, "status", 400), {"error": str(exc)})
        except Exception:
            return self._send(500, {"error": "设置暂未完成，请稍后再试。"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--url", action="store_true", help="Print the private management link"
    )
    args = parser.parse_args()
    state = State(os.environ.get("QQBOT_STATE_DIR", str(ROOT / ".local/public-setup")))
    if args.url:
        values = state.read("secrets.json", {})
        if not values.get("setup_token"):
            raise SystemExit("初始化尚未完成，请稍后重试。")
        origin = Access.read(state).origin or "http://127.0.0.1:5310"
        print(origin + "/#token=" + values["setup_token"])
        return
    manager = SetupManager(
        state,
        os.environ.get("QQBOT_LANGBOT_URL", "http://app:5300"),
        os.environ.get("QQBOT_NAPCAT_URL", "http://napcat:6099"),
        os.environ.get("QQBOT_PACKAGES_DIR", str(ROOT / "packages")),
        os.environ.get("QQBOT_ARCHIVE_PATH", "/usr/local/bin/7zz"),
    )
    threading.Thread(target=manager.run, daemon=True, name="qqbot-onboarding").start()
    server = SetupHTTPServer(
        (
            os.environ.get("QQBOT_BIND", "127.0.0.1"),
            int(os.environ.get("QQBOT_PORT", "5310")),
        ),
        manager,
    )
    try:
        server.serve_forever()
    finally:
        manager.stopping.set()
        server.server_close()


if __name__ == "__main__":
    main()

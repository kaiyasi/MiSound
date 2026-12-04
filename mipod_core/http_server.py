"""Threaded JSON HTTP server for MiPod Core's first deployment phase.

Fixed gateways provide access to the existing device services.
Each request gets its own SQLite connection, and request logging is
disabled so credentials, cookies, bodies, query strings, and request paths are
never written by this module.
"""

from __future__ import annotations

import argparse
import http.client
import hmac
import json
import os
import re
import sqlite3
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .devices import (
    DeviceCapacityError,
    DeviceNotFoundError,
    DeviceVersionConflictError,
    InvalidDeviceError,
    create_device,
    delete_device,
    get_device,
    list_devices,
    update_device,
)
from .http_auth import (
    JSON_BODY_LIMIT,
    SESSION_COOKIE_NAME,
    FixedWindowLoginLimiter,
    HttpAuthConfig,
    HttpAuthError,
    HttpAuthService,
    expired_session_cookie,
    parse_json_body,
    private_response_headers,
)
from .schema import initialize_database
from .ambient import normalize_ambient
from .stereo import request_ambient
from .stereo import request_stereo, request_player, request_service
from .music import music, normalize_music
from .queue_snapshot import normalize_queue_edit
from .management import integration_handlers, management, normalize_management
from .integration_flow import IntegrationFlows
from .features import feature, normalize_feature, settings
from .alarms import normalize_alarm
from .records import conversations, ledger, normalize_ledger, identifier, ledger_query, ledger_download
from .local_ledger import LocalLedger
from .local_conversations import LocalConversations
from .automation import lights, schedules, normalize_light, normalize_schedule, speaker, normalize_speaker, nightmode, normalize_nightmode


_IF_MATCH_RE = re.compile(r'"([1-9][0-9]*)"\Z')
_DECIMAL_RE = re.compile(r"[0-9]+\Z")
_BUSY_TIMEOUT_SECONDS = 30
ASR_REQUEST_LIMIT = 2_100_000
ASR_RESPONSE_LIMIT = 64 * 1024
ASR_UPSTREAM_TIMEOUT_SECONDS = 65
ASR_CLIENT_TIMEOUT_SECONDS = 75
ASR_UPSTREAM_PATH = "/api/mipod_voice/v1/audio/transcriptions"
# HA-owned endpoints the speaker's voice agent calls on this domain.
_VOICE_HA_PASSTHROUGH = frozenset({"/api/mipod_voice/control", "/api/mipod_voice/search"})
_ASR_BEARER_RE = re.compile(r"Bearer [\x21-\x7e]{1,256}\Z")
_ASR_BOUNDARY_RE = re.compile(r"[0-9A-Za-z'()+_,./:=? -]{1,70}\Z")
_STATIC_ASSETS = {
    # 2026-12 redesign: "/" serves v2; the previous UI stays at /legacy/.
    "/": ("v2/index.html", "text/html; charset=utf-8"),
    "/legacy/": ("index.html", "text/html; charset=utf-8"),
    "/assets/v2/app.css": ("v2/app.css", "text/css; charset=utf-8"),
    "/assets/v2/fonts.css": ("v2/fonts.css", "text/css; charset=utf-8"),
    "/assets/v2/app.js": ("v2/app.js", "text/javascript; charset=utf-8"),
    "/assets/v2/bg-room-light.png": ("assets/bg-room-light.png", "image/png"),
    "/assets/v2/bg-room-dark.png": ("assets/bg-room-dark.png", "image/png"),
    "/assets/app.css": ("app.css", "text/css; charset=utf-8"),
    "/assets/alarms.css": ("alarms.css", "text/css; charset=utf-8"),
    "/assets/chat.js": ("chat.js", "text/javascript; charset=utf-8"),
    "/assets/intelligence.js": ("intelligence.js", "text/javascript; charset=utf-8"),
    "/assets/features.css": ("features.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/assets/setup.js": ("setup.js", "text/javascript; charset=utf-8"),
}
_V2_FONT_RE = re.compile(r"/assets/v2/fonts/([0-9a-f]{16})\.woff2\Z")


def _static_asset(path: str) -> tuple[str, str] | None:
    if path in _STATIC_ASSETS:
        return _STATIC_ASSETS[path]
    match = _V2_FONT_RE.match(path)
    if match:
        return (f"v2/fonts/{match.group(1)}.woff2", "font/woff2")
    return None


_PLAYLIST_URI = re.compile(r"spotify:playlist:[A-Za-z0-9]{22}\Z")
_STATIC_CSP = (
    "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'"
)
_DIAGNOSTICS = {
    "status": "unconfigured",
    "observed_from": None,
    "observed_at": None,
}


def _new_asr_connection() -> http.client.HTTPConnection:
    """Open a direct connection to the fixed HA service on the Docker network."""

    return http.client.HTTPConnection(
        "homeassistant", 8123, timeout=ASR_UPSTREAM_TIMEOUT_SECONDS
    )


def _valid_asr_content_type(value: str) -> bool:
    """Accept only one multipart/form-data boundary parameter."""

    if len(value) > 256:
        return False
    message = Message()
    message["Content-Type"] = value
    if message.get_content_type().lower() != "multipart/form-data":
        return False
    parameters = message.get_params()
    if parameters is None or len(parameters) != 2:
        return False
    name, boundary = parameters[1]
    return (
        name.lower() == "boundary"
        and isinstance(boundary, str)
        and not boundary.endswith(" ")
        and _ASR_BOUNDARY_RE.fullmatch(boundary) is not None
    )


class CoreHTTPServer(ThreadingHTTPServer):
    """HTTP server holding immutable deployment configuration."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        *,
        database: str,
        auth: HttpAuthService,
        web_root: str | os.PathLike[str] | None = None,
        local_ledger: LocalLedger | None = None,
        ledger_voice_token: str | None = None,
        local_conversations: LocalConversations | None = None,
        conversation_voice_token: str | None = None,
    ) -> None:
        self.database_path = database
        self.auth = auth
        self.local_ledger = local_ledger
        self.ledger_voice_token = ledger_voice_token
        self.local_conversations = local_conversations
        self.conversation_voice_token = conversation_voice_token
        self.integration_flows = IntegrationFlows()
        self.web_root = (
            Path(__file__).with_name("web") if web_root is None else Path(web_root)
        )
        super().__init__(address, handler)

    def open_database(self) -> sqlite3.Connection:
        """Open an independent request-scoped SQLite connection."""

        connection = sqlite3.connect(
            self.database_path,
            timeout=_BUSY_TIMEOUT_SECONDS,
            isolation_level=None,
        )
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Suppress the standard traceback, which can include request data."""

        return


class _CoreRequestHandler(BaseHTTPRequestHandler):
    server: CoreHTTPServer
    protocol_version = "HTTP/1.1"
    server_version = "MiPodCore"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, format: str, *args: object) -> None:
        return

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        return

    def log_error(self, format: str, *args: object) -> None:
        return

    def handle(self) -> None:
        # BaseHTTPRequestHandler and socketserver normally report unexpected
        # exceptions to stderr. Do not include request details in any log.
        try:
            super().handle()
        except Exception:
            self.close_connection = True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Return a generic JSON protocol error rather than HTML with a path."""

        self.close_connection = True
        error_code = "invalid_request" if code < 500 else "internal_error"
        try:
            self._send_json(code, {"error": error_code})
        except OSError:
            self.close_connection = True

    def do_GET(self) -> None:
        self._dispatch_safely()

    def do_HEAD(self) -> None:
        self._dispatch_safely()

    def do_POST(self) -> None:
        self._dispatch_safely()

    def do_PATCH(self) -> None:
        self._dispatch_safely()

    def do_DELETE(self) -> None:
        self._dispatch_safely()

    def do_PUT(self) -> None:
        self._dispatch_safely()

    def do_OPTIONS(self) -> None:
        self._dispatch_safely()

    def do_TRACE(self) -> None:
        self._dispatch_safely()

    def do_CONNECT(self) -> None:
        self._dispatch_safely()

    def _dispatch_safely(self) -> None:
        try:
            self._dispatch()
        except OSError:
            self.close_connection = True
        except Exception:
            self.close_connection = True
            try:
                self._send_json(500, {"error": "internal_error"})
            except OSError:
                self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: object,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = (
            b""
            if status == 204
            else json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        self.send_response(status)
        for name, value in private_response_headers().items():
            self.send_header(name, value)
        if status != 204:
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD" and status != 204:
            self.wfile.write(body)

    def _send_auth_error(self, error: HttpAuthError) -> None:
        self._send_json(error.status_code, error.body, headers=error.headers)

    def _send_static(self, path: str) -> None:
        filename, content_type = _static_asset(path)
        try:
            body = (self.server.web_root / filename).read_bytes()
        except OSError:
            self._send_json(404, {"error": "not_found"})
            return

        self.send_response(200)
        response_headers = private_response_headers()
        response_headers["Content-Security-Policy"] = _STATIC_CSP
        for name, value in response_headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _header_values(self, name: str) -> list[str]:
        values = self.headers.get_all(name)
        return values if values is not None else []

    def _one_header(self, name: str) -> str | None:
        values = self._header_values(name)
        return values[0] if len(values) == 1 else None

    def _session_token(self) -> str | None:
        matches: list[str] = []
        for header in self._header_values("Cookie"):
            for item in header.split(";"):
                name, separator, value = item.strip().partition("=")
                if name == SESSION_COOKIE_NAME and separator:
                    matches.append(value.strip())
        if len(matches) != 1:
            return None
        return matches[0]

    def _csrf_token(self) -> str | None:
        return self._one_header("X-CSRF-Token")

    def _request_path(self) -> str:
        try:
            return urlsplit(self.path).path
        except ValueError:
            return ""

    def _request_content_length(
        self, limit: int = JSON_BODY_LIMIT
    ) -> tuple[int | None, bool]:
        """Return (length, valid framing); None means no Content-Length."""

        if self._header_values("Transfer-Encoding"):
            return None, False
        values = self._header_values("Content-Length")
        if not values:
            return None, True
        if len(values) != 1:
            return None, False
        raw = values[0]
        if _DECIMAL_RE.fullmatch(raw) is None:
            return None, False
        normalized = raw.lstrip("0") or "0"
        limit_text = str(limit)
        if len(normalized) > len(limit_text) or (
            len(normalized) == len(limit_text) and normalized > limit_text
        ):
            return limit + 1, True
        return int(normalized), True

    def _read_login_body(self) -> tuple[bytes, int | None]:
        length, valid = self._request_content_length()
        if not valid:
            self.close_connection = True
            return b"", None
        if length is None:
            return b"", None
        if length > JSON_BODY_LIMIT:
            self.close_connection = True
            return b"", length
        try:
            body = self.rfile.read(length) if length else b""
        except OSError:
            self.close_connection = True
            return b"", length
        if len(body) != length:
            self.close_connection = True
        return body, length

    def _read_bounded_body(
        self,
        limit: int = JSON_BODY_LIMIT,
        *,
        require_length: bool = False,
    ) -> tuple[bytes, int | None]:
        length, valid = self._request_content_length(limit=limit)
        if not valid:
            self.close_connection = True
            raise HttpAuthError(400, "invalid_request")
        if length is None:
            if require_length:
                self.close_connection = True
                raise HttpAuthError(400, "invalid_request")
            return b"", None
        if length > limit:
            self.close_connection = True
            raise HttpAuthError(413, "request_too_large")
        try:
            body = self.rfile.read(length) if length else b""
        except OSError:
            self.close_connection = True
            raise HttpAuthError(400, "invalid_request") from None
        if len(body) != length:
            self.close_connection = True
            raise HttpAuthError(400, "invalid_request")
        return body, length

    def _require_host(self) -> None:
        self.server.auth.require_host(self._one_header("Host"))

    def _dispatch(self) -> None:
        path = self._request_path()
        method = self.command

        if method in {"POST", "PATCH", "DELETE", "PUT"}:
            # Mutating and unsupported body-bearing requests are closed after
            # one response, including authorization failures before body read.
            self.close_connection = True
        elif method in {"GET", "HEAD", "OPTIONS", "TRACE", "CONNECT"}:
            length, valid = self._request_content_length()
            if not valid:
                self.close_connection = True
                self._send_json(400, {"error": "invalid_request"})
                return
            if length is not None and length > JSON_BODY_LIMIT:
                self.close_connection = True
                self._send_json(413, {"error": "request_too_large"})
                return
            if length:
                self.close_connection = True
                self._send_json(400, {"error": "invalid_request"})
                return

        if path == "/api/login":
            self._dispatch_login(method)
            return

        try:
            self._require_host()
        except HttpAuthError as error:
            self._send_auth_error(error)
            return

        if path == '/auth/external/callback':
            if method != 'GET':
                self._send_method_not_allowed('GET')
                return
            code = self.server.integration_flows.oauth_callback(urlsplit(self.path).query)
            # Never relay provider data, HTML or tokens into the Core origin.
            text = ('已收到授權回覆，請關閉此頁並回到設定更新結果。' if code == 200
                    else '授權回覆未確認，請回到設定檢查狀態。')
            body = ('<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>MiPod 授權</title><p>' + text + '</p></html>').encode('utf-8')
            self.send_response(code)
            for name, value in private_response_headers().items(): self.send_header(name, value)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/healthz":
            if method in {"GET", "HEAD"}:
                self._send_json(200, {"status": "ok"})
            else:
                self._send_method_not_allowed("GET, HEAD")
            return

        if _static_asset(path) is not None:
            if method in {"GET", "HEAD"}:
                self._send_static(path)
            else:
                self._send_method_not_allowed("GET, HEAD")
            return

        if path == ASR_UPSTREAM_PATH:
            self._dispatch_voice_asr(method)
            return

        if path == '/api/mipod_voice/ledger/voice':
            self._dispatch_ledger_voice(method)
            return

        if path == '/api/mipod_voice/conversation':
            self._dispatch_conversation_voice(method)
            return

        if path in _VOICE_HA_PASSTHROUGH:
            self._dispatch_voice_passthrough(path, method)
            return

        if path.startswith("/api/"):
            self._dispatch_private(path, method)
            return

        self._send_json(404, {"error": "not_found"})

    def _dispatch_voice_passthrough(self, path: str, method: str) -> None:
        """Relay the speaker's HA-owned voice endpoints; HA checks the bearer itself."""
        authorization = self._one_header("Authorization")
        if authorization is None or _ASR_BEARER_RE.fullmatch(authorization) is None:
            self._send_json(401, {"error": "unauthorized"})
            return
        if method != "POST":
            self._send_method_not_allowed("POST")
            return
        try:
            length = int(self._one_header("Content-Length") or "0")
        except ValueError:
            length = -1
        if not 0 < length <= 65536:
            self._send_json(400, {"error": "invalid_request"})
            return
        body = self.rfile.read(length)
        base = os.environ.get("MIPOD_HA_URL", "http://homeassistant:8123")
        request = Request(base + path, data=body, method="POST", headers={
            "Authorization": authorization, "Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=60) as response:
                status, payload = response.status, response.read(1024 * 1024)
        except HTTPError as error:
            status, payload = error.code, error.read(65536)
        except (OSError, URLError):
            self._send_json(503, {"error": "voice_upstream_unavailable"})
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _dispatch_voice_asr(self, method: str) -> None:
        authorization = self._one_header("Authorization")
        if authorization is None or _ASR_BEARER_RE.fullmatch(authorization) is None:
            self._send_json(401, {"error": "unauthorized"})
            return
        if method != "POST":
            self._send_method_not_allowed("POST")
            return

        try:
            has_query = bool(urlsplit(self.path).query)
        except ValueError:
            self._send_json(400, {"error": "invalid_request"})
            return
        if has_query:
            self._send_json(400, {"error": "invalid_request"})
            return

        content_type = self._one_header("Content-Type")
        if content_type is None or not _valid_asr_content_type(content_type):
            self._send_json(400, {"error": "invalid_request"})
            return

        self.connection.settimeout(ASR_CLIENT_TIMEOUT_SECONDS)
        try:
            body, length = self._read_bounded_body(
                limit=ASR_REQUEST_LIMIT, require_length=True
            )
            if length is None or length == 0:
                raise HttpAuthError(400, "invalid_request")
        except HttpAuthError as error:
            self._send_auth_error(error)
            return

        connection: http.client.HTTPConnection | None = None
        upstream_status = 503
        transcript: str | None = None
        try:
            connection = _new_asr_connection()
            connection.putrequest(
                "POST", ASR_UPSTREAM_PATH, skip_host=True, skip_accept_encoding=True
            )
            connection.putheader("Host", "homeassistant:8123")
            connection.putheader("Connection", "close")
            connection.putheader("Content-Length", str(len(body)))
            connection.putheader("Authorization", authorization)
            connection.putheader("Content-Type", content_type)
            connection.putheader("Accept", "application/json")
            connection.endheaders(body)
            response = connection.getresponse()
            if response.status == 401:
                upstream_status = 401
            elif response.status == 200:
                raw_response = response.read(ASR_RESPONSE_LIMIT + 1)
                if len(raw_response) <= ASR_RESPONSE_LIMIT:
                    try:
                        payload = json.loads(raw_response.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        payload = None
                    if isinstance(payload, dict) and isinstance(payload.get("text"), str):
                        transcript = payload["text"]
                        upstream_status = 200
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            upstream_status = 503
        finally:
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass

        if upstream_status == 200 and transcript is not None:
            self._send_json(200, {"text": transcript})
        elif upstream_status == 401:
            self._send_json(401, {"error": "unauthorized"})
        else:
            self._send_json(503, {"error": "asr_unavailable"})

    def _dispatch_conversation_voice(self, method: str) -> None:
        backend = getattr(self.server, 'local_conversations', None)
        if backend is None:
            # Without a local store, HA keeps the history (the web reads it there too).
            self._dispatch_voice_passthrough('/api/mipod_voice/conversation', method)
            return
        token = getattr(self.server, 'conversation_voice_token', None)
        header = self._one_header('Authorization')
        if backend is None or not token or header is None or not hmac.compare_digest(header.encode('utf-8'), ('Bearer ' + token).encode('utf-8')):
            self._send_json(401, {'error': 'unauthorized'})
            return
        if method != 'POST':
            self._send_method_not_allowed('POST')
            return
        try:
            if urlsplit(self.path).query or self._one_header('Content-Type') != 'application/json':
                raise ValueError()
            body, _ = self._read_bounded_body(limit=32768)
            self._send_json(200, backend.write(json.loads(body)))
        except (ValueError, TypeError, KeyError):
            self._send_json(400, {'error': 'invalid_request'})
        except HttpAuthError as error:
            self._send_auth_error(error)
        except sqlite3.Error:
            self._send_json(503, {'error': 'records_unavailable'})

    def _dispatch_ledger_voice(self, method: str) -> None:
        backend = getattr(self.server, 'local_ledger', None)
        token = getattr(self.server, 'ledger_voice_token', None)
        header = self._one_header('Authorization')
        if backend is None or not token or header is None or not hmac.compare_digest(header.encode('utf-8'), ('Bearer ' + token).encode('utf-8')):
            self._send_json(401, {'error': 'unauthorized'})
            return
        if method != 'POST':
            self._send_method_not_allowed('POST')
            return
        try:
            if urlsplit(self.path).query or self._one_header('Content-Type') != 'application/json':
                raise ValueError()
            body, _ = self._read_bounded_body()
            if len(body) > 8192:
                raise ValueError()
            result = backend.voice(json.loads(body))
            self._send_json(200, result)
        except (ValueError, TypeError, KeyError):
            self._send_json(400, {'error': 'invalid_request'})
        except HttpAuthError as error:
            self._send_auth_error(error)
        except sqlite3.Error:
            self._send_json(503, {'error': 'records_unavailable'})

    def _dispatch_login(self, method: str) -> None:
        if self.server.auth.anonymous_access:
            try:
                self._require_host()
            except HttpAuthError as error:
                self._send_auth_error(error)
                return
            self._send_json(404, {"error": "not_found"})
            return
        if method != "POST":
            try:
                self._require_host()
            except HttpAuthError as error:
                self._send_auth_error(error)
                return
            self._send_method_not_allowed("POST")
            return

        body, content_length = self._read_login_body()
        try:
            connection = self.server.open_database()
        except sqlite3.Error:
            self._send_json(500, {"error": "internal_error"})
            return
        try:
            result = self.server.auth.login(
                connection,
                body,
                self._one_header("Content-Type"),
                host=self._one_header("Host"),
                origin=self._one_header("Origin"),
                content_length=content_length,
            )
            self._send_json(
                200,
                {"csrf_token": result.csrf_token, "expires_at": result.expires_at},
                headers={"Set-Cookie": result.set_cookie},
            )
        except HttpAuthError as error:
            self._send_auth_error(error)
        except sqlite3.Error:
            self._send_json(500, {"error": "internal_error"})
        finally:
            connection.close()

    def _dispatch_private(self, path: str, method: str) -> None:
        try:
            connection = self.server.open_database()
        except sqlite3.Error:
            self._send_json(500, {"error": "internal_error"})
            return

        try:
            token = self._session_token()
            origin = self._one_header("Origin")
            csrf = self._csrf_token()
            item_id = self._device_id_from_path(path)

            if path == "/api/session" and method == "GET":
                session = self.server.auth.get_session(connection, token)
                payload = {
                    "csrf_token": session.csrf_token,
                    "expires_at": session.expires_at,
                }
                if session.anonymous:
                    payload["anonymous"] = True
                self._send_json(200, payload)
                return

            if path in {"/api/ledger/export", "/api/ledger/backup"} and method == "GET":
                self.server.auth.get_session(connection, token)
                kind = path.rsplit("/", 1)[1]
                local = getattr(self.server, 'local_ledger', None)
                code, result = (200, local.download(kind)) if local else ledger_download(kind)
                if code != 200:
                    self._send_json(code, result)
                    return
                self.send_response(200)
                for name, value in private_response_headers().items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "text/csv; charset=utf-8" if kind == "export" else "application/vnd.sqlite3")
                filename = "mipod-ledger.csv" if kind == "export" else "mipod-ledger.sqlite3"
                self.send_header("Content-Disposition", 'attachment; filename="' + filename + '"')
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
                return

            if path in {"/api/conversations", "/api/ledger"} and method in {"GET", "POST", "DELETE"}:
                allowed = {"GET", "DELETE"} if path == "/api/conversations" else {"GET", "POST"}
                self.server.auth.get_session(connection, token)
                if method not in allowed:
                    self._send_method_not_allowed(", ".join(sorted(allowed)))
                    return
                if method == "GET":
                    try:
                        if path == "/api/ledger":
                            query = ledger_query(urlsplit(self.path).query)
                            local = getattr(self.server, 'local_ledger', None)
                            code, result = (200, local.web(query=query)) if local else ledger(query=query)
                        else:
                            local = getattr(self.server, 'local_conversations', None)
                            code, result = (200, local.list()) if local else conversations()
                    except ValueError:
                        raise HttpAuthError(400, "invalid_request")
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    body, _ = self._read_bounded_body()
                    try:
                        payload = json.loads(body)
                        if path == "/api/ledger":
                            payload = normalize_ledger(payload)
                        elif not isinstance(payload, dict) or set(payload) != {"id"}:
                            raise ValueError()
                        else:
                            identifier(payload["id"])
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                    local = getattr(self.server, 'local_ledger', None)
                    try:
                        if path == '/api/ledger':
                            code, result = (200, local.web(payload)) if local else ledger(payload)
                        else:
                            local = getattr(self.server, 'local_conversations', None)
                            code, result = (200, local.delete(payload['id'])) if local else conversations(payload)
                    except (ValueError, TypeError, KeyError):
                        raise HttpAuthError(400, "invalid_request")
                self._send_json(code, result)
                return

            if path == "/api/music" and method == "POST":
                self.server.auth.authorize_write(connection, token, csrf, origin)
                body, _ = self._read_bounded_body()
                try:
                    payload = normalize_music(json.loads(body))
                except (ValueError, TypeError):
                    raise HttpAuthError(400, "invalid_request")
                code, result = music(payload)
                self._send_json(code, result)
                return

            if path in {"/api/chat", "/api/speak", "/api/intelligence"} and method in self._allowed_methods(path).split(", "):
                name = path.rsplit("/", 1)[1]
                payload = None
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    if method == "POST":
                        body, _ = self._read_bounded_body()
                        try:
                            payload = normalize_feature(name, json.loads(body))
                        except (ValueError, TypeError):
                            raise HttpAuthError(400, "invalid_request")
                try:
                    code, result = feature(name, method, payload, urlsplit(self.path).query)
                except ValueError:
                    raise HttpAuthError(400, "invalid_request")
                self._send_json(code, result)
                return

            if path in {"/api/entities", "/api/integrations"} and method in {"GET", "POST"}:
                name = path.rsplit("/", 1)[1]
                payload = None
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    body, _ = self._read_bounded_body()
                    try:
                        payload = normalize_management(name, json.loads(body))
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                if urlsplit(self.path).query:
                    raise HttpAuthError(400, "invalid_request")
                code, result = management(name, payload)
                self._send_json(code, result)
                return

            if path == "/api/integration-flow" and method == "POST":
                self.server.auth.authorize_write(connection, token, csrf, origin)
                if urlsplit(self.path).query:
                    raise HttpAuthError(400, "invalid_request")
                body, _ = self._read_bounded_body()
                try:
                    payload = json.loads(body)
                    if not isinstance(payload, dict):
                        raise ValueError('invalid request')
                    if set(payload) == {'action', 'kind', 'target'} and payload['action'] == 'start':
                        code, result = self.server.integration_flows.start(token, payload['kind'], payload['target'])
                    elif set(payload) == {'action', 'handle', 'values'} and payload['action'] == 'submit':
                        code, result = self.server.integration_flows.submit(token, payload['handle'], payload['values'])
                    elif set(payload) == {'action', 'handle'} and payload['action'] == 'refresh':
                        code, result = self.server.integration_flows.refresh(token, payload['handle'])
                    elif set(payload) == {'action', 'handle'} and payload['action'] == 'cancel':
                        code, result = self.server.integration_flows.cancel(token, payload['handle'])
                    else:
                        raise ValueError('invalid request')
                except (ValueError, TypeError):
                    raise HttpAuthError(400, "invalid_request")
                self._send_json(code, result)
                return

            if path == "/api/integration-handlers" and method == "GET":
                self.server.auth.get_session(connection, token)
                if urlsplit(self.path).query:
                    raise HttpAuthError(400, "invalid_request")
                code, result = integration_handlers()
                self._send_json(code, result)
                return

            if path == "/api/settings" and method == "GET":
                self.server.auth.get_session(connection, token)
                code, result = settings()
                self._send_json(code, result)
                return

            if path in {"/api/lights", "/api/schedules", "/api/speaker", "/api/nightmode"} and method in {"GET", "POST"}:
                service = {"/api/lights": lights, "/api/schedules": schedules, "/api/speaker": speaker, "/api/nightmode": nightmode}[path]
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                    code, result = service()
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    body, _ = self._read_bounded_body()
                    try:
                        normalizer = {"/api/lights": normalize_light, "/api/schedules": normalize_schedule, "/api/speaker": normalize_speaker, "/api/nightmode": normalize_nightmode}[path]
                        payload = normalizer(json.loads(body))
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                    code, result = service(payload)
                self._send_json(code, result)
                return

            if path in {"/api/alarms", "/api/alarm-playlists"} and method in {"GET", "POST"}:
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                    code, result = request_service("alarms" if path == "/api/alarms" else "alarm-playlists")
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    if path != "/api/alarms":
                        self._send_method_not_allowed("GET")
                        return
                    body, _ = self._read_bounded_body()
                    try:
                        payload = normalize_alarm(json.loads(body))
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                    code, result = request_service("alarms", payload)
                self._send_json(code, result)
                return

            if path == "/api/native-stereo" and method in {"GET", "POST"}:
                if urlsplit(self.path).query:
                    raise HttpAuthError(400, "invalid_request")
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                    code, result = request_service("native-stereo")
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    body, _ = self._read_bounded_body()
                    try:
                        payload = json.loads(body)
                        if not isinstance(payload, dict) or set(payload) != {"action"} or payload["action"] not in {"disconnect", "reconnect"}:
                            raise ValueError()
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                    code, result = request_service("native-stereo", payload)
                self._send_json(code, result)
                return

            if path == "/api/music-queue" and method in {"GET", "POST"}:
                if urlsplit(self.path).query:
                    raise HttpAuthError(400, "invalid_request")
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                    code, result = request_service("music-queue")
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    body, _ = self._read_bounded_body()
                    try:
                        payload = normalize_queue_edit(json.loads(body))
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                    code, result = request_service("music-queue", payload)
                self._send_json(code, result)
                return

            if path == "/api/ambient" and method in {"GET", "POST"}:
                if urlsplit(self.path).query:
                    raise HttpAuthError(400, "invalid_request")
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                    code, result = request_ambient()
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    body, _ = self._read_bounded_body()
                    try:
                        payload = normalize_ambient(json.loads(body))
                        if payload["action"] == "status":
                            raise ValueError()
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                    code, result = request_ambient(payload)
                self._send_json(code, result)
                return

            if path in {"/api/stereo", "/api/player"} and method in {"GET", "POST"}:
                service = request_stereo if path == "/api/stereo" else request_player
                actions = {"enable", "disable", "swap", "reconcile"} if path == "/api/stereo" else {"pause", "resume", "previous", "next"}
                if method == "GET":
                    self.server.auth.get_session(connection, token)
                    code, result = service()
                else:
                    self.server.auth.authorize_write(connection, token, csrf, origin)
                    body, content_length = self._read_bounded_body()
                    try:
                        payload = json.loads(body)
                        play = (path == "/api/player" and isinstance(payload, dict)
                                and set(payload) == {"action", "song_id"}
                                and payload["action"] == "play"
                                and isinstance(payload["song_id"], str)
                                and _PLAYLIST_URI.fullmatch(payload["song_id"]) is not None)
                        play = play or (path == "/api/player" and isinstance(payload, dict)
                                and set(payload) == {"action", "volume"}
                                and payload["action"] in ("volume", "level")
                                and type(payload["volume"]) is int
                                and 0 <= payload["volume"] <= 100)
                        if not play and (not isinstance(payload, dict) or set(payload) != {"action"}
                                or payload["action"] not in actions):
                            raise ValueError()
                    except (ValueError, TypeError):
                        raise HttpAuthError(400, "invalid_request")
                    code, result = service(dict(payload) if play else payload["action"])
                self._send_json(code, result)
                return

            if path == "/api/diagnostics" and method == "GET":
                self.server.auth.get_session(connection, token)
                self._send_json(200, dict(_DIAGNOSTICS))
                return

            if path == "/api/logout" and method == "POST":
                self.server.auth.authorize_write(connection, token, csrf, origin)
                body, content_length = self._read_bounded_body()
                if body or (content_length not in {None, 0}):
                    raise HttpAuthError(400, "invalid_request")
                self.server.auth.logout(connection, token, csrf, origin)
                self.server.integration_flows.cancel_owner(token)
                self._send_json(
                    204,
                    {},
                    headers={"Set-Cookie": expired_session_cookie(self.server.auth.config)},
                )
                return

            if path == "/api/devices" and method == "GET":
                self.server.auth.get_session(connection, token)
                records = [device.as_dict() for device in list_devices(connection)]
                self._send_json(200, records)
                return

            if path == "/api/devices" and method == "POST":
                self.server.auth.authorize_write(connection, token, csrf, origin)
                body, content_length = self._read_bounded_body()
                payload = parse_json_body(
                    body,
                    self._one_header("Content-Type"),
                    content_length=content_length,
                )
                if not isinstance(payload, dict) or set(payload) != {"name", "type"}:
                    raise HttpAuthError(400, "invalid_request")
                device = create_device(connection, payload["name"], payload["type"])
                self._send_json(
                    201,
                    device.as_dict(),
                    headers={
                        "ETag": self._etag(device.version),
                        "Location": f"/api/devices/{device.id}",
                    },
                )
                return

            if item_id is not None and method == "GET":
                self.server.auth.get_session(connection, token)
                device = get_device(connection, item_id)
                self._send_json(
                    200,
                    device.as_dict(),
                    headers={"ETag": self._etag(device.version)},
                )
                return

            if item_id is not None and method == "PATCH":
                self.server.auth.authorize_write(connection, token, csrf, origin)
                expected_version = self._if_match_version()
                body, content_length = self._read_bounded_body()
                payload = parse_json_body(
                    body,
                    self._one_header("Content-Type"),
                    content_length=content_length,
                )
                if (
                    not isinstance(payload, dict)
                    or not payload
                    or not set(payload).issubset({"name", "type"})
                ):
                    raise HttpAuthError(400, "invalid_request")
                changes: dict[str, object] = {}
                if "name" in payload:
                    changes["name"] = payload["name"]
                if "type" in payload:
                    changes["device_type"] = payload["type"]
                device = update_device(
                    connection, item_id, expected_version, **changes
                )
                self._send_json(
                    200,
                    device.as_dict(),
                    headers={"ETag": self._etag(device.version)},
                )
                return

            if item_id is not None and method == "DELETE":
                self.server.auth.authorize_write(connection, token, csrf, origin)
                expected_version = self._if_match_version()
                body, content_length = self._read_bounded_body()
                if body or (content_length not in {None, 0}):
                    raise HttpAuthError(400, "invalid_request")
                delete_device(connection, item_id, expected_version)
                self._send_json(204, {})
                return

            # A private API prefix is authenticated before returning route or
            # method errors, so anonymous callers consistently receive 401.
            self.server.auth.get_session(connection, token)
            if self._route_exists(path):
                allowed = self._allowed_methods(path)
                self._send_method_not_allowed(allowed)
            else:
                self._send_json(404, {"error": "not_found"})
        except HttpAuthError as error:
            self._send_auth_error(error)
        except DeviceCapacityError:
            self._send_json(409, {"error": "capacity_reached"})
        except DeviceVersionConflictError:
            self._send_json(409, {"error": "version_conflict"})
        except DeviceNotFoundError:
            self._send_json(404, {"error": "not_found"})
        except InvalidDeviceError:
            self._send_json(400, {"error": "invalid_request"})
        except sqlite3.Error:
            self._send_json(500, {"error": "internal_error"})
        finally:
            connection.close()

    def _device_id_from_path(self, path: str) -> str | None:
        parts = path.split("/")
        if len(parts) == 4 and parts[1:3] == ["api", "devices"] and parts[3]:
            return parts[3]
        return None

    @staticmethod
    def _route_exists(path: str) -> bool:
        return path in {
            "/api/session",
            "/api/diagnostics",
            "/api/stereo",
            "/api/native-stereo",
            "/api/player",
            "/api/ambient",
            "/api/speaker",
            "/api/nightmode",
            "/api/music",
            "/api/music-queue",
            "/api/chat",
            "/api/speak",
            "/api/intelligence",
            "/api/settings",
            "/api/entities",
            "/api/integrations",
            "/api/integration-handlers",
            "/api/integration-flow",
            "/api/alarms",
            "/api/alarm-playlists",
            "/api/conversations",
            "/api/ledger",
            "/api/ledger/export",
            "/api/ledger/backup",
            "/api/lights",
            "/api/schedules",
            "/api/logout",
            "/api/devices",
        } or (
            _CoreRequestHandler._device_id_from_path_static(path) is not None
        )

    @staticmethod
    def _device_id_from_path_static(path: str) -> str | None:
        parts = path.split("/")
        if len(parts) == 4 and parts[1:3] == ["api", "devices"] and parts[3]:
            return parts[3]
        return None

    @staticmethod
    def _allowed_methods(path: str) -> str:
        if path == "/api/chat":
            return "GET, POST, DELETE"
        if path in {"/api/speak", "/api/integration-flow"}:
            return "POST"
        if path == "/api/intelligence":
            return "GET, POST"
        if path in {"/api/entities", "/api/integrations"}:
            return "GET, POST"
        if path in {"/api/settings", "/api/integration-handlers"}:
            return "GET"
        if path == "/api/conversations":
            return "GET, DELETE"
        if path == "/api/ledger":
            return "GET, POST"
        if path in {"/api/stereo", "/api/native-stereo", "/api/player", "/api/ambient", "/api/alarms", "/api/lights", "/api/schedules", "/api/speaker", "/api/nightmode"}:
            return "GET, POST"
        if path == "/api/session":
            return "GET"
        if path == "/api/diagnostics":
            return "GET"
        if path == "/api/music-queue":
            return "GET, POST"
        if path == "/api/music":
            return "POST"
        if path == "/api/logout":
            return "POST"
        if path == "/api/devices":
            return "GET, POST"
        if _CoreRequestHandler._device_id_from_path_static(path) is not None:
            return "GET, PATCH, DELETE"
        return "GET"

    def _if_match_version(self) -> int:
        values = self._header_values("If-Match")
        if not values:
            raise HttpAuthError(428, "precondition_required")
        if len(values) != 1:
            raise HttpAuthError(400, "invalid_if_match")
        match = _IF_MATCH_RE.fullmatch(values[0])
        if match is None:
            raise HttpAuthError(400, "invalid_if_match")
        try:
            return int(match.group(1))
        except ValueError:
            raise HttpAuthError(400, "invalid_if_match") from None

    @staticmethod
    def _etag(version: int) -> str:
        return f'"{version}"'

    def _send_method_not_allowed(self, allowed: str) -> None:
        self.close_connection = True
        self._send_json(
            405,
            {"error": "method_not_allowed"},
            headers={"Allow": allowed},
        )


def create_server(
    *,
    database: str | os.PathLike[str],
    bind_host: str,
    port: int,
    allowed_host: str,
    allowed_origin: str,
    mode: str,
    auth_mode: str = "password",
    login_limiter: FixedWindowLoginLimiter | None = None,
    web_root: str | os.PathLike[str] | None = None,
    local_ledger_path: str | os.PathLike[str] | None = None,
    ledger_voice_token: str | None = None,
    local_conversations_path: str | os.PathLike[str] | None = None,
    conversation_voice_token: str | None = None,
) -> CoreHTTPServer:
    """Validate configuration, initialize schema, and create a server socket."""

    if not isinstance(bind_host, str) or not bind_host:
        raise ValueError("bind_host must be a nonempty address")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("port must be an integer from 0 through 65535")
    try:
        database_path = os.fspath(database)
    except (TypeError, ValueError):
        raise TypeError("database must be a filesystem path") from None
    if not isinstance(database_path, str) or not database_path or database_path == ":memory:":
        raise ValueError("database must be a persistent filesystem path")

    config = HttpAuthConfig(
        mode=mode,
        allowed_origin=allowed_origin,
        allowed_host=allowed_host,
    )
    if not isinstance(auth_mode, str) or auth_mode not in {"password", "open"}:
        raise ValueError("auth_mode must be 'password' or 'open'")
    auth = HttpAuthService(
        config,
        login_limiter=login_limiter,
        anonymous_access=auth_mode == "open",
    )
    initialize_database(database_path)
    if (local_ledger_path is None) != (ledger_voice_token is None):
        raise ValueError('local ledger and voice credential must be configured together')
    if ledger_voice_token is not None and (not isinstance(ledger_voice_token, str) or not 32 <= len(ledger_voice_token) <= 256 or not ledger_voice_token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in ledger_voice_token)):
        raise ValueError('invalid ledger voice credential')
    local = LocalLedger(local_ledger_path) if local_ledger_path is not None else None
    if (local_conversations_path is None) != (conversation_voice_token is None):
        raise ValueError('local conversations and voice credential must be configured together')
    if conversation_voice_token is not None and (not isinstance(conversation_voice_token, str) or not 32 <= len(conversation_voice_token) <= 256 or not conversation_voice_token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in conversation_voice_token)):
        raise ValueError('invalid conversation voice credential')
    local_history = LocalConversations(local_conversations_path) if local_conversations_path is not None else None
    return CoreHTTPServer(
        (bind_host, port),
        _CoreRequestHandler,
        database=database_path,
        auth=auth,
        web_root=web_root,
        local_ledger=local,
        ledger_voice_token=ledger_voice_token,
        local_conversations=local_history,
        conversation_voice_token=conversation_voice_token,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the MiPod Core JSON HTTP server")
    parser.add_argument("--database", required=True, help="persistent SQLite database path")
    parser.add_argument("--bind-host", required=True, help="local bind address")
    parser.add_argument("--port", required=True, type=int, help="listen port")
    parser.add_argument("--allowed-host", required=True, help="single accepted Host value")
    parser.add_argument("--allowed-origin", required=True, help="single accepted Origin")
    parser.add_argument("--mode", required=True, choices=("local", "tls"))
    parser.add_argument(
        "--auth-mode",
        choices=("password", "open"),
        default="password",
        help="password login by default; open disables login, sessions, and CSRF checks",
    )
    parser.add_argument('--local-ledger', help='prepared local ledger database; activates local ledger ownership')
    parser.add_argument('--ledger-voice-token-file', help='file containing the local ledger voice credential')
    parser.add_argument('--local-conversations', help='prepared local conversations database')
    parser.add_argument('--conversation-voice-token-file', help='file containing the conversation voice credential')
    arguments = parser.parse_args(argv)

    server = create_server(
        database=arguments.database,
        bind_host=arguments.bind_host,
        port=arguments.port,
        allowed_host=arguments.allowed_host,
        allowed_origin=arguments.allowed_origin,
        mode=arguments.mode,
        auth_mode=arguments.auth_mode,
        local_ledger_path=arguments.local_ledger,
        ledger_voice_token=Path(arguments.ledger_voice_token_file).read_text().strip() if arguments.ledger_voice_token_file else None,
        local_conversations_path=arguments.local_conversations,
        conversation_voice_token=Path(arguments.conversation_voice_token_file).read_text().strip() if arguments.conversation_voice_token_file else None,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


__all__ = ["CoreHTTPServer", "create_server", "main"]


if __name__ == "__main__":
    raise SystemExit(main())

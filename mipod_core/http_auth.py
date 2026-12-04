"""HTTP-independent request authentication and security helpers.

The eventual HTTP server should call :class:`HttpAuthService` at its route
boundary. This module deliberately does not open sockets, trust forwarding
headers, format request data into errors, or log credentials.
"""

from __future__ import annotations

import ipaddress
import json
import math
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from email.message import Message
from typing import Callable, Mapping
from urllib.parse import urlsplit

from .login import login as verify_login
from .sessions import (
    SESSION_TTL_SECONDS,
    create_csrf_token,
    revoke_session,
    validate_csrf_token,
    validate_session,
)


JSON_BODY_LIMIT = 16 * 1024
LOGIN_WINDOW_SECONDS = 60
LOGIN_WINDOW_LIMIT = 30
SESSION_COOKIE_NAME = "mipod_session"
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_DECIMAL_RE = re.compile(r"[0-9]+\Z")


class HttpAuthConfigError(ValueError):
    """The HTTP authentication deployment configuration is inconsistent."""


class HttpAuthError(Exception):
    """A safe, handler-ready HTTP error that contains no request data."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.error_code = error_code
        self.headers = dict(headers or {})
        super().__init__(error_code)

    @property
    def body(self) -> dict[str, str]:
        return {"error": self.error_code}


class _InputError(HttpAuthError):
    def __init__(self, status_code: int, error_code: str) -> None:
        super().__init__(status_code, error_code)


@dataclass(frozen=True)
class _Authority:
    hostname: str
    port: int | None
    is_ip: bool
    is_ipv6: bool = False

    @property
    def loopback(self) -> bool:
        if self.hostname == "localhost":
            return True
        if not self.is_ip:
            return False
        try:
            return ipaddress.ip_address(self.hostname).is_loopback
        except ValueError:  # pragma: no cover - guarded by _parse_authority
            return False

    def render(self) -> str:
        hostname = f"[{self.hostname}]" if self.is_ipv6 else self.hostname
        if self.port is None:
            return hostname
        return f"{hostname}:{self.port}"


def _parse_authority(value: object) -> _Authority:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid authority")
    if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError("invalid authority")
    if any(character in value for character in "/?#@\\%"):
        raise ValueError("invalid authority")

    port: int | None = None
    is_ipv6 = value.startswith("[")
    if is_ipv6:
        closing = value.find("]")
        if closing < 0:
            raise ValueError("invalid authority")
        host_text = value[1:closing]
        suffix = value[closing + 1 :]
        if suffix:
            if not suffix.startswith(":") or _DECIMAL_RE.fullmatch(suffix[1:]) is None:
                raise ValueError("invalid authority")
            port = int(suffix[1:])
        try:
            address = ipaddress.IPv6Address(host_text)
        except ValueError as error:
            raise ValueError("invalid authority") from error
        hostname = address.compressed
        is_ip = True
    else:
        if value.count(":") > 1:
            raise ValueError("invalid authority")
        if ":" in value:
            host_text, port_text = value.rsplit(":", 1)
            if _DECIMAL_RE.fullmatch(port_text) is None:
                raise ValueError("invalid authority")
            port = int(port_text)
        else:
            host_text = value
        if not host_text:
            raise ValueError("invalid authority")
        lowered = host_text.lower()
        try:
            address = ipaddress.IPv4Address(lowered)
        except ValueError:
            if lowered == "localhost":
                hostname = lowered
                is_ip = False
            else:
                if len(lowered) > 253 or any(
                    _HOST_LABEL_RE.fullmatch(label) is None
                    for label in lowered.split(".")
                ):
                    raise ValueError("invalid authority")
                hostname = lowered
                is_ip = False
        else:
            hostname = str(address)
            is_ip = True

    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid authority")
    return _Authority(hostname, port, is_ip, is_ipv6)


def _parse_origin(value: object) -> tuple[str, _Authority]:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid origin")
    if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError("invalid origin")
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme
        if scheme not in {"http", "https"}:
            raise ValueError("invalid origin")
        if not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("invalid origin")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("invalid origin")
        authority = _parse_authority(parsed.netloc)
    except (TypeError, ValueError) as error:
        raise ValueError("invalid origin") from error

    # Require one canonical origin serialization so configuration errors fail
    # at startup and incoming Origin comparison can remain an exact string check.
    if value != f"{scheme}://{authority.render()}":
        raise ValueError("invalid origin")
    if authority.port == (80 if scheme == "http" else 443):
        raise ValueError("invalid origin")
    return scheme, authority


@dataclass(frozen=True)
class HttpAuthConfig:
    """Validated single-host deployment settings for local or TLS mode."""

    mode: str
    allowed_origin: str
    allowed_host: str
    _origin_authority: _Authority = field(init=False, repr=False, compare=False)
    _host_authority: _Authority = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str) or self.mode not in {"local", "tls"}:
            raise HttpAuthConfigError("mode must be 'local' or 'tls'")
        try:
            scheme, origin_authority = _parse_origin(self.allowed_origin)
            host_authority = _parse_authority(self.allowed_host)
        except ValueError as error:
            raise HttpAuthConfigError(
                "allowed origin or host is malformed"
            ) from None

        expected_scheme = "http" if self.mode == "local" else "https"
        if scheme != expected_scheme:
            raise HttpAuthConfigError("origin scheme does not match deployment mode")
        if self.mode == "local" and not origin_authority.loopback:
            raise HttpAuthConfigError("local mode requires a loopback origin")
        object.__setattr__(self, "_origin_authority", origin_authority)
        object.__setattr__(self, "_host_authority", host_authority)

    @property
    def secure_cookie(self) -> bool:
        return self.mode == "tls"


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    retry_after: int | None = None


class FixedWindowLoginLimiter:
    """Thread-safe process-global fixed-window limiter for login POSTs."""

    def __init__(
        self,
        *,
        limit: int = LOGIN_WINDOW_LIMIT,
        window_seconds: int = LOGIN_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if (
            isinstance(window_seconds, bool)
            or not isinstance(window_seconds, int)
            or window_seconds < 1
        ):
            raise ValueError("window_seconds must be a positive integer")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._limit = limit
        self._window_seconds = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._window_started: float | None = None
        self._attempts = 0

    def check(self) -> RateLimitDecision:
        """Consume one attempt, including requests with invalid content."""

        current = self._clock()
        if isinstance(current, bool) or not isinstance(current, (int, float)):
            raise TypeError("monotonic clock must return a number")
        current = float(current)
        if not math.isfinite(current):
            raise ValueError("monotonic clock must return a finite number")

        with self._lock:
            if self._window_started is None:
                self._window_started = current
                self._attempts = 0
            # A monotonic clock should not move backwards. Clamping also keeps
            # test doubles and unusual platforms from extending the window.
            if current < self._window_started:
                current = self._window_started
            elapsed = current - self._window_started
            if elapsed >= self._window_seconds:
                self._window_started = current
                self._attempts = 0
                elapsed = 0.0

            self._attempts += 1
            if self._attempts <= self._limit:
                return RateLimitDecision(True)
            retry_after = max(1, math.ceil(self._window_seconds - elapsed))
            return RateLimitDecision(False, retry_after)


_PROCESS_LOGIN_LIMITER = FixedWindowLoginLimiter()


@dataclass(frozen=True)
class SessionView:
    expires_at: int
    csrf_token: str = field(repr=False)
    anonymous: bool = False


@dataclass(frozen=True)
class LoginResult:
    session_token: str = field(repr=False)
    expires_at: int
    csrf_token: str = field(repr=False)
    set_cookie: str = field(repr=False)


def _content_type_is_json(content_type: object) -> bool:
    if not isinstance(content_type, str) or not content_type:
        return False
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in content_type):
        return False
    message = Message()
    try:
        message["content-type"] = content_type
        if message.get_content_type().lower() != "application/json":
            return False
        params = message.get_params()[1:]
    except (TypeError, ValueError):
        return False

    seen_charset = False
    for key, value in params:
        if key.lower() != "charset" or seen_charset:
            return False
        if not isinstance(value, str) or value.lower() != "utf-8":
            return False
        seen_charset = True
    return True


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("non-finite JSON number")
    return parsed


def parse_json_body(
    body: object,
    content_type: object,
    *,
    content_length: object | None = None,
) -> object:
    """Decode a bounded UTF-8 ``application/json`` body without echoing it."""

    if content_length is not None:
        if (
            isinstance(content_length, bool)
            or not isinstance(content_length, int)
            or content_length < 0
        ):
            raise _InputError(400, "invalid_request")
        if content_length > JSON_BODY_LIMIT:
            raise _InputError(413, "request_too_large")

    if isinstance(body, (bytes, bytearray)):
        body_length = len(body)
    elif isinstance(body, memoryview):
        body_length = body.nbytes
    else:
        raise _InputError(400, "invalid_request")

    if body_length > JSON_BODY_LIMIT:
        raise _InputError(413, "request_too_large")
    if content_length is not None and content_length != body_length:
        raise _InputError(400, "invalid_request")
    if not _content_type_is_json(content_type):
        raise _InputError(415, "unsupported_media_type")

    try:
        raw = bytes(body)
        text = raw.decode("utf-8", errors="strict")
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_float=_finite_json_float,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _InputError(400, "invalid_json") from None


def private_response_headers() -> dict[str, str]:
    """Headers suitable for private JSON responses from the HTTP handlers."""

    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def session_cookie(session_token: object, config: HttpAuthConfig) -> str:
    """Format the session cookie with mode-specific Secure behavior."""

    if create_csrf_token(session_token) is None:
        raise ValueError("session token is invalid")
    attributes = [
        f"{SESSION_COOKIE_NAME}={session_token}",
        "Path=/",
        "HttpOnly",
        "SameSite=Strict",
        f"Max-Age={SESSION_TTL_SECONDS}",
    ]
    if config.secure_cookie:
        attributes.append("Secure")
    return "; ".join(attributes)


def expired_session_cookie(config: HttpAuthConfig) -> str:
    """Format a deletion cookie using the same path and security attributes."""

    attributes = [
        f"{SESSION_COOKIE_NAME}=",
        "Path=/",
        "HttpOnly",
        "SameSite=Strict",
        "Max-Age=0",
    ]
    if config.secure_cookie:
        attributes.append("Secure")
    return "; ".join(attributes)


class HttpAuthService:
    """Handler-facing authentication and request-security operations."""

    def __init__(
        self,
        config: HttpAuthConfig,
        *,
        login_limiter: FixedWindowLoginLimiter | None = None,
        anonymous_access: bool = False,
    ) -> None:
        if not isinstance(config, HttpAuthConfig):
            raise TypeError("config must be an HttpAuthConfig")
        if not isinstance(anonymous_access, bool):
            raise TypeError("anonymous_access must be a bool")
        self.config = config
        self.anonymous_access = anonymous_access
        self.login_limiter = (
            login_limiter if login_limiter is not None else _PROCESS_LOGIN_LIMITER
        )

    def require_host(self, host: object) -> None:
        """Reject missing or non-allowlisted Host values with a generic 403."""

        try:
            actual = _parse_authority(host)
        except ValueError:
            raise HttpAuthError(403, "forbidden") from None
        if actual != self.config._host_authority:
            raise HttpAuthError(403, "forbidden")

    def require_origin(self, origin: object) -> None:
        """Require the exact configured Origin value."""

        if not isinstance(origin, str) or origin != self.config.allowed_origin:
            raise HttpAuthError(403, "forbidden")

    def validate_request_headers(
        self,
        headers: Mapping[str, object],
        *,
        require_origin: bool = False,
    ) -> None:
        """Validate Host and, when requested, Origin from raw request headers.

        Forwarded and X-Forwarded-* fields are intentionally never consulted.
        Duplicate or missing security headers fail closed.
        """

        if not isinstance(headers, Mapping):
            raise TypeError("headers must be a mapping")

        def one_header(name: str) -> object | None:
            matches = [
                value
                for key, value in headers.items()
                if isinstance(key, str) and key.lower() == name
            ]
            return matches[0] if len(matches) == 1 else None

        host = one_header("host")
        self.require_host(host)
        if require_origin:
            self.require_origin(one_header("origin"))

    def login(
        self,
        connection: sqlite3.Connection,
        body: object,
        content_type: object,
        *,
        host: object,
        origin: object,
        content_length: object | None = None,
        now: int | None = None,
    ) -> LoginResult:
        """Count then validate a POST /api/login request and issue a session.

        The limiter is consulted before host, origin, media type, body size, or
        JSON validation. Thus every login request that reaches this method
        consumes an attempt, including malformed content and failed origins.
        """

        decision = self.login_limiter.check()
        if not decision.allowed:
            retry_after = decision.retry_after or 1
            raise HttpAuthError(
                429,
                "rate_limited",
                headers={"Retry-After": str(retry_after)},
            )

        self.require_host(host)
        self.require_origin(origin)
        payload = parse_json_body(
            body, content_type, content_length=content_length
        )
        if (
            not isinstance(payload, dict)
            or set(payload) != {"password"}
            or not isinstance(payload["password"], str)
        ):
            raise _InputError(400, "invalid_request")

        issued = verify_login(connection, payload["password"], now=now)
        if issued is None:
            raise HttpAuthError(401, "invalid_credentials")
        token, expires_at = issued
        csrf_token = create_csrf_token(token)
        if csrf_token is None:  # pragma: no cover - locally generated token
            raise RuntimeError("could not create a CSRF token")
        return LoginResult(
            session_token=token,
            expires_at=expires_at,
            csrf_token=csrf_token,
            set_cookie=session_cookie(token, self.config),
        )

    def get_session(
        self,
        connection: sqlite3.Connection,
        session_token: object,
        *,
        now: int | None = None,
    ) -> SessionView:
        """Return expiry and a session-bound CSRF token for an active session."""

        if self.anonymous_access:
            return SessionView(expires_at=0, csrf_token="", anonymous=True)
        expires_at = validate_session(connection, session_token, now=now)
        csrf_token = create_csrf_token(session_token)
        if expires_at is None or csrf_token is None:
            raise HttpAuthError(401, "unauthorized")
        return SessionView(expires_at=expires_at, csrf_token=csrf_token)

    def authorize_write(
        self,
        connection: sqlite3.Connection,
        session_token: object,
        csrf_token: object,
        origin: object,
        *,
        now: int | None = None,
    ) -> SessionView:
        """Require an active session, exact Origin, and matching CSRF token."""

        if self.anonymous_access:
            return SessionView(expires_at=0, csrf_token="", anonymous=True)
        expires_at = validate_session(connection, session_token, now=now)
        if expires_at is None:
            raise HttpAuthError(401, "unauthorized")
        self.require_origin(origin)
        if not validate_csrf_token(
            connection, session_token, csrf_token, now=now
        ):
            raise HttpAuthError(403, "forbidden")
        expected_csrf = create_csrf_token(session_token)
        if expected_csrf is None:  # pragma: no cover - validated session token
            raise HttpAuthError(403, "forbidden")
        return SessionView(expires_at=expires_at, csrf_token=expected_csrf)

    def logout(
        self,
        connection: sqlite3.Connection,
        session_token: object,
        csrf_token: object,
        origin: object,
        *,
        now: int | None = None,
    ) -> bool:
        """Authorize a logout mutation and revoke its session immediately."""

        self.authorize_write(
            connection,
            session_token,
            csrf_token,
            origin,
            now=now,
        )
        return revoke_session(connection, session_token)


__all__ = [
    "JSON_BODY_LIMIT",
    "LOGIN_WINDOW_LIMIT",
    "LOGIN_WINDOW_SECONDS",
    "SESSION_COOKIE_NAME",
    "FixedWindowLoginLimiter",
    "HttpAuthConfig",
    "HttpAuthConfigError",
    "HttpAuthError",
    "HttpAuthService",
    "LoginResult",
    "RateLimitDecision",
    "SessionView",
    "expired_session_cookie",
    "parse_json_body",
    "private_response_headers",
    "session_cookie",
]

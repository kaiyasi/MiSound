"""Tests for MiPod Core's HTTP-independent authentication helpers."""

from __future__ import annotations

import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor

from .http_auth import (
    JSON_BODY_LIMIT,
    FixedWindowLoginLimiter,
    HttpAuthConfig,
    HttpAuthConfigError,
    HttpAuthError,
    HttpAuthService,
    expired_session_cookie,
    parse_json_body,
    private_response_headers,
    session_cookie,
)
from .login import initialize_administrator
from .schema import initialize_schema
from .sessions import validate_session


LOCAL_ORIGIN = "http://127.0.0.1:18765"
LOCAL_HOST = "127.0.0.1:18765"
PASSWORD = "local-test-password-2026"
JSON_TYPE = "application/json"


class HttpAuthConfigTests(unittest.TestCase):
    def test_accepts_matching_local_and_tls_modes(self) -> None:
        local = HttpAuthConfig("local", LOCAL_ORIGIN, LOCAL_HOST)
        tls = HttpAuthConfig("tls", "https://core.example.test", "core.example.test")
        proxied_tls = HttpAuthConfig(
            "tls", "https://core.example.test", "127.0.0.1:18765"
        )

        self.assertFalse(local.secure_cookie)
        self.assertTrue(tls.secure_cookie)
        self.assertTrue(proxied_tls.secure_cookie)
        self.assertTrue(
            HttpAuthConfig("local", "http://[::1]:18765", "[::1]:18765")
        )

    def test_rejects_invalid_mode_origin_host_and_conflicts(self) -> None:
        invalid = [
            ("public", LOCAL_ORIGIN, LOCAL_HOST),
            ("local", "https://127.0.0.1:18765", LOCAL_HOST),
            ("local", "http://example.test", "example.test"),
            ("tls", "http://core.example.test", "core.example.test"),
            ("tls", "https://core.example.test", "bad/host"),
            ("tls", "https://core.example.test/path", "core.example.test"),
            ("tls", "https://user@core.example.test", "core.example.test"),
            ("local", "http://127.0.0.1:80", "127.0.0.1:80"),
        ]
        for mode, origin, host in invalid:
            with self.subTest(mode=mode, origin=origin, host=host):
                with self.assertRaises(HttpAuthConfigError):
                    HttpAuthConfig(mode, origin, host)

    def test_config_type_errors_are_reported_as_config_errors(self) -> None:
        with self.assertRaises(HttpAuthConfigError):
            HttpAuthConfig([], LOCAL_ORIGIN, LOCAL_HOST)  # type: ignore[arg-type]


class HttpAuthServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.connection = sqlite3.connect(":memory:", isolation_level=None)
        initialize_schema(cls.connection)
        initialize_administrator(cls.connection, PASSWORD)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.connection.close()

    def setUp(self) -> None:
        self.connection.execute("DELETE FROM sessions")
        self.monotonic = [100.0]
        limiter = FixedWindowLoginLimiter(clock=lambda: self.monotonic[0])
        self.service = HttpAuthService(
            HttpAuthConfig("local", LOCAL_ORIGIN, LOCAL_HOST),
            login_limiter=limiter,
        )

    def perform_login(
        self,
        password: str = PASSWORD,
        *,
        body: bytes | None = None,
        content_type: str = JSON_TYPE,
        now: int = 1_800_000_000,
    ):
        if body is None:
            body = json.dumps({"password": password}).encode("utf-8")
        return self.service.login(
            self.connection,
            body,
            content_type,
            host=LOCAL_HOST,
            origin=LOCAL_ORIGIN,
            content_length=len(body),
            now=now,
        )

    def test_host_and_origin_are_exactly_allowlisted(self) -> None:
        self.service.require_host("127.0.0.1:18765")
        self.service.require_host("127.0.0.1:018765")
        self.service.require_origin(LOCAL_ORIGIN)

        for bad_host in (None, "127.0.0.1", "127.0.0.1:18766", "evil.test"):
            with self.subTest(host=bad_host):
                with self.assertRaises(HttpAuthError) as caught:
                    self.service.require_host(bad_host)
                self.assertEqual(caught.exception.status_code, 403)
                self.assertEqual(caught.exception.body, {"error": "forbidden"})

        for bad_origin in (
            None,
            "null",
            "http://127.0.0.1:18765/",
            "http://127.0.0.1:18765.evil.test",
            "http://127.0.0.1:18765?x=1",
        ):
            with self.subTest(origin=bad_origin):
                with self.assertRaises(HttpAuthError) as caught:
                    self.service.require_origin(bad_origin)
                self.assertEqual(caught.exception.status_code, 403)

    def test_forwarded_headers_do_not_change_host_or_cookie_policy(self) -> None:
        self.service.validate_request_headers(
            {
                "Host": LOCAL_HOST,
                "Origin": LOCAL_ORIGIN,
                "Forwarded": "host=attacker.test;proto=https",
                "X-Forwarded-Host": "attacker.test",
                "X-Forwarded-Proto": "https",
            },
            require_origin=True,
        )
        with self.assertRaises(HttpAuthError):
            self.service.validate_request_headers(
                {
                    "Host": "attacker.test",
                    "Origin": LOCAL_ORIGIN,
                    "X-Forwarded-Host": LOCAL_HOST,
                },
                require_origin=True,
            )

        login = self.perform_login()
        self.assertNotIn("Secure", login.set_cookie)

    def test_duplicate_security_headers_fail_closed(self) -> None:
        with self.assertRaises(HttpAuthError):
            self.service.validate_request_headers(
                {"Host": LOCAL_HOST, "host": "attacker.test"}
            )
        with self.assertRaises(HttpAuthError):
            self.service.validate_request_headers(
                {"Host": LOCAL_HOST}, require_origin=True
            )

    def test_login_session_csrf_cross_session_logout_and_replay(self) -> None:
        first = self.perform_login()
        second = self.perform_login()
        self.assertNotEqual(first.session_token, second.session_token)
        self.assertIn("HttpOnly", first.set_cookie)
        self.assertIn("SameSite=Strict", first.set_cookie)
        self.assertIn("Max-Age=43200", first.set_cookie)

        current = self.service.get_session(
            self.connection, first.session_token, now=1_800_000_001
        )
        self.assertEqual(current.csrf_token, first.csrf_token)
        self.service.authorize_write(
            self.connection,
            first.session_token,
            current.csrf_token,
            LOCAL_ORIGIN,
            now=1_800_000_001,
        )

        with self.assertRaises(HttpAuthError) as caught:
            self.service.authorize_write(
                self.connection,
                second.session_token,
                first.csrf_token,
                LOCAL_ORIGIN,
                now=1_800_000_001,
            )
        self.assertEqual(caught.exception.status_code, 403)

        self.assertTrue(
            self.service.logout(
                self.connection,
                first.session_token,
                first.csrf_token,
                LOCAL_ORIGIN,
                now=1_800_000_001,
            )
        )
        self.assertIsNone(
            validate_session(
                self.connection, first.session_token, now=1_800_000_001
            )
        )
        with self.assertRaises(HttpAuthError) as caught:
            self.service.get_session(
                self.connection, first.session_token, now=1_800_000_001
            )
        self.assertEqual(caught.exception.status_code, 401)

    def test_wrong_password_uses_one_generic_credential_error(self) -> None:
        with self.assertRaises(HttpAuthError) as caught:
            self.perform_login("incorrect-password-value")
        self.assertEqual(caught.exception.status_code, 401)
        self.assertEqual(
            caught.exception.body,
            {"error": "invalid_credentials"},
        )
        self.assertEqual(str(caught.exception), "invalid_credentials")

    def test_absent_administrator_uses_same_credential_error(self) -> None:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        try:
            initialize_schema(connection)
            with self.assertRaises(HttpAuthError) as caught:
                self.service.login(
                    connection,
                    json.dumps({"password": PASSWORD}).encode("utf-8"),
                    JSON_TYPE,
                    host=LOCAL_HOST,
                    origin=LOCAL_ORIGIN,
                    now=1_800_000_000,
                )
            self.assertEqual(caught.exception.status_code, 401)
            self.assertEqual(
                caught.exception.body,
                {"error": "invalid_credentials"},
            )
        finally:
            connection.close()

    def test_local_and_tls_cookie_attributes(self) -> None:
        result = self.perform_login()
        tls_config = HttpAuthConfig(
            "tls", "https://core.example.test", "core.example.test"
        )
        tls_cookie = session_cookie(result.session_token, tls_config)
        self.assertIn("Secure", tls_cookie)
        self.assertNotIn("Secure", result.set_cookie)
        self.assertIn("HttpOnly", expired_session_cookie(tls_config))
        self.assertIn("Max-Age=0", expired_session_cookie(tls_config))

    def test_login_rate_limit_counts_malformed_requests_and_recovers(self) -> None:
        for _ in range(30):
            with self.assertRaises(HttpAuthError) as caught:
                self.perform_login(body=b"{")
            self.assertEqual(caught.exception.status_code, 400)

        with self.assertRaises(HttpAuthError) as caught:
            self.perform_login(body=b"{")
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.headers, {"Retry-After": "60"})

        self.monotonic[0] = 159.25
        with self.assertRaises(HttpAuthError) as caught:
            self.perform_login(body=b"{")
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.headers, {"Retry-After": "1"})

        self.monotonic[0] = 160.0
        with self.assertRaises(HttpAuthError) as caught:
            self.perform_login(body=b"{")
        self.assertEqual(caught.exception.status_code, 400)

    def test_rate_limiter_is_synchronized_and_global_to_the_service(self) -> None:
        limiter = FixedWindowLoginLimiter(clock=lambda: 5.0)
        with ThreadPoolExecutor(max_workers=12) as executor:
            decisions = list(executor.map(lambda _index: limiter.check(), range(100)))
        self.assertEqual(sum(decision.allowed for decision in decisions), 30)
        self.assertTrue(
            all(decision.retry_after == 60 for decision in decisions if not decision.allowed)
        )

    def test_oversized_non_json_and_malformed_input_use_safe_errors(self) -> None:
        with self.assertRaises(HttpAuthError) as caught:
            parse_json_body(b"x" * (JSON_BODY_LIMIT + 1), JSON_TYPE)
        self.assertEqual(caught.exception.status_code, 413)
        self.assertEqual(caught.exception.body, {"error": "request_too_large"})

        with self.assertRaises(HttpAuthError) as caught:
            parse_json_body(b"{}", "text/plain")
        self.assertEqual(caught.exception.status_code, 415)

        secret = b"secret-that-must-not-be-echoed"
        with self.assertRaises(HttpAuthError) as caught:
            parse_json_body(b'{"password":"' + secret + b'"', JSON_TYPE)
        self.assertEqual(caught.exception.status_code, 400)
        self.assertNotIn(secret.decode(), str(caught.exception))
        self.assertEqual(caught.exception.body, {"error": "invalid_json"})

        for malformed in (
            b"\xff",
            b'{"password":"a","password":"b"}',
            b'{"password":NaN}',
        ):
            with self.subTest(body=malformed):
                with self.assertRaises(HttpAuthError) as invalid:
                    parse_json_body(malformed, JSON_TYPE)
                self.assertEqual(invalid.exception.status_code, 400)

        with self.assertRaises(HttpAuthError) as caught:
            parse_json_body(b"{}", JSON_TYPE, content_length=3)
        self.assertEqual(caught.exception.status_code, 400)

    def test_login_requires_one_password_field_and_origin(self) -> None:
        for body in (
            b"[]",
            b"null",
            b'{"password":3}',
            b'{"password":"x","username":"admin"}',
        ):
            with self.subTest(body=body):
                with self.assertRaises(HttpAuthError) as caught:
                    self.perform_login(body=body)
                self.assertEqual(caught.exception.status_code, 400)

        with self.assertRaises(HttpAuthError) as caught:
            self.service.login(
                self.connection,
                json.dumps({"password": PASSWORD}).encode("utf-8"),
                JSON_TYPE,
                host=LOCAL_HOST,
                origin="http://attacker.test",
                now=1_800_000_000,
            )
        self.assertEqual(caught.exception.status_code, 403)

    def test_private_json_security_headers(self) -> None:
        headers = private_response_headers()
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")


if __name__ == "__main__":
    unittest.main()

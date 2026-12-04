"""Standard-library, socket-free checks for the web-serving routes."""

from __future__ import annotations

import io
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from .http_auth import HttpAuthError
from .http_server import _CoreRequestHandler


def _handler(path: str, method: str, server: SimpleNamespace) -> _CoreRequestHandler:
    """Build a request handler without constructing a server or opening a socket."""

    handler = _CoreRequestHandler.__new__(_CoreRequestHandler)
    handler.server = server
    handler.path = path
    handler.command = method
    handler.close_connection = False
    handler.headers = Message()
    handler.rfile = io.BytesIO()
    handler.wfile = io.BytesIO()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    return handler


class StaticWebRouteTests(unittest.TestCase):
    def test_root_and_asset_routes_serve_only_the_mapped_files(self) -> None:
        content = {
            "v2/index.html": b"<!doctype html><title>MiPod v2</title>",
            "index.html": b"<!doctype html><title>MiPod</title>",
            "app.css": b"body { color: black; }",
            "app.js": b"'use strict';",
        }
        expected_types = {
            "/": "text/html; charset=utf-8",
            "/legacy/": "text/html; charset=utf-8",
            "/assets/app.css": "text/css; charset=utf-8",
            "/assets/app.js": "text/javascript; charset=utf-8",
        }

        with tempfile.TemporaryDirectory() as directory:
            web_root = Path(directory)
            (web_root / "v2").mkdir()
            for filename, body in content.items():
                (web_root / filename).write_bytes(body)

            for route, content_type in expected_types.items():
                with self.subTest(route=route):
                    server = SimpleNamespace(
                        auth=SimpleNamespace(require_host=Mock()),
                        web_root=web_root,
                    )
                    handler = _handler(route, "GET", server)
                    handler._dispatch()

                    handler.send_response.assert_called_once_with(200)
                    headers = dict(
                        call.args for call in handler.send_header.call_args_list
                    )
                    self.assertEqual(headers["Content-Type"], content_type)
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(
                        headers["Content-Security-Policy"],
                        "default-src 'none'; style-src 'self'; script-src 'self'; "
                        "img-src 'self'; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                        "form-action 'self'",
                    )
                    filename = {"/": "v2/index.html", "/legacy/": "index.html"}.get(
                        route, route.rsplit("/", 1)[-1]
                    )
                    self.assertEqual(handler.wfile.getvalue(), content[filename])

    def test_head_returns_static_headers_without_a_body(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            web_root = Path(directory)
            (web_root / "v2").mkdir()
            (web_root / "v2" / "index.html").write_bytes(b"<title>MiPod</title>")
            server = SimpleNamespace(
                auth=SimpleNamespace(require_host=Mock()),
                web_root=web_root,
            )
            handler = _handler("/", "HEAD", server)

            handler._dispatch()

            handler.send_response.assert_called_once_with(200)
            headers = dict(call.args for call in handler.send_header.call_args_list)
            self.assertEqual(headers["Content-Length"], str(len(b"<title>MiPod</title>")))
            self.assertEqual(handler.wfile.getvalue(), b"")

    def test_unmapped_asset_path_is_not_served(self) -> None:
        server = SimpleNamespace(auth=SimpleNamespace(require_host=Mock()))
        handler = _handler("/assets/../secret", "GET", server)
        handler._send_json = Mock()

        handler._dispatch()

        handler._send_json.assert_called_once_with(404, {"error": "not_found"})


class DiagnosticAuthorizationTests(unittest.TestCase):
    def test_diagnostics_requires_an_authenticated_session(self) -> None:
        connection = Mock()
        auth = SimpleNamespace(
            require_host=Mock(),
            get_session=Mock(side_effect=HttpAuthError(401, "unauthorized")),
        )
        server = SimpleNamespace(auth=auth, open_database=Mock(return_value=connection))
        handler = _handler("/api/diagnostics", "GET", server)
        handler._send_json = Mock()

        handler._dispatch()

        auth.get_session.assert_called_once_with(connection, None)
        self.assertEqual(handler._send_json.call_args.args[0], 401)
        connection.close.assert_called_once_with()

    def test_diagnostics_returns_only_fixed_local_state_after_authentication(self) -> None:
        connection = Mock()
        auth = SimpleNamespace(
            require_host=Mock(),
            get_session=Mock(return_value=SimpleNamespace()),
        )
        server = SimpleNamespace(auth=auth, open_database=Mock(return_value=connection))
        handler = _handler("/api/diagnostics", "GET", server)
        handler._send_json = Mock()

        handler._dispatch()

        self.assertEqual(
            handler._send_json.call_args.args,
            (
                200,
                {"status": "unconfigured", "observed_from": None, "observed_at": None},
            ),
        )
        connection.close.assert_called_once_with()

    def test_diagnostics_wrong_method_is_authorized_before_method_error(self) -> None:
        connection = Mock()
        auth = SimpleNamespace(
            require_host=Mock(),
            get_session=Mock(return_value=SimpleNamespace()),
        )
        server = SimpleNamespace(auth=auth, open_database=Mock(return_value=connection))
        handler = _handler("/api/diagnostics", "POST", server)
        handler._send_json = Mock()

        handler._dispatch()

        auth.get_session.assert_called_once_with(connection, None)
        self.assertEqual(handler._send_json.call_args.args[0], 405)
        self.assertEqual(handler._send_json.call_args.kwargs["headers"], {"Allow": "GET"})
        connection.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

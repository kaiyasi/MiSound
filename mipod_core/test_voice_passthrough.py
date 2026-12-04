"""The speaker's HA-owned voice endpoints are relayed, not handled by Core."""

import io
import json
import unittest
from email.message import Message
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from . import http_server
from .http_server import _CoreRequestHandler


def _post(path, body=b'{"text":"x"}', auth="Bearer tok"):
    h = _CoreRequestHandler.__new__(_CoreRequestHandler)
    h.server = SimpleNamespace(auth=SimpleNamespace(require_host=Mock(), anonymous_access=True))
    h.path, h.command, h.close_connection = path, "POST", False
    h.headers = Message()
    if auth:
        h.headers["Authorization"] = auth
    h.headers["Content-Length"] = str(len(body))
    h.rfile, h.wfile = io.BytesIO(body), io.BytesIO()
    h.send_response, h.send_header, h.end_headers = Mock(), Mock(), Mock()
    h._send_json = Mock()
    return h


class VoicePassthroughTests(unittest.TestCase):
    def test_control_is_relayed_with_callers_bearer(self):
        response = MagicMock(status=200)
        response.read.return_value = b'{"ok":true}'
        response.__enter__.return_value = response
        with patch.object(http_server, "urlopen", return_value=response) as opened:
            h = _post("/api/mipod_voice/control")
            h._dispatch()
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "http://homeassistant:8123/api/mipod_voice/control")
        self.assertEqual(request.get_header("Authorization"), "Bearer tok")
        self.assertEqual(request.data, b'{"text":"x"}')
        h.send_response.assert_called_once_with(200)
        self.assertEqual(h.wfile.getvalue(), b'{"ok":true}')

    def test_conversation_goes_to_ha_without_local_store(self):
        response = MagicMock(status=200)
        response.read.return_value = b'{"ok":true}'
        response.__enter__.return_value = response
        with patch.object(http_server, "urlopen", return_value=response) as opened:
            h = _post("/api/mipod_voice/conversation")
            h.server.local_conversations = None
            h._dispatch()
        self.assertEqual(opened.call_args.args[0].full_url, "http://homeassistant:8123/api/mipod_voice/conversation")
        h.send_response.assert_called_once_with(200)

    def test_missing_bearer_or_other_paths_are_not_relayed(self):
        with patch.object(http_server, "urlopen") as opened:
            h = _post("/api/mipod_voice/control", auth=None)
            h._dispatch()
            self.assertEqual(h._send_json.call_args.args[0], 401)
            opened.assert_not_called()
        self.assertNotIn("/api/mipod_voice/schedules", http_server._VOICE_HA_PASSTHROUGH)


if __name__ == "__main__":
    unittest.main()

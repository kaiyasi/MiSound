"""Playlist play passthrough on /api/player."""

import io
import json
import unittest
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock, patch

from . import http_server
from .http_server import _CoreRequestHandler

URI = "spotify:playlist:" + "A" * 22


def _post(body: dict):
    raw = json.dumps(body).encode()
    handler = _CoreRequestHandler.__new__(_CoreRequestHandler)
    auth = SimpleNamespace(require_host=Mock(), authorize_write=Mock(), anonymous_access=True)
    handler.server = SimpleNamespace(auth=auth, open_database=Mock(return_value=Mock()))
    handler.path, handler.command, handler.close_connection = "/api/player", "POST", False
    handler.headers = Message()
    handler.headers["Content-Type"] = "application/json"
    handler.headers["Content-Length"] = str(len(raw))
    handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
    handler._send_json = Mock()
    return handler


class PlayerPlayTests(unittest.TestCase):
    def test_playlist_play_is_forwarded_whole(self) -> None:
        with patch.object(http_server, "request_player", return_value=(200, {"accepted": True})) as player:
            handler = _post({"action": "play", "song_id": URI})
            handler._dispatch()
        player.assert_called_once_with({"action": "play", "song_id": URI})
        self.assertEqual(handler._send_json.call_args.args[0], 200)

    def test_non_playlist_or_extra_fields_rejected(self) -> None:
        for body in ({"action": "play", "song_id": "spotify:track:" + "A" * 22},
                     {"action": "play", "song_id": URI + "x"},
                     {"action": "play"},
                     {"action": "pause", "song_id": URI},
                     {"action": "play", "song_id": URI, "x": 1}):
            with self.subTest(body=body), patch.object(http_server, "request_player") as player:
                handler = _post(body)
                handler._dispatch()
                player.assert_not_called()
                self.assertEqual(handler._send_json.call_args.args[0], 400)

    def test_spotify_volume_is_forwarded_and_bounded(self) -> None:
        with patch.object(http_server, "request_player", return_value=(200, {"accepted": True})) as player:
            handler = _post({"action": "volume", "volume": 40})
            handler._dispatch()
        player.assert_called_once_with({"action": "volume", "volume": 40})
        with patch.object(http_server, "request_player", return_value=(200, {"accepted": True})) as player:
            handler = _post({"action": "level", "volume": 65})
            handler._dispatch()
        player.assert_called_once_with({"action": "level", "volume": 65})
        for body in ({"action": "volume", "volume": 101}, {"action": "volume", "volume": -1},
                     {"action": "volume", "volume": 4.5}, {"action": "volume", "volume": True},
                     {"action": "volume"}):
            with self.subTest(body=body), patch.object(http_server, "request_player") as player:
                handler = _post(body)
                handler._dispatch()
                player.assert_not_called()
                self.assertEqual(handler._send_json.call_args.args[0], 400)

    def test_play_uses_longer_agent_timeout(self) -> None:
        from . import stereo
        with patch.object(stereo, "request_service", return_value=(200, {})) as service:
            stereo.request_player({"action": "play", "song_id": URI})
            stereo.request_player("pause")
            stereo.request_player()
        self.assertEqual(service.call_args_list[0].kwargs["timeout"], 70)
        self.assertEqual(service.call_args_list[1].kwargs["timeout"], 30)
        self.assertEqual(service.call_args_list[2].kwargs["timeout"], 12)


if __name__ == "__main__":
    unittest.main()

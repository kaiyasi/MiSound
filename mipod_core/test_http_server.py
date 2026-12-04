"""Real-socket integration tests for the Core HTTP API."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from .http_auth import FixedWindowLoginLimiter
from .http_server import CoreHTTPServer, create_server
from .login import initialize_administrator


PASSWORD = "correct-horse-battery-staple"
ORIGIN = "http://localhost"
ALLOWED_HOST = "localhost"
TLS_ORIGIN = "https://core.example.test"
TLS_HOST = "core.example.test"
_UNSET = object()


class CoreHTTPServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "core.sqlite3"
        self.server: CoreHTTPServer | None = None
        self.server_thread: threading.Thread | None = None
        self._start_server()

        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            initialize_administrator(connection, PASSWORD)
        finally:
            connection.close()

    def tearDown(self) -> None:
        self._stop_server()
        self.temporary_directory.cleanup()

    def _start_server(
        self,
        *,
        limiter: FixedWindowLoginLimiter | None = None,
        mode: str = "local",
        allowed_host: str = ALLOWED_HOST,
        allowed_origin: str = ORIGIN,
    ) -> None:
        active_limiter = limiter if limiter is not None else FixedWindowLoginLimiter()
        self.server = create_server(
            database=self.database,
            bind_host="127.0.0.1",
            port=0,
            allowed_host=allowed_host,
            allowed_origin=allowed_origin,
            mode=mode,
            login_limiter=active_limiter,
        )
        self.server_thread = threading.Thread(
            target=self.server.serve_forever,
            name="mipod-core-test-server",
            daemon=True,
        )
        self.server_thread.start()

    def _stop_server(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.server_thread is not None:
            self.server_thread.join(timeout=5)
            self.server_thread = None

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | str | object = _UNSET,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        assert self.server is not None
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        request_headers = {"Host": ALLOWED_HOST}
        request_headers.update(headers or {})
        if body is _UNSET:
            request_body = None
        elif isinstance(body, str):
            request_body = body.encode("utf-8")
        else:
            request_body = body
        try:
            connection.request(method, path, body=request_body, headers=request_headers)
            response = connection.getresponse()
            payload = response.read()
            return response.status, response.headers, payload
        finally:
            connection.close()

    def _login(
        self,
        *,
        password: str = PASSWORD,
        origin: str = ORIGIN,
        headers: dict[str, str] | None = None,
    ) -> tuple[http.client.HTTPMessage, dict[str, Any]]:
        request_headers = {"Content-Type": "application/json", "Origin": origin}
        request_headers.update(headers or {})
        status, response_headers, body = self._request(
            "POST",
            "/api/login",
            body=json.dumps({"password": password}),
            headers=request_headers,
        )
        self.assertEqual(status, 200, body)
        return response_headers, json.loads(body)

    def _mutation_headers(self, *, csrf: str, cookie: str, origin: str = ORIGIN) -> dict[str, str]:
        return {
            "Cookie": cookie,
            "Origin": origin,
            "X-CSRF-Token": csrf,
        }

    def test_ledger_download_requires_session_and_preserves_bytes(self):
        from unittest.mock import patch
        with patch('mipod_core.http_server.ledger_download', return_value=(200,b'SQLite format 3\0test')) as service:
            self.assertEqual(self._request('GET','/api/ledger/backup')[0],401)
            service.assert_not_called()
            headers, _ = self._login()
            cookie=headers['Set-Cookie'].split(';',1)[0]
            code, headers, body=self._request('GET','/api/ledger/backup',headers={'Cookie':cookie})
            self.assertEqual(code,200)
            self.assertEqual(body,b'SQLite format 3\0test')
            self.assertEqual(headers['Cache-Control'],'no-store')
            self.assertEqual(headers['Content-Type'],'application/vnd.sqlite3')
            service.assert_called_once_with('backup')

    def test_local_ledger_voice_and_web_use_same_owner(self):
        from .local_ledger import LocalLedger
        from unittest.mock import patch
        self.server.local_ledger = LocalLedger(Path(self.temporary_directory.name) / 'ledger.sqlite3', create=True)
        self.server.ledger_voice_token = 'x' * 40
        voice = '/api/mipod_voice/ledger/voice'
        draft = {'action': 'draft', 'request_id': 'voice-1', 'entry': {
            'kind': 'expense', 'amount_cents': 10000, 'entry_date': '2020-01-01',
            'note': '午餐', 'category': '餐飲'}}
        body = json.dumps(draft)
        auth = {'Authorization': 'Bearer ' + 'x' * 40, 'Content-Type': 'application/json'}
        self.assertEqual(self._request('POST', voice, body=body)[0], 401)
        self.assertEqual(self._request('POST', voice, body=body, headers={**auth, 'Authorization':'Bearer wrong'})[0], 401)
        self.assertEqual(self._request('POST', voice + '?extra=1', body=body, headers=auth)[0], 400)
        self.assertEqual(self._request('GET', '/api/ledger')[0], 401)
        with patch('mipod_core.http_server.ledger') as ha:
            code, _, raw = self._request('POST', voice, body=body, headers=auth)
            self.assertEqual(code, 200)
            confirm = {'action':'confirm', 'draft_id':json.loads(raw)['draft_id'], 'utterance':'確認記帳'}
            self.assertEqual(self._request('POST', voice, body=json.dumps(confirm), headers=auth)[0], 200)
            headers, session = self._login()
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            code, _, raw = self._request('GET', '/api/ledger?start=2020-01-01&end=2020-01-01', headers={'Cookie':cookie})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)['total_count'], 1)
            self.assertEqual(self._request('POST', '/api/ledger', body='{}', headers={'Cookie':cookie})[0], 403)
            write = {**self._mutation_headers(csrf=session['csrf_token'], cookie=cookie), 'Content-Type':'application/json'}
            budget = json.dumps({'action':'set_budget','month':'2020-01','amount_cents':50000})
            self.assertEqual(self._request('POST', '/api/ledger', body=budget, headers=write)[0], 200)
            self.assertTrue(self._request('GET', '/api/ledger/backup', headers={'Cookie':cookie})[2].startswith(b'SQLite format 3\0'))
            ha.assert_not_called()

    def test_local_conversation_voice_and_web_use_same_owner(self):
        from .local_conversations import LocalConversations
        from unittest.mock import patch
        self.server.local_conversations = LocalConversations(Path(self.temporary_directory.name) / 'history.sqlite3', create=True)
        self.server.conversation_voice_token = 'y' * 40
        voice = '/api/mipod_voice/conversation'
        event = json.dumps({'id':'turn-1', 'status':'complete', 'heard':'你好', 'reply':'嗨'})
        auth = {'Authorization':'Bearer ' + 'y' * 40, 'Content-Type':'application/json'}
        self.assertEqual(self._request('POST', voice, body=event)[0], 401)
        self.assertEqual(self._request('POST', voice, body=event, headers={**auth, 'Authorization':'Bearer wrong'})[0], 401)
        self.assertEqual(self._request('POST', voice + '?extra=1', body=event, headers=auth)[0], 400)
        large = json.dumps({'id':'long', 'status':'complete', 'heard':'😀' * 1000, 'reply':'😀' * 3000, 'error':'😀' * 200}, ensure_ascii=False).encode('utf-8')
        self.assertGreater(len(large), 16384)
        self.assertEqual(self._request('POST', voice, body=large, headers=auth)[0], 200)
        self.assertEqual(self._request('POST', voice, body=b' ' * 32769, headers=auth)[0], 413)
        self.assertEqual(self._request('GET', '/api/conversations')[0], 401)
        with patch('mipod_core.http_server.conversations') as ha:
            self.assertEqual(self._request('POST', voice, body=event, headers=auth)[0], 200)
            headers, session = self._login()
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            code, _, raw = self._request('GET', '/api/conversations', headers={'Cookie':cookie})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)['entries'][-1]['heard'], '你好')
            self.assertEqual(self._request('DELETE', '/api/conversations', body='{"id":"turn-1"}', headers={'Cookie':cookie})[0], 403)
            write = {**self._mutation_headers(csrf=session['csrf_token'], cookie=cookie), 'Content-Type':'application/json'}
            self.assertEqual(self._request('DELETE', '/api/conversations', body='{"id":"turn-1"}', headers=write)[0], 200)
            self.assertEqual([entry['id'] for entry in json.loads(self._request('GET', '/api/conversations', headers={'Cookie':cookie})[2])['entries']], ['long'])
            ha.assert_not_called()

    def test_music_queue_auth_validation_and_conflict_forwarding(self):
        from unittest.mock import patch
        endpoint = '/api/music-queue'
        expected = {'source':'spotify_connect', 'scope':'loaded_window', 'observed_at_ms':1,
                    'context_uri':'', 'current':None, 'next':[], 'previous':[]}
        command = {'action':'queue_edit', 'expected':expected, 'order':[]}
        with patch('mipod_core.http_server.request_service', return_value=(409, {'error':'queue_changed'})) as service:
            self.assertEqual(self._request('GET', endpoint)[0], 401)
            headers, session = self._login()
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            read = {'Cookie':cookie}
            write = self._mutation_headers(csrf=session['csrf_token'], cookie=cookie)
            self.assertEqual(self._request('POST', endpoint, body=json.dumps(command), headers=read)[0], 403)
            self.assertEqual(self._request('GET', endpoint+'?x=1', headers=read)[0], 400)
            self.assertEqual(self._request('POST', endpoint, body='{}', headers=write)[0], 400)
            invalid = {**command, 'order':[0]}
            self.assertEqual(self._request('POST', endpoint, body=json.dumps(invalid), headers=write)[0], 400)
            service.assert_not_called()
            self.assertEqual(self._request('POST', endpoint, body=json.dumps(command), headers=write)[0], 409)
            service.assert_called_once_with('music-queue', command)
            service.reset_mock()
            self.assertEqual(self._request('GET', endpoint, headers=read)[0], 409)
            service.assert_called_once_with('music-queue')

    def test_native_stereo_requires_auth_and_valid_csrf_for_write(self):
        from unittest.mock import patch
        with patch('mipod_core.http_server.request_service', return_value=(200, {'state': 'unknown'})) as service:
            self.assertEqual(self._request('GET', '/api/native-stereo')[0], 401)
            service.assert_not_called()
            headers, login = self._login()
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            read = {'Cookie': cookie}
            self.assertEqual(self._request('GET', '/api/native-stereo?x=1', headers=read)[0], 400)
            self.assertEqual(self._request('POST', '/api/native-stereo', body='{}', headers=self._mutation_headers(csrf=login['csrf_token'], cookie=cookie))[0], 400)
            self.assertEqual(self._request('POST', '/api/native-stereo', body='{"action":"disconnect"}', headers=read)[0], 403)
            service.assert_not_called()
            self.assertEqual(self._request('GET', '/api/native-stereo', headers=read)[0], 200)
            service.assert_called_once_with('native-stereo')
            service.reset_mock()
            self.assertEqual(self._request('POST', '/api/native-stereo', body='{"action":"disconnect"}', headers=self._mutation_headers(csrf=login['csrf_token'], cookie=cookie))[0], 200)
            service.assert_called_once_with('native-stereo', {'action': 'disconnect'})

    def test_integration_flow_requires_auth_csrf_and_valid_request(self):
        from unittest.mock import patch
        endpoint = '/api/integration-flow'
        data = json.dumps({'action':'start', 'kind':'add', 'target':'hue'})
        self.assertEqual(self._request('POST', endpoint, body=data, headers={'Origin':ORIGIN})[0], 401)
        headers, login = self._login()
        cookie = headers['Set-Cookie'].split(';', 1)[0]
        read = {'Cookie':cookie, 'Origin':ORIGIN}
        self.assertEqual(self._request('POST', endpoint, body=data, headers=read)[0], 403)
        write = {**self._mutation_headers(csrf=login['csrf_token'],cookie=cookie), 'Content-Type':'application/json'}
        with patch.object(self.server.integration_flows, 'start', return_value=(200, {'ok':True,'type':'form'})) as start:
            self.assertEqual(self._request('POST',endpoint,body='{}',headers=write)[0],400)
            self.assertEqual(self._request('GET',endpoint,headers=read)[0],405)
            self.assertEqual(self._request('POST',endpoint+'?x=1',body=data,headers=write)[0],400)
            start.assert_not_called()
            self.assertEqual(self._request('POST',endpoint,body=data,headers=write)[0],200)
            start.assert_called_once()

    def test_integration_progress_refresh_requires_csrf_and_exact_payload(self):
        from unittest.mock import patch
        endpoint = '/api/integration-flow'
        data = json.dumps({'action':'refresh', 'handle':'owned-handle'})
        headers, login = self._login()
        cookie = headers['Set-Cookie'].split(';', 1)[0]
        write = {**self._mutation_headers(csrf=login['csrf_token'],cookie=cookie), 'Content-Type':'application/json'}
        with patch.object(self.server.integration_flows, 'refresh', return_value=(200, {'ok':True,'type':'progress'})) as refresh:
            self.assertEqual(self._request('POST',endpoint,body=data,headers={'Cookie':cookie,'Origin':ORIGIN})[0],403)
            self.assertEqual(self._request('POST',endpoint,body=json.dumps({'action':'refresh','handle':'owned-handle','values':{}}),headers=write)[0],400)
            refresh.assert_not_called()
            self.assertEqual(self._request('POST',endpoint,body=data,headers=write)[0],200)
            refresh.assert_called_once()
            self.assertEqual(refresh.call_args.args[1], 'owned-handle')

    def test_integration_handlers_requires_session_and_is_read_only(self):
        from unittest.mock import patch
        with patch('mipod_core.http_server.integration_handlers', return_value=(200, {'ok': True, 'handlers': ['hue']})) as service:
            self.assertEqual(self._request('GET', '/api/integration-handlers')[0], 401)
            service.assert_not_called()
            headers, _ = self._login()
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            read = {'Cookie': cookie}
            self.assertEqual(self._request('GET', '/api/integration-handlers?x=1', headers=read)[0], 400)
            self.assertEqual(self._request('POST', '/api/integration-handlers', headers=read)[0], 405)
            service.assert_not_called()
            code, _, body = self._request('GET', '/api/integration-handlers', headers=read)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['handlers'], ['hue'])
            service.assert_called_once_with()

    def test_management_session_csrf_and_validation(self):
        from unittest.mock import patch
        with patch('mipod_core.http_server.management', return_value=(200, {'ok':True})) as service:
            for name, valid in [('entities',{'entity_id':'light.test','on':True}),('integrations',{'entry_id':'abc','action':'reload'})]:
                endpoint='/api/'+name
                self.assertEqual(self._request('GET',endpoint)[0],401)
                headers, login=self._login()
                cookie=headers['Set-Cookie'].split(';',1)[0]
                read={'Cookie':cookie}
                self.assertEqual(self._request('GET',endpoint,headers=read)[0],200)
                service.reset_mock()
                self.assertEqual(self._request('POST',endpoint,body=json.dumps(valid),headers={**read,'Origin':ORIGIN})[0],403)
                write={**self._mutation_headers(csrf=login['csrf_token'],cookie=cookie),'Content-Type':'application/json'}
                for bad in ({},[],{'action':'delete'}, {**valid,'extra':True}):
                    self.assertEqual(self._request('POST',endpoint,body=json.dumps(bad),headers=write)[0],400)
                self.assertEqual(self._request('GET',endpoint+'?url=bad',headers=read)[0],400)
                self.assertEqual(self._request('DELETE',endpoint,headers=write)[0],405)
                service.assert_not_called()
                self.assertEqual(self._request('POST',endpoint,body=json.dumps(valid),headers=write)[0],200)
                service.assert_called_once_with(name,valid)
                service.reset_mock()
                if name == 'entities':
                    trigger={'entity_id':'automation.test','action':'trigger'}
                    self.assertEqual(self._request('POST',endpoint,body=json.dumps(trigger),headers=write)[0],200)
                    service.assert_called_once_with(name,trigger)

    def test_records_auth_csrf_validation_and_query(self):
        from unittest.mock import patch
        for endpoint, target, method, valid in (
            ('/api/conversations', 'conversations', 'DELETE', {'id':'turn-1'}),
            ('/api/ledger', 'ledger', 'POST', {'action':'set_budget','month':'2026-10','amount_cents':12000}),
        ):
            with self.subTest(endpoint=endpoint), patch('mipod_core.http_server.'+target, return_value=(200, {'ok':True})) as service:
                self.assertEqual(self._request('GET',endpoint)[0],401)
                service.assert_not_called()
                headers, login = self._login()
                cookie=headers['Set-Cookie'].split(';',1)[0]
                read={'Cookie':cookie}
                self.assertEqual(self._request('GET',endpoint,headers=read)[0],200)
                service.reset_mock()
                self.assertEqual(self._request(method,endpoint,body=json.dumps(valid),headers={**read,'Origin':ORIGIN})[0],403)
                write={**self._mutation_headers(csrf=login['csrf_token'],cookie=cookie),'Content-Type':'application/json'}
                for bad in ({'action':[]},[],{'id':'bad/url'}):
                    self.assertEqual(self._request(method,endpoint,body=json.dumps(bad),headers=write)[0],400)
                service.assert_not_called()
                self.assertEqual(self._request(method,endpoint,body=json.dumps(valid),headers=write)[0],200)
                service.assert_called_once_with(valid)
                service.reset_mock()
                if target=='ledger':
                    self.assertEqual(self._request('GET',endpoint+'?q=a%26b&limit=50',headers=read)[0],200)
                    service.assert_called_once_with(query='q=a%26b&limit=50')
                    self.assertEqual(self._request('GET',endpoint+'?limit=201',headers=read)[0],400)
                else:
                    self.assertEqual(self._request('POST',endpoint,body='{}',headers=write)[0],405)

    def test_music_requires_session_csrf_and_valid_payload(self):
        from unittest.mock import patch
        with patch('mipod_core.http_server.music', return_value=(200, {'ok':True,'tracks':[]})) as service:
            self.assertEqual(self._request('POST','/api/music',body='{}')[0],401)
            headers, login = self._login()
            cookie = headers['Set-Cookie'].split(';',1)[0]
            self.assertEqual(self._request('GET','/api/music',headers={'Cookie':cookie})[0],405)
            self.assertEqual(self._request('POST','/api/music',body='{}',headers={'Cookie':cookie,'Origin':ORIGIN})[0],403)
            write=self._mutation_headers(csrf=login['csrf_token'],cookie=cookie)
            write['Content-Type']='application/json'
            self.assertEqual(self._request('POST','/api/music',body='{"action":"play"}',headers=write)[0],400)
            service.assert_not_called()
            for valid in ({'action':'search','query':'歌曲'}, {'action':'queue','song_id':'spotify:track:2tqF9MPNdYdJU70U0ULO23'}):
                self.assertEqual(self._request('POST','/api/music',body=json.dumps(valid),headers=write)[0],200)
                service.assert_called_with(valid)

    def test_automation_session_csrf_and_commands(self):
        from unittest.mock import patch
        for endpoint, target, valid in (
            ('/api/speaker', 'speaker', {'volume':35}),
            ('/api/lights', 'lights', {'light':'dadeng', 'on':False}),
            ('/api/lights', 'lights', {'action':'calibrate', 'light':'dadeng', 'on':True}),
            ('/api/schedules', 'schedules', {'action':'delete', 'id':'12345678-1234-1234-1234-123456789012'}),
        ):
            with self.subTest(endpoint=endpoint), patch('mipod_core.http_server.'+target, return_value=(200, {'ok':True})) as service:
                self.assertEqual(self._request('GET', endpoint)[0], 401)
                service.assert_not_called()
                headers, login = self._login()
                cookie = headers['Set-Cookie'].split(';',1)[0]
                self.assertEqual(self._request('GET',endpoint,headers={'Cookie':cookie})[0],200)
                service.reset_mock()
                self.assertEqual(self._request('POST',endpoint,body=json.dumps(valid),headers={'Cookie':cookie,'Origin':ORIGIN})[0],403)
                write=self._mutation_headers(csrf=login['csrf_token'],cookie=cookie)
                write['Content-Type']='application/json'
                self.assertEqual(self._request('POST',endpoint,body='{"action":"shell"}',headers=write)[0],400)
                service.assert_not_called()
                self.assertEqual(self._request('POST',endpoint,body=json.dumps(valid),headers=write)[0],200)
                service.assert_called_once_with(valid)

    def test_alarm_session_csrf_and_validated_commands(self):
        from unittest.mock import patch
        with patch("mipod_core.http_server.request_service", return_value=(200, {"ok": True, "schedules": []})) as service:
            self.assertEqual(self._request("GET", "/api/alarms")[0], 401)
            service.assert_not_called()
            headers, login = self._login()
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            self.assertEqual(self._request("GET", "/api/alarms", headers={"Cookie": cookie})[0], 200)
            self.assertEqual(self._request("GET", "/api/alarm-playlists", headers={"Cookie": cookie})[0], 200)
            service.reset_mock()
            self.assertEqual(self._request("POST", "/api/alarms", body='{"action":"ack"}', headers={"Cookie": cookie, "Origin": ORIGIN})[0], 403)
            write = self._mutation_headers(csrf=login["csrf_token"], cookie=cookie)
            write["Content-Type"] = "application/json"
            for payload in ({"action": "shell"}, {"action": "delete", "id": "$(touch x)"}, {"action": "snooze", "seconds": True}, {"action": "ack", "id": "other"}):
                self.assertEqual(self._request("POST", "/api/alarms", body=json.dumps(payload), headers=write)[0], 400)
            service.assert_not_called()
            self.assertEqual(self._request("POST", "/api/alarms", body='{"action":"ack"}', headers=write)[0], 200)
            service.assert_called_once_with("alarms", {"action": "ack"})

    def test_player_requires_session_csrf_and_allowlisted_action(self):
        from unittest.mock import patch
        with patch("mipod_core.http_server.request_player", return_value=(200, {"playing": False})) as service:
            self.assertEqual(self._request("GET", "/api/player")[0], 401)
            service.assert_not_called()
            headers, login = self._login()
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            self.assertEqual(self._request("GET", "/api/player", headers={"Cookie": cookie})[0], 200)
            service.reset_mock()
            self.assertEqual(self._request("POST", "/api/player", body='{"action":"pause"}', headers={"Cookie": cookie, "Origin": ORIGIN, "Content-Type": "application/json"})[0], 403)
            service.assert_not_called()
            write = self._mutation_headers(csrf=login["csrf_token"], cookie=cookie)
            write["Content-Type"] = "application/json"
            for body in ('{"action":"shell"}', '{"action":[]}', '[]'):
                self.assertEqual(self._request("POST", "/api/player", body=body, headers=write)[0], 400)
            service.assert_not_called()
            self.assertEqual(self._request("POST", "/api/player", body='{"action":"pause"}', headers=write)[0], 200)
            service.assert_called_once_with("pause")

    def test_health_authentication_logout_and_replay(self) -> None:
        status, headers, body = self._request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})
        self.assertEqual(headers.get("Cache-Control"), "no-store")

        status, _headers, body = self._request("GET", "/api/devices")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body), {"error": "unauthorized"})

        response_headers, login_payload = self._login()
        cookie_header = response_headers.get("Set-Cookie")
        self.assertIsNotNone(cookie_header)
        assert cookie_header is not None
        cookie = cookie_header.split(";", 1)[0]
        self.assertIn("HttpOnly", cookie_header)
        self.assertIn("SameSite=Strict", cookie_header)
        self.assertNotIn("Secure", cookie_header)

        status, _headers, body = self._request(
            "GET", "/api/session", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        session_payload = json.loads(body)
        self.assertEqual(session_payload["csrf_token"], login_payload["csrf_token"])

        mutation_headers = self._mutation_headers(
            csrf=login_payload["csrf_token"], cookie=cookie
        )
        status, logout_headers, body = self._request(
            "POST", "/api/logout", headers=mutation_headers
        )
        self.assertEqual(status, 204, body)
        self.assertIsNone(logout_headers.get("Content-Length"))
        self.assertIn("Max-Age=0", logout_headers.get("Set-Cookie", ""))

        status, _headers, body = self._request(
            "GET", "/api/session", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 401)
        status, _headers, body = self._request(
            "POST", "/api/logout", headers=mutation_headers
        )
        self.assertEqual(status, 401)

    def test_origin_host_csrf_and_forwarded_headers(self) -> None:
        status, _headers, body = self._request(
            "POST",
            "/api/login",
            body=json.dumps({"password": PASSWORD}),
            headers={"Origin": "https://attacker.invalid", "Content-Type": "application/json"},
        )
        self.assertEqual(status, 403, body)

        status, _headers, _body = self._request(
            "GET", "/healthz", headers={"Host": "attacker.invalid"}
        )
        self.assertEqual(status, 403)
        status, _headers, _body = self._request(
            "GET",
            "/healthz",
            headers={"X-Forwarded-Host": "attacker.invalid", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(status, 200)

        response_headers, payload = self._login(
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "attacker.invalid"}
        )
        cookie_header = response_headers.get("Set-Cookie", "")
        self.assertNotIn("Secure", cookie_header)
        cookie = cookie_header.split(";", 1)[0]
        headers = self._mutation_headers(csrf=payload["csrf_token"], cookie=cookie)
        device_body = json.dumps({"name": "Kitchen", "type": "speaker"})

        second_response_headers, _second_payload = self._login()
        second_cookie = second_response_headers.get("Set-Cookie", "").split(";", 1)[0]
        status, _headers, _body = self._request(
            "POST",
            "/api/devices",
            body=device_body,
            headers={
                **self._mutation_headers(
                    csrf=payload["csrf_token"], cookie=second_cookie
                ),
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 403)

        missing_csrf = dict(headers)
        missing_csrf.pop("X-CSRF-Token")
        status, _headers, _body = self._request(
            "POST",
            "/api/devices",
            body=device_body,
            headers={**missing_csrf, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)

        status, _headers, _body = self._request(
            "POST",
            "/api/devices",
            body=device_body,
            headers={
                **self._mutation_headers(
                    csrf=payload["csrf_token"], cookie=cookie, origin="http://evil.invalid"
                ),
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 403)

    def test_tls_mode_sets_secure_cookie_and_rejects_http_origin(self) -> None:
        self._stop_server()
        self._start_server(
            mode="tls", allowed_host=TLS_HOST, allowed_origin=TLS_ORIGIN
        )
        response_headers, _payload = self._login(
            origin=TLS_ORIGIN, headers={"Host": TLS_HOST}
        )
        cookie_header = response_headers.get("Set-Cookie", "")
        self.assertIn("Secure", cookie_header)

        status, _headers, _body = self._request(
            "POST",
            "/api/login",
            body=json.dumps({"password": PASSWORD}),
            headers={
                "Host": TLS_HOST,
                "Content-Type": "application/json",
                "Origin": "http://core.example.test",
            },
        )
        self.assertEqual(status, 403)

    def test_malformed_oversized_and_non_json_requests_are_safe(self) -> None:
        limiter = FixedWindowLoginLimiter(limit=2, window_seconds=60)
        assert self.server is not None
        self.server.auth.login_limiter = limiter

        status, _headers, _body = self._request(
            "POST",
            "/api/login",
            body=b"{",
            headers={"Content-Type": "application/json", "Origin": ORIGIN},
        )
        self.assertEqual(status, 400)

        status, _headers, _body = self._request(
            "POST",
            "/api/login",
            body=b"invalid",
            headers={"Content-Type": "text/plain", "Origin": ORIGIN},
        )
        self.assertEqual(status, 415)

        status, headers, _body = self._request(
            "POST",
            "/api/login",
            body=b"{}",
            headers={"Content-Type": "application/json", "Origin": ORIGIN},
        )
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("Retry-After"), "60")

        assert self.server is not None
        self.server.auth.login_limiter = FixedWindowLoginLimiter()
        response_headers, payload = self._login()
        cookie = response_headers.get("Set-Cookie", "").split(";", 1)[0]
        common = self._mutation_headers(csrf=payload["csrf_token"], cookie=cookie)

        status, _headers, _body = self._request(
            "POST",
            "/api/devices",
            body=b"not-json",
            headers={**common, "Content-Type": "text/plain"},
        )
        self.assertEqual(status, 415)

        status, _headers, _body = self._request(
            "POST",
            "/api/devices",
            body=b"{" + b" " * 10,
            headers={**common, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)

        status, _headers, _body = self._request(
            "POST",
            "/api/devices",
            body=b" " * (16 * 1024 + 1),
            headers={**common, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 413)

        forbidden_name = "bad\u202e-name-secret"
        status, _headers, body = self._request(
            "POST",
            "/api/devices",
            body=json.dumps({"name": forbidden_name, "type": "other"}),
            headers={**common, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertNotIn(forbidden_name.encode(), body)

    def test_device_crud_etags_and_version_conflicts(self) -> None:
        response_headers, payload = self._login()
        cookie = response_headers.get("Set-Cookie", "").split(";", 1)[0]
        mutation_headers = self._mutation_headers(
            csrf=payload["csrf_token"], cookie=cookie
        )

        status, created_headers, body = self._request(
            "POST",
            "/api/devices",
            body=json.dumps({"name": "Kitchen", "type": "speaker"}),
            headers={**mutation_headers, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 201, body)
        device = json.loads(body)
        self.assertEqual(device["version"], 1)
        self.assertEqual(device["status"], "unconfigured")
        self.assertIsNone(device["observation_source"])
        self.assertIsNone(device["observed_at"])
        self.assertEqual(created_headers.get("ETag"), '"1"')

        status, _headers, body = self._request(
            "GET", "/api/devices", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)), 1)

        status, item_headers, body = self._request(
            "GET", f"/api/devices/{device['id']}", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 200)
        self.assertEqual(item_headers.get("ETag"), '"1"')

        status, _headers, _body = self._request(
            "PATCH",
            f"/api/devices/{device['id']}",
            body=json.dumps({"name": "Kitchen speaker"}),
            headers={**mutation_headers, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 428)

        status, _headers, _body = self._request(
            "PATCH",
            f"/api/devices/{device['id']}",
            body=json.dumps({"name": "Kitchen speaker"}),
            headers={
                **mutation_headers,
                "Content-Type": "application/json",
                "If-Match": '"2"',
            },
        )
        self.assertEqual(status, 409)

        status, updated_headers, body = self._request(
            "PATCH",
            f"/api/devices/{device['id']}",
            body=json.dumps({"name": "Kitchen speaker"}),
            headers={
                **mutation_headers,
                "Content-Type": "application/json",
                "If-Match": '"1"',
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(updated_headers.get("ETag"), '"2"')
        self.assertEqual(json.loads(body)["name"], "Kitchen speaker")

        status, _headers, _body = self._request(
            "DELETE",
            f"/api/devices/{device['id']}",
            headers={**mutation_headers, "If-Match": '"1"'},
        )
        self.assertEqual(status, 409)
        status, _headers, _body = self._request(
            "DELETE",
            f"/api/devices/{device['id']}",
            headers={**mutation_headers, "If-Match": '"2"'},
        )
        self.assertEqual(status, 204)

        status, _headers, _body = self._request(
            "GET", f"/api/devices/{device['id']}", headers={"Cookie": cookie}
        )
        self.assertEqual(status, 404)

    def test_capacity_is_enforced_over_http(self) -> None:
        response_headers, payload = self._login()
        cookie = response_headers.get("Set-Cookie", "").split(";", 1)[0]
        common = self._mutation_headers(csrf=payload["csrf_token"], cookie=cookie)
        for index in range(500):
            status, _headers, body = self._request(
                "POST",
                "/api/devices",
                body=json.dumps({"name": f"Device {index}", "type": "other"}),
                headers={**common, "Content-Type": "application/json"},
            )
            self.assertEqual(status, 201, body)

        status, _headers, body = self._request(
            "POST",
            "/api/devices",
            body=json.dumps({"name": "One too many", "type": "other"}),
            headers={**common, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body), {"error": "capacity_reached"})

    def test_database_persists_across_server_restart(self) -> None:
        response_headers, payload = self._login()
        cookie = response_headers.get("Set-Cookie", "").split(";", 1)[0]
        status, _headers, body = self._request(
            "POST",
            "/api/devices",
            body=json.dumps({"name": "Persisted", "type": "light"}),
            headers={
                **self._mutation_headers(csrf=payload["csrf_token"], cookie=cookie),
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 201, body)
        device_id = json.loads(body)["id"]

        self._stop_server()
        self._start_server()
        new_headers, _new_payload = self._login()
        new_cookie = new_headers.get("Set-Cookie", "").split(";", 1)[0]
        status, _headers, body = self._request(
            "GET", f"/api/devices/{device_id}", headers={"Cookie": new_cookie}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["name"], "Persisted")

    def test_request_data_is_not_written_to_stdout_or_stderr(self) -> None:
        secret = "request-path-and-body-secret"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self._request("GET", f"/api/devices?search={secret}")
            self._request(
                "POST",
                "/api/login",
                body=f"{secret}{{",
                headers={"Content-Type": "application/json", "Origin": ORIGIN},
            )
        self.assertNotIn(secret, stdout.getvalue())
        self.assertNotIn(secret, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()

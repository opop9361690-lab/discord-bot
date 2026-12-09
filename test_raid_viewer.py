"""Local-only viewer tests. No Discord, R2, bot imports, or actual HTTP calls."""
import hashlib
import io
import json
import logging
import os
import sys
import time
import types
import unittest
from contextlib import contextmanager
from http.cookies import SimpleCookie
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from flask import Flask
from itsdangerous import URLSafeTimedSerializer

import raid_viewer as viewer

ORIGIN = 'https://raids.example.test'
CALLBACK = '/raid/oauth/callback'
UID = '123456789012345678'
ENV = {'RAID_VIEWER_ORIGIN': ORIGIN, 'RAID_VIEWER_CLIENT_ID': '987654321',
       'RAID_VIEWER_CLIENT_SECRET': 'private-client-secret', 'RAID_VIEWER_SESSION_SECRET': 'test-signing-key'}
GRANT = {'access_token': 'test-private-bearer', 'refresh_token': 'test-private-refresh',
         'token_type': 'Bearer', 'scope': 'identify'}


class Viewer(unittest.TestCase):
    def setUp(self):
        self.enter(patch.dict(os.environ, ENV, clear=True))
        self.app = Flask(__name__)
        self.app.add_url_rule('/', 'root', lambda: 'health')
        viewer.mount(self.app)
        self.client = self.app.test_client()
        self.read = Mock(return_value=b'<h1>PRIVATE</h1>')
        access = types.ModuleType('raid_view_access')
        access.read_authorized = self.read
        self.enter(patch.dict(sys.modules, {'raid_view_access': access}))
        self.opener = self.enter(patch.object(viewer, 'build_opener'))
        self.opener.return_value.open.side_effect = AssertionError('unexpected HTTP request')

    def enter(self, ctx):
        result = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        return result

    def get(self, path, client=None, **kw):
        return (client or self.client).get(path, base_url=ORIGIN, **kw)

    def begin(self, num=42, extra=''):
        res = self.get(f'/raid/logs/{num}/login' + extra)
        self.assertEqual(res.status_code, 303)
        return parse_qs(urlsplit(res.location).query)['state'][0]

    def finish(self, state, client=None, **query):
        return self.get(CALLBACK + '?' + urlencode({'code': 'test-secret-code', 'state': state, **query}), client)

    @contextmanager
    def wire(self, *payloads):
        with patch.object(self.opener.return_value, 'open', side_effect=[
            io.BytesIO(json.dumps(p).encode()) for p in payloads]) as transport:
            yield transport

    def login(self):
        with self.wire(GRANT, {'id': UID}):
            res = self.finish(self.begin())
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.location, '/raid/logs/42')
        return res

    def secure_response(self, res):
        self.assertIn('no-store', res.headers['Cache-Control'])
        self.assertEqual(res.headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual(res.headers['X-Content-Type-Options'], 'nosniff')
        directives = {x.strip() for x in res.headers['Content-Security-Policy'].split(';')}
        self.assertTrue({'sandbox', "default-src 'none'", "base-uri 'none'", "frame-ancestors 'none'",
                         "form-action 'none'"}.issubset(directives))
        self.assertNotIn('unsafe-inline', res.headers['Content-Security-Policy'])

    def cookie(self, res, name, max_age):
        cookies = SimpleCookie()
        for line in res.headers.getlist('Set-Cookie'):
            cookies.load(line)
        item = cookies[name]
        self.assertTrue(item['secure'] and item['httponly'])
        self.assertEqual(item['samesite'], 'Lax')
        self.assertEqual(item['path'], '/')
        self.assertFalse(item['domain'])
        self.assertEqual(item['max-age'], str(max_age))
        return item.value

    def test_root_and_flask_sessions_unchanged(self):
        res = self.get('/')
        self.assertEqual(res.data, b'health')
        self.assertNotIn('Content-Security-Policy', res.headers)
        self.assertNotIn('Set-Cookie', res.headers)
        self.assertIsNone(self.app.secret_key)

    def test_public_landing_discloses_nothing_or_checks_storage(self):
        a = self.get('/raid/logs/42?uid=' + UID)
        b = self.get('/raid/logs/777')
        self.assertEqual(a.status_code, 200)
        self.assertIn('Discord로 로그인', a.get_data(as_text=True))
        self.assertEqual(a.data, b.data.replace(b'/777/login', b'/42/login'))
        self.assertNotIn(b'PRIVATE', a.data)
        self.secure_response(a)
        self.read.assert_not_called()
        self.opener.assert_not_called()

    def test_authorize_uses_only_configured_https_origin_and_identify(self):
        res = self.get('/raid/logs/42/login?next=https://elsewhere.test', headers={
            'Host': 'elsewhere.test', 'X-Forwarded-Proto': 'http', 'X-Forwarded-Host': 'elsewhere.test'})
        dest = urlsplit(res.location)
        q = parse_qs(dest.query)
        self.assertEqual((dest.scheme, dest.netloc, dest.path), ('https', 'discord.com', '/oauth2/authorize'))
        self.assertEqual(q, {'scope': ['identify'], 'redirect_uri': [ORIGIN + CALLBACK], 'response_type': ['code'],
                             'client_id': [ENV['RAID_VIEWER_CLIENT_ID']], 'state': q['state']})
        self.assertNotEqual(q['state'][0], self.begin())
        self.cookie(res, viewer._FLOW_COOKIE, 300)
        self.secure_response(res)
        self.read.assert_not_called()

    def test_origin_fallback_and_rejected_configuration(self):
        del os.environ['RAID_VIEWER_ORIGIN']
        os.environ['RENDER_EXTERNAL_URL'] = 'https://fallback.test:8443/'
        res = self.get('/raid/logs/1/login')
        self.assertEqual(parse_qs(urlsplit(res.location).query)['redirect_uri'], ['https://fallback.test:8443' + CALLBACK])
        for origin in ('http://notsecure.test', 'https://x.test/prefix', 'https://x.test?next=y',
                       'https://user@x.test', 'https://x.test#frag', 'https://x.test:99999', 'https://x.test\\@z.test'):
            with self.subTest(origin=origin), patch.dict(os.environ, {'RAID_VIEWER_ORIGIN': origin}):
                res = self.get('/raid/logs/1/login')
                self.assertEqual(res.status_code, 503)
                self.assertNotIn('Location', res.headers)
        del os.environ['RAID_VIEWER_CLIENT_SECRET']
        self.assertEqual(self.get('/raid/logs/1/login').status_code, 503)
        self.assertEqual(self.get('/raid/logs/1').status_code, 200)

    def test_mocked_discord_code_exchange_no_credentials_in_cookie_or_redirect(self):
        state = self.begin(extra='?return_to=//elsewhere.test')
        with self.wire(GRANT, {'id': UID, 'username': 'private-name'}) as transport:
            res = self.finish(state, next='//elsewhere.test')
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.location, '/raid/logs/42')
        token_request, user_request = (c.args[0] for c in transport.call_args_list)
        self.assertEqual(token_request.full_url, 'https://discord.com/api/v10/oauth2/token')
        self.assertEqual(token_request.get_method(), 'POST')
        self.assertEqual(parse_qs(token_request.data.decode()), {'client_id': [ENV['RAID_VIEWER_CLIENT_ID']],
            'client_secret': [ENV['RAID_VIEWER_CLIENT_SECRET']], 'code': ['test-secret-code'],
            'grant_type': ['authorization_code'], 'redirect_uri': [ORIGIN + CALLBACK]})
        self.assertEqual(user_request.get_method(), 'GET')
        self.assertEqual(user_request.full_url, 'https://discord.com/api/v10/users/@me')
        self.assertEqual(user_request.get_header('Authorization'), 'Bearer ' + GRANT['access_token'])
        self.assertTrue(all(isinstance(c.args[0], viewer._NoRedirect) for c in self.opener.call_args_list))
        self.assertIsNone(viewer._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere.test'))
        self.cookie(res, viewer._FLOW_COOKIE, 0)
        signed = self.cookie(res, viewer._ID_COOKIE, 900)
        codec = URLSafeTimedSerializer(ENV['RAID_VIEWER_SESSION_SECRET'], salt='raid-viewer-v1:identity',
                                      signer_kwargs={'digest_method': hashlib.sha256})
        self.assertEqual(codec.loads(signed), UID)
        for private in (*GRANT.values(), 'test-secret-code', 'private-name', ENV['RAID_VIEWER_CLIENT_SECRET']):
            self.assertNotIn(private, res.get_data(as_text=True) + str(res.headers))
        self.secure_response(res)
        self.assertEqual(self.finish(state).status_code, 400)  # flow cleared on success

    def test_states_bound_to_browser_and_latest_login(self):
        first = self.begin()
        second = self.begin(13)
        self.assertNotEqual(first, second)
        self.assertEqual(self.finish(second, self.app.test_client()).status_code, 400)
        self.assertEqual(self.finish(first).status_code, 400)
        self.assertEqual(self.finish(second).status_code, 400)  # flow cleared on failure
        self.opener.assert_not_called()
        self.read.assert_not_called()

    def test_reject_invalid_ambiguous_or_denied_callback(self):
        for suffix in ('&code=duplicate', '&state=duplicate', '&error=access_denied'):
            with self.subTest(suffix=suffix):
                state = self.begin()
                res = self.get(CALLBACK + f'?state={state}&code=test-secret-code' + suffix)
                self.assertEqual(res.status_code, 400)
                self.assertNotIn(b'test-secret-code', res.data)
                self.secure_response(res)
        self.assertEqual(self.get(CALLBACK + '?state=' + self.begin()).status_code, 400)
        self.assertEqual(self.get(CALLBACK + '?code=secret').status_code, 400)
        self.assertEqual(self.finish(self.begin(), code='').status_code, 400)
        self.opener.assert_not_called()

    def test_server_enforces_state_and_identity_lifetime(self):
        with patch('itsdangerous.timed.TimestampSigner.get_timestamp', return_value=int(time.time()) - 301):
            state = self.begin()
        self.assertEqual(self.finish(state).status_code, 400)
        self.opener.assert_not_called()
        with patch('itsdangerous.timed.TimestampSigner.get_timestamp', return_value=int(time.time()) - 901):
            self.login()
        self.assertIn('Discord로 로그인', self.get('/raid/logs/42').get_data(as_text=True))
        self.read.assert_not_called()

    def test_access_rechecked_for_revocation_expiration_and_unavailable_store(self):
        self.login()
        self.read.side_effect = [b'<p>PRIVATE</p>', None, OSError('sensitive-store-url'), None]
        good = self.get('/raid/logs/42?uid=1')
        denied = self.get('/raid/logs/42')
        failed = self.get('/raid/logs/42')
        missing = self.get('/raid/logs/999')
        self.assertEqual([r.status_code for r in (good, denied, failed, missing)], [200, 404, 503, 404])
        self.assertEqual(good.headers['Content-Disposition'], 'inline')
        self.assertIn(b'PRIVATE', good.data)
        self.assertEqual(denied.data, missing.data)
        self.assertNotIn(b'sensitive-store-url', failed.data)
        self.assertTrue(all(b'PRIVATE' not in r.data for r in (denied, failed, missing)))
        self.assertEqual([c.args for c in self.read.call_args_list], [(i, int(UID)) for i in (42,42,42,999)])
        for res in (good, denied, failed, missing):
            self.secure_response(res)

    def test_transcript_rebuilt_with_inert_markup_and_literal_text(self):
        self.login()
        self.read.return_value = b'''<head><base href="https://tracker.test"><style>*{background:url(evil)}</style></head>
            <meta http-equiv="refresh" content="0;url=https://tracker.test"><svg onload="evil"></svg>
            <script>evil()</script><iframe srcdoc="evil">evil</iframe><form action="evil"><input name="evil"></form>
            <p onclick="evil" style="background:url(evil)"><a href="evil">Visible &lt;script&gt;</a></p>
            <img src="evil" alt="&lt;img&gt;"><pre>line 1\nline 2</pre>'''
        res = self.get('/raid/logs/42')
        for banned in (b'evil', b'tracker.test', b'<script', b'<iframe', b'<svg', b'onclick', b'<form', b'<img'):
            self.assertNotIn(banned, res.data)
        self.assertIn(b'<p>Visible &lt;script&gt;</p>', res.data)
        self.assertIn(b'&lt;img&gt;', res.data)
        self.assertIn(b'<pre>line 1\nline 2</pre>', res.data)
        self.secure_response(res)

    def test_failed_oauth_or_bad_identity_stays_logged_out(self):
        attempts = [[{}], [{**GRANT, 'scope': 'identify email'}], [{**GRANT, 'token_type': 'other'}],
                    [{**GRANT, 'access_token': 'token\r\nInjected: x'}], [GRANT, {'id': True}],
                    [GRANT, {'id': str(2**64)}], [GRANT, {'id': '0'}], [GRANT, {}]]
        for payloads in attempts:
            with self.subTest(payloads=payloads), self.wire(*payloads):
                res = self.finish(self.begin())
                self.assertEqual(res.status_code, 503)
                self.assertNotIn(GRANT['access_token'], res.get_data(as_text=True) + str(res.headers))
        with patch.object(self.opener.return_value, 'open', side_effect=TimeoutError('private-service-details')):
            res = self.finish(self.begin())
        self.assertEqual(res.status_code, 503)
        self.assertNotIn(b'private-service-details', res.data)
        self.assertIn('Discord로 로그인', self.get('/raid/logs/42').get_data(as_text=True))
        self.read.assert_not_called()

    def test_forged_cookie_and_unsigned_identity_ignored(self):
        bare = self.app.test_client(use_cookies=False)
        res = self.get('/raid/logs/42?uid=' + UID, client=bare, headers={
            'Cookie': viewer._ID_COOKIE + '=' + UID, 'X-Discord-User-Id': UID})
        self.assertIn('Discord로 로그인', res.get_data(as_text=True))
        self.read.assert_not_called()

    def test_unconfigured_key_works_but_process_key_rotation_invalidates_login(self):
        del os.environ['RAID_VIEWER_SESSION_SECRET']
        app = Flask('without-stable-key')
        viewer.mount(app)
        self.client = app.test_client()
        signed = self.cookie(self.login(), viewer._ID_COOKIE, 900)
        self.assertIn(b'PRIVATE', self.get('/raid/logs/42').data)
        self.assertIsNone(app.secret_key)
        with patch.object(viewer, '_PROCESS_KEY', b'another-process-key'):
            restarted = Flask('after-key-rotation')
            viewer.mount(restarted)
        res = self.get('/raid/logs/42', client=restarted.test_client(use_cookies=False),
                       headers={'Cookie': viewer._ID_COOKIE + '=' + signed})
        self.assertIn('Discord로 로그인', res.get_data(as_text=True))
        self.assertEqual(self.read.call_count, 1)

    def test_werkzeug_access_log_redacts_callback_including_format_args(self):
        with self.assertLogs('werkzeug', level='INFO') as buf:
            logger = logging.getLogger('werkzeug')
            logger.info('127.0.0.1 "%s" %s', 'GET /raid/oauth/%63allback?code=private&state=private HTTP/1.1', 303)
            logger.info('GET /health HTTP/1.1')
        self.assertIn('[redacted]', buf.output[0])
        self.assertNotIn('private', buf.output[0])
        self.assertIn('GET /health', buf.output[1])


if __name__ == '__main__':
    unittest.main()

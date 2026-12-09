"""Read-only raid transcript viewer. Register mount(app) before serving requests."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit, unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.error import HTTPError

from flask import Blueprint, Response, request
from itsdangerous import BadData, URLSafeTimedSerializer

_AUTHORIZE = 'https://discord.com/oauth2/authorize'
_TOKEN = 'https://discord.com/api/v10/oauth2/token'
_ME = 'https://discord.com/api/v10/users/@me'
_CALLBACK = '/raid/oauth/callback'
_ID_COOKIE = '__Host-raid-viewer-id'
_FLOW_COOKIE = '__Host-raid-viewer-flow'
_LOGIN_SECONDS = 900
_FLOW_SECONDS = 300
_PROCESS_KEY = secrets.token_bytes(32)
_STYLE = ('html{color-scheme:light dark}body{max-width:48rem;margin:2rem auto;padding:0 1rem;'
          'font:1rem/1.6 system-ui;overflow-wrap:anywhere}article{border-top:1px solid gray;'
          'padding:.65rem 0}time,aside,small{font-size:.88rem}p,blockquote,pre{white-space:pre-wrap}'
          'small{display:block}a[role=button]{display:inline-block;padding:.5em 1em;background:#404ab2;'
          'color:white;border-radius:.3em;text-decoration:none}')
_STYLE_HASH = base64.b64encode(hashlib.sha256(_STYLE.encode('ascii')).digest()).decode('ascii')
_CSP = ("sandbox; default-src 'none'; base-uri 'none'; form-action 'none'; "
        f"frame-ancestors 'none'; object-src 'none'; style-src 'sha256-{_STYLE_HASH}'")
_HEAD = ('<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" '
         'content="width=device-width,initial-scale=1"><style>' + _STYLE + '</style>')


class _CallbackFilter(logging.Filter):
    """Werkzeug's request line includes the query, sometimes inside a format arg."""
    def filter(self, record):
        if _CALLBACK in unquote(record.getMessage()).lower():
            record.msg, record.args = 'Request to /raid/oauth/callback [redacted]', ()
            record.exc_info, record.exc_text, record.stack_info = None, None, None
        return True


def _redirect_uri():
    value = os.environ.get('RAID_VIEWER_ORIGIN') or os.environ.get('RENDER_EXTERNAL_URL', '')
    # An origin only: not a URL with credentials, a prefix, query, or fragment.
    if not re.fullmatch(r'https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/?', value):
        raise ValueError('invalid viewer origin')
    parsed = urlsplit(value)
    if not parsed.hostname or parsed.port == 0:
        raise ValueError('invalid viewer origin')
    return value.rstrip('/') + _CALLBACK


def _oauth_config():
    client = os.environ['RAID_VIEWER_CLIENT_ID']
    secret = os.environ['RAID_VIEWER_CLIENT_SECRET']
    if not client or not secret:
        raise ValueError('missing OAuth configuration')
    return client, secret, _redirect_uri()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _discord_json(url, *, form=None, bearer=None):
    headers = {'Accept': 'application/json', 'User-Agent': 'RaidViewer/1.0'}
    data = None
    if form is not None:
        data = urlencode(form).encode('ascii')
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    if bearer is not None:
        headers['Authorization'] = 'Bearer ' + bearer
    req = Request(url, data=data, headers=headers)
    try:
        with build_opener(_NoRedirect()).open(req, timeout=6) as resp:
            raw = resp.read(65537)
    except HTTPError as error:
        error.close()
        raise ValueError('Discord request failed') from None
    if len(raw) > 65536:
        raise ValueError('oversize Discord response')
    return json.loads(raw)


def _uid(value):
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value):
        n = int(value)
        if n < 2**64:
            return n
    return None


def _identify(code, client, secret, uri):
    grant = _discord_json(_TOKEN, form={'grant_type': 'authorization_code', 'code': code,
                          'redirect_uri': uri, 'client_id': client, 'client_secret': secret})
    if grant.get('token_type', '').lower() != 'bearer' or grant.get('scope', '').split() != ['identify']:
        raise ValueError('unexpected Discord grant')
    bearer = grant.get('access_token')
    if not isinstance(bearer, str) or not re.fullmatch(r'[!-~]{1,2048}', bearer):
        raise ValueError('invalid Discord grant')
    uid = _uid(_discord_json(_ME, bearer=bearer).get('id'))
    if uid is None:
        raise ValueError('invalid Discord identity')
    return uid


class _ReadableHTML(HTMLParser):
    """Rebuild inert markup from text and known formatting tags, not raw HTML."""
    keep = frozenset(('article aside blockquote br caption code dd details div dl dt em '
                      'h1 h2 h3 h4 h5 h6 header hr i b li main ol p pre section small span strong '
                      'summary table tbody td th thead time tr ul').split())
    hidden = frozenset('head script style iframe noscript object template svg math title'.split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = [_HEAD + '<title>공격대 기록</title><body>']
        self.skip = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.skip.append(tag)
        elif not self.skip and tag in self.keep:
            self.out.append('<' + tag + '>')
        elif not self.skip and tag == 'img':
            alt = next((v for k, v in attrs if k == 'alt' and v), '')
            self.out.append(escape(alt))

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
        elif tag in self.keep and tag not in ('br', 'hr'):
            self.out.append('</' + tag + '>')

    def handle_data(self, data):
        if not self.skip:
            self.out.append(escape(data))


def _html_fragment(raw):
    parser = _ReadableHTML()
    parser.feed(raw.decode('utf-8-sig', errors='replace'))
    parser.close()
    parser.out.append('</body></html>')
    return ''.join(parser.out)


def _plain(message, status):
    return Response(message, status=status, content_type='text/plain; charset=utf-8')


def _redirect(location):
    return Response('', status=303, headers={'Location': location})


def _cookie(resp, name, value, seconds):
    # __Host- prevents sibling subdomains planting credentials; requires Path=/.
    resp.set_cookie(name, value, max_age=seconds, path='/', secure=True,
                    httponly=True, samesite='Lax')


def mount(app):
    """Mount only /raid routes. Does not configure the host app's Flask sessions."""
    logger = logging.getLogger('werkzeug')
    if not any(isinstance(f, _CallbackFilter) for f in logger.filters):
        logger.addFilter(_CallbackFilter())
    bp = Blueprint('raid_viewer', __name__)
    key = os.environ.get('RAID_VIEWER_SESSION_SECRET') or app.secret_key or _PROCESS_KEY
    def signer(purpose):
        return URLSafeTimedSerializer(key, salt='raid-viewer-v1:' + purpose,
                                      signer_kwargs={'digest_method': hashlib.sha256})
    identity, flow = signer('identity'), signer('flow')

    def read_cookie(name, codec, lifetime):
        try:
            return codec.loads(request.cookies.get(name, ''), max_age=lifetime)
        except BadData:
            return None

    @bp.after_request
    def headers(resp):
        resp.headers.update({'Content-Security-Policy': _CSP, 'Cache-Control': 'private, no-store',
                             'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
                             'X-Frame-Options': 'DENY', 'Cross-Origin-Resource-Policy': 'same-origin',
                             'X-Robots-Tag': 'noindex, nofollow, noarchive'})
        return resp

    @bp.get('/raid/logs/<int:num>')
    def show(num):
        uid = _uid(read_cookie(_ID_COOKIE, identity, _LOGIN_SECONDS))
        if uid is None:
            return Response(_HEAD + '<title>공격대 기록 로그인</title><main><h1>공격대 기록</h1>'
                            '<p>기록을 보려면 디스코드 계정으로 로그인하세요.</p>'
                            f'<a role="button" href="/raid/logs/{num}/login">Discord로 로그인</a>'
                            '</main></html>', content_type='text/html; charset=utf-8')
        try:
            # Intentionally independent of the Discord bot and its mutable caches.
            from raid_view_access import read_authorized
            raw = read_authorized(num, uid)
            if raw is None:
                return _plain('기록을 찾을 수 없습니다.', 404)
            body = _html_fragment(raw)
        except Exception:
            return _plain('지금은 기록을 불러올 수 없습니다.', 503)
        return Response(body, content_type='text/html; charset=utf-8',
                        headers={'Content-Disposition': 'inline'})

    @bp.get('/raid/logs/<int:num>/login')
    def start(num):
        try:
            client, _, uri = _oauth_config()
        except (KeyError, ValueError):
            return _plain('지금은 로그인할 수 없습니다.', 503)
        state = secrets.token_urlsafe(32)
        res = _redirect(_AUTHORIZE + '?' + urlencode({'response_type': 'code', 'client_id': client,
                        'redirect_uri': uri, 'scope': 'identify', 'state': state}))
        _cookie(res, _FLOW_COOKIE, flow.dumps([num, state]), _FLOW_SECONDS)
        return res

    @bp.get(_CALLBACK)
    def finish():
        saved = read_cookie(_FLOW_COOKIE, flow, _FLOW_SECONDS)
        code = request.args.getlist('code')
        state = request.args.getlist('state')
        # Never trust a caller-supplied return path or reflect Discord errors.
        if (not isinstance(saved, list) or len(saved) != 2 or type(saved[0]) is not int
                or len(state) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{43}', state[0])
                or not hmac.compare_digest(state[0], saved[1]) or 'error' in request.args
                or len(code) != 1 or not re.fullmatch(r'[!-~]{1,1024}', code[0])):
            res = _plain('로그인 요청이 만료되었거나 유효하지 않습니다.', 400)
        else:
            try:
                uid = _identify(code[0], *_oauth_config())
                res = _redirect(f'/raid/logs/{saved[0]}')
                _cookie(res, _ID_COOKIE, identity.dumps(str(uid)), _LOGIN_SECONDS)
            except Exception:
                # No exception bodies, callback URLs, tokens, or identity in logs.
                res = _plain('지금은 로그인할 수 없습니다.', 503)
        _cookie(res, _FLOW_COOKIE, '', 0)
        return res

    app.register_blueprint(bp)

"""Private R2 raid storage. No disk cache and no public object URLs.

Use Store() with a dedicated single-guild bucket, or Store(guild_id) for
separate guild namespaces in a shared bucket. Keep one instance per guild.
Hold `async with store.state_lock:` across a complete read/mutate/save and
any related HTML operations. Object writes are atomic, not multi-key commits.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid


_UNKNOWN = object()


class _State(dict):
    """An ordinary mutable dict remembering the object version it came from."""

    def __init__(self, data, scope, revision):
        super().__init__(data)
        self.scope = scope
        self.revision = revision


def _validate(state):
    if (not isinstance(state, dict) or type(state.get('next')) is not int
            or state['next'] < 1 or not isinstance(state.get('rooms'), dict)):
        raise ValueError('invalid raid state: expected positive next and rooms object')


def _positive(value):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and not value.startswith('0'):
        return value
    raise ValueError('expected a positive decimal ID')


def _etag(response):
    etag = response.get('ETag')
    if not isinstance(etag, str) or not etag.strip() or etag.strip() == '*':
        raise RuntimeError('R2 did not supply a usable object ETag; reload required')
    return etag  # Preserve quotes for IfMatch.


class Store:
    def __init__(self, guild_id=None):
        self._prefix = 'raid/' if guild_id is None else f'raid/guilds/{_positive(guild_id)}/'
        self._scope = uuid.uuid4().hex
        self._client = None
        self._bucket = None
        self._revision = _UNKNOWN
        self.state_lock = asyncio.Lock()  # Public lock for the caller's whole transaction.
        self._io_lock = asyncio.Lock()

    def _connect(self):
        if self._client is None:
            names = ('RAID_R2_ENDPOINT', 'RAID_R2_ACCESS_KEY_ID', 'RAID_R2_SECRET_ACCESS_KEY', 'RAID_R2_BUCKET')
            values = [os.environ.get(name) for name in names]
            for name, value in zip(names, values):
                if not value or not value.strip():
                    raise RuntimeError(f'missing R2 configuration: {name}')
            endpoint, key, secret, bucket = values
            if not endpoint.startswith('https://'):
                raise ValueError('R2 requires an HTTPS endpoint')
            import boto3
            self._client = boto3.client('s3', endpoint_url=endpoint, region_name='auto',
                                        aws_access_key_id=key, aws_secret_access_key=secret)
            self._bucket = bucket
        return self._client

    def _args(self, key):
        return {'Bucket': self._bucket, 'Key': self._prefix + key}

    def _load(self):
        client = self._connect()
        try:
            response = client.get_object(**self._args('state.json'))
        except Exception as exc:
            # A missing bucket, 403, network error, etc. must never initialize state.
            if getattr(exc, 'response', {}).get('Error', {}).get('Code') != 'NoSuchKey':
                raise
            return _State({'next': 1, 'rooms': {}}, self._scope, None)
        stream = response['Body']
        try:
            revision = _etag(response)
            state = json.loads(stream.read().decode('utf-8'))
        finally:
            stream.close()
        _validate(state)
        return _State(state, self._scope, revision)

    async def load(self) -> dict:
        async with self._io_lock:
            self._revision = _UNKNOWN
            state = await asyncio.to_thread(self._load)
            self._revision = state.revision
            return state

    def _save(self, state, revision):
        _validate(state)
        data = json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
        condition = {'IfNoneMatch': '*'} if revision is None else {'IfMatch': revision}
        client = self._connect()
        result = client.put_object(**self._args('state.json'), Body=data,
                                   ContentType='application/json', **condition)
        return _etag(result)

    async def save(self, state: dict) -> None:
        async with self._io_lock:
            if self._revision is _UNKNOWN:
                raise RuntimeError('load raid state before saving')
            revision = self._revision
            if isinstance(state, _State):
                if state.scope != self._scope:
                    raise ValueError('state belongs to a different store')
                revision = state.revision
            # On timeout, conflict, cancellation or missing ETag, reload. Never
            # resolve an uncertain outcome by retrying an unconditional write.
            self._revision = _UNKNOWN
            self._revision = await asyncio.to_thread(self._save, state, revision)
            if isinstance(state, _State):
                state.revision = self._revision

    def _html(self, op, num, data=None):
        key = f'html/{_positive(num)}.html'
        client = self._connect()
        args = self._args(key)
        if op == 'put':
            if not isinstance(data, bytes):
                raise TypeError('HTML data must be bytes')
            client.put_object(**args, Body=data, ContentType='text/html; charset=utf-8')
        elif op == 'delete':
            client.delete_object(**args)
        else:
            stream = client.get_object(**args)['Body']
            try:
                return stream.read()
            finally:
                stream.close()

    async def put_html(self, num, data: bytes) -> None:
        async with self._io_lock:
            await asyncio.to_thread(self._html, 'put', num, data)

    async def get_html(self, num) -> bytes:
        async with self._io_lock:
            return await asyncio.to_thread(self._html, 'get', num)

    async def delete_html(self, num) -> None:
        async with self._io_lock:
            await asyncio.to_thread(self._html, 'delete', num)

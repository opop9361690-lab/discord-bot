"""Offline store contract tests. No boto3, credentials or network needed."""
import asyncio
from copy import deepcopy
import hashlib
import io
import os
import sys
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import Mock, patch

from raid_store import Store


class R2Error(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {'Error': {'Code': code}}


class FakeR2:
    def __init__(self):
        self.objects = {}

    def get_object(self, *, Bucket, Key):
        try:
            data, etag = self.objects[Bucket, Key]
        except KeyError:
            raise R2Error('NoSuchKey') from None
        return {'Body': io.BytesIO(data), 'ETag': etag}

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch=None, IfMatch=None):
        current = self.objects.get((Bucket, Key))
        if (IfNoneMatch == '*' and current) or (IfMatch and (not current or current[1] != IfMatch)):
            raise R2Error('PreconditionFailed')
        etag = '"' + hashlib.sha256(Body).hexdigest() + '"'
        self.objects[Bucket, Key] = (Body, etag)
        return {'ETag': etag}

    def delete_object(self, *, Bucket, Key):
        self.objects.pop((Bucket, Key), None)
        return {}


class RaidStoreTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.r2 = Mock(wraps=FakeR2())
        self.sdk = Mock()
        self.sdk.client.return_value = self.r2
        self.enterContext(patch.dict(sys.modules, boto3=self.sdk))
        self.enterContext(patch.dict(os.environ, {
            'RAID_R2_ENDPOINT': 'https://r2.invalid', 'RAID_R2_BUCKET': 'private',
            'RAID_R2_ACCESS_KEY_ID': 'test-only', 'RAID_R2_SECRET_ACCESS_KEY': 'test-only',
        }))
        self.store = Store()

    async def test_restart_and_conditional_writes(self):
        self.sdk.client.assert_not_called()
        state = await self.store.load()
        self.assertEqual(state, {'next': 1, 'rooms': {}})
        self.sdk.client.assert_called_once_with('s3', endpoint_url='https://r2.invalid', region_name='auto',
                                                aws_access_key_id='test-only', aws_secret_access_key='test-only')
        state['rooms']['1'] = {'name': '공격대'}
        state['next'] = 2
        await self.store.save(state)
        call = self.r2.put_object.call_args.kwargs
        self.assertEqual((call['Key'], call['Bucket'], call['IfNoneMatch']), ('raid/state.json', 'private', '*'))
        self.assertNotIn('IfMatch', call)
        self.assertNotIn('ACL', call)
        first_etag = state.revision
        state['next'] = 3
        await self.store.save(state)
        self.assertEqual(self.r2.put_object.call_args.kwargs['IfMatch'], first_etag)
        self.assertNotIn('IfNoneMatch', self.r2.put_object.call_args.kwargs)
        self.assertEqual(await Store().load(), state)

    async def test_create_race_and_stale_update_across_processes(self):
        other = Store()
        first, second = await self.store.load(), await other.load()
        await self.store.save(first)
        with self.assertRaisesRegex(R2Error, 'PreconditionFailed'):
            await other.save(second)
        with self.assertRaises(RuntimeError):
            await other.save(second)
        second = await other.load()
        first['next'] = 4
        await self.store.save(first)
        second['next'] = 8
        with self.assertRaisesRegex(R2Error, 'PreconditionFailed'):
            await other.save(second)
        self.assertEqual((await other.load())['next'], 4)

    async def test_same_instance_stale_snapshot_is_not_upgraded(self):
        state = await self.store.load()
        await self.store.save(state)
        old = deepcopy(state)
        state['next'] = 2
        await self.store.save(state)
        with self.assertRaisesRegex(R2Error, 'PreconditionFailed'):
            await self.store.save(old)

    async def test_only_missing_key_means_empty(self):
        for error in (R2Error('AccessDenied'), R2Error('NoSuchBucket'), R2Error('InternalError'), OSError()):
            with self.subTest(error=error):
                self.r2.get_object.side_effect = error
                with self.assertRaises(type(error)):
                    await self.store.load()
                with self.assertRaises(RuntimeError):
                    await self.store.save({'next': 1, 'rooms': {}})
        self.r2.put_object.assert_not_called()

    async def test_invalid_data_or_missing_etag_blocks_save(self):
        for data, tag in ((b'{', '"abc"'), (b'{}', '"abc"'), (b'{"next":true,"rooms":{}}', '"abc"'),
                          (b'{"next":1,"rooms":[]}', '"abc"'), (b'{"next":1,"rooms":{}}', None)):
            with self.subTest(data=data, tag=tag):
                stream = io.BytesIO(data)
                self.r2.get_object.return_value = {'Body': stream, 'ETag': tag}
                with self.assertRaises((RuntimeError, ValueError)):
                    await self.store.load()
                self.assertTrue(stream.closed)
                with self.assertRaises(RuntimeError):
                    await self.store.save({})
        self.r2.put_object.assert_not_called()

    async def test_uncertain_write_requires_reload(self):
        state = await self.store.load()
        self.r2.put_object.return_value = {}
        with self.assertRaises(RuntimeError):
            await self.store.save(state)
        with self.assertRaises(RuntimeError):
            await self.store.save(state)
        self.assertEqual(self.r2.put_object.call_count, 1)

    async def test_no_credentials_no_io(self):
        del os.environ['RAID_R2_SECRET_ACCESS_KEY']
        with self.assertRaisesRegex(RuntimeError, 'RAID_R2_SECRET_ACCESS_KEY'):
            await self.store.load()
        self.sdk.client.assert_not_called()

    async def test_per_guild_html_and_state_are_private_and_independent(self):
        a, b = Store(123), Store('456')
        s = await a.load()
        s['next'] = 2
        await a.save(s)
        self.assertEqual((await b.load())['next'], 1)
        with self.assertRaises(ValueError):
            await b.save(s)
        await a.put_html(1, b'\x00raid-A')
        call = self.r2.put_object.call_args.kwargs
        self.assertEqual(call['Key'], 'raid/guilds/123/html/1.html')
        self.assertNotIn('ACL', call)
        await b.put_html('1', b'raid-B')
        self.assertEqual(await Store(123).get_html(1), b'\x00raid-A')
        await a.delete_html(1)
        with self.assertRaisesRegex(R2Error, 'NoSuchKey'):
            await a.get_html(1)
        self.assertEqual(await b.get_html(1), b'raid-B')
        for invalid in ('../state.json', -1, 0, True, '01'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                await b.delete_html(invalid)
        self.r2.delete_object.side_effect = R2Error('AccessDenied')
        with self.assertRaisesRegex(R2Error, 'AccessDenied'):
            await b.delete_html(1)

    async def test_transaction_lock_serializes_room_number_allocation(self):
        async def allocate():
            async with self.store.state_lock:
                state = await self.store.load()
                num = state['next']
                state['next'] += 1
                await self.store.save(state)
                return num
        nums = await asyncio.gather(*[allocate() for _ in range(8)])
        self.assertEqual(sorted(nums), list(range(1, 9)))
        self.assertEqual((await self.store.load())['next'], 9)


if __name__ == '__main__':
    main()

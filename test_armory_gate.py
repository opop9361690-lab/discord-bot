"""Offline signup checks; only the HTTP session is replaced in endpoint tests."""
import asyncio
import os
import unicodedata
import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote

import forever_character as f


CHECK_NAME_AND_LEVEL = '전투정보실에서 캐릭터를 확인하지 못했습니다. 입력한 캐릭터의 전체 이름(주 이름과 보조 이름)이 정확한지, 캐릭터가 10레벨 이상인지 확인해 주세요.'


class Gate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        mock_lookup = patch.object(f._armory_api, 'lookup', new_callable=AsyncMock)
        self.lookup = mock_lookup.start()
        self.addCleanup(mock_lookup.stop)

    async def test_level_boundaries_and_normalized_full_input(self):
        for level in (1, 9, 10, 60):
            for raw, profile, expected in (
                ('  Asha\u3000 \tMoon  ', {'name': 'ASHA', 'surname': 'moon'}, 'Asha Moon'),
                ('Asha-Moon', {'name': 'asha'}, 'Asha Moon'),
                ('Asha-Moon', {'name': 'ASHA-MOON', 'surname': 'moon'}, 'Asha Moon'),
                (unicodedata.normalize('NFD', '아샤-달빛'), {'name': '아샤 달빛'}, '아샤 달빛'),
                ('아샤 달빛', {'name': unicodedata.normalize('NFD', '아샤')}, '아샤 달빛'),
            ):
                with self.subTest(level=level, raw=raw, profile=profile):
                    self.lookup.return_value = dict(profile, level=level)
                    if level < 10:
                        with self.assertRaises(f.LookupProblem) as caught:
                            await f.verify_armory_character(raw)
                        self.assertEqual(str(caught.exception), CHECK_NAME_AND_LEVEL)
                    else:
                        self.assertEqual(await f.verify_armory_character(raw), expected)
                    self.lookup.assert_awaited_with(expected)

    async def test_malformed_input_does_not_query(self):
        for value in (None, 4, '', 'One', 'One--Two', 'A/B C', 'One - Two', 'One Two Three', 'a'*64 + ' b'):
            with self.subTest(value=value), self.assertRaisesRegex(f.LookupProblem, '전체 이름'):
                await f.verify_armory_character(value)
        self.lookup.assert_not_awaited()

    async def test_incomplete_or_unrelated_profiles_do_not_blame_input_or_level(self):
        malformed = [None, [], {}, {'name': 'Asha'}, {'level': 9}]
        malformed.extend({'name': 'Asha', 'level': x} for x in (None, 0, -1, True, False, '9', '10', 9.0, {}))
        for level in (9, 10):
            malformed.extend(dict(profile, level=level) for profile in (
                {'name': 'Other'}, {'name': 'Asha', 'surname': 'Other'}, {'name': 'Asha Other'},
                {'name': 'Asha Moon', 'surname': 'Other'}, {'name': 'Asha', 'surname': []},
                {'name': ''}, {'name': ' '}, {'name': '@everyone'}, {'name': None}, {'name': 42},
            ))
        for data in malformed:
            with self.subTest(data=data):
                self.lookup.return_value = data
                with self.assertRaisesRegex(f.LookupProblem, '잠시 뒤') as caught:
                    await f.verify_armory_character('Asha Moon')
                self.assertNotIn('10레벨', str(caught.exception))


class HttpGate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = f.ForeverAPI()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(f, '_armory_api', self.api))
        stack.enter_context(patch.dict(os.environ, {'BLIZZARD_CLIENT_ID': 'dummy', 'BLIZZARD_CLIENT_SECRET': 'dummy'}))
        session = stack.enter_context(patch.object(f.aiohttp, 'ClientSession'))
        self.http = MagicMock()
        session.return_value.__aenter__.return_value = self.http
        self.http.post.return_value = self.response(200, {'access_token': 'fake-token', 'expires_in': 3600})

    @staticmethod
    def response(status, body=None):
        context = MagicMock()
        response = context.__aenter__.return_value
        response.status = status
        response.json = AsyncMock(return_value=body)
        return context

    async def test_exact_profile_route_and_token_reuse(self):
        self.http.get.return_value = self.response(200, {'name': '겜', 'level': 10})
        for raw in ('겜-코', '겜\t코'):
            self.assertEqual(await f.verify_armory_character(raw), '겜 코')
        self.http.post.assert_called_once()
        for call in self.http.get.call_args_list:
            self.assertEqual(unquote(call.args[0]), 'https://kr.api.blizzard.com/profile/wow/character/겜-코')
            self.assertEqual(call.kwargs['params'], {'namespace': 'profile-forever-kr', 'locale': 'ko_KR'})
            self.assertFalse(call.kwargs['allow_redirects'])

    async def test_only_profile_404_maps_to_name_and_level_check(self):
        self.http.get.return_value = self.response(404)
        with self.assertRaises(f.LookupProblem) as caught:
            await f.verify_armory_character('Asha Moon')
        self.assertEqual(str(caught.exception), CHECK_NAME_AND_LEVEL)
        with self.assertRaisesRegex(f.ProfileNotFound, '공개 프로필을 찾지 못했습니다'):
            await self.api.lookup('Asha Moon')
        for section, message in [('equipment', '장비 정보'), ('statistics', '능력치')]:
            with self.subTest(section=section), self.assertRaisesRegex(f.LookupProblem, message) as ctx:
                await self.api.lookup('Asha Moon', **{section: True})
            self.assertNotIsInstance(ctx.exception, f.ProfileNotFound)

    async def test_oauth_404_or_auth_failure_is_not_character_404(self):
        for status in (401, 403, 404, 429, 503):
            with self.subTest(status=status):
                self.http.post.return_value = self.response(status)
                with self.assertRaisesRegex(f.LookupProblem, '잠시 뒤'):
                    await f.verify_armory_character('Asha Moon')
        self.http.get.assert_not_called()

    async def test_profile_errors_and_transient_transport_fail_closed(self):
        for status in (401, 403, 429, 500, 503):
            with self.subTest(status=status):
                self.http.get.return_value = self.response(status)
                with self.assertRaisesRegex(f.LookupProblem, '잠시 뒤'):
                    await f.verify_armory_character('Asha Moon')
        for failure in (asyncio.TimeoutError(), f.aiohttp.ClientConnectionError('secret'), OSError('secret')):
            with self.subTest(failure=type(failure)):
                self.http.get.side_effect = failure
                with self.assertRaisesRegex(f.LookupProblem, '잠시 뒤') as caught:
                    await f.verify_armory_character('Asha Moon')
                self.assertNotIn('secret', str(caught.exception))

    async def test_malformed_json_and_profile_shape(self):
        for body in ([], {'name': None}, {'name': 'Asha', 'level': None}):
            self.http.get.return_value = self.response(200, body)
            with self.subTest(body=body), self.assertRaisesRegex(f.LookupProblem, '잠시 뒤'):
                await f.verify_armory_character('Asha Moon')
        bad_json = self.response(200)
        bad_json.__aenter__.return_value.json.side_effect = ValueError('secret')
        self.http.get.return_value = bad_json
        with self.assertRaisesRegex(f.LookupProblem, '잠시 뒤'):
            await f.verify_armory_character('Asha Moon')


if __name__ == '__main__':
    unittest.main()

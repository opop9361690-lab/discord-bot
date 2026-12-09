"""Test the Discord signup callback without contacting Discord or Blizzard."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import discord
import bot as app
from forever_character import LookupProblem


class SignupGate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.add, self.wait = object(), object()
        self.member = NS(roles=[self.wait], add_roles=AsyncMock(), remove_roles=AsyncMock(),
                         display_avatar=NS(url='https://example.org/avatar'), mention='<@123>', name='테스트')
        self.logs = NS(send=AsyncMock())
        self.guild = NS(get_role={app.ROLE_ADD_ID: self.add, app.ROLE_REMOVE_ID: self.wait}.get,
                        get_channel=lambda _: self.logs)
        self.it = NS(guild_id=app.GUILD_ID, guild=self.guild, user=self.member,
                     response=AsyncMock(), edit_original_response=AsyncMock())

    async def submit(self, verifier):
        form = app.VerifyModal()
        form.character_name._value = '새-이름'
        form.faction._value = '호드'
        with patch.object(app, 'verify_armory_character', verifier):
            await form.on_submit(self.it)

    async def test_ineligible_or_unavailable_never_changes_roles_or_writes_signup(self):
        for explanation in ('전투정보실에서 캐릭터를 확인하지 못했습니다. 입력한 캐릭터의 전체 이름(주 이름과 보조 이름)이 정확한지, 캐릭터가 10레벨 이상인지 확인해 주세요.',
                            '전투정보실을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.'):
            with self.subTest(message=explanation):
                self.it.response.defer.reset_mock()
                verifier = AsyncMock(side_effect=LookupProblem(explanation))
                await self.submit(verifier)
                verifier.assert_awaited_once_with('새-이름')
                self.it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                self.assertEqual(self.it.edit_original_response.await_args.kwargs['content'], explanation)
                self.member.add_roles.assert_not_awaited()
                self.member.remove_roles.assert_not_awaited()
                self.logs.send.assert_not_awaited()

    async def test_verified_name_is_logged_only_after_roles_and_lookup(self):
        async def verify(name):
            self.it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            self.member.add_roles.assert_not_awaited()
            self.member.remove_roles.assert_not_awaited()
            self.logs.send.assert_not_awaited()
            return '새 이름'
        async def log(**kwargs):
            self.member.add_roles.assert_awaited_once_with(self.add)
            self.member.remove_roles.assert_awaited_once_with(self.wait)
            self.assertEqual({f.name: f.value for f in kwargs['embed'].fields},
                             {'신청자 계정': '<@123> (테스트)', '진영': '호드', '캐릭터명': '새 이름'})
            self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.logs.send.side_effect = log
        verifier = AsyncMock(side_effect=verify)
        await self.submit(verifier)
        verifier.assert_awaited_once()
        self.logs.send.assert_awaited_once()
        self.assertIn('등업 신청이 완료', self.it.edit_original_response.await_args.kwargs['content'])

    async def test_unconfirmed_role_never_removes_waiting_role_or_logs_success(self):
        self.member.add_roles.side_effect = discord.Forbidden(NS(status=403, reason='Forbidden'), 'forbidden')
        await self.submit(AsyncMock(return_value='새 이름'))
        self.member.remove_roles.assert_not_awaited()
        self.logs.send.assert_not_awaited()
        self.assertNotIn('완료', self.it.edit_original_response.await_args.kwargs['content'])

    async def test_wrong_server_never_looks_up_or_grants(self):
        self.it.guild_id = 1
        verifier = AsyncMock()
        await self.submit(verifier)
        verifier.assert_not_awaited()
        self.member.add_roles.assert_not_awaited()
        self.assertTrue(self.it.response.send_message.await_args.kwargs['ephemeral'])

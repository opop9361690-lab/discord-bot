import asyncio
import unicodedata
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import discord
import guild_applications
import main_character as mc


GUILD, LOG, BOT, ME = 101, 202, 303, 404
FACTION = '  호드 / 기존 표기  '
OLD, NEW = '기존 이름', '새 이름'


def record(member=ME, name=OLD, author=BOT, faction=FACTION):
    e = discord.Embed()
    for field, value in [('신청자 계정', f'<@!{member}> (계정)'), ('진영', faction), ('캐릭터명', name)]:
        e.add_field(name=field, value=value)
    return N(author=N(id=author), embeds=[e], edit=AsyncMock())


class MainCharacterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild = N(id=GUILD, owner_id=999, me=N(id=BOT, top_role=10, guild_permissions=N(manage_nicknames=True)))
        self.member = N(id=ME, guild=self.guild, top_role=1, nick='서버 별명',
                        add_roles=AsyncMock(), remove_roles=AsyncMock())
        async def edit_nick(*, nick, reason):
            self.member.nick = nick
            return self.member
        self.member.edit = AsyncMock(side_effect=edit_nick)
        self.perms = N(view_channel=True, read_message_history=True, send_messages=True, embed_links=True)
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.guild = self.guild
        self.channel.permissions_for.return_value = self.perms
        self.guild.get_channel = {LOG: self.channel}.get
        self.records = [record(member=4040, name='타인 정보'), record(author=8, name='위조 기록'),
                        record(), record(name='더옛날 이름')]
        self.original = list(self.records)
        async def history(*, limit, oldest_first):
            self.assertIsNone(limit)
            self.assertFalse(oldest_first)
            for msg in self.records:
                yield msg
        async def send(*, embed, silent, allowed_mentions):
            await asyncio.sleep(0)  # Surface a missing per-member serialization boundary.
            self.assertTrue(silent)
            self.assertEqual(allowed_mentions.to_dict(), {'parse': []})
            msg = N(author=N(id=BOT), embeds=[embed])
            self.records.insert(0, msg)
            return msg
        self.channel.history = Mock(side_effect=history)
        self.channel.send = AsyncMock(side_effect=send)

    async def asyncTearDown(self):
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()
        for msg in self.original:
            msg.edit.assert_not_awaited()

    def interaction(self):
        return N(guild=self.guild, guild_id=GUILD, user=self.member, response=AsyncMock(),
                 edit_original_response=AsyncMock())

    async def open(self):
        it = self.interaction()
        await mc.open_change(it, GUILD, LOG)
        return it.response.send_modal.await_args.args[0]

    async def submit(self, modal, name=NEW, sync=False):
        it = self.interaction()
        modal.character_name._value = name
        modal.sync_nick._value = sync
        await modal.on_submit(it)
        it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        kwargs = it.edit_original_response.await_args.kwargs
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})
        return kwargs['content']

    async def test_private_modal_shape_and_no_history_scan_before_open(self):
        modal = await self.open()
        fields = [entry['component'] for entry in modal.to_components()]
        self.assertEqual([f['type'] for f in fields], [4, 23])
        self.assertEqual(fields[0]['max_length'], 64)
        self.assertTrue(fields[0]['required'])
        self.assertFalse(modal.sync_nick.default)
        self.channel.history.assert_not_called()

    async def test_append_self_only_latest_exact_faction_reader_and_private_receipt(self):
        modal = await self.open()
        with patch('forever_character.ForeverAPI.lookup', side_effect=AssertionError('private profiles need no lookup')):
            result = await self.submit(modal, unicodedata.normalize('NFD', ' 새   이름 '))
        self.assertIn(f'이전 캐릭터명: {OLD}', result)
        self.assertIn(f'현재 캐릭터명: {NEW}', result)
        self.assertNotIn('타인', result)
        self.channel.send.assert_awaited_once()
        fields = {f.name: f.value for f in self.records[0].embeds[0].fields}
        self.assertEqual(fields, {'신청자 계정': f'<@{ME}>', '진영': FACTION, '캐릭터명': NEW, '이전 캐릭터명': OLD})
        self.assertEqual(await guild_applications.latest_profile(self.channel, BOT, ME), (FACTION, NEW))
        self.assertEqual(self.records[1:], self.original)
        self.member.edit.assert_not_awaited()

    async def test_never_uses_another_account_or_another_bots_record(self):
        self.records = self.records[:2]
        result = await self.submit(await self.open(), sync=True)
        self.assertIn('본인의 등업 기록이 없습니다', result)
        self.assertNotIn('타인', result)
        self.channel.send.assert_not_awaited()
        self.member.edit.assert_not_awaited()

    async def test_wrong_open_scope_and_missing_log_fail_privately(self):
        for gid, lid in [(999, LOG), (GUILD, 1), (GUILD, None)]:
            with self.subTest(gid=gid, lid=lid):
                it = self.interaction()
                await mc.open_change(it, gid, lid)
                self.assertTrue(it.response.send_message.await_args.kwargs['ephemeral'])
                it.response.send_modal.assert_not_awaited()
        self.channel.history.assert_not_called()

    async def test_submit_rechecks_member_and_guild_before_any_read(self):
        modal = await self.open()
        for field, value in [('user', N(id=4040, guild=self.guild)), ('guild_id', 3), ('guild', None),
                             ('user', N(id=ME, guild=N(id=3)))]:
            it = self.interaction()
            setattr(it, field, value)
            await modal.on_submit(it)
            self.assertTrue(it.response.send_message.await_args.kwargs['ephemeral'])
            it.response.defer.assert_not_awaited()
        self.channel.history.assert_not_called()
        self.channel.send.assert_not_awaited()

    async def test_invalid_names_and_limit_do_not_touch_records(self):
        modal = await self.open()
        for name in ['단일이름', '가 나 다', '가-나 다', '가 @everyone', 'a' * 63 + ' B']:
            await self.submit(modal, name, sync=True)
        self.channel.history.assert_not_called()
        self.member.edit.assert_not_awaited()

    async def test_same_name_no_write_even_if_write_permission_missing(self):
        self.perms.send_messages = False
        result = await self.submit(await self.open(), '기존-이름')
        self.assertIn('이미 같은', result)
        self.member.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_opt_in_nickname_failure_then_same_name_retry_writes_only_nickname(self):
        real_edit = self.member.edit.side_effect
        self.member.edit.side_effect = discord.Forbidden(N(status=403, reason='Forbidden'), 'no')
        result = await self.submit(await self.open(), sync=True)
        self.assertIn('변경을 기록했습니다', result)
        self.assertIn('닉네임 변경을 확인하지 못했습니다', result)
        self.assertIn(OLD, result)
        self.assertIn(NEW, result)
        self.member.edit.side_effect = real_edit
        result = await self.submit(await self.open(), sync=True)
        self.assertIn('새 로그를 작성하지 않았습니다', result)
        self.assertIn('닉네임도 변경했습니다', result)
        self.assertEqual(self.member.nick, NEW)
        self.channel.send.assert_awaited_once()
        await self.submit(await self.open(), sync=True)
        self.assertEqual(self.member.edit.await_count, 2)

    async def test_too_long_for_nick_keeps_unabridged_character(self):
        name = '가' * 62 + ' 나'
        result = await self.submit(await self.open(), name, sync=True)
        self.assertIn(name, result)
        self.assertIn('32자', result)
        self.assertEqual(await guild_applications.latest_profile(self.channel, BOT, ME), (FACTION, name))
        self.member.edit.assert_not_awaited()

    async def test_permission_and_owner_hierarchy_skip_nick(self):
        await self.submit(await self.open())
        for obj, field, denied in [(self.guild.me.guild_permissions, 'manage_nicknames', False),
                                   (self.guild, 'owner_id', ME), (self.member, 'top_role', 10)]:
            with patch.object(obj, field, denied):
                result = await self.submit(await self.open(), sync=True)
                self.assertIn('닉네임은 변경하지 않았습니다', result)
        self.member.edit.assert_not_awaited()
        self.channel.send.assert_awaited_once()

    async def test_recheck_log_permissions_read_failure_and_send_failure(self):
        modal = await self.open()
        for perm in ['view_channel', 'read_message_history', 'send_messages', 'embed_links']:
            with patch.object(self.perms, perm, False):
                result = await self.submit(modal, sync=True)
                self.assertNotIn('기록했습니다', result)
        with patch.object(self.guild, 'get_channel', return_value=None):
            self.assertIn('로그를 읽을 수 없습니다', await self.submit(modal, sync=True))
        with patch.object(self.channel, 'history', side_effect=TimeoutError):
            self.assertIn('기록을 확인하지 못했습니다', await self.submit(modal, sync=True))
        self.channel.send.assert_not_awaited()
        self.channel.send.side_effect = discord.Forbidden(N(status=403, reason='Forbidden'), 'no')
        result = await self.submit(modal, sync=True)
        self.assertIn('저장을 확인하지 못했습니다', result)
        self.assertNotIn('기록했습니다', result)
        self.member.edit.assert_not_awaited()

    async def test_concurrent_forms_do_not_duplicate_and_obsolete_form_cannot_sync(self):
        first, second = await self.open(), await self.open()
        results = await asyncio.gather(self.submit(first), self.submit(second))
        self.assertEqual(sum('기록했습니다' in r for r in results), 1)
        self.channel.send.assert_awaited_once()
        newer = '더새 이름'
        await self.submit(await self.open(), newer)
        for obsolete in (first, second):
            result = await self.submit(obsolete, NEW, sync=True)
            self.assertIn(newer, result)
            self.assertIn('다시 열어', result)
        self.assertEqual(self.channel.send.await_count, 2)
        self.member.edit.assert_not_awaited()

    async def test_replayed_form_cannot_overwrite_a_new_external_registration(self):
        modal = await self.open()
        await self.submit(modal)
        self.records.insert(0, record(name='다른 이름'))
        result = await self.submit(modal, sync=True)
        self.assertIn('현재 캐릭터명: 다른 이름', result)
        self.channel.send.assert_awaited_once()
        self.member.edit.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()

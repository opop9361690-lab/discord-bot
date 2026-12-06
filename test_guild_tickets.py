"""Offline workflow tests; real discord.py UI/permissions, a simulated Discord transport."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
import guild_tickets as w
from ticket_store import make_embed, read_state, read_profile, ticket_topic


class Member:
    def __init__(self, uid, name, roles=()):
        self.id, self.display_name, self.roles = uid, name, roles


class Workflow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = patch('guild_tickets.time.time', return_value=500000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.role = Member(8, 'streamer')
        self.user = Member(23, ' 나  @everyone/신청 ')
        self.first = Member(24, '방송인1', [self.role])
        self.second = Member(25, '방송인2', [self.role])
        self.guild = N(id=10, default_role=Member(10, '@everyone'), me=Member(5, 'bot'),
                       get_role={8:self.role}.get)
        self.cat = Mock(spec=discord.CategoryChannel, id=12, guild=self.guild)
        self.cat.permissions_for.return_value = discord.Permissions.all()
        self.channels = {12:self.cat}
        self.server_messages = {}
        self.extra_rows = []
        self.http = N(get_all_guild_channels=AsyncMock(side_effect=self.raw_channels))
        self.guild._state = N(http=self.http)
        self.guild.fetch_channel = AsyncMock(side_effect=self.fetch_channel)
        self.guild.create_text_channel = AsyncMock(side_effect=self.create)
        self.feature = N(bot=N(user=self.guild.me, get_guild=lambda _: self.guild),
                         guild_id=10, role_id=8, signup=AsyncMock(return_value=('호드', '푸른 달빛')))
        self.tickets = w.Tickets(self.feature, 12)

    def raw_channels(self, gid):
        self.assertEqual(gid, self.guild.id)
        return self.extra_rows + [
            {'id': str(c.id), 'type': 4} if c is self.cat else
            {'id': str(c.id), 'type': c.type.value, 'parent_id': str(c.category_id), 'topic': c.topic}
            for c in self.channels.values()]

    def fetch_channel(self, cid):
        if cid not in self.channels:
            raise discord.NotFound(N(status=404, reason='Not Found'), 'unknown channel')
        return self.channels[cid]

    def interaction(self, user, cid=98, mid=None):
        return N(user=user, guild_id=10, guild=self.guild, channel_id=cid,
                 message=N(id=mid) if mid else None, response=AsyncMock(),
                 edit_original_response=AsyncMock(), followup=AsyncMock())

    async def create(self, name, *, category, topic, overwrites, reason):
        ch = Mock(spec=discord.TextChannel, type=discord.ChannelType.text, guild=self.guild,
                  category_id=category.id, topic=topic, overwrites=overwrites, id=len(self.channels)+100,
                  created_at=datetime.fromtimestamp(500000, timezone.utc))
        self.channels[ch.id] = ch
        async def send(**kwargs):
            msg = N(id=ch.id+900, guild=self.guild, channel=ch, author=self.guild.me, embeds=[kwargs['embed']])
            async def edit(*, embed, allowed_mentions):
                msg.embeds = [embed]
            msg.edit = AsyncMock(side_effect=edit)
            self.server_messages[ch.id] = msg
            return msg
        async def history(*, limit, oldest_first):
            self.assertTrue(oldest_first)
            if ch.id in self.server_messages:
                yield self.server_messages[ch.id]
        ch.history = history
        ch.send = AsyncMock(side_effect=send)
        ch.delete = AsyncMock(side_effect=lambda **_: self.channels.pop(ch.id, None))
        return ch

    async def opened(self):
        await self.tickets.open(self.interaction(self.user))
        ch = self.channels[101]
        return ch, self.server_messages[ch.id]

    def state(self, msg):
        return read_state(msg, 5, 10, 12)

    def armory_api(self, **overrides):
        self.feature.api = N(lookup=AsyncMock(return_value={
            'name':'푸른', 'surname':'달빛', 'level':60,
            'race':{'name':'언데드'}, 'character_class':{'name':'성기사'},
            'guild':{'name':'길드별'}, 'equipped_item_level':72,
            'equipment':'비공개 장비', 'last_login_timestamp':'공개하지 말 것', **overrides}))
        return self.feature.api.lookup

    async def test_private_application_includes_verified_character_without_inventory_or_invite(self):
        lookup = self.armory_api()
        ch, msg = await self.opened()
        lookup.assert_awaited_once_with('푸른 달빛')
        card = w.read_character_card(msg)
        for value in ['레벨: 60', '직업: 성기사', '종족: 언데드', '현재 길드: 길드별', '착용 아이템 레벨: 72',
                      '[전투정보실에서 보기](https://worldofwarcraft.blizzard.com/ko-kr/forever/kr/armory/character/']:
            self.assertIn(value, card)
        for secret in ['/ginvite','비공개 장비','공개하지 말 것']:
            self.assertNotIn(secret, str(msg.embeds[0].to_dict()))
        self.assertTrue(ch.send.await_args.kwargs['silent'])
        self.assertEqual(ch.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse':[]})
        self.assertEqual(self.state(msg).owner, self.user.id)
        await self.tickets.action(self.interaction(self.user,ch.id,msg.id), invite=False)
        self.tickets = w.Tickets(self.feature,12)
        await self.tickets.action(self.interaction(self.first,ch.id,msg.id), invite=True)
        self.assertEqual(w.read_character_card(msg), card)
        self.assertEqual(self.state(msg).claimant,self.first.id)

    async def test_legacy_reapply_upgrades_same_header_once_without_notification(self):
        lookup = self.armory_api()
        ch, msg = await self.opened()
        original = self.state(msg)
        msg.embeds = [make_embed(ch.id,10,original,read_profile(msg))]
        expected_id = msg.id
        self.tickets = w.Tickets(self.feature,12)
        for _ in range(2):
            it = self.interaction(self.user)
            await self.tickets.open(it)
            self.assertIn('<#101>',it.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.state(msg),original)
        self.assertEqual(msg.id,expected_id)
        self.assertEqual(lookup.await_count,2)
        self.assertIn('직업: 성기사',w.read_character_card(msg))
        msg.edit.assert_awaited_once()
        self.assertEqual(msg.edit.await_args.kwargs['allowed_mentions'].to_dict(),{'parse':[]})
        ch.send.assert_awaited_once()
        self.guild.create_text_channel.assert_awaited_once()

    async def test_profile_offline_or_absent_fields_never_block_intake_and_can_retry(self):
        lookup = self.armory_api(level=None,guild={},equipped_item_level=False)
        lookup.side_effect = w.LookupProblem('공개 프로필 없음')
        ch,msg = await self.opened()
        self.assertIn(w.NO_CHARACTER,w.read_character_card(msg))
        self.assertIn('/armory?q=',w.read_character_card(msg))
        self.assertNotIn('/armory/character/',w.read_character_card(msg))
        lookup.side_effect = None
        await self.tickets.open(self.interaction(self.user))
        refreshed = w.read_character_card(msg)
        for missing in ['레벨:', '착용 아이템 레벨:', '현재 길드:', w.NO_CHARACTER]:
            self.assertNotIn(missing,refreshed)
        self.assertIn('직업: 성기사',refreshed)
        ch.send.assert_awaited_once()

    async def test_legacy_refresh_edit_failure_keeps_existing_link(self):
        ch,msg = await self.opened()
        msg.embeds = [make_embed(ch.id,10,self.state(msg),('호드','푸른 달빛'))]
        msg.edit.side_effect = OSError('failed')
        self.armory_api()
        it = self.interaction(self.user)
        await self.tickets.open(it)
        self.assertIn('<#101>',it.edit_original_response.await_args.kwargs['content'])
        self.assertIsNone(w.read_character_card(msg))
        ch.send.assert_awaited_once()
        ch.delete.assert_not_awaited()

    async def test_legacy_refresh_refuses_if_acl_changed_during_api(self):
        ch,msg = await self.opened()
        msg.embeds = [make_embed(ch.id,10,self.state(msg),('호드','푸른 달빛'))]
        async def changed(name):
            ch.overwrites[Member(77,'외부')] = discord.PermissionOverwrite(view_channel=True)
            return {'name':'푸른','level':60}
        self.armory_api().side_effect = changed
        it = self.interaction(self.user)
        await self.tickets.open(it)
        self.assertEqual(it.edit_original_response.await_args.kwargs['content'],w.ERROR)
        msg.edit.assert_not_awaited()

    async def test_racing_opens_and_restart_return_link_without_public_message(self):
        a, b = self.interaction(self.user), self.interaction(self.user)
        await asyncio.gather(self.tickets.open(a), self.tickets.open(b))
        self.tickets = w.Tickets(self.feature, 12)
        c = self.interaction(self.user)
        await self.tickets.open(c)
        for it in (a,b,c):
            it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            self.assertIn('<#101>', it.edit_original_response.await_args.kwargs['content'])
        self.guild.create_text_channel.assert_awaited_once()
        self.feature.signup.assert_awaited_once()
        ch = self.channels[101]
        self.assertIs(ch.overwrites[self.guild.default_role].view_channel, False)
        self.assertEqual({target.id for target, p in ch.overwrites.items() if p.view_channel}, {5,8,23})
        self.assertEqual(ch.topic, ticket_topic(23))
        opts = ch.send.await_args.kwargs
        self.assertTrue(opts['silent'] and opts['view'].is_persistent())
        self.assertEqual(opts['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual([b.custom_id for b in opts['view'].children], [w.INVITE,w.EXTEND])
        self.assertEqual(read_profile(opts['embed']), ('호드','푸른 달빛'))
        self.assertEqual(self.state(self.server_messages[101]).expires, 500000+48*3600)

    async def test_no_creation_when_permission_or_category_invalid(self):
        self.cat.permissions_for.return_value.manage_roles = False
        await self.tickets.open(self.interaction(self.user))
        self.channels.pop(12)
        await self.tickets.open(self.interaction(self.user))
        self.guild.create_text_channel.assert_not_awaited()

    async def test_header_send_failure_leaves_only_private_orphan_no_duplicate_or_deletion(self):
        async def broken(*args, **kwargs):
            ch = await self.create(*args, **kwargs)
            ch.send.side_effect = OSError('disconnect')
            return ch
        self.guild.create_text_channel.side_effect = broken
        with self.assertLogs(w.log, level='ERROR'):
            await self.tickets.open(self.interaction(self.user))
        await self.tickets.open(self.interaction(self.user))
        await self.tickets.sweep()
        self.guild.create_text_channel.assert_awaited_once()
        self.channels[101].delete.assert_not_awaited()

    async def test_only_first_successful_display_claims_without_overwriting_profile(self):
        ch, msg = await self.opened()
        us = [self.interaction(member, ch.id, msg.id) for member in (self.first,self.second)]
        await asyncio.gather(*(self.tickets.action(it, invite=True) for it in us))
        again = self.interaction(self.first,ch.id,msg.id)
        await self.tickets.action(again, invite=True)
        for it in (us[0], again):
            self.assertIn('```\n/ginvite 푸른 달빛\n```', it.edit_original_response.await_args.kwargs['content'])
            it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertNotIn('/ginvite', us[1].edit_original_response.await_args.kwargs['content'])
        self.assertIn('방송인1님이 초대 중', us[1].edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.state(msg).claimant, 24)
        self.assertEqual(read_profile(msg), ('호드','푸른 달빛'))
        msg.edit.assert_awaited_once()
        self.assertNotIn('/ginvite', str(msg.embeds[0].to_dict()))

    async def test_denied_failed_delivery_and_missing_name_never_claim(self):
        ch, msg = await self.opened()
        it = self.interaction(self.user, ch.id, msg.id)
        await self.tickets.action(it, invite=True)
        it.response.send_message.assert_awaited_once()
        it = self.interaction(self.first, ch.id, msg.id+1)
        await self.tickets.action(it, invite=True)
        self.assertNotIn('/ginvite', it.edit_original_response.await_args.kwargs['content'])
        it = self.interaction(self.first, ch.id, msg.id)
        it.edit_original_response.side_effect = [OSError('offline'), None]
        with self.assertLogs(w.log, level='ERROR'):
            await self.tickets.action(it, invite=True)
        msg.embeds = [make_embed(ch.id,10,self.state(msg),None)]
        for data in (None, ('호드', '악의\n/ginvite 이름'), ('호드','단일이름')):
            self.feature.signup.return_value = data
            it = self.interaction(self.first,ch.id,msg.id)
            await self.tickets.action(it, invite=True)
            self.assertNotIn('/ginvite', it.edit_original_response.await_args.kwargs['content'])
        msg.edit.assert_not_awaited()

    async def test_authorized_extension_only_and_sweep_rereads_under_same_lock(self):
        ch, msg = await self.opened()
        start = self.state(msg).expires
        self.now.return_value = start - 2
        outsider = self.interaction(Member(1001,'외부'), ch.id, msg.id)
        await self.tickets.action(outsider, invite=False)
        msg.edit.assert_not_awaited()
        entered, resume = asyncio.Event(), asyncio.Event()
        async def delayed_edit(*, embed, **kwargs):
            entered.set()
            await resume.wait()
            msg.embeds = [embed]
        msg.edit.side_effect = delayed_edit
        it = self.interaction(self.user,ch.id,msg.id)
        extending = asyncio.create_task(self.tickets.action(it, invite=False))
        await entered.wait()
        self.now.return_value = start + 1
        sweeping = asyncio.create_task(self.tickets.sweep())
        await asyncio.sleep(0)
        ch.delete.assert_not_awaited()
        resume.set()
        await asyncio.gather(extending, sweeping)
        await self.tickets.action(self.interaction(self.first,ch.id,msg.id), invite=False)
        self.assertEqual(self.state(msg).expires, start+86400)
        msg.edit.assert_awaited_once()
        ch.delete.assert_not_awaited()
        self.now.return_value = start+86400
        await self.tickets.sweep()
        ch.delete.assert_awaited_once()

    async def test_cleanup_refuses_relocated_spoofed_or_exposed_channel(self):
        ch, msg = await self.opened()
        self.now.return_value = self.state(msg).expires
        msg.author = self.first
        await self.tickets.sweep()
        msg.author = self.guild.me
        ch.category_id = 9000
        await self.tickets.sweep()
        ch.category_id = 12
        ch.overwrites[Member(222,'other')] = discord.PermissionOverwrite(view_channel=True)
        await self.tickets.sweep()
        ch.delete.assert_not_awaited()

    async def test_claim_write_error_retried_before_second_streamer_can_see_command(self):
        ch, msg = await self.opened()
        normal_edit = msg.edit.side_effect
        msg.edit.side_effect = OSError('offline')
        first = self.interaction(self.first,ch.id,msg.id)
        with self.assertLogs(w.log, level='ERROR'):
            await self.tickets.action(first, invite=True)
        self.assertIn('/ginvite', first.edit_original_response.await_args.kwargs['content'])
        self.assertTrue(first.followup.send.await_args.kwargs['ephemeral'])
        msg.edit.side_effect = normal_edit
        second = self.interaction(self.second,ch.id,msg.id)
        await self.tickets.action(second, invite=True)
        self.assertNotIn('/ginvite', second.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.state(msg).claimant, self.first.id)

    async def test_chat_race_and_ambiguous_controls(self):
        ch, msg = await self.opened()
        messages = [N(author=self.user, guild=self.guild, channel=ch, embeds=[]), msg]
        async def history(**kwargs):
            for item in messages:
                yield item
        ch.history = history
        it = self.interaction(self.user,ch.id,msg.id)
        await self.tickets.action(it, invite=False)
        msg.edit.assert_awaited_once()
        messages.append(msg)
        self.now.return_value = self.state(msg).expires
        await self.tickets.sweep()
        ch.delete.assert_not_awaited()
        messages.pop()
        ch.overwrites.pop(self.user)  # departed member, channel is still private
        await self.tickets.sweep()
        ch.delete.assert_awaited_once()

    async def test_signup_unavailable_still_opens_private_ticket(self):
        self.feature.signup.side_effect = w.LookupProblem('기록을 읽을 수 없습니다.')
        _, msg = await self.opened()
        self.assertIsNone(read_profile(msg))

    async def test_ready_registers_only_one_sweeper(self):
        loop = self.tickets.sweep
        with patch.object(loop, 'is_running', side_effect=[False,True]), patch.object(loop,'start') as start:
            await self.tickets.ready()
            await self.tickets.ready()
            start.assert_called_once()

    async def test_type20_actual_discord_parser_and_real_ticket_workflow(self):
        self.extra_rows = [
            {'id':'500', 'type':20, 'parent_id':'12', 'topic':ticket_topic(23)},
            {'id':'501', 'type':0, 'parent_id':'99', 'topic':ticket_topic(23)},
            {'id':'502', 'type':0, 'parent_id':'12', 'topic':'unrelated'}]
        # Reproduce the exact production failure with discord.py's own decoder.
        with self.assertRaisesRegex(discord.InvalidData, 'Unknown channel type 20'):
            await discord.Guild.fetch_channels(self.guild)
        a, b = self.interaction(self.user), self.interaction(self.user)
        await self.tickets.open(a)
        self.tickets = w.Tickets(self.feature, 12)
        await self.tickets.open(b)
        self.assertIn('내 비공개 길드 신청방: <#101>', a.edit_original_response.await_args.kwargs['content'])
        self.assertIn('이미 열려 있는 내 신청방: <#101>', b.edit_original_response.await_args.kwargs['content'])
        self.guild.create_text_channel.assert_awaited_once()
        ch, msg = self.channels[101], self.server_messages[101]
        self.assertTrue(ch.send.await_args.kwargs['silent'])
        self.assertEqual(ch.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.now.return_value = self.state(msg).expires
        await self.tickets.sweep()
        ch.delete.assert_awaited_once()
        self.assertTrue(all(call.args[0] in (12,101) for call in self.guild.fetch_channel.await_args_list))

    async def test_failed_inventory_closes_privately_without_create_or_expiry(self):
        ch, msg = await self.opened()
        self.now.return_value = self.state(msg).expires
        self.http.get_all_guild_channels.side_effect = discord.Forbidden(N(status=403, reason='Forbidden'),'denied')
        it = self.interaction(self.user)
        with self.assertLogs(w.log, level='ERROR'):
            await self.tickets.open(it)
            await self.tickets.sweep()
        it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(it.edit_original_response.await_args.kwargs['content'], w.ERROR)
        self.guild.create_text_channel.assert_awaited_once()
        ch.delete.assert_not_awaited()

    async def test_bad_inventory_and_unreadable_candidate_fail_closed(self):
        cat = {'id':'12', 'type':4}
        for rows in (None, [], [cat,cat], [{'id':'55'}], [{'id':'bad','type':0,'parent_id':'12','topic':ticket_topic(23)}],
                     [{'id':'55','type':0,'topic':ticket_topic(23)}],
                     [cat,{'id':'55','type':0,'parent_id':'abc','topic':ticket_topic(23)}],
                     [cat,{'id':'55','type':0,'parent_id':'12','topic':ticket_topic(23)}]):
            self.http.get_all_guild_channels.side_effect = None
            self.http.get_all_guild_channels.return_value = rows
            it = self.interaction(self.user)
            with self.assertLogs(w.log, level='ERROR'):
                await self.tickets.open(it)
            self.assertEqual(it.edit_original_response.await_args.kwargs['content'],w.ERROR)
        self.guild.create_text_channel.assert_not_awaited()

    async def test_ambiguous_owner_is_not_reprovisioned_or_deleted(self):
        ch, msg = await self.opened()
        self.now.return_value = self.state(msg).expires
        self.extra_rows = [{'id':'199', 'type':0, 'parent_id':'12', 'topic':ticket_topic(23)}]
        it = self.interaction(self.user)
        await self.tickets.open(it)
        self.assertEqual(it.edit_original_response.await_args.kwargs['content'], w.ERROR)
        with self.assertLogs(w.log, level='WARNING'):
            await self.tickets.sweep()
        self.guild.create_text_channel.assert_awaited_once()
        ch.delete.assert_not_awaited()

    async def test_invalid_target_data_is_handled_on_open_action_and_sweep(self):
        ch, msg = await self.opened()
        self.now.return_value = self.state(msg).expires
        self.guild.fetch_channel.side_effect = lambda cid: self.cat if cid == 12 else self.bad_target()
        a, b = self.interaction(self.user), self.interaction(self.user, ch.id, msg.id)
        with self.assertLogs(w.log, level='ERROR'):
            await self.tickets.open(a)
            await self.tickets.action(b, invite=False)
            await self.tickets.sweep()
        for it in (a,b):
            self.assertEqual(it.edit_original_response.await_args.kwargs['content'], w.ERROR)
        ch.delete.assert_not_awaited()
        self.guild.create_text_channel.assert_awaited_once()

    @staticmethod
    def bad_target():
        raise discord.InvalidData('unreadable candidate')

    def test_name_safety(self):
        self.assertEqual(w.channel_name('!!!', 23), '길드신청-23')
        self.assertEqual(w.channel_name(' 한 글/로 @a ',23), '길드신청-한-글-로-a')
        self.assertEqual(w.command_name(' 푸른  달빛 '), '푸른  달빛')
        self.assertEqual(w.command_name("Pröud-Wrynn"), 'Pröud-Wrynn')
        self.assertEqual(w.command_name("Asha D’Avalon"), 'Asha D’Avalon')
        self.assertIsNone(w.command_name('푸른\n달빛'))
        self.assertIsNone(w.command_name('x `kick`'))


if __name__ == '__main__':
    unittest.main(verbosity=2)

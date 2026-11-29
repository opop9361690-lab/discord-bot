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
        self.guild.fetch_channels = AsyncMock(side_effect=lambda: list(self.channels.values()))
        self.guild.fetch_channel = AsyncMock(side_effect=self.channels.__getitem__)
        self.guild.create_text_channel = AsyncMock(side_effect=self.create)
        self.feature = N(bot=N(user=self.guild.me, get_guild=lambda _: self.guild),
                         guild_id=10, role_id=8, signup=AsyncMock(return_value=('호드', '푸른 달빛')))
        self.tickets = w.Tickets(self.feature, 12)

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

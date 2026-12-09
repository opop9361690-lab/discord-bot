"""Offline controller/renderer contracts. No Discord, R2 or HTTP connections."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from html.parser import HTMLParser
import os
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord import app_commands

import raid_html
import raid_open
import raid_rooms


class Document(HTMLParser):
    def __init__(self, data):
        super().__init__()
        self.nodes, self.text = [], []
        self.feed(data.decode('utf-8'))
        self.close()

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)


def msg(mid, author, content, *, ref=None, attachments=(), webhook=None):
    return Obj(id=mid, author=author, content=content, attachments=attachments,
               reference=ref, webhook_id=webhook,
               created_at=datetime(2026, 12, 8, 18, 4, 5, tzinfo=timezone.utc))


class Transcript(unittest.TestCase):
    def test_inert_escaped_markup_reply_and_offline_attachments(self):
        name = '<img src=x onerror=alert(1)>'
        body = '<script>alert(2)</script> https://example.invalid/chat?x=1&y=2'
        filename = '<iframe src=x>.png'
        human = Obj(display_name=name, bot=False)
        original = msg(100, human, body, attachments=[Obj(filename=filename, url='https://private.invalid/file')])
        reply = msg(101, human, '답장', ref=Obj(message_id=100))
        data = raid_html.render(1, [original, reply])
        doc = Document(data)
        text = ''.join(doc.text)
        self.assertGreaterEqual(text.count(body), 2)  # original and reply preview
        self.assertIn(name, text)
        self.assertIn(filename, text)
        self.assertIn('2026-12-09 03:04:05', doc.text)
        self.assertNotIn(b'private.invalid', data)
        for tag, attrs in doc.nodes:
            self.assertNotIn(tag, {'a', 'script', 'iframe', 'img', 'link', 'object', 'embed', 'form', 'svg', 'audio', 'video'})
            self.assertTrue(all(not k.startswith('on') and k not in {'src', 'href', 'srcdoc', 'action'} for k in attrs))
        self.assertTrue(any(tag == 'meta' and attrs.get('http-equiv', '').lower() == 'content-security-policy'
                            and "default-src 'none'" in attrs.get('content', '') for tag, attrs in doc.nodes))

    def test_deleted_reply_cache_and_nonhuman_content_never_leak(self):
        human = Obj(display_name='writer', bot=False)
        deleted = msg(10, human, 'DELETED-BODY-SECRET')
        reply = msg(11, human, '남은 메시지', ref=Obj(message_id=10, resolved=deleted, cached_message=deleted))
        bot = msg(12, Obj(display_name='bot', bot=True), 'BOT-ONLY')
        hook = msg(13, human, 'WEBHOOK-ONLY', webhook=99)
        data = raid_html.render(7, [reply, bot, hook]).decode()
        for secret in (deleted.content, bot.content, hook.content):
            self.assertNotIn(secret, data)
        self.assertIn('원본 없음', data); self.assertIn('남은 메시지', data)


class Controller(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        g = self.g = Mock(spec=discord.Guild); g.id = 1000
        def role(i, pos, managed=False):
            return discord.Role(guild=g, state=Mock(), data={'id': str(i), 'name': str(i), 'position': pos,
                                                           'permissions': '0', 'managed': managed})
        self.everyone = role(g.id, 0); self.low = role(21, 1); self.viewer = role(22, 2)
        self.high = role(23, 3); self.managed = role(24, 4, True)
        g.default_role = self.everyone; g.roles = [self.everyone,self.low,self.viewer,self.high,self.managed]
        g.get_role.side_effect = lambda i: next((r for r in g.roles if r.id == i), None)
        g.me = Mock(spec=discord.Member); g.me.id = 88
        self.bot = Mock(); self.bot.user.id = 88
        self.c = raid_rooms.Rooms(self.bot, g.id, self.viewer.id)
        self.c.ready = True; self.c.store = Mock(save=AsyncMock()); self.c.state = {'next': 1, 'rooms': {}}
        self.anchor = self.channel(discord.CategoryChannel, raid_rooms.RAID_ANCHOR, 'anchor')
        self.staff = self.channel(discord.CategoryChannel, raid_rooms.STAFF_CATEGORY, 'staff')
        self.cat = self.channel(discord.CategoryChannel, 201, '공대채팅'); self.cat.move = AsyncMock()
        self.panel = self.channel(discord.TextChannel, 202, '공대채팅개설', self.cat.id)
        self.archive = self.channel(discord.TextChannel, 203, '공대채팅개설log', self.staff.id)
        self.c.category_id, self.c.panel_id, self.c.archive_id = self.cat.id, self.panel.id, self.archive.id
        self.channels = {c.id:c for c in (self.anchor,self.staff,self.cat,self.panel,self.archive)}
        g.get_channel.side_effect = self.channels.get
        async def fetch(i):
            if i not in self.channels:
                raise discord.NotFound(Obj(status=404, reason='Not Found'), 'Unknown Channel')
            return self.channels[i]
        g.fetch_channel = AsyncMock(side_effect=fetch); g.channels = [self.anchor, self.staff]
        self.staff.overwrites = {self.everyone: discord.PermissionOverwrite(view_channel=False)}
        for ch in (self.cat, self.panel):
            ch.overwrites = {self.everyone: discord.PermissionOverwrite(view_channel=False),
                             self.viewer: discord.PermissionOverwrite(view_channel=True, send_messages=ch is self.cat)}
        self.archive.permissions_synced = True
        self.archive.permissions_for.return_value = discord.Permissions.all()
        g.create_category = AsyncMock(return_value=self.cat)
        async def create_text(name, **kwargs):
            return self.panel if kwargs['category'] is self.cat else self.archive
        g.create_text_channel = AsyncMock(side_effect=create_text)

    def channel(self, kind, i, name, parent=None):
        c = Mock(spec=kind); c.id = i; c.name = name; c.guild = self.g; c.category_id = parent
        c.type = discord.ChannelType.text if kind is discord.TextChannel else discord.ChannelType.category
        c.overwrites = {}; c.overwrites_for.side_effect = lambda target: c.overwrites.get(target, discord.PermissionOverwrite())
        return c

    def member(self, role, uid=31, *, bot=False, admin=False):
        return Obj(id=uid, guild=self.g, roles=[self.everyone, role], bot=bot,
                   guild_permissions=discord.Permissions(administrator=admin))

    def event(self, role=None, *, cid=301, author_id=42):
        return Obj(guild=self.g, author=self.member(role or self.viewer, author_id), webhook_id=None,
                   channel=Obj(category_id=self.cat.id, id=cid, topic='raid-room:1 | notice'), content='deleted later')

    def room(self, cid=301, status='opening'):
        r = {'num':1,'owner':31,'status':status,'channel':cid,'members':[31],'created':1,'closed':0,'sent':[],'record':0}
        self.c.state['rooms']['1'] = r
        return r

    def remembered(self):
        self.c.state['layout'] = dict(category=self.cat.id,panel=self.panel.id,archive=self.archive.id,positioned=True,notice=206)

    async def test_role_threshold_and_denial_defaults(self):
        self.assertEqual(set(raid_rooms.allowed_roles(self.g, self.viewer)), {self.viewer,self.high})
        for role, ok in ((self.low,False),(self.managed,False),(self.viewer,True),(self.high,True)):
            self.assertEqual(self.c.permitted(self.member(role)), ok)
        self.assertTrue(self.c.permitted(self.member(self.low, admin=True)))
        stranger = self.member(self.high); stranger.guild = Obj(id=999)
        self.assertFalse(self.c.permitted(stranger))
        self.c.ready = False
        self.assertFalse(self.c.permitted(self.member(self.high)))
        self.c.ready = True
        self.g.get_role.side_effect = lambda i: None
        self.assertFalse(self.c.permitted(self.member(self.high)))

    async def test_new_permissions_panel_readonly_and_archive_inherits(self):
        self.c.state['layout'] = {'notice':206}  # no notice I/O needed
        await self.c.setup_layout(self.g)
        category_rules = self.g.create_category.await_args.kwargs['overwrites']
        panel_call, archive_call = self.g.create_text_channel.await_args_list
        panel_rules = panel_call.kwargs['overwrites']
        for rules in (category_rules, panel_rules):
            self.assertIs(rules[self.everyone].view_channel, False)
            self.assertNotIn(self.low, rules); self.assertNotIn(self.managed, rules)
            for role in (self.viewer,self.high):
                self.assertIs(rules[role].view_channel, True)
                for perm in ('manage_channels','manage_roles','manage_messages','mention_everyone','create_public_threads','create_private_threads'):
                    self.assertIsNot(getattr(rules[role], perm), True)
        self.assertIs(category_rules[self.viewer].send_messages, True)
        self.assertIs(panel_rules[self.viewer].send_messages, False)
        self.assertIs(archive_call.kwargs['category'], self.staff); self.assertNotIn('overwrites', archive_call.kwargs)
        self.assertIs(self.cat.move.await_args.kwargs['before'], self.anchor)

    async def test_missing_anchor_or_staff_parent_never_creates_anything(self):
        for ch in (self.anchor,self.staff):
            with self.subTest(missing=ch.name):
                del self.channels[ch.id]
                with self.assertRaises(RuntimeError):
                    await self.c.setup_layout(self.g)
                self.channels[ch.id] = ch
        self.g.create_category.assert_not_awaited(); self.g.create_text_channel.assert_not_awaited()

    async def test_missing_moved_or_unsynced_archive_is_not_adopted(self):
        self.remembered(); del self.channels[self.archive.id]
        with self.assertRaises(RuntimeError): await self.c.setup_layout(self.g)
        self.channels[self.archive.id] = self.archive; self.archive.category_id = self.cat.id
        with self.assertRaises(RuntimeError): await self.c.setup_layout(self.g)
        self.archive.category_id = self.staff.id; self.archive.permissions_synced = False
        with self.assertRaises(RuntimeError): await self.c.setup_layout(self.g)
        self.g.create_category.assert_not_awaited(); self.g.create_text_channel.assert_not_awaited()

    async def test_staff_category_public_override_blocks_layout(self):
        for exposed in (self.everyone,self.low,self.viewer):
            with self.subTest(role=exposed.id):
                self.staff.overwrites[exposed] = discord.PermissionOverwrite(view_channel=True)
                with self.assertRaises(RuntimeError): await self.c.setup_layout(self.g)
                self.staff.overwrites = {self.everyone:discord.PermissionOverwrite(view_channel=False)}
        self.g.create_category.assert_not_awaited(); self.g.create_text_channel.assert_not_awaited()

    async def test_open_preflight_rechecks_archive_even_after_ready(self):
        self.remembered(); del self.channels[self.archive.id]
        it = Obj(guild=self.g,channel_id=self.panel.id,user=self.member(self.viewer))
        with self.assertRaises((raid_open.OpenProblem, discord.NotFound)):
            await raid_open._open(self.c, it)
        self.assertIn(self.archive.id, [call.args[0] for call in self.g.fetch_channel.await_args_list])
        self.g.create_text_channel.assert_not_awaited()
        self.c.store.save.assert_not_awaited()

    async def test_opening_deleted_post_keeps_participant_not_content(self):
        self.room(); event = self.event(); checkpoints = []
        self.c.store.save.side_effect = lambda state: checkpoints.append(deepcopy(state))
        await self.c.on_message(event); await self.c.on_message(event)
        self.assertEqual(checkpoints[-1]['rooms']['1']['members'], [31,42])
        self.assertNotIn(event.content, str(checkpoints)); self.c.store.save.assert_awaited_once()

    async def test_opening_gateway_post_before_create_response_not_lost(self):
        room = self.room(cid=0); event = self.event()
        async with self.c.lock:
            capture = asyncio.create_task(self.c.on_message(event))
            other = asyncio.create_task(self.c.on_message(self.event(cid=999, author_id=55)))
            await asyncio.sleep(0)  # gateway dispatch precedes REST response assigning channel ID
            room['channel'] = event.channel.id
        await asyncio.wait_for(asyncio.gather(capture, other), 2)
        self.assertIn(event.author.id,room['members'])
        self.assertNotIn(55, room['members'])
        self.c.store.save.assert_awaited()

    async def test_no_bots_webhooks_outsiders_unrelated_channels_or_closed_rooms(self):
        room = self.room(); bot = self.event(); bot.author.bot = True
        hook = self.event(); hook.webhook_id = 123
        foreign = self.event(); foreign.guild = Obj(id=999)
        dm = self.event(); dm.guild = None
        different_parent = self.event(); different_parent.channel.category_id = self.staff.id
        no_parent = self.event(); no_parent.channel = Obj(id=301)
        for event in (bot,hook,foreign,dm,different_parent,no_parent,self.event(self.low),self.event(self.managed),self.event(cid=999)):
            await self.c.on_message(event)
        room['status'] = 'closed'; await self.c.on_message(self.event())
        self.assertEqual(room['members'],[31]); self.c.store.save.assert_not_awaited()

    async def test_failed_participant_checkpoint_disables_operations_then_retries(self):
        self.room(); remote = deepcopy(self.c.state); event = self.event()
        self.c.store.save.side_effect = OSError('unavailable')
        with self.assertLogs('raid_rooms',level='ERROR'): await self.c.on_message(event)
        self.assertFalse(self.c.ready); self.assertTrue(self.c.pending)
        self.c.store.load = AsyncMock(return_value=remote); self.c.store.save.side_effect = None
        self.bot.get_guild.return_value = self.g
        with patch.object(self.c, 'setup_layout', new_callable=AsyncMock), \
             patch.object(raid_rooms, 'recover_openings', new_callable=AsyncMock), \
             patch.object(raid_rooms, 'maintain', new_callable=AsyncMock):
            await self.c.upkeep()
        self.assertTrue(self.c.ready); self.assertFalse(self.c.pending)
        self.assertIn(event.author.id, self.c.store.save.await_args.args[0]['rooms']['1']['members'])


class StartupGate(unittest.IsolatedAsyncioTestCase):
    async def test_install_registers_restart_safe_unique_buttons_without_starting_network(self):
        bot = Mock(add_cog=AsyncMock())
        with patch.object(raid_rooms.tasks.Loop, 'start', autospec=True) as start:
            await raid_rooms.install(bot, 1000, 22)
        start.assert_called_once()
        bot.add_cog.assert_awaited_once()
        views = [call.args[0] for call in bot.add_view.call_args_list]
        self.assertTrue(all(v.is_persistent() for v in views))
        ids = [button.custom_id for view in views for button in view.children]
        self.assertGreaterEqual(len(ids), 4)
        self.assertEqual(len(ids), len(set(ids)))

    async def test_disabled_and_enabled_intents_and_registration(self):
        from bot import GUILD_ID, MyBot, ROLE_ADD_ID
        for flag, enabled in ((None,False),('0',False),('1',True)):
            env = {} if flag is None else {'RAID_ENABLED':flag}
            with self.subTest(flag=flag), patch.dict(os.environ,env,clear=True):
                bot = MyBot()
                try:
                    self.assertEqual(bot.intents.message_content,enabled); self.assertTrue(bot.intents.members)
                    with patch.object(app_commands.CommandTree,'sync',new_callable=AsyncMock), \
                         patch.object(raid_rooms,'install',new_callable=AsyncMock) as install:
                        await bot.setup_hook()
                    if enabled: install.assert_awaited_once_with(bot,GUILD_ID,ROLE_ADD_ID)
                    else: install.assert_not_awaited()
                    self.assertTrue(any(c.custom_id == 'verify_btn' for v in bot.persistent_views for c in v.children))
                finally:
                    await bot.close()


if __name__ == '__main__':
    unittest.main()

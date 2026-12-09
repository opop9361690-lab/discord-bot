"""Offline contract tests: real discord.py components, mocked Discord/R2 IO."""
import asyncio
import copy
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import raid_open as api


def it_for(guild, uid=10):
    return NS(guild=guild, guild_id=guild.id, channel_id=3,
              user=NS(id=uid, display_name='화삑', bot=False),
              response=NS(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock()),
              edit_original_response=AsyncMock())


class Opening(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = g = MagicMock(); g.id = 1
        g.default_role.id = 1; g.me.id = 100
        self.viewer = v = MagicMock(spec=discord.Role); v.id = 20
        g.get_role.side_effect = lambda rid: v if rid == 20 else None
        self.cat = cat = MagicMock(spec=discord.CategoryChannel); cat.id = 2
        self.panel = panel = MagicMock(spec=discord.TextChannel); panel.id = 3; panel.category_id = 2
        panel.type = discord.ChannelType.text
        for c in (cat, panel):
            c.guild = g
            c.overwrites = {g.default_role: discord.PermissionOverwrite(view_channel=False),
                            v: discord.PermissionOverwrite(view_channel=True)}
            c.overwrites_for.side_effect = lambda k, c=c: c.overwrites.get(k, discord.PermissionOverwrite())
            c.permissions_for.return_value = discord.Permissions.all()
        self.archive = arch = MagicMock(spec=discord.TextChannel); arch.id = 4; arch.guild = g
        arch.category_id = 1482277459939299338; arch.permissions_synced = True; arch.type = discord.ChannelType.text
        arch.overwrites = {g.default_role: discord.PermissionOverwrite(view_channel=False)}
        arch.overwrites_for.side_effect = lambda k: arch.overwrites.get(k, discord.PermissionOverwrite())
        arch.permissions_for.return_value = discord.Permissions.all()
        g.fetch_channel = AsyncMock(side_effect=lambda cid: {2:cat,3:panel,4:arch}[cid])
        self.room = r = MagicMock(spec=discord.TextChannel); r.guild = g; r.category_id = 2; r.id = 155
        r.jump_url = 'https://discord.com/channels/1/155'; r.overwrites = dict(cat.overwrites)
        self.first = first = MagicMock(spec=discord.Message); r.send.return_value = first
        first.id = 166; first.pinned = False; first.content = ''
        self.record = rec = MagicMock(spec=discord.Message); rec.id = 200
        rec.jump_url = 'https://discord.com/channels/1/3/200'; panel.send.return_value = rec
        g.create_text_channel = AsyncMock(return_value=r)
        self.snapshots = []
        async def save(s):
            self.snapshots.append(copy.deepcopy(s))
        self.cog = NS(guild_id=1, category_id=2, panel_id=3, archive_id=4, viewer_id=20,
                      lock=asyncio.Lock(), permitted=lambda m: m.id >= 10, mine=AsyncMock(),
                      close_view=lambda: discord.ui.View(timeout=None), state={'next':12, 'rooms':{}},
                      store=NS(save=AsyncMock(side_effect=save)))
        self.it = it_for(g)

    async def test_panel_consent_and_mine(self):
        view = api.Panel(self.cog)
        self.assertTrue(view.is_persistent())
        await view.mine.callback(self.it)
        self.cog.mine.assert_awaited_once_with(self.it)
        await view.create.callback(self.it)
        modal = self.it.response.send_modal.await_args.args[0]
        components = modal.to_components()
        self.assertEqual(components[0]['type'], discord.ComponentType.text_display.value)
        self.assertEqual(components[1]['component']['type'], discord.ComponentType.checkbox.value)
        await modal.on_submit(self.it)
        self.it.response.send_message.assert_awaited_once(); self.guild.create_text_channel.assert_not_called()
        modal.agree._handle_submit(self.it, {'value':True}, {})
        impostor = it_for(self.guild, 11)
        await modal.on_submit(impostor)
        impostor.response.send_message.assert_awaited_once()
        await modal.on_submit(self.it)
        self.it.edit_original_response.assert_awaited_once()
        self.assertTrue(self.it.response.defer.await_args.kwargs['ephemeral'])

    async def test_success_checkpoints_and_copy(self):
        result = await api._open(self.cog, self.it)
        rows = [s['rooms']['12'] for s in self.snapshots]
        self.assertEqual([(r.get('open_step'),r['channel'],r['notice'],r['record']) for r in rows],
                         [('creating',0,0,0),('notice_ready',155,0,0),('notice_sending',155,0,0),
                          ('notice_saved',155,166,0),('record_sending',155,166,0),('record_saved',155,166,200),
                          (None,155,166,200)])
        self.assertEqual(rows[-1]['status'], 'active')
        self.assertEqual(self.cog.state['next'],13)
        self.assertEqual(set(rows[-1]), {'num','owner','owner_name','channel','notice','record','created','status','members','closed','sent'})
        self.assertEqual(rows[0]['owner_name'], '화삑')
        self.assertEqual(rows[-1]['members'],[10]); self.assertIn(self.room.jump_url,result)
        self.assertNotIn('overwrites',self.guild.create_text_channel.await_args.kwargs)
        self.assertIn('raid-room:12',self.guild.create_text_channel.await_args.kwargs['topic'])
        for s in (self.room.send,self.panel.send):
            self.assertTrue(s.await_args.kwargs['silent']); self.assertEqual(s.await_args.kwargs['allowed_mentions'].to_dict()['parse'],[])
        notice = self.room.send.await_args.args[0]
        self.assertTrue(notice.startswith('공대채널(012)가 개설되었습니다.'))
        for token in ('삭제','남아 있는','DM','24시간','30일','개설자','운영진'):
            self.assertIn(token,notice)
        self.first.pin.assert_awaited_once(); self.assertIn(self.record.jump_url,self.first.edit.await_args.kwargs['content'])
        lines = self.panel.send.await_args.args[0].splitlines()
        self.assertEqual(lines[:3],['공대 #012','상태 : 진행 중','개설자 : 화삑']); self.assertEqual(len(lines),5)
        self.assertRegex(lines[3],r'^\d\d:\d\d 개설$'); self.assertEqual(lines[4],f'[채팅참여]({self.room.jump_url})')

    async def test_global_concurrent_and_one_owner(self):
        results = await asyncio.gather(*(api._open(self.cog,it_for(self.guild,i)) for i in [10,10,11,12,13,14]), return_exceptions=True)
        self.assertEqual(sum(isinstance(v,str) for v in results),4)
        self.assertEqual(sum(isinstance(v,api.OpenProblem) for v in results),2)
        self.assertEqual(self.guild.create_text_channel.await_count,4)

    async def test_limit_includes_opening_and_closing_and_rolling_boundary(self):
        state = {'rooms':{str(i):{'owner':i,'channel':i,'created':99999,'status':s} for i,s in enumerate(('opening','closing','active','active'),1)}}
        with self.assertRaisesRegex(api.OpenProblem,'동시에 4개'):
            api._limit(state,15,100000)
        state['rooms'] = {str(i):{'owner':10, 'channel':0, 'created':100000-api.DAY+i, 'status':'closed'} for i in (1,2)}
        with self.assertRaisesRegex(api.OpenProblem,'최근 24시간'):
            api._limit(state,10,100000)
        state['rooms']['1']['created'] = 100000-api.DAY
        api._limit(state,10,100000)

    async def test_setup_acl_and_scope_before_side_effects(self):
        self.it.channel_id=44
        with self.assertRaises(api.OpenProblem): await api._open(self.cog,self.it)
        self.it.channel_id=3; self.it.user.id=8
        with self.assertRaises(api.OpenProblem): await api._open(self.cog,self.it)
        self.it.user.id=10; self.cat.overwrites[self.guild.default_role].view_channel=True
        with self.assertRaises(api.OpenProblem): await api._open(self.cog,self.it)
        self.cat.overwrites[self.guild.default_role].view_channel=False
        self.panel.overwrites[discord.Object(id=455)]=discord.PermissionOverwrite(view_channel=True)
        with self.assertRaises(api.OpenProblem): await api._open(self.cog,self.it)
        self.assertEqual(self.cog.state['next'],12); self.guild.create_text_channel.assert_not_awaited()

    async def test_staff_archive_must_be_private_and_synced(self):
        for attr, bad in (('permissions_synced',False), ('category_id',555)):
            good = getattr(self.archive, attr)
            setattr(self.archive, attr, bad)
            with self.assertRaises(api.OpenProblem): await api._open(self.cog,self.it)
            setattr(self.archive, attr, good)
        self.archive.overwrites[self.viewer] = discord.PermissionOverwrite(view_channel=True)
        with self.assertRaises(api.OpenProblem): await api._open(self.cog,self.it)
        self.guild.create_text_channel.assert_not_awaited()

    async def test_storage_failure_blocks_before_discord_until_fresh_load(self):
        self.cog.store.save.side_effect=OSError('storage unavailable')
        with self.assertRaises(OSError): await api._open(self.cog,self.it)
        self.cog.store.save.side_effect=None
        with self.assertRaises(api.OpenProblem): await api._open(self.cog,it_for(self.guild,11))
        self.guild.create_text_channel.assert_not_awaited()

    async def test_definite_rejection_frees_slot_not_number(self):
        self.guild.create_text_channel.side_effect=discord.Forbidden(NS(status=403,reason='Forbidden'),'Denied')
        with self.assertRaisesRegex(api.OpenProblem,'차감되지'): await api._open(self.cog,self.it)
        self.assertEqual(self.snapshots[-1],{'next':13,'rooms':{}})

    async def test_uncertain_create_blocks_even_after_restart(self):
        self.guild.create_text_channel.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError): await api._open(self.cog,self.it)
        self.cog.state=copy.deepcopy(self.snapshots[-1]); self.cog.lock=asyncio.Lock()
        with self.assertRaisesRegex(api.OpenProblem,'종료되지 않은'): await api._open(self.cog,self.it)
        self.guild.create_text_channel.assert_awaited_once(); self.room.delete.assert_not_awaited()

    async def test_first_pin_failure_never_deletes_occupied_room(self):
        self.first.pin.side_effect=OSError()
        with self.assertRaises(OSError): await api._open(self.cog,self.it)
        self.assertEqual(self.snapshots[-1]['rooms']['12']['channel'],155)
        self.assertEqual(self.snapshots[-1]['rooms']['12']['status'],'opening')
        self.room.delete.assert_not_awaited(); self.panel.send.assert_not_awaited()

    async def test_late_storage_failure_preserves_opening(self):
        self.cog.store.save.side_effect=[None]*6+[OSError()]
        with self.assertRaises(OSError): await api._open(self.cog,self.it)
        self.assertEqual(self.cog.state['rooms']['12']['record'],200)
        self.assertEqual(self.cog.state['rooms']['12']['status'],'opening')
        self.room.delete.assert_not_awaited()


    def recovery(self, *, channel=155, step='notice_ready'):
        row = {'num':12,'owner':10,'owner_name':'화삑','channel':channel,'created':1900000000,
               'record':0,'notice':0,'open_step':step,'status':'opening','members':[10],'closed':0,'sent':[]}
        self.cog.state = {'next':13,'rooms':{'12':row}}
        self.cog.bot = NS(user=self.guild.me, get_guild=lambda gid:self.guild)
        self.room.type = discord.ChannelType.text; self.room.name = '공대채팅-012'; self.room.topic = 'raid-room:12 | test'
        self.guild.fetch_channel.side_effect=lambda cid:{2:self.cat,3:self.panel,4:self.archive,155:self.room}[cid]
        self.inventory = [{'type':0,'id':'155','parent_id':'2','topic':self.room.topic}]
        self.guild._state.http.get_all_guild_channels=AsyncMock(return_value=self.inventory)
        self.audit = [NS(action=discord.AuditLogAction.channel_create,user_id=100,target=NS(id=155),reason='공대 #012 개설자 ID 10')]
        async def items(seq):
            for item in seq: yield item
        self.guild.audit_logs.side_effect = lambda **kwargs:items(self.audit)
        self.messages, self.records = [], []
        self.room.history.side_effect=lambda **kwargs:items(self.messages)
        self.panel.history.side_effect=lambda **kwargs:items(self.records)
        self.first.guild = self.record.guild = self.guild; self.first.channel=self.room; self.record.channel=self.panel
        self.first.author = self.record.author = self.guild.me; self.first.webhook_id=self.record.webhook_id=None
        self.first.content=api._first_text(row); self.record.content=api._record(12,'화삑',row['created'],self.room)
        return row

    async def test_recover_unknown_channel_by_audit_once_concurrently(self):
        row=self.recovery(channel=0,step='creating')
        await asyncio.gather(api.recover_openings(self.cog),api.recover_openings(self.cog))
        self.assertEqual(row['status'],'active'); self.assertEqual(row['notice'],166); self.assertEqual(row['record'],200)
        self.guild.create_text_channel.assert_not_awaited(); self.room.delete.assert_not_awaited()
        self.room.send.assert_awaited_once(); self.panel.send.assert_awaited_once()
        self.assertEqual(self.snapshots[0]['rooms']['12']['channel'],155)

    async def test_recover_unknown_create_rejects_copied_channel_or_duplicates_log_once(self):
        row=self.recovery(channel=0,step='creating'); self.audit[0].user_id=999
        with self.assertLogs('raid_open',level='WARNING') as logs:
            await api.recover_openings(self.cog)
            self.cog.state=copy.deepcopy(self.cog.state)  # Persisted one-shot warning.
            self.audit[0].user_id=100; self.inventory.append(dict(self.inventory[0],id='156'))
            await api.recover_openings(self.cog)
        self.assertEqual(len(logs.records),1); self.assertEqual(row['channel'],0)
        self.assertEqual(self.cog.state['rooms']['12']['status'],'opening')
        self.room.send.assert_not_awaited(); self.guild.create_text_channel.assert_not_awaited()

    async def test_recover_accepted_notice_and_record_without_reposting(self):
        row=self.recovery(step='record_sending'); row['notice']=self.first.id
        self.messages.append(self.first); self.records.append(self.record)
        await api.recover_openings(self.cog)
        self.assertEqual(row['status'],'active'); self.assertEqual(row['record'],200)
        self.room.send.assert_not_awaited(); self.panel.send.assert_not_awaited()
        self.guild.audit_logs.assert_not_called(); self.first.pin.assert_awaited_once(); self.first.edit.assert_awaited_once()

    async def test_recover_lost_notice_reply_when_one_real_bot_message_exists(self):
        row=self.recovery(step='notice_sending'); self.messages.append(self.first)
        await api.recover_openings(self.cog)
        self.assertEqual(row['status'],'active'); self.room.send.assert_not_awaited(); self.panel.send.assert_awaited_once()
        self.assertEqual(self.snapshots[0]['rooms']['12']['notice'],self.first.id)

    async def test_ambiguous_notice_or_record_is_not_reposted_even_with_lookalike_webhook(self):
        row=self.recovery(step='notice_sending'); self.first.webhook_id=999; self.messages.append(self.first)
        with self.assertLogs('raid_open',level='WARNING'):
            await api.recover_openings(self.cog)
        self.assertEqual(row['status'],'opening'); self.first.pin.assert_not_awaited(); self.room.send.assert_not_awaited()
        row['open_step']='record_sending'; row['notice']=self.first.id; self.first.webhook_id=None
        await api.recover_openings(self.cog)
        self.assertEqual(row['status'],'opening'); self.panel.send.assert_not_awaited()

    async def test_duplicate_own_evidence_or_changed_access_stops_before_effects(self):
        row=self.recovery(); self.messages.extend([self.first,self.first]); self.archive.permissions_synced=False
        with self.assertLogs('raid_open',level='WARNING'):
            await api.recover_openings(self.cog)
        self.room.history.assert_not_called(); self.archive.permissions_synced=True
        await api.recover_openings(self.cog)
        self.assertEqual(row['status'],'opening'); self.first.pin.assert_not_awaited(); self.panel.send.assert_not_awaited()
        self.room.send.assert_not_awaited()

    async def test_legacy_missing_evidence_never_reposts(self):
        row=self.recovery(); del row['open_step']; del row['notice']; self.messages.append(self.first)
        with self.assertLogs('raid_open',level='WARNING'):
            await api.recover_openings(self.cog)
        self.assertEqual(row['status'],'opening'); self.panel.send.assert_not_awaited()
        self.records.append(self.record)
        await api.recover_openings(self.cog)
        self.assertEqual(row['status'],'active'); self.room.send.assert_not_awaited(); self.panel.send.assert_not_awaited()

    async def test_checkpoint_failure_during_recovery_stops_before_external_write(self):
        self.recovery(channel=0,step='creating'); self.cog.store.save.side_effect=OSError()
        with self.assertRaises(OSError): await api.recover_openings(self.cog)
        with self.assertRaises(api.OpenProblem): await api.recover_openings(self.cog)
        self.room.send.assert_not_awaited(); self.panel.send.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()

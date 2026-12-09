"""Offline close workflow checks using real discord.py UI/overwrite classes."""
import asyncio
import copy
import io
import os
import time
import unittest
import zipfile
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import discord
import raid_close as w


async def stream(rows):
    for row in rows:
        yield row


def interaction(uid=11, channel=333):
    return N(user=N(id=uid, guild_permissions=discord.Permissions.none()), guild_id=1, channel_id=channel,
             message=N(id=99), response=N(defer=AsyncMock()), followup=N(send=AsyncMock()),
             edit_original_response=AsyncMock())


class Rank(int):
    managed = False


class Workflow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = int(time.time())
        self.clock = self.enterContext(patch.object(w.time, 'time', return_value=self.now))
        self.r = dict(num=1, owner=11, owner_name='개설자별명', members=[11, 22], channel=333, record=99, created=self.now-500,
                      status='active', closed=0, sent=[])
        self.users = {uid:N(id=uid, display_name=f'user{uid}', bot=False, send=AsyncMock()) for uid in (11, 22, 33)}
        g = self.g = N(id=1, me=N(id=88), default_role=discord.Object(id=1, type=discord.Role),
                       get_member=self.users.get, get_role=lambda uid: Rank(uid), roles=[])
        self.users[33]=Mock(spec=discord.Member, id=33, bot=False, guild=g, roles=[Rank(13)],
                            guild_permissions=discord.Permissions.none(), display_name='user33', send=AsyncMock())
        self.channels = {}
        for cid in (333, 444, 555):
            self.channels[cid] = Mock(spec=discord.TextChannel, id=cid, guild=g)
        self.ch, self.panel, self.arc = self.channels.values()
        self.ch.permissions_for.return_value = discord.Permissions.all()
        self.staff = Mock(spec=discord.CategoryChannel, id=1482277459939299338)
        self.staff.overwrites = self.arc.overwrites = {}
        self.channels[self.staff.id] = self.staff
        self.arc.category_id = self.staff.id
        self.arc.permissions_for.return_value = discord.Permissions.all()
        self.arc.overwrites_for.side_effect = lambda obj: discord.PermissionOverwrite(view_channel=False)
        g.fetch_channel = AsyncMock(side_effect=self.channels.__getitem__)
        self.snapshots = []
        bot = N(get_guild=lambda gid:g, user=g.me, get_user=self.users.get)
        store = N(save=AsyncMock(side_effect=lambda s:self.snapshots.append(copy.deepcopy(s))),
                  put_html=AsyncMock(), get_html=AsyncMock(return_value=b'<html>private</html>'), delete_html=AsyncMock())
        self.c = N(bot=bot, store=store, lock=asyncio.Lock(), state={'next':2,'rooms':{'1':self.r}},
                   panel_id=444, archive_id=555, guild_id=1, viewer_id=13)
        self.record = N(id=99, author=g.me, content='public', edit=AsyncMock(), delete=AsyncMock())
        self.panel.fetch_message = AsyncMock(return_value=self.record)
        self.ch.overwrites = {g.default_role:discord.PermissionOverwrite(view_channel=False, send_messages=True)}
        self.ch.history.side_effect = lambda **kw: stream([N(author=self.users[33], webhook_id=None),
            N(author=N(id=88,bot=True), webhook_id=None), N(author=N(id=99,bot=False), webhook_id=500)])
        async def edit(**kw):
            self.ch.overwrites = copy.deepcopy(kw['overwrites'])
        self.ch.edit = AsyncMock(side_effect=edit)

    def closed(self, age=0):
        self.r.update(status='closed', closed=self.now-age)

    async def test_confirm_rechecks_and_counts(self):
        cv = w.CloseView(self.c)
        self.assertTrue(cv.is_persistent())
        it = interaction()
        await cv.close.callback(it)
        msg = it.followup.send.await_args
        self.assertIn('3명', msg.args[0])
        self.assertIn('333', msg.args[0])
        self.assertTrue(msg.kwargs['ephemeral'])
        view = msg.kwargs['view']
        bad = interaction(33)
        await view.confirm.callback(bad)
        self.c.store.put_html.assert_not_awaited()
        it.user.guild_permissions.manage_channels = True
        with patch.object(w.raid_html,'render',return_value=b'<html>final</html>') as render:
            await view.confirm.callback(it)
        self.assertEqual(render.call_args.args[0],1)
        self.assertEqual(len(render.call_args.args[1]),3)
        self.assertEqual(self.r['members'],[11,22,33])
        self.c.store.put_html.assert_awaited_once_with(1,b'<html>final</html>')
        self.assertTrue(self.r['room_deleted'])
        for user in self.users.values():
            user.send.assert_awaited_once()
            self.assertTrue(user.send.await_args.kwargs['silent'])
        self.assertEqual(self.r['sent'],[11,22,33])
        self.ch.delete.assert_awaited_once()
        self.assertEqual(len(self.record.edit.await_args.kwargs['view'].children),1)

    async def test_no_close_for_unrelated_guild_and_revoked_staff(self):
        it = interaction(33)
        it.user.guild_permissions.manage_channels = True
        self.assertTrue(w.closer(self.c,it,self.r))
        it.user.guild_permissions.manage_channels = False
        await w.Confirm(self.c,33,1).confirm.callback(it)
        self.assertFalse(w.closer(self.c,it,self.r))
        it.user.id=11
        it.guild_id=999
        self.assertFalse(w.closer(self.c,it,self.r))
        self.ch.delete.assert_not_awaited()

    async def test_history_repairs_only_qualified_human_members(self):
        def mem(uid, rank, admin=False):
            return Mock(spec=discord.Member,id=uid,bot=False,guild=self.g,roles=[Rank(rank)],
                        guild_permissions=discord.Permissions(administrator=admin))
        vs=[mem(80,12),mem(81,14),mem(82,1,True),mem(22,1),mem(83,99),mem(84,99)]
        vs[-1].bot=True
        msgs=[N(author=m,webhook_id=(77 if m.id==83 else None)) for m in vs]
        ids=await w.authors(self.c,self.g,self.r,msgs)
        self.assertEqual(ids,[11,22,81,82])
        self.closed()
        self.assertIn('상태 : 종료',w.metadata(self.r).splitlines())
        self.assertIn('개설자 : 개설자별명',w.metadata(self.r).splitlines())

    async def test_failed_capture_unfreezes_without_deletion(self):
        self.r.update(status='closing',freeze_acl=w.original(self.ch))
        self.c.store.put_html.side_effect=OSError('offline')
        with patch.object(w.raid_html,'render',return_value=b'html'):
            with self.assertRaises(RuntimeError):
                await w.maintain(self.c)
        self.assertEqual(self.r['status'],'active')
        ov = next(iter(self.ch.overwrites.values()))
        self.assertTrue(ov.send_messages)
        self.assertFalse(ov.view_channel)
        self.assertIsNone(ov.create_public_threads)
        self.ch.delete.assert_not_awaited()

    async def test_indeterminate_dm_is_not_replayed(self):
        self.closed()
        async def crash_after_send(*args,**kwargs):
            self.assertIn(11,self.snapshots[-1]['rooms']['1']['sending'])
            raise asyncio.CancelledError
        self.users[11].send.side_effect = crash_after_send
        with self.assertRaises(asyncio.CancelledError):
            await w.maintain(self.c)
        self.assertFalse(self.r.get('room_deleted'))
        await w.maintain(self.c)
        self.users[11].send.assert_awaited_once()
        self.users[22].send.assert_awaited_once()
        self.assertTrue(self.r.get('room_deleted'))
        it = interaction(11,444)
        await w.RecordView(self.c).record.callback(it)
        self.assertIn('file',it.followup.send.await_args.kwargs)
        self.assertTrue(it.followup.send.await_args.kwargs['ephemeral'])

    async def test_no_delete_without_durable_intent(self):
        self.closed()
        self.r.update(record_ready=True, sent=[11,22])
        self.c.store.save.side_effect=OSError('offline')
        with self.assertRaises(RuntimeError): await w.maintain(self.c)
        self.assertNotIn('delete_pending',self.r)
        self.ch.delete.assert_not_awaited()
        self.c.store.save.side_effect=None
        await w.maintain(self.c)
        self.ch.delete.assert_awaited_once()

    async def test_picker_paginates_and_reauthorizes(self):
        self.closed()
        rows = self.c.state['rooms']
        for i in range(2,29): rows[str(i)]=dict(self.r,num=i)
        it = interaction(22)
        await w.mine(self.c,it)
        p = it.followup.send.await_args.kwargs['view']
        self.assertEqual(len(p.select.options),20)
        await p.nxt.callback(it)
        p = it.edit_original_response.await_args.kwargs['view']
        self.assertEqual(len(p.select.options),8)
        p.select._values = ['1']
        self.r['members']=[]
        await p.choose(it)
        self.c.store.get_html.assert_not_awaited()
        rview = w.RecordView(self.c)
        self.assertTrue(rview.is_persistent())
        it.channel_id=444
        await rview.record.callback(it)
        it.user.id=11
        it.message.id=3333
        await rview.record.callback(it)
        self.c.store.get_html.assert_not_awaited()

    async def test_archive_intent_recovery_then_expiration(self):
        self.closed(w.DAY-1)
        self.r.update(record_ready=True,room_deleted=True,sent=[11,22])
        await w.maintain(self.c)
        self.arc.send.assert_not_awaited()
        self.clock.return_value+=1
        post = N(id=777,author=self.g.me,content='')
        async def uncertain(text, **kw):
            self.assertNotIn('file',kw)
            self.assertNotIn('view',kw)
            self.assertTrue(kw['silent'])
            post.content=text
            raise OSError('ambiguous post')
        self.arc.send.side_effect=uncertain
        self.arc.history.side_effect=lambda **kw:stream([post])
        self.arc.fetch_message=AsyncMock(return_value=post)
        with self.assertRaises(RuntimeError): await w.maintain(self.c)
        self.record.delete.assert_not_awaited()
        await w.maintain(self.c)
        self.arc.send.assert_awaited_once()
        self.record.delete.assert_awaited_once()
        self.assertEqual(self.r['archive_record'],777)
        self.clock.return_value=self.r['closed']+w.RETENTION
        await w.mine(self.c,interaction(11))
        self.c.store.get_html.assert_not_awaited()
        await w.maintain(self.c)
        self.c.store.delete_html.assert_awaited_once_with(1)
        self.assertFalse(self.r['members'])

    async def test_archive_refuses_acl_drift(self):
        self.closed(w.DAY)
        self.r.update(record_ready=True,room_deleted=True,sent=[11,22])
        self.arc.overwrites_for.side_effect=lambda target:discord.PermissionOverwrite(view_channel=True)
        with self.assertRaises(RuntimeError): await w.maintain(self.c)
        self.arc.send.assert_not_awaited()
        self.record.delete.assert_not_awaited()

    async def test_large_files_roundtrip(self):
        data=os.urandom(2048)
        with patch.object(w,'LIMIT',256):
            parts=list(w.files(5,data))
            self.assertGreater(len(parts),1)
            blobs=[p.fp.read() for p in parts]
            self.assertTrue(all(len(b)<=256 for b in blobs))
            with zipfile.ZipFile(io.BytesIO(b''.join(blobs))) as z:
                self.assertEqual(z.read('raid-5.html'),data)
            for p in parts:p.close()

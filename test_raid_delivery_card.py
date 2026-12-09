import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import discord
from raid_delivery_card import FileLink, summary, attachment_link
from raid_close import deliver

ROOM = dict(num=12, owner=7, owner_name='화삑', members=[7,8,9], closed=1796800000)
CDN='https://cdn.discordapp.com/attachments/10/11/raid-12.html?ex=abcd'

def message(url=CDN):
    return NS(attachments=[NS(filename='raid-12.html',url=url)],author=NS(id=1),flags=NS(ephemeral=True),edit=AsyncMock())

def interaction(uid=7, guild=None):
    return NS(message=message(), user=NS(id=uid), client=NS(user=NS(id=1)),guild_id=guild,response=NS(send_message=AsyncMock()))

class Cards(unittest.IsolatedAsyncioTestCase):
    async def test_viewer_button_has_no_bearer_and_download_is_preserved(self):
        from unittest.mock import patch
        import os
        with patch.dict(os.environ, {'RAID_VIEWER_ORIGIN':'https://viewer.example','RAID_VIEWER_CLIENT_ID':'7','RAID_VIEWER_CLIENT_SECRET':'test-only'},clear=True):
            buttons=summary(ROOM,7,4,'raid-12.html',CDN).to_components()[1]['components']
            self.assertEqual(buttons[0]['label'],'대화 기록 바로보기')
            self.assertEqual(buttons[0]['url'],'https://viewer.example/raid/logs/12')
            self.assertTrue(any(b.get('url')==CDN for b in buttons))
            self.assertTrue(any(b.get('custom_id') for b in buttons))

    async def test_summary_only_not_raw_source_and_dedup(self):
        view=summary(ROOM,7,4,'raid-12.html',CDN)
        p=view.to_components()
        text=json.dumps(p,ensure_ascii=False)
        self.assertEqual(p[0]['type'],17)
        self.assertIn('공대 #012',text)
        self.assertIn('수령 대상 3명',text)
        self.assertIn('4개',text)
        self.assertIn('화삑',text)
        self.assertEqual(p[-1]['type'],13)
        self.assertEqual(p[-1]['file']['url'],'attachment://raid-12.html')
        self.assertNotIn('<html>',text)
        self.assertEqual(p[1]['components'][1]['url'],CDN)

    async def test_send_with_file_edited_once_not_resent(self):
        for private in (True,False):
            m=message(); send=AsyncMock(return_value=m)
            await deliver(send,ROOM,b'<article>private sentence</article>',private,7)
            kw=send.await_args.kwargs
            self.assertNotIn('content',kw)
            self.assertFalse(send.await_args.args)
            self.assertTrue(kw['ephemeral' if private else 'silent'])
            self.assertFalse(kw['allowed_mentions'].everyone)
            self.assertEqual(kw['file'].filename,'raid-12.html')
            self.assertNotIn('private sentence',str(kw['view'].to_components()))
            m.edit.assert_awaited_once(); send.assert_awaited_once()
            m.edit.side_effect=OSError('temporary')
            await deliver(send,ROOM,b'<html></html>',private,7)
            self.assertEqual(send.await_count,2)

    async def test_refresh_current_attachment_not_foreign_url(self):
        for uid,gid,ephem,bot,allowed in [(7,None,False,1,True),(7,10,True,1,True),(7,10,False,1,False),(8,None,False,1,False),(7,None,False,8,False)]:
            it=interaction(uid,gid); it.message.flags.ephemeral=ephem;it.message.author.id=bot
            await FileLink(7).callback(it)
            self.assertEqual('view' in it.response.send_message.await_args.kwargs,allowed)
            self.assertTrue(it.response.send_message.await_args.kwargs['ephemeral'])
        self.assertIsNone(attachment_link(message('https://example.org/attachments/10/11/raid-12.html')))
        self.assertIsNone(attachment_link(message(CDN.replace('raid-12','raid-22'))))

    async def test_v2_media_only_private_file_reference(self):
        c=discord.FileComponent({'type':13,'name':'raid-12.html','file':{'url':CDN}},None)
        m=message();m.attachments=[];m.components=[c]
        self.assertEqual(attachment_link(m),('raid-12.html',CDN))

    async def test_count_limited_without_losing_total_and_zip_hint(self):
        room=dict(ROOM,members=list(range(1,41)))
        t=json.dumps(summary(room,7,80,'raid-12.zip.002').to_components(),ensure_ascii=False)
        self.assertIn('40명',t);self.assertIn('외 34명',t);self.assertIn('분할 ZIP',t)

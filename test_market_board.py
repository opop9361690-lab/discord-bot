"""Offline contracts for the Discord board; no client library, credentials or network."""
import asyncio
import os
import sys
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import market_board as m


def sample(count=3):
    # Poison aggregate and unrelated house data: none of them belong on the board.
    board = {'as_of': 999999, 'status': 'stale',
             'houses': {'horde': {'status': 'ready', 'as_of': 0},
                        'alliance': {'status': 'unavailable', 'as_of': 999999}},
             'note': '얼라이언스 자료가 없습니다.'}
    for key, base in [('raid', 100), ('top', 200)]:
        board[key] = [{'item_id': base+i, 'name': f'@품목 {base+i}', 'units': 88888,
                       'horde': {'min_unit_copper': 10203+i, 'units': 20+i},
                       'alliance': {'min_unit_copper': 87654, 'units': 88888}} for i in range(count)]
    return board


def assert_limits(test, embeds, alts):
    size = lambda s: len(s.encode('utf-16-le')) // 2
    total = 0
    test.assertLessEqual(len(embeds), 10)
    for e in embeds:
        test.assertLessEqual(size(e['title']), 256)
        test.assertLessEqual(size(e['description']), 4096)
        total += size(e['title']) + size(e['description'])
        test.assertLessEqual(len(e.get('fields', [])), 25)
        for f in e.get('fields', []):
            test.assertTrue(0 < size(f['name']) <= 256)
            test.assertTrue(0 < size(f['value']) <= 1024)
            total += size(f['name']) + size(f['value'])
    test.assertLessEqual(total, 6000)
    for alt in alts.values():
        test.assertTrue(0 < size(alt) <= 1024)


class DisplayTest(unittest.TestCase):
    def test_20_real_rows_per_section_only_horde_data_and_state(self):
        board = sample(21)
        overview, raid, top = m.render(board)
        self.assertIn('1970-01-01 09:00:00 KST', overview['description'])
        self.assertIn('호드 상태: 정상', overview['description'])
        for poison in ['@', '얼라이언스', '양 진영', '88,888개', '오래된 자료', '자료 없음']:
            self.assertNotIn(poison, str([overview, raid, top]))
        for section, key in [(raid, 'raid'), (top, 'top')]:
            self.assertIn('TOP 20', section['title'])
            self.assertEqual(len(section['fields']), 20)
            for rank, (f, row) in enumerate(zip(section['fields'], board[key]), 1):
                self.assertFalse(f['inline'])
                self.assertEqual(f['name'], f"{rank}. ＠품목 {row['item_id']}")
                self.assertEqual(f['value'], f'1골 2실 {2+rank}코 / {19+rank}개')

    def test_horde_backend_diagnostics_are_retained_and_sanitized(self):
        board = sample(0)
        board.update(note='호드 수집 공백 · @everyone', refresh_failed=True)
        overview = m.render(board)[0]['description']
        self.assertIn('호드 수집 공백 · ＠everyone', overview)
        self.assertIn('이번 수집 실패', overview)
        self.assertNotIn('@', overview)
        board['note'] = 'ALLIANCE feed unavailable'
        self.assertNotIn('ALLIANCE', m.render(board)[0]['description'])

    def test_short_alt_text_replaces_only_its_own_fields(self):
        board = sample(3)
        embeds, alts = m.payload(board, {'raid': b'png'})
        self.assertEqual(set(alts), {'raid'})
        self.assertIn('3. ＠품목 102: 1골 2실 5코 / 22개', alts['raid'])
        self.assertNotIn('품목 202', alts['raid'])
        self.assertNotIn('fields', embeds[1])
        self.assertNotIn('image', embeds[2])
        self.assertEqual(len(embeds[2]['fields']), 3)
        assert_limits(self, embeds, alts)

    def test_discord_limits_and_actual_values_for_40_long_unicode_rows(self):
        board = sample(20)
        max_int = (1 << 63) - 1
        board['houses']['horde']['status'] = 'partial'
        for key in ['raid', 'top']:
            for i, row in enumerate(board[key]):
                row['name'] = '긴이름🍀' * 220
                row['horde'] = {'units': max_int-i, 'min_unit_copper': max_int-i}
        for images in [{}, {'top': b'top'}, {'raid': b'raid', 'top': b'top'}]:
            embeds, alts = m.payload(board, images)
            assert_limits(self, embeds, alts)
            self.assertEqual(set(alts), set(images))
            for (key, _), section in zip(m.SECTIONS, embeds[1:]):
                self.assertEqual(len(section['fields']), 20)
                if key in alts:
                    self.assertIn('텍스트', alts[key])
                    self.assertNotIn('긴이름', alts[key])
                    self.assertEqual(section['image']['url'], 'attachment://' + m.filename(key))
                for i, f in enumerate(section['fields']):
                    unit = max_int - i
                    self.assertEqual(f['value'], f'{unit//10000:,}골 {unit//100%100}실 {unit%100}코 / {unit:,}개 (부분 관측)')
                    self.assertTrue(f['name'].startswith(f'{i+1}. 긴이름'))
                    self.assertTrue(f['name'].endswith(f"… #{board[key][i]['item_id']}"))

    def test_stale_unavailable_and_partial_do_not_become_zero(self):
        cell = {'units': 0, 'min_unit_copper': 12345}
        for state in ['stale', 'unavailable', 'partial', None]:
            self.assertNotIn('0개', m.faction_value(cell, {'status': state}))
        self.assertIn('0개', m.faction_value(cell, {'status': 'ready'}))
        self.assertIn('부분 관측', m.faction_value(dict(cell, units=4), {'status': 'partial'}))
        self.assertNotIn('골', m.faction_value(cell, {'status': 'stale'}))
        self.assertIn('관측 없음', m.render({})[0]['description'])
        self.assertNotIn('fields', m.render({})[2])


class NotFound(Exception):
    def __init__(self, code):
        self.code = code


class Forbidden(Exception):
    code = 50013


class File:
    def __init__(self, fp, *, filename, description):
        self.fp, self.filename, self.description = fp, filename, description

    def close(self):
        self.fp.close()


class Channel:
    pass


class PublisherTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.discord = NS(NotFound=NotFound, Forbidden=Forbidden, File=File, Embed=NS(from_dict=lambda d: d),
                          AllowedMentions=NS(none=lambda: 'none'), TextChannel=Channel,
                          ChannelType=NS(text='text'))
        p = patch.dict(sys.modules, discord=self.discord)
        p.start()
        self.addCleanup(p.stop)
        self.ch = ch = Channel()
        self.bot = NS(user=NS(id=11), fetch_channel=AsyncMock(return_value=ch))
        self.pub = m.Publisher(self.bot, 12, 13)
        ch.id, ch.name, ch.type, ch.guild = 13, '┆경매장시세', 'text', NS(id=12, me=object())
        self.perm = NS(view_channel=True, read_message_history=True, send_messages=True,
                       manage_messages=True, embed_links=True, pin_messages=True, attach_files=False)
        ch.permissions_for = MagicMock(return_value=self.perm)
        self.messages = []

        async def history(*, limit):
            self.assertIsNone(limit)
            for msg in reversed(self.messages):
                yield msg

        async def send(content, **kwargs):
            msg = NS(id=len(self.messages)+1, content=content, author=self.bot.user,
                     pinned=False, webhook_id=None, edit=AsyncMock())
            msg.pin = AsyncMock(side_effect=lambda **kw: setattr(msg, 'pinned', True))
            self.messages.append(msg)
            return msg

        ch.history = history
        ch.send = AsyncMock(side_effect=send)
        ch.fetch_message = AsyncMock(side_effect=lambda n: next(x for x in self.messages if x.id == n))

    async def test_publish_edit_restart_and_silence(self):
        self.assertIs(await self.pub.channel(), self.ch)
        await self.pub.publish(self.ch, sample())
        msg, = self.messages
        self.assertTrue(msg.pinned)
        opts = self.ch.send.await_args.kwargs
        self.assertTrue(opts['silent'])
        self.assertEqual(opts['nonce'], '13')
        self.assertEqual(opts['allowed_mentions'], 'none')
        await self.pub.publish(self.ch, sample())
        await m.Publisher(self.bot, 12, 13).publish(self.ch, sample())
        self.ch.send.assert_awaited_once()
        msg.pin.assert_awaited_once()
        self.assertEqual(msg.edit.await_count, 2)
        self.assertEqual(msg.edit.await_args.kwargs['allowed_mentions'], 'none')

    async def test_attach_replace_restart_and_fallback_on_same_post(self):
        self.perm.attach_files = True
        service, board = object(), sample()
        ids = {1: b'icon'}
        reader = AsyncMock(return_value=ids)
        thread = threading.get_ident()

        def render_section(b, icons, key):
            self.assertNotEqual(thread, threading.get_ident())
            self.assertIs(b, board)
            self.assertEqual(icons, ids)
            return key.encode()

        with patch.dict(sys.modules, market_item_icons=NS(item_icons=reader),
                        market_table_image=NS(render_section=render_section)):
            await self.pub.publish(self.ch, board, service)
            msg, = self.messages
            first = self.ch.send.await_args.kwargs['files']
            self.assertEqual([f.filename for f in first], ['kr-pvp-market-raid.png', 'kr-pvp-market-top.png'])
            self.assertIn('1. ＠품목 100: 1골 2실 3코 / 20개', first[0].description)
            self.assertIn('1. ＠품목 200: 1골 2실 3코 / 20개', first[1].description)
            msg.attachments = [NS(id=10, filename='old.png')]
            msg.pinned = False
            worker = m.Publisher(self.bot, 12, 13)
            await worker.publish(self.ch, board, service)
            opts = msg.edit.await_args.kwargs
            self.assertEqual(len(opts['attachments']), 2)
            for i, (f, old) in enumerate(zip(opts['attachments'], first), 1):
                self.assertIsNot(f, old)
                self.assertEqual(opts['embeds'][i]['image']['url'], 'attachment://' + f.filename)
                self.assertTrue(f.fp.closed)
            self.assertEqual(worker.message_id, msg.id)
            reader.assert_awaited_with(service, board)
            self.assertEqual(reader.await_count, 2)
            self.perm.attach_files = False
            self.assertIs(await worker.channel(), self.ch)
            await worker.publish(self.ch, board, service)
            self.assertEqual(reader.await_count, 2)
            opts = msg.edit.await_args.kwargs
            self.assertEqual(opts['attachments'], [])
            for e in opts['embeds'][1:]:
                self.assertNotIn('image', e)
                self.assertIn('20개', e['fields'][0]['value'])
            self.ch.send.assert_awaited_once()
            self.assertEqual(msg.pin.await_count, 2)

    async def test_cold_start_empty_section_and_independent_renderer_failures(self):
        self.perm.attach_files = True
        service = object()
        reader = AsyncMock(side_effect=ValueError())
        renderer = MagicMock(side_effect=[None, b'top', b'raid', RuntimeError(), b'raid'])
        with patch.dict(sys.modules, market_item_icons=NS(item_icons=reader),
                        market_table_image=NS(render_section=renderer)):
            await self.pub.publish(self.ch, {}, service)
            reader.assert_not_awaited()
            renderer.assert_not_called()
            self.assertNotIn('files', self.ch.send.await_args.kwargs)
            msg, = self.messages
            board = sample()
            for key, fallback in [('top', 1), ('raid', 2)]:
                await self.pub.publish(self.ch, board, service)
                opts = msg.edit.await_args.kwargs
                attachment, = opts['attachments']
                self.assertEqual(attachment.filename, m.filename(key))
                self.assertIn('20개', attachment.description)
                self.assertIn('20개', opts['embeds'][fallback]['fields'][0]['value'])
                renderer.assert_called_with(board, {}, 'top')
            board['top'] = []
            await self.pub.publish(self.ch, board, service)
            renderer.assert_called_with(board, {}, 'raid')
            self.assertNotIn('image', msg.edit.await_args.kwargs['embeds'][2])
            self.assertNotIn('fields', msg.edit.await_args.kwargs['embeds'][2])
            await self.pub.publish(self.ch, {}, service)
            self.assertEqual(msg.edit.await_args.kwargs['attachments'], [])
            self.ch.send.assert_awaited_once()

    async def test_permission_change_during_upload_retries_only_definitive_denial(self):
        self.perm.attach_files = True
        normal = self.ch.send.side_effect

        async def maybe_send(content, **opts):
            if 'files' in opts:
                raise Forbidden()
            return await normal(content, **opts)

        self.ch.send.side_effect = maybe_send
        with patch.object(m, 'board_images', new_callable=AsyncMock, return_value={'raid': b'png', 'top': b'png'}):
            await self.pub.publish(self.ch, sample())
            msg, = self.messages
            self.assertTrue(msg.pinned)
            self.assertNotIn('files', self.ch.send.await_args.kwargs)
            self.assertEqual(len(self.ch.send.await_args.kwargs['embeds'][1]['fields']), 3)
            msg.edit.side_effect = [Forbidden(), None]
            await self.pub.publish(self.ch, sample())
            self.assertEqual(msg.edit.await_args.kwargs['attachments'], [])
            msg.edit.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                await self.pub.publish(self.ch, sample())
            self.assertEqual(msg.edit.await_count, 3)
            self.assertEqual(len(self.messages), 1)

    async def test_lost_send_response_and_pin_failure_recover_without_posts(self):
        normal_send = self.ch.send.side_effect

        async def lost(*a, **kw):
            await normal_send(*a, **kw)
            raise TimeoutError()

        self.ch.send.side_effect = lost
        with self.assertRaises(TimeoutError):
            await self.pub.publish(self.ch, {})
        msg, = self.messages
        normal_pin = msg.pin.side_effect
        msg.pin.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            await self.pub.publish(self.ch, {})
        msg.pin.side_effect = normal_pin
        await m.Publisher(self.bot, 12, 13).publish(self.ch, {})
        self.assertTrue(msg.pinned)
        self.ch.send.assert_awaited_once()

    async def test_history_lookup_edit_failure_never_sends_copy(self):
        async def truncated(*, limit):
            yield NS(author=NS(id=123), content=m.MARKER, webhook_id=None)
            raise PermissionError()
        self.ch.history = truncated
        with self.assertRaises(PermissionError):
            await self.pub.publish(self.ch, {})
        self.ch.send.assert_not_awaited()
        msg = await self.ch.send(m.MARKER)
        self.pub.message_id = msg.id
        msg.edit.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.pub.publish(self.ch, {})
        self.ch.fetch_message.side_effect = NotFound(10003)
        with self.assertRaises(NotFound):
            await self.pub.publish(self.ch, {})
        self.ch.send.assert_awaited_once()

    async def test_foreign_marker_and_other_bot_messages_not_edited(self):
        for extra in [dict(author=NS(id=222)), dict(webhook_id=22), dict(content='unrelated')]:
            msg = await self.ch.send(m.MARKER)
            for k, v in extra.items():
                setattr(msg, k, v)
        await self.pub.publish(self.ch, {})
        self.assertEqual(len(self.messages), 4)
        for msg in self.messages[:3]:
            msg.edit.assert_not_awaited()
            msg.pin.assert_not_awaited()

    async def test_invalid_destination_and_permissions_fail_closed(self):
        for obj, field, bad in [(self.ch, 'type', 'news'), (self.ch, 'name', '다른채널'),
                                (self.ch, 'id', 999), (self.ch.guild, 'id', 999),
                                (self.perm, 'read_message_history', False),
                                (self.perm, 'pin_messages', False)]:
            with patch.object(obj, field, bad), self.assertRaises((ValueError, PermissionError)):
                await self.pub.channel()
        self.ch.send.assert_not_awaited()

    async def test_install_disabled_and_reconnect_single_worker(self):
        bot = NS(add_listener=MagicMock())
        for val in ['', '0', '-3', 'abc', str(2**64)]:
            with patch.dict(os.environ, AUCTION_CHANNEL_ID=val):
                m.install(bot)
        bot.add_listener.assert_not_called()
        with patch.dict(os.environ, AUCTION_CHANNEL_ID='13'):
            m.install(bot, 12)
            m.install(bot, 12)
        bot.add_listener.assert_called_once()
        gate = asyncio.Event()
        async def wait(*args):
            await gate.wait()
        with patch.object(m, 'run', new=AsyncMock(side_effect=wait)) as worker:
            ready = bot.add_listener.call_args.args[0]
            await asyncio.gather(ready(), ready())
            await asyncio.sleep(0)
            worker.assert_awaited_once_with(bot, 12, 13)
            gate.set()
            await asyncio.sleep(0)

    async def test_hourly_worker_fails_soft_with_no_fabricated_sales(self):
        market = NS(refresh=AsyncMock(side_effect=TimeoutError()), board=AsyncMock(side_effect=ValueError()))
        self.bot.wait_until_ready = AsyncMock()
        self.bot.is_closed = MagicMock(side_effect=[False, True])
        with patch.object(m, 'make_service', return_value=market), patch.object(m.asyncio, 'sleep', new_callable=AsyncMock) as wait:
            await m.run(self.bot, 12, 13)
        wait.assert_awaited_once_with(3600)
        self.ch.send.assert_awaited_once()
        self.assertIn('자료 없음', self.ch.send.await_args.kwargs['embeds'][0]['description'])


if __name__ == '__main__':
    unittest.main()

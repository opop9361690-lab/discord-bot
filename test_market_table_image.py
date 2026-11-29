"""Offline contract and layout tests; use the same local Korean font as the bot."""
import copy
import unittest
from io import BytesIO
from unittest.mock import patch

from PIL import Image

import market_table_image as table


def picture(color, size=(16, 16), fmt='PNG'):
    data = BytesIO()
    Image.new('RGB', size, color).save(data, fmt)
    return data.getvalue()


def item(i):
    return {'item_id': i, 'name': f'상급 보호 물약 {i}',
            'alliance': {'min_unit_copper': 123456, 'units': 0},
            'horde': {'min_unit_copper': 99, 'units': 23}}


def board(raid, top):
    return {'raid': raid, 'top': top, 'as_of': 1700000000,
            'houses': {'alliance': {'status': 'ready'}, 'horde': {'status': 'partial'}}}


class MarketTableImageTests(unittest.TestCase):
    def test_no_section_rows_no_image_or_font_io(self):
        for key, data in [('top', {}), ('raid', board([], [item(1)])),
                          ('top', board([item(1)], []))]:
            self.assertIsNone(table.render_section(data, {}, key, 'missing.ttf'))
        with self.assertRaises(ValueError):
            table.render_section({}, {}, 'other')

    def test_independent_sections_render_only_real_ranks_in_order(self):
        data = board([item(i) for i in range(1, 23)], [item(81)])
        before = copy.deepcopy(data)
        heights = []
        for key, ids in [('raid', range(1, 21)), ('top', [81])]:
            with patch.object(table, '_write', wraps=table._write) as write:
                png = table.render_section(data, {}, key)
            with Image.open(BytesIO(png)) as im:
                self.assertEqual(im.format, 'PNG')
                heights.append(im.height)
                im.verify()
            texts = [c.args[3] for c in write.call_args_list]
            self.assertIn('KR PvP 호드', texts)
            self.assertIn(table.SECTIONS[key] + ' TOP 20', texts)
            self.assertIn('개당 최저가', texts)
            self.assertIn('일일 판매량 추정치', texts)
            self.assertEqual([c.args[3] for c in write.call_args_list if c.args[1] == 8],
                             [str(n) for n in range(1, len(ids)+1)])
            self.assertEqual([t for t in texts if t.startswith('상급 보호 물약')],
                             [item(i)['name'] for i in ids])
            self.assertFalse(any('얼라이언스' in t or 'alliance' in t.lower() for t in texts))
            self.assertNotIn('순위 자료 없음', texts)
            self.assertNotIn('0개', texts)
            self.assertEqual(texts.count('23개 · 부분'), len(ids))
        self.assertLess(heights[1], 350)
        self.assertLess(heights[1], heights[0])
        self.assertEqual(data, before)

    def test_missing_horde_never_falls_back_to_other_faction(self):
        data = board([item(1)], [])
        del data['houses']['horde'], data['raid'][0]['horde']
        with patch.object(table, '_write', wraps=table._write) as write, \
                patch.object(table, '_coin', wraps=table._coin) as coin:
            table.render_section(data, {}, 'raid')
        texts = [c.args[3] for c in write.call_args_list]
        self.assertIn('자료 없음', texts)
        self.assertFalse(any('얼라이언스' in t or 'alliance' in t.lower() for t in texts))
        self.assertNotIn('0개', texts)
        coin.assert_not_called()

    def test_pastes_real_pixels_missing_or_corrupt_icon_is_a_placeholder(self):
        data = board([item(1), item(1)], [])
        hotpink = (253, 2, 176)
        with patch.object(table, '_thumb', wraps=table._thumb) as decode:
            supplied = table.render_section(data, {1: picture(hotpink)}, 'raid')
        self.assertEqual(decode.call_count, 1)  # repeated ID, two distinct ranks
        with Image.open(BytesIO(supplied)) as im:
            self.assertGreaterEqual(sum(px == hotpink for px in im.getdata()), 2*40*40)
        unknown = table.render_section(data, {}, 'raid')
        self.assertNotEqual(supplied, unknown)
        self.assertEqual(table.render_section(data, {1: b'invalid PNG'}, 'raid'), unknown)
        self.assertIsNone(table._thumb(picture('black', size=(1025, 1024))))
        self.assertIsNotNone(table._thumb(picture('navy', fmt='JPEG')))

    def test_money_is_exact_and_draws_only_nonzero_denominations(self):
        for copper, digits in ((1,['0','0','1']), (10000,['1','0','0']),
                               (23004567,['2,300','45','67'])):
            with self.subTest(copper=copper):
                self.assertEqual(table._cell({'min_unit_copper': copper}, 'ready')[0], digits)
        data = board([item(1)], [])
        data['raid'][0]['horde']['min_unit_copper'] = 23004567
        with patch.object(table, '_coin', wraps=table._coin) as coin, \
                patch.object(table, '_write', wraps=table._write) as write:
            table.render_section(data, {}, 'raid')
        self.assertEqual([c.args[3] for c in coin.call_args_list], [0,1,2])
        self.assertFalse(any('골드' in c.args[3] or '실버' in c.args[3] or '코퍼' in c.args[3]
                             for c in write.call_args_list))

    def test_states_do_not_invent_prices_or_sales(self):
        for state in (None, 'unavailable', 'stale'):
            nums, status, qty = table._cell(item(1)['horde'], state)
            self.assertIsNone(nums)
            self.assertTrue(status)
            self.assertFalse(qty)
        for bad in (None, 0, -1, True, '100'):
            self.assertEqual(table._cell({'min_unit_copper': bad}, 'ready')[:2],
                             (None, '매물 미확인'))
        self.assertEqual(table._cell({'units': 0}, 'partial')[2], '관측 부족')
        self.assertEqual(table._cell({'units': 0}, 'ready')[2], '0개')
        for bad in (None, -1, True, '9'):
            self.assertEqual(table._cell({'units': bad}, 'ready')[2], '관측 부족')

    def test_long_korean_and_sqlite_max_are_drawn_in_column_without_data_loss(self):
        row = item(3)
        row['name'] = ('최상급치유의물약' * 24)[:160]
        row['horde'] = {'min_unit_copper': 2**63-1, 'units': 2**63-1}
        with patch.object(table, '_write', wraps=table._write) as write, \
                patch.object(table, '_coin', wraps=table._coin) as coins:
            png = table.render_section(board([row]*20, []), {}, 'raid')
        with Image.open(BytesIO(png)) as im:
            canvas_width, canvas_height = im.size
            self.assertLessEqual(canvas_height, 4096)
            self.assertLessEqual(canvas_width, 1200)
        self.assertLess(len(png), 8*1024*1024)
        seen_names, qty_text = [], []
        largest_gold = f'{(2**63-1)//10000:,}'
        found_gold = False
        for call in write.call_args_list:
            draw, x, y, text, f = call.args[:5]
            left, top, right, bottom = draw.textbbox((x,y), text, font=f, anchor='lm')
            self.assertGreaterEqual(min(left, top), 0)
            self.assertLessEqual(right, canvas_width)
            self.assertLessEqual(bottom, canvas_height)
            if text and set(text) <= set(row['name']):
                seen_names.append(text)
                self.assertLess(right, table.CUTS[1])
            if table.CUTS[1] <= x < table.CUTS[2] and y > 148:
                self.assertLess(right, table.CUTS[2])
                if text == largest_gold:
                    found_gold = True
            if x == table.CUTS[2]+16 and y > 148:
                qty_text.append(text)
        self.assertTrue(found_gold)
        self.assertIn(f'{2**63-1:,}개', ''.join(qty_text))
        self.assertEqual(''.join(seen_names), row['name'] * 20)
        for call in coins.call_args_list:
            self.assertLess(call.args[1]+20, table.CUTS[2])


if __name__ == '__main__':
    unittest.main()

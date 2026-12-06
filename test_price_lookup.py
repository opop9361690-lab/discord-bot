"""Offline lookup tests: one shared in-memory SQLite database per test, no HTTP."""
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import forever_market as m
import price_lookup as p

T = 1800000000


class Prices(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        uri = 'file:' + uuid4().hex + '?mode=memory&cache=shared'
        self.db = sqlite3.connect(uri, uri=True, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(m.SCHEMA)
        self.sql = []

        def reader(_):
            db = sqlite3.connect(uri, uri=True)
            db.set_trace_callback(self.sql.append)
            db.execute('PRAGMA query_only=ON')
            return db

        self.open = patch.object(p, '_open', reader)
        self.open.start()
        self.addCleanup(self.open.stop)
        self.now = T
        self.api = Mock(spec=['search_ko'])
        self.api.search_ko.return_value = []
        self.s = m.MarketService('unused', m.PVP, {}, self.api, clock=lambda:self.now)
        self.db.execute("INSERT INTO proof VALUES (113,'horde',0)")
        self.db.execute('INSERT INTO head VALUES (113,?)', (T,))
        self.db.executemany('INSERT INTO prices VALUES (113,?,?)', [(i,i*10) for i in range(1,51)])
        self.db.executemany('INSERT INTO names VALUES (?,?,?)', [(42,'마법 약초',T),(43,'새벽의 물약',T)])

    async def test_all_current_prices_including_unranked_and_uncached(self):
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM sales').fetchone(), (0,))
        for text in ('42','  마법 약초  '):
            r = await p.lookup(self.s,text)
            self.assertEqual((r['status'],r['item_id'],r['name'],r['min_unit_copper'],r['as_of']),
                             ('ok',42,'마법 약초',420,T))
        r = await p.lookup(self.s,'50')
        self.assertEqual((r['status'],r['name'],r['min_unit_copper']), ('ok',None,500))
        self.api.search_ko.assert_not_called()
        self.assertEqual(self.sql.count('BEGIN'),3)

    async def test_exact_freshness_boundary_and_stale_absence(self):
        self.now = T + m.GAP
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'ok')
        self.now += 1
        for q in ['42','9999','없는 물건']:
            r = await p.lookup(self.s,q)
            self.assertEqual((r['status'],r['min_unit_copper'],r['as_of']), ('stale',None,T))
        self.api.search_ko.assert_not_called()

    async def test_missing_price_distinct_from_unresolved_name(self):
        self.db.execute('DELETE FROM prices WHERE item=42')
        for q in ['마법 약초','42']:
            r = await p.lookup(self.s,q)
            self.assertEqual((r['status'],r['reason'],r['item_id'],r['name'],r['as_of']),
                             ('missing','no_buyout',42,'마법 약초',T))
        self.assertEqual((await p.lookup(self.s,'7000'))['reason'],'no_buyout')
        r = await p.lookup(self.s,'등록 안 된 이름')
        self.assertEqual((r['status'],r['reason'],r['item_id']), ('missing','unknown_name',None))
        self.api.search_ko.assert_called_once_with('등록 안 된 이름')

    async def test_legacy_other_market_is_never_used(self):
        self.db.execute("INSERT INTO proof VALUES (110,'alliance',0)")
        self.db.execute('INSERT INTO head VALUES (110,?)',(T,))
        self.db.executemany('INSERT INTO prices VALUES (110,?,1)', [(42,),(9999,)])
        self.assertEqual((await p.lookup(self.s,'42'))['min_unit_copper'],420)
        self.assertEqual((await p.lookup(self.s,'9999'))['reason'],'no_buyout')
        self.db.execute('DELETE FROM head WHERE house=113')
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')
        self.s.houses['horde'] = 110
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')

    async def test_override_witness_blocked_and_config_error(self):
        self.s.houses['horde'] = 114
        self.db.execute('INSERT INTO head VALUES (114,?)',(T,))
        self.db.execute('INSERT INTO prices VALUES (114,42,1)')
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')
        self.db.execute("INSERT INTO proof VALUES (114,'horde',0)")
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')
        self.s.witnesses['horde'] = 555
        self.db.execute('UPDATE proof SET witness=554 WHERE house=114')
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')
        self.db.execute('UPDATE proof SET witness=555 WHERE house=114')
        self.assertEqual((await p.lookup(self.s,'42'))['min_unit_copper'],1)
        self.s.blocked.add('horde')
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')
        self.s.blocked.clear()
        self.s.config_error = 'invalid'
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')

    async def test_duplicate_even_if_only_one_buyable_capped_deterministic_candidates(self):
        self.db.executemany('INSERT INTO names VALUES (?, ?, ?)', [(i,'마법 약초',T) for i in range(100,112)])
        r = await p.lookup(self.s,'마법 약초')
        self.assertEqual((r['status'],r['reason'],r['candidate_count'],r['candidates_truncated'],r['min_unit_copper']),
                         ('ambiguous','duplicate_name',13,True,None))
        self.assertEqual(r['candidates'][0], {'item_id':42,'name':'마법 약초'})
        self.assertLess(len(r['candidates']),13)
        self.api.search_ko.assert_not_called()

    async def test_unregistered_cached_name_resolved_and_reused_by_id(self):
        self.api.search_ko.return_value = [(50,'분홍 연꽃'),(501,'분홍 연꽃 씨앗')]
        for q in ['분홍 연꽃','분홍 연꽃','50']:
            r = await p.lookup(self.s,q)
            self.assertEqual((r['status'],r['name'],r['min_unit_copper']), ('ok','분홍 연꽃',500))
        self.api.search_ko.assert_called_once_with('분홍 연꽃')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM names').fetchone(), (2,))

    async def test_catalog_suggestions_and_duplicates_never_publish_price(self):
        self.api.search_ko.return_value = [(44,'작은 상자'),(45,'큰 상자')]
        r = await p.lookup(self.s,'상자')
        self.assertEqual((r['status'],r['reason'],r['candidate_count'],r['min_unit_copper']),
                         ('ambiguous','suggestions',2,None))
        self.s._price_name_cache.next_call = 0
        self.api.search_ko.return_value = [(44,'빨간 상자'),(45,'빨간 상자')]
        r = await p.lookup(self.s,'빨간 상자')
        self.assertEqual((r['status'],r['reason'],r['min_unit_copper']), ('ambiguous','duplicate_name',None))
        self.s._price_name_cache.next_call = 0
        class Page(list):
            truncated = True
        self.api.search_ko.return_value = Page([(44,'검은 상자')])
        r = await p.lookup(self.s,'검은 상자')
        self.assertEqual((r['status'],r['candidates_truncated'],r['min_unit_copper']), ('ambiguous',True,None))

    async def test_korean_token_noise_is_excluded_and_arcanite_is_exact(self):
        self.db.execute('INSERT INTO prices VALUES (113,12360,279900)')
        result = await p.lookup(self.s, '아케이나이트 주괴')
        self.assertEqual((result['status'], result['item_id'], result['min_unit_copper']), ('ok',12360,279900))
        self.api.search_ko.assert_not_called()
        self.api.search_ko.return_value = [(1, '낡은 그레이트소드'), (2, '라이트포지 주괴'), (3, '큰 마나 물약')]
        result = await p.lookup(self.s, '마나 물약')
        self.assertEqual(result['candidates'], [{'item_id':3, 'name':'큰 마나 물약'}])

    async def test_revalidates_snapshot_after_network_call(self):
        def slow_catalog(_):
            self.now = T + m.GAP + 1
            return [(50,'분홍 연꽃')]
        self.api.search_ko.side_effect = slow_catalog
        r = await p.lookup(self.s,'분홍 연꽃')
        self.assertEqual((r['status'],r['min_unit_copper']), ('stale',None))

    async def test_unavailable_or_absent_catalog_is_not_no_buyout(self):
        self.api.search_ko.side_effect = TimeoutError()
        self.assertEqual((await p.lookup(self.s,'분홍 연꽃'))['reason'],'unknown_name')
        self.s.api = object()
        self.assertEqual((await p.lookup(self.s,'분홍 연꽃'))['reason'],'unknown_name')

    async def test_literal_sql_input_only_and_bounds(self):
        for attack in ["' OR 1=1 --", "%", "'; DROP TABLE prices; --"]:
            r = await p.lookup(self.s,attack)
            self.assertEqual((r['reason'],r['min_unit_copper']), ('unknown_name',None))
        for q in ['', '0', str(2**63), '9'*1000]:
            self.assertEqual((await p.lookup(self.s,q))['reason'],'invalid_query')
        self.assertEqual((await p.lookup(self.s,'42'))['min_unit_copper'],420)
        self.api.search_ko.assert_not_called()

    async def test_absent_database_not_created(self):
        self.open.stop()
        missing = Path(__file__).parent / ('absent-' + uuid4().hex + '.sqlite3')
        self.s.dbpath = missing
        self.assertEqual((await p.lookup(self.s,'42'))['status'],'unavailable')
        self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()

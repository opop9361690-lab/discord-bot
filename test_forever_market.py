"""Offline synthetic API contract, estimator, SQLite and Horde-only ranking tests."""
import asyncio
import os
import tempfile
import unittest
from email.utils import formatdate
from unittest.mock import patch

import forever_market as m

T = 1800000000


def lot(a,i,q,p=10,t='LONG',commodity=False):
    row = {'id':a,'item':{'id':i},'quantity':q,'time_left':t}
    if p is not None:
        row['unit_price' if commodity else 'buyout'] = p
    return row


class Fake:
    def __init__(self):
        self.ts = T
        self.rows = {f:{} for f in m.F}
        self.fail = None
        self.validations = []
        self.requests = []
        self.names = []

    def validate(self,houses):
        self.validations.append(dict(houses))
        if set(houses) != {'horde'}:
            raise AssertionError('unexpected validation scope')

    def snapshot(self,f,h,now):
        self.requests.append((f,h))
        if f == self.fail:
            raise m.MarketError('수집 실패')
        return self.ts,self.rows[f]

    def name(self,item):
        self.names.append(item)
        return '시험 물품 '+str(item)


class Markets(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fd, self.db = tempfile.mkstemp(suffix='.sqlite3')
        os.close(fd)
        self.addCleanup(os.unlink,self.db)
        self.api = Fake()
        self.s = m.MarketService(self.db,m.PVP.copy(),{},self.api,{9,20},lambda:self.api.ts)

    async def test_quantity_expiry_prices_rank_and_restart(self):
        self.api.rows['horde'] = m.normalize([lot(1,9,3,10),lot(2,7,15,50,'SHORT'),lot(3,8,5,None),lot(4,17,9,30,'MEDIUM')],
            [lot(8,20,51,3,'SHORT',True),lot(9,9,5,50,'LONG',True)])
        await self.s.refresh()
        self.assertEqual((await self.s.board())['top'],[])
        self.api.ts += 3600
        self.api.rows['horde'] = m.normalize([lot(88,9,3,10),lot(89,9,1,57),lot(90,9,1,None)],
            [lot(8,20,40,3,'SHORT',True)])
        await self.s.refresh()
        b = await self.s.board()
        self.assertEqual((b['status'],b['coverage_hours']),('partial',1))
        self.assertEqual(set(b['houses']),{'horde'})
        self.assertEqual(b['houses']['horde'],{k:b[k] for k in ('status','as_of','coverage_hours')})
        self.assertEqual([(r['item_id'],r['units']) for r in b['top']],[(20,11),(9,8)])
        self.assertEqual(b['top'],b['raid'])
        self.assertEqual(b['top'][1]['horde'],{'units':8,'min_unit_copper':4})
        self.assertEqual(b['top'][0]['horde']['min_unit_copper'],3)
        self.assertEqual(b['top'][0]['name'],'시험 물품 20')
        restarted = m.MarketService(self.db,m.PVP,{},self.api,{20,9},lambda:self.api.ts)
        self.assertEqual(await restarted.board(),b)
        self.assertEqual(await restarted.refresh(),{'horde':'unchanged'})
        self.assertEqual((await restarted.report('horde'))['top'][0]['units'],11)
        with self.assertRaises(ValueError):
            await restarted.report('alliance')

    async def test_independent_top_twenty_ignore_legacy_alliance(self):
        # Old two-house DB: an Alliance-only bestseller and cheaper Alliance
        # stock for a shared item. Neither may influence Horde ranks or prices.
        with m.database(self.db) as db:
            db.execute("INSERT INTO proof VALUES (110,'alliance',0)")
            m.record(db,110,T,m.normalize([lot(1,9000,10000),lot(2,1,1000)],[]))
            m.record(db,110,T+3600,m.normalize([lot(3,1,1,1)],[]))
        raid = set(range(21,45)) | {9000}
        self.s = m.MarketService(self.db,{'horde':113,'alliance':110},{'alliance':123},self.api,raid,lambda:self.api.ts)
        self.api.fail = 'alliance'
        self.api.rows['horde'] = m.normalize([lot(i,i,50 if i<=22 else 10) for i in range(44,0,-1)],[])
        await self.s.refresh()
        self.api.ts += 3600
        self.api.rows['horde'] = {}
        await self.s.refresh()
        b = await self.s.board()
        self.assertEqual([r['item_id'] for r in b['top']],list(range(1,21)))
        self.assertEqual([r['item_id'] for r in b['raid']],list(range(21,41)))
        for row in b['top']+b['raid']:
            self.assertEqual(set(row),{'item_id','name','units','horde'})
            self.assertEqual(row['horde'],{'units':50 if row['item_id']<=22 else 10,'min_unit_copper':None})
            self.assertEqual(row['units'],row['horde']['units'])
        self.assertEqual(b['houses'],{'horde':{'status':'partial','coverage_hours':1,'as_of':T+3600}})
        self.assertEqual(self.api.validations,[{'horde':113}]*2)
        self.assertEqual(self.api.requests,[('horde',113)]*2)
        self.assertEqual(self.api.names,list(range(1,41)))
        with m.database(self.db) as db:
            self.assertEqual(db.execute('SELECT units FROM sales WHERE house=110 AND item=9000').fetchone(),(10000,))

    async def test_gap_stale_and_duplicate_do_not_create_sales(self):
        self.api.rows = {f:m.normalize([lot(1,9,3)],[]) for f in m.F}
        await self.s.refresh()
        self.api.ts += 7200
        self.assertEqual((await self.s.board())['status'],'stale')
        self.api.rows = {f:{} for f in m.F}
        await self.s.refresh()
        self.assertEqual((await self.s.board())['coverage_hours'],0)
        self.api.ts += 3600
        await self.s.refresh()
        self.assertEqual((await self.s.board())['top'],[])
        self.api.ts -= 60
        self.assertEqual((await self.s.refresh())['horde'],'unchanged')

    async def test_full_rolling_window(self):
        self.api.rows = {f:m.normalize([lot(2,9,77)],[]) for f in m.F}
        await self.s.refresh()
        self.api.rows = {f:{} for f in m.F}
        for _ in range(24):
            self.api.ts += 3600
            await self.s.refresh()
        b = await self.s.board()
        self.assertEqual((b['status'],b['coverage_hours'],b['top'][0]['units']),('ready',24,77))
        self.api.ts += 3600
        await self.s.refresh()
        self.assertEqual((await self.s.board())['top'],[])

    async def test_wrong_override_witness_rejected(self):
        self.s.houses['horde'] = 114
        self.s.witnesses['horde'] = 9001
        self.api.rows['horde'] = m.normalize([],[lot(9001,4,2,3,'LONG',True)])
        await self.s.refresh()
        self.assertEqual((await self.s.board())['houses']['horde']['status'],'unavailable')
        self.api.rows['horde'] = m.normalize([lot(9001,4,1)],[])
        await self.s.refresh()
        self.assertEqual((await self.s.board())['houses']['horde']['status'],'partial')
        self.s.witnesses.clear()
        self.api.rows['horde'] = {}
        self.api.ts += 3600
        await self.s.refresh()
        self.assertEqual((await self.s.board())['top'][0]['horde']['units'],1)
        with patch.object(self.api,'validate',side_effect=m.MappingError('경매장 식별 실패')):
            await self.s.refresh()
            self.assertEqual((await self.s.board())['status'],'unavailable')
            self.assertEqual((await self.s.board())['top'],[])

    async def test_conflicting_stored_house_identity_is_not_relabelled(self):
        with m.database(self.db) as db:
            db.execute("INSERT INTO proof VALUES (114,'alliance',9000)")
            m.record(db,114,T-3600,m.normalize([lot(1,9,1000)],[]))
        self.s.houses['horde'] = 114
        self.s.witnesses['horde'] = 123
        self.api.rows['horde'] = m.normalize([lot(123,10,1)],[])
        await self.s.refresh()
        b = await self.s.board()
        self.assertEqual((b['status'],b['top'],b['raid']),('unavailable',[],[]))
        with m.database(self.db) as db:
            self.assertEqual(db.execute('SELECT faction FROM proof WHERE house=114').fetchone(),('alliance',))

    async def test_only_alliance_history_cannot_publish(self):
        with m.database(self.db) as db:
            db.execute("INSERT INTO proof VALUES (110,'alliance',0)")
            m.record(db,110,T-3600,m.normalize([lot(1,9,100)],[]))
            m.record(db,110,T,{})
        self.api.fail = 'horde'
        self.assertEqual(set(await self.s.refresh()),{'horde'})
        b = await self.s.board()
        self.assertEqual(b['status'],'unavailable')
        self.assertEqual((b['top'],b['raid']),([],[]))
        self.assertEqual(b['houses'],{'horde':{'status':'unavailable','as_of':None,'coverage_hours':0}})


class Wire(unittest.TestCase):
    def setUp(self):
        self.api = m.Blizzard(None,None)
        self.stamp = {'Last-Modified':formatdate(T,usegmt=True)}
        self.routes = {'/data/wow/ruleset/1':({'id':1,'name':'PvP'},{}),
                       m.ROOT:({'auctions':[{'id':113,'name':m.LABEL['horde']},{'id':116,'name':'Blackwater Auction House'}]},{}),
                       m.ROOT+'113':({'id':113,'name':m.LABEL['horde'],'auctions':[lot(1,99,1)]},self.stamp),
                       m.ROOT+'113/commodities':({'auctions':[lot(1,100,50,5,'LONG',True)]},self.stamp)}
        self.api.get = lambda route:self.routes[route]

    def test_separate_endpoints_same_numeric_auction_id(self):
        self.api.validate(m.PVP)
        ts, rows = self.api.snapshot('horde',113,T)
        self.assertEqual(ts,T)
        self.assertEqual(rows[(0,1)][:2],(99,1))
        self.assertEqual(rows[(1,1)][:2],(100,50))
        with self.assertRaises(m.MarketError):
            self.api.validate({'horde':116})
        with self.assertRaises(m.MarketError):
            self.api.validate({'horde':110})
        self.routes['/data/wow/ruleset/1'][0]['name']='Normal'
        with self.assertRaises(m.MarketError):
            self.api.validate(m.PVP)

    def test_malformed_stale_and_mixed_feeds(self):
        c = m.ROOT+'113/commodities'
        with self.assertRaises(m.MarketError):
            self.api.snapshot('horde',113,T+7200)
        self.routes[c] = ({'auctions':[]},{'Last-Modified':formatdate(T-3600,usegmt=True)})
        with self.assertRaises(m.MarketError):
            self.api.snapshot('horde',113,T)
        self.routes[c] = ({},self.stamp)
        with self.assertRaises(m.MarketError):
            self.api.snapshot('horde',113,T)
        with self.assertRaises(m.MarketError):
            m.normalize([lot(1,3,1),lot(1,3,1)],[])

    def test_defaults_missing_secrets_and_invalid_override(self):
        with patch.dict(os.environ,{'WOW_PVP_ALLIANCE_HOUSE_ID':'broken','WOW_PVP_ALLIANCE_AUCTION_ID':'not-a-number'},clear=True):
            s = m.MarketService.from_env()
            self.assertEqual(s.houses,m.PVP)
            self.assertTrue(all('환경 변수' in msg for msg in asyncio.run(s.refresh()).values()))
        with patch.dict(os.environ,{'WOW_PVP_HORDE_HOUSE_ID':'invalid'},clear=True):
            self.assertEqual(asyncio.run(m.MarketService.from_env().board())['status'],'unavailable')


if __name__ == '__main__':
    unittest.main()

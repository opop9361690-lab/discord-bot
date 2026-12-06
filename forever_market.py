"""KR WoW: Forever PvP Horde auctions (stdlib, Python 3.9+).
Call refresh on startup/hourly; board reads SQLite only. Indexes can contain the
same houses for PvP and Normal. Defaults follow the community's KR-aware group
mapping (not Blizzard-published): https://auctionhouse.tk.gg/data/#markets .
Override IDs require an independent in-game KR PvP regular-auction ID witness.
Sources: https://us.forums.blizzard.com/en/blizzard/t/60334
https://github.com/jkc-be/goldbook/tree/main/docs/battlenet-api
https://wowfah.com/about#houses (ruleset labels can be provisional).
"""
import asyncio
import base64
import gzip
import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.request
from collections import Counter
from contextlib import closing, contextmanager
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

LOG = logging.getLogger(__name__)
F = ('horde',)
LABEL = {'horde':'Horde Auction House'}
PVP = {'horde':113}
TOP_LIMIT = 20
API = 'https://kr.api.blizzard.com'
ROOT = '/data/wow/ruleset/1/auctions/'
DAY, GAP = 86400, 5400
# Classic raid staples: potions, protection potions, flasks, food and weapon oils.
RAID = {13444,13446,13452,13454,13457,13458,13459,13461,13442,13510,
        13511,13512,13513,20007,20008,20520,20452,18254,13931,20748,20749}
NOTE = '판매량은 등록 건수가 아닌 추정 개수입니다. 취소가 섞일 수 있고, 만료 가능 매물·수집 공백·관측 사이에 등록되고 팔린 물량은 제외됩니다.'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS proof(house INTEGER PRIMARY KEY, faction TEXT NOT NULL, witness INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS head(house INTEGER PRIMARY KEY, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS active(house INTEGER, kind INTEGER, aid INTEGER, item INTEGER, qty INTEGER, price INTEGER, guaranteed INTEGER, PRIMARY KEY(house,kind,aid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS spans(house INTEGER, end INTEGER, start INTEGER, PRIMARY KEY(house,end)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sales(house INTEGER, end INTEGER, item INTEGER, units INTEGER, PRIMARY KEY(house,end,item)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS prices(house INTEGER, item INTEGER, price INTEGER, PRIMARY KEY(house,item)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS names(item INTEGER PRIMARY KEY, name TEXT, checked INTEGER NOT NULL);
'''


class MarketError(ValueError):
    """Safe (non-secret) board diagnostic."""


class MappingError(MarketError):
    """Identity conflict: suppress even recently cached rows until revalidated."""


def pos(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise MarketError('숫자 설정 또는 원본 형식 오류')
    return value


def label(doc, locale='en_US'):
    text = doc.get('name')
    return text.get(locale) if isinstance(text, dict) else text


class CatalogMatches(list):
    truncated = False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Blizzard:
    def __init__(self, client, secret):
        self.client, self.secret = client, secret
        self.token, self.until = '', 0
        self.http = urllib.request.build_opener(NoRedirect())

    def request(self, url, auth, data=None):
        headers = {'Authorization': auth, 'Accept-Encoding':'gzip', 'Accept':'application/json',
                   'User-Agent':'ForeverMarket/1.0'}
        with self.http.open(urllib.request.Request(url, data=data, headers=headers), timeout=25) as r:
            stream = gzip.GzipFile(fileobj=r) if r.headers.get('Content-Encoding') == 'gzip' else r
            raw = stream.read(64*1024*1024+1)
            if len(raw) > 64*1024*1024:
                raise MarketError('원본 응답 크기 초과')
            return json.loads(raw), r.headers

    def get(self, route, ns='dynamic-forever-kr', locale='en_US', *, params=None):
        if not self.client or not self.secret:
            raise MarketError('블리자드 API 환경 변수 미설정')
        for attempt in range(2):
            if time.monotonic() >= self.until:
                basic = base64.b64encode((self.client+':'+self.secret).encode()).decode()
                info, _ = self.request('https://oauth.battle.net/token','Basic '+basic,b'grant_type=client_credentials')
                self.token = info['access_token']
                self.until = time.monotonic()+max(1,int(info['expires_in'])-60)
            try:
                return self.request(API+route+'?'+urlencode({**(params or {}),'namespace':ns,'locale':locale}), 'Bearer '+self.token)
            except urllib.error.HTTPError as exc:
                if exc.code != 401 or attempt:
                    raise
                self.until = 0

    def validate(self, houses):
        rules, _ = self.get('/data/wow/ruleset/1')
        if rules.get('id') != 1 or label(rules) != 'PvP':
            raise MappingError('한국 전쟁 규칙 확인 실패')
        try:
            index, _ = self.get(ROOT)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            index, _ = self.get(ROOT+'index')
        house = houses['horde']
        if [label(x) for x in index['auctions'] if isinstance(x,dict) and x.get('id') == house] != [LABEL['horde']]:
            raise MappingError('설정한 경매장 ID가 호드 경매장과 일치하지 않습니다')

    def snapshot(self, faction, house, now):
        route = ROOT+str(house)
        reg, rh = self.get(route)
        if reg.get('id') != house or label(reg) != LABEL[faction]:
            raise MappingError('경매장 응답 식별 불일치')
        com, ch = self.get(route+'/commodities')
        stamps = [int(parsedate_to_datetime(h['Last-Modified']).timestamp()) for h in (rh,ch)]
        if abs(stamps[0]-stamps[1]) > 120 or min(stamps) < now-GAP or max(stamps) > now+120:
            raise MarketError('오래되거나 시각이 다른 일반/상품 스냅샷')
        # Missing arrays can mean empty house, but never infer mass sales from
        # a lost field. Leave the last complete snapshot intact instead.
        if not all(isinstance(d.get('auctions'),list) for d in (reg,com)):
            raise MarketError('일반/상품 매물 배열 누락')
        return max(stamps), normalize(reg['auctions'],com['auctions'])

    def search_ko(self, query):
        """One bounded Blizzard catalog request; no price data comes from this endpoint."""
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 100:
            return []
        doc, _ = self.get('/data/wow/search/item', 'static-forever-kr', 'ko_KR',
                          params={'name.ko_KR':query.strip(), '_page':1, '_pageSize':50, 'orderby':'id'})
        rows = doc.get('results')
        if not isinstance(rows, list):
            raise MarketError('한국어 품목 검색 결과 형식 오류')
        out = CatalogMatches()
        out.truncated = bool(doc.get('resultCountCapped') or doc.get('pageCount', 1) > 1 or len(rows) > 50)
        for row in rows[:50]:
            data = row.get('data') if isinstance(row, dict) else None
            if not isinstance(data, dict):
                continue
            item_id, ko = data.get('id'), label(data, 'ko_KR')
            if type(item_id) is int and 0 < item_id < 2**63 and isinstance(ko, str) and 0 < len(ko) <= 160:
                out.append((item_id, ko))
        return out

    def name(self, item):
        for ns in ('static-forever-kr','static-classic1x-kr'):
            try:
                data, _ = self.get('/data/wow/item/'+str(item),ns,'ko_KR')
                if data.get('id') == item and isinstance(label(data,'ko_KR'),str) and label(data,'ko_KR'):
                    return label(data,'ko_KR')[:160]
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
        return None


def normalize(regular, commodities):
    rows = {}
    for kind, listings in enumerate((regular,commodities)):
        for ent in listings:
            key = (kind,pos(ent['id']))
            item, qty = pos(ent['item']['id']), pos(ent['quantity'])
            if kind:
                price = pos(ent['unit_price'])
            else:
                total = ent.get('buyout') or 0
                price = (pos(total)+qty-1)//qty if total else None
            # Round whole-stack prices up to one copper. Never use an opening bid.
            guaranteed = {'SHORT':0,'MEDIUM':1800,'LONG':7200,'VERY_LONG':43200}.get(ent.get('time_left'),0)
            if key in rows:
                raise MarketError('중복 경매 ID')
            rows[key] = (item,qty,price,guaranteed)
    return rows


@contextmanager
def database(dbpath):
    with closing(sqlite3.connect(dbpath,timeout=20)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(SCHEMA)
        with db:
            yield db


def record(db, house, ts, rows):
    old = db.execute('SELECT ts FROM head WHERE house=?',(house,)).fetchone()
    if old and old[0] >= ts:
        return 'unchanged'
    if old and ts-old[0] <= GAP:
        gap = ts-old[0]
        sold = Counter()
        for k,a,i,q,p,g in db.execute('SELECT kind,aid,item,qty,price,guaranteed FROM active WHERE house=?',(house,)):
            current = rows.get((k,a))
            if current is None:
                if p is not None and g > gap+120:
                    sold[i] += q
            elif k and current[0] == i and current[2] == p and q > current[1]:
                sold[i] += q-current[1]  # still active; cannot have expired
        db.executemany('INSERT INTO sales VALUES (?,?,?,?)',((house,ts,i,q) for i,q in sold.items()))
        db.execute('INSERT INTO spans VALUES (?,?,?)',(house,ts,old[0]))
    db.execute('DELETE FROM active WHERE house=?',(house,))
    db.executemany('INSERT INTO active VALUES (?,?,?,?,?,?,?)',((house,k,a,*v) for (k,a),v in rows.items()))
    db.execute('DELETE FROM prices WHERE house=?',(house,))
    db.execute('INSERT INTO prices SELECT house,item,MIN(price) FROM active WHERE house=? AND price IS NOT NULL GROUP BY item',(house,))
    db.execute('INSERT OR REPLACE INTO head VALUES (?,?)',(house,ts))
    for table in ('spans','sales'):
        db.execute('DELETE FROM '+table+' WHERE house=? AND end<=?',(house,ts-DAY-GAP))
    return 'updated'


def diagnostic(exc):
    if isinstance(exc, MarketError):
        return str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        return '블리자드 HTTP '+str(exc.code)
    return '수집/저장 오류 ('+type(exc).__name__+')'


class MarketService:
    def __init__(self, dbpath, houses, witnesses, api, raid_ids=None, clock=time.time):
        self.dbpath = dbpath
        self.houses = {f:houses[f] for f in F if f in houses}
        self.witnesses = {f:witnesses[f] for f in F if f in witnesses}
        self.api, self.clock = api, clock
        self.raid = frozenset(RAID if raid_ids is None else raid_ids)
        self.config_error = ''
        self.errors = {}
        self.blocked = set()
        self.lock = asyncio.Lock()

    @classmethod
    def from_env(cls):
        api = Blizzard(os.getenv('BLIZZARD_CLIENT_ID'),os.getenv('BLIZZARD_CLIENT_SECRET'))
        service = cls(os.getenv('WOW_MARKET_DB') or 'forever-market.sqlite3',{},{},api)
        try:
            for f in F:
                prefix = 'WOW_PVP_'+f.upper()
                h = os.getenv(prefix+'_HOUSE_ID',str(PVP[f]))
                service.houses[f] = pos(int(h))
                witness = os.getenv(prefix+'_AUCTION_ID')
                if witness:
                    service.witnesses[f] = pos(int(witness))
            if 'WOW_RAID_ITEM_IDS' in os.environ:
                ids = os.environ['WOW_RAID_ITEM_IDS'].split(',')
                if len(ids) > 500:
                    raise MarketError('레이드 물품은 500개 이하로 설정하세요')
                service.raid = frozenset(pos(int(v.strip())) for v in ids)
        except (ValueError,OverflowError) as exc:
            service.config_error = str(exc) if isinstance(exc,MarketError) else '경매장/레이드 숫자 설정 오류'
        return service

    async def refresh(self):
        async with self.lock:
            return await asyncio.to_thread(self._refresh)

    def _refresh(self):
        try:
            if self.config_error:
                raise MarketError(self.config_error)
            self.api.validate(self.houses)
        except Exception as exc:
            if isinstance(exc,MappingError):
                self.blocked.update(F)
            self.errors = {f:diagnostic(exc) for f in F}
            return dict(self.errors)
        result = {}
        for f in F:
            try:
                h = self.houses[f]
                ts, rows = self.api.snapshot(f,h,int(self.clock()))
                with database(self.dbpath) as db:
                    db.execute('BEGIN IMMEDIATE')
                    proof = db.execute('SELECT faction,witness FROM proof WHERE house=?',(h,)).fetchone()
                    # Never relabel historical data if a stored house ID conflicts.
                    if proof and proof[0] != f:
                        raise MappingError('저장된 경매장 식별 정보가 호드와 일치하지 않습니다')
                    witness = self.witnesses.get(f)
                    if not proof or (witness and witness != proof[1]):
                        # Zero = community-mapped default plus live faction label; a
                        # nonzero witness = independently observed in-game auctionID.
                        if (h != PVP[f] or witness) and (0,witness) not in rows:
                            raise MappingError('한국 전쟁 대도시의 일반 매물 auctionID로 경매장 최초 확인 필요')
                        db.execute('INSERT OR REPLACE INTO proof VALUES (?,?,?)',(h,f,witness or 0))
                    result[f] = record(db,h,ts,rows)
                del rows
                self.errors.pop(f,None)
                self.blocked.discard(f)
            except Exception as exc:
                if isinstance(exc,MappingError):
                    self.blocked.add(f)
                self.errors[f] = result[f] = diagnostic(exc)
                LOG.warning('Forever market %s: %s',f,result[f])
        # Only resolve items actually selected; cache 404s briefly and keep previous
        # data when name lookup fails. Public board reads never perform a request.
        try:
            board = self._view()
            wanted = {x['item_id'] for x in board['top']+board['raid']}
            now = int(self.clock())
            with database(self.dbpath) as db:
                known = {i for i, in db.execute('SELECT item FROM names WHERE name IS NOT NULL OR checked>?',(now-DAY,))}
            for item in sorted(wanted-known):
                name = self.api.name(item)
                with database(self.dbpath) as db:
                    db.execute('INSERT OR REPLACE INTO names VALUES (?,?,?)',(item,name,now))
        except Exception as exc:
            LOG.warning('Forever market names: %s',diagnostic(exc))
        return result

    async def board(self):
        return await asyncio.to_thread(self._view)

    async def report(self,faction):
        if faction not in F:
            raise ValueError('unknown faction')
        out = await self.board()
        for key in ('top','raid'):
            out[key] = [{**r[faction],'name':r['name'],'item_id':r['item_id']} for r in out[key]]
        out['faction'] = faction
        return out

    def _view(self):
        now = int(self.clock())
        state = {'as_of':None,'coverage_hours':0.0,'status':'unavailable'}
        out = {'houses':{'horde':state},**state,'top':[],'raid':[],'note':NOTE}
        if self.config_error:
            out['note'] = self.config_error+'. '+NOTE
            return out
        try:
            house = self.houses['horde']
            witness = self.witnesses.get('horde')
            with database(self.dbpath) as db:
                db.execute('BEGIN')
                last = None if 'horde' in self.blocked else db.execute(
                    "SELECT ts FROM head JOIN proof USING(house) WHERE house=? AND faction='horde' AND (? IS NULL OR witness=?)",
                    (house,witness,witness)).fetchone()
                if last:
                    ts, = last
                    stale = now-ts > GAP
                    anchor = now if stale else ts
                    start = anchor-DAY
                    seconds, = db.execute('SELECT COALESCE(SUM(end-max(start,?)),0) FROM spans WHERE house=? AND end>? AND end<=?',
                                          (start,house,start,anchor)).fetchone()
                    state.update(as_of=ts, coverage_hours=min(DAY,seconds)/3600,
                                 status='stale' if stale else ('ready' if seconds>=DAY-120 else 'partial'))
                    out.update(state)
                reasons = [self.errors['horde']] if 'horde' in self.errors else []
                if state['status'] in ('unavailable','stale') or not state['coverage_hours']:
                    reasons.append('호드 경매장에 최근 비교 가능한 관측이 있어야 순위를 표시합니다')
                out['note'] = ('. '.join(reasons)+'. ' if reasons else '')+NOTE
                if state['status'] in ('unavailable','stale') or not state['coverage_hours']:
                    return out
                for key,selection in [('top',None),('raid',sorted(self.raid))]:
                    if selection == []:
                        continue
                    restrict = '' if selection is None else ' AND item IN ('+','.join('?' for _ in selection)+')'
                    # Rank each list separately, then join only its selected rows.
                    q = '''WITH ranked AS (
                              SELECT item,SUM(units) AS n FROM sales WHERE house=? AND end>? AND end<=?'''+restrict+'''
                              GROUP BY item ORDER BY n DESC,item ASC LIMIT ?)
                           SELECT r.item,r.n,names.name,prices.price FROM ranked r
                           LEFT JOIN names ON names.item=r.item
                           LEFT JOIN prices ON prices.item=r.item AND prices.house=?
                           ORDER BY r.n DESC,r.item ASC'''
                    for item,units,name,price in db.execute(q,(house,start,anchor,*(selection or []),TOP_LIMIT,house)):
                        out[key].append({'item_id':item,'name':name or '아이템 #'+str(item),'units':units,
                                         'horde':{'units':units,'min_unit_copper':price}})
        except Exception as exc:
            state['status'] = 'unavailable'
            out.update(status='unavailable',top=[],raid=[],note=diagnostic(exc)+'. '+NOTE)
        return out

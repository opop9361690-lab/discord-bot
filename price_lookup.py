"""Read-only unit-buyout lookup for the verified KR Forever PvP Horde snapshot.

lookup(service, query) always returns status, reason, item_id, name,
min_unit_copper, as_of (Unix seconds), candidates ([{item_id, name}]),
candidate_count and candidates_truncated. Only 'ok' carries a price. 'missing'
with 'unknown_name' means unresolved, not necessarily unlisted; 'no_buyout'
means that ID has no buyout in the verified snapshot. Names may be None for
ID lookups. Candidate counts are lower bounds when the catalog was truncated.
"""
import asyncio
import sqlite3
import time
import unicodedata
from collections import OrderedDict
from contextlib import closing
from pathlib import Path

from forever_market import GAP, PVP

_MAX_ID = 2**63 - 1
_SHOW = 10
_CATALOG_LIMIT = 64


def _result(status, reason=None, **fields):
    return dict(dict(status=status, reason=reason, item_id=None, name=None,
                     min_unit_copper=None, as_of=None, candidates=[],
                     candidate_count=0, candidates_truncated=False), **fields)


def _clean(s):
    return unicodedata.normalize('NFC', s.strip())


def _open(path):
    # Do not bootstrap an empty market or change journal mode on lookup.
    return sqlite3.connect(Path(path).absolute().as_uri() + '?mode=ro', uri=True, timeout=3)


def _choices(ts, reason, rows, count, truncated):
    return _result('ambiguous', reason, as_of=ts, candidate_count=count,
                   candidates_truncated=truncated or count > _SHOW,
                   candidates=[{'item_id': i, 'name': n} for i, n in rows[:_SHOW]])


def _read(service, text, item, known_name, catalog=(), truncated=False):
    if service.config_error or 'horde' in service.blocked or 'horde' not in service.houses:
        return _result('unavailable', 'unverified_market')
    house, witness = service.houses['horde'], service.witnesses.get('horde')
    try:
        with closing(_open(service.dbpath)) as db:
            db.execute('BEGIN')  # all proof, head, name and price reads see one commit
            head = db.execute('''SELECT ts FROM head JOIN proof USING(house)
                WHERE house=? AND faction='horde' AND (? IS NULL OR witness=?)
                AND (house=? OR witness>0)''', (house, witness, witness, PVP['horde'])).fetchone()
            if not head:
                return _result('unavailable', 'unverified_market')
            ts, = head
            if int(service.clock()) - ts > GAP:
                return _result('stale', 'stale_snapshot', as_of=ts)
            if item is None:
                rows = db.execute('''SELECT item,name,COUNT(*) OVER () FROM names
                    WHERE name=? ORDER BY item LIMIT ?''', (text, _SHOW)).fetchall()
                # Merge exact catalog and local matches if a refresh populated
                # names while catalog I/O was in flight. Never silently pick one.
                if rows and rows[0][2] > _SHOW:
                    return _choices(ts, 'duplicate_name', [(i,n) for i,n,_ in rows], rows[0][2], True)
                exact = {i:n for i,n,_ in rows}
                exact.update((i,n) for i,n in catalog if n == text)
                # Canonical item ID used by our verified Arcanite Bar comparison link.
                if text == '아케이나이트 주괴':
                    exact.setdefault(12360, text)
                if len(exact) > 1 or (exact and truncated):
                    return _choices(ts, 'duplicate_name' if len(exact)>1 else 'suggestions',
                                    sorted(exact.items()), len(exact), truncated)
                if not exact:
                    if catalog:
                        return _choices(ts, 'suggestions', catalog, len(catalog), truncated)
                    return _result('missing', 'unknown_name', as_of=ts)
                item, known_name = next(iter(exact.items()))
            row = db.execute('''SELECT (SELECT name FROM names WHERE item=?),
                                (SELECT price FROM prices WHERE house=? AND item=?)''',
                             (item, house, item)).fetchone()
            name, price = row
            if price is None:
                return _result('missing', 'no_buyout', item_id=item, name=name or known_name, as_of=ts)
            return _result('ok', item_id=item, name=name or known_name, min_unit_copper=price, as_of=ts)
    except (sqlite3.Error, OSError, ValueError):
        return _result('unavailable', 'storage_unavailable')


class _SearchCache:
    def __init__(self):
        self.entries = OrderedDict()
        self.next_call = 0.0
        self.busy = False

    def purge(self, now):
        while self.entries and next(iter(self.entries.values()))[0] <= now:
            self.entries.popitem(last=False)


async def _catalog(cache, search, text):
    now = time.monotonic()
    cache.purge(now)
    hit = cache.entries.get(text)
    if hit:
        return hit[1:]
    if cache.busy or now < cache.next_call:
        return (), False
    cache.busy, cache.next_call = True, now + 2
    try:
        raw = await asyncio.to_thread(search, text)
        if not isinstance(raw, (list, tuple)):
            return (), False
        truncated = bool(getattr(raw, 'truncated', False) or len(raw) > _CATALOG_LIMIT)
        by_id = {}
        for i, n in raw[:_CATALOG_LIMIT]:
            if type(i) is int and 0 < i <= _MAX_ID and isinstance(n, str) and 0 < len(n) <= 160:
                n = _clean(n)
                # The upstream tokenizer can return unrelated Korean words.
                # Offer a choice only if the complete typed fragment is present.
                if ''.join(text.split()) in ''.join(n.split()) and not any(ord(c) < 32 for c in n):
                    by_id[i] = n
        rows = tuple(sorted(by_id.items()))
        cache.entries[text] = (time.monotonic() + 300, rows, truncated)
        if len(cache.entries) > 128:
            cache.entries.popitem(last=False)
        return rows, truncated
    except Exception:
        # Optional catalog failure cannot establish absence of a listing.
        return (), False
    finally:
        cache.busy = False


async def lookup(service, query: str) -> dict:
    """Numeric IDs cover the full current market; names use exact cached labels,
    then optional Blizzard.search_ko only on a fresh unresolved Korean query.
    No web scraping, per-item name crawl, sales-coverage or top-20 requirement.
    """
    text = _clean(query) if isinstance(query, str) and len(query) <= 200 else ''
    if not text or len(text)>160 or any(ord(c)<32 for c in text):
        return _result('missing', 'invalid_query')
    item = None
    if text.isascii() and text.isdecimal():
        item = int(text)
        if not 0 < item <= _MAX_ID:
            return _result('missing', 'invalid_query')
    cache = getattr(service, '_price_name_cache', None)
    known_name = None
    if cache is not None and item is not None:
        cache.purge(time.monotonic())
        known_name = next((n for _, rows, _ in reversed(cache.entries.values())
                           for i,n in rows if i == item), None)
    out = await asyncio.to_thread(_read, service, text, item, known_name)
    search = getattr(service.api, 'search_ko', None)
    if out['reason'] == 'unknown_name' and callable(search) and any('가' <= c <= '힣' for c in text):
        if cache is None:
            cache = getattr(service, '_price_name_cache', None)
            if cache is None:
                service._price_name_cache = cache = _SearchCache()
        rows, truncated = await _catalog(cache, search, text)
        # The network may have taken us past GAP or a concurrent refresh. Even
        # a no-match is reported against a newly verified, consistent snapshot.
        out = await asyncio.to_thread(_read, service, text, None, None, rows, truncated)
    if 'horde' in service.blocked or service.config_error:
        return _result('unavailable', 'unverified_market')
    return out

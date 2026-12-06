"""Single-message KR PvP market board. No Discord or backend work unless enabled."""
import asyncio
import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone

LOG = logging.getLogger(__name__)
HOUR = 3600
KST = timezone(timedelta(hours=9))
CHANNEL_NAME = '경매장시세'
DEFAULT_GUILD = 1462029945034375181
# Stable ownership marker, independent of display data and software version.
MARKER = 'KR PvP 경매장 시세판'
SECTIONS = (('raid', '레이드 준비물'), ('top', '전체 품목'))
ROW_LIMIT = 20
COLUMN_LABELS = '개당 최저가 / 일일 판매량 추정치'
COLOR = 0x365B79
STATUS = {'ready': '정상', 'partial': '관측 부족', 'stale': '오래된 자료',
          'unavailable': '자료 없음'}


def clean(value, limit):
    text = ' '.join(str(value or '').split())[:limit]
    return text.translate(str.maketrans('@<>*_~|[]`', '＠＜＞＊＿～｜［］ˋ'))


def stamp(epoch):
    if epoch is None:
        return '관측 없음'
    return datetime.fromtimestamp(epoch, KST).strftime('%Y-%m-%d %H:%M:%S KST')


def money(copper):
    if type(copper) is not int or copper <= 0:
        return '매물 미확인'
    gold, rest = divmod(copper, 10000)
    silver, copper = divmod(rest, 100)
    return f'{gold:,}골 {silver}실 {copper}코'


def faction_value(cell, house):
    state = house.get('status')
    if state not in ('ready', 'partial'):
        return STATUS.get(state, '자료 없음') + ' · 가격/수량 미표시'
    units = cell.get('units')
    qty = '관측 부족'
    if type(units) is int and units >= 0 and (state == 'ready' or units > 0):
        qty = f'{units:,}개' + (' (부분 관측)' if state == 'partial' else '')
    return f"{money(cell.get('min_unit_copper'))} / {qty}"


def utf16len(text):
    return len(text.encode('utf-16-le')) // 2


def fit_label(text, limit, item_id):
    if utf16len(text) <= limit:
        return text
    # Keep the rank at the start, and retain an exact identifier if a name is shortened.
    suffix = f'… #{item_id}'
    prefix = text.encode('utf-16-le')[:2 * (limit - utf16len(suffix))]
    return prefix.decode('utf-16-le', errors='ignore') + suffix


def filename(key):
    return f'kr-pvp-market-{key}.png'


def payload(board, images):
    """Use exact alt text when it fits; otherwise put actual rows in embed fields."""
    house = (board.get('houses') or {}).get('horde') or {}
    lines = [f"호드 상태: {STATUS.get(house.get('status'), '자료 없음')}",
             f"자료 기준: {stamp(house.get('as_of'))}",
             '최근 24시간의 호드 판매량 추정치 순위입니다. 실거래 확정 수량이 아닙니다.']
    note = clean(board.get('note'), 320)
    # Ignore old combined-house diagnostics; they do not describe Horde coverage.
    if note and not re.search(r'alliance|얼라|양\s*진영|두\s*진영|모든 대상 진영', note, re.I):
        lines.append(note)
    if board.get('refresh_failed'):
        lines.append('이번 수집 실패. 마지막 관측 자료입니다.')
    embeds = [{'title': 'KR PvP 경매장 · 호드 시세', 'description': '\n'.join(lines), 'color': COLOR}]
    alts, visible = {}, []
    for key, title in SECTIONS:
        section = {'title': f'호드 {title} TOP {ROW_LIMIT}', 'color': COLOR}
        embeds.append(section)
        entries = []
        for rank, row in enumerate((board.get(key) or [])[:ROW_LIMIT], 1):
            item_id = int(row['item_id'])
            name = clean(row.get('name'), 1024) or f'아이템 #{item_id}'
            field = {'name': f'{rank}. {name}', 'value': faction_value(row.get('horde') or {}, house),
                     'inline': False}
            entries.append((field, item_id))
        if not entries:
            section['description'] = '순위를 표시할 관측 자료가 없습니다.'
            continue
        section['description'] = COLUMN_LABELS
        if images.get(key):
            section['image'] = {'url': 'attachment://' + filename(key)}
            alt = '\n'.join([section['title'], COLUMN_LABELS, *(
                f"{f['name']}: {f['value']}" for f, _ in entries)])
            if utf16len(alt) <= 1024:
                alts[key] = alt
                continue  # Do not repeat the same table in fields as well as alt text.
            alts[key] = f"{section['title']}. 각 순위의 품목명, 가격과 수량은 이 표의 텍스트 필드에 있습니다."
        section['fields'] = [field for field, _ in entries]
        visible.extend(entries)

    # Discord's 6000-character limit is per MESSAGE, not per embed. Reserve exact
    # values and titles first. Short names return their unused share to long ones.
    budget = 6000 - sum(utf16len(e['title']) + utf16len(e['description']) for e in embeds)
    budget -= sum(utf16len(f['value']) for f, _ in visible)
    for remaining, (field, item_id) in zip(range(len(visible), 0, -1),
            sorted(visible, key=lambda entry: utf16len(entry[0]['name']))):
        field['name'] = fit_label(field['name'], min(256, budget // remaining), item_id)
        budget -= utf16len(field['name'])
    return embeds, alts


def render(board):
    return payload(board, {})[0]


def load_icon_reader():
    from market_item_icons import item_icons
    return item_icons


def draw(board, icons, key):
    from market_table_image import render_section
    return render_section(board, icons, key)


async def board_images(service, board):
    keys = [key for key, _ in SECTIONS if board.get(key)]
    icons, images = {}, {}
    if service is not None and keys:
        try:
            item_icons = await asyncio.to_thread(load_icon_reader)
            icons = await item_icons(service, board)
        except Exception as exc:
            LOG.warning('market icons unavailable (%s)', type(exc).__name__)
    for key in keys:
        try:
            png = await asyncio.to_thread(draw, board, icons or {}, key)
            if png:
                images[key] = png
        except Exception as exc:
            LOG.warning('market %s image unavailable (%s)', key, type(exc).__name__)
    return images


def owns(message, bot_id):
    return (message.author.id == bot_id and message.webhook_id is None
            and message.content == MARKER)


class Publisher:
    def __init__(self, bot, guild_id, channel_id):
        self.bot, self.guild_id, self.channel_id = bot, guild_id, channel_id
        self.message_id = None
        self.lock = asyncio.Lock()

    async def channel(self):
        import discord
        ch = await self.bot.fetch_channel(self.channel_id)
        if (not isinstance(ch, discord.TextChannel) or ch.type != discord.ChannelType.text
                or ch.id != self.channel_id or ch.guild.id != self.guild_id
                or not ch.name.endswith(CHANNEL_NAME)):
            raise ValueError('configured channel is not the expected guild text channel')
        perm = ch.permissions_for(ch.guild.me)
        # Without Read Message History Discord may return an EMPTY history, not an error.
        if not (perm.view_channel and perm.read_message_history and perm.send_messages
                and perm.embed_links and getattr(perm, 'pin_messages', perm.manage_messages)):
            raise PermissionError('missing board permissions')
        return ch

    async def publish(self, ch, data, service=None):
        import discord
        async with self.lock:
            bot_id = self.bot.user.id
            msg = None
            if self.message_id is not None:
                try:
                    msg = await ch.fetch_message(self.message_id)
                except discord.NotFound as exc:
                    if exc.code != 10008:  # Unknown Message, not Unknown Channel, etc.
                        raise
                if msg is not None and not owns(msg, bot_id):
                    raise ValueError('saved board no longer matches ownership marker')
            if msg is None:
                # Restart, deleted message, lost send response, or send-before-pin crash.
                # An incomplete/failed history scan must never be treated as an empty channel.
                async for candidate in ch.history(limit=None):
                    if owns(candidate, bot_id):
                        msg = candidate
                        break
            images = {}
            if getattr(ch.permissions_for(ch.guild.me), 'attach_files', False):
                images = await board_images(service, data)

            async def update(embeds, files):
                opts = dict(embeds=[discord.Embed.from_dict(d) for d in embeds],
                            allowed_mentions=discord.AllowedMentions.none())
                if msg is None:
                    if files:
                        opts['files'] = files
                    return await ch.send(MARKER, silent=True, nonce=str(self.channel_id), **opts)
                # Explicit replacement, including [] when transitioning to text.
                await msg.edit(attachments=files, **opts)
                return msg

            embeds, alts = payload(data, images)
            files = []
            try:
                for key, alt in alts.items():
                    files.append(discord.File(io.BytesIO(images[key]), filename=filename(key), description=alt))
                try:
                    msg = await update(embeds, files)
                except discord.Forbidden as exc:
                    if not files or exc.code != 50013:  # Never duplicate an ambiguous send.
                        raise
                    msg = await update(render(data), [])
            finally:
                for file in files:
                    file.close()
            self.message_id = msg.id  # A failed pin must not create another post.
            if not msg.pinned:
                await msg.pin(reason='경매장 시세판 고정')


def make_service():
    from forever_market import MarketService
    return MarketService.from_env()


async def run(bot, guild_id, channel_id):
    pub = Publisher(bot, guild_id, channel_id)
    market = None
    while not bot.is_closed():
        try:
            await bot.wait_until_ready()
            ch = await pub.channel()
            try:
                if market is None:
                    market = await asyncio.to_thread(make_service)
                    bot._kr_pvp_horde_market = market  # share verified mapping, freshness and cache with /시세
                failed = False
                try:
                    await market.refresh()
                except Exception as exc:
                    LOG.warning('market refresh deferred (%s)', type(exc).__name__)
                    failed = True
                board = await market.board()
                if failed:
                    board = dict(board, refresh_failed=True)
            except Exception as exc:
                LOG.warning('market data unavailable (%s)', type(exc).__name__)
                board = {'status': 'unavailable', 'note': '수집 상태를 확인할 수 없습니다.'}
            await pub.publish(ch, board, market)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('market board update deferred (%s)', type(exc).__name__)
        await asyncio.sleep(HOUR)


def install(bot, guild_id=DEFAULT_GUILD):
    """Synchronous setup_hook entry point. Register once; never block bot startup."""
    raw = os.environ.get('AUCTION_CHANNEL_ID', '').strip()
    if not re.fullmatch(r'[1-9][0-9]{0,19}', raw) or int(raw) >= 2**64:
        return
    attr = '_forever_market_board_ready'
    if getattr(bot, attr, None) is not None:
        return
    task = None

    async def ready():
        nonlocal task
        if task is None or task.done():
            task = asyncio.create_task(run(bot, guild_id, int(raw)), name='auction-market-board')

    bot.add_listener(ready, 'on_ready')
    setattr(bot, attr, ready)

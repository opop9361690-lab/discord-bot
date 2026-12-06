"""Guild-only price lookup. wowfah is a user-clicked link, not a price source."""
import logging
from urllib.parse import urlencode

import discord
from discord import app_commands

from market_board import clean, money, stamp
from price_lookup import lookup

LOG = logging.getLogger(__name__)
HOUSE = 'https://wowfah.com/kr/pvp/horde'
# Verified item links only. Never invent a slug from a Korean translation.
VERIFIED = {12360: 'arcanite-bar'}


def comparison(item_id, name, query):
    if item_id in VERIFIED:
        return HOUSE + '/item/' + VERIFIED[item_id]
    term = name or (query if not query.strip().isdecimal() else '')
    return HOUSE + ('?' + urlencode({'q': term[:160]}) if term else '')


def present(result, query):
    state = result['status']
    item_id, name = result.get('item_id'), result.get('name')
    label = clean(name or (f'아이템 #{item_id}' if item_id else query), 100)
    embed = discord.Embed(title=f'{label} · 한국 PvP 호드', colour=0x365B79)
    if state == 'ok':
        embed.description = f"개당 최저 즉시 구매가: **{money(result['min_unit_copper'])}**"
    elif state == 'ambiguous':
        embed.description = '이름이 비슷하거나 같은 품목이 있어요. 아래에서 선택하거나 아이템 ID로 다시 조회해 주세요.'
    elif state == 'missing' and result.get('reason') == 'no_buyout':
        embed.description = '이번 관측에서 이 품목의 즉시 구매 매물을 확인하지 못했어요.'
    elif state == 'missing':
        embed.description = '일치하는 품목을 확인하지 못했어요. 정확한 한글 이름이나 아이템 ID로 다시 조회해 주세요.'
    elif state == 'stale':
        embed.description = '관측 자료가 오래되어 현재 가격은 표시하지 않아요.'
    else:
        embed.description = '검증된 호드 시세를 지금 확인할 수 없어요. 잠시 뒤 다시 조회해 주세요.'
    if result.get('as_of') is not None:
        embed.add_field(name='가격 관측 시각', value=stamp(result['as_of']), inline=False)
    embed.set_footer(text='가격 출처: 블리자드 경매장 · 디코지기 봇 관측 | wowfah는 비교용 외부 링크입니다.')
    return embed, comparison(item_id, name, query)


async def checked(service, query):
    if service is not None:
        try:
            return await lookup(service, query)
        except Exception as exc:
            LOG.warning('price lookup unavailable (%s)', type(exc).__name__)
    return {'status':'unavailable'}


class Results(discord.ui.View):
    def __init__(self, service, result, url):
        super().__init__(timeout=180)
        self.add_item(discord.ui.Button(label='wowfah에서 비교', style=discord.ButtonStyle.link, url=url))
        if result['status'] == 'ambiguous' and result.get('candidates'):
            options = [discord.SelectOption(label=clean(c['name'], 100), value=str(c['item_id']),
                       description=f"아이템 ID: {c['item_id']}") for c in result['candidates'][:25]]
            select = discord.ui.Select(placeholder='조회할 품목 선택', options=options, row=1)
            async def choose(it):
                await it.response.defer()
                item = select.values[0]
                resolved = dict(await checked(service, item))
                if resolved.get('item_id') == int(item) and not resolved.get('name'):
                    resolved['name'] = next(o.label for o in options if o.value == item)
                card, link = present(resolved, item)
                await it.edit_original_response(embed=card, view=Results(service, resolved, link),
                                                allowed_mentions=discord.AllowedMentions.none())
            select.callback = choose
            self.add_item(select)


def install(bot, guild_id):
    @bot.tree.command(name='시세', description='한국 PvP 호드 개당 최저가를 한글 아이템명 또는 ID로 조회합니다.')
    @app_commands.describe(아이템명='예: 아케이나이트 주괴 또는 12360')
    @app_commands.guild_only()
    async def price(it: discord.Interaction, 아이템명: app_commands.Range[str, 1, 100]):
        if it.guild_id != guild_id:
            return await it.response.send_message('이 서버에서만 조회할 수 있습니다.', ephemeral=True)
        await it.response.defer(ephemeral=True, thinking=True)
        service = getattr(bot, '_kr_pvp_horde_market', None)
        result = await checked(service, 아이템명)
        card, link = present(result, 아이템명)
        await it.edit_original_response(embed=card, view=Results(service, result, link),
                                        allowed_mentions=discord.AllowedMentions.none())

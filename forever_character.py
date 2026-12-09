"""Read-only KR Forever profiles. Discord signup is self-reported, not Battle.net ownership."""
import asyncio
import os
import time
import unicodedata
from urllib.parse import quote, urlencode

import aiohttp
import discord


API = 'https://kr.api.blizzard.com/profile/wow/character/'
TOKEN_URL = 'https://oauth.battle.net/token'
PARAMS = {'namespace': 'profile-forever-kr', 'locale': 'ko_KR'}


class LookupProblem(Exception):
    """Only raise with a public, credential-free Korean explanation."""


class ProfileNotFound(LookupProblem):
    """Only the exact full-name character profile GET returned HTTP 404."""


def _full_name_parts(name):
    clean = unicodedata.normalize('NFC', name.strip()) if isinstance(name, str) else ''
    parts = clean.split()
    if len(parts) == 1:
        parts = clean.split('-')
    if len(clean.lower()) > 64 or len(parts) != 2 or not all(p.lower().isalpha() for p in parts):
        raise LookupProblem('주 이름과 보조 이름을 띄어 쓴 전체 이름인지 확인해 주세요.')
    return parts


def slug(name):
    # Realmless: https://blizzard.pinta.land/forever/characters-and-guilds/
    return quote('-'.join(_full_name_parts(name)).lower(), safe='-')


ARMORY = 'https://worldofwarcraft.blizzard.com/ko-kr/forever/kr/armory'


def armory_link(name, profile=None):
    # Confirmed on the official KR search result: 겜 코 -> /character/겜-코.
    # No API response URLs or arbitrary input are followed. API lookup already
    # proved the registered full name when the optional surname is absent.
    if profile is not None:
        first, last = profile.get('name'), profile.get('surname')
        if isinstance(first, str) and isinstance(last, str) and last.strip():
            name = first.strip() + ' ' + last.strip()
        try:
            return '전투정보실에서 보기', ARMORY + '/character/' + slug(name)
        except LookupProblem:
            pass
    return '전투정보실에서 검색', ARMORY + '?' + urlencode({'q': ' '.join(name.split())[:64]})


def add_armory(view, name, profile=None):
    label, url = armory_link(name, profile)
    view.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=url))
    return view


class ForeverAPI:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._access = None
        self._expires = 0

    async def _token(self, http):
        async with self._lock:
            if self._access and time.monotonic() < self._expires:
                return self._access
            key, secret = os.getenv('BLIZZARD_CLIENT_ID'), os.getenv('BLIZZARD_CLIENT_SECRET')
            if not key or not secret:
                raise LookupProblem('블리자드 API가 설정되지 않았습니다.')
            async with http.post(TOKEN_URL, auth=aiohttp.BasicAuth(key, secret),
                                 data={'grant_type': 'client_credentials'}, allow_redirects=False) as response:
                if response.status != 200:
                    raise LookupProblem('블리자드 API 인증에 실패했습니다. 운영진에게 알려 주세요.')
                body = await response.json()
            access = body.get('access_token') if isinstance(body, dict) else None
            if not isinstance(access, str) or not access:
                raise LookupProblem('블리자드 API 인증 응답을 확인하지 못했습니다.')
            ttl = body.get('expires_in', 0)
            self._expires = time.monotonic() + max(0, ttl - 60) if isinstance(ttl, int) else 0
            self._access = access
            return access

    async def lookup(self, name, *, equipment=False, statistics=False):
        section = 'equipment' if equipment else 'statistics' if statistics else ''
        url = API + slug(name) + ('/' + section if section else '')
        try:
            return await asyncio.wait_for(self._fetch(url, section), timeout=15)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, RecursionError) as exc:
            raise LookupProblem('블리자드 API에 지금 연결할 수 없습니다. 잠시 뒤 다시 시도해 주세요.') from exc

    async def _fetch(self, url, section):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as http:
            for attempt in range(2):
                token = await self._token(http)
                async with http.get(url, params=PARAMS, headers={'Authorization': 'Bearer ' + token},
                                    allow_redirects=False) as response:
                    if response.status == 401 and attempt == 0:
                        if self._access == token:
                            self._expires = 0
                        continue
                    if response.status == 404:
                        if not section:
                            raise ProfileNotFound('한국 포에버에서 공개 프로필을 찾지 못했습니다. 전체 이름과 공개 여부를 확인해 주세요.')
                        raise LookupProblem({'equipment': '블리자드에 공개된 장비 정보가 없습니다.',
                                             'statistics': '블리자드에 공개된 능력치가 없습니다.'}[section])
                    if response.status == 429:
                        raise LookupProblem('블리자드 API 요청이 많습니다. 잠시 뒤 다시 시도해 주세요.')
                    if response.status != 200:
                        raise LookupProblem('블리자드 API에서 정보를 받지 못했습니다.')
                    data = await response.json()
                    if (not isinstance(data, dict)
                            or (section == 'equipment' and not isinstance(data.get('equipped_items'), list))
                            or (not section and not isinstance(data.get('name'), str))):
                        raise LookupProblem('블리자드 응답에 필요한 정보가 없습니다.')
                    return data


_armory_api = ForeverAPI()
_ARMORY_CHECK_NAME_AND_LEVEL = '전투정보실에서 캐릭터를 확인하지 못했습니다. 입력한 캐릭터의 전체 이름(주 이름과 보조 이름)이 정확한지, 캐릭터가 10레벨 이상인지 확인해 주세요.'
_ARMORY_RETRY = '지금은 전투정보실에서 캐릭터 정보를 확인할 수 없습니다. 잠시 뒤 다시 시도해 주세요.'


def _matches_armory_profile(data, parts):
    if not isinstance(data, dict) or not isinstance(data.get('name'), str):
        return False
    given, surname = (p.lower() for p in parts)
    last = data.get('surname')
    if last is not None:
        if not isinstance(last, str):
            return False
        last = unicodedata.normalize('NFC', last.strip()).lower()
        if last and last != surname:
            return False
    # The exact full-name route can legitimately return just the given name.
    first = unicodedata.normalize('NFC', data['name'].strip())
    if first.lower() == given:
        return True
    try:
        return [p.lower() for p in _full_name_parts(first)] == [given, surname]
    except LookupProblem:
        return False


async def verify_armory_character(name: str) -> str:
    """Check the public KR Forever profile, not account ownership, for private signup."""
    parts = _full_name_parts(name)
    normalized = ' '.join(parts)
    try:
        data = await _armory_api.lookup(normalized)
    except ProfileNotFound as exc:
        raise LookupProblem(_ARMORY_CHECK_NAME_AND_LEVEL) from exc
    except LookupProblem as exc:
        raise LookupProblem(_ARMORY_RETRY) from exc
    if not _matches_armory_profile(data, parts):
        raise LookupProblem(_ARMORY_RETRY)
    level = data.get('level')
    if type(level) is not int or level <= 0:
        raise LookupProblem(_ARMORY_RETRY)
    if level < 10:
        raise LookupProblem(_ARMORY_CHECK_NAME_AND_LEVEL)
    return normalized


def text(value, missing='미제공', limit=64):
    if isinstance(value, dict):
        value = value.get('name')
    if not isinstance(value, (str, int)) or not str(value).strip():
        return missing
    one_line = ' '.join(str(value).split())[:limit]
    return discord.utils.escape_markdown(discord.utils.escape_mentions(one_line))


def card_name(profile, lookup_name):
    # This view is only built after a successful lookup. Reuse the lookup
    # surname only if the API returns the matching first name alone.
    first = profile.get('name')
    last = profile.get('surname')
    if isinstance(first, str) and first.strip().isalpha():
        first = first.strip()
        if isinstance(last, str) and last.strip().isalpha():
            return text(f'{first} {last.strip()}')
        if not last:
            parts = unicodedata.normalize('NFC', lookup_name).replace('-', ' ').split()
            if (len(parts) == 2 and all(p.isalpha() for p in parts)
                    and parts[0].casefold() == unicodedata.normalize('NFC', first).casefold()):
                return text(f'{first} {parts[1]}')
    return text(first)


def registered(data):
    faction, name = data
    # A separate plain code block lets desktop/mobile clients copy only the name.
    # Never allow a malformed signup value to break out of the code block.
    safe = ' '.join(name.split())[:64].replace('`', 'ˋ')
    return f'등업 기록 진영: {text(faction)}\n등록 캐릭터명 (복사용):\n```\n{safe}\n```'


def faction_info(data, registered_faction=''):
    faction = data.get('faction') or {}
    key = faction.get('type') if isinstance(faction, dict) else None
    label = {'HORDE': '호드', 'ALLIANCE': '얼라이언스'}.get(key) or text(faction)
    labels = {'호드': 'HORDE', 'horde': 'HORDE', '얼라이언스': 'ALLIANCE', '얼라': 'ALLIANCE', 'alliance': 'ALLIANCE'}
    stored = labels.get(registered_faction.strip().lower())
    actual = key if key in ('HORDE', 'ALLIANCE') else labels.get(label.lower())
    warning = '\n주의: 등업 기록과 API 진영이 다릅니다. 본인에게 다시 확인해 주세요.' if stored and actual and stored != actual else ''
    return label, warning


def summary(data, registered_faction=''):
    label, warning = faction_info(data, registered_faction)
    parts = ' · '.join(text(data.get(k)) for k in ('race', 'character_class'))
    return (f'블리자드 KR 포에버: 레벨 {text(data.get("level"))} · {parts}\n'
            f'API 진영: {label} · 규칙: {text(data.get("ruleset"))}\n'
            f'길드: {text(data.get("guild"))} · 장착 아이템 레벨: {text(data.get("equipped_item_level"))}' + warning)


def profile_embed(data, name, registration=None):
    """Private profile only; never use as the channel share card."""
    level = text(data.get('level'), '')
    identity = [f'레벨 {level}' if level else '', text(data.get('race'), ''), text(data.get('character_class'), '')]
    card = discord.Embed(title=card_name(data, name), description=' · '.join(filter(None, identity)) or None,
                         colour=0x3972A3)
    faction, warning = faction_info(data, registration[0] if registration else '')
    affiliation = ' · '.join(filter(None, (faction if faction != '미제공' else '', text(data.get('ruleset'), ''))))
    guild = text(data.get('guild'), '')
    if affiliation:
        card.add_field(name='진영 · 규칙', value=affiliation)
    if guild:
        card.add_field(name='길드', value=guild)
    equipped = data.get('equipped_item_level')
    if type(equipped) is int and equipped >= 0:
        card.add_field(name='장착 아이템 레벨', value=str(equipped))
    extra = private_profile_details(data)
    if extra:
        card.add_field(name='성장 기록', value=extra, inline=False)
    if registration:
        card.add_field(name='내 등록 정보', value=registered(registration), inline=False)
        if warning:
            card.add_field(name='진영 확인', value=warning.strip(), inline=False)
        card.set_footer(text='기본 공유는 이름·직업·레벨만 공개합니다. 장비는 따로 선택하세요.')
    return card


def item_level(item):
    raw = item.get('level')
    value = raw.get('value') if isinstance(raw, dict) else raw
    return str(value) if type(value) is int and value >= 0 else ''


# Prefer stable API slot types, with Korean labels for payloads without a type.
GEAR_GROUPS = (
    ('무기', {'MAIN_HAND','OFF_HAND','RANGED','RANGEDRIGHT','RELIC'}, {'주장비','보조장비','원거리 장비','유물'}),
    ('방어구', {'HEAD','SHOULDER','CHEST','WRIST','HANDS','WAIST','LEGS','FEET'},
     {'머리','어깨','가슴','손목','손','허리','다리','발'}),
    ('장신구 · 액세서리', {'NECK','FINGER_1','FINGER_2','TRINKET_1','TRINKET_2'},
     {'목','반지 1','반지 2','장신구 1','장신구 2'}),
    ('망토 · 의복', {'BACK','SHIRT','BODY','TABARD'}, {'등','속옷','겉옷'}),
)


def equipment_embed(data, subject='내 캐릭터'):
    card = discord.Embed(title=f'{subject} 장비', colour=0x3972A3)
    groups = {label: [] for label, _, _ in GEAR_GROUPS}
    groups['기타'] = []
    count = 0
    for item in data.get('equipped_items', [])[:30]:
        if not isinstance(item, dict):
            continue
        slot = item.get('slot')
        label = text(slot, '부위 미제공', 30)
        key = slot.get('type') if isinstance(slot, dict) else None
        group = next((g for g, keys, labels in GEAR_GROUPS if (isinstance(key, str) and key in keys) or label in labels), '기타')
        level = item_level(item)
        line = f'{label}　**{text(item.get("name"), "이름 미제공", 56)}**'
        groups[group].append(f'{line} · 레벨 {level}' if level else line)
        count += 1
    card.description = f'착용 장비 {count}개' if count else '공개된 장착 아이템이 없습니다.'
    for group, lines in groups.items():
        chunk, heading = '', group
        for line in lines:
            if chunk and len(chunk) + len(line) + 1 > 1024:
                card.add_field(name=heading, value=chunk, inline=False)
                chunk, heading = '', group + ' (계속)'
            chunk = chunk + '\n' + line if chunk else line
        if chunk:
            card.add_field(name=heading, value=chunk, inline=False)
    return card


def private_profile_details(profile):
    fields = [('평균 아이템 레벨', profile.get('average_item_level')),
              ('경험치', profile.get('experience')), ('업적 점수', profile.get('achievement_points'))]
    return ' · '.join(f'{label}: {value:,}' for label, value in fields if type(value) is int and value >= 0)


def statistics_embed(data, subject='내 캐릭터'):
    embed = discord.Embed(title=f'{subject} 능력치')
    for key, label in [('health', '생명력'), ('power', '자원'), ('strength', '힘'), ('agility', '민첩성'),
                       ('intellect', '지능'), ('stamina', '체력'), ('armor', '방어도')]:
        value = data.get(key)
        if isinstance(value, dict):
            value = value.get('effective')
        if type(value) is int and value >= 0:
            if key == 'power':
                label = text(data.get('power_type'), label)
            embed.add_field(name=label, value=f'{value:,}')
    if not embed.fields:
        embed.description = '블리자드가 제공한 주요 능력치가 없습니다.'
    return embed


def detail_embed(item):
    """A private tooltip. Only explicitly recognized fields from this equipped item."""
    embed = discord.Embed(title=text(item.get('name'), '장비 상세'))
    def field(label, value):
        if value:
            embed.add_field(name=label, value=value[:1024], inline=False)

    def named(value):
        return text(value, '', 100)

    def display(obj):
        if isinstance(obj, dict):
            return text(obj.get('display_string'), '', 160)
        return ''

    def value_of(obj):
        return obj.get('value') if isinstance(obj, dict) else None

    def number(value):
        return str(value) if type(value) is int and value >= 0 else ''

    card_type = ' · '.join(filter(None, (named(item.get(k)) for k in ('quality','slot','item_subclass'))))
    embed.description = card_type or None
    quality = item.get('quality')
    palette = {'POOR':0x808080, 'COMMON':0xA6A6A6, 'UNCOMMON':0x36A64F, 'RARE':0x3876CB,
               'EPIC':0x9856CC, 'LEGENDARY':0xC8792A}
    quality_type = quality.get('type') if isinstance(quality, dict) else None
    embed.colour = palette.get(quality_type, 0x3972A3) if isinstance(quality_type, str) else 0x3972A3
    field('아이템 레벨', item_level(item))
    field('방어도', number(value_of(item.get('armor'))))
    stats = []
    raw_stats = item.get('stats')
    for stat in raw_stats[:12] if isinstance(raw_stats, list) else []:
        if not isinstance(stat, dict):
            continue
        line = display(stat.get('display'))
        if not line and named(stat.get('type')) and type(stat.get('value')) is int:
            line = f'{named(stat["type"])} {stat["value"]:+d}'
        if line:
            stats.append(line)
    field('능력치', '\n'.join(stats))
    dura = item.get('durability')
    if isinstance(dura, dict):
        current, maximum = number(dura.get('value')), number(dura.get('max'))
        if current and maximum:
            field('내구도', f'{current}/{maximum}')
    enchants = item.get('enchantments')
    if isinstance(enchants, list):
        field('마법부여', '\n'.join(filter(None, (display(v) for v in enchants[:5]))))
    field('귀속', named(item.get('binding')))
    if not embed.fields and not embed.description:
        embed.description = '블리자드가 제공한 추가 장비 정보가 없습니다.'
    return embed


class ItemDetails(discord.ui.View):
    """Private, short-lived selection. No further lookup needed per click."""
    def __init__(self, owner, items):
        super().__init__(timeout=180)
        self.owner = owner
        self.items = [item for item in items if isinstance(item, dict)][:25]
        if self.items:
            select = discord.ui.Select(placeholder='장비를 선택해 상세 정보 보기', options=[
                discord.SelectOption(label=text(item.get('name'), '이름 미제공')[:100],
                                     description=text(item.get('slot'), '부위 미제공')[:100], value=str(i))
                for i, item in enumerate(self.items)])
            async def choose(it):
                index = int(select.values[0])
                await it.response.send_message(embed=detail_embed(self.items[index]), ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())
            select.callback = choose
            self.add_item(select)

    async def interaction_check(self, it):
        if it.user.id == self.owner:
            return True
        await it.response.send_message('본인의 장비 조회에서만 사용할 수 있습니다.', ephemeral=True)
        return False


class SharedItemDetails(ItemDetails):
    """Only attached to explicitly shared gear; each selection still replies privately."""
    def __init__(self, items, guild_id, channel_id):
        super().__init__(None, items)
        self.guild_id, self.channel_id = guild_id, channel_id
        self.timeout = 900
        if self.children:
            self.children[0].placeholder = '아이템 상세 보기 (선택한 사람에게만 표시)'

    async def interaction_check(self, it):
        if (it.guild_id, it.channel_id) == (self.guild_id, self.channel_id):
            return True
        await it.response.send_message('장비를 공유한 채널에서 선택해 주세요.', ephemeral=True)
        return False


class EquipmentView(discord.ui.View):
    def __init__(self, owner, name, api):
        super().__init__(timeout=180)
        self.owner, self.name, self.api = owner, name, api
        self.subject = '내 캐릭터'

    async def interaction_check(self, it):
        if it.user.id == self.owner:
            return True
        await it.response.send_message('이 장비는 명령을 실행한 본인만 확인할 수 있습니다.', ephemeral=True)
        return False

    @discord.ui.button(label='내 장비 보기', style=discord.ButtonStyle.secondary)
    async def show(self, it, button):
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            data = await self.api.lookup(self.name, equipment=True)
            details = ItemDetails(self.owner, data['equipped_items'])
            await it.edit_original_response(embed=equipment_embed(data, self.subject), view=details if details.items else None,
                                            allowed_mentions=discord.AllowedMentions.none())
        except LookupProblem as exc:
            await it.edit_original_response(content=str(exc), allowed_mentions=discord.AllowedMentions.none())


class ProfileView(EquipmentView):
    """Private inspection controls shared by both commands. No publish action."""
    def __init__(self, owner, name, api, profile, *, personal=False):
        super().__init__(owner, name, api)
        if not personal:
            self.subject = card_name(profile, name)
            self.show.label = '장비 보기'
        add_armory(self, name, profile)

    @discord.ui.button(label='능력치 보기', style=discord.ButtonStyle.secondary)
    async def stats(self, it, button):
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            data = await self.api.lookup(self.name, statistics=True)
            await it.edit_original_response(embed=statistics_embed(data, self.subject), allowed_mentions=discord.AllowedMentions.none())
        except LookupProblem as exc:
            await it.edit_original_response(content=str(exc), allowed_mentions=discord.AllowedMentions.none())

class ShareableCharacterView(ProfileView):
    """Only the invoking member can deliberately publish to the originating channel."""
    def __init__(self, owner, name, api, guild_id, channel_id, profile):
        super().__init__(owner, name, api, profile, personal=True)
        self.guild_id, self.channel_id = guild_id, channel_id
        # Never copy the private response, registration record, or full API payload.
        self.card = discord.Embed(title=card_name(profile, name),
                                  description=f'직업: {text(profile.get("character_class"))} · 레벨: {text(profile.get("level"))}')
        self.sharing = self.sent = False

    async def interaction_check(self, it):
        if it.user.id == self.owner and (it.guild_id, it.channel_id) == (self.guild_id, self.channel_id):
            return True
        await it.response.send_message('명령을 실행한 본인만 원래 채널에서 사용할 수 있습니다.', ephemeral=True)
        return False

    async def publish(self, it, *, include_gear):
        if not await self.interaction_check(it):
            return
        # Don't borrow the bot's privileges to publish into a read-only channel.
        channel = it.channel
        is_thread = isinstance(channel, discord.Thread)
        writable = it.permissions.send_messages_in_threads if is_thread else it.permissions.send_messages
        if (channel is None or not it.permissions.view_channel or not writable
                or (is_thread and (channel.archived or channel.locked))):
            return await it.response.send_message('메시지를 보낼 수 있는 채널에서 다시 조회해 주세요.', ephemeral=True)
        if self.sharing or self.sent:
            return await it.response.send_message('이미 공유했거나 전송 중인 카드입니다.', ephemeral=True)
        self.sharing = True  # No await between checking and claiming this card.
        mentions = discord.AllowedMentions.none()
        try:
            await it.response.defer(ephemeral=True, thinking=True)
            embeds = [self.card]
            options = {}
            if include_gear:
                try:
                    gear = await self.api.lookup(self.name, equipment=True)
                except LookupProblem as exc:
                    return await it.edit_original_response(content=f'공유하지 않았습니다. {exc}', allowed_mentions=mentions)
                equipment = equipment_embed(gear)
                details = SharedItemDetails(gear['equipped_items'], self.guild_id, self.channel_id)
                if details.items:
                    equipment.set_footer(text='상세 보기는 15분간 사용하지 않으면 만료됩니다.')
                    options['view'] = details
                embeds.append(equipment)
            # Once handed to Discord, a timeout may mean it was actually posted.
            # In that case don't resend automatically or from the other button.
            self.sent = True
            try:
                await channel.send(embeds=embeds, allowed_mentions=mentions, silent=True, **options)
            except (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                rejected = isinstance(exc, discord.HTTPException) and 400 <= exc.status < 500 and exc.status != 408
                self.sent = not rejected
                message = ('공유하지 못했습니다. 봇의 채널 전송 및 링크 첨부 권한을 확인해 주세요.' if rejected else
                           '전송 여부를 확인할 수 없습니다. 중복 공유를 막기 위해 현재 채널을 먼저 확인해 주세요.')
            else:
                message = '이 채널에 캐릭터와 장비를 공유했습니다.' if include_gear else '이 채널에 캐릭터만 공유했습니다.'
            await it.edit_original_response(content=message, allowed_mentions=mentions)
        finally:
            self.sharing = False

    @discord.ui.button(label='이 채널에 공유', style=discord.ButtonStyle.primary)
    async def share(self, it, button):
        await self.publish(it, include_gear=False)

    @discord.ui.button(label='장비도 함께 공개', style=discord.ButtonStyle.secondary)
    async def share_gear(self, it, button):
        await self.publish(it, include_gear=True)

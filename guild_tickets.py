"""Private guild applications. The first bot message, not the channel name, owns the ticket."""
import asyncio
import logging
import re
import time
import unicodedata
from weakref import WeakValueDictionary

import discord
from discord.ext import tasks

from forever_character import LookupProblem, armory_link, registered, summary, text
from ticket_store import (TOPIC_PREFIX, claim, extend, make_embed, new_ticket,
                          read_character_card, read_profile, read_state, ticket_topic)

INVITE = 'wowguild:ticket:invite:v1'
EXTEND = 'wowguild:ticket:extend:v1'
NO_MENTIONS = discord.AllowedMentions.none()
log = logging.getLogger(__name__)
ERROR = '신청방을 안전하게 확인하지 못했습니다. 운영진에게 알려 주세요.'
NO_CHARACTER = '공개 캐릭터 정보를 조회할 수 없습니다.'


class Problem(Exception):
    """Safe message for the requesting user."""


def channel_name(display_name, uid):
    name = unicodedata.normalize('NFC', display_name).lower()
    name = re.sub('-+', '-', ''.join(c if c.isalnum() else '-' for c in name)).strip('-')
    return '길드신청-' + (name[:88].rstrip('-') or str(uid))


def command_name(name):
    # Only a complete single-line name, never an arbitrary slash command or mention.
    name = unicodedata.normalize('NFC', name).strip(' ')
    if not 1 <= len(name) <= 64:
        return None
    # Preserve the registered spelling, including hyphens, accents and apostrophes.
    # KR Forever accepts main + secondary name (space or hyphen notation).
    words = name.split() if ' ' in name else name.split('-', 1)
    if len(words) != 2 or not all(word and word[0].isalpha() for word in words):
        return None
    if not all(c.isalpha() or unicodedata.category(c).startswith('M') or c in " -'’" for c in name):
        return None
    return name


class TicketView(discord.ui.View):
    def __init__(self, tickets):
        super().__init__(timeout=None)
        self.tickets = tickets

    @discord.ui.button(label='초대하기', style=discord.ButtonStyle.primary, custom_id=INVITE)
    async def invite(self, it, button):
        await self.tickets.action(it, invite=True)

    @discord.ui.button(label='24시간 연장', style=discord.ButtonStyle.secondary, custom_id=EXTEND)
    async def extend(self, it, button):
        await self.tickets.action(it, invite=False)


class Tickets:
    def __init__(self, feature, category_id):
        self.feature = feature
        self.category_id = category_id
        # One hosted worker. Waiting coroutines retain their lock; idle keys disappear.
        self._locks = WeakValueDictionary()
        # The ephemeral response and marker edit cannot be a single Discord transaction.
        # Retry a failed marker write before permitting a second command in this worker.
        self._pending_claims = {}

    def _lock(self, kind, key):
        return self._locks.setdefault((kind, key), asyncio.Lock())

    def _scope(self, ch):
        return (isinstance(ch, discord.TextChannel) and ch.type == discord.ChannelType.text
                and ch.guild.id == self.feature.guild_id and ch.category_id == self.category_id
                and (ch.topic or '').startswith(TOPIC_PREFIX))

    def _private(self, ch, owner, *, expired=False):
        # Do not show a profile/link or operate in a channel whose ACL has drifted.
        gid, bid, rid = self.feature.guild_id, self.feature.bot.user.id, self.feature.role_id
        if rid == gid or (not expired and not ch.guild.get_role(rid)):
            return False
        rules = {target.id: rule for target, rule in ch.overwrites.items()}
        allowed = {owner, bid, rid}
        return (gid in rules and rules[gid].view_channel is False
                and (expired or all(i in rules and rules[i].view_channel is True for i in allowed))
                and not any(i not in allowed and p.view_channel is True for i, p in rules.items()))

    async def _header(self, guild, cid):
        # Always called under the channel lock. Fetch the channel AND first message via
        # REST, not a stale interaction payload, category cache, or sweep snapshot.
        ch = await guild.fetch_channel(cid)
        if self._scope(ch):
            found = None
            # The applicant can write before our welcome send completes. Only one
            # authenticated marker in the opening batch is accepted, never a copied embed.
            async for msg in ch.history(limit=25, oldest_first=True):
                state = read_state(msg, self.feature.bot.user.id, guild.id, self.category_id)
                if state:
                    if found:
                        raise Problem(ERROR)
                    found = msg, state
            if found:
                msg, state = found
                expired = state.expires <= int(time.time())
                if self._private(ch, state.owner, expired=expired):
                    pending = self._pending_claims.get(ch.id)
                    if pending and not expired and not state.claimant:
                        if pending[0] != msg.id:
                            raise Problem(ERROR)
                        updated = claim(state, *pending[1:])
                        if updated:
                            await self._edit_header(msg, updated, read_profile(msg))
                            state = updated
                    self._pending_claims.pop(ch.id, None)
                    return ch, msg, state
        raise Problem(ERROR)

    async def _character_card(self, data):
        """Ticket-local profile allowlist. No inventory, signup history or invite command."""
        if not data:
            return None
        name = data[1]
        profile = None
        api = getattr(self.feature, 'api', None)
        if api and command_name(name):
            try:
                profile = await api.lookup(name)
            except (LookupProblem, OSError, asyncio.TimeoutError):
                pass  # An absent profile or API outage must not prevent intake.
        stats = []
        if isinstance(profile, dict):
            for key, label in [('level', '레벨'), ('character_class', '직업'), ('race', '종족'),
                               ('guild', '현재 길드'), ('equipped_item_level', '착용 아이템 레벨')]:
                value = profile.get(key)
                if key in ('level', 'equipped_item_level'):
                    if type(value) is not int or value < 0:
                        continue
                else:
                    if isinstance(value, dict):
                        value = value.get('name')
                    if not isinstance(value, str) or not value.strip():
                        continue
                stats.append(f'{label}: {text(value)}')
        label, url = armory_link(name, profile if isinstance(profile, dict) else None)
        return (' · '.join(stats) or NO_CHARACTER) + f'\n[{label}]({url})'

    async def _edit_header(self, msg, state, data, *, character=None):
        if character is None:
            character = read_character_card(msg)
        await msg.edit(embed=make_embed(msg.channel.id, self.feature.guild_id, state, data,
                                        character=character),
                       allowed_mentions=NO_MENTIONS)

    async def open(self, it):
        if not it.guild or it.guild_id != self.feature.guild_id:
            return await it.response.send_message('이 서버에서만 신청할 수 있습니다.', ephemeral=True)
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            async with self._lock('open', it.user.id):
                result = await self._open(it)
        except (Problem, LookupProblem) as exc:
            result = str(exc)
        except (discord.HTTPException, discord.InvalidData, OSError, asyncio.TimeoutError):
            log.exception('비공개 길드 신청방 생성 또는 확인 실패')
            result = ERROR
        await it.edit_original_response(content=result, allowed_mentions=NO_MENTIONS)

    async def _ticket_index(self, guild):
        # Same authoritative, rate-limited REST request used by Guild.fetch_channels,
        # but do not ask discord.py to instantiate *every* channel. A new unrelated
        # Discord channel type (e.g. 20) otherwise aborts the whole inventory.
        # The index only identifies candidates; it is never proof for reuse/deletion.
        rows = await guild._state.http.get_all_guild_channels(guild.id)
        if not isinstance(rows, list):
            raise discord.InvalidData('Invalid guild channel list')
        index = {}
        categories = 0
        for row in rows:
            if not isinstance(row, dict) or type(row.get('type')) is not int:
                raise discord.InvalidData('Invalid guild channel row')
            if str(row.get('id')) == str(self.category_id):
                if row['type'] != discord.ChannelType.category.value:
                    raise discord.InvalidData('Invalid ticket category type')
                categories += 1
            if row['type'] != discord.ChannelType.text.value:
                continue
            topic = row.get('topic')
            if topic is not None and not isinstance(topic, str):
                raise discord.InvalidData('Invalid text channel topic')
            if not topic or not topic.startswith(TOPIC_PREFIX):
                continue
            if 'parent_id' not in row:
                raise discord.InvalidData('Missing ticket candidate category')
            parent = row['parent_id']
            if parent is None:  # explicit top-level channel
                continue
            if self._snowflake(parent) != self.category_id:
                continue
            index.setdefault(topic, []).append(self._snowflake(row.get('id')))
        if categories != 1:
            raise discord.InvalidData('Ticket category absent or ambiguous in inventory')
        return index

    @staticmethod
    def _snowflake(value):
        text = str(value)
        if not (text.isascii() and text.isdigit() and len(text) <= 20 and 0 < int(text) < 2**64):
            raise discord.InvalidData('Invalid ticket inventory ID')
        return int(text)

    async def _open(self, it):
        guild, uid = it.guild, it.user.id
        index = await self._ticket_index(guild)
        try:
            category = await guild.fetch_channel(self.category_id)
        except discord.NotFound:
            raise Problem('지정된 신청방 카테고리를 찾지 못했습니다. 운영진에게 알려 주세요.') from None
        if (not isinstance(category, discord.CategoryChannel) or category.id != self.category_id
                or category.guild.id != self.feature.guild_id):
            raise Problem('지정된 신청방 카테고리를 찾지 못했습니다. 운영진에게 알려 주세요.')
        candidates = index.get(ticket_topic(uid), [])
        if len(candidates) > 1:
            raise Problem(ERROR)
        if candidates:
            cid = candidates[0]
            async with self._lock('channel', cid):
                # A candidate disappearing/inaccessible during verification is not
                # evidence that it is safe to create a replacement on this click.
                fresh, msg, state = await self._header(guild, cid)
                if state.owner != uid:
                    raise Problem(ERROR)
                if state.expires > int(time.time()):
                    # Upgrade only this applicant's verified original, never a lookalike.
                    old = read_character_card(msg)
                    if not old or old.startswith(NO_CHARACTER):
                        data = read_profile(msg)
                        if not data:
                            try:
                                data = await self.feature.signup(it, uid)
                            except LookupProblem:
                                data = None
                        character = await self._character_card(data)
                        if character and character != old:
                            # Recheck ACLs, marker and expiry after the network lookup.
                            fresh, current, latest = await self._header(guild, cid)
                            if current.id != msg.id or latest.owner != uid or latest.expires <= int(time.time()):
                                raise Problem(ERROR)
                            try:
                                await self._edit_header(current, latest, data, character=character)
                            except (discord.HTTPException, OSError, asyncio.TimeoutError):
                                return f'이미 열려 있는 내 신청방: <#{fresh.id}> (캐릭터 정보 갱신 실패)'
                    return f'이미 열려 있는 내 신청방: <#{fresh.id}>'
                # Do not re-provision until the verified old channel is actually gone.
                await fresh.delete(reason='만료된 길드 신청방 재신청')
        role = guild.get_role(self.feature.role_id)
        if not role or role.id == guild.id or not guild.me:
            raise Problem('스트리머 역할 또는 봇 계정을 확인할 수 없습니다. 운영진에게 알려 주세요.')
        perms = category.permissions_for(guild.me)
        if not (perms.view_channel and perms.manage_channels and perms.manage_roles and perms.send_messages
                and perms.read_message_history and perms.embed_links):
            raise Problem('봇에 비공개 신청방 생성·권한 설정 또는 메시지 권한이 부족합니다. 운영진에게 알려 주세요.')
        try:
            data = await self.feature.signup(it, uid)
        except LookupProblem:
            # A missing/unavailable signup log should not prevent private conversation.
            data = None
        character = await self._character_card(data)
        access = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      it.user: access, role: access,
                      guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                            read_message_history=True, embed_links=True,
                                                            manage_channels=True)}
        ch = await guild.create_text_channel(channel_name(it.user.display_name, uid), category=category,
                                             topic=ticket_topic(uid), overwrites=overwrites,
                                             reason='비공개 길드 가입 신청')
        # Never delete a channel based only on its name/topic, even after a partial
        # failure. An orphan remains private and blocks duplicate provisioning for review.
        if not self._scope(ch) or ch.topic != ticket_topic(uid) or not self._private(ch, uid):
            raise Problem(ERROR)
        state = new_ticket(uid, int(ch.created_at.timestamp()))
        await ch.send(content='길드 가입 신청이 접수됐습니다. 이 방에서 스트리머와 대화해 주세요.',
                      embed=make_embed(ch.id, guild.id, state, data, character=character), view=TicketView(self),
                      silent=True, allowed_mentions=NO_MENTIONS)
        return f'내 비공개 길드 신청방: <#{ch.id}>'

    async def action(self, it, *, invite):
        if not it.guild or it.guild_id != self.feature.guild_id or not it.message:
            return await it.response.send_message(ERROR, ephemeral=True)
        streamer = (self.feature.role_id != it.guild_id and
                    any(r.id == self.feature.role_id for r in getattr(it.user, 'roles', ())))
        if invite and not streamer:
            return await it.response.send_message('스트리머만 초대 명령어를 확인할 수 있습니다.', ephemeral=True)
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            async with self._lock('channel', it.channel_id):
                _, msg, state = await self._header(it.guild, it.channel_id)
                if msg.id != it.message.id:
                    raise Problem(ERROR)
                now = int(time.time())
                if state.expires <= now:
                    raise Problem('이미 만료된 신청방입니다. 가입 신청 버튼으로 다시 신청해 주세요.')
                data = read_profile(msg)
                if invite:
                    return await self._invite(it, msg, state, data)
                if not streamer and it.user.id != state.owner:
                    raise Problem('신청자 또는 스트리머만 연장할 수 있습니다.')
                updated = extend(state, now)
                if not updated:
                    raise Problem('이미 연장했습니다. 연속 클릭은 중복 적용하지 않습니다.')
                await self._edit_header(msg, updated, data)
                result = f'24시간 연장했습니다. 새 만료 시각: <t:{updated.expires}:F>'
        except (Problem, LookupProblem) as exc:
            result = str(exc)
        except (discord.HTTPException, discord.InvalidData, OSError, asyncio.TimeoutError):
            log.exception('길드 신청 버튼 처리 실패')
            result = ERROR
        await it.edit_original_response(content=result, allowed_mentions=NO_MENTIONS)

    async def _invite(self, it, msg, state, original):
        if state.claimant and state.claimant != it.user.id:
            other = discord.utils.escape_markdown(discord.utils.escape_mentions(state.claimed_name))
            raise Problem(f'{other}님이 초대 중입니다.')
        data = original or await self.feature.signup(it, state.owner)
        if not data:
            raise Problem('등업 기록이 없습니다. 신청자에게 진영과 전체 이름을 개별 확인해 주세요.')
        name = command_name(data[1])
        if not name:
            raise Problem('등록 캐릭터명이 올바른 전체 이름이 아닙니다. 신청자에게 개별 확인해 주세요.')
        result = registered(data)
        api = getattr(self.feature, 'api', None)
        if api:
            try:
                result += '\n' + summary(await api.lookup(name), data[0])
            except LookupProblem as exc:
                result += f'\nAPI 조회: {exc}'
        if state.expires <= int(time.time()):
            raise Problem('이미 만료된 신청방입니다.')
        result += f'\n게임 안에서 직접 입력하세요 (복사용):\n```\n/ginvite {name}\n```'
        label = ' '.join(it.user.display_name.split())[:100] or str(it.user.id)
        updated = claim(state, it.user.id, label) or claim(state, it.user.id, str(it.user.id))
        await it.edit_original_response(content=result, allowed_mentions=NO_MENTIONS)
        # A failed Discord delivery or invalid/missing name must never claim the ticket.
        if updated:
            self._pending_claims[msg.channel.id] = (msg.id, updated.claimant, updated.claimed_name)
            try:
                await self._edit_header(msg, updated, original)
                self._pending_claims.pop(msg.channel.id, None)
            except (discord.HTTPException, OSError, asyncio.TimeoutError):
                # Never overwrite a delivered command with an error on metadata failure.
                log.exception('초대 명령어는 표시했으나 최초 확인자 저장 실패: %s', msg.id)
                try:
                    await it.followup.send('명령어는 표시했지만 담당자 저장을 다시 시도해야 합니다. 버튼을 다시 눌러 확인해 주세요.',
                                           ephemeral=True, silent=True, allowed_mentions=NO_MENTIONS)
                except (discord.HTTPException, OSError, asyncio.TimeoutError):
                    log.warning('최초 확인자 저장 재시도 안내 실패: %s', msg.id)

    async def ready(self):
        if not self.sweep.is_running():
            self.sweep.start()

    @tasks.loop(minutes=5)
    async def sweep(self):
        guild = self.feature.bot.get_guild(self.feature.guild_id)
        if not guild or not self.feature.bot.user:
            return
        try:
            index = await self._ticket_index(guild)
        except (discord.HTTPException, discord.InvalidData, OSError, asyncio.TimeoutError):
            log.exception('길드 신청방 목록 조회 실패')
            return
        for candidates in index.values():
            if len(candidates) != 1:
                log.warning('동일 소유자의 신청방 후보가 중복되어 만료 확인 생략')
                continue
            cid = candidates[0]
            try:
                async with self._lock('channel', cid):
                    ch, _, state = await self._header(guild, cid)
                    if state.expires <= int(time.time()):
                        await ch.delete(reason='길드 신청방 보관 기한 만료')
            except (Problem, discord.NotFound):
                continue
            except (discord.HTTPException, discord.InvalidData, OSError, asyncio.TimeoutError):
                log.exception('길드 신청방 만료 확인 실패: %s', cid)

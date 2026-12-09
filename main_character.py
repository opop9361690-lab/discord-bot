"""Self-service character registration changes. Discord log history is authoritative."""
import asyncio
import unicodedata
from weakref import WeakValueDictionary

import aiohttp
import discord

import guild_applications
from forever_character import LookupProblem, slug, verify_armory_character


_NO_MENTIONS = discord.AllowedMentions.none()
_IO_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError)
_sessions = WeakValueDictionary()


class _MemberSession:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.revision = 0


def _same_guild_member(it, guild_id):
    return (it.guild_id == guild_id and getattr(it.guild, 'id', None) == guild_id
            and getattr(getattr(it.user, 'guild', None), 'id', None) == guild_id)


def _logs(it, log_id):
    # Never fall back to the invoking channel or a channel in another guild.
    channel = it.guild.get_channel(log_id) if log_id else None
    if channel is None or it.guild.me is None or not isinstance(channel, discord.TextChannel):
        return None
    return channel if channel.guild.id == it.guild_id else None


def _readable(logs, bot_member):
    perms = logs.permissions_for(bot_member)
    return perms.view_channel and perms.read_message_history


def _key(name):
    try:
        return slug(name)
    except LookupProblem:
        # Older registrations used a free text field; they can still be corrected.
        return None


async def _sync_nick(member, name):
    if member.nick == name:
        return '서버 닉네임도 이미 같습니다.'
    if len(name) > 32:
        return '서버 닉네임은 변경하지 않았습니다. 32자를 초과하며 이름을 줄이지 않았습니다.'
    guild = member.guild
    me = guild.me
    if (me is None or not me.guild_permissions.manage_nicknames or member.id == guild.owner_id
            or me.top_role <= member.top_role):
        return '서버 닉네임은 변경하지 않았습니다. 봇 권한 또는 서버 역할 순서를 확인해 주세요.'
    try:
        updated = await member.edit(nick=name, reason='본인이 메인 캐릭터명과 서버 닉네임 동기화를 선택함')
    except _IO_ERRORS:
        updated = None
    if updated is None or updated.nick != name:
        return '서버 닉네임 변경을 확인하지 못했습니다. 같은 캐릭터명으로 다시 선택해 주세요.'
    return '서버 닉네임도 변경했습니다.'


def _revised_embeds(message, index, name):
    # Replace only the selected field in the matching card, leaving other embeds and metadata intact.
    embeds = list(message.embeds)
    raw = embeds[index].to_dict()
    fields = [field for field in raw['fields'] if field['name'] != guild_applications.REVISED_NAME]
    after = next(i for i, field in enumerate(fields) if field['name'] == '캐릭터명') + 1
    fields.insert(after, {'name': guild_applications.REVISED_NAME, 'value': name, 'inline': False})
    raw['fields'] = fields
    embeds[index] = discord.Embed.from_dict(raw)
    return embeds


class MainCharacterModal(discord.ui.Modal, title='내 메인 캐릭터 변경'):
    def __init__(self, guild_id, log_id, member_id):
        super().__init__(timeout=300)
        self.guild_id, self.log_id, self.member_id = guild_id, log_id, member_id
        key = guild_id, member_id
        self.session = _sessions.get(key)
        if self.session is None:
            self.session = _sessions[key] = _MemberSession()
        self.revision = self.session.revision
        self.accepted_key = None
        self.character_name = discord.ui.TextInput(placeholder='예: 화 삑', required=True, max_length=64)
        self.add_item(discord.ui.Label(text='새 캐릭터 전체 이름 (주 이름 + 보조 이름)', component=self.character_name))
        self.sync_nick = discord.ui.Checkbox(default=False)
        self.add_item(discord.ui.Label(text='디스코드 서버 닉네임도 변경', description='선택 사항 · 32자 이하만 가능',
                                      component=self.sync_nick))

    async def on_submit(self, it):
        if not _same_guild_member(it, self.guild_id) or it.user.id != self.member_id:
            return await it.response.send_message('이 서버에서 본인의 변경 양식만 제출할 수 있습니다.',
                                                  ephemeral=True, allowed_mentions=_NO_MENTIONS)
        await it.response.defer(ephemeral=True, thinking=True)
        raw = self.character_name.value
        clean = ' '.join(unicodedata.normalize('NFC', raw).split())
        try:
            # Validate original separators before converting a valid hyphenated alias for display.
            if len(raw) > 64:
                raise LookupProblem('캐릭터 전체 이름은 64자 이하여야 합니다.')
            key = slug(clean)
        except LookupProblem as exc:
            result = str(exc)
        else:
            async with self.session.lock:
                result = await self._change(it, clean.replace('-', ' '), key, self.sync_nick.value is True)
        await it.edit_original_response(content=result, allowed_mentions=_NO_MENTIONS)

    async def _change(self, it, name, key, sync):
        logs = _logs(it, self.log_id)
        if logs is None or not _readable(logs, it.guild.me):
            return '등업 로그를 읽을 수 없습니다. 운영진에게 확인해 주세요.'
        try:
            record = await asyncio.wait_for(
                guild_applications.latest_profile_record(logs, it.guild.me.id, self.member_id), 90)
        except _IO_ERRORS:
            return '등업 기록을 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.'
        if record is None:
            return '이 서버에 본인의 등업 기록이 없습니다. 먼저 등업을 신청해 주세요.'
        message, index, (_, old) = record
        same = _key(old) == key
        if (self.revision != self.session.revision or
                (self.accepted_key is not None and (not same or self.accepted_key != key))):
            return f'이전 변경 양식입니다. 다시 열어 주세요.\n현재 캐릭터명: {old}'
        if not same:
            perms = logs.permissions_for(it.guild.me)
            if not (perms.view_channel and perms.read_message_history and perms.send_messages and perms.embed_links):
                return '등업 로그에 기록할 권한이 없습니다. 운영진에게 확인해 주세요.'
        try:
            name = await verify_armory_character(name)
        except LookupProblem as exc:
            return str(exc)
        if same:
            name = old  # Retain the exact registered spelling when only retrying a nickname.
            status = '이미 같은 캐릭터가 등록되어 신청 로그를 수정하지 않았습니다.'
        else:
            try:
                await message.edit(embeds=_revised_embeds(message, index, name), allowed_mentions=_NO_MENTIONS)
            except _IO_ERRORS:
                return '신청 로그의 변경 사항 저장을 확인하지 못했습니다. 닉네임은 변경하지 않았습니다. 다시 확인해 주세요.'
            self.session.revision += 1
            self.revision = self.session.revision
            status = '기존 등업 신청 로그에 메인 캐릭터명 변경을 기록했습니다.'
        self.accepted_key = key
        result = f'{status}\n이전 캐릭터명: {old}\n현재 캐릭터명: {name}'
        if sync:
            result += '\n' + await _sync_nick(it.user, name)
        return result


async def open_change(it, guild_id, log_id):
    """Shared entry point for the verification panel and a guild-only slash command."""
    if not _same_guild_member(it, guild_id):
        return await it.response.send_message('이 서버의 멤버만 사용할 수 있습니다.', ephemeral=True,
                                              allowed_mentions=_NO_MENTIONS)
    logs = _logs(it, log_id)
    if logs is None or not _readable(logs, it.guild.me):
        return await it.response.send_message('등업 로그를 읽을 수 없습니다. 운영진에게 확인해 주세요.',
                                              ephemeral=True, allowed_mentions=_NO_MENTIONS)
    # No network/history scan here: a modal must be the initial interaction response.
    await it.response.send_modal(MainCharacterModal(guild_id, log_id, it.user.id))

"""One-click WoW guild applications. Discord history is the durable source of truth."""
import asyncio
import logging
import re
from guild_tickets import Tickets, TicketView

import discord
from discord import app_commands

from forever_character import (ShareableCharacterView, ProfileView, ForeverAPI, LookupProblem,
                               registered, summary, profile_embed, add_armory)


CHANNEL_ID = 1572975822489526343  # 겜코 와우포에버 / ┆길드가입신청
APPLY = 'wowguild:apply:v1'
DETAILS = 'wowguild:details:v1'
TICKET_CATEGORY_ID = 1570035668640342137  # 문의 보관함
PANEL = ('**와우 길드 가입 신청**\n버튼을 누르면 문의 보관함에 나의 비공개 길드 신청 채널이 열립니다.\n'
         '스트리머가 등업 때 입력한 진영과 캐릭터명을 확인한 뒤 게임 안에서 초대합니다.')
logger = logging.getLogger(__name__)


def has_button(message, custom_id):
    return any(getattr(item, 'custom_id', None) == custom_id
               for row in message.components for item in getattr(row, 'children', ()))


def applicant(message, bot_id):
    if message.author.id != bot_id or not has_button(message, DETAILS) or not message.embeds:
        return None
    match = re.fullmatch(r'신청자: <@(\d+)>', message.embeds[0].description or '')
    return int(match[1]) if match else None


REVISED_NAME = '수정한 캐릭터명'


def _profile_entry(message, bot_id, member_id):
    if message.author.id != bot_id:
        return None
    for index, embed in enumerate(message.embeds):
        fields = {f.name: f.value for f in embed.fields}
        if (re.match(rf'^<@!?{member_id}>(?:\s|$)', fields.get('신청자 계정', ''))
                and fields.get('진영') and fields.get('캐릭터명')):
            return index, (fields['진영'], fields.get(REVISED_NAME) or fields['캐릭터명'])
    return None


def profile(message, bot_id, member_id):
    entry = _profile_entry(message, bot_id, member_id)
    return entry[1] if entry else None


async def latest_profile_record(channel, bot_id, member_id):
    async for message in channel.history(limit=None, oldest_first=False):
        entry = _profile_entry(message, bot_id, member_id)
        if entry:
            index, data = entry
            return message, index, data
    return None


async def latest_profile(channel, bot_id, member_id):
    record = await latest_profile_record(channel, bot_id, member_id)
    return record[2] if record else None


class ApplyView(discord.ui.View):
    def __init__(self, feature):
        super().__init__(timeout=None)
        self.feature = feature

    @discord.ui.button(label='길드 가입 신청', style=discord.ButtonStyle.success, custom_id=APPLY)
    async def apply(self, interaction, button):
        await self.feature.apply(interaction)


class DetailsView(discord.ui.View):
    def __init__(self, feature):
        super().__init__(timeout=None)
        self.feature = feature

    @discord.ui.button(label='초대 정보 확인', style=discord.ButtonStyle.secondary, custom_id=DETAILS)
    async def details(self, interaction, button):
        await self.feature.details(interaction)


class GuildApplications:
    def __init__(self, bot, guild_id, log_id, role_id):
        self.bot, self.guild_id = bot, guild_id
        self.log_id, self.role_id = log_id, role_id
        self.api = ForeverAPI()
        self.tickets = Tickets(self, TICKET_CATEGORY_ID)
        self.panel_lock = asyncio.Lock()

    def right_place(self, interaction):
        return interaction.guild_id == self.guild_id and interaction.channel_id == CHANNEL_ID

    async def ensure_panel(self):
        async with self.panel_lock:
            guild = self.bot.get_guild(self.guild_id)
            channel = guild and guild.get_channel(CHANNEL_ID)
            if not channel:
                logger.warning('길드가입신청 채널을 찾을 수 없습니다.')
                return
            if not channel.permissions_for(guild.me).read_message_history:
                logger.warning('길드가입신청 채널의 메시지 기록 보기 권한이 필요합니다.')
                return
            try:
                async for msg in channel.history(limit=None, oldest_first=True):
                    if msg.author.id == self.bot.user.id and has_button(msg, APPLY):
                        if msg.content != PANEL:
                            await msg.edit(content=PANEL, allowed_mentions=discord.AllowedMentions.none())
                        return
                await channel.send(PANEL, silent=True,
                                   view=ApplyView(self), allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                logger.exception('길드가입신청 패널 확인/설치 실패')

    async def apply(self, it):
        if not self.right_place(it):
            return await it.response.send_message('길드가입신청 채널에서 신청해 주세요.', ephemeral=True)
        await self.tickets.open(it)

    async def signup(self, it, uid):
        logs = it.guild.get_channel(self.log_id)
        if not logs:
            raise LookupProblem('등업 로그 채널을 찾을 수 없습니다. 운영진에게 확인해 주세요.')
        perms = logs.permissions_for(it.guild.me)
        if not (perms.view_channel and perms.read_message_history):
            raise LookupProblem('봇에 등업 로그 읽기 권한이 없습니다. 운영진에게 알려 주세요.')
        try:
            return await asyncio.wait_for(latest_profile(logs, self.bot.user.id, uid), timeout=90)
        except (discord.HTTPException, asyncio.TimeoutError) as exc:
            raise LookupProblem('등업 기록을 지금 읽을 수 없습니다. 잠시 뒤 다시 확인해 주세요.') from exc

    async def character_info(self, it, uid, *, invite=False):
        view = embed = None
        try:
            data = await self.signup(it, uid)
            if not data:
                result = ('등업 기록이 없습니다. 신청자에게 전체 이름과 진영을 개별 확인한 뒤 초대해 주세요.'
                          if invite else '내 계정의 등업 기록이 없습니다. 등업 신청 또는 운영진 확인이 필요합니다.')
            else:
                faction, name = data
                result = registered(data)
                try:
                    profile = await self.api.lookup(name)
                    if invite:
                        result += '\n' + summary(profile, faction)
                    else:
                        result = None
                        embed = profile_embed(profile, name, data)
                        view = ShareableCharacterView(uid, name, self.api, it.guild_id, it.channel_id, profile)
                except LookupProblem as exc:
                    result += f'\nAPI 조회: {exc}'
                    if not invite:
                        view = add_armory(discord.ui.View(timeout=180), name)
                if invite:
                    result += '\n신청자에게 전체 이름과 진영을 개별 확인한 뒤 게임 안에서 직접 초대해 주세요.'
        except LookupProblem as exc:
            result = str(exc)
            if invite:
                result += ' 신청자에게 전체 이름과 진영을 개별 확인해 주세요.'
        await it.edit_original_response(content=result, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())

    async def by_name(self, it, name):
        if it.guild_id != self.guild_id:
            return await it.response.send_message('이 서버에서만 사용할 수 있습니다.', ephemeral=True)
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            # Query only the KR Forever public API, never Discord registration or invite records.
            profile = await self.api.lookup(name)
            embed = profile_embed(profile, name)
            view = ProfileView(it.user.id, name, self.api, profile)
            content = None
        except LookupProblem as exc:
            content, embed, view = str(exc), None, None
        await it.edit_original_response(content=content, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())

    async def mine(self, it):
        if it.guild_id != self.guild_id:
            return await it.response.send_message('이 서버에서만 사용할 수 있습니다.', ephemeral=True)
        await it.response.defer(ephemeral=True, thinking=True)
        await self.character_info(it, it.user.id)

    async def details(self, it):
        if not self.right_place(it) or self.role_id not in [r.id for r in it.user.roles]:
            return await it.response.send_message('스트리머 역할만 초대 정보를 확인할 수 있습니다.', ephemeral=True)
        uid = applicant(it.message, self.bot.user.id)
        if uid is None:
            return await it.response.send_message('신청 정보를 확인할 수 없습니다.', ephemeral=True)
        await it.response.defer(ephemeral=True, thinking=True)
        await self.character_info(it, uid, invite=True)


def install(bot, guild_id, log_id, role_id):
    feature = GuildApplications(bot, guild_id, log_id, role_id)
    bot.add_view(ApplyView(feature))
    bot.add_view(DetailsView(feature))
    bot.add_view(TicketView(feature.tickets))
    bot.add_listener(feature.tickets.ready, 'on_ready')
    bot.add_listener(feature.ensure_panel, 'on_ready')

    @bot.tree.command(name='내캐릭터', description='내 캐릭터와 장비를 비공개로 조회하고, 원하면 이 채널에 공유합니다.')
    @app_commands.guild_only()
    async def my_character(interaction: discord.Interaction):
        await feature.mine(interaction)

    @bot.tree.command(name='캐릭터', description='한국 포에버 캐릭터를 전체 이름으로 조회합니다. 결과는 본인에게만 보입니다.')
    @app_commands.guild_only()
    @app_commands.describe(닉네임='게임 캐릭터의 주 이름과 보조 이름 (예: 화 삑)')
    async def named_character(interaction: discord.Interaction, 닉네임: str):
        await feature.by_name(interaction, 닉네임)

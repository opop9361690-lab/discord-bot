"""Guild-scoped raid controller. Off unless RAID_ENABLED=1."""
import asyncio
import logging
import discord
from discord.ext import commands, tasks
from raid_store import Store
from raid_delivery_card import FileLink
from raid_open import Panel, recover_openings
from raid_close import CloseView, RecordView, mine, maintain

log = logging.getLogger(__name__)
RAID_ANCHOR = 1565703632282845334
STAFF_CATEGORY = 1482277459939299338
NO_PINGS = discord.AllowedMentions.none()


def allowed_roles(guild, viewer):
    return [r for r in guild.roles if not r.is_default() and not r.managed and r >= viewer]


class Rooms(commands.Cog):
    def __init__(self, bot, guild_id, viewer_id):
        self.bot, self.guild_id, self.viewer_id = bot, guild_id, viewer_id
        self.lock = asyncio.Lock()
        self.store = self.state = None
        self.ready = False
        self.pending = set()
        self.category_id = self.panel_id = self.archive_id = 0

    def close_view(self):
        return CloseView(self)

    async def mine(self, interaction):
        if not self.ready:
            return await interaction.response.send_message('저장소 연결을 확인하고 있습니다. 잠시 후 다시 시도해 주세요.', ephemeral=True)
        await mine(self, interaction)

    def permitted(self, member):
        if not self.ready or getattr(getattr(member,'guild',None), 'id', None) != self.guild_id:
            return False
        viewer = member.guild.get_role(self.viewer_id)
        return bool(viewer and (member.guild_permissions.administrator or any(not role.managed and role >= viewer for role in member.roles)))

    async def setup_layout(self,guild):
        viewer = guild.get_role(self.viewer_id)
        anchor, staff = guild.get_channel(RAID_ANCHOR), guild.get_channel(STAFF_CATEGORY)
        if not viewer or not isinstance(anchor, discord.CategoryChannel) or not isinstance(staff, discord.CategoryChannel):
            raise RuntimeError('Configured role or anchor category unavailable')
        if staff.overwrites_for(guild.default_role).view_channel is not False or staff.overwrites_for(viewer).view_channel is True:
            raise RuntimeError('Review staff category access before creating archive')
        for target, override in staff.overwrites.items():
            if override.view_channel and isinstance(target, discord.Role) and not target.managed and target <= viewer:
                raise RuntimeError('Review public role access to staff archive')
        layout=self.state.setdefault('layout',{})
        async def remember(k, obj):
            layout[k]=obj.id
            await self.store.save(self.state)
            return obj
        # Never adopt unknown namesakes after a failed checkpoint.
        async def make(k,name,typ,func,parent=None):
            if layout.get(k):
                c=guild.get_channel(layout[k])
                if not isinstance(c,typ) or (parent is not None and c.category_id!=parent):
                    raise RuntimeError('Stored resource missing or moved')
                return c
            if any(c.name==name and isinstance(c,typ) and (parent is None or c.category_id==parent) for c in guild.channels):
                raise RuntimeError('Name collision: '+name)
            return await remember(k, await func())
        perms={guild.default_role:discord.PermissionOverwrite(view_channel=False),guild.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,manage_channels=True,manage_messages=True,pin_messages=True,manage_roles=True)}
        for role in allowed_roles(guild,viewer):
            perms[role]=discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,mention_everyone=False,create_public_threads=False,create_private_threads=False,send_messages_in_threads=False)
        cat=await make('category','공대채팅',discord.CategoryChannel,lambda:guild.create_category('공대채팅',overwrites=perms,reason='공대 채팅 전용 카테고리'))
        if not layout.get('positioned'):
            await cat.move(before=anchor,reason='레이드 음성 카테고리 바로 위')
            layout['positioned']=True
            await self.store.save(self.state)
        ro={k:discord.PermissionOverwrite.from_pair(*v.pair()) for k,v in perms.items()}
        for role in allowed_roles(guild,viewer):
            ro[role].send_messages=False
            ro[role].add_reactions=False
        panel=await make('panel','공대채팅개설',discord.TextChannel,lambda:guild.create_text_channel('공대채팅개설',category=cat,overwrites=ro,topic='고정 안내에서 공대채널 개설 및 내 공대 로그 받기를 선택하세요.'),cat.id)
        archive=await make('archive','공대채팅개설log',discord.TextChannel,lambda:guild.create_text_channel('공대채팅개설log',category=staff),staff.id)
        if not archive.permissions_synced or not archive.permissions_for(guild.me).send_messages:
            raise RuntimeError('Review staff archive permissions')
        self.category_id,self.panel_id,self.archive_id=cat.id,panel.id,archive.id
        if not layout.get('notice'):
            existing=None
            async for m in panel.history(limit=None):
                if m.author.id==self.bot.user.id and m.content.startswith('**공대채팅 이용 안내**'):
                    existing=m
                    break
            if existing is None:
                existing=await panel.send('**공대채팅 이용 안내**\n공대채널을 개설하거나 종료된 내 공대 로그를 받을 수 있습니다. 동시 최대 4개, 1인당 열린 방 1개, 최근 24시간 2회까지입니다. 종료 후 HTML 로그는 개설자와 메시지를 남긴 공대원만 30일간 받을 수 있습니다.',view=Panel(self),allowed_mentions=NO_PINGS,silent=True)
            await existing.pin(reason='공대 개설 및 개인 로그 수령')
            await remember('notice',existing)

    def flush_pending(self):
        for channel,uid in self.pending:
            room=next((r for r in self.state['rooms'].values() if r.get('channel')==channel and r.get('status') in ('active','opening','closing')),None)
            if room and uid not in room['members']:
                room['members'].append(uid)

    @commands.Cog.listener()
    async def on_message(self, message):
        if not message.guild or message.guild.id!=self.guild_id or message.author.bot or message.webhook_id or getattr(message.channel,'category_id',None)!=self.category_id:
            return
        room=next((r for r in (self.state or {}).get('rooms',{}).values() if r.get('channel')==message.channel.id and r.get('status') in ('active','opening','closing')),None)
        if room is None and any(r.get('status')=='opening' and not r.get('channel') for r in (self.state or {}).get('rooms',{}).values()):
            async with self.lock:
                room=next((r for r in self.state['rooms'].values() if r.get('channel')==message.channel.id and r.get('status') in ('active','opening','closing')),None)
        if not room or message.author.id in room['members']:
            return
        viewer = message.guild.get_role(self.viewer_id)
        if not viewer or not (message.author.guild_permissions.administrator or any(not r.managed and r >= viewer for r in message.author.roles)):
            return
        self.pending.add((message.channel.id,message.author.id))
        async with self.lock:
            keys=set(self.pending)
            if not keys:
                return
            self.flush_pending()
            try:
                await self.store.save(self.state)
                self.pending.difference_update(keys)
            except Exception:
                self.ready=False
                log.error('Raid participant checkpoint pending')

    @tasks.loop(seconds=60)
    async def upkeep(self):
        try:
            async with self.lock:
                if self.store is None:
                    self.store=Store()
                # Reconcile remote checkpoints, including conditional-write failures.
                self.state=await self.store.load()
                if self.pending:
                    keys=set(self.pending)
                    self.flush_pending()
                    await self.store.save(self.state)
                    self.pending.difference_update(keys)
                if not self.ready:
                    guild=self.bot.get_guild(self.guild_id)
                    if guild is None:
                        return
                    await self.setup_layout(guild)
                    self.ready=True
            await recover_openings(self)
            await maintain(self)
        except Exception as e:
            self.ready=False
            log.error('Raid initialization/maintenance failed: %s',type(e).__name__)

    @upkeep.before_loop
    async def before_upkeep(self):
        await self.bot.wait_until_ready()

    def cog_unload(self):
        self.upkeep.cancel()

async def install(bot,guild_id,viewer_id):
    cog=Rooms(bot,guild_id,viewer_id)
    await bot.add_cog(cog)
    bot.add_dynamic_items(FileLink)
    for view in (Panel(cog),CloseView(cog),RecordView(cog)):
        bot.add_view(view)
    cog.upkeep.start()

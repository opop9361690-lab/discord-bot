"""Persistent raid panel. A Discord create timeout may leave a real room.
Never expire an opening reservation on a timer. Staff can match its number and
owner to the audit reason and raid-room:<num> topic. Never delete a room to retry.
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import discord

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()
SILENT = {'silent': True, 'allowed_mentions': NO_MENTIONS}
KST = timezone(timedelta(hours=9))
DAY = 86400
NOTICE = (
    '시청자 이상이면 누구나 들어와 대화할 수 있습니다. 개설자와 메시지를 한 번이라도 남긴 공대원은 '
    '작성한 메시지를 삭제했더라도 로그를 받습니다. 읽기만 하거나 음성에만 참여한 분은 개설자를 제외하고 받을 수 없습니다.\n'
    '종료 시점에 채널에 남아 있는 메시지만 HTML 파일로 만들어 대상자에게 DM으로 보냅니다. '
    '종료 후 30일 동안 개설 기록의 **내 로그 받기** 또는 개설 패널의 **내 공대 로그 받기**로 다시 받을 수 있습니다. '
    '종료된 개설 기록은 24시간 후 운영진 전용 채널로 옮깁니다. 받은 파일은 전달할 수 있으니 개인정보는 남기지 마세요.\n'
    '개설자 또는 운영진이 공대를 종료할 수 있습니다.'
)
SETUP_ERROR = '채널 설정을 확인하지 못했습니다. 운영진에게 알려 주세요.'
RECOVERY = '개설 상태를 확인해야 합니다. 중복 개설하지 말고 운영진에게 알려 주세요.'


class OpenProblem(Exception):
    """Safe Korean feedback; never include Discord or storage response bodies."""


def _panel_scope(cog, it):
    return (it.guild is not None and it.guild.id == cog.guild_id and it.channel_id == cog.panel_id
            and not it.user.bot and cog.permitted(it.user))


def _audience(cog, ch, viewer):
    guild = ch.guild
    if (viewer.id == guild.id or ch.overwrites_for(guild.default_role).view_channel is not False
            or ch.overwrites_for(viewer).view_channel is not True):
        return False
    for target, rule in ch.overwrites.items():
        if rule.view_channel is not True or target.id == viewer.id:
            continue
        if guild.me and target.id == guild.me.id:
            continue
        if isinstance(target, discord.Role):
            if target.permissions.administrator or (not target.managed and target > viewer):
                continue
        if isinstance(target, discord.Member) and cog.permitted(target):
            continue
        return False  # Including unknown overwrite targets.
    return True


async def _setup(cog, guild):
    if guild is None or guild.id != cog.guild_id:
        raise OpenProblem(SETUP_ERROR)
    viewer = guild.get_role(cog.viewer_id)
    if not viewer or len({cog.panel_id, cog.category_id, cog.archive_id}) != 3 or not cog.archive_id:
        raise OpenProblem(SETUP_ERROR)
    category, panel, archive = await asyncio.gather(*(guild.fetch_channel(cid) for cid in
                                                      (cog.category_id, cog.panel_id, cog.archive_id)))
    if (not isinstance(category, discord.CategoryChannel) or category.guild.id != cog.guild_id
            or category.id != cog.category_id or not isinstance(panel, discord.TextChannel)
            or panel.type != discord.ChannelType.text or panel.id != cog.panel_id or panel.guild.id != cog.guild_id
            or panel.category_id != category.id or not _audience(cog, category, viewer)
            or not _audience(cog, panel, viewer)):
        raise OpenProblem(SETUP_ERROR)
    if (not guild.me or not isinstance(archive, discord.TextChannel) or archive.type != discord.ChannelType.text
            or archive.id != cog.archive_id or archive.guild.id != cog.guild_id
            or archive.category_id != 1482277459939299338 or not archive.permissions_synced
            or archive.overwrites_for(guild.default_role).view_channel is not False
            or archive.overwrites_for(viewer).view_channel is True
            or not archive.permissions_for(guild.me).view_channel or not archive.permissions_for(guild.me).send_messages):
        raise OpenProblem(SETUP_ERROR)
    for target, rule in archive.overwrites.items():
        if (rule.view_channel is True and isinstance(target, discord.Role) and not target.managed
                and target <= viewer):
            raise OpenProblem(SETUP_ERROR)
    room_perms, panel_perms = category.permissions_for(guild.me), panel.permissions_for(guild.me)
    if (not all(getattr(room_perms, key) for key in ('manage_channels', 'view_channel', 'send_messages',
                                                     'read_message_history', 'pin_messages'))
            or not panel_perms.view_channel or not panel_perms.send_messages or not panel_perms.read_message_history):
        raise OpenProblem('봇의 채널 생성·안내 작성·고정 권한을 확인해 주세요.')
    return category, panel


def _limit(state, uid, now):
    rooms = list(state['rooms'].values())
    # Closing workflows own their slot even when their closing time is already known.
    busy = [r for r in rooms if r['status'] not in ('closed', 'archived', 'expired')]
    if any(r['owner'] == uid for r in busy):
        raise OpenProblem('이미 개설 중이거나 종료되지 않은 공대가 있습니다.')
    if len(busy) >= 4:
        raise OpenProblem('공대는 서버 전체에서 동시에 4개까지만 열 수 있습니다.')
    # All remaining rooms by this owner are successful, finished opens. The
    # close workflow may already have cleared the Discord channel ID.
    if sum(r['owner'] == uid and r['created'] > now - DAY for r in rooms) >= 2:
        raise OpenProblem('최근 24시간에 공대 2개를 개설했습니다. 잠시 후 다시 시도해 주세요.')


async def _save(cog):
    try:
        await cog.store.save(cog.state)
    except (Exception, asyncio.CancelledError):
        # Unknown commit outcome. Only a freshly loaded state can unblock opens.
        cog._raid_open_uncertain_state = cog.state
        raise


def _record(num, owner_name, created, room):
    name = discord.utils.escape_markdown(' '.join(owner_name.split())[:100])
    clock = datetime.fromtimestamp(created, KST).strftime('%H:%M')
    return (f'공대 #{num:03d}\n상태 : 진행 중\n개설자 : {name}\n{clock} 개설\n'
            f'[채팅참여]({room.jump_url})')


async def _open(cog, it):
    if not _panel_scope(cog, it):
        raise OpenProblem('이 서버의 개설 패널에서 시청자 이상만 공대를 개설할 수 있습니다.')
    category, panel = await _setup(cog, it.guild)
    async with cog.lock:
        if not _panel_scope(cog, it) or not cog.state or getattr(cog, '_raid_open_uncertain_state', None) is cog.state:
            raise OpenProblem(RECOVERY)
        now = int(time.time())
        uid = it.user.id
        _limit(cog.state, uid, now)
        num, rooms = cog.state['next'], cog.state['rooms']
        if type(num) is not int or num < 1 or str(num) in rooms:
            raise OpenProblem(RECOVERY)
        row = {'num': num, 'owner': uid, 'owner_name': it.user.display_name,
               'channel': 0, 'notice': 0, 'record': 0, 'open_step': 'creating', 'created': now,
               'status': 'opening', 'members': [uid], 'closed': 0, 'sent': []}
        rooms[str(num)] = row
        cog.state['next'] = num + 1
        await _save(cog)  # Durable reservation before the first creating API call.
        topic = (f'raid-room:{num} | 시청자 이상 참여 · 개설자·작성자(글 삭제 시에도)에게 종료 시 남은 대화를 HTML로 DM 전송. '
                 '종료 후 30일간 다시 받기 / 공개 종료 기록 24시간 / 개인정보 작성 금지 / 개설자·운영진이 종료.')
        try:
            room = await it.guild.create_text_channel(f'공대채팅-{num:03d}', category=category,
                    topic=topic, reason=f'공대 #{num:03d} 개설자 ID {uid}')  # Inherit category overwrites.
        except discord.HTTPException as exc:
            # Definite rejection vs timeout/5xx with uncertain outcome.
            if exc.status in (400, 401, 403, 404):
                del rooms[str(num)]
                try:
                    await _save(cog)
                except (Exception, asyncio.CancelledError):
                    rooms[str(num)] = row
                    raise
                raise OpenProblem('채널을 만들지 못했습니다. 개설 횟수는 차감되지 않았습니다. 운영진에게 알려 주세요.') from None
            raise
        row['channel'] = room.id
        row['open_step'] = 'notice_ready'
        await _save(cog)
        if (room.guild.id != cog.guild_id or room.category_id != category.id
                or room.overwrites != category.overwrites):
            raise OpenProblem(RECOVERY)
        await _finish_open(cog, row, room, panel)
        return f'[공대 #{num:03d} 채팅에 참여하기]({room.jump_url})'


def _first_text(row):
    return f"공대채널({row['num']:03d})가 개설되었습니다.\n{NOTICE}"


async def _finish_open(cog, row, room, panel, first=None, record=None):
    """Caller owns cog.lock. Never repeat a POST after its persisted sending intent."""
    notice = _first_text(row)
    if first is None:
        if row.get('open_step') != 'notice_ready' or row.get('notice') or row.get('record') or record:
            raise OpenProblem('notice outcome unknown')
        row['open_step'] = 'notice_sending'
        await _save(cog)
        first = await room.send(notice, view=cog.close_view(), nonce=f'rn:{room.id}', **SILENT)
    if row.get('notice') != first.id:
        step = row.get('open_step')
        row['notice'] = first.id
        # Legacy rows have no pre-send intent. Never infer that a missing public
        # record was not sent (or was not deleted) just because history is empty.
        if step in ('creating', 'notice_ready', 'notice_sending'):
            row['open_step'] = 'notice_saved'
        await _save(cog)
    if record is not None and (row.get('record') != record.id or row.get('open_step') != 'record_saved'):
        row['record'], row['open_step'] = record.id, 'record_saved'
        await _save(cog)  # Checkpoint discovered evidence before touching Discord.
    if record is None and (row.get('open_step') != 'notice_saved' or row.get('record')):
        raise OpenProblem('record outcome unknown')
    if not first.pinned:
        await first.pin(reason='공대채널 이용 및 기록 수령 안내')
    if record is None:
        body = _record(row['num'], row['owner_name'], row['created'], room)
        row['open_step'] = 'record_sending'
        await _save(cog)
        record = await panel.send(body, nonce=f'rr:{room.id}', **SILENT)
    if row.get('record') != record.id or row.get('open_step') != 'record_saved':
        row['record'] = record.id
        row['open_step'] = 'record_saved'
        await _save(cog)
    final = f"{notice}\n[공대 #{row['num']:03d} 개설기록]({record.jump_url})"
    if first.content != final:
        await first.edit(content=final, view=cog.close_view(), allowed_mentions=NO_MENTIONS)
    row['status'] = 'active'
    row.pop('open_step', None)
    row.pop('open_warned', None)
    try:
        await _save(cog)
    except (Exception, asyncio.CancelledError):
        row['status'], row['open_step'] = 'opening', 'record_saved'
        raise


async def _opening_room(cog, guild, category, row, inventory):
    num, uid = row['num'], row['owner']
    marker = f'raid-room:{num} | '
    found = []
    for item in inventory:
        if not isinstance(item, dict) or type(item.get('type')) is not int:
            raise OpenProblem('invalid inventory')
        if item['type'] != discord.ChannelType.text.value or str(item.get('parent_id')) != str(category.id):
            continue
        if (item.get('topic') or '').startswith(marker):
            found.append(int(item['id']))
    if len(found) != 1:
        raise OpenProblem('missing or nonunique topic')
    cid = found[0]
    if (row['channel'] not in (0, cid) or cid in (cog.panel_id, cog.archive_id)
            or any(r is not row and r.get('channel') == cid for r in cog.state['rooms'].values())):
        raise OpenProblem('channel collision')
    room = await guild.fetch_channel(cid)
    if (not isinstance(room, discord.TextChannel) or room.type != discord.ChannelType.text or room.id != cid
            or room.guild.id != guild.id or room.category_id != category.id or room.overwrites != category.overwrites
            or room.name != f'공대채팅-{num:03d}' or not (room.topic or '').startswith(marker)):
        raise OpenProblem('scope mismatch')
    if not row['channel']:
        # A channel name or copyable topic is never proof of creation by this bot.
        action = discord.AuditLogAction.channel_create
        reason = f'공대 #{num:03d} 개설자 ID {uid}'
        since = datetime.fromtimestamp(max(0, row['created'] - 60), timezone.utc)
        async for entry in guild.audit_logs(limit=None, action=action, user=guild.me, after=since):
            if (entry.action == action and entry.user_id == guild.me.id and entry.reason == reason
                    and getattr(entry.target, 'id', None) == cid):
                break
        else:
            raise OpenProblem('create not attributable')
        row['channel'] = cid
        if row.get('open_step') == 'creating':
            row['open_step'] = 'notice_ready'
        await _save(cog)
    return room


async def _own_message(channel, bot_id, heading, saved_id, after):
    found = None
    async for msg in channel.history(limit=None, after=after):
        if (msg.author.id != bot_id or msg.webhook_id is not None or msg.channel.id != channel.id
                or msg.guild is None or msg.guild.id != channel.guild.id):
            continue
        if msg.content.partition('\n')[0] != heading:
            continue
        if found is not None or (saved_id and msg.id != saved_id):
            raise OpenProblem('duplicate or conflicting evidence')
        found = msg
    if saved_id and found is None:
        raise OpenProblem('checkpointed message unavailable')
    return found


async def _warn_open(cog, row, reason):
    if not row.get('open_warned'):
        row['open_warned'] = True
        await _save(cog)
        log.warning('Raid opening isolated: guild=%s num=%s reason=%s', cog.guild_id, row['num'], reason)


async def recover_openings(cog):
    """Run after state/layout load, outside cog.lock. Never create or delete a room."""
    async with cog.lock:
        if not cog.state:
            return
        if getattr(cog, '_raid_open_uncertain_state', None) is cog.state:
            raise OpenProblem('reload raid state before reconciliation')
        rows = [(key, r) for key, r in cog.state['rooms'].items() if r.get('status') == 'opening']
        if not rows:
            return
        try:
            guild = cog.bot.get_guild(cog.guild_id)
            category, panel = await _setup(cog, guild)
            if not cog.bot.user or guild.me.id != cog.bot.user.id:
                raise OpenProblem('wrong bot identity')
            # Do not let unrelated, newer Discord channel types break the index.
            # Same REST endpoint as fetch_channels(); fetch the actual candidate
            # separately and verify its type, ACL and guild before using it.
            inventory = await guild._state.http.get_all_guild_channels(guild.id)
            if not isinstance(inventory, list):
                raise OpenProblem('invalid channel inventory')
        except Exception as exc:
            for _, row in rows:
                await _warn_open(cog, row, type(exc).__name__)
            return
        for key, row in rows:
            try:
                if str(row['num']) != key or type(row['num']) is not int or row['num'] < 1:
                    raise OpenProblem('invalid reservation number')
                room = await _opening_room(cog, guild, category, row, inventory)
                label = f"{row['num']:03d}"
                # Use server-derived channel creation time, not the worker clock.
                # Neither message could predate this room; include its entire first second.
                after = discord.utils.snowflake_time(room.id) - timedelta(seconds=1)
                first = await _own_message(room, guild.me.id, f'공대채널({label})가 개설되었습니다.', row.get('notice', 0), after)
                record = await _own_message(panel, guild.me.id, f'공대 #{label}', row['record'], after)
                # A heading alone must not authorize editing some other bot message.
                if record:
                    lines = record.content.splitlines()
                    if (len(lines) != 5 or lines[1] != '상태 : 진행 중' or not lines[2].startswith('개설자 : ')
                            or lines[3] != datetime.fromtimestamp(row['created'], KST).strftime('%H:%M 개설')
                            or lines[4] != f'[채팅참여]({room.jump_url})'):
                        raise OpenProblem('record evidence mismatch')
                if first:
                    body = _first_text(row)
                    if first.content != body and not (record and first.content == f'{body}\n[공대 #{label} 개설기록]({record.jump_url})'):
                        raise OpenProblem('notice evidence mismatch')
                await _finish_open(cog, row, room, panel, first, record)
            except Exception as exc:
                if getattr(cog, '_raid_open_uncertain_state', None) is cog.state:
                    raise  # Unknown storage revision: do not touch another reservation.
                reason = str(exc) if isinstance(exc, OpenProblem) else type(exc).__name__
                await _warn_open(cog, row, reason)


async def _submit(cog, it):
    await it.response.defer(ephemeral=True, thinking=True)
    try:
        result = await _open(cog, it)
    except OpenProblem as exc:
        result = str(exc)
    except Exception as exc:
        # Do not log a response body, token, modal payload or chat content.
        log.error('Raid opening stopped: guild=%s owner=%s error=%s', it.guild_id, it.user.id, type(exc).__name__)
        result = RECOVERY
    await it.edit_original_response(content=result, allowed_mentions=NO_MENTIONS)


class OpenModal(discord.ui.Modal):
    def __init__(self, cog, uid):
        super().__init__(title='공대채널 개설 안내', timeout=300)
        self.cog, self.uid = cog, uid
        self.add_item(discord.ui.TextDisplay(NOTICE + '\n동시 개설: 서버 4개, 개인 1개. 개인별 최근 24시간 2회.'))
        self.agree = discord.ui.Checkbox(custom_id='raid:consent:v1')
        self.add_item(discord.ui.Label(text='위 내용을 확인했으며 공대채널 개설에 동의합니다.', component=self.agree))

    async def on_submit(self, interaction):
        if interaction.user.id != self.uid or self.agree.value is not True:
            return await interaction.response.send_message('개설 안내에 동의해야 합니다.', ephemeral=True,
                                                            allowed_mentions=NO_MENTIONS)
        await _submit(self.cog, interaction)


async def on_panel_open(cog, interaction):
    if not _panel_scope(cog, interaction):
        return await interaction.response.send_message('개설 패널에서 시청자 이상만 사용할 수 있습니다.',
                                                        ephemeral=True, allowed_mentions=NO_MENTIONS)
    await interaction.response.send_modal(OpenModal(cog, interaction.user.id))


class Panel(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label='공대채널 개설', style=discord.ButtonStyle.primary, custom_id='raid:open:v1')
    async def create(self, it, button):
        await on_panel_open(self.cog, it)

    @discord.ui.button(label='내 공대 로그 받기', style=discord.ButtonStyle.secondary, custom_id='raid:mine:v1')
    async def mine(self, it, button):
        if it.guild_id != self.cog.guild_id or it.channel_id != self.cog.panel_id:
            return await it.response.send_message('지정된 공대 개설 패널에서 이용해 주세요.', ephemeral=True,
                                                  allowed_mentions=NO_MENTIONS)
        await self.cog.mine(it)

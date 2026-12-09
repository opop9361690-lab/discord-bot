"""Crash-recoverable raid closure, participant-only transcripts and metadata archive."""
import asyncio
from datetime import datetime, timedelta, timezone
import io
import logging
import time
import zipfile

import discord
import raid_html
from raid_delivery_card import summary, attachment_link

log = logging.getLogger(__name__)
DAY = 86400
RETENTION = 30 * DAY
LIMIT = 8 * 1024 * 1024
PAGE = 20
NONE = discord.AllowedMentions.none()
# Voice/poll/attachment sends already require send_messages. Do not alter
# additional permissions unnecessarily (the bot may not even have them).
WRITE = ('send_messages', 'send_messages_in_threads', 'create_public_threads', 'create_private_threads')


class Problem(Exception):
    """Safe to display in a private response."""


def rooms(cog):
    return (cog.state or {}).get('rooms', {})


def audience(r):
    return {int(r['owner']), *map(int, r.get('members', ()))}


def eligible(cog, it, r):
    return (getattr(cog, 'ready', True) and it.guild_id == cog.guild_id and r and r.get('status') == 'closed'
            and not r.get('expired') and time.time() < r['closed'] + RETENTION
            and it.user.id in audience(r))


def resolve(cog, key, value):
    return next((r for r in rooms(cog).values() if r.get(key) == value), None)


def closer(cog, it, r):
    p = getattr(it.user, 'guild_permissions', None)
    return (getattr(cog, 'ready', True) and it.guild_id == cog.guild_id and r and it.channel_id == r.get('channel')
            and r.get('status') == 'active' and (it.user.id == r['owner'] or
            (p and (p.administrator or p.manage_channels))))


async def save(cog, r, **updates):
    # Preserve the Store's versioned state object. Never let an unsaved phase
    # in memory authorize a later external side effect after a failed save.
    old = r.copy()
    r.update(updates)
    try:
        await cog.store.save(cog.state)
    except BaseException:
        r.clear()
        r.update(old)
        raise


async def channel(cog, cid):
    g = cog.bot.get_guild(cog.guild_id)
    if not g or not cid:
        raise RuntimeError('missing guild/channel')
    ch = await g.fetch_channel(cid)
    if not isinstance(ch, discord.TextChannel) or ch.id != cid or ch.guild.id != cog.guild_id:
        raise RuntimeError('unexpected raid channel')
    return ch


async def live(cog, r):
    if r['channel'] in (cog.panel_id, cog.archive_id):
        raise RuntimeError('refusing to edit management channel')
    ch = await channel(cog, r['channel'])
    if getattr(cog, 'category_id', None) and (ch.category_id != cog.category_id or
            not (ch.topic or '').startswith(f"raid-room:{r['num']} |")):
        raise RuntimeError('raid channel moved or marker changed')
    return ch


def files(num, data):
    if not isinstance(data, bytes) or not data:
        raise ValueError('missing HTML')
    name = f'raid-{num}'
    if len(data) <= LIMIT:
        yield discord.File(io.BytesIO(data), filename=name + '.html')
        return
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr(name + '.html', data)
    multi = buf.tell() > LIMIT
    buf.seek(0)
    i = 1
    while piece := buf.read(LIMIT):
        yield discord.File(io.BytesIO(piece), filename=name + '.zip' + (f'.{i:03}' if multi else ''))
        i += 1


async def deliver(send, r, data, private, uid):
    # The generator escapes user text, so literal article tags count complete messages.
    # V2 does not expand an attachment unless a File component is present.
    count = data.count(b'<article>')
    for f in files(r['num'], data):
        try:
            options = {'ephemeral': True, 'wait': True} if private else {'silent': True}
            message = await send(file=f, view=summary(r, uid, count, f.filename), allowed_mentions=NONE, **options)
            # Linking requires the uploaded attachment URL. The first card always
            # has a restart-safe file action if editing it fails or a link expires.
            link = attachment_link(message)
            if link and message.attachments:
                try:
                    await message.edit(view=summary(r, uid, count, link[0], link[1]), attachments=message.attachments, allowed_mentions=NONE)
                except (discord.HTTPException, OSError):
                    log.warning('Raid receipt link edit unavailable; file button retained')
        finally:
            f.close()


async def reply(it, text, **kwargs):
    await it.followup.send(text, ephemeral=True, allowed_mentions=NONE, **kwargs)


async def error(it, exc):
    if isinstance(exc, Problem):
        await reply(it, str(exc))
    else:
        log.exception('raid interaction failed')
        await reply(it, '처리하지 못했습니다. 잠시 후 다시 시도해 주세요.')


async def download(cog, it, r):
    if not eligible(cog, it, r):
        raise Problem('열람 가능한 기록이 없거나 보관 기간이 지났습니다.')
    data = await cog.store.get_html(r['num'])
    if not eligible(cog, it, r):
        raise Problem('열람 기간이 지났습니다.')
    await deliver(it.followup.send, r, data, True, it.user.id)


class RecordView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label='내 로그 받기', custom_id='raid:record:log:v1', style=discord.ButtonStyle.secondary)
    async def record(self, it, button):
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.cog.lock:
                r = resolve(self.cog, 'record', it.message.id) if it.channel_id == self.cog.panel_id else None
                await download(self.cog, it, r)
        except Exception as exc:
            await error(it, exc)


def recent(cog, it):
    return sorted((r for r in rooms(cog).values() if eligible(cog, it, r)),
                  key=lambda r: (r['closed'], r['num']), reverse=True)


class Picker(discord.ui.View):
    def __init__(self, cog, uid, page, rows):
        super().__init__(timeout=180)
        self.cog, self.uid, self.page = cog, uid, page
        self.select = discord.ui.Select(placeholder='공대 기록 선택', options=[
            discord.SelectOption(label=f"공대 #{r['num']:03d}", value=str(r['num']),
                description=(datetime.fromtimestamp(r['closed'], timezone(timedelta(hours=9))).strftime('%Y-%m-%d %H:%M KST')
                             + ' 종료 · 개설자 ' + str(r.get('owner_name') or r['owner']))[:100])
            for r in rows[page*PAGE:(page+1)*PAGE]])
        self.select.callback = self.choose
        self.add_item(self.select)
        self.prev.disabled = page == 0
        self.nxt.disabled = (page+1)*PAGE >= len(rows)

    async def interaction_check(self, it):
        if it.user.id == self.uid and it.guild_id == self.cog.guild_id:
            return True
        await it.response.send_message('본인의 기록 목록만 사용할 수 있습니다.', ephemeral=True)
        return False

    async def choose(self, it):
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.cog.lock:
                await download(self.cog, it, rooms(self.cog).get(self.select.values[0]))
        except Exception as exc:
            await error(it, exc)

    async def turn(self, it, step):
        await it.response.defer()
        async with self.cog.lock:
            rows = recent(self.cog, it)
            p = max(0, min(self.page + step, (len(rows)-1)//PAGE))
            await it.edit_original_response(content=(f'내 공대 기록 · {p+1}/{(len(rows)+PAGE-1)//PAGE}쪽'
                                            if rows else '열람 가능한 기록이 없습니다.'),
                                            view=Picker(self.cog, it.user.id, p, rows) if rows else None)

    @discord.ui.button(label='이전', row=1)
    async def prev(self, it, button):
        await self.turn(it, -1)

    @discord.ui.button(label='다음', row=1)
    async def nxt(self, it, button):
        await self.turn(it, 1)


async def mine(cog, interaction):
    it = interaction
    await it.response.defer(ephemeral=True, thinking=True)
    try:
        async with cog.lock:
            rows = recent(cog, it)
            if len(rows) == 1:
                await download(cog, it, rows[0])
            elif rows:
                await reply(it, f'내 공대 기록 · 1/{(len(rows)+PAGE-1)//PAGE}쪽',
                            view=Picker(cog, it.user.id, 0, rows))
            else:
                await reply(it, '최근 30일 동안 열람 가능한 기록이 없습니다.')
    except Exception as exc:
        await error(it, exc)


def original(ch):
    entries = ch.overwrites
    entries.setdefault(ch.guild.default_role, discord.PermissionOverwrite())
    return {str(k.id): {field: getattr(v, field) for field in WRITE} for k, v in entries.items()}


async def access(ch, before, restore=False):
    # Bulk edit: no half-frozen role hierarchy; preserve unrelated fields.
    entries = ch.overwrites
    entries.setdefault(ch.guild.default_role, discord.PermissionOverwrite())
    changed = False
    if not restore and set(before) != {str(k.id) for k in entries}:
        raise RuntimeError('ACL changed during close')
    for target, ov in list(entries.items()):
        prior = before.get(str(target.id))
        if prior is None:
            continue
        for field in WRITE:
            value = getattr(ov, field)
            desired = prior[field] if restore else False
            if value != desired and (not restore or value is False):
                setattr(ov, field, desired)
                changed = True
        if ov.is_empty():
            entries.pop(target)
    if changed:
        await ch.edit(overwrites=entries, reason='공대 마감: 채팅 권한 ' + ('복원' if restore else '동결'))


async def history(ch):
    p = ch.permissions_for(ch.guild.me)
    if not (p.view_channel and p.read_message_history):
        raise RuntimeError('missing transcript read permission')
    return [m async for m in ch.history(limit=None, oldest_first=True)]


async def authors(cog, guild, r, messages):
    # Preserve everyone already entitled at send time (even after a demotion
    # or deletion). Visible history repairs missed events; a stray overwrite
    # must not make a previously unverified outsider a transcript recipient.
    ids = audience(r)
    unknown = {m.author.id: m.author for m in messages if not m.author.bot and not m.webhook_id
               and m.author.id not in ids}
    if not unknown:
        return sorted(ids)
    viewer = guild.get_role(cog.viewer_id)
    if not viewer:
        raise RuntimeError('missing viewer role')
    for uid, author in unknown.items():
        member = guild.get_member(uid)
        if member is None and isinstance(author, discord.Member) and author.guild.id == guild.id:
            member = author
        if member is None:
            try:
                member = await guild.fetch_member(uid)
            except discord.NotFound:
                continue
        if (isinstance(member, discord.Member) and member.id == uid and member.guild.id == cog.guild_id
                and not member.bot and (member.guild_permissions.administrator or
                any(not role.managed and role >= viewer for role in member.roles))):
            ids.add(uid)
    return sorted(ids)


async def restore_locked(cog, r):
    ch = await live(cog, r)
    await access(ch, r['freeze_acl'], restore=True)
    await save(cog, r, status='active', freeze_acl=None)


async def capture_locked(cog, r):
    ch = await live(cog, r)
    try:
        await access(ch, r['freeze_acl'])
        messages = await history(ch)
        ids = await authors(cog, ch.guild, r, messages)
        data = await asyncio.to_thread(raid_html.render, r['num'], messages)
        if not isinstance(data, bytes) or not data:
            raise RuntimeError('empty transcript')
        await cog.store.put_html(r['num'], data)
    except Exception:
        await save(cog, r, status='restoring')
        await restore_locked(cog, r)
        raise
    if hasattr(cog, 'flush_pending'):
        cog.flush_pending()
    await save(cog, r, status='closed', members=sorted(audience(r) | set(ids)), closed=int(time.time()), freeze_acl=None)


class Confirm(discord.ui.View):
    def __init__(self, cog, uid, num):
        super().__init__(timeout=90)
        self.cog, self.uid, self.num = cog, uid, num

    @discord.ui.button(label='마감 확정', style=discord.ButtonStyle.danger)
    async def confirm(self, it, button):
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.cog.lock:
                r = rooms(self.cog).get(str(self.num))
                if it.user.id != self.uid or not closer(self.cog, it, r):
                    raise Problem('개설자 또는 채널 관리 권한이 있는 운영진만 열린 방을 마감할 수 있습니다.')
                ch = await live(self.cog, r)
                await save(self.cog, r, status='closing', freeze_acl=original(ch))
                await capture_locked(self.cog, r)
            self.stop()
            await reply(it, f'{self.num}번 공대 기록을 저장했습니다. 개인 전송과 채널 정리를 진행합니다.')
            async with self.cog.lock:
                current = rooms(self.cog).get(str(self.num))
                if current and current.get('status') == 'closed':
                    await closed_locked(self.cog, current)
        except Exception as exc:
            await error(it, exc)

    @discord.ui.button(label='취소')
    async def cancel(self, it, button):
        if it.user.id != self.uid:
            await it.response.send_message('본인의 확인 화면만 사용할 수 있습니다.', ephemeral=True)
            return
        self.stop()
        await it.response.edit_message(content='마감을 취소했습니다.', view=None)


class CloseView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label='공대 종료', custom_id='raid:close:v1', style=discord.ButtonStyle.danger)
    async def close(self, it, button):
        await it.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.cog.lock:
                r = resolve(self.cog, 'channel', it.channel_id)
                if not closer(self.cog, it, r):
                    raise Problem('개설자 또는 채널 관리 권한이 있는 운영진만 열린 방을 마감할 수 있습니다.')
                ch = await live(self.cog, r)
                ids = await authors(self.cog, ch.guild, r, await history(ch))
                if ids != r.get('members'):
                    await save(self.cog, r, members=ids)
                await reply(it, f"{r['num']}번 공대 (<#{ch.id}>)를 마감할까요?\n"
                            f'기록 수신 대상은 개설자와 대화 작성자 총 {len(ids)}명(중복 제외)입니다. '
                            '최종 대화를 저장한 뒤 이 방을 삭제합니다.', view=Confirm(self.cog, it.user.id, r['num']))
        except Exception as exc:
            await error(it, exc)


def metadata(r):
    name = discord.utils.escape_markdown(' '.join(str(r.get('owner_name') or r['owner']).split())[:100])
    return (f"공대 #{r['num']:03d}\n상태 : 종료\n개설자 : {name}\n"
            f"개설 : <t:{int(r['created'])}:f>\n종료 : <t:{int(r['closed'])}:f>\n"
            f"로그 만료 : <t:{int(r['closed']+RETENTION)}:f>")


async def owned_message(cog, ch, mid):
    m = await ch.fetch_message(mid)
    if not mid or m.id != mid or m.author.id != cog.bot.user.id:
        raise RuntimeError('unexpected record owner')
    return m


async def dms(cog, r):
    candidates = sorted(audience(r) - set(r.get('sent', ())) - set(r.get('sending', ())))
    if not candidates:
        return
    data = await cog.store.get_html(r['num'])
    if not data:
        raise RuntimeError('missing transcript; will not delete channel')
    for uid in candidates:
        if time.time() >= r['closed'] + RETENTION:
            break
        await save(cog, r, sending=[*r.get('sending', ()), uid])
        try:
            u = cog.bot.get_user(uid) or await cog.bot.fetch_user(uid)
            if u.bot:
                continue
            await deliver(u.send, r, data, False, uid)
        except Exception as exc:
            log.warning('raid %s DM unavailable: %s', r['num'], type(exc).__name__)
            continue
        await save(cog, r, sent=[*r.get('sent', ()), uid], sending=[v for v in r['sending'] if v != uid])


async def archive(cog, r):
    if r.get('record_removed'):
        return
    if cog.archive_id == cog.panel_id:
        raise RuntimeError('public and archive channels coincide')
    a = await channel(cog, cog.archive_id)
    staff = await a.guild.fetch_channel(1482277459939299338)
    viewer = a.guild.get_role(cog.viewer_id)
    if (not isinstance(staff, discord.CategoryChannel) or a.category_id != staff.id
            or a.overwrites != staff.overwrites or not viewer
            or a.overwrites_for(a.guild.default_role).view_channel is not False
            or a.overwrites_for(viewer).view_channel is True
            or not a.permissions_for(a.guild.me).read_message_history):
        raise RuntimeError('archive permissions changed')
    for role in a.guild.roles:
        if not role.is_default() and role <= viewer and a.overwrites_for(role).view_channel is True:
            raise RuntimeError('public access to archive')
    # Synthesized metadata only. Reconcile an ambiguous post by its exact
    # bot-authored content before issuing another copy request.
    text = metadata(r) + f"\n개설 기록 ID: {int(r['record'])}"
    if not r.get('archive_record'):
        found = None
        if r.get('archive_pending'):
            async for m in a.history(after=discord.Object(id=r['record']), limit=None):
                if m.author.id == cog.bot.user.id and m.content == text:
                    found = m
                    break
        else:
            await save(cog, r, archive_pending=True)
        if found is None:
            found = await a.send(text, allowed_mentions=NONE, silent=True)
        await save(cog, r, archive_record=found.id)
    try:
        dest = await owned_message(cog, a, r['archive_record'])
    except discord.NotFound:
        # A confirmed missing destination is not a successful transfer. Keep
        # the public card intact and reconcile/recreate the copy next pass.
        await save(cog, r, archive_record=None)
        raise
    if dest.content != text:
        raise RuntimeError('archive metadata changed')
    p = await channel(cog, cog.panel_id)
    try:
        source = await owned_message(cog, p, r['record'])
        await source.delete()
    except discord.NotFound:
        pass
    await save(cog, r, record_removed=True)


async def closed_locked(cog, r):
    now = time.time()
    if now >= r['closed'] + RETENTION and not r.get('expired'):
        await cog.store.delete_html(r['num'])
        await save(cog, r, expired=True, members=[], sent=[], sending=[])
    if not r.get('record_ready') and not r.get('record_removed'):
        p = await channel(cog, cog.panel_id)
        try:
            m = await owned_message(cog, p, r['record'])
        except discord.NotFound:
            m = None  # A moderator removed the individual card: global picker still works.
        if m:
            await m.edit(content=metadata(r), view=RecordView(cog), allowed_mentions=NONE)
        await save(cog, r, record_ready=True)
    if not r.get('expired'):
        await dms(cog, r)
    if not r.get('room_deleted'):
        if not r.get('delete_pending'):
            await save(cog, r, delete_pending=True)
        try:
            ch = await live(cog, r)
            await ch.delete(reason=f"공대 #{r['num']:03d} 마감 · 기록 저장 완료")
        except discord.NotFound:
            pass
        await save(cog, r, room_deleted=True)
    if now >= r['closed'] + DAY:
        await archive(cog, r)


async def maintain(cog):
    """Called unlocked. Never infer completed openings from age or names."""
    async with cog.lock:
        keys = list(rooms(cog))
    failed = False
    for key in keys:
        try:
            async with cog.lock:
                r = rooms(cog).get(key)
                if not r:
                    continue
                if r['status'] == 'restoring':
                    await restore_locked(cog, r)
                elif r['status'] == 'closing':
                    await capture_locked(cog, r)
                if r['status'] == 'closed':
                    await closed_locked(cog, r)
        except Exception as exc:
            log.error('raid %s maintenance failed: %s', key, type(exc).__name__)
            failed = True
    if failed:
        raise RuntimeError('raid maintenance needs retry')

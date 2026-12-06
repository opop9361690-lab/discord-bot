"""Durable guild tickets; all timestamps are integer UTC Unix seconds.

On a *newly created* channel only, set ticket_topic(owner) and send one
make_embed(channel.id, guild.id, new_ticket(owner, created_at), profile).
Never adopt a pre-existing channel. A topic is a discovery hint, not proof.
On restart, find the original message in Discord history. Only a unique
read_state result from that channel may authorize an operation. Missing marker,
ambiguous markers or unreadable history mean no deletion, even on rollback.

Single writer: lock the channel, refetch the marker, validate read_state,
check permissions/expiry, then edit that same message with make_embed and
read_profile(message). A None transition means don't edit. Use the same lock
and fresh checks for cleanup. Discord message edits are not compare-and-swap;
two simultaneously active bot processes are not supported by this protocol.
"""
from __future__ import annotations

from base64 import b64decode, urlsafe_b64encode
from dataclasses import dataclass, replace
import json

import discord


TOPIC_PREFIX = 'wowguild:ticket:v1:'
_SCHEMA = 'wowguild:ticket:v1'
_DAY = 24 * 60 * 60
_DEDUP_SECONDS = 60
_MAX_TIME = 253402300799  # UTC 9999-12-31 23:59:59


def _uint(value, maximum, minimum=0):
    return type(value) is int and minimum <= value <= maximum


def _snowflake(value):
    return _uint(value, (1 << 64) - 1, 1)


def _short_text(value, limit):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= limit
            and not any(ord(c) < 32 or 0xd800 <= ord(c) <= 0xdfff for c in value))


@dataclass(frozen=True)
class Ticket:
    owner: int
    expires: int
    claimant: int = 0
    claimed_name: str = ''
    extended: int = 0  # timestamp of last successful extension, or zero

    def __post_init__(self):
        if not (_snowflake(self.owner) and _uint(self.expires, _MAX_TIME, 1)
                and _uint(self.extended, self.expires - 1)
                and ((_snowflake(self.claimant) and _short_text(self.claimed_name, 128))
                     or (_uint(self.claimant, 0) and self.claimed_name == ''))):
            raise ValueError('invalid ticket state')


def ticket_topic(owner: int) -> str:
    if not _snowflake(owner):
        raise ValueError('invalid ticket owner')
    return f'{TOPIC_PREFIX}{owner}'


def new_ticket(owner: int, created_at: int) -> Ticket:
    """Use channel.created_at, not panel creation time or process start time."""
    if not _uint(created_at, _MAX_TIME - 2 * _DAY):
        raise ValueError('invalid creation timestamp')
    return Ticket(owner, created_at + 2 * _DAY)


def extend(ticket: Ticket, now: int) -> Ticket | None:
    """Add 24h to the existing deadline; never revive or double-extend."""
    if (not _uint(now, ticket.expires - 1, 1) or ticket.expires > _MAX_TIME - _DAY
            or (ticket.extended and now - ticket.extended < _DEDUP_SECONDS)):
        return None
    return replace(ticket, expires=ticket.expires + _DAY, extended=now)


def claim(ticket: Ticket, user_id: int, display_name: str) -> Ticket | None:
    """First claim wins, including the name it had at the time of the claim."""
    if ticket.claimant or not _snowflake(user_id) or not _short_text(display_name, 128):
        return None
    return replace(ticket, claimant=user_id, claimed_name=display_name)


def _profile(data):
    # Log inputs are free text. Render ordinary full names verbatim; do not
    # turn malformed input into mentions, markdown links or new embed fields.
    if (isinstance(data, tuple) and len(data) == 2
            and all(_short_text(s, 128) and not any(c in s for c in '<>@[]`*|\\') for s in data)):
        return data
    return None


def read_profile(embed_or_message) -> tuple[str, str] | None:
    """Read original profile for a control edit, after read_state succeeds."""
    if isinstance(embed_or_message, discord.Embed):
        embed = embed_or_message
    else:
        embeds = getattr(embed_or_message, 'embeds', ())
        if len(embeds) != 1:
            return None
        embed = embeds[0]
    fields = [(f.name, f.value) for f in embed.fields if f.name in ('진영', '캐릭터명')]
    values = dict(fields)
    if len(fields) != 2 or len(values) != 2:
        return None
    return _profile((values['진영'], values['캐릭터명']))


def _link(guild_id: int, channel_id: int) -> str:
    return f'https://discord.com/channels/{guild_id}/{channel_id}#ticket-v1='


CHARACTER_FIELD = '블리자드 캐릭터 정보'


def read_character_card(message):
    """Presentation only; use only after verifying the original control message."""
    embeds = getattr(message, 'embeds', ())
    if len(embeds) == 1:
        values = [f.value for f in embeds[0].fields if f.name == CHARACTER_FIELD]
        if len(values) == 1 and isinstance(values[0], str) and 0 < len(values[0]) <= 1024:
            return values[0]
    return None


def make_embed(channel_id: int, guild_id: int, ticket: Ticket,
               data: tuple[str, str] | None = None, *, character: str | None = None) -> discord.Embed:
    """Build or replace the single control embed; data is (faction, full name)."""
    if not _snowflake(channel_id) or not _snowflake(guild_id):
        raise ValueError('invalid ticket location')
    status = '초대 대기 중'
    if ticket.claimant:
        name = discord.utils.escape_mentions(discord.utils.escape_markdown(ticket.claimed_name, ignore_links=False))
        status = f'{name}님이 초대 중입니다.'
    embed = discord.Embed(title='길드 가입 신청서', description=(
        f'신청자: <@{ticket.owner}>\n게임에서 초대를 받지 못했거나 등업 기록이 다르면 이 채널에 남겨주세요.\n'
        '신청 채널은 생성 후 48시간이 지나면 자동 삭제됩니다. '
        '신청자와 스트리머는 삭제 예정 시간을 24시간씩 연장할 수 있습니다.'))
    embed.add_field(name='진행 상태', value=status, inline=False)
    profile = _profile(data)
    if profile:
        embed.add_field(name='진영', value=profile[0])
        embed.add_field(name='캐릭터명', value=profile[1])
        if character:
            embed.add_field(name=CHARACTER_FIELD, value=character, inline=False)
    else:
        embed.add_field(name='신청 캐릭터', value='등업 정보 확인 필요', inline=False)
    embed.add_field(name='삭제 예정', value=f'<t:{ticket.expires}:F> (<t:{ticket.expires}:R>)', inline=False)
    # The title links back to its own channel. Machine data in its fragment
    # survives Discord serialization without appearing in the human-readable card.
    record = [_SCHEMA, guild_id, channel_id, ticket.owner, ticket.expires,
              ticket.claimant, ticket.claimed_name, ticket.extended]
    raw = json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    embed.url = _link(guild_id, channel_id) + urlsafe_b64encode(raw).decode('ascii')
    return embed


def read_state(message, bot_id: int, guild_id: int, category_id: int) -> Ticket | None:
    """Fail closed. Link metadata isn't secret: authenticate its Discord envelope."""
    if not all(_snowflake(i) for i in (bot_id, guild_id, category_id)):
        return None
    channel = getattr(message, 'channel', None)
    if (getattr(getattr(message, 'author', None), 'id', None) != bot_id
            or getattr(message, 'webhook_id', None) is not None
            or getattr(getattr(message, 'guild', None), 'id', None) != guild_id
            or getattr(channel, 'category_id', None) != category_id):
        return None
    embeds = getattr(message, 'embeds', ())
    if len(embeds) != 1:
        return None
    embed = embeds[0]
    if getattr(embed, 'type', None) != 'rich' or getattr(embed, 'title', None) != '길드 가입 신청서':
        return None
    url = getattr(embed, 'url', None)
    channel_id = getattr(channel, 'id', None)
    if not _snowflake(channel_id) or not isinstance(url, str) or len(url) > 2048:
        return None
    prefix = _link(guild_id, channel_id)
    if not url.startswith(prefix):
        return None
    try:
        row = json.loads(b64decode(url[len(prefix):], altchars=b'-_', validate=True).decode('utf-8'))
        if (type(row) is not list or len(row) != 8 or row[0] != _SCHEMA
                or not _snowflake(row[1]) or row[1] != guild_id
                or not _snowflake(row[2]) or row[2] != channel_id):
            return None
        ticket = Ticket(*row[3:])
    except (ValueError, RecursionError):
        return None
    if (getattr(channel, 'topic', None) != ticket_topic(ticket.owner)
            or not (embed.description or '').startswith(f'신청자: <@{ticket.owner}>\n')):
        return None
    return ticket

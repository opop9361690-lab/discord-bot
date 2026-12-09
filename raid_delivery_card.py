"""Private Discord transcript receipt. Never put transcript text or R2 links in a card."""
import re
from urllib.parse import urlsplit
import discord

NONE = discord.AllowedMentions.none()
FILENAME = re.compile(r'raid-[1-9][0-9]*\.(?:html|zip(?:\.[0-9]{3,})?)\Z')


def attachment_link(message):
    # All deliveries attach exactly one file, including multipart ZIP messages.
    attachments = getattr(message, 'attachments', ())
    if not isinstance(attachments, (list, tuple)) or len(attachments) != 1:
        return None
    item = attachments[0]
    if not FILENAME.fullmatch(item.filename):
        return None
    u = urlsplit(item.url)
    if (u.scheme != 'https' or u.netloc != 'cdn.discordapp.com' or
            not u.path.startswith(('/attachments/', '/ephemeral-attachments/')) or
            not u.path.endswith('/' + item.filename)):
        return None
    return item.filename, item.url


class FileLink(discord.ui.DynamicItem[discord.ui.Button], template=r'raid:file-link:v1:(?P<uid>[0-9]{1,20})'):
    def __init__(self, uid):
        self.uid = int(uid)
        super().__init__(discord.ui.Button(label='파일 링크 받기', style=discord.ButtonStyle.primary,
                                         custom_id=f'raid:file-link:v1:{self.uid}'))

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(int(match['uid']))

    async def callback(self, it):
        m = it.message
        # This button only re-opens the user's already delivered private copy.
        # It never looks up R2; never grant rights from public server messages.
        if (it.user.id != self.uid or not m or m.author.id != it.client.user.id or
                (it.guild_id is not None and not m.flags.ephemeral)):
            return await it.response.send_message('본인에게 전달된 기록에서만 이용할 수 있습니다.', ephemeral=True)
        link = attachment_link(m)
        if not link:
            return await it.response.send_message('첨부를 확인할 수 없습니다. 공대 개설 패널의 내 공대 로그 받기를 이용해 주세요.', ephemeral=True)
        view = discord.ui.View(timeout=180)
        view.add_item(discord.ui.Button(label=link[0], url=link[1]))
        await it.response.send_message('아래 파일명을 눌러 저장하세요.', view=view, ephemeral=True, allowed_mentions=NONE)


def summary(room, uid, count, filename, url=None):
    view = discord.ui.LayoutView(timeout=None)
    box = discord.ui.Container(accent_colour=0x36A36C)
    box.add_item(discord.ui.TextDisplay(f"### 공대 #{room['num']:03d} · 대화 기록"))
    members = sorted({room['owner'], *room.get('members', ())})
    owner = discord.utils.escape_mentions(discord.utils.escape_markdown(' '.join(str(room.get('owner_name') or room['owner']).split())[:64]))
    labels = ' · '.join(f'<@{int(i)}>' for i in members[:6])
    if len(members)>6:
        labels += f' 외 {len(members)-6}명'
    box.add_item(discord.ui.TextDisplay(f'**개설자**  {owner}\n**로그 수령 대상 {len(members)}명**  {labels}'))
    box.add_item(discord.ui.TextDisplay(f"**종료 시 남은 메시지**  {count}개\n**종료**  <t:{int(room['closed'])}:f>"))
    box.add_item(discord.ui.Separator())
    hint = '분할 ZIP은 모든 조각을 같은 폴더에 저장한 뒤 .001을 여세요.' if '.zip.' in filename else ('ZIP을 풀고 HTML을 브라우저로 여세요.' if filename.endswith('.zip') else 'HTML 파일을 저장한 뒤 브라우저에서 열어 보세요.')
    box.add_item(discord.ui.TextDisplay(f"{hint}\n-# 봇에서 다시 받기: <t:{int(room['closed'])+30*86400}:f>까지"))
    view.add_item(box)
    row = discord.ui.ActionRow(FileLink(uid))
    if url is not None:
        row.add_item(discord.ui.Button(label=filename, url=url))
    view.add_item(row)
    return view

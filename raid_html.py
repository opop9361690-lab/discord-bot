"""Self-contained, offline Korean transcript. No script, remote images or active user links."""
from datetime import timezone, timedelta
from html import escape

KST = timezone(timedelta(hours=9))

def stamp(dt):
    return dt.astimezone(KST).strftime('%Y-%m-%d %H:%M:%S')

def render(num, messages):
    items = [m for m in messages if not m.author.bot and not getattr(m, 'webhook_id', None)]
    by_id = {m.id: m for m in items}
    rows = []
    for m in items:
        ref = getattr(getattr(m, 'reference', None), 'message_id', None)
        parent = by_id.get(ref)
        reply = ('<blockquote>답장 · ' + escape(str(parent.author.display_name)) + ': ' + escape(parent.content[:120]) + '</blockquote>') if parent else ('<blockquote>답장 · 원본 없음</blockquote>' if ref else '')
        attachments = ''.join('<small>첨부 파일명: '+escape(a.filename)+'</small>' for a in m.attachments)
        rows.append('<article><header><b>'+escape(str(m.author.display_name))+'</b> <time>'+stamp(m.created_at)+'</time></header>'+reply+'<p>'+escape(m.content)+'</p>'+attachments+'</article>')
    title = '공대 #'+format(int(num),'03d')+' 대화 기록'
    return ('''<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>'''+title+'''</title><style>body{max-width:780px;margin:2em auto;padding:0 1em;font:16px/1.5 system-ui;color:#e8e9ed;background:#23252a;overflow-wrap:anywhere}article{border-top:1px solid #4b5058;padding:.7em 0}time,small,aside{color:#c1c7d0}time{font-size:.85em}p,blockquote{white-space:pre-wrap;margin:.3em 0}blockquote{border-left:3px solid #8894aa;padding-left:.55em;color:#b9c1ca}small{display:block}</style><main><h1>'''+title+'</h1><aside>한국 시간 · 종료 시 남은 대화 '+str(len(rows))+'개 · 첨부는 파일명만 표시합니다.</aside>'+''.join(rows)+'</main></html>').encode('utf-8')

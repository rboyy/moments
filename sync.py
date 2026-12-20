#!/usr/bin/env python3
"""同步 Telegram 公开频道 → 静态网页（无第三方依赖，仅标准库）。

用法:
  python3 sync.py          # 增量同步
  python3 sync.py --full   # 全量重建（也会清理已删除的帖子）
"""
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.request
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone

CHANNEL = "rboyy_moments"
SITE_TITLE = "瑞Boy的日常"
SITE_DESC = "想说的话、随手拍的图，都发在 Telegram，网页自动同步。"
SITE_URL = "https://rboyy.github.io/moments/"  # 结尾带 /
CHANNEL_URL = f"https://t.me/{CHANNEL}"
BJ = timezone(timedelta(hours=8))

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data", "posts.json")
MEDIA_DIR = os.path.join(HERE, "media")
SITE_DIR = os.path.join(HERE, "site")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"


def fetch(url, binary=False, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            return data if binary else data.decode("utf-8", "replace")
        except Exception as e:  # noqa
            last = e
            time.sleep(2 + i * 3)
    raise RuntimeError(f"fetch failed {url}: {last}")


class MsgTextParser(HTMLParser):
    """Telegram 消息 HTML → 精简 HTML（只留基本格式、链接、代码）。"""
    KEEP = {"b", "strong", "i", "em", "u", "s", "del", "code", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.a = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "br":
            self.out.append("\n")
        elif tag == "a":
            href = a.get("href", "")
            if href.startswith(("http://", "https://")):
                self.out.append('<a href="%s" rel="noopener" target="_blank">' % html.escape(href, quote=True))
                self.a.append(True)
            else:  # 频道内的 #标签 链接等 → 纯文本
                self.a.append(False)
        elif tag in self.KEEP:
            if tag == "blockquote":
                self.out.append("<blockquote>")
            else:
                self.out.append(f"<{tag}>")
        elif tag == "tg-spoiler":
            self.out.append("<tg-spoiler>")
        # 其余（div/span/tg-emoji/i.emoji 等）忽略标签，保留内容

    def handle_endtag(self, tag):
        if tag == "a":
            if self.a and self.a.pop():
                self.out.append("</a>")
        elif tag in self.KEEP:
            self.out.append(f"</{tag}>")
        elif tag == "tg-spoiler":
            self.out.append("</tg-spoiler>")

    def handle_data(self, data):
        self.out.append(html.escape(data))


def parse_text(fragment):
    p = MsgTextParser()
    p.feed(fragment)
    return "".join(p.out).strip()


def extract_div(block, cls):
    """按 class 找 div 并做标签配对，返回其内部 HTML。"""
    m = re.search(r'<div[^>]*class="[^"]*' + re.escape(cls) + r'[^"]*"[^>]*>', block)
    if not m:
        return None
    start = m.end()
    depth = 1
    for t in re.finditer(r"<div\b|</div>", block[start:]):
        depth += 1 if t.group(0) == "<div" else -1
        if depth == 0:
            return block[start:start + t.start()]
    return block[start:]


def parse_page(page_html):
    """解析 t.me/s 页面，返回 [(id, raw_block)]。"""
    markers = [m for m in re.finditer(r'<div class="tgme_widget_message\b[^"]*"[^>]*data-post="%s/(\d+)"' % CHANNEL, page_html)]
    out = []
    for i, m in enumerate(markers):
        end = markers[i + 1].start() if i + 1 < len(markers) else len(page_html)
        block = page_html[m.start():end]
        if "service_message" in m.group(0):
            continue
        out.append((int(m.group(1)), block))
    return out


MEDIA_HINTS = ("tgme_widget_message_video_player", "tgme_widget_message_video_wrap",
               "tgme_widget_message_video_thumb", "tgme_widget_message_document",
               "tgme_widget_message_voice", "tgme_widget_message_roundvideo",
               "tgme_widget_message_sticker", "tgme_widget_message_poll",
               "tgme_widget_message_location", "tgme_widget_message_contact",
               "tgme_widget_message_audio")


def parse_block(mid, block):
    msg = {"id": mid, "date": None, "text_html": "", "text": "", "photos": [], "media_link": False}
    m = re.search(r'<time datetime="([^"]+)"', block)
    if m:
        msg["date"] = datetime.fromisoformat(m.group(1)).astimezone(timezone.utc).isoformat()
    inner = extract_div(block, "tgme_widget_message_text")
    if inner:
        msg["text_html"] = parse_text(inner)
        plain = re.sub(r"<[^>]+>", "", msg["text_html"])
        msg["text"] = html.unescape(plain)
    if msg["text_html"] == "" and any(h in block for h in MEDIA_HINTS):
        msg["media_link"] = True
    photos = []
    for tag in re.finditer(r'<a[^>]*class="[^"]*tgme_widget_message_photo_wrap[^"]*"[^>]*>', block):
        u = re.search(r"url\('([^']+)'\)", tag.group(0))
        if u:
            url = u.group(1)
            if url.startswith("//"):
                url = "https:" + url
            photos.append(url)
    msg["photos"] = photos
    return msg


def download_photo(url, path):
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(fetch(url, binary=True))
    os.replace(tmp, path)


def load_posts():
    if not os.path.exists(DATA):
        return {}
    with open(DATA, encoding="utf-8") as f:
        return {p["id"]: p for p in json.load(f)}


def sync(full=False):
    os.makedirs(MEDIA_DIR, exist_ok=True)
    existing = {} if full else load_posts()
    # full 模式也要保留已下载的媒体文件（旧帖的图片链接会过期）
    known_media_posts = load_posts()
    posts = dict(existing)

    page_url = f"https://t.me/s/{CHANNEL}"
    before = None
    seen_ids = set()
    pages = 0
    while pages < 200:
        pages += 1
        url = page_url if before is None else f"{page_url}?before={before}"
        page = fetch(url)
        items = parse_page(page)
        if not items:
            break
        new_on_page = [i for i, _ in items if i not in seen_ids]
        if not new_on_page:
            break
        for mid, block in items:
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            m = parse_block(mid, block)
            old = posts.get(mid) or (known_media_posts.get(mid))
            photos = m["photos"]
            local = []
            for idx, pu in enumerate(photos):
                rel = f"media/{mid}_{idx}.jpg"
                dest = os.path.join(HERE, rel)
                if os.path.exists(dest):
                    local.append(rel)
                else:
                    try:
                        download_photo(pu, dest)
                        local.append(rel)
                    except Exception as e:  # noqa
                        print(f"  ! media {mid}_{idx} failed: {e}", file=sys.stderr)
            m["photos"] = local
            m.pop("photos_raw", None)
            if m["text_html"] or local or m["media_link"]:
                posts[mid] = m
        oldest = min(i for i, _ in items)
        if not full:
            # 增量：本页已碰到已有帖子就停
            if any(i in existing for i, _ in items) or len(items) < 15:
                break
        before = oldest
        if len(items) < 15:  # 到头了
            break

    # full：清理已删除的帖子
    if full:
        final = {mid: posts[mid] for mid in seen_ids if mid in posts}
    else:
        final = posts

    ordered = [final[k] for k in sorted(final)]
    # 媒体文件清理（full 时）
    if full:
        used = set()
        for p in ordered:
            for rel in p["photos"]:
                used.add(os.path.basename(rel))
        for fn in os.listdir(MEDIA_DIR):
            if fn.endswith(".jpg") and fn not in used:
                try:
                    os.remove(os.path.join(MEDIA_DIR, fn))
                except OSError:
                    pass

    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(ordered, f, ensure_ascii=False, indent=1)
    render(ordered)
    print(f"posts: {len(ordered)} (pages fetched: {pages})")


# ---------------------------------------------------------------- render

CSS = """
:root{--bg:#f6f6f7;--card:#fff;--fg:#1a1a1a;--muted:#8a8a8e;--line:#e6e6e8;--accent:#3b82f6}
@media(prefers-color-scheme:dark){:root{--bg:#0f0f10;--card:#1c1c1e;--fg:#e8e8ea;--muted:#8e8e93;--line:#2c2c2e;--accent:#60a5fa}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.7 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
.wrap{max-width:600px;margin:0 auto;padding:0 14px}
header{padding:44px 0 22px;text-align:center}
header h1{margin:0;font-size:24px;letter-spacing:.5px}
header p{margin:8px 0 0;color:var(--muted);font-size:13px}
header a{color:var(--muted)}
.post{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px 18px 14px;margin-bottom:14px}
.post .text{white-space:pre-wrap;word-break:break-word}
.post .text a{color:var(--accent);text-decoration:none}
.post .text blockquote{margin:8px 0;padding:2px 12px;border-left:3px solid var(--line);color:var(--muted)}
.post .text pre,.post .text code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:14px;background:var(--bg);border-radius:6px}
.post .text pre{padding:10px 12px;overflow:auto}
.post .text code{padding:1px 5px}
.post .text tg-spoiler{background:var(--fg);color:transparent;border-radius:4px;cursor:pointer}
.post .text tg-spoiler:hover{color:var(--fg);background:transparent}
.photos{margin-top:10px;display:grid;gap:4px}
.photos.n1{grid-template-columns:1fr}
.photos.n2{grid-template-columns:1fr 1fr}
.photos.n3{grid-template-columns:repeat(3,1fr)}
.photos img{display:block;width:100%;height:100%;object-fit:cover;border-radius:10px;cursor:zoom-in;background:var(--bg)}
.photos.n3 img{aspect-ratio:1/1}
.photos.n2 img{aspect-ratio:1/1}
.post .meta{display:flex;justify-content:space-between;align-items:center;margin-top:12px;color:var(--muted);font-size:12px}
.post .meta a{color:inherit;text-decoration:none}
.media-link{display:inline-block;margin-top:10px;padding:8px 12px;border:1px solid var(--line);border-radius:10px;color:var(--accent);text-decoration:none;font-size:14px}
.empty{text-align:center;color:var(--muted);padding:60px 0}
footer{text-align:center;color:var(--muted);font-size:12px;padding:24px 0 48px}
footer a{color:inherit}
#lb{position:fixed;inset:0;background:rgba(0,0,0,.92);display:none;align-items:center;justify-content:center;padding:16px;z-index:9;cursor:zoom-out}
#lb img{max-width:100%;max-height:100%;border-radius:4px}
body.lb-open{overflow:hidden}
"""

JS = """
document.addEventListener('click',function(e){
  var t=e.target;
  if(t.matches('.photos img')){var lb=document.getElementById('lb');lb.querySelector('img').src=t.src;lb.style.display='flex';document.body.classList.add('lb-open');}
  else if(t.closest('#lb')){document.getElementById('lb').style.display='none';document.body.classList.remove('lb-open');}
});
document.addEventListener('keydown',function(e){if(e.key==='Escape'){var lb=document.getElementById('lb');if(lb.style.display==='flex'){lb.style.display='none';document.body.classList.remove('lb-open');}}});
"""


def fmt_bj(iso):
    dt = datetime.fromisoformat(iso).astimezone(BJ)
    return dt


def render(posts):
    os.makedirs(SITE_DIR, exist_ok=True)
    # 把用到的图片复制进 site/media（部署产物是 site 目录）
    site_media = os.path.join(SITE_DIR, "media")
    shutil.rmtree(site_media, ignore_errors=True)
    os.makedirs(site_media, exist_ok=True)
    for p in posts:
        for rel in p["photos"]:
            src = os.path.join(HERE, rel)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(site_media, os.path.basename(rel)))
    items = []
    for p in reversed(posts):  # 最新在前
        dt = fmt_bj(p["date"])
        parts = [f'<div class="post" id="p{p["id"]}">']
        if p["text_html"]:
            parts.append(f'<div class="text">{p["text_html"]}</div>')
        ph = p["photos"]
        if ph:
            n = 1 if len(ph) == 1 else (2 if len(ph) == 2 else 3)
            parts.append(f'<div class="photos n{n}">')
            for rel in ph:
                parts.append(f'<img src="{html.escape(rel)}" loading="lazy" alt="">')
            parts.append("</div>")
        if p["media_link"]:
            parts.append(f'<a class="media-link" href="{CHANNEL_URL}/{p["id"]}" target="_blank" rel="noopener">▶ 视频 / 附件 · 去 Telegram 看</a>')
        parts.append(
            f'<div class="meta"><span>{dt.year}-{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}</span>'
            f'<a href="#p{p["id"]}" title="链接">#{p["id"]}</a></div></div>')
        items.append("".join(parts))

    body = "\n".join(items) if items else '<div class="empty">还没有动态</div>'
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(SITE_TITLE)}</title>
<meta name="description" content="{html.escape(SITE_DESC)}">
<meta name="referrer" content="no-referrer">
<link rel="alternate" type="application/atom+xml" title="{html.escape(SITE_TITLE)}" href="feed.xml">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>📍</text></svg>">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<header>
<h1>{html.escape(SITE_TITLE)}</h1>
<p>{html.escape(SITE_DESC)}<br>发在 <a href="{CHANNEL_URL}" target="_blank" rel="noopener">Telegram 频道</a>，这里自动同步</p>
</header>
<main>
{body}
</main>
<footer>同步自 <a href="{CHANNEL_URL}" target="_blank" rel="noopener">@{CHANNEL}</a> · <a href="feed.xml">RSS</a></footer>
</div>
<div id="lb"><img src="" alt=""></div>
<script>{JS}</script>
</body>
</html>
"""
    with open(os.path.join(SITE_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)

    # Atom feed
    updated = fmt_bj(posts[-1]["date"]).isoformat() if posts else datetime.now(timezone.utc).astimezone(BJ).isoformat()
    entries = []
    for p in reversed(posts):
        dt = fmt_bj(p["date"])
        title = (p["text"].strip().split("\n")[0] if p["text"].strip() else "图片").strip()[:40] or "动态"
        content = p["text_html"]
        for rel in p["photos"]:
            content += f'<p><img src="{SITE_URL}{rel}" alt=""></p>'

        link = f"{SITE_URL}#p{p['id']}"
        entries.append(
            f'<entry><title>{html.escape(title)}</title><link href="{link}"/><id>{link}</id>'
            f'<updated>{dt.isoformat()}</updated><content type="html">{html.escape(content)}</content></entry>')
    feed = ('<?xml version="1.0" encoding="utf-8"?>\n'
            f'<feed xmlns="http://www.w3.org/2005/Atom"><title>{html.escape(SITE_TITLE)}</title>'
            f'<subtitle>{html.escape(SITE_DESC)}</subtitle><link href="{SITE_URL}"/>'
            f'<link rel="self" href="{SITE_URL}feed.xml"/><id>{SITE_URL}</id>'
            f'<updated>{updated}</updated>{"".join(entries)}</feed>')
    with open(os.path.join(SITE_DIR, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(feed)


if __name__ == "__main__":
    sync(full="--full" in sys.argv)

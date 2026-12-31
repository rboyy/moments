#!/usr/bin/env python3
"""同步 Telegram 公开频道 → 静态网页（无第三方依赖，仅标准库）。

用法:
  python3 sync.py          # 同步（新增、更新、删除 TG 上已删的帖子，都会同步）
  python3 sync.py --full   # 忽略本地数据重新抓取全部帖子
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
BLOG_URL = "https://rboyy.github.io/"
BLOG_LABEL = "RBoy Blog"
BLOG_HOVER = "去看看瑞Boy的Blog"
# Giscus 评论（复用博客的 GitHub Discussions 仓库，配置抄自博客）
GISCUS = {
    "repo": "rboyy/giscus-",
    "repo-id": "R_kgDOSr_Htg",
    "category": "Announcements",
    "category-id": "DIC_kwDOSr_Hts4C-Ihb",
    "mapping": "specific",
    "strict": "0",
    "reactions-enabled": "1",
    "emit-metadata": "0",
    "input-position": "top",
    "theme": "preferred_color_scheme",
    "lang": "zh-CN",
    "loading": "lazy",
}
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


def next_cursor(page_html):
    """页面上的「更早消息」游标（t.me/s 用 before 翻页）；没有就是翻到头了。"""
    for tag in re.findall(r"<a\b[^>]*>", page_html):
        if "tme_messages_more" in tag:
            m = re.search(r'data-before="(\d+)"', tag) or re.search(r"before=(\d+)", tag)
            if m:
                return int(m.group(1))
    for tag in re.findall(r"<link\b[^>]*>", page_html):
        if 'rel="prev"' in tag:
            m = re.search(r"before=(\d+)", tag)
            if m:
                return int(m.group(1))
    return None


MEDIA_HINTS = ("tgme_widget_message_video_player", "tgme_widget_message_video_wrap",
               "tgme_widget_message_video_thumb", "tgme_widget_message_document",
               "tgme_widget_message_voice", "tgme_widget_message_roundvideo",
               "tgme_widget_message_sticker", "tgme_widget_message_poll",
               "tgme_widget_message_location", "tgme_widget_message_contact",
               "tgme_widget_message_audio")


def parse_block(mid, block):
    msg = {"id": mid, "date": None, "text_html": "", "text": "", "photos": [], "media_link": False,
           "forwarded": "tgme_widget_message_forwarded_from" in block}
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


def merge_captions(posts):
    """TG 里「转发/发图 + 附加留言」会生成同秒相邻的两条消息：图（相册）/转发一条、纯文字留言一条。
    在网页朋友圈里把它们合成同一条（图片帖带上后面的留言），不拆成两条动态。"""
    out = []
    skip = set()
    for i, p in enumerate(posts):
        if p["id"] in skip:
            continue
        nxt = posts[i + 1] if i + 1 < len(posts) else None
        if (nxt and p["date"] and nxt["date"]
                and abs((datetime.fromisoformat(p["date"]) - datetime.fromisoformat(nxt["date"])).total_seconds()) <= 2
                and nxt["text_html"] and not nxt["photos"] and not nxt["media_link"]):
            if p["photos"] and not p["text_html"]:
                p = dict(p, text_html=nxt["text_html"], text=nxt["text"], caption_id=nxt["id"])
                skip.add(nxt["id"])
            elif p["forwarded"] and not p["photos"]:
                p = dict(p, text_html=p["text_html"] + '<div class="cmt">' + nxt["text_html"] + "</div>",
                         text=p["text"] + "\n" + nxt["text"], caption_id=nxt["id"])
                skip.add(nxt["id"])
        out.append(p)
    return out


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
    cursors = set()
    complete = False  # 是否翻到了频道最早一条（翻完整才能判断哪些帖被删了）
    while pages < 200:
        pages += 1
        url = page_url if before is None else f"{page_url}?before={before}"
        page = fetch(url)
        items = parse_page(page)
        nxt = next_cursor(page)
        if not items:
            # 首页为空可能是抓取异常，不当作频道清空
            if pages > 1:
                complete = True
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
        # 翻页以页面自己给的「更早消息」游标为准（删过帖的频道一页可能不足 15 条）
        if nxt is None or nxt in cursors:
            complete = True
            break
        cursors.add(nxt)
        before = nxt

    # 翻完整（或 --full）：以本次抓到的 id 为准，TG 里删掉的帖子同步删掉
    if complete or full:
        final = {mid: posts[mid] for mid in seen_ids if mid in posts}
    else:
        final = posts

    ordered = [final[k] for k in sorted(final)]
    ordered = merge_captions(ordered)
    # 媒体文件清理（只清没人引用的，删帖后随之清掉）
    if complete or full:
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
:root{--bg:oklch(99.4% .0013 106.4);--fg:oklch(24.3% .0076 95.4);--muted:oklch(96.1% .0029 84.6);--mfg:oklch(55.3% .0106 106.7);--border:oklch(93.3% .0027 106.5);--lu:#858585;--radius:.625rem}
@media(prefers-color-scheme:dark){:root{--bg:oklch(17.7% .002 106.6);--fg:oklch(94.9% .0027 106.5);--muted:oklch(28.4% .0036 106.6);--mfg:oklch(70.8% .0085 100);--border:oklch(100% 0 0/.1);--lu:#7d7d7d}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
.col{max-width:42rem;margin:0 auto;min-height:100svh;display:flex;flex-direction:column}
header{padding:16px;border-bottom:1px solid var(--border);display:flex;align-items:baseline;justify-content:space-between;gap:12px}
header h1{margin:0;font-size:20px;line-height:1.4;font-weight:700}
header h1 a,header h1 a:hover{font:inherit;color:inherit;text-decoration:none}
header a{font-size:13px;color:var(--mfg);text-decoration:none;white-space:nowrap}
header a .t2{display:none}
header a:hover .t1{display:none}
header a:hover .t2{display:inline}
header a:hover{color:var(--fg);text-decoration:underline}
main{flex:1}
.post{padding:16px;border-bottom:1px solid var(--border);transition:background .15s}
.post:hover{background:var(--muted)}
.time{display:inline-block;font-size:12px;opacity:.5;color:inherit;text-decoration:none}
.time:hover{text-decoration:underline}
.cnt{margin-top:2px;font-size:15px;line-height:1.75;white-space:pre-wrap;word-break:break-word}
.cnt a{color:inherit;text-decoration:underline;text-decoration-color:var(--lu);text-underline-offset:2px}
.cnt a:hover{text-decoration-color:var(--fg)}
.cnt blockquote{margin:8px 0;padding:2px 12px;border-left:3px solid var(--border);color:var(--mfg)}
.cnt .cmt{margin-top:10px;padding-top:8px;border-top:1px solid var(--border)}
.cnt pre,.cnt code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;background:var(--muted);border-radius:6px}
.cnt pre{padding:10px 12px;overflow:auto;white-space:pre}
.cnt code{padding:1px 5px}
.cnt tg-spoiler{background:var(--fg);color:transparent;border-radius:4px;cursor:pointer}
.cnt tg-spoiler:hover{color:var(--fg);background:transparent}
.imgs{margin:12px 0 4px;display:flex;gap:8px;overflow-x:auto;border-radius:var(--radius);scrollbar-width:none}
.imgs::-webkit-scrollbar{display:none}
.imgs img{flex:0 0 auto;align-self:flex-start;display:block;width:auto;height:auto;max-width:min(100%,28rem);max-height:min(70vh,28rem);border:1px solid var(--border);border-radius:var(--radius);cursor:zoom-in;transition:transform .3s,opacity .3s}
.imgs img:hover{transform:scale(1.05);opacity:.95}
.media-link{display:inline-block;margin-top:10px;font-size:13px;color:inherit;text-decoration:underline;text-decoration-color:var(--lu);text-underline-offset:2px}
.cmt-btn{display:inline-block;margin-top:10px;border:1px solid var(--border);border-radius:var(--radius);padding:4px 10px;font:500 12px/1.5 inherit;font-family:inherit;color:var(--fg);background:var(--bg);cursor:pointer}
.cmts{display:none;margin-top:10px}
.cmts.open{display:block}
.cmts .giscus{min-height:60px}
.empty{text-align:center;color:var(--mfg);padding:60px 0}
.back{padding:12px 16px 0;font-size:13px}
.back a{color:var(--mfg);text-decoration:none}
.back a:hover{text-decoration:underline}
footer{padding:16px;border-top:1px solid var(--border);text-align:center;color:var(--mfg);font-size:13px}
footer a{color:inherit;text-decoration:none}
footer a:hover{text-decoration:underline}
#lb{position:fixed;inset:0;background:rgba(0,0,0,.92);display:none;align-items:center;justify-content:center;padding:16px;z-index:9;cursor:zoom-out}
#lb img{max-width:100%;max-height:100%;border-radius:4px}
body.lb-open{overflow:hidden}
"""

JS = """
(function(){
  var lb=document.getElementById('lb');
  function closeLb(){lb.style.display='none';document.body.classList.remove('lb-open');}
  document.addEventListener('click',function(e){
    var t=e.target;
    if(t.matches('.imgs img')){lb.querySelector('img').src=t.src;lb.style.display='flex';document.body.classList.add('lb-open');}
    else if(t.closest('#lb')){closeLb();}
  });
  document.addEventListener('keydown',function(e){if(e.key==='Escape')closeLb();});

  function rel(iso){
    var t=new Date(iso).getTime();if(isNaN(t))return null;
    var s=(Date.now()-t)/1000;
    if(s<60)return '刚刚';
    if(s<3600)return Math.floor(s/60)+' 分钟前';
    if(s<86400)return '大约 '+Math.floor(s/3600)+' 小时前';
    var d=Math.floor(s/86400);
    if(d<2)return '昨天';
    if(d<30)return d+' 天前';
    return null;
  }
  document.querySelectorAll('time[datetime][data-rel]').forEach(function(el){
    var r=rel(el.getAttribute('datetime'));if(r)el.textContent=r;
  });

  var G=__GISCUS__;
  function loadGiscus(box,id){
    if(box.dataset.loaded)return;box.dataset.loaded='1';
    var s=document.createElement('script');
    s.src='https://giscus.app/client.js';
    s.async=true;s.crossOrigin='anonymous';
    for(var k in G)s.setAttribute('data-'+k,G[k]);
    s.setAttribute('data-term','moments/p'+id);
    box.appendChild(s);
  }
  var openBox=null,openBtn=null;
  document.addEventListener('click',function(e){
    var btn=e.target.closest('.cmt-btn');if(!btn)return;
    var box=document.getElementById('c'+btn.dataset.post);if(!box)return;
    if(openBox){openBox.classList.remove('open');if(openBtn)openBtn.textContent='评论';}
    if(box===openBox){openBox=null;openBtn=null;return;}
    box.classList.add('open');btn.textContent='收起';
    openBox=box;openBtn=btn;
    loadGiscus(box,btn.dataset.post);
  });
})();
"""


def fmt_bj(iso):
    dt = datetime.fromisoformat(iso).astimezone(BJ)
    return dt


def post_url(p):
    return f"{SITE_URL}p/{p['id']}/"


def post_title(p):
    """帖子标题：正文第一行（跳过纯链接行），没有文字就用「图片」。"""
    for line in p["text"].splitlines():
        s = line.strip()
        if s and not re.fullmatch(r"https?://\S+", s):
            return s[:40] + ("…" if len(s) > 40 else "")
    return "图片"


def post_desc(p):
    """meta description：正文压成一行，最多 120 字。"""
    s = re.sub(r"\s+", " ", p["text"]).strip()
    if not s:
        s = f"{post_title(p)}，{SITE_TITLE}的图片动态。"
    return s[:120] + ("…" if len(s) > 120 else "")


def render(posts):
    os.makedirs(SITE_DIR, exist_ok=True)
    # 把用到的图片复制进 site/media（部署产物是 site 目录）
    site_media = os.path.join(SITE_DIR, "media")
    shutil.rmtree(site_media, ignore_errors=True)
    os.makedirs(site_media, exist_ok=True)
    # 每次重写详情页，已删帖子的旧页面随之清掉
    site_posts = os.path.join(SITE_DIR, "p")
    shutil.rmtree(site_posts, ignore_errors=True)
    for p in posts:
        for rel in p["photos"]:
            src = os.path.join(HERE, rel)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(site_media, os.path.basename(rel)))

    giscus_js = JS.replace("__GISCUS__", json.dumps(GISCUS, ensure_ascii=False))

    def article_html(p, prefix, link_time):
        """一条动态的 HTML。prefix 是相对站点根的路径前缀（列表页 ''，详情页 '../../'）。"""
        dt = fmt_bj(p["date"])
        abs_time = f"{dt.year}-{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}"
        title = post_title(p)
        parts = [f'<article class="post" id="p{p["id"]}">']
        if link_time:
            parts.append(f'<a class="time" href="{prefix}p/{p["id"]}/"><time datetime="{p["date"]}" data-rel="1" title="{abs_time}">{abs_time}</time></a>')
        else:
            parts.append(f'<span class="time"><time datetime="{p["date"]}" title="{abs_time}">{abs_time}</time></span>')
        if p["text_html"]:
            parts.append(f'<div class="cnt">{p["text_html"]}</div>')
        ph = p["photos"]
        if ph:
            alt_text = html.escape(title if len(ph) == 1 else f"{title} 配图", quote=True)
            parts.append('<div class="imgs">')
            for rel in ph:
                parts.append(f'<img src="{prefix}{html.escape(rel)}" loading="lazy" alt="{alt_text}">')
            parts.append("</div>")
        if p["media_link"]:
            parts.append(f'<a class="media-link" href="{CHANNEL_URL}/{p["id"]}" target="_blank" rel="noopener">▶ 视频 / 附件 · 去 Telegram 看</a>')
        parts.append(f'<button class="cmt-btn" type="button" data-post="{p["id"]}">评论</button>')
        parts.append(f'<div class="cmts" id="c{p["id"]}"></div>')
        parts.append('</article>')
        return "".join(parts)

    items = [article_html(p, "", True) for p in reversed(posts)]  # 最新在前

    body = "\n".join(items) if items else '<div class="empty">还没有动态</div>'
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(SITE_TITLE)}</title>
<meta name="description" content="{html.escape(SITE_DESC)}">
<meta name="referrer" content="no-referrer">
<link rel="canonical" href="{SITE_URL}">
<link rel="alternate" type="application/atom+xml" title="{html.escape(SITE_TITLE)}" href="feed.xml">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>📍</text></svg>">
<style>{CSS}</style>
</head>
<body>
<div class="col">
<header>
<h1><a href="./">{html.escape(SITE_TITLE)}</a></h1>
<a href="{BLOG_URL}" target="_blank" rel="noopener"><span class="t1">{BLOG_LABEL}</span><span class="t2">{BLOG_HOVER}</span></a>
</header>
<main>
{body}
</main>
<footer>同步自 <a href="{CHANNEL_URL}" target="_blank" rel="noopener">@{CHANNEL}</a> · <a href="feed.xml">RSS</a></footer>
</div>
<div id="lb"><img src="" alt=""></div>
<script>{giscus_js}</script>
</body>
</html>
"""
    with open(os.path.join(SITE_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)

    # 每条动态一个独立页面，方便 Google 单独收录：/moments/p/<id>/
    for p in posts:
        title = post_title(p)
        desc = post_desc(p)
        url = post_url(p)
        dt = fmt_bj(p["date"])
        img_abs = [SITE_URL + rel for rel in p["photos"]]
        ld = {
            "@context": "https://schema.org",
            "@type": "BlogPosting",
            "url": url,
            "mainEntityOfPage": {"@type": "WebPage", "@id": url},
            "headline": f"{title} · {SITE_TITLE}"[:110],
            "description": desc,
            "datePublished": dt.isoformat(),
            "dateModified": dt.isoformat(),
            "inLanguage": "zh-CN",
            "author": {"@type": "Person", "name": "RBoy", "url": BLOG_URL},
            "publisher": {"@type": "Person", "name": "RBoy", "url": BLOG_URL},
        }
        if img_abs:
            ld["image"] = img_abs
        ld_json = json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
        og_image = f'\n<meta property="og:image" content="{html.escape(img_abs[0], quote=True)}">' if img_abs else ""
        detail = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · {html.escape(SITE_TITLE)}</title>
<meta name="description" content="{html.escape(desc, quote=True)}">
<meta name="referrer" content="no-referrer">
<link rel="canonical" href="{html.escape(url, quote=True)}">
<link rel="alternate" type="application/atom+xml" title="{html.escape(SITE_TITLE)}" href="../../feed.xml">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>📍</text></svg>">
<meta property="og:type" content="article">
<meta property="og:site_name" content="{html.escape(SITE_TITLE)}">
<meta property="og:title" content="{html.escape(title, quote=True)}">
<meta property="og:description" content="{html.escape(desc, quote=True)}">
<meta property="og:url" content="{html.escape(url, quote=True)}">{og_image}
<meta property="article:published_time" content="{html.escape(p["date"], quote=True)}">
<script type="application/ld+json">{ld_json}</script>
<style>{CSS}</style>
</head>
<body>
<div class="col">
<header>
<h1><a href="../../">{html.escape(SITE_TITLE)}</a></h1>
<a href="{BLOG_URL}" target="_blank" rel="noopener"><span class="t1">{BLOG_LABEL}</span><span class="t2">{BLOG_HOVER}</span></a>
</header>
<main>
<p class="back"><a href="../../">← 返回全部动态</a></p>
{article_html(p, "../../", False)}
<p class="back"><a href="../../">← 返回全部动态</a></p>
</main>
<footer>同步自 <a href="{CHANNEL_URL}" target="_blank" rel="noopener">@{CHANNEL}</a> · <a href="../../feed.xml">RSS</a></footer>
</div>
<div id="lb"><img src="" alt=""></div>
<script>{giscus_js}</script>
</body>
</html>
"""
        d = os.path.join(site_posts, str(p["id"]))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "index.html"), "w", encoding="utf-8") as f:
            f.write(detail)

    # sitemap.xml（部署为 /moments/sitemap.xml）：列表页 + 每条动态详情页
    sm = ['<?xml version="1.0" encoding="UTF-8"?>',
          '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    if posts:
        sm.append(f'<url><loc>{html.escape(SITE_URL)}</loc><lastmod>{fmt_bj(posts[-1]["date"]).isoformat()}</lastmod></url>')
        for p in reversed(posts):
            sm.append(f'<url><loc>{html.escape(post_url(p))}</loc><lastmod>{fmt_bj(p["date"]).isoformat()}</lastmod></url>')
    else:
        sm.append(f'<url><loc>{html.escape(SITE_URL)}</loc></url>')
    sm.append('</urlset>')
    with open(os.path.join(SITE_DIR, "sitemap.xml"), "w", encoding="utf-8") as f:
        f.write("\n".join(sm) + "\n")

    # Atom feed
    updated = fmt_bj(posts[-1]["date"]).isoformat() if posts else datetime.now(timezone.utc).astimezone(BJ).isoformat()
    entries = []
    for p in reversed(posts):
        dt = fmt_bj(p["date"])
        title = post_title(p)
        content = p["text_html"]
        for rel in p["photos"]:
            content += f'<p><img src="{html.escape(SITE_URL + rel)}" alt=""></p>'

        link = html.escape(post_url(p), quote=True)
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

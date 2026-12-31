#!/usr/bin/env python3
"""同步 Telegram 公开频道到静态网页。

仅使用 Python 标准库。抓取、媒体缓存、状态持久化和站点发布都可以在本地
测试，真实同步仍通过 ``python3 sync.py`` 或 ``python3 sync.py --full``。
"""
import argparse
import hashlib
import html
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from xml.etree import ElementTree

CHANNEL = "rboyy_moments"
SITE_TITLE = "瑞Boy的日常"
SITE_DESC = "想说的话、随手拍的图，都发在 Telegram，网页自动同步。"
SITE_URL = "https://rboyy.github.io/moments/"
CHANNEL_URL = f"https://t.me/{CHANNEL}"
BLOG_URL = "https://rboyy.github.io/"
BLOG_LABEL = "RBoy Blog"
BLOG_HOVER = "去看看瑞Boy的Blog"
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
STATE = os.path.join(HERE, "data", "sync-state.json")
MEDIA_FAILURES = os.path.join(HERE, "data", "media-failures.json")
MEDIA_DIR = os.path.join(HERE, "media")
SITE_DIR = os.path.join(HERE, "site")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT = 30
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 0.2
# 小批量图片的线程调度开销高于串行校验，只有冷缓存的大批量校验才并行。
PARALLEL_HASH_BYTES = 4 * 1024 * 1024

MEDIA_HINTS = (
    "tgme_widget_message_video_player", "tgme_widget_message_video_wrap",
    "tgme_widget_message_video_thumb", "tgme_widget_message_document",
    "tgme_widget_message_voice", "tgme_widget_message_roundvideo",
    "tgme_widget_message_sticker", "tgme_widget_message_poll",
    "tgme_widget_message_location", "tgme_widget_message_contact",
    "tgme_widget_message_audio",
)


class SyncError(RuntimeError):
    """同步失败，调用方应保留上一版站点。"""


class ParseError(SyncError):
    """Telegram HTML 结构不符合预期。"""


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def fetch(url, binary=False, tries=DEFAULT_RETRIES, timeout=DEFAULT_TIMEOUT, backoff=DEFAULT_BACKOFF):
    """带超时和退避的 HTTP GET。测试可替换此函数或使用本地假服务器。"""
    last = None
    tries = max(1, int(tries))
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            )
            with urllib.request.urlopen(req, timeout=float(timeout)) as response:
                data = response.read()
            return data if binary else data.decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - retry every transport failure
            last = exc
            if hasattr(exc, "close"):
                exc.close()
            if attempt + 1 < tries:
                time.sleep(max(0.0, float(backoff)) * (2 ** attempt))
    raise SyncError(f"fetch failed {url}: {last}")


class MsgTextParser(HTMLParser):
    """Telegram 消息 HTML 到精简 HTML，只保留安全白名单。"""

    KEEP = {"b", "strong", "i", "em", "u", "s", "del", "code", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.a = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "br":
            self.out.append("\n")
        elif tag == "a":
            href = attrs.get("href", "")
            if href.startswith(("http://", "https://")):
                self.out.append(
                    '<a href="%s" rel="noopener" target="_blank">'
                    % html.escape(href, quote=True)
                )
                self.a.append(True)
            else:
                self.a.append(False)
        elif tag in self.KEEP:
            self.out.append("<blockquote>" if tag == "blockquote" else f"<{tag}>")
        elif tag == "tg-spoiler":
            self.out.append("<tg-spoiler>")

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
    if "<" not in fragment and "&" not in fragment:
        return html.escape(fragment).strip()
    parser = MsgTextParser()
    parser.feed(fragment)
    parser.close()
    return "".join(parser.out).strip()


def extract_div(block, cls):
    """按 class 找 div 并做标签配对，返回内部 HTML。"""
    match = re.search(
        r"<div\b[^>]*\bclass\s*=\s*[\"'][^\"']*\b%s\b[^\"']*[\"'][^>]*>"
        % re.escape(cls),
        block,
        re.I,
    )
    if not match:
        return None
    start = match.end()
    depth = 1
    for token in re.finditer(r"<div\b|</div\s*>", block[start:], re.I):
        depth += 1 if token.group(0).lower().startswith("<div") else -1
        if depth == 0:
            return block[start : start + token.start()]
    raise ParseError(f"未闭合的 {cls} 容器")


def parse_page(page_html):
    """解析 t.me/s 页面，返回 ``[(id, raw_block)]``。"""
    if not isinstance(page_html, str) or not page_html.strip():
        raise ParseError("Telegram 页面为空")
    # Telegram 目前使用双引号，兼容单引号和属性顺序变化。
    marker_re = re.compile(
        r"<div\b(?=[^>]*\bclass\s*=\s*[\"'][^\"']*\btgme_widget_message\b[^\"']*[\"'])"
        r"(?=[^>]*\bdata-post\s*=\s*[\"']" + re.escape(CHANNEL) + r"/(\d+)[\"'])[^>]*>",
        re.I,
    )
    markers = list(marker_re.finditer(page_html))
    if not markers:
        lower = page_html.lower()
        if "tgme_channel_history" in lower:
            return []
        raise ParseError("Telegram 页面结构异常，找不到消息容器")
    out = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(page_html)
        block = page_html[marker.start() : end]
        attrs = marker.group(0)
        if re.search(r"\bservice_message\b", attrs):
            continue
        out.append((int(marker.group(1)), block))
    if not out and markers:
        raise ParseError("Telegram 页面只包含无法解析的服务消息")
    return out


def next_cursor(page_html):
    """读取 t.me/s 的 before 游标。"""
    anchors = re.findall(r"<a\b[^>]*>", page_html, re.I) if "tme_messages_more" in page_html else ()
    for tag in anchors:
        if "tme_messages_more" in tag and re.search(r"\btme_messages_more\b", tag):
            match = re.search(r"data-before\s*=\s*[\"']?(\d+)", tag, re.I) or re.search(
                r"[?&]before=(\d+)", tag, re.I
            )
            if match:
                return int(match.group(1))
    for tag in re.findall(r"<link\b[^>]*>", page_html, re.I):
        if re.search(r"rel\s*=\s*[\"']prev[\"']", tag, re.I):
            match = re.search(r"[?&]before=(\d+)", tag, re.I)
            if match:
                return int(match.group(1))
    return None


def parse_block(mid, block):
    msg = {
        "id": mid,
        "date": None,
        "text_html": "",
        "text": "",
        "photos": [],
        "media_link": False,
        "forwarded": "tgme_widget_message_forwarded_from" in block,
    }
    match = re.search(r"<time\b[^>]*\bdatetime\s*=\s*([\"'])(.*?)\1", block, re.I)
    if not match:
        raise ParseError(f"帖子 {mid} 缺少时间字段")
    try:
        msg["date"] = datetime.fromisoformat(match.group(2).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except ValueError as exc:
        raise ParseError(f"帖子 {mid} 时间字段无效") from exc
    inner = extract_div(block, "tgme_widget_message_text")
    if inner is not None:
        msg["text_html"] = parse_text(inner)
        plain = re.sub(r"<[^>]+>", "", msg["text_html"])
        msg["text"] = html.unescape(plain)
    if not msg["text_html"] and any(h in block for h in MEDIA_HINTS):
        msg["media_link"] = True
    photos = []
    for tag_match in re.finditer(
        r"<a\b[^>]*\bclass\s*=\s*[\"'][^\"']*\btgme_widget_message_photo_wrap\b[^\"']*[\"'][^>]*>",
        block,
        re.I,
    ):
        tag = tag_match.group(0)
        url_match = re.search(r"url\(\s*['\"]?([^'\")]+)", tag, re.I)
        if url_match:
            url = html.unescape(url_match.group(1))
            if url.startswith("//"):
                url = "https:" + url
            if url.startswith(("http://", "https://")):
                photos.append(url)
    msg["photos"] = photos
    return msg


def merge_captions(posts):
    """合并同秒相邻的发图/转发与附加留言，保持既有显示规则。"""
    out = []
    skip = set()
    for index, post in enumerate(posts):
        if post["id"] in skip:
            continue
        nxt = posts[index + 1] if index + 1 < len(posts) else None
        if (
            nxt
            and (post["photos"] or post["forwarded"])
            and nxt["text_html"]
            and not nxt["photos"]
            and not nxt["media_link"]
            and post["date"]
            and nxt["date"]
            and abs((datetime.fromisoformat(post["date"]) - datetime.fromisoformat(nxt["date"])).total_seconds()) <= 2
        ):
            if post["photos"] and not post["text_html"]:
                post = dict(post, text_html=nxt["text_html"], text=nxt["text"], caption_id=nxt["id"])
                skip.add(nxt["id"])
            elif post["forwarded"] and not post["photos"]:
                post = dict(
                    post,
                    text_html=post["text_html"] + '<div class="cmt">' + nxt["text_html"] + "</div>",
                    text=post["text"] + "\n" + nxt["text"],
                    caption_id=nxt["id"],
                )
                skip.add(nxt["id"])
        out.append(post)
    return out


def read_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def load_posts():
    value = read_json(DATA, [])
    if not isinstance(value, list):
        raise SyncError("data/posts.json 格式错误")
    return {int(post["id"]): post for post in value}


def load_state():
    value = read_json(STATE, {})
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("posts", {}), dict)
        or not isinstance(value.get("media", {}), dict)
        or not isinstance(value.get("media_info", {}), dict)
    ):
        raise ValueError("sync-state.json 格式错误")
    if any(not isinstance(url, str) or not isinstance(rel, str) for url, rel in value.get("media", {}).items()):
        raise ValueError("sync-state.json media 映射格式错误")
    for info in value.get("media_info", {}).values():
        if not isinstance(info, dict):
            raise ValueError("sync-state.json media_info 格式错误")
        if "size" in info:
            try:
                int(info["size"])
            except (TypeError, ValueError) as exc:
                raise ValueError("sync-state.json media size 格式错误") from exc
    return value


def atomic_write(path, payload, *, durable=True):
    """仅在内容变化时写入，使用同目录临时文件和原子替换。"""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    encoded = payload.encode("utf-8") if isinstance(payload, str) else payload
    if os.path.exists(path):
        with open(path, "rb") as old:
            if old.read() == encoded:
                return False
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True


def media_extension(url):
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path
    ext = os.path.splitext(path)[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext or ""):
        for values in urllib.parse.parse_qs(parsed.query).values():
            if values:
                candidate = os.path.splitext(urllib.parse.urlsplit(values[-1]).path)[1].lower()
                if re.fullmatch(r"\.[a-z0-9]{1,8}", candidate or ""):
                    ext = candidate
                    break
        else:
            ext = ".jpg"
    return ext


def stable_media_name(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + media_extension(url)


def checked_media(path, expected_sha256=None, expected_size=None, verified_stamp=None):
    """一次检查同时返回校验用的摘要。只有本机已验证过的同一文件可免读。"""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return None
        if expected_size is not None and info.st_size != int(expected_size):
            return None
        if expected_sha256 and verified_stamp and file_stamp(info) == verified_stamp:
            digest = expected_sha256
        else:
            digest = file_sha256(path)
            if expected_sha256 and digest != expected_sha256:
                return None
        return {"size": info.st_size, "sha256": digest, "downloaded": False}
    except (OSError, TypeError, ValueError):
        return None


def media_is_valid(path, expected_sha256=None, expected_size=None):
    return checked_media(path, expected_sha256, expected_size) is not None


def download_photo(url, path, timeout=DEFAULT_TIMEOUT, retries=DEFAULT_RETRIES, backoff=DEFAULT_BACKOFF,
                   expected_sha256=None, expected_size=None, *, checked=False):
    """下载到同目录临时文件后原子替换，成功后返回本地文件摘要。"""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    if not checked:
        cached = checked_media(path, expected_sha256, expected_size)
        if cached:
            return cached
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".part", dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            data = fetch(url, binary=True, tries=retries, timeout=timeout, backoff=backoff)
            if not data:
                raise SyncError("empty media response")
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "downloaded": True}


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_post(post):
    return {
        "id": int(post["id"]),
        "date": post.get("date"),
        "text_html": post.get("text_html", ""),
        "text": post.get("text", ""),
        "photos": list(post.get("photo_urls", post.get("photos", []))),
        "media_link": bool(post.get("media_link")),
        "forwarded": bool(post.get("forwarded")),
        "caption_id": post.get("caption_id"),
    }


def post_hash(post):
    payload = json.dumps(canonical_post(post), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def prepare_media(posts, old_state, workers, timeout, retries, backoff, dry_run=False, verified=None):
    """把 URL 映射为稳定路径，并限制并发下载。"""
    verified = verified or {}
    old_state = old_state if isinstance(old_state, dict) else {}
    old_media = old_state.get("media", {})
    mappings = {}
    for post in posts:
        paths = []
        for url in post.get("photos", []):
            if url not in mappings:
                old_rel = old_media.get(url)
                name = os.path.basename(old_rel) if old_rel else stable_media_name(url)
                mappings[url] = f"media/{name}"
            paths.append(mappings[url])
        post["photo_urls"] = post.get("photos", [])
        post["photos"] = paths

    results = {}
    failures = []
    old_media_info = old_state.get("media_info", {})
    limit = max(1, min(int(workers), 4))

    def check(item):
        url, rel = item
        name = os.path.basename(rel)
        path = os.path.join(MEDIA_DIR, name)
        expected = old_media_info.get(url, {})
        info = checked_media(path, expected.get("sha256"), expected.get("size"), verified.get(name))
        return url, rel, path, info

    parallel = (
        not verified and limit > 1 and len(mappings) > 1
        and sum(int(old_media_info.get(url, {}).get("size", 0)) for url in mappings) >= PARALLEL_HASH_BYTES
    )
    # 线程池按需启动。并行校验和下载共享同一上限。
    with ThreadPoolExecutor(max_workers=limit) as pool:
        checks = pool.map(check, mappings.items()) if parallel else map(check, mappings.items())
        pending = {}
        for url, rel, path, info in checks:
            if info:
                results[url] = dict(info, path=rel)
            elif dry_run:
                results[url] = {"path": rel, "size": 0, "sha256": "", "downloaded": True}
            else:
                job = pool.submit(download_photo, url, path, timeout, retries, backoff, checked=True)
                pending[job] = (url, rel)
        for future in as_completed(pending):
            url, rel = pending[future]
            try:
                results[url] = dict(future.result(), path=rel)
            except Exception as exc:  # noqa: BLE001 - include in failure manifest
                failures.append({"url": url, "path": rel, "error": str(exc)})
    failures.sort(key=lambda item: item["url"])
    return mappings, results, failures


def cleanup_media(posts, complete, remove=True):
    if not complete or not os.path.isdir(MEDIA_DIR):
        return []
    used = {os.path.basename(rel) for post in posts for rel in post.get("photos", [])}
    removed = []
    for filename in os.listdir(MEDIA_DIR):
        path = os.path.join(MEDIA_DIR, filename)
        if filename not in used and os.path.isfile(path):
            removed.append(filename)
            if remove:
                try:
                    os.remove(path)
                except OSError:
                    removed.pop()
    return removed


def fetch_pages(timeout, retries, backoff):
    """每次都沿实际页面上的游标翻完历史。摘要只用于识别已解析过的完整输入。"""
    page_url = f"https://t.me/s/{CHANNEL}"
    before = None
    cursors = set()
    pages = []
    digest = hashlib.sha256()
    for _ in range(200):
        url = page_url if before is None else f"{page_url}?before={before}"
        page = fetch(url, timeout=timeout, tries=retries, backoff=backoff)
        if not isinstance(page, str) or not page.strip():
            raise ParseError("Telegram 页面为空")
        pages.append(page)
        encoded = page.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        before = next_cursor(page)
        if before is None:
            return pages, digest.hexdigest()
        if before in cursors:
            raise SyncError("翻页游标重复，拒绝清理历史媒体")
        cursors.add(before)
    raise SyncError("翻页超过 200 页，疑似游标异常")


def parse_history(pages):
    seen_ids = set()
    raw_posts = []
    for index, page in enumerate(pages):
        items = parse_page(page)
        if not items:
            if index == 0 or index != len(pages) - 1:
                raise ParseError("无法确认 Telegram 历史是否完整")
            break
        new_items = [(mid, block) for mid, block in items if mid not in seen_ids]
        if not new_items:
            raise SyncError("翻页没有前进，拒绝把不完整页面当作频道真相")
        for mid, block in new_items:
            seen_ids.add(mid)
            raw_posts.append(parse_block(mid, block))
    raw_posts.sort(key=lambda item: item["id"])
    return merge_captions(raw_posts)


def fetch_posts(full=False, timeout=DEFAULT_TIMEOUT, retries=DEFAULT_RETRIES, backoff=DEFAULT_BACKOFF):
    pages, _ = fetch_pages(timeout, retries, backoff)
    return parse_history(pages), True, len(pages)


def stored_post(post):
    item = dict(post)
    item.pop("photo_urls", None)
    item.pop("content_hash", None)
    return item


def json_posts(posts):
    clean = [stored_post(p) for p in sorted(posts, key=lambda p: int(p["id"]))]
    return json.dumps(clean, ensure_ascii=False, indent=1) + "\n"


def make_state(posts, media_map, media_info, failures=None, *, unchanged=None):
    by_post = {}
    for post in posts:
        key = str(post["id"])
        media = [{"url": url, "path": media_map[url]} for url in post.get("photo_urls", [])]
        cached = unchanged.get(key) if unchanged else None
        # 本地内容相同还需确认原始 URL 和顺序一致，才能复用内容摘要。
        if cached and cached["media"] == media:
            by_post[key] = cached
        else:
            by_post[key] = {"content_hash": post_hash(post), "media": media}
    stable_media_info = {
        url: {key: value for key, value in info.items() if key != "downloaded"}
        for url, info in media_info.items()
    }
    return {
        "version": 1,
        "last_sync": utc_now(),
        "posts": by_post,
        "media": {url: media_map[url] for url in sorted(media_map)},
        "media_info": {url: stable_media_info[url] for url in sorted(stable_media_info)},
        "failed_media": failures or [],
    }


def validate_site(output_dir, posts):
    index = os.path.join(output_dir, "index.html")
    feed = os.path.join(output_dir, "feed.xml")
    if not os.path.isfile(index) or not os.path.isfile(feed):
        raise SyncError("站点输出缺少 index.html 或 feed.xml")
    with open(index, encoding="utf-8") as handle:
        index_html = handle.read()
    with open(feed, encoding="utf-8") as handle:
        feed_xml = handle.read()
    if "<html" not in index_html.lower() or "<feed" not in feed_xml.lower():
        raise SyncError("站点输出自检失败")
    try:
        ElementTree.fromstring(feed_xml)
    except ElementTree.ParseError as exc:
        raise SyncError("RSS 输出不是合法 XML") from exc
    try:
        sitemap = ElementTree.parse(os.path.join(output_dir, "sitemap.xml"))
    except (OSError, ElementTree.ParseError) as exc:
        raise SyncError("站点地图缺失或损坏") from exc
    expected = {SITE_URL}
    photos = set()
    for post in posts:
        mid = str(post["id"])
        detail = os.path.join(output_dir, "p", mid, "index.html")
        if not os.path.isfile(detail) or not os.path.getsize(detail):
            raise SyncError(f"站点缺少详情页: {mid}")
        expected.add(post_url(post))
        photos.update(post.get("photos", []))
    if {node.text for node in sitemap.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")} != expected:
        raise SyncError("站点地图与帖子不一致")
    for rel in photos:
        if not os.path.isfile(os.path.join(output_dir, rel)):
            raise SyncError(f"站点缺少媒体引用: {rel}")


def directories_equal(left, right):
    """回退比较先检查顶层 HTML、Atom，再按需比较媒体，限制读取内存。"""
    if not os.path.isdir(right) or os.path.islink(right):
        return False
    with os.scandir(left) as entries:
        files = {entry.name: entry for entry in entries}
    if files.keys() != set(os.listdir(right)):
        return False
    directories = []
    for name, entry in files.items():
        target = os.path.join(right, name)
        if entry.is_dir():
            directories.append((entry.path, target))
            continue
        a = entry.stat()
        b = os.stat(target, follow_symlinks=False)
        if not stat.S_ISREG(b.st_mode) or a.st_size != b.st_size:
            return False
        if os.path.samestat(a, b):
            continue
        with open(entry.path, "rb") as src, open(target, "rb") as dst:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                if chunk != dst.read(len(chunk)):
                    return False
    return all(directories_equal(src, dst) for src, dst in directories)


def file_stamp(info):
    # 即使文件大小和 mtime 被恢复，原地写入也会改变 POSIX ctime。
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def regular_stamp(path):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("不是普通文件")
    return file_stamp(info)


def directory_stamps(path):
    """记录目录成员。下次目录未增删时，直接检查各文件，避免重新枚举。"""
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("不是普通目录")
    with os.scandir(path) as entries:
        files = {entry.name: regular_stamp(entry.path) for entry in entries}
    return {"directory": file_stamp(info), "files": files}


def directory_matches(path, saved):
    if file_stamp(os.lstat(path)) != saved["directory"]:
        return False
    prefix = os.fspath(path) + os.sep
    for name, stamp in saved["files"].items():
        if file_stamp(os.lstat(prefix + name)) != stamp:
            return False
    return True


def failure_stamp():
    try:
        return regular_stamp(MEDIA_FAILURES)
    except FileNotFoundError:
        return None


def detail_stamps():
    """同时记录 p/、各帖目录和详情文件，确保新增、删除和原地改写都会使缓存失效。"""
    root = os.path.join(SITE_DIR, "p")
    with os.scandir(root) as entries:
        details = {e.name: directory_stamps(e.path) for e in entries}
    return {"directory": file_stamp(os.lstat(root)), "posts": details}


def details_match(saved):
    root = os.path.join(SITE_DIR, "p")
    return (file_stamp(os.lstat(root)) == saved["directory"]
            and all(directory_matches(os.path.join(root, mid), info)
                    for mid, info in saved["posts"].items()))


def check_cache(cache):
    """分别判断能否复用媒体摘要、旧站点，以及能否跳过整个重建。"""
    trusted_state = trusted_site = False
    if cache:
        previous = cache["files"]
        try:
            trusted_state = previous["state"] == regular_stamp(STATE)
            trusted_site = (trusted_state and previous["data"] == regular_stamp(DATA)
                            and previous["site"] == file_stamp(os.lstat(SITE_DIR))
                            and previous["index"] == regular_stamp(os.path.join(SITE_DIR, "index.html"))
                            and previous["feed"] == regular_stamp(os.path.join(SITE_DIR, "feed.xml"))
                            and previous["sitemap"] == regular_stamp(os.path.join(SITE_DIR, "sitemap.xml"))
                            and details_match(previous["details"])
                            and directory_matches(os.path.join(SITE_DIR, "media"), previous["published"]))
            if (trusted_site and previous["failures"] == failure_stamp()
                    and directory_matches(MEDIA_DIR, previous["media"])):
                return True, True, True
        except OSError:
            pass
    return trusted_state, trusted_site, False


def cache_digest(payload):
    # 源码、模板、运行时配置或缓存本身发生变化，一律从页面重新构建。
    config = (CHANNEL, CHANNEL_URL, SITE_TITLE, SITE_DESC, SITE_URL, BLOG_URL,
              BLOG_LABEL, BLOG_HOVER, GISCUS, BJ, sys.version, regular_stamp(__file__))
    digest = hashlib.sha256(repr(config).encode())
    digest.update(CSS.encode())
    digest.update(JS.encode())
    digest.update(payload)
    return digest.digest()


def load_cache():
    """本机可丢弃的加速索引，既不提交也不写入可移植的同步状态。"""
    try:
        with open(os.path.join(HERE, ".sync-cache"), "rb") as handle:
            checksum = handle.read(32)
            payload = handle.read()
        if checksum == cache_digest(payload):
            return json.loads(payload)
    except (OSError, ValueError):
        pass
    return {}


def write_cache(record):
    try:
        payload = json.dumps(record, separators=(",", ":")).encode()
        # 只有可丢弃的索引无需等待磁盘落盘，仍用同目录替换并校验完整性。
        atomic_write(os.path.join(HERE, ".sync-cache"), cache_digest(payload) + payload, durable=False)
    except OSError:
        pass  # 缓存不可用不影响已成功的发布。


def save_cache(source, content, posts):
    try:
        snapshot = {
            "data": regular_stamp(DATA), "state": regular_stamp(STATE), "failures": failure_stamp(),
            "media": directory_stamps(MEDIA_DIR), "site": file_stamp(os.lstat(SITE_DIR)),
            "index": regular_stamp(os.path.join(SITE_DIR, "index.html")),
            "feed": regular_stamp(os.path.join(SITE_DIR, "feed.xml")),
            "sitemap": regular_stamp(os.path.join(SITE_DIR, "sitemap.xml")),
            "details": detail_stamps(),
            "published": directory_stamps(os.path.join(SITE_DIR, "media")),
        }
        names = {os.path.basename(rel) for p in posts for rel in p["photos"]}
        if snapshot["media"]["files"].keys() != names or snapshot["published"]["files"].keys() != names:
            return  # 有孤儿文件清理失败，下次还需要重试。
        write_cache({"source": source, "content": content, "posts": len(posts), "files": snapshot})
    except OSError:
        pass


def publish_site(output_dir):
    """替换 site 目录，失败时恢复旧目录。"""
    parent = os.path.dirname(SITE_DIR) or "."
    backup = None
    if os.path.exists(SITE_DIR):
        backup = tempfile.mkdtemp(prefix=".site-old-", dir=parent)
        os.rmdir(backup)
        os.replace(SITE_DIR, backup)
    try:
        os.replace(output_dir, SITE_DIR)
    except Exception:
        if backup:
            os.replace(backup, SITE_DIR)
        raise
    if backup:
        shutil.rmtree(backup, ignore_errors=True)


def update_site(posts, reuse):
    """完整生成并自检临时站点后再发布，返回是否替换了原站点。"""
    temp_site = tempfile.mkdtemp(prefix=".site-new-", dir=HERE)
    try:
        render(posts, output_dir=temp_site, reuse_media=reuse)
        validate_site(temp_site, posts)
        if directories_equal(temp_site, SITE_DIR):
            return False
        publish_site(temp_site)
        return True
    finally:
        if os.path.exists(temp_site):
            shutil.rmtree(temp_site, ignore_errors=True)


def report(summary, dry_run):
    if dry_run:
        print("dry-run: " + json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        print(f"posts: {summary['posts']} (pages fetched: {summary['pages']}, "
              f"downloaded media: {summary['downloaded_media']})")
    return summary


def sync(full=False, dry_run=False, workers=DEFAULT_WORKERS, timeout=DEFAULT_TIMEOUT,
         retries=DEFAULT_RETRIES, backoff=DEFAULT_BACKOFF):
    """执行一次同步。返回变更摘要，CLI 会把摘要打印出来。"""
    pages, source = fetch_pages(timeout, retries, backoff)
    summary = {
        "posts": 0, "pages": len(pages), "complete": True,
        "data_changed": False, "state_changed": False, "site_changed": False,
        "removed_media": [], "downloaded_media": 0,
    }
    cache = {} if full else load_cache()
    trusted_state, trusted_site, local_unchanged = check_cache(cache)
    if local_unchanged and source == cache["source"]:
        summary["posts"] = cache["posts"]
        return report(summary, dry_run)

    posts = parse_history(pages)
    del pages
    # 浏览量等页面装饰变化时仍完整解析，用合并后的内容和原始图片 URL 判断是否需重建。
    content = hashlib.sha256(json.dumps(posts, ensure_ascii=False).encode()).hexdigest()
    if local_unchanged and content == cache["content"]:
        if not dry_run:
            write_cache(dict(cache, source=source))
        summary["posts"] = len(posts)
        return report(summary, dry_run)
    try:
        state = load_state()
    except (OSError, ValueError) as exc:
        state = {}
        full = True
        trusted_state = trusted_site = False
        print(f"! sync state invalid, falling back to full sync: {exc}", file=sys.stderr)
    old_posts = load_posts()
    if not dry_run:
        os.makedirs(MEDIA_DIR, exist_ok=True)
    mappings, media_info, failures = prepare_media(
        posts, {} if full else state, workers, timeout, retries, backoff,
        dry_run=dry_run, verified=cache["files"]["media"]["files"] if trusted_state else None,
    )
    if failures:
        if not dry_run:
            failure_state = dict(state)
            failure_state.setdefault("version", 1)
            failure_state.setdefault("posts", {})
            failure_state.setdefault("media", {})
            failure_state.setdefault("media_info", {})
            failure_state["failed_media"] = failures
            atomic_write(
                STATE,
                json.dumps(failure_state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            atomic_write(MEDIA_FAILURES, json.dumps(failures, ensure_ascii=False, indent=2) + "\n")
        raise SyncError("媒体下载失败: " + "; ".join(item["url"] for item in failures))

    clean = {post["id"]: stored_post(post) for post in posts}
    data_changed = old_posts != clean
    unchanged_posts = {}
    if trusted_site:
        unchanged_posts = {
            str(mid): state["posts"][str(mid)] for mid, post in clean.items()
            if old_posts.get(mid) == post
        }
    new_state = make_state(posts, mappings, media_info, unchanged=unchanged_posts)
    state_changed = dict(new_state, last_sync=state.get("last_sync")) != state
    summary.update(
        posts=len(posts), data_changed=data_changed, state_changed=state_changed,
        site_changed=not trusted_site or data_changed or state_changed,
        downloaded_media=sum(info["downloaded"] for info in media_info.values()),
    )
    if dry_run:
        summary["removed_media"] = cleanup_media(posts, True, remove=False)
        return report(summary, dry_run)

    if summary["site_changed"]:
        # 只复用已经验证的旧站点文件。绝不将可写的 media 缓存硬链接进已发布站点。
        reuse = set()
        if trusted_site:
            for url, info in media_info.items():
                old = state["media_info"].get(url, {})
                if old.get("path") == info["path"] and old.get("sha256") == info["sha256"]:
                    reuse.add(info["path"])
        summary["site_changed"] = update_site(posts, reuse)

    # 仅在完整翻页且站点已验证后清理。
    summary["removed_media"] = cleanup_media(posts, True)
    if data_changed:
        atomic_write(DATA, json_posts(posts))
    if state_changed:
        atomic_write(STATE, json.dumps(new_state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    if os.path.exists(MEDIA_FAILURES):
        atomic_write(MEDIA_FAILURES, "[]\n")
    save_cache(source, content, posts)
    return report(summary, dry_run)


def main(argv=None):
    parser = argparse.ArgumentParser(description="同步 Telegram 频道到静态网页")
    parser.add_argument("--full", action="store_true", help="忽略同步状态并全量抓取")
    parser.add_argument("--dry-run", action="store_true", help="只显示变更，不修改 data、media 或 site")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="媒体下载并发数，最多 4")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="单请求超时秒数")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help="请求重试次数")
    parser.add_argument("--backoff", type=float, default=DEFAULT_BACKOFF, help="重试退避基数秒数")
    args = parser.parse_args(argv)
    try:
        sync(full=args.full, dry_run=args.dry_run, workers=args.workers,
             timeout=args.timeout, retries=args.retries, backoff=args.backoff)
    except (SyncError, OSError, ValueError) as exc:
        print(f"sync failed: {exc}", file=sys.stderr)
        return 1
    return 0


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


def render(posts, output_dir=None, *, reuse_media=()):
    if output_dir is None:
        output_dir = SITE_DIR
    os.makedirs(output_dir, exist_ok=True)
    # 把用到的图片复制进 site/media（部署产物是 site 目录）
    site_media = os.path.join(output_dir, "media")
    shutil.rmtree(site_media, ignore_errors=True)
    os.makedirs(site_media, exist_ok=True)
    for rel in {rel for p in posts for rel in p["photos"]}:
        name = os.path.basename(rel)
        dest = os.path.join(site_media, name)
        if rel in reuse_media:
            try:
                os.link(os.path.join(SITE_DIR, "media", name), dest)
                continue
            except OSError:
                pass  # 不支持硬链接时正常复制。
        shutil.copy2(os.path.join(MEDIA_DIR, name), dest)

    site_posts = os.path.join(output_dir, "p")
    shutil.rmtree(site_posts, ignore_errors=True)
    os.makedirs(site_posts, exist_ok=True)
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
    with open(os.path.join(output_dir, "index.html"), "w", encoding="utf-8") as f:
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
    with open(os.path.join(output_dir, "sitemap.xml"), "w", encoding="utf-8") as f:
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
    with open(os.path.join(output_dir, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(feed)


if __name__ == "__main__":
    raise SystemExit(main())

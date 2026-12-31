import contextlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

import sync


class FakePages:
    def __init__(self, owner):
        self.owner = owner
        self.calls = []

    def __call__(self, url, binary=False, **_kwargs):
        self.calls.append(url)
        if url not in self.owner.responses:
            raise sync.SyncError("fixture missing: " + url)
        value = self.owner.responses[url]
        if isinstance(value, list):
            value = value.pop(0)
        if isinstance(value, Exception):
            raise value
        if binary:
            return value if isinstance(value, bytes) else value.encode("utf-8")
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def message(channel, mid, date, text="", photo=None, forwarded=False, media=False, quote='"'):
    forwarded_html = '<div class="tgme_widget_message_forwarded_from">转发</div>' if forwarded else ""
    media_html = '<div class="tgme_widget_message_document">file</div>' if media else ""
    text_html = f'<div class={quote}tgme_widget_message_text{quote}>{text}</div>' if text is not None else ""
    photo_html = ""
    if photo:
        photo_html = (
            f'<a class={quote}tgme_widget_message_photo_wrap{quote} '
            f'style={quote}background-image:url(\'{photo}\'){quote}></a>'
        )
    return (
        f'<div class="tgme_widget_message" data-post="{channel}/{mid}">'
        f'<time datetime="{date}"></time>{forwarded_html}{text_html}{photo_html}{media_html}</div>'
    )


def page(*messages, cursor=None):
    more = f'<a class="tme_messages_more" data-before="{cursor}"></a>' if cursor else ""
    return '<html><div class="tgme_channel_history">' + "".join(messages) + more + "</div></html>"


class SyncFixture(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="moments-test-")
        self.old = {name: getattr(sync, name) for name in ("HERE", "DATA", "STATE", "MEDIA_FAILURES", "MEDIA_DIR", "SITE_DIR", "CHANNEL", "CHANNEL_URL")}
        sync.HERE = self.root
        sync.DATA = os.path.join(self.root, "data", "posts.json")
        sync.STATE = os.path.join(self.root, "data", "sync-state.json")
        sync.MEDIA_FAILURES = os.path.join(self.root, "data", "media-failures.json")
        sync.MEDIA_DIR = os.path.join(self.root, "media")
        sync.SITE_DIR = os.path.join(self.root, "site")
        sync.CHANNEL = "fixture_channel"
        sync.CHANNEL_URL = "https://t.me/fixture_channel"
        self.responses = {}
        self.fake = FakePages(self)
        self.old_fetch = sync.fetch
        sync.fetch = self.fake

    def tearDown(self):
        sync.fetch = self.old_fetch
        for name, value in self.old.items():
            setattr(sync, name, value)
        shutil.rmtree(self.root, ignore_errors=True)

    @property
    def page_url(self):
        return "https://t.me/s/fixture_channel"

    def set_page(self, html):
        self.responses[self.page_url] = html

    def run_sync(self, **kwargs):
        options = {"timeout": 1, "retries": 1, "backoff": 0}
        options.update(kwargs)
        return sync.sync(**options)

    def snapshot(self):
        result = {}
        for base, _dirs, files in os.walk(self.root):
            for name in files:
                path = os.path.join(base, name)
                result[os.path.relpath(path, self.root)] = Path(path).read_bytes()
        return result

    def test_pagination_and_quote_attributes(self):
        self.responses[self.page_url] = page(
            message("fixture_channel", 3, "2026-12-03T00:00:00+00:00", "three", quote="'"), cursor=2
        )
        self.responses[self.page_url + "?before=2"] = page(
            message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "one")
        )
        posts, complete, pages = sync.fetch_posts(timeout=1, retries=1, backoff=0)
        self.assertTrue(complete)
        self.assertEqual(pages, 2)
        self.assertEqual([post["id"] for post in posts], [1, 3])
        self.assertEqual(posts[0]["text"], "one")

    def test_image_and_forward_caption_merge(self):
        photo = message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "", "https://media.test/a.jpg")
        caption = message("fixture_channel", 2, "2026-12-01T00:00:01+00:00", "图片说明")
        forwarded = message("fixture_channel", 3, "2026-12-01T00:01:00+00:00", "原转发", forwarded=True)
        forwarded_caption = message("fixture_channel", 4, "2026-12-01T00:01:01+00:00", "附加留言")
        posts = sync.merge_captions([sync.parse_block(i, sync.parse_page(page_html)[0][1]) for i, page_html in (
            (1, page(photo)), (2, page(caption)), (3, page(forwarded)), (4, page(forwarded_caption))
        )])
        self.assertEqual([post["id"] for post in posts], [1, 3])
        self.assertEqual(posts[0]["text"], "图片说明")
        self.assertIn('class="cmt"', posts[1]["text_html"])
        self.assertIn("附加留言", posts[1]["text"])

    def test_delete_edit_and_changed_image_cleanup(self):
        url_a = "https://media.test/a.jpg"
        url_b = "https://media.test/b.png"
        self.responses[url_a] = b"old-image"
        self.responses[url_b] = b"new-image"
        self.set_page(page(
            message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "to delete"),
            message("fixture_channel", 2, "2026-12-02T00:00:00+00:00", "before", url_a),
        ))
        self.run_sync()
        first_media = next(Path(sync.MEDIA_DIR).iterdir()).name
        self.responses[self.page_url] = page(
            message("fixture_channel", 2, "2026-12-02T00:00:00+00:00", "after", url_b)
        )
        self.run_sync()
        posts = json.loads(Path(sync.DATA).read_text())
        self.assertEqual([post["id"] for post in posts], [2])
        self.assertEqual(posts[0]["text"], "after")
        self.assertFalse((Path(sync.MEDIA_DIR) / first_media).exists())
        self.assertTrue(posts[0]["photos"][0].endswith(".png"))
        state = json.loads(Path(sync.STATE).read_text())
        self.assertEqual(state["posts"]["2"]["media"][0]["url"], url_b)

    def test_media_reuse_and_second_sync_has_no_file_changes(self):
        url = "https://media.test/reuse.jpg"
        self.responses[url] = b"same-image"
        self.set_page(page(message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "same", url)))
        self.run_sync()
        before = self.snapshot()
        calls_before = list(self.fake.calls)
        time.sleep(0.01)
        result = self.run_sync()
        self.assertEqual(result["downloaded_media"], 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.fake.calls[len(calls_before):], [self.page_url])

    def set_photo_post(self, text="original", name="a"):
        url = f"https://media.test/{name}.jpg"
        self.responses[url] = b"correct-image"
        self.set_page(page(message(sync.CHANNEL, 3, "2026-12-03T00:00:00Z", text, url)))
        return url

    def test_unchanged_fetches_whole_history_without_rebuilding(self):
        self.set_photo_post()
        self.set_page(self.responses[self.page_url].replace(
            "</html>", '<link rel="prev" href="?before=3"></html>'
        ))
        older = self.page_url + "?before=3"
        self.responses[older] = page(message(sync.CHANNEL, 1, "2026-12-01T00:00:00Z", "old"))
        self.run_sync()
        before = self.snapshot()
        self.fake.calls.clear()
        with contextlib.ExitStack() as stack:
            for name in ("parse_block", "load_posts", "load_state", "post_hash", "file_sha256",
                         "render", "directory_stamps", "directories_equal", "cleanup_media", "atomic_write"):
                stack.enter_context(mock.patch.object(sync, name, side_effect=AssertionError(name)))
            for dry_run in (False, True):
                result = self.run_sync(dry_run=dry_run)
                self.assertEqual(result["posts"], 2)
                self.assertEqual(result["pages"], 2)
                self.assertFalse(any(result[k] for k in ("site_changed", "state_changed", "data_changed")))
        self.assertEqual(self.fake.calls, [self.page_url, older] * 2)
        self.assertEqual(self.snapshot(), before)

        self.responses[older] = page(message(sync.CHANNEL, 1, "2026-12-01T00:00:00Z", "edited"))
        with mock.patch.object(sync, "post_hash", wraps=sync.post_hash) as hashed:
            self.assertTrue(self.run_sync()["site_changed"])
        self.assertEqual(hashed.call_count, 1)
        self.assertEqual(sync.load_posts()[1]["text"], "edited")
        self.responses[older] = page()
        self.assertTrue(self.run_sync()["data_changed"])
        self.assertEqual(list(sync.load_posts()), [3])

    def test_pagination_error_after_cache_hit_never_publishes_or_cleans(self):
        self.set_photo_post()
        self.run_sync()
        orphan = Path(sync.MEDIA_DIR, "orphan.jpg")
        orphan.write_bytes(b"keep")
        before = self.snapshot()
        self.set_page(page(message(sync.CHANNEL, 5, "2026-12-05T00:00:00Z", "new"), cursor=5))
        older = self.page_url + "?before=5"
        for bad in (sync.SyncError("offline"), "<html>unexpected</html>",
                    page(message(sync.CHANNEL, 4, "2026-12-04T00:00:00Z"), cursor=5),
                    page(message(sync.CHANNEL, 5, "2026-12-05T00:00:00Z"))):
            self.responses[older] = bad
            with self.assertRaises(sync.SyncError):
                self.run_sync()
            self.assertEqual(self.snapshot(), before)

    def test_media_digest_checked_once_on_cache_miss_and_full(self):
        url = self.set_photo_post()
        self.run_sync()
        cache = Path(self.root, ".sync-cache")
        for full in (False, True):
            if not full:
                cache.write_bytes(b"broken index")
            with mock.patch.object(sync, "file_sha256", wraps=sync.file_sha256) as hashed:
                result = self.run_sync(full=full)
            self.assertEqual(hashed.call_count, 1)
            self.assertFalse(result["site_changed"])
            self.assertTrue(sync.load_cache())
        self.assertEqual(self.fake.calls.count(url), 1)

    def test_cold_digest_checks_use_the_worker_limit_once_per_file(self):
        urls = [f"https://media.test/large{i}.jpg" for i in range(4)]
        self.set_page(page(*(message(sync.CHANNEL, i, "2026-12-01T00:00:00Z", "photo", url)
                             for i, url in enumerate(urls, 1))))
        self.responses.update(dict.fromkeys(urls, b"x" * (1024 * 1024)))
        self.run_sync()
        Path(self.root, ".sync-cache").unlink()
        shutil.rmtree(sync.SITE_DIR)
        original = sync.file_sha256
        seen = []
        pair = threading.Barrier(2, timeout=3)

        def check(path):
            seen.append((threading.get_ident(), path))
            pair.wait()
            return original(path)

        with mock.patch.object(sync, "file_sha256", check):
            result = self.run_sync(workers=2)
        self.assertEqual(result["downloaded_media"], 0)
        self.assertTrue(result["site_changed"])
        self.assertEqual(len({worker for worker, path in seen}), 2)
        self.assertCountEqual([path for worker, path in seen],
                              [str(p) for p in Path(sync.MEDIA_DIR).iterdir()])

    def test_unexpected_site_file_and_missing_original_are_repaired(self):
        url = self.set_photo_post()
        self.run_sync()
        extra = Path(sync.SITE_DIR, "unexpected.html")
        extra.write_text("stale")
        self.assertTrue(self.run_sync()["site_changed"])
        self.assertFalse(extra.exists())
        media = Path(sync.MEDIA_DIR, sync.stable_media_name(url))
        media.unlink()
        self.assertEqual(self.run_sync(dry_run=True)["downloaded_media"], 1)
        self.assertFalse(media.exists())
        result = self.run_sync()
        self.assertEqual(result["downloaded_media"], 1)
        self.assertFalse(result["site_changed"])
        self.assertEqual(media.read_bytes(), self.responses[url])

    def test_equal_size_media_tamper_only_rehashes_changed_file(self):
        urls = [f"https://media.test/{i}.jpg" for i in (1, 2)]
        self.set_page(page(*(message(sync.CHANNEL, i, "2026-12-01T00:00:00Z", "photo", url)
                             for i, url in enumerate(urls, 1))))
        self.responses.update(dict.fromkeys(urls, b"original"))
        self.run_sync()
        rel = sync.load_posts()[1]["photos"][0]
        path = Path(self.root, rel)
        published = Path(sync.SITE_DIR, rel)
        old = path.stat()
        path.write_bytes(b"tampered")
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(published.read_bytes(), b"original")
        with mock.patch.object(sync, "file_sha256", wraps=sync.file_sha256) as hashed:
            result = self.run_sync()
        hashed.assert_called_once_with(str(path))
        self.assertEqual(result["downloaded_media"], 1)
        self.assertFalse(result["site_changed"])
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(self.fake.calls.count(urls[1]), 1)

    def test_new_markup_is_parsed_but_only_content_changes_trigger_work(self):
        self.set_photo_post()
        self.run_sync()
        self.set_page(self.responses[self.page_url].replace(
            "</time>", '</time><span class="tgme_widget_message_views">2</span>'
        ))
        before = self.snapshot()
        with mock.patch.object(sync, "parse_block", wraps=sync.parse_block) as parsed, \
                mock.patch.object(sync, "load_state", side_effect=AssertionError("unexpected state read")), \
                mock.patch.object(sync, "prepare_media", side_effect=AssertionError("unexpected media work")):
            self.assertFalse(self.run_sync(dry_run=True)["site_changed"])
            self.assertEqual(before, self.snapshot())
            self.assertFalse(self.run_sync()["site_changed"])
            self.assertFalse(self.run_sync()["site_changed"])
            self.assertEqual(parsed.call_count, 2)
        self.set_photo_post("original &amp; changed")
        self.assertTrue(self.run_sync()["site_changed"])
        self.assertEqual(sync.load_posts()[3]["text"], "original & changed")

    def test_validation_failure_keeps_cache_and_prevents_cleanup(self):
        self.set_photo_post()
        self.run_sync()
        Path(sync.MEDIA_DIR, "orphan.jpg").write_bytes(b"keep")
        before = self.snapshot()
        self.set_photo_post("new")
        with mock.patch.object(sync, "validate_site", side_effect=sync.SyncError("invalid output")):
            with self.assertRaisesRegex(sync.SyncError, "invalid output"):
                self.run_sync()
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.run_sync()["site_changed"])
        self.assertFalse(Path(sync.MEDIA_DIR, "orphan.jpg").exists())

    def test_view_count_change_does_not_rebuild_and_orphans_are_cleaned(self):
        self.set_photo_post()
        self.run_sync()
        self.set_page(self.responses[self.page_url] + "<!-- views: 2 -->")
        orphan = Path(sync.MEDIA_DIR, "orphan.jpg")
        orphan.write_bytes(b"unused")
        before = self.snapshot()
        with mock.patch.object(sync, "render", side_effect=AssertionError("unnecessary render")), \
                mock.patch.object(sync, "file_sha256", side_effect=AssertionError("unnecessary hash")), \
                mock.patch.object(sync, "post_hash", side_effect=AssertionError("unnecessary post hash")):
            dry = self.run_sync(dry_run=True)
            self.assertEqual(dry["removed_media"], [orphan.name])
            self.assertEqual(before, self.snapshot())
            result = self.run_sync()
        self.assertFalse(result["site_changed"])
        self.assertFalse(result["state_changed"])
        self.assertEqual(result["removed_media"], [orphan.name])
        self.assertFalse(orphan.exists())

    def test_missing_or_damaged_site_and_template_change_are_detected(self):
        self.set_photo_post()
        self.run_sync()
        root = Path(sync.SITE_DIR)
        published = root / sync.load_posts()[3]["photos"][0]
        with mock.patch.object(sync, "file_sha256", side_effect=AssertionError("unnecessary hash")):
            for path in (root / "index.html", root / "feed.xml", published):
                original = path.read_bytes()
                path.write_bytes(b"x" * len(original))
                self.assertTrue(self.run_sync()["site_changed"])
                self.assertEqual(path.read_bytes(), original)
            shutil.rmtree(root)
            self.assertTrue(self.run_sync()["site_changed"])
            sync.validate_site(root, sync.load_posts().values())
        with mock.patch.object(sync, "CSS", sync.CSS + "/* updated */"):
            self.assertTrue(self.run_sync()["site_changed"])
            self.assertIn("/* updated */", (root / "index.html").read_text())
        self.run_sync()
        with mock.patch.dict(sync.GISCUS, {"theme": "light"}):
            self.assertTrue(self.run_sync()["site_changed"])
            self.assertIn('"theme": "light"', (root / "index.html").read_text())

    def test_edit_reuses_old_site_media_and_copy_fallback_deduplicates(self):
        url = self.set_photo_post()
        self.run_sync()
        rel = sync.load_posts()[3]["photos"][0]
        published = Path(sync.SITE_DIR, rel)
        with mock.patch.object(sync.shutil, "copy2", wraps=shutil.copy2) as copied, \
                mock.patch.object(sync.os, "link", wraps=os.link) as linked:
            self.set_photo_post("edited")
            self.assertTrue(self.run_sync()["site_changed"])
            linked.assert_called_once()
            copied.assert_not_called()
        self.assertFalse(published.samefile(Path(self.root, rel)))
        self.set_page(page(*(message(sync.CHANNEL, i, "2026-12-01T00:00:00Z", "duplicate", url)
                             for i in (3, 4))))
        with mock.patch.object(sync.os, "link", side_effect=OSError("unsupported")), \
                mock.patch.object(sync.shutil, "copy2", wraps=shutil.copy2) as copied:
            self.run_sync()
            copied.assert_called_once()
        self.assertEqual(self.fake.calls.count(url), 1)
        self.assertEqual(published.read_bytes(), b"correct-image")

    def test_both_publish_renames_roll_back_and_retry(self):
        self.set_photo_post()
        self.run_sync()
        before = self.snapshot()
        self.set_photo_post("changed")
        original_replace = os.replace
        for failing_step in (1, 2):
            count = 0

            def replace(src, dst):
                nonlocal count
                count += 1
                if count == failing_step:
                    raise OSError("rename failed")
                original_replace(src, dst)

            with mock.patch.object(sync.os, "replace", side_effect=replace):
                with self.assertRaisesRegex(OSError, "rename failed"):
                    self.run_sync()
            self.assertEqual(self.snapshot(), before)
            self.assertFalse(list(Path(self.root).glob(".site-*")))
        self.assertTrue(self.run_sync()["site_changed"])
        self.assertEqual(sync.load_posts()[3]["text"], "changed")

    def test_media_checksum_mismatch_is_redownloaded(self):
        url = "https://media.test/check.jpg"
        self.responses[url] = b"correct-image"
        self.set_page(page(message("fixture_channel", 10, "2026-12-10T00:00:00+00:00", "check", url)))
        self.run_sync()
        media_path = next(Path(sync.MEDIA_DIR).iterdir())
        media_path.write_bytes(b"corrupt-image")
        self.assertEqual(self.run_sync()["downloaded_media"], 1)
        self.assertEqual(media_path.read_bytes(), b"correct-image")

    def test_full_ignores_corrupt_or_old_state_and_rebuilds(self):
        self.set_page(page(message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "first")))
        self.run_sync()
        Path(sync.STATE).write_text("not json", encoding="utf-8")
        self.responses[self.page_url] = page(message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "second"))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.run_sync()
        self.assertIn("falling back to full sync", stderr.getvalue())
        self.assertEqual(json.loads(Path(sync.DATA).read_text())[0]["text"], "second")
        self.assertEqual(json.loads(Path(sync.STATE).read_text())["version"], 1)
        self.responses[self.page_url] = page(message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "third"))
        self.run_sync(full=True)
        self.assertEqual(json.loads(Path(sync.DATA).read_text())[0]["text"], "third")

    def test_dry_run_does_not_change_anything(self):
        self.set_page(page(message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "old")))
        self.run_sync()
        before = self.snapshot()
        self.responses[self.page_url] = page(message("fixture_channel", 2, "2026-12-02T00:00:00+00:00", "new"))
        result = self.run_sync(dry_run=True)
        self.assertTrue(result["data_changed"])
        self.assertEqual(before, self.snapshot())

    def test_dry_run_does_not_create_missing_directories(self):
        self.set_page(page(message("fixture_channel", 9, "2026-12-09T00:00:00+00:00", "new")))
        self.run_sync(dry_run=True)
        self.assertFalse(Path(sync.DATA).exists())
        self.assertFalse(Path(sync.MEDIA_DIR).exists())
        self.assertFalse(Path(sync.SITE_DIR).exists())

    def test_publish_failure_keeps_previous_site_and_data(self):
        self.set_page(page(message("fixture_channel", 1, "2026-12-01T00:00:00+00:00", "old")))
        self.run_sync()
        before = self.snapshot()
        self.responses[self.page_url] = page(message("fixture_channel", 2, "2026-12-02T00:00:00+00:00", "new"))
        old_publish = sync.publish_site
        def fail_publish(*_args, **_kwargs):
            raise sync.SyncError("publish fixture failure")
        sync.publish_site = fail_publish
        try:
            with self.assertRaises(sync.SyncError):
                self.run_sync()
        finally:
            sync.publish_site = old_publish
        self.assertEqual(before, self.snapshot())

    def test_media_failure_manifest_and_retry(self):
        url = "https://media.test/fail.jpg"
        self.responses[url] = [sync.SyncError("temporary media outage"), b"recovered"]
        self.set_page(page(message("fixture_channel", 8, "2026-12-08T00:00:00+00:00", "media", url)))
        with self.assertRaises(sync.SyncError):
            self.run_sync(retries=1)
        failures = json.loads(Path(sync.MEDIA_FAILURES).read_text())
        self.assertEqual(failures[0]["url"], url)
        self.assertEqual(json.loads(Path(sync.STATE).read_text())["failed_media"][0]["url"], url)
        self.run_sync(retries=1)
        self.assertEqual(json.loads(Path(sync.MEDIA_FAILURES).read_text()), [])

    def test_xss_escaping_and_valid_atom(self):
        text = '<script>alert("x")</script><img src=x onerror=alert(1)> &amp; <a href="javascript:alert(1)">bad</a>'
        self.set_page(page(message("fixture_channel", 7, "2026-12-07T00:00:00+00:00", text)))
        self.run_sync()
        index = Path(sync.SITE_DIR, "index.html").read_text()
        self.assertNotIn("<script>alert", index)
        self.assertNotIn("onerror=", index)
        self.assertNotIn('href="javascript:', index)
        ElementTree.parse(Path(sync.SITE_DIR, "feed.xml"))

    def test_malformed_page_is_rejected_without_empty_site(self):
        Path(sync.SITE_DIR).mkdir(parents=True)
        old = Path(sync.SITE_DIR, "index.html")
        old.write_text("old site", encoding="utf-8")
        self.responses[self.page_url] = "<html><body>unexpected response</body></html>"
        with self.assertRaises(sync.ParseError):
            self.run_sync()
        self.assertEqual(old.read_text(), "old site")

    def test_details_sitemap_atom_and_deleted_post(self):
        url = self.set_photo_post("hello &amp; world")
        self.run_sync()
        root = Path(sync.SITE_DIR)
        detail = root / "p/3/index.html"
        target = sync.SITE_URL + "p/3/"
        text = detail.read_text()
        self.assertIn('href="p/3/"', (root / "index.html").read_text())
        self.assertIn(f'rel="canonical" href="{target}"', text)
        self.assertIn('property="og:image"', text)
        self.assertIn('src="../../media/' + sync.stable_media_name(url), text)
        self.assertIn('moments/p', text)
        ld = text.split('<script type="application/ld+json">')[1].split("</script>")[0]
        self.assertEqual(json.loads(ld)["url"], target)
        feed = ElementTree.parse(root / "feed.xml")
        self.assertEqual(feed.find(".//{*}entry/{*}link").get("href"), target)
        self.assertIn(target, (root / "sitemap.xml").read_text())
        for path in (detail, root / "sitemap.xml"):
            original = path.read_bytes()
            path.write_bytes(b"x" * len(original))
            self.assertTrue(self.run_sync()["site_changed"])
            self.assertEqual(original, path.read_bytes())
        self.set_page(page(message(sync.CHANNEL, 5, "2026-12-05T00:00:00Z", "new")))
        self.run_sync()
        self.assertFalse(detail.parent.exists())
        self.assertNotIn(target, (root / "sitemap.xml").read_text())
        self.assertTrue((root / "p/5/index.html").is_file())

    def test_local_http_cli_retry_concurrency_and_warm_sync(self):
        lock = threading.Lock()
        state = {"pages": 0, "images": 0, "active": 0, "maximum": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path == "/history":
                    state["pages"] += 1
                    if state["pages"] < 3:
                        self.send_response(503)
                        self.end_headers()
                        return
                    content = history
                else:
                    with lock:
                        state["images"] += 1
                        state["active"] += 1
                        state["maximum"] = max(state["maximum"], state["active"])
                    time.sleep(0.02)
                    with lock:
                        state["active"] -= 1
                    content = b"image-bytes"
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            local = f"http://127.0.0.1:{server.server_port}"
            photos = [f"{local}/m{i}.jpg" for i in range(8)]
            history = page(*(message(sync.CHANNEL, i + 1, "2026-12-01T00:00:00Z", "图", url)
                             for i, url in enumerate(photos))).encode()
            routes = {self.page_url: local + "/history", **{url: url for url in photos}}
            sync.fetch = lambda url, **opts: self.old_fetch(routes[url], **opts)
            thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            try:
                args = ["--workers", "16", "--timeout", "2", "--retries", "3", "--backoff", "0"]
                self.assertEqual(sync.main(args), 0)
                self.assertEqual(state["pages"], 3)
                self.assertGreater(state["maximum"], 1)
                self.assertLessEqual(state["maximum"], 4)
                self.assertEqual(sync.main(args), 0)
                self.assertEqual(state["pages"], 4)
                self.assertEqual(state["images"], 8)
                self.assertEqual(len(sync.load_posts()), 8)
                for url in photos:
                    self.assertEqual(Path(sync.SITE_DIR, "media", sync.stable_media_name(url)).read_bytes(),
                                     b"image-bytes")
                sync.validate_site(sync.SITE_DIR, sync.load_posts().values())
            finally:
                server.shutdown()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()

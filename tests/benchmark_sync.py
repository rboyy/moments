"""Offline wall-clock benchmark. See README.md for fixtures and interpretation."""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import statistics
import tempfile
import time
from pathlib import Path


def fixtures(posts, photos, kib):
    """20 posts per page, newest page first. All responses are in memory."""
    messages = []
    images = {}
    for i in range(posts):
        tags = []
        for j in range(i, photos, posts):
            url = f"https://media.test/{j}.jpg"
            images[url] = j.to_bytes(4, "big") * (kib * 256)
            tags.append(f"""<a class="tgme_widget_message_photo_wrap"
                style="background-image:url('{url}')"></a>""")
        messages.append(
            f'<div class="tgme_widget_message" data-post="fixture_channel/{i+1}">'
            f'<time datetime="2026-01-01T00:00:00+00:00"></time>'
            f'<div class="tgme_widget_message_text"><b>{i+1}</b> 测试 &amp; original</div>'
            + "".join(tags) + "</div>"
        )
    pages = {}
    url = "https://t.me/s/fixture_channel"
    for end in range(posts, 0, -20):
        start = max(0, end - 20)
        more = f'<a class="tme_messages_more" data-before="{start+1}"></a>' if start else ""
        pages[url] = ('<html><div class="tgme_channel_history">' +
                      "".join(messages[start:end]) + more + "</div></html>")
        url = f"https://t.me/s/fixture_channel?before={start+1}"
    return pages, images


def instrument(module):
    """One separate diagnostic run, charging nested calls to the innermost phase."""
    phases = {
        "fetch": ["fetch"],
        "cache": ["load_cache", "check_cache", "save_cache", "write_cache"],
        "parse": ["parse_page", "parse_block", "next_cursor", "merge_captions"],
        "hash": ["file_sha256", "post_hash"],
        "media": ["prepare_media", "cleanup_media"],
        "render": ["render", "validate_site", "directories_equal", "publish_site"],
    }
    elapsed = dict.fromkeys(phases, 0.0)
    counts = {}
    stack = []

    def wrap(func, phase, name):
        def timed(*args, **kwargs):
            counts[name] = counts.get(name, 0) + 1
            stack.append(0.0)
            start = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                duration = time.perf_counter() - start
                elapsed[phase] += duration - stack.pop()
                if stack:
                    stack[-1] += duration
        return timed

    for phase, names in phases.items():
        for name in names:
            if hasattr(module, name):
                setattr(module, name, wrap(getattr(module, name), phase, name))
    return elapsed, counts


def benchmark(args, root, implementation):
    spec = importlib.util.spec_from_file_location("measured_sync", implementation)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.HERE = str(root)
    module.DATA = str(root / "data/posts.json")
    module.STATE = str(root / "data/sync-state.json")
    module.MEDIA_FAILURES = str(root / "data/media-failures.json")
    module.MEDIA_DIR = str(root / "media")
    module.SITE_DIR = str(root / "site")
    module.CHANNEL = "fixture_channel"
    module.CHANNEL_URL = "https://t.me/fixture_channel"
    original, images = fixtures(args.posts, args.photos, args.kib)
    edited = dict(original)
    oldest = next(reversed(edited))
    if args.case == "edit":
        edited[oldest] = edited[oldest].replace("original", "edited", 1)
    elif args.case == "views":
        views = '<span class="tgme_widget_message_views">1</span>'
        original[oldest] = original[oldest].replace("</time>", "</time>" + views, 1)
        edited[oldest] = original[oldest].replace(views, views.replace(">1<", ">2<"), 1)
    pages = original
    calls = []

    def fake_fetch(url, binary=False, **kwargs):
        if binary:
            return images[url]
        calls.append(url)
        return pages[url]

    module.fetch = fake_fetch
    with contextlib.redirect_stdout(io.StringIO()):
        module.sync()  # Prime the on-disk state and site outside the measurements.
        samples = []
        for i in range(args.repeat + 1):
            pages = original if i % 2 else edited
            if args.case in ("rebuild", "checkout"):
                shutil.rmtree(module.SITE_DIR)
            if args.case == "checkout":
                (root / ".sync-cache").unlink(missing_ok=True)
            if i == args.repeat:
                phases, counts = instrument(module)
            calls.clear()
            start = time.perf_counter()
            # Only the extra breakdown run is serial. This keeps overlapping work
            # from being counted twice and leaves the wall-clock samples untouched.
            result = module.sync(workers=1) if i == args.repeat else module.sync()
            duration = time.perf_counter() - start
            if (calls != list(pages) or result["posts"] != args.posts or not result["complete"]
                    or result["downloaded_media"] or result["site_changed"] != (args.case in ("edit", "rebuild", "checkout"))
                    or result["data_changed"] != (args.case == "edit")
                    or result["state_changed"] != (args.case == "edit")):
                raise RuntimeError(f"unexpected sync result: {result}")
            samples.append(duration)
    diagnostic = samples.pop()
    phases["other"] = diagnostic - sum(phases.values())
    counts, phases = counts.copy(), phases.copy()
    posts = module.load_posts()
    module.validate_site(module.SITE_DIR, posts.values())
    if ("edited" in posts[1]["text"]) != (args.case == "edit" and pages is edited):
        raise RuntimeError("oldest post differs from the final fixture")
    state = module.load_state()
    state.pop("last_sync")
    digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode())
    for path in [Path(module.DATA), *sorted(Path(module.SITE_DIR).rglob("*"))]:
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    for url, image in images.items():
        rel = state["media"][url]
        if (root / rel).read_bytes() != image or (root / "site" / rel).read_bytes() != image:
            raise RuntimeError("media differs from the fixture")
    return {
        "case": args.case, "posts": args.posts, "pages": len(pages), "images": args.photos,
        "KiB_each": args.kib, "repeat": args.repeat, "output_sha256": digest.hexdigest(),
        "median_ms": round(statistics.median(samples) * 1000, 5),
        "diagnostic_ms": {name: round(t * 1000, 5) for name, t in phases.items()},
        "diagnostic_calls": counts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--implementation", type=Path, default=Path(__file__).resolve().parents[1] / "sync.py")
    parser.add_argument("--baseline", type=Path, help="also measure this local sync.py and compare outputs")
    parser.add_argument("--case", choices=["unchanged", "views", "edit", "rebuild", "checkout"], default="unchanged")
    parser.add_argument("--posts", type=int, default=100)
    parser.add_argument("--photos", type=int, default=100)
    parser.add_argument("--kib", type=int, default=256)
    parser.add_argument("--repeat", type=int, default=9)
    parser.add_argument("--temp-dir", type=Path)
    args = parser.parse_args()
    if not 1 <= args.posts <= 4000 or args.photos < 0 or args.kib < 1 or args.repeat < 1:
        parser.error("require 1..4000 posts, nonnegative photos, positive kib and repeat")
    def measure(implementation):
        with tempfile.TemporaryDirectory(dir=args.temp_dir) as directory:
            return benchmark(args, Path(directory), implementation)

    baseline = measure(args.baseline) if args.baseline else None
    result = measure(args.implementation)
    if baseline:
        if result["output_sha256"] != baseline["output_sha256"]:
            raise RuntimeError("data, stable state or site differs from baseline")
        result["baseline"] = baseline
        result["speedup"] = round(baseline["median_ms"] / result["median_ms"], 2)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()

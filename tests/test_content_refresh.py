import argparse
import asyncio
import datetime
import json
from pathlib import Path

from bs4 import BeautifulSoup

import lj_archiver

TODAY = datetime.date.today()
RECENT_DATE = TODAY - datetime.timedelta(days=10)
OLD_DATE = TODAY - datetime.timedelta(days=400)
SENTINEL_CHECKED = "2000-01-01T00:00:00+00:00"


def _entry_html(text):
    return f'<html><body><div class="entry-text">{text}</div></body></html>'


def _post(pid, day, title="T"):
    return {
        "url": f"https://alice.livejournal.com/{pid}.html",
        "date": day.isoformat(),
        "time": "10:00",
        "title": title,
    }


# -- fingerprint units ------------------------------------------------------


def test_fingerprint_whitespace_only_difference_same():
    a = lj_archiver.calculate_content_fingerprint(
        {"html": "<p>a  b\n\tc</p>  ", "comments": " x\t y "})
    b = lj_archiver.calculate_content_fingerprint(
        {"html": "<p>a b c</p>", "comments": "x y"})
    assert a == b


def test_fingerprint_image_order_matters():
    base = {"html": "<p>x</p>"}
    first = lj_archiver.calculate_content_fingerprint(
        {**base, "images": ["https://e/1.jpg", "https://e/2.jpg"]})
    second = lj_archiver.calculate_content_fingerprint(
        {**base, "images": ["https://e/2.jpg", "https://e/1.jpg"]})
    assert first != second


def test_fingerprint_missing_keys_use_defaults():
    empty = lj_archiver.calculate_content_fingerprint({})
    explicit = lj_archiver.calculate_content_fingerprint({
        "html": "", "comments": "", "title": "", "date": "",
        "time": "", "tags": "", "security": "", "images": [],
    })
    assert empty == explicit
    assert len(empty) == 64
    odd = lj_archiver.calculate_content_fingerprint(
        {"title": 123, "images": None, "html": None})
    assert isinstance(odd, str) and len(odd) == 64


# -- fake browser ------------------------------------------------------------


class _Response:
    def __init__(self, status):
        self.status = status


class FakePage:
    def __init__(self, spec):
        self._spec = spec
        self.goto_urls = []
        self.pdf_calls = []
        self.closed = False
        self._html = _entry_html("hello")

    async def goto(self, url, **kwargs):
        self.goto_urls.append(url)
        entry = self._spec.get(url, {})
        if "raises" in entry:
            raise entry["raises"]
        self._html = entry.get("html", _entry_html("hello"))
        if "status" in entry:
            return _Response(entry["status"])
        return None

    async def content(self):
        return self._html

    async def wait_for_timeout(self, ms):
        pass

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        Path(path).write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    async def close(self):
        self.closed = True


class _FakeContext:
    def __init__(self, state):
        self._state = state

    async def route(self, pattern, handler):
        pass

    async def route_web_socket(self, pattern, handler):
        pass

    async def new_page(self):
        page = FakePage(self._state["spec"])
        self._state["pages"].append(page)
        return page

    async def close(self):
        pass


class _FakeBrowser:
    def __init__(self, state):
        self._state = state

    async def new_context(self, **kwargs):
        return _FakeContext(self._state)

    async def close(self):
        pass


class _FakeChromium:
    def __init__(self, state):
        self._state = state

    async def launch(self, **kwargs):
        return _FakeBrowser(self._state)


class _FakePW:
    def __init__(self, state):
        self.chromium = _FakeChromium(state)


class _AsyncCM:
    def __init__(self, state):
        self._state = state

    async def __aenter__(self):
        return _FakePW(self._state)

    async def __aexit__(self, *a):
        return False


async def _fake_login(*args, **kwargs):
    return True


def _capture_fp(post, page_html):
    soup = BeautifulSoup(page_html, "html.parser")
    entry = soup.select_one("div.entry-text")
    return lj_archiver.calculate_content_fingerprint({
        "html": str(entry), "comments": "", "title": post["title"],
        "date": post["date"], "time": post["time"], "tags": "",
        "security": "", "images": [],
    })


def _paths_for(tmp_path, post, posts):
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(p) for p in posts]
    return lj_archiver._post_paths(tmp_path, post, cp)


def _seed_complete(tmp_path, post, posts, fingerprint):
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": "<p>seed</p>", "fingerprint": fingerprint,
            "last_checked_at": SENTINEL_CHECKED, "source_status": "ok",
        }, [])
    paths = _paths_for(tmp_path, post, posts)
    paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_pdf_path"].write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_md_path"].write_text("old-md-content\n", encoding="utf-8")
    (paths["md_post_dir"] / "images").mkdir(parents=True, exist_ok=True)
    return paths


def _db_post(tmp_path, post):
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(tmp_path, year, create=False) as store:
        return store.get_post(post["url"])


def _setup_run(tmp_path, monkeypatch, posts, state):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(p) for p in posts]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")

    async def fake_collect(page, base_url, checkpoint, cpath, username,
                           start_year, end_year, **kwargs):
        return [dict(p) for p in posts]

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)
    monkeypatch.setattr(
        lj_archiver, "async_playwright", lambda: _AsyncCM(state))
    monkeypatch.setattr(lj_archiver, "login", _fake_login)

    def fake_build(base_dir, username, year, expected):
        return {"year": year, "status": "SUCCESS",
                "chapters": len(expected), "images_embedded": 0,
                "images_unavailable": 0, "path": None, "error": None}

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)


def _args(tmp_path, posts, **overrides):
    years = [int(p["date"][:4]) for p in posts]
    ns = argparse.Namespace(
        output=str(tmp_path), verbose=False,
        start_year=min(years), end_year=max(years),
        pdf=True, md=True, epub=True, warc=False, pdfa=False,
        read_only=False, headless=True,
        username="alice", password="secret",
        refresh_months=2, rescan=None,
        refresh_posts_days=0, refresh_posts_all=False, strict=False,
    )
    for key, value in overrides.items():
        setattr(ns, key, value)
    return ns


def _pages_for(state, url):
    return [p for p in state["pages"] if url in p.goto_urls]


def _pdf_calls_for(state, url):
    return sum(len(p.pdf_calls) for p in _pages_for(state, url))


def _log_text(tmp_path):
    log_dir = tmp_path / "logs"
    if not log_dir.is_dir():
        return ""
    return "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in sorted(log_dir.glob("*.log")))


def _run(tmp_path, posts, **overrides):
    return asyncio.run(lj_archiver.run(_args(tmp_path, posts, **overrides)))


# -- T9: default run never opens a complete post ------------------------------


def test_default_run_does_not_open_complete_post(tmp_path, monkeypatch):
    post = _post(101, RECENT_DATE)
    state = {"spec": {post["url"]: {"html": _entry_html("EDITED")}},
             "pages": []}
    _seed_complete(tmp_path, post, [post],
                   _capture_fp(post, _entry_html("hello")))
    _setup_run(tmp_path, monkeypatch, [post], state)

    assert _run(tmp_path, [post]) == 0
    assert _pages_for(state, post["url"]) == []


def test_run_without_refresh_attrs_defaults_off(tmp_path, monkeypatch):
    post = _post(101, RECENT_DATE)
    state = {"spec": {post["url"]: {"html": _entry_html("EDITED")}},
             "pages": []}
    _seed_complete(tmp_path, post, [post],
                   _capture_fp(post, _entry_html("hello")))
    _setup_run(tmp_path, monkeypatch, [post], state)
    args = _args(tmp_path, [post])
    del args.refresh_posts_days
    del args.refresh_posts_all
    del args.strict

    assert asyncio.run(lj_archiver.run(args)) == 0
    assert _pages_for(state, post["url"]) == []


# -- T10: changed post in window regenerated, unchanged post untouched --------


def test_refresh_days_changed_regenerated_unchanged_not(
        tmp_path, monkeypatch):
    changed = _post(102, RECENT_DATE, "Changed")
    same = _post(103, RECENT_DATE, "Same")
    posts = [changed, same]
    old_html = _entry_html("hello")
    new_html = _entry_html("hello EDITED")
    state = {"spec": {changed["url"]: {"html": new_html},
                      same["url"]: {"html": old_html}},
             "pages": []}
    old_fp = _capture_fp(changed, old_html)
    same_fp = _capture_fp(same, old_html)
    changed_paths = _seed_complete(tmp_path, changed, posts, old_fp)
    same_paths = _seed_complete(tmp_path, same, posts, same_fp)
    same_pdf_mtime = same_paths["post_pdf_path"].stat().st_mtime_ns
    same_md_mtime = same_paths["post_md_path"].stat().st_mtime_ns
    _setup_run(tmp_path, monkeypatch, posts, state)

    assert _run(tmp_path, posts, refresh_posts_days=90) == 0

    # Changed post: PDF regenerated, MD rewritten, fingerprint updated.
    assert _pdf_calls_for(state, changed["url"]) >= 1
    assert "EDITED" in changed_paths["post_md_path"].read_text(
        encoding="utf-8")
    db_changed = _db_post(tmp_path, changed)
    assert db_changed["fingerprint"] == _capture_fp(changed, new_html)
    assert db_changed["fingerprint"] != old_fp
    assert "EDITED" in db_changed["html"]

    # Unchanged post in the window: page opened once for the check, but
    # no PDF regenerated and files untouched.
    assert _pages_for(state, same["url"])
    assert _pdf_calls_for(state, same["url"]) == 0
    assert same_paths["post_pdf_path"].read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
    assert (same_paths["post_pdf_path"].stat().st_mtime_ns
            == same_pdf_mtime)
    assert same_paths["post_md_path"].read_text(
        encoding="utf-8") == "old-md-content\n"
    assert (same_paths["post_md_path"].stat().st_mtime_ns
            == same_md_mtime)
    db_same = _db_post(tmp_path, same)
    assert db_same["fingerprint"] == same_fp
    assert db_same["last_checked_at"] != SENTINEL_CHECKED

    assert ("Content refresh: checked=2 unchanged=1 changed=1 "
            "failed=0 source_unavailable=0") in _log_text(tmp_path)


# -- T11: unchanged fingerprint -> files untouched, last_checked_at bumped ---


def test_refresh_unchanged_touches_only(tmp_path, monkeypatch):
    post = _post(104, RECENT_DATE)
    state = {"spec": {post["url"]: {"html": _entry_html("hello   \n world")}},
             "pages": []}
    fp = _capture_fp(post, _entry_html("hello world"))
    paths = _seed_complete(tmp_path, post, [post], fp)
    pdf_mtime = paths["post_pdf_path"].stat().st_mtime_ns
    md_mtime = paths["post_md_path"].stat().st_mtime_ns
    _setup_run(tmp_path, monkeypatch, [post], state)

    assert _run(tmp_path, [post], refresh_posts_days=90) == 0

    assert paths["post_pdf_path"].read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
    assert paths["post_pdf_path"].stat().st_mtime_ns == pdf_mtime
    assert paths["post_md_path"].read_text(
        encoding="utf-8") == "old-md-content\n"
    assert paths["post_md_path"].stat().st_mtime_ns == md_mtime
    db = _db_post(tmp_path, post)
    assert db["fingerprint"] == fp
    assert db["last_checked_at"] != SENTINEL_CHECKED
    assert "unchanged=1" in _log_text(tmp_path)


# -- T12: old post skipped by days window, refreshed by --refresh-posts-all --


def test_old_post_skipped_by_days_refreshed_by_all(
        tmp_path, monkeypatch):
    post = _post(105, OLD_DATE, "Old")
    old_html = _entry_html("hello")
    new_html = _entry_html("hello EDITED")
    state = {"spec": {post["url"]: {"html": new_html}}, "pages": []}
    old_fp = _capture_fp(post, old_html)
    paths = _seed_complete(tmp_path, post, [post], old_fp)
    _setup_run(tmp_path, monkeypatch, [post], state)

    assert _run(tmp_path, [post], refresh_posts_days=90) == 0
    assert _pages_for(state, post["url"]) == []
    assert _db_post(tmp_path, post)["fingerprint"] == old_fp
    assert paths["post_md_path"].read_text(
        encoding="utf-8") == "old-md-content\n"

    assert _run(tmp_path, [post], refresh_posts_all=True) == 0
    assert _pages_for(state, post["url"])
    assert _pdf_calls_for(state, post["url"]) >= 1
    assert "EDITED" in paths["post_md_path"].read_text(encoding="utf-8")
    assert (_db_post(tmp_path, post)["fingerprint"]
            == _capture_fp(post, new_html))


# -- T13: refresh fetch failure keeps artifacts and fingerprint --------------


def test_refresh_fetch_failure_keeps_artifacts(tmp_path, monkeypatch):
    post = _post(106, RECENT_DATE)
    state = {"spec": {post["url"]: {"raises": RuntimeError("nav failed")}},
             "pages": []}
    fp = _capture_fp(post, _entry_html("hello"))
    paths = _seed_complete(tmp_path, post, [post], fp)
    _setup_run(tmp_path, monkeypatch, [post], state)

    # The post was fully archived before, so a failed refresh probe
    # counts by pre-existing completeness: exit stays 0.
    assert _run(tmp_path, [post], refresh_posts_days=90) == 0

    assert paths["post_pdf_path"].read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
    assert paths["post_md_path"].read_text(
        encoding="utf-8") == "old-md-content\n"
    db = _db_post(tmp_path, post)
    assert db["fingerprint"] == fp
    assert db["last_checked_at"] == SENTINEL_CHECKED
    assert ("Content refresh: checked=1 unchanged=0 changed=0 "
            "failed=1 source_unavailable=0") in _log_text(tmp_path)
    saved = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))
    failed_urls = [
        e if isinstance(e, str) else e.get("url")
        for e in saved.get("failed", [])
    ]
    assert post["url"] in failed_urls


def test_refresh_404_marks_source_unavailable(tmp_path, monkeypatch):
    post = _post(107, RECENT_DATE)
    state = {"spec": {post["url"]: {"status": 404}}, "pages": []}
    fp = _capture_fp(post, _entry_html("hello"))
    paths = _seed_complete(tmp_path, post, [post], fp)
    _setup_run(tmp_path, monkeypatch, [post], state)

    assert _run(tmp_path, [post], refresh_posts_days=90) == 0

    assert paths["post_pdf_path"].read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
    db = _db_post(tmp_path, post)
    assert db["fingerprint"] == fp
    assert db["source_status"] == "unavailable"
    assert ("Content refresh: checked=1 unchanged=0 changed=0 "
            "failed=1 source_unavailable=1") in _log_text(tmp_path)


def test_refresh_strict_stops_at_first_failure(tmp_path, monkeypatch):
    bad = _post(108, RECENT_DATE, "Bad")
    later = _post(109, RECENT_DATE, "Later")
    posts = [bad, later]
    state = {"spec": {bad["url"]: {"raises": RuntimeError("nav failed")},
                      later["url"]: {"html": _entry_html("hello")}},
             "pages": []}
    # Only the bad post is seeded complete; "later" starts unarchived
    # so processing it would create its PDF.
    _seed_complete(tmp_path, bad, posts,
                   _capture_fp(bad, _entry_html("hello")))
    later_paths = _paths_for(tmp_path, later, posts)
    _setup_run(tmp_path, monkeypatch, posts, state)

    assert _run(tmp_path, posts, refresh_posts_days=90, strict=True) == 1
    assert _pages_for(state, bad["url"])
    assert _pages_for(state, later["url"]) == []
    assert not later_paths["post_pdf_path"].exists()


def test_refresh_changed_post_marks_epub_year_for_rebuild(
        tmp_path, monkeypatch):
    # Real archive_post: an edited post changes its fingerprint and
    # upserts a new source revision, so run() must rebuild the book
    # even though the previous book still validates.
    post = _post(110, RECENT_DATE, "ChangedStub")
    _seed_complete(tmp_path, post, [post],
                   _capture_fp(post, _entry_html("hello")))
    year = int(post["date"][:4])
    pid = lj_archiver.epub_entry_id(
        post["url"], post["title"], f"{post['date']} {post['time']}")
    real_build = lj_archiver.build_year_epub
    report = real_build(tmp_path, "alice", year, [pid])
    assert report["status"] == "SUCCESS"
    state = {"spec": {post["url"]: {"html": _entry_html("EDITED")}},
             "pages": []}
    _setup_run(tmp_path, monkeypatch, [post], state)
    built = []

    def counting_build(base_dir, username, build_year, expected):
        built.append(build_year)
        return real_build(base_dir, username, build_year, expected)

    monkeypatch.setattr(lj_archiver, "build_year_epub", counting_build)
    assert _run(tmp_path, [post], refresh_posts_days=90) == 0
    assert built == [year]


# -- M3a: stale disabled formats + M5: failed due month ------------------------

def _add_pdf_done(tmp_path, url):
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    saved = json.loads(cp_path.read_text(encoding="utf-8"))
    saved["pdf_done"] = [url]
    cp_path.write_text(json.dumps(saved), encoding="utf-8")


def test_refresh_changed_disabled_pdf_reports_stale_not_requested(
        tmp_path, monkeypatch):
    post = _post(111, RECENT_DATE, "StalePdf")
    state = {"spec": {post["url"]: {"html": _entry_html("EDITED")}},
             "pages": []}
    paths = _seed_complete(tmp_path, post, [post],
                           _capture_fp(post, _entry_html("hello")))
    _setup_run(tmp_path, monkeypatch, [post], state)
    _add_pdf_done(tmp_path, post["url"])

    code = _run(tmp_path, [post], refresh_posts_days=90,
                pdf=False, md=True, epub=False)
    assert code == 0
    assert "EDITED" in paths["post_md_path"].read_text(
        encoding="utf-8")
    assert "Stale (not requested): 1 posts" in _log_text(tmp_path)


def test_refresh_unchanged_disabled_pdf_no_stale_line(
        tmp_path, monkeypatch):
    post = _post(112, RECENT_DATE, "SamePdf")
    state = {"spec": {post["url"]: {"html": _entry_html("hello")}},
             "pages": []}
    _seed_complete(tmp_path, post, [post],
                   _capture_fp(post, _entry_html("hello")))
    _setup_run(tmp_path, monkeypatch, [post], state)
    _add_pdf_done(tmp_path, post["url"])

    code = _run(tmp_path, [post], refresh_posts_days=90,
                pdf=False, md=True, epub=False)
    assert code == 0
    assert "Stale (not requested)" not in _log_text(tmp_path)


def test_run_failed_due_month_exit1_despite_posts_ok(
        tmp_path, monkeypatch):
    post = _post(113, TODAY.replace(day=1), "MonthFail")
    month_key = f"{TODAY.year}-{TODAY.month:02d}"
    cal_url = f"https://livejournal.com/alice/{month_key.replace('-', '/')}/"
    state = {"spec": {cal_url: {"status": 500}}, "pages": []}
    _seed_complete(tmp_path, post, [post],
                   _capture_fp(post, _entry_html("hello")))
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(post)]
    for month in range(1, TODAY.month):
        lj_archiver.merge_month_posts(
            cp, f"{TODAY.year}-{month:02d}", [], SENTINEL_CHECKED)
    ident = lj_archiver.post_identity_key(post)
    cp["months"][month_key] = {
        "known_posts": {ident: {**post, "post_id": ident}},
        "last_success": None, "last_attempt": None}
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    monkeypatch.setattr(
        lj_archiver, "async_playwright", lambda: _AsyncCM(state))
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(lj_archiver, "build_year_epub",
                        lambda *a, **k: {
                            "year": TODAY.year, "status": "SUCCESS",
                            "chapters": 1, "images_embedded": 0,
                            "images_unavailable": 0, "path": None,
                            "error": None})
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)

    assert _run(tmp_path, [post], refresh_months=0) == 1
    text = _log_text(tmp_path)
    assert f"Months failed: 1 ({month_key})" in text
    assert "Fully archived: 1" in text

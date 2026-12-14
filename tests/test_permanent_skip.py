"""Issue #9 item 1: normal runs must not reopen permanently-gone posts.

A never-archived post whose page 404s gets a permanent ledger record;
subsequent normal runs skip the visit entirely (own summary bucket, no
exit-1), while recovery keeps its existing --retry-permanent gating.
"""
import argparse
import asyncio
import datetime
import json
from pathlib import Path

import lj_archiver

TODAY = datetime.date.today()
RECENT_DATE = TODAY - datetime.timedelta(days=10)
SENTINEL_CHECKED = "2000-01-01T00:00:00+00:00"
NOW = "2026-01-01T00:00:00+00:00"


def _entry_html(text):
    return f'<html><body><div class="entry-text">{text}</div></body></html>'


def _post(pid, day, title="T"):
    return {
        "url": f"https://alice.livejournal.com/{pid}.html",
        "date": day.isoformat(),
        "time": "10:00",
        "title": title,
    }


def _pid(post):
    return lj_archiver.post_identity_key(post)


# -- run()-level fake browser (modelled on test_content_refresh) ----------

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


def _run(tmp_path, posts, **overrides):
    return asyncio.run(lj_archiver.run(_args(tmp_path, posts, **overrides)))


def _pages_for(state, url):
    return [p for p in state["pages"] if url in p.goto_urls]


def _log_text(tmp_path):
    log_dir = tmp_path / "logs"
    if not log_dir.is_dir():
        return ""
    return "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in sorted(log_dir.glob("*.log")))


def _saved_cp(tmp_path):
    return json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))


def _seed_complete_unavailable(tmp_path, post):
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": "<p>seed</p>",
            "last_checked_at": SENTINEL_CHECKED,
            "source_status": "unavailable",
        }, [])
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(post)]
    paths = lj_archiver._post_paths(tmp_path, post, cp)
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


# -- run-level: never-archived 404 post ------------------------------------

def test_normal_run_second_run_skips_never_archived_404_post(
        tmp_path, monkeypatch):
    post = _post(201, RECENT_DATE)
    state = {"spec": {post["url"]: {"status": 404}}, "pages": []}
    _setup_run(tmp_path, monkeypatch, [post], state)

    # Run 1: page opened, permanent failures recorded, exit 1.
    assert _run(tmp_path, [post]) == 1
    assert _pages_for(state, post["url"])
    run1_log = _log_text(tmp_path)
    assert "Permanent gaps:" not in run1_log
    saved = _saved_cp(tmp_path)
    fmts = saved["post_failures"][_pid(post)]["formats"]
    assert fmts
    for fmt_rec in fmts.values():
        assert fmt_rec["kind"] == "permanent"
        assert fmt_rec["attempts"] == 1

    # Run 2: same checkpoint/files -> page never opened again, attempts
    # unchanged, exit 0, permanent-gap summary line present.
    state["pages"] = []
    assert _run(tmp_path, [post]) == 0
    assert _pages_for(state, post["url"]) == []
    saved2 = _saved_cp(tmp_path)
    fmts2 = saved2["post_failures"][_pid(post)]["formats"]
    for fmt_rec in fmts2.values():
        assert fmt_rec["attempts"] == 1
    log_text = _log_text(tmp_path)
    assert "Permanent gaps: 1 posts (gone, not retried)" in log_text
    assert "Posts discovered: 1" in log_text
    assert "Fully archived: 0" in log_text
    assert "Partially archived: 0" in log_text


def test_refresh_unavailable_complete_post_not_probed_no_gap(
        tmp_path, monkeypatch):
    post = _post(202, RECENT_DATE)
    state = {"spec": {post["url"]: {"status": 404}}, "pages": []}
    _seed_complete_unavailable(tmp_path, post)
    _setup_run(tmp_path, monkeypatch, [post], state)

    assert _run(tmp_path, [post], refresh_posts_days=90) == 0

    assert _pages_for(state, post["url"]) == []
    db = _db_post(tmp_path, post)
    assert db["source_status"] == "unavailable"
    assert db["last_checked_at"] == SENTINEL_CHECKED
    log_text = _log_text(tmp_path)
    assert "Permanent gaps:" not in log_text
    assert "Fully archived: 1" in log_text


# -- archive_post-level fakes ----------------------------------------------

class _Resp:
    def __init__(self, status):
        self.status = status


class FakePagePost:
    def __init__(self, html=None, status=None):
        self._html = html if html is not None else _entry_html("hello")
        self._status = status
        self.goto_calls = 0
        self.pdf_calls = []
        self.closed = False
        self.url = "about:blank"
        self.elements = []

    async def goto(self, url, **kwargs):
        self.goto_calls += 1
        self.url = url
        if self._status is not None:
            return _Resp(self._status)
        return None

    async def content(self):
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def evaluate(self, script):
        return 1000

    async def query_selector_all(self, selector):
        return list(self.elements)

    async def go_back(self):
        pass

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        Path(path).write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    async def close(self):
        self.closed = True


class FakeContextPost:
    def __init__(self, page_factory=None):
        self._page_factory = page_factory or FakePagePost
        self.pages = []

    async def new_page(self):
        page = self._page_factory()
        self.pages.append(page)
        return page


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


async def _embed_stub(soup, md_post_dir, date_str, write_files=True,
                      post_url=""):
    if write_files:
        (Path(md_post_dir) / "images").mkdir(
            parents=True, exist_ok=True)
    return (0, [])


def _run_archive(ctx, cp, base_dir, post, **flags):
    kwargs = {"pdf": False, "md": False, "epub": False, "warc": False,
              "pdfa": False, "read_only": False}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        ctx, dict(post), base_dir, cp, pbar=StubPBar(), **kwargs))


def _seed_permanent(cp, post, fmt):
    lj_archiver.record_format_failure(
        cp, _pid(post), post["url"], fmt, "HTTP 404 (source unavailable)",
        kind="permanent", now=NOW)


def test_archive_post_permanent_skip_no_page_no_attempt_increment(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post(203, RECENT_DATE)
    cp = lj_archiver._empty_checkpoint()
    _seed_permanent(cp, post, "md")
    ctx = FakeContextPost(lambda: FakePagePost(status=404))

    result = _run_archive(ctx, cp, tmp_path, post, md=True,
                          allow_permanent_skip=True)

    assert result.get("_permanent_skip") is True
    assert result.get("md") == "failed"
    assert not lj_archiver._post_fully_archived(result)
    assert ctx.pages == []  # no page created, goto never called
    rec = cp["post_failures"][_pid(post)]
    assert rec["formats"]["md"]["attempts"] == 1
    assert not list(tmp_path.rglob("*.md"))


def test_archive_post_permanent_skip_off_by_default(
        tmp_path, monkeypatch):
    # Recovery callers keep the default: the page is opened as before.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post(204, RECENT_DATE)
    cp = lj_archiver._empty_checkpoint()
    _seed_permanent(cp, post, "md")
    ctx = FakeContextPost(lambda: FakePagePost(status=404))

    result = _run_archive(ctx, cp, tmp_path, post, md=True)

    assert not result.get("_permanent_skip")
    assert ctx.pages and ctx.pages[0].goto_calls >= 1
    rec = cp["post_failures"][_pid(post)]
    assert rec["formats"]["md"]["attempts"] == 2


def test_mixed_ledger_not_skipped_transient_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post(205, RECENT_DATE)
    cp = lj_archiver._empty_checkpoint()
    _seed_permanent(cp, post, "pdf")
    lj_archiver.record_format_failure(
        cp, _pid(post), post["url"], "md", "boom", now=NOW)  # transient
    ctx = FakeContextPost()

    result = _run_archive(ctx, cp, tmp_path, post, pdf=True, md=True,
                          allow_permanent_skip=True)

    assert not result.get("_permanent_skip")
    assert ctx.pages and ctx.pages[0].goto_calls >= 1
    assert lj_archiver._post_fully_archived(result)
    assert list(tmp_path.rglob("*.pdf"))
    assert list(tmp_path.rglob("*.md"))
    # Success clears both ledger records.
    assert not cp.get("post_failures")


def test_pending_db_revision_not_skipped_by_permanent_rule(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post(206, RECENT_DATE)
    cp = lj_archiver._empty_checkpoint()
    _seed_permanent(cp, post, "md")
    year = int(post["date"][:4])
    epub_pid = lj_archiver.epub_entry_id(
        post["url"], post["title"], f"{post['date']} {post['time']}")
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": "<p>main</p>", "fingerprint": "old-fp",
        }, [])
        store.upsert_pending_revision(
            epub_pid, "<p>pending</p>", "new-fp", NOW)
    ctx = FakeContextPost()

    result = _run_archive(ctx, cp, tmp_path, post, md=True,
                          allow_permanent_skip=True)

    # The pending path proceeds: the page opens per existing logic.
    assert not result.get("_permanent_skip")
    assert ctx.pages and ctx.pages[0].goto_calls >= 1


def test_pending_checkpoint_revision_not_skipped_by_permanent_rule(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post(207, RECENT_DATE)
    cp = lj_archiver._empty_checkpoint()
    _seed_permanent(cp, post, "pdf")
    cp["pending_revisions"] = {_pid(post): {
        "html": "<p>pending</p>", "fingerprint": "ckpt-fp",
        "captured_at": NOW, "url": post["url"]}}
    ctx = FakeContextPost()

    result = _run_archive(ctx, cp, tmp_path, post, pdf=True,
                          allow_permanent_skip=True)

    assert not result.get("_permanent_skip")
    assert ctx.pages and ctx.pages[0].goto_calls >= 1
    # Existing pending flow (unchanged): the PDF is generated from the
    # new capture, but with a checkpoint pending present it counts
    # unsatisfied (manifest fingerprint != pending fingerprint).
    assert list(tmp_path.rglob("*.pdf"))
    assert result.get("pdf") == "failed"


def test_archive_post_refresh_unavailable_incomplete_gap(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post(208, RECENT_DATE)
    cp = lj_archiver._empty_checkpoint()
    _seed_permanent(cp, post, "md")
    _seed_permanent(cp, post, "epub")
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": "<p>seed</p>", "source_status": "unavailable",
            "last_checked_at": SENTINEL_CHECKED,
        }, [])
    ctx = FakeContextPost(lambda: FakePagePost(status=404))

    result = _run_archive(ctx, cp, tmp_path, post, md=True, epub=True,
                          refresh_post=True, allow_permanent_skip=True)

    assert result.get("_permanent_skip") is True
    assert ctx.pages == []
    db = _db_post(tmp_path, post)
    assert db["last_checked_at"] == SENTINEL_CHECKED
    for fmt in ("md", "epub"):
        rec = cp["post_failures"][_pid(post)]
        assert rec["formats"][fmt]["attempts"] == 1


def test_archive_post_refresh_unavailable_complete_skips_probe(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post(209, RECENT_DATE)
    cp = lj_archiver._empty_checkpoint()
    _seed_complete_unavailable(tmp_path, post)
    ctx = FakeContextPost(lambda: FakePagePost(status=404))

    result = _run_archive(ctx, cp, tmp_path, post, md=True, epub=True,
                          refresh_post=True, allow_permanent_skip=True)

    assert lj_archiver._post_fully_archived(result)
    assert not result.get("_permanent_skip")
    assert ctx.pages == []  # known-gone source: no probe visit
    db = _db_post(tmp_path, post)
    assert db["last_checked_at"] == SENTINEL_CHECKED


# -- FormatStats bucket ------------------------------------------------------

def test_format_stats_permanent_skip_bucket_and_summary():
    s = lj_archiver.FormatStats()
    s.posts_total = 2
    for fmt in ("pdf", "md"):
        s.set_total(fmt, 2)
    s.record_result({"pdf": "created", "md": "created"}, ["pdf", "md"])
    s.record_permanent_skip(
        {"pdf": "failed", "md": "failed", "_permanent_skip": True},
        ["pdf", "md"])

    assert s.permanent_gaps == 1
    assert s.rows["pdf"]["failed"] == 0
    assert s.rows["md"]["failed"] == 0
    s.assert_invariants()
    assert s.exit_ok() is True

    args = argparse.Namespace(pdf=True, md=True, epub=False,
                              warc=False, pdfa=False)
    text = "\n".join(lj_archiver.format_summary(s, [], "/tmp/arch", args))
    assert "Permanent gaps: 1 posts (gone, not retried)" in text


def test_format_summary_no_gap_line_when_zero():
    s = lj_archiver.FormatStats()
    s.posts_total = 1
    s.set_total("pdf", 1)
    s.record("pdf", "created")
    args = argparse.Namespace(pdf=True, md=False, epub=False,
                              warc=False, pdfa=False)
    text = "\n".join(lj_archiver.format_summary(s, [], "/tmp/arch", args))
    assert "Permanent gaps:" not in text

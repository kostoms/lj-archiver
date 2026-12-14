"""C2: --rescan merges calendars only; complete posts stay unopened."""
import asyncio
import json
import re
from datetime import date

import lj_archiver
from lj_archiver import (
    _empty_checkpoint,
    collect_due_months,
    merge_month_posts,
    month_keys_due,
)
from test_collect_posts import RoutingPage, _one_post_html
from test_run import _make_args

OLD_URL = "https://alice.livejournal.com/2020/01/15/1.html"
NEW_URL = "https://alice.livejournal.com/2020/01/16/2.html"
OLD_POST = {"url": OLD_URL, "date": "2020-01-15", "time": "09:05",
            "title": "Old post"}
POST_HTML = '<html><body><div class="entry-text">hello new</div></body></html>'
CALENDAR_HTML = f"""
<html><body>
<dt><a href="https://alice.livejournal.com/2020/01/15/">15</a></dt>
<dd class="viewsubjects">09:05:
<a href="{OLD_URL}">Old post</a></dd>
<dt><a href="https://alice.livejournal.com/2020/01/16/">16</a></dt>
<dd class="viewsubjects">10:05:
<a href="{NEW_URL}">Backdated post</a></dd>
</body></html>
"""
SEED_TS = "2020-02-01T00:00:00+00:00"


class _Resp:
    status = 200


class _Page:
    """Serves calendar HTML for month URLs, post HTML for post URLs."""

    def __init__(self, recorder):
        self.recorder = recorder
        self._url = ""

    async def goto(self, url, **kwargs):
        self.recorder.append(url)
        self._url = url
        return _Resp()

    async def content(self):
        if re.search(r"/alice/2020/\d\d/$", self._url):
            return CALENDAR_HTML
        if self._url in (OLD_URL, NEW_URL):
            return POST_HTML
        return "<html><body></body></html>"

    async def wait_for_timeout(self, ms):
        pass

    async def close(self):
        pass


class _Context:
    def __init__(self, recorder):
        self.recorder = recorder

    async def route(self, pattern, handler):
        pass

    async def route_web_socket(self, pattern, handler):
        pass

    async def new_page(self):
        return _Page(self.recorder)

    async def close(self):
        pass


class _Browser:
    def __init__(self, recorder):
        self.recorder = recorder

    async def new_context(self, **kwargs):
        return _Context(self.recorder)

    async def close(self):
        pass


class _Chromium:
    def __init__(self, recorder):
        self.recorder = recorder

    async def launch(self, **kwargs):
        return _Browser(self.recorder)


class _PW:
    def __init__(self, recorder):
        self.chromium = _Chromium(recorder)


class _AsyncCM:
    def __init__(self, recorder):
        self.recorder = recorder

    async def __aenter__(self):
        return _PW(self.recorder)

    async def __aexit__(self, *exc):
        return False


async def _fake_login(*args, **kwargs):
    return True


async def _embed_stub(soup, md_post_dir, date_str, write_files=True,
                      post_url=""):
    return (0, [])


def _seeded_checkpoint(tmp_path):
    cp = _empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    merge_month_posts(cp, "2020-01", [dict(OLD_POST)], SEED_TS)
    for month in range(2, 13):
        merge_month_posts(cp, f"2020-{month:02d}", [], SEED_TS)
    cp["posts"] = [dict(OLD_POST)]
    cp["epub_data"] = []
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post(
            {"url": OLD_URL, "title": "Old post",
             "date": "2020-01-15 09:05", "html": "<p>old</p>"}, [])
    return cp


def test_rescan_merges_without_reopening_complete_post(
        tmp_path, monkeypatch):
    _seeded_checkpoint(tmp_path)
    recorder = []
    monkeypatch.setattr(
        lj_archiver, "async_playwright", lambda: _AsyncCM(recorder))
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    monkeypatch.setattr(
        lj_archiver, "build_year_epub",
        lambda base_dir, username, year, expected: {
            "year": year, "status": "SUCCESS",
            "chapters": len(expected), "images_embedded": 0,
            "images_unavailable": 0, "path": None, "error": None,
        })
    args = _make_args(tmp_path)
    args.rescan = "all"
    args.refresh_months = 0
    # Real archive_post + real collect_due_months: only the login,
    # image embed, and EPUB book build are stubbed.
    assert asyncio.run(lj_archiver.run(args)) == 0
    calendars = [u for u in recorder
                 if re.search(r"/alice/2020/\d\d/$", u)]
    assert "https://livejournal.com/alice/2020/01/" in calendars
    assert len(calendars) == 12
    assert OLD_URL not in recorder
    assert recorder.count(NEW_URL) == 1
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        assert store.get_post(OLD_URL) is not None
        assert store.get_post(NEW_URL) is not None
    saved = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text("utf-8"))
    assert {OLD_URL, NEW_URL} <= {p["url"] for p in saved["posts"]}


def test_rescan_year_outside_selected_range_fetches_nothing(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    for month in range(1, 13):
        merge_month_posts(cp, f"2025-{month:02d}", [], SEED_TS)
    today = date(2026, 6, 15)
    assert month_keys_due(
        cp, 2025, 2025, today, refresh_months=0, rescan="2024") == []
    assert len(month_keys_due(
        cp, 2025, 2025, today, refresh_months=0, rescan="2025")) == 12
    page = RoutingPage({(2024, m): _one_post_html(2024, m)
                        for m in range(1, 13)})
    posts = asyncio.run(collect_due_months(
        page, "https://example.livejournal.com", cp, tmp_path, "alice",
        2025, 2025, today=today, refresh_months=0, rescan="2024"))
    assert page.goto_calls == []
    assert posts == []

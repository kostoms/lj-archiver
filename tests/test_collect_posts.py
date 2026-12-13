import asyncio
import datetime
import re

import pytest

import lj_archiver
from lj_archiver import collect_posts, collection_months, parse_month_page


# Synthetic calendar HTML resembling LJ month pages only in the selectors
# used by the parser: <dt> day link followed by <dd class="viewsubjects">
# containing "HH:MM:" times and <a href="...html">title</a> links.

IDENTICAL_TITLE_HTML = """
<html><body>
<dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
<dd class="viewsubjects">
14:30: <a href="http://example.livejournal.com/2020/03/15/1.html">Same Title</a>
18:45: <a href="https://example.livejournal.com/2020/03/15/2.html">Same Title</a>
</dd>
</body></html>
"""


def test_parse_identical_link_text_gets_own_time():
    # Regression for parts.index(part): second link has identical link
    # text to the first but is preceded by a different time.
    posts = parse_month_page(IDENTICAL_TITLE_HTML, 2020, 3)
    assert len(posts) == 2
    by_url = {p["url"]: p for p in posts}
    assert by_url["https://example.livejournal.com/2020/03/15/1.html"]["time"] == "14:30"
    assert by_url["https://example.livejournal.com/2020/03/15/2.html"]["time"] == "18:45"
    assert all(p["title"] == "Same Title" for p in posts)


def test_parse_date_from_dt_day():
    html = """
    <html><body>
    <dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
    <dd class="viewsubjects">09:05: <a href="https://example.livejournal.com/2020/03/15/42.html">Hello</a></dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["date"] == "2020-03-15"
    assert posts[0]["time"] == "09:05"
    assert posts[0]["title"] == "Hello"
    assert posts[0]["url"] == "https://example.livejournal.com/2020/03/15/42.html"


def test_parse_missing_dt_falls_back_to_day_01():
    html = """
    <html><body>
    <dd class="viewsubjects">09:05: <a href="https://example.livejournal.com/2020/03/01/42.html">Hello</a></dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["date"] == "2020-03-01"


def _html_with_dt_day(day_text, year=2020, month=3):
    return f"""
    <html><body>
    <dt><a href="https://example.livejournal.com/{year}/{month:02d}/01/">{day_text}</a></dt>
    <dd class="viewsubjects">09:05: <a href="https://example.livejournal.com/{year}/{month:02d}/01/42.html">Hello</a></dd>
    </body></html>
    """


def test_parse_invalid_day_99_falls_back_to_01():
    posts = parse_month_page(_html_with_dt_day("99"), 2020, 3)
    assert len(posts) == 1
    assert posts[0]["date"].endswith("-01")
    assert posts[0]["date"] == "2020-03-01"


def test_parse_feb_31_falls_back_to_01():
    posts = parse_month_page(_html_with_dt_day("31", 2021, 2), 2021, 2)
    assert len(posts) == 1
    assert posts[0]["date"] == "2021-02-01"


def test_parse_valid_day_15_unchanged():
    posts = parse_month_page(_html_with_dt_day("15"), 2020, 3)
    assert len(posts) == 1
    assert posts[0]["date"] == "2020-03-15"


def test_parse_html_entities_in_title_decoded():
    html = """
    <html><body>
    <dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
    <dd class="viewsubjects">09:05:
    <a href="https://example.livejournal.com/2020/03/15/42.html"
    >Tom &amp; Jerry</a></dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["title"] == "Tom & Jerry"


def test_parse_link_without_time_defaults_to_midnight():
    html = """
    <html><body>
    <dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
    <dd class="viewsubjects"><a href="https://example.livejournal.com/2020/03/15/7.html">No Time Post</a></dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["time"] == "00:00"


def test_parse_dedup_same_url_within_page():
    html = """
    <html><body>
    <dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
    <dd class="viewsubjects">
    10:00: <a href="https://example.livejournal.com/2020/03/15/9.html">Dup</a>
    11:00: <a href="https://example.livejournal.com/2020/03/15/9.html">Dup</a>
    </dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["url"] == "https://example.livejournal.com/2020/03/15/9.html"
    assert posts[0]["time"] == "10:00"


def test_parse_multiline_title_collected():
    html = (
        "<html><body>"
        "<dt><a href=\"https://example.livejournal.com/2020/03/15/\">15</a></dt>"
        "<dd class=\"viewsubjects\">10:00: "
        "<a href=\"https://example.livejournal.com/2020/03/15/3.html\">Title\ncontinued</a>"
        "</dd></body></html>"
    )
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["time"] == "10:00"
    assert "Title" in posts[0]["title"] and "continued" in posts[0]["title"]


def test_parse_untimed_link_does_not_steal_previous_time():
    html = """
    <html><body>
    <dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
    <dd class="viewsubjects">
    10:00: <a href="https://example.livejournal.com/2020/03/15/1.html">First</a>
    <a href="https://example.livejournal.com/2020/03/15/2.html">Second</a>
    </dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 2
    by_url = {p["url"]: p for p in posts}
    assert by_url["https://example.livejournal.com/2020/03/15/1.html"]["time"] == "10:00"
    assert by_url["https://example.livejournal.com/2020/03/15/2.html"]["time"] == "00:00"


class FakePage:
    """Minimal async Page fake: records goto kwargs, serves synthetic
    calendar HTML only for /2020/03/, empty HTML otherwise."""

    def __init__(self):
        self.goto_calls = []  # list of (url, kwargs)
        self._current_url = ""

    async def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        self._current_url = url

    async def content(self):
        if "/2020/03/" in self._current_url:
            return IDENTICAL_TITLE_HTML
        return "<html><body></body></html>"

    async def wait_for_timeout(self, ms):
        pass


class FakePbar:
    def set_description(self, *args, **kwargs):
        pass


def test_collect_posts_uses_page_timeout_and_collects_posts():
    page = FakePage()
    posts = asyncio.run(
        collect_posts(page, "example", 2020, 2020, FakePbar())
    )
    # Regression: goto timeout was DEFAULT_PAGE_PAUSE*1000 == 1500ms.
    assert page.goto_calls, "collect_posts must navigate to month pages"
    timeouts = [kwargs.get("timeout") for _url, kwargs in page.goto_calls]
    assert 30000 in timeouts
    assert all(t == 30000 for t in timeouts)
    urls = {p["url"] for p in posts}
    assert urls == {
        "https://example.livejournal.com/2020/03/15/1.html",
        "https://example.livejournal.com/2020/03/15/2.html",
    }
    # Sanity: DEFAULT_PAGE_TIMEOUT default is 30 seconds.
    assert lj_archiver.DEFAULT_PAGE_TIMEOUT == 30.0


def _one_post_html(year, month, day=15):
    return f"""
    <html><body>
    <dt><a href="https://example.livejournal.com/{year}/{month:02d}/{day:02d}/">{day}</a></dt>
    <dd class="viewsubjects">09:05: <a href="https://example.livejournal.com/{year}/{month:02d}/{day:02d}/1.html">Post {year}-{month:02d}</a></dd>
    </body></html>
    """


class _FakeResponse:
    def __init__(self, status):
        self.status = status


class RoutingPage:
    """Fake Page serving per-(year, month) HTML parsed from the goto URL;
    months in failing_months raise on navigation, months in
    status_by_month return a fake Response with that HTTP status."""

    def __init__(
        self, html_by_month=None, failing_months=(),
        fail_times=None, status_by_month=None,
    ):
        self.goto_calls = []
        self._current_url = ""
        self.html_by_month = html_by_month or {}
        self.failing_months = set(failing_months)
        self.fail_times = dict(fail_times or {})
        self.status_by_month = dict(status_by_month or {})

    def _ym(self):
        m = re.search(r"/(\d{4})/(\d{2})/", self._current_url)
        return (int(m.group(1)), int(m.group(2))) if m else None

    async def goto(self, url, **kwargs):
        self.goto_calls.append(url)
        self._current_url = url
        if self._ym() in self.failing_months:
            raise RuntimeError("navigation failed")
        if self.fail_times.get(self._ym(), 0) > 0:
            self.fail_times[self._ym()] -= 1
            raise RuntimeError("transient navigation failed")
        if self._ym() in self.status_by_month:
            return _FakeResponse(self.status_by_month[self._ym()])
        return _FakeResponse(200)

    async def content(self):
        return self.html_by_month.get(self._ym(), "<html><body></body></html>")

    async def wait_for_timeout(self, ms):
        pass


def _visited_year_months(page):
    return {
        (int(m.group(1)), int(m.group(2)))
        for url in page.goto_calls
        for m in [re.search(r"/(\d{4})/(\d{2})/", url)]
    }


def test_collect_posts_single_year_range_boundaries():
    html = {(2021, m): _one_post_html(2021, m) for m in range(1, 13)}
    page = RoutingPage(html)
    posts = asyncio.run(collect_posts(page, "example", 2021, 2021, FakePbar()))
    # Exactly the 12 months of 2021 are visited, nothing outside.
    assert _visited_year_months(page) == {(2021, m) for m in range(1, 13)}
    assert len(posts) == 12
    # Collected posts come back sorted by (date, time) ascending.
    assert posts[0]["date"] == "2021-01-15"
    assert posts[-1]["date"] == "2021-12-15"


def test_collect_posts_multi_year_range_is_inclusive():
    html = {
        (y, m): _one_post_html(y, m) for y in (2020, 2021) for m in range(1, 13)
    }
    page = RoutingPage(html)
    posts = asyncio.run(collect_posts(page, "example", 2020, 2021, FakePbar()))
    visited = _visited_year_months(page)
    assert visited == {(y, m) for y in (2020, 2021) for m in range(1, 13)}
    assert (2020, 1) in visited and (2021, 12) in visited
    assert len(page.goto_calls) == 24
    assert len(posts) == 24


def test_collect_posts_empty_months_are_skipped():
    page = RoutingPage({(2021, 6): _one_post_html(2021, 6)})
    posts = asyncio.run(collect_posts(page, "example", 2021, 2021, FakePbar()))
    assert len(page.goto_calls) == 12
    assert len(posts) == 1
    assert posts[0]["date"] == "2021-06-15"


def test_collect_posts_navigation_failure_raises_after_retries(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    html = {(2021, m): _one_post_html(2021, m) for m in range(1, 13)}
    # December is visited first (descending iteration): it is retried
    # MAX_RETRIES times, remaining months are still attempted, then
    # collection fails loudly instead of silently returning a partial list.
    page = RoutingPage(html, failing_months={(2021, 12)})
    with pytest.raises(RuntimeError, match=r"2021/12"):
        asyncio.run(collect_posts(page, "example", 2021, 2021, FakePbar()))
    dec_calls = [u for u in page.goto_calls if "/2021/12/" in u]
    assert len(dec_calls) == lj_archiver.MAX_RETRIES
    assert "/2021/01/" in " ".join(page.goto_calls)


def test_collect_posts_http_error_status_raises_after_retries(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    html = {(2021, m): _one_post_html(2021, m) for m in range(1, 13)}
    # Playwright does not raise on HTTP 500: goto returns a Response.
    # December even has valid-looking HTML, but the status must fail.
    page = RoutingPage(html, status_by_month={(2021, 12): 500})
    with pytest.raises(RuntimeError, match=r"2021/12"):
        asyncio.run(collect_posts(page, "example", 2021, 2021, FakePbar()))
    dec_calls = [u for u in page.goto_calls if "/2021/12/" in u]
    assert len(dec_calls) == lj_archiver.MAX_RETRIES


def test_collect_posts_transient_navigation_failure_is_retried(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    html = {(2021, m): _one_post_html(2021, m) for m in range(1, 13)}
    page = RoutingPage(html, fail_times={(2021, 12): 1})
    posts = asyncio.run(collect_posts(page, "example", 2021, 2021, FakePbar()))
    assert len(posts) == 12
    dec_calls = [u for u in page.goto_calls if "/2021/12/" in u]
    assert len(dec_calls) == 2


# --- no future months (issue #3) ----------------------------------------------

def test_collection_months_clamps_future_years():
    months = collection_months(2020, 2100, datetime.date(2026, 12, 12))
    assert months[0] == (2026, 12)
    assert months[-1] == (2020, 1)
    assert len(months) == 7 * 12  # 2020..2026, December included fully


def test_collection_months_current_year_stops_at_current_month():
    months = collection_months(2021, 2021, datetime.date(2021, 6, 15))
    assert months[0] == (2021, 6)
    assert len(months) == 6


def test_collection_months_past_range_unchanged():
    months = collection_months(2020, 2021, datetime.date(2026, 1, 1))
    assert len(months) == 24 and months[0] == (2021, 12)


def test_collection_months_entire_range_future_is_empty():
    assert collection_months(2030, 2100, datetime.date(2026, 12, 12)) == []


def test_collect_posts_never_visits_future_months():
    html = {
        (y, m): _one_post_html(y, m) for y in (2020, 2021) for m in range(1, 13)
    }
    page = RoutingPage(html)
    posts = asyncio.run(collect_posts(
        page, "example", 2020, 2023, FakePbar(),
        today=datetime.date(2021, 6, 15),
    ))
    visited = _visited_year_months(page)
    expected = {(2020, m) for m in range(1, 13)} | {(2021, m) for m in range(1, 7)}
    assert visited == expected
    assert len(page.goto_calls) == 18
    assert max(visited) == (2021, 6)
    assert len(posts) == 18
    assert any(p["date"] == "2021-06-15" for p in posts)


def test_collect_posts_future_range_visits_nothing():
    page = RoutingPage()
    posts = asyncio.run(collect_posts(
        page, "example", 2030, 2100, FakePbar(),
        today=datetime.date(2021, 6, 15),
    ))
    assert posts == []
    assert page.goto_calls == []

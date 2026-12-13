"""Real-Chromium e2e test for run()'s Playwright lifecycle.

Regression test: the post-processing loop in run() must execute
while the ``async with async_playwright()`` block is still open.
Pre-fix it ran after the driver had stopped, so every
browser-needed ``archive_post`` failed on a dead context
(``context.new_page()``). Fake-context tests cannot catch this.

Only ``lj_archiver.login`` is stubbed: it registers route
interception on the real browser context, fulfilling the
calendar/post pages locally and aborting everything else, so
the Chromium subprocess touches no real network.
"""

import argparse
import asyncio
import datetime
import re

import pytest

import lj_archiver

POST_TEXT = "Unique lifecycle body text for the regression test"
POST_TITLE = "Lifecycle Post"


def _is_missing_executable(exc):
    msg = str(exc).lower()
    return (
        "executable doesn't exist" in msg
        or "executable does not exist" in msg
        or "please run the following command to download" in msg
        or "playwright install" in msg
    )


def _calendar_html(year, month):
    return f"""
    <html><body>
    <dt><a href="https://alice.livejournal.com/{year}/{month:02d}/15/">15</a></dt>
    <dd class="viewsubjects">09:05:
    <a href="https://alice.livejournal.com/{year}/{month:02d}/15/1.html"
    >{POST_TITLE}</a></dd>
    </body></html>
    """


POST_HTML = f"""
<html><head><title>{POST_TITLE}</title></head><body>
<div class="entry-text"><h1>{POST_TITLE}</h1><p>{POST_TEXT}</p></div>
</body></html>
"""


def _make_args(tmp_path, year):
    return argparse.Namespace(
        output=str(tmp_path),
        verbose=False,
        start_year=year,
        end_year=year,
        pdf=True,
        md=True,
        epub=True,
        warc=True,
        pdfa=False,
        read_only=False,
        headless=True,
        username="alice",
        password="secret",
        refresh_months=2,
        rescan=None,
    )


def test_run_real_chromium_processes_post_inside_lifecycle(
        tmp_path, monkeypatch):
    pytest.importorskip("playwright", reason="playwright not installed")
    today = datetime.date.today()
    hits = {"calendar": [], "post": []}
    calendar_re = re.compile(
        r"/(?:users/)?alice/(\d{4})/(\d{2})/?(?:\?.*)?$")
    post_re = re.compile(r"\.html(?:\?.*)?$")

    async def fake_login(context, page, username, password,
                         storage_state_path=None):
        async def handler(route, request):
            url = request.url
            cal = calendar_re.search(url)
            if post_re.search(url) and ".livejournal.com" in url:
                hits["post"].append(url)
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=POST_HTML,
                )
            elif cal:
                hits["calendar"].append(url)
                year, month = int(cal.group(1)), int(cal.group(2))
                body = (
                    _calendar_html(year, month)
                    if (year, month) == (today.year, today.month)
                    else "<html><body></body></html>"
                )
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=body,
                )
            else:
                await route.abort()

        await context.route("**/*", handler)
        return True

    monkeypatch.setattr(lj_archiver, "login", fake_login)
    monkeypatch.setattr(lj_archiver, "DEFAULT_PAGE_PAUSE", 0)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    args = _make_args(tmp_path, today.year)
    try:
        code = asyncio.run(lj_archiver.run(args))
    except Exception as exc:
        if _is_missing_executable(exc):
            pytest.skip(f"Chromium executable not available: {exc}")
        raise

    assert code == 0
    assert hits["calendar"], "calendar must be fetched via the real page"
    assert hits["post"], (
        "post must be fetched via real context.new_page() "
        "while the Playwright driver is alive"
    )
    pdfs = list(tmp_path.rglob("*.pdf"))
    assert pdfs, "expected a PDF for the fetched post"
    assert any(p.read_bytes().startswith(b"%PDF-") for p in pdfs)
    mds = list(tmp_path.rglob("*.md"))
    assert mds, "expected a Markdown file for the fetched post"
    assert any(POST_TEXT in p.read_text(encoding="utf-8")
               for p in mds)

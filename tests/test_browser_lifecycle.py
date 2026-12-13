"""Real-Chromium lifecycle smoke test on local content only (Task F0).

Launches a real headless Chromium via Playwright, mirrors run()'s
single-browser-context-for-the-whole-loop pattern, navigates only to a
``data:`` URL (no network, no credentials), parses ``page.content()``
with BeautifulSoup, and smoke-tests ``page.pdf()``. Skips when the
Chromium executable is not installed.
"""

import asyncio
from urllib.parse import quote

import pytest
from bs4 import BeautifulSoup

LOCAL_HTML = """<!DOCTYPE html>
<html>
  <head><title>Local post</title></head>
  <body>
    <div class="entry-text">
      <h1>Local entry title</h1>
      <p>Hello local entry</p>
    </div>
    <div class="comments">
      <div class="comment"><p>A local comment</p></div>
    </div>
  </body>
</html>
"""


def _is_missing_executable(exc):
    msg = str(exc).lower()
    return (
        "executable doesn't exist" in msg
        or "executable does not exist" in msg
        or "please run the following command to download" in msg
        or "playwright install" in msg
    )


async def _exercise_lifecycle(pdf_path):
    """Run the browser lifecycle; return a skip reason or None."""
    from playwright.async_api import Error, async_playwright

    browser = None
    context = None
    page = None
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=True)
        except Error as exc:
            if _is_missing_executable(exc):
                return f"Chromium executable not available: {exc}"
            raise
        try:
            # One context for the whole loop, mirroring run().
            context = await browser.new_context(
                viewport={"width": 1920, "height": 1080}
            )
            page = await context.new_page()
            data_url = "data:text/html;charset=utf-8," + quote(LOCAL_HTML)
            await page.goto(data_url)
            await page.wait_for_timeout(10)
            await page.locator(".entry-text").wait_for(timeout=5000)

            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            entry = soup.select_one(".entry-text")
            assert entry is not None, html
            assert "Hello local entry" in entry.get_text()
            comment = soup.select_one(".comment")
            assert comment is not None, html
            assert "A local comment" in comment.get_text()

            await page.pdf(path=str(pdf_path))
        finally:
            if page is not None:
                await page.close()
            if context is not None:
                await context.close()
            if browser is not None:
                await browser.close()
    return None


def test_real_chromium_lifecycle_local_page(tmp_path):
    pytest.importorskip("playwright", reason="playwright not installed")
    pdf_path = tmp_path / "local-post.pdf"

    skip_reason = asyncio.run(_exercise_lifecycle(pdf_path))
    if skip_reason is not None:
        pytest.skip(skip_reason)

    assert pdf_path.exists()
    assert pdf_path.read_bytes().startswith(b"%PDF-")

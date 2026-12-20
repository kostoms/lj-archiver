"""Localhost Playwright integration for review13 cascade/resource capture.

The test starts a private loopback HTTP server, captures the loaded page
with the real collector + ``document.styleSheets`` metadata, persists the
records, stops the server, and builds/validates the EPUB offline. It is
skipped only when Chromium cannot be launched in this environment.
"""

import asyncio
import http.server
import os
import socketserver
import threading
import time
import zipfile

import pytest

pytest.importorskip("playwright.async_api")

import lj_archiver

PNG = (b"\x89PNG\r\n\x1a\n" + b"playwright-review13")
FONT = b"wOF2-playwright-font"
PAGE_URL = "http://127.0.0.1:{port}/page.html"


def _browser_probe():
    from playwright.async_api import async_playwright

    async def probe():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()

    asyncio.run(probe())


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    """Probe Chromium once per module, never during collection.

    A missing browser skips this dedicated integration; an explicit
    opt-in (LJ_REQUIRE_BROWSER=1) fails loudly instead so CI cannot
    report a silent pass.
    """
    try:
        _browser_probe()
    except Exception as exc:  # pragma: no cover - environment dependent
        reason = f"Chromium unavailable: {exc}"
        if os.getenv("LJ_REQUIRE_BROWSER", "").lower() in (
                "1", "true", "yes"):
            pytest.fail(reason)
        pytest.skip(reason)


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/page.html":
            body = (b"<html><head>"
                    b'<link rel="stylesheet" href="css/first.css" '
                    b'media="screen">'
                    b'<link rel="stylesheet" href="css/second.css" '
                    b'media="print">'
                    b'<style media="print">.inline{color:black}</style>'
                    b"</head><body>"
                    b'<div style="background:url(img/attr.png)">x</div>'
                    b"</body></html>")
            self._send("text/html; charset=utf-8", body)
            return
        if self.path == "/css/first.css":
            # Deliberately slower than second.css: response completion
            # order must not become the cascade order.
            time.sleep(0.25)
            self._send("text/css", b".order{color:red}")
            return
        if self.path == "/css/second.css":
            self._send("text/css", b".order{color:green}")
            return
        if self.path == "/img/attr.png":
            self._send("image/png", PNG, cache=False)
            return
        if self.path == "/font.woff2":
            self._send("font/woff2", FONT)
            return
        self.send_error(404)

    def _send(self, mime, body, cache=True):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def test_real_playwright_capture_then_offline_build(tmp_path, monkeypatch):
    server = socketserver.TCPServer(
        ("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Production correctly refuses loopback IP literals; this dedicated
    # localhost integration deliberately allows its own private origin
    # so the independent image/font packaging path is exercised.
    real_policy = lj_archiver._resource_url_policy

    def allow_test_origin(url):
        if str(url).startswith(f"http://127.0.0.1:{port}/"):
            return ""
        return real_policy(url)

    monkeypatch.setattr(
        lj_archiver, "_resource_url_policy", allow_test_origin)
    try:
        async def capture():
            from playwright.async_api import async_playwright

            collector = lj_archiver._PageResourceCollector()
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                page = await browser.new_page()
                lj_archiver._attach_page_resource_collector(
                    page, collector)
                await page.goto(
                    PAGE_URL.format(port=port),
                    wait_until="networkidle")
                stylesheets = \
                    await lj_archiver._capture_document_stylesheets(page)
                records = await lj_archiver._drain_page_resources(
                    collector, PAGE_URL.format(port=port),
                    html_text=(
                        '<div style="background:url(img/attr.png)">x</div>'
                        '<style media="print">.inline{color:black}</style>'),
                    stylesheets=stylesheets)
                await browser.close()
            return records, stylesheets

        records, stylesheets = asyncio.run(capture())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    styles = [r for r in records
              if r["role"] == lj_archiver._RESOURCE_ROLE_STYLESHEET]
    hrefs = [r["source_url"] for r in styles
             if not r.get("source_stylesheet")]
    assert hrefs[0].endswith("/css/first.css")
    assert hrefs[1].endswith("/css/second.css")
    assert styles[0]["media"] == "screen"
    assert styles[1]["media"] == "print"
    assert any(str(r["source_url"]).startswith("inline:")
               and r["media"] == "print" for r in styles)
    assert any(r["role"] == lj_archiver._RESOURCE_ROLE_IMAGE
               and r["status"] == "downloaded" for r in records)

    pid = None
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": "https://alice.example/1.html", "title": "PW",
            "date": "2024-01-01 10:00",
            "html": ("<p>x</p>"
                     '<div style="background:url(img/attr.png)">x</div>'),
            "styling_fingerprint": lj_archiver._styling_fingerprint(
                records, stylesheets),
        }, [], records)
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    with zipfile.ZipFile(report["path"]) as zf:
        chapter = zf.read(f"EPUB/{pid}.xhtml").decode()
        assert chapter.count('rel="stylesheet"') >= 2
        assert chapter.index('media="screen"') < chapter.index(
            'media="print"')
        css = b"\n".join(
            zf.read(name) for name in zf.namelist()
            if name.endswith(".css"))
        assert b"color:red" in css and b"color:green" in css
        assert b"http://127.0.0.1" not in css
    ok, reason = lj_archiver._validate_epub_book(
        report["path"], [pid])
    assert ok, reason

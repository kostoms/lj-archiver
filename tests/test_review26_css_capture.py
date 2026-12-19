"""Collector image metadata and CSS-only image capture (#26).

Task 3 of docs/superpowers/plans/2026-12-19-css-resources.md. The
PageResourceCollector records image-response **metadata only** into a
separate ``image_responses`` list; the single drain point then
discovers image references in the captured stylesheets, their captured
``@import``s and the inline ``<style>``/``style`` sources of the stored
fragment, correlates them by normalized URL (source or final) and
reads each needed body once from the live Playwright response.

Policy and failure semantics pinned here: a non-200 status, a bad MIME
or signature, an oversized body/Content-Length, too many redirects or
a refused URL scheme becomes ``skipped`` with the reason and no bytes;
an unobserved image is ``skipped`` and never fetched implicitly; an
already-dropped body is ``retryable_failed`` with the image backoff;
rows dedupe by resolved URL while two URLs serving identical bytes
stay two rows sharing one hash. Playwright is faked throughout: no
browser, no network. This file is RED until the implementation lands.
"""

import asyncio
import hashlib
import sqlite3

import pytest

import lj_archiver

PNG = b"\x89PNG\r\n\x1a\n" + b"capture-fixture"
URL = "https://alice.livejournal.com/2024/01/01/1.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
IMG_URL = "https://alice.livejournal.com/img/bg.png"


# --- fixtures -----------------------------------------------------------

class _FakeResponse:
    """Minimal Playwright Response stand-in.

    ``body()`` counts its calls, so a test can prove the body is
    drained exactly once and never touched inside the event handler.
    ``hang=True`` makes it never return; ``raises`` makes it fail like
    an already-dropped body.
    """

    def __init__(self, url, status=200, mime="text/css", body=b"",
                 resource_type="stylesheet", request_url=None,
                 raises=None, content_length=None,
                 redirected_from=None, hang=False):
        self.url = url
        self.status = status
        self.headers = {"content-type": mime}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        self.redirected_from = redirected_from
        self._body = body
        self._raises = raises
        self._hang = hang
        self.body_reads = 0
        self.request = type("Request", (), {
            "url": request_url if request_url is not None else url,
            "resource_type": resource_type})()

    async def body(self):
        self.body_reads += 1
        if self._hang:
            await asyncio.sleep(3600)
        if self._raises is not None:
            raise self._raises
        return self._body


class _FakePage:
    """Page stand-in with the ``on(event, handler)`` event API."""

    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def emit(self, event, payload):
        for handler in self.handlers.get(event, []):
            handler(payload)


def _css(url=CSS_URL, body=b".chapter{color:red}", mime="text/css",
         **kwargs):
    return _FakeResponse(url, mime=mime, body=body, **kwargs)


def _img(url, body=PNG, mime="image/png", **kwargs):
    return _FakeResponse(url, mime=mime, body=body,
                         resource_type="image", **kwargs)


def _redirect_chain(levels):
    """``levels`` nested ``redirected_from`` stand-ins."""
    node = None
    for _index in range(levels):
        node = type("Redirect", (), {"redirected_from": node})()
    return node


def _page(*responses):
    """A page with a collector already attached and responses emitted
    in page-load order (metadata only, no body read yet)."""
    page = _FakePage()
    collector = lj_archiver._PageResourceCollector()
    assert lj_archiver._attach_page_resource_collector(page, collector)
    for response in responses:
        page.emit("response", response)
    return page, collector


def _drain(*responses, html_text=""):
    page, collector = _page(*responses)
    records = asyncio.run(lj_archiver._drain_page_resources(
        collector, URL, html_text=html_text))
    return records, collector, page


def _post_resources(tmp_path, pid, year=2024):
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, year)))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM post_resources WHERE post_id = ?"
            " ORDER BY ordinal", (pid,))]
    finally:
        conn.close()


# --- collector / drain --------------------------------------------------

def test_collector_records_image_metadata_without_reading_the_body():
    img = _img(IMG_URL)
    page, collector = _page(img)
    assert collector.responses == []
    assert [m["source_url"] for m in collector.image_responses] == [IMG_URL]
    assert img.body_reads == 0
    assert asyncio.run(lj_archiver._drain_page_resources(collector)) == []


def test_css_background_image_is_captured_from_the_matching_response():
    css = _css(body=b".x{background:url(../img/bg.png)}")
    img = _img(IMG_URL)
    records, _collector, _page = _drain(css, img)
    assert [r["role"] for r in records] == ["stylesheet", "image"]
    image = records[1]
    assert image["status"] == "downloaded"
    assert image["source_url"] == IMG_URL
    assert image["final_url"] == IMG_URL
    assert image["data"] == PNG
    assert image["mime_type"] == "image/png"
    assert image["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert img.body_reads == 1


def test_css_background_image_matches_a_redirected_response_by_final_url():
    css = _css(body=b".x{background:url(../img/bg.png)}")
    img = _img("https://cdn.example/bg.png",
               request_url="https://alice.livejournal.com/img/bg.png")
    records, _collector, _page = _drain(css, img)
    assert records[1]["status"] == "downloaded"
    assert records[1]["source_url"] == IMG_URL
    assert records[1]["final_url"] == "https://cdn.example/bg.png"


def test_style_attribute_and_style_element_images_are_captured():
    html = ('<style>.a{background:url(img/one.png)}</style>'
            '<div style="background:url(img/two.png)">x</div>')
    one = _img("https://alice.livejournal.com/2024/01/01/img/one.png")
    two = _img("https://alice.livejournal.com/2024/01/01/img/two.png")
    records, _collector, _page = _drain(one, two, html_text=html)
    assert [r["role"] for r in records] == ["image", "image"]
    assert [r["source_url"] for r in records] == [
        one.url, two.url]
    assert all(r["status"] == "downloaded" for r in records)


def test_captured_imported_stylesheet_images_are_processed_once():
    a = _css(url="https://alice.livejournal.com/css/a.css",
             body=b"@import url('b.css'); .a{background:url(bg.png)}")
    b = _css(url="https://alice.livejournal.com/css/b.css",
             body=b"@import url('a.css'); .b{background:url(bg.png)}")
    img = _img("https://alice.livejournal.com/css/bg.png")
    records, _collector, _page = _drain(a, b, img)
    images = [r for r in records if r["role"] == "image"]
    assert len(images) == 1
    assert images[0]["status"] == "downloaded"
    assert img.body_reads == 1


def test_css_image_ref_without_a_browser_response_is_skipped_not_fetched():
    css = _css(body=b".x{background:url(../img/missing.png)}")
    records, _collector, _page = _drain(css)
    image = records[1]
    assert image["status"] == "skipped"
    assert "not observed" in image["error"]
    assert image["data"] is None


@pytest.mark.parametrize("case", ["status", "mime", "scheme", "length",
                                  "redirects"])
def test_css_image_capture_refuses_policy_status_mime_size_and_redirects(
        case):
    css = _css(body=b".x{background:url(../img/bg.png)}")
    if case == "status":
        img = _img(IMG_URL, status=404)
    elif case == "mime":
        img = _img(IMG_URL, mime="text/css")
    elif case == "scheme":
        css = _css(
            body=b".x{background:url(ftp://alice.example/bg.png)}")
        img = _img("ftp://alice.example/bg.png")
    elif case == "length":
        img = _img(IMG_URL, content_length=lj_archiver.MAX_IMAGE_BYTES + 1)
    else:
        img = _img(IMG_URL)
        img.redirected_from = _redirect_chain(
            lj_archiver.MAX_IMAGE_REDIRECTS + 1)
    records, _collector, _page = _drain(css, img)
    image = records[1]
    assert image["status"] == "skipped"
    assert image["error"]
    assert image["data"] is None


def test_css_image_body_unreadable_is_retryable_failed_with_backoff():
    css = _css(body=b".x{background:url(../img/bg.png)}")
    img = _img(IMG_URL, raises=RuntimeError("body dropped"))
    records, _collector, _page = _drain(css, img)
    image = records[1]
    assert image["status"] == "retryable_failed"
    assert image["kind"] in ("transient", "suspect")
    assert image["next_retry_at"]
    assert "body dropped" in image["error"]
    assert image["attempts"] == 0


def test_css_image_rows_dedup_by_url_but_share_a_hash_across_urls():
    css = _css(body=(b".a{background:url(../img/bg.png)}"
                     b".b{background:url(../img/bg.png)}"))
    img = _img(IMG_URL)
    records, _collector, _page = _drain(css, img)
    assert len([r for r in records if r["role"] == "image"]) == 1
    css2 = _css(body=b".c{background:url(../img/other.png)}")
    img2 = _img("https://alice.livejournal.com/img/other.png")
    records, _collector, _page = _drain(css, img, css2, img2)
    images = [r for r in records if r["role"] == "image"]
    assert len(images) == 2
    assert images[0]["sha256"] == images[1]["sha256"]


def test_css_image_ref_cap_bounds_unobserved_rows(monkeypatch):
    monkeypatch.setattr(lj_archiver, "MAX_CSS_IMAGES_PER_POST", 2)
    refs = "".join(
        f".x{i}{{background:url(../img/missing{i}.png)}}" for i in range(10))
    css = _css(body=refs.encode())
    records, _collector, _page = _drain(css)
    images = [r for r in records if r["role"] == "image"]
    assert len(images) == 3
    assert all(r["status"] == "skipped" for r in images)
    assert images[-1]["error"].startswith("per-post image count cap")


def test_redirected_css_image_body_is_read_once_for_both_urls():
    css = _css(body=(b".a{background:url(../img/bg.png)}"
                     b".b{background:url(https://cdn.example/bg.png)}"))
    img = _img("https://cdn.example/bg.png", request_url=IMG_URL)
    records, _collector, _page = _drain(css, img)
    images = [r for r in records if r["role"] == "image"]
    assert len(images) == 2
    assert [r["status"] for r in images] == ["downloaded", "downloaded"]
    assert img.body_reads == 1


def test_css_image_byte_cap_counts_unique_bytes_only(monkeypatch):
    second = PNG + b"-second"
    monkeypatch.setattr(
        lj_archiver, "MAX_CSS_IMAGE_BYTES_PER_POST", len(PNG))
    css = _css(body=(b".a{background:url(../img/a.png)}"
                     b".b{background:url(../img/b.png)}"))
    a = _img("https://alice.livejournal.com/img/a.png", body=PNG)
    b = _img("https://alice.livejournal.com/img/b.png", body=second)
    records, _collector, _page = _drain(css, a, b)
    images = [r for r in records if r["role"] == "image"]
    assert [r["status"] for r in images] == ["downloaded", "skipped"]
    assert "byte cap" in images[1]["error"]


def test_css_image_capture_enforces_per_post_count_and_byte_caps(
        monkeypatch):
    monkeypatch.setattr(lj_archiver, "MAX_CSS_IMAGES_PER_POST", 1)
    css = _css(body=(b".a{background:url(../img/a.png)}"
                     b".b{background:url(../img/b.png)}"))
    a = _img("https://alice.livejournal.com/img/a.png")
    b = _img("https://alice.livejournal.com/img/b.png")
    records, _collector, _page = _drain(css, a, b)
    images = [r for r in records if r["role"] == "image"]
    assert [r["status"] for r in images] == ["downloaded", "skipped"]
    assert "cap" in images[1]["error"]


# --- archive_post integration -------------------------------------------

async def _embed_stub(soup, md_post_dir, date_str, write_files=True,
                      post_url=""):
    """No images, like tests/test_archive_post.py::_embed_stub."""
    return (0, [])


def _capture_page(page_html, *responses):
    """A page that reports ``responses`` during navigation."""

    class CapturePage:
        def __init__(self):
            self.handlers = {}
            self.closed = False

        def on(self, event, handler):
            self.handlers.setdefault(event, []).append(handler)

        def _emit(self):
            for response in responses:
                for handler in self.handlers.get("response", []):
                    handler(response)

        async def goto(self, url, **kwargs):
            self.url = url
            self._emit()

        async def content(self):
            return page_html

        async def wait_for_timeout(self, timeout):
            return None

        async def close(self):
            self.closed = True

    return CapturePage


class _Context:
    def __init__(self, factory):
        self._factory = factory
        self.pages = []

    async def new_page(self):
        page = self._factory()
        self.pages.append(page)
        return page


_PBAR = type("PBar", (), {"set_description": lambda *a, **k: None})()


def test_archive_post_persists_css_only_image_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    # The policy refuses a dotless host, so use a valid dotted host
    # (the plan sketch's "https://c/bg.png" can never be downloaded).
    img_url = "https://c.example/bg.png"
    page_html = ('<div class="entry-text">'
                 f'<style>.x{{background:url({img_url})}}</style>'
                 '</div>')
    css = _css(body=f".x{{background:url({img_url})}}".encode())
    img = _img(img_url)
    cp = lj_archiver._empty_checkpoint()
    result = asyncio.run(lj_archiver.archive_post(
        _Context(_capture_page(page_html, css, img)),
        {"url": URL, "date": "2024-01-01", "time": "10:00",
         "title": "First"}, tmp_path, cp, pbar=_PBAR,
        pdf=False, md=False, epub=True, warc=False, pdfa=False,
        read_only=False))
    assert lj_archiver._post_fully_archived(result), result
    pid = lj_archiver.epub_entry_id(URL, "First", "2024-01-01 10:00")
    rows = _post_resources(tmp_path, pid)
    assert [r["role"] for r in rows] == ["stylesheet", "image"]
    image = rows[1]
    assert image["status"] == "downloaded"
    sha = hashlib.sha256(PNG).hexdigest()
    assert (lj_archiver.epub_media_dir(tmp_path, 2024)
            / f"{sha}.png").read_bytes() == PNG
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.get_post(pid)["html"] == page_html

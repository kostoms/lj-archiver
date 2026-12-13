"""Tails group B (M7): fingerprint image parity, tags/security
extraction, and disabled-PDF handling on refresh-changed."""
import asyncio
import json
from pathlib import Path

from bs4 import BeautifulSoup

import lj_archiver
from test_content_refresh import (
    RECENT_DATE, _add_pdf_done, _capture_fp, _db_post, _entry_html,
    _pdf_calls_for, _post, _run, _seed_complete, _setup_run,
)

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-payload"
POST_URL = "https://alice.livejournal.com/4242.html"

IMG_HTML = (
    '<div class="entry-text">'
    '<img data-src="https://example.com/lazy.jpg">'
    '<img srcset="https://example.com/a-300.jpg 300w, '
    'https://example.com/a-900.jpg 900w">'
    '<img src="images/rel.jpg">'
    '<img data-original="https://example.com/orig.jpg">'
    '<img src="data:image/png;base64,AAAA">'
    "</div>"
)
IMG_URLS = [
    "https://example.com/lazy.jpg",
    "https://example.com/a-900.jpg",
    "https://alice.livejournal.com/images/rel.jpg",
    "https://example.com/orig.jpg",
]


def _entry(html):
    return BeautifulSoup(html, "html.parser").select_one("div.entry-text")


def _fp_with_images(entry_html, post_url=POST_URL):
    entry = _entry(entry_html)
    return lj_archiver.calculate_content_fingerprint({
        "html": "<p>same</p>", "comments": "", "title": "T",
        "date": "2020-01-01", "time": "10:00", "tags": "",
        "security": "",
        "images": lj_archiver._image_candidate_urls(entry, post_url),
    })


# -- B1: fingerprint image list parity ----------------------------------------


def test_image_candidate_urls_match_embed_pick_rules():
    entry = _entry(IMG_HTML)
    assert lj_archiver._image_candidate_urls(
        entry, POST_URL) == IMG_URLS


def test_image_candidate_urls_none_container():
    assert lj_archiver._image_candidate_urls(None, POST_URL) == []


def test_fingerprint_changes_when_data_src_target_changes():
    changed = IMG_HTML.replace("lazy.jpg", "lazy2.jpg")
    assert _fp_with_images(IMG_HTML) != _fp_with_images(changed)


def test_fingerprint_changes_when_srcset_widest_changes():
    changed = IMG_HTML.replace("a-900.jpg", "a-1200.jpg")
    assert _fp_with_images(IMG_HTML) != _fp_with_images(changed)


def test_fingerprint_images_equal_embed_chosen_urls(tmp_path, monkeypatch):
    captured = []

    async def fake_fetch(src):
        captured.append(src)
        return {"data": JPEG, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": None}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    # Pristine copy for the fingerprint list (embed rewrites srcs).
    expected = lj_archiver._image_candidate_urls(_entry(IMG_HTML), POST_URL)
    soup = BeautifulSoup(IMG_HTML, "html.parser")
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(
            soup, tmp_path / "post", "2020-01-01", post_url=POST_URL))
    assert downloaded == len(IMG_URLS)
    assert captured == expected == IMG_URLS
    assert [r["source_url"] for r in records] == IMG_URLS


# -- B2: tags/security extraction ----------------------------------------------

META_HTML = (
    '<html><body><div class="entry-text">hello</div>'
    '<div class="post-tags">'
    '<a href="/tag/alpha"> alpha </a><a href="/tag/beta">beta</a>'
    '<a href="/tag/empty">  </a></div>'
    '<a rel="tag" href="/tag/gamma">gamma</a>'
    '<div class="entry-tags"><a rel="tag" href="/tag/alpha">alpha</a>'
    '<a href="/tag/delta">delta</a></div>'
    '<div class="post-meta">'
    '<span class="lock-icon" title="friends-only">x</span></div>'
    "</body></html>"
)


def test_extract_post_meta_tags_dedup_order_and_security():
    soup = BeautifulSoup(META_HTML, "html.parser")
    assert lj_archiver.extract_post_meta(soup) == {
        "tags": ["alpha", "beta", "gamma", "delta"],
        "security": "friends-only",
        "title": "",
    }


def test_extract_post_meta_security_text_fallback():
    soup = BeautifulSoup(
        '<div><span class="security-level"> private </span></div>',
        "html.parser")
    assert lj_archiver.extract_post_meta(soup)["security"] == "private"


def test_extract_post_meta_security_title_preferred_over_text():
    soup = BeautifulSoup(
        '<div><span class="post-security" title="friends">lock-text</span>'
        "</div>", "html.parser")
    assert lj_archiver.extract_post_meta(soup)["security"] == "friends"


def test_extract_post_meta_absent_markers_no_crash():
    soup = BeautifulSoup(_entry_html("hello"), "html.parser")
    assert lj_archiver.extract_post_meta(soup) == {
        "tags": [], "security": "", "title": ""}
    assert lj_archiver.extract_post_meta(None) == {
        "tags": [], "security": "", "title": ""}


def test_fingerprint_differs_when_tag_added_or_security_changes():
    base = {"html": "<p>x</p>", "title": "T", "date": "2020-01-01",
            "time": "10:00", "images": []}

    def fp(tags, security):
        return lj_archiver.calculate_content_fingerprint(
            {**base, "tags": tags, "security": security})

    assert fp(["alpha"], "") != fp(["alpha", "beta"], "")
    assert fp(["alpha"], "public") != fp(["alpha"], "private")
    # Empty list normalizes to the legacy empty string (old DB rows).
    assert fp([], "") == fp("", "")


def test_front_matter_emits_tags_list_and_security():
    fm = lj_archiver.build_markdown_front_matter(
        title="T", tags=["alpha", "beta"], security="friends-only",
        comment_count=0)
    lines = fm.splitlines()
    tags_line = next(x for x in lines if x.startswith("tags: "))
    assert json.loads(tags_line[len("tags: "):]) == ["alpha", "beta"]
    assert json.loads(
        next(x for x in lines if x.startswith("security: "))
        [len("security: "):]) == "friends-only"


def test_front_matter_omits_empty_tags_list():
    fm = lj_archiver.build_markdown_front_matter(
        title="T", tags=[], security="", comment_count=0)
    assert not any(x.startswith("tags:") for x in fm.splitlines())
    assert not any(x.startswith("security:") for x in fm.splitlines())


# -- B2 integration through archive_post ---------------------------------------


class _FakePage:
    def __init__(self, html):
        self._html = html
        self.pdf_calls = []
        self.closed = False

    async def goto(self, url, **kwargs):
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
    def __init__(self, page):
        self._page = page

    async def new_page(self):
        return self._page


class _StubPBar:
    def set_description(self, *args, **kwargs):
        pass


async def _embed_stub(soup, md_post_dir, date_str, write_files=True,
                      post_url=""):
    if write_files:
        (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
    return (0, [])


def test_archive_post_capture_and_front_matter_have_meta(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    page = _FakePage(META_HTML)
    post = {"url": POST_URL, "date": "2020-01-01", "time": "10:00",
            "title": "T"}
    cp = lj_archiver._empty_checkpoint()
    result = asyncio.run(lj_archiver.archive_post(
        _FakeContext(page), post, tmp_path, cp, pdf=False, md=True,
        epub=True, warc=False, pdfa=False, read_only=False,
        pbar=_StubPBar(), refresh_post=False))
    assert lj_archiver._post_fully_archived(result)

    md_files = list(tmp_path.rglob("*.md"))
    assert len(md_files) == 1
    lines = md_files[0].read_text(encoding="utf-8").splitlines()
    assert json.loads(
        next(x for x in lines if x.startswith("tags: "))
        [len("tags: "):]) == ["alpha", "beta", "gamma", "delta"]
    assert json.loads(
        next(x for x in lines if x.startswith("security: "))
        [len("security: "):]) == "friends-only"

    # Stored fingerprint matches a capture built with real meta/images.
    soup = BeautifulSoup(META_HTML, "html.parser")
    entry = soup.select_one("div.entry-text")
    meta = lj_archiver.extract_post_meta(soup)
    expected_fp = lj_archiver.calculate_content_fingerprint({
        "html": str(entry), "comments": "", "title": "T",
        "date": "2020-01-01", "time": "10:00", "tags": meta["tags"],
        "security": meta["security"],
        "images": lj_archiver._image_candidate_urls(entry, POST_URL),
    })
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        assert store.get_post_fingerprint(
            lj_archiver.epub_entry_id(POST_URL, "T", "2020-01-01 10:00")
        ) == expected_fp


# -- B3: refresh-changed must not generate a disabled PDF ----------------------


def test_refresh_changed_disabled_pdf_untouched(tmp_path, monkeypatch):
    post = _post(201, RECENT_DATE, "DisabledPdf")
    state = {"spec": {post["url"]: {"html": _entry_html("EDITED")}},
             "pages": []}
    paths = _seed_complete(tmp_path, post, [post],
                           _capture_fp(post, _entry_html("hello")))
    pdf_bytes = paths["post_pdf_path"].read_bytes()
    pdf_mtime = paths["post_pdf_path"].stat().st_mtime_ns
    _setup_run(tmp_path, monkeypatch, [post], state)
    _add_pdf_done(tmp_path, post["url"])

    code = _run(tmp_path, [post], refresh_posts_days=90,
                pdf=False, md=True, epub=False, pdfa=False)
    assert code == 0
    assert _pdf_calls_for(state, post["url"]) == 0
    assert paths["post_pdf_path"].read_bytes() == pdf_bytes
    assert paths["post_pdf_path"].stat().st_mtime_ns == pdf_mtime
    assert "EDITED" in paths["post_md_path"].read_text(encoding="utf-8")
    new_html = _entry_html("EDITED")
    assert _db_post(tmp_path, post)["fingerprint"] == \
        _capture_fp(post, new_html)


def test_refresh_changed_disabled_pdf_not_created(tmp_path, monkeypatch):
    post = _post(202, RECENT_DATE, "NoPdf")
    state = {"spec": {post["url"]: {"html": _entry_html("EDITED")}},
             "pages": []}
    paths = _seed_complete(tmp_path, post, [post],
                           _capture_fp(post, _entry_html("hello")))
    paths["post_pdf_path"].unlink()
    _setup_run(tmp_path, monkeypatch, [post], state)

    code = _run(tmp_path, [post], refresh_posts_days=90,
                pdf=False, md=True, epub=False, pdfa=False)
    assert code == 0
    assert _pdf_calls_for(state, post["url"]) == 0
    assert not paths["post_pdf_path"].exists()
    assert "EDITED" in paths["post_md_path"].read_text(encoding="utf-8")


def test_refresh_changed_pdfa_dependency_still_generates_pdf(
        tmp_path, monkeypatch):
    def good_converter(pdf_path, pdfa_dir):
        pdfa_dir.mkdir(parents=True, exist_ok=True)
        out = pdfa_dir / pdf_path.name
        out.write_bytes(b"%PDF-1.7\n<</Type /Page>>\n%%EOF")
        return out

    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", good_converter)
    post = _post(203, RECENT_DATE, "PdfaDep")
    state = {"spec": {post["url"]: {"html": _entry_html("EDITED")}},
             "pages": []}
    paths = _seed_complete(tmp_path, post, [post],
                           _capture_fp(post, _entry_html("hello")))
    _setup_run(tmp_path, monkeypatch, [post], state)

    code = _run(tmp_path, [post], refresh_posts_days=90,
                pdf=False, md=True, epub=False, pdfa=True)
    assert code == 0
    assert _pdf_calls_for(state, post["url"]) >= 1
    assert paths["post_pdf_path"].exists()
    assert len(list(tmp_path.rglob("*.pdf"))) >= 2  # PDF + PDF/A
    assert "EDITED" in paths["post_md_path"].read_text(encoding="utf-8")

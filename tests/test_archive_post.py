import asyncio
from pathlib import Path

import pytest

import lj_archiver


@pytest.fixture(autouse=True)
def _system_image_fetch(monkeypatch):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")

URL = "https://u.livejournal.com/2020/01/01/1.html"
POST_INFO = {
    "url": URL,
    "date": "2020-01-01",
    "time": "10:00",
    "title": "T",
}

# Matches CONTENT_SELECTORS ("div.entry-text") and has no comment indicators,
# so expand_comments is skipped and the success path is actually taken.
POST_HTML = '<html><body><div class="entry-text">hello</div></body></html>'


class FakePage:
    def __init__(self, html=POST_HTML, goto_raises=False, pdf_raises=False):
        self._html = html
        self._goto_raises = goto_raises
        self._pdf_raises = pdf_raises
        self.goto_calls = 0
        self.goto_kwargs = []
        self.pdf_calls = []
        self.closed = False

    async def goto(self, url, **kwargs):
        self.goto_calls += 1
        self.goto_kwargs.append(kwargs)
        if self._goto_raises:
            raise RuntimeError("navigation failed")
        self.url = url

    async def content(self):
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        if self._pdf_raises:
            raise RuntimeError("pdf failed")
        Path(path).write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page_factory=None):
        self._page_factory = page_factory or FakePage
        self.pages = []

    async def new_page(self):
        page = self._page_factory()
        self.pages.append(page)
        return page


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


def _fully(result):
    return lj_archiver._post_fully_archived(result)


def run_archive(context, checkpoint, base_dir, post_info=None, **flags):
    kwargs = {
        "pdf": False,
        "md": False,
        "epub": False,
        "warc": False,
        "pdfa": False,
        "read_only": False,
    }
    kwargs.update(flags)
    return asyncio.run(
        lj_archiver.archive_post(
            context,
            dict(post_info or POST_INFO),
            base_dir,
            checkpoint,
            pbar=StubPBar(),
            **kwargs,
        )
    )


async def _embed_stub(soup, md_post_dir, date_str, write_files=True, post_url=""):
    # Mimic the real embed: it creates <md_post_dir>/images when writing.
    if write_files:
        (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
    return (0, [])


def _good_converter(pdf_path, pdfa_dir):
    pdfa_dir.mkdir(parents=True, exist_ok=True)
    out = pdfa_dir / pdf_path.name
    out.write_bytes(b"%PDF-1.7\n<</Type /Page>>\n%%EOF")
    return out


def test_pdfa_not_marked_done_when_conversion_fails(tmp_path, monkeypatch):
    # Updated for #4: pdfa requested but not satisfied -> failure, not checked.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(
        lj_archiver, "convert_pdf_to_pdfa", lambda pdf_path, pdfa_dir: None
    )
    cp = lj_archiver._empty_checkpoint()

    assert _fully(run_archive(FakeContext(), cp, tmp_path, pdf=True, pdfa=True)) is False

    assert len(list(tmp_path.rglob("*.pdf"))) == 1
    assert cp["pdfa_done"] == []
    assert cp["pdf_done"] == [URL]
    assert cp["checked"] == []
    assert cp["failed"].count(URL) == 1


def test_pdfa_marked_done_when_conversion_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", _good_converter)
    cp = lj_archiver._empty_checkpoint()

    assert _fully(run_archive(FakeContext(), cp, tmp_path, pdf=True, pdfa=True))

    assert len(list(tmp_path.rglob("*.pdf"))) == 2  # PDF + PDF/A
    assert cp["pdfa_done"] == [URL]
    assert cp["pdf_done"] == [URL]


def test_epub_only_no_md_file_and_no_duplicate_on_rerun(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()

    assert _fully(run_archive(FakeContext(), cp, tmp_path, md=False, epub=True))

    assert list(tmp_path.rglob("*.md")) == []
    assert cp["md_done"] == []
    assert cp["epub_data"] == []  # DB is authoritative, no checkpoint ref
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        loaded = store.get_post(URL)
    assert loaded is not None
    assert loaded["title"] == "T"
    assert loaded["date"] == "2020-01-01 10:00"
    assert "hello" in loaded["html"]
    assert loaded["images"] == []

    # Second run with the same args: preflight-complete, no page,
    # no duplicate DB entry.
    ctx2 = FakeContext()
    assert _fully(run_archive(ctx2, cp, tmp_path, md=False, epub=True))
    assert ctx2.pages == []

    assert list(tmp_path.rglob("*.md")) == []
    assert cp["md_done"] == []
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        assert len(store.list_posts()) == 1
    assert cp["checked"] == [URL]


def test_md_only_writes_md_and_no_epub_data(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()

    assert _fully(run_archive(FakeContext(), cp, tmp_path, md=True, epub=False))

    md_files = list(tmp_path.rglob("*.md"))
    assert len(md_files) == 1
    assert "hello" in md_files[0].read_text(encoding="utf-8")
    assert cp["epub_data"] == []
    assert cp["md_done"] == [URL]
    assert cp["checked"] == [URL]


def test_read_only_missing_files_returns_false_and_creates_no_files(
    tmp_path, monkeypatch
):
    # Read-only must verify requested formats exist on disk: with an
    # empty checkpoint and no files, the post is NOT archived.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", _good_converter)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext()

    result = run_archive(
        ctx,
        cp,
        tmp_path,
        pdf=True,
        md=True,
        epub=True,
        warc=True,
        pdfa=True,
        read_only=True,
    )

    assert _fully(result) is False
    assert ctx.pages == []  # preflight: read-only never opens a page
    assert list(tmp_path.rglob("*.pdf")) == []
    assert list(tmp_path.rglob("*.md")) == []
    assert list(tmp_path.rglob("*.warc")) == []


BASE = lj_archiver.post_filename_base(URL, "2020-01-01", "10:00", "T")
LEGACY_BASE = lj_archiver.legacy_filename_base("2020-01-01", "10:00", "T")


def _create_all_files(tmp_path):
    pdf = tmp_path / "pdf" / "2020" / f"{BASE}.pdf"
    pdfa = tmp_path / "pdfa" / "2020" / f"{BASE}.pdf"
    md = tmp_path / "md" / "2020" / f"{BASE}.md"
    warc = tmp_path / "warc" / "2020" / f"{BASE}.warc"
    for p in (pdf, pdfa):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_bytes(b"fake")
    lj_archiver.write_warc(warc, URL, "<html><body>x</body></html>",
                           "2020-01-01T10:00:00Z")
    (tmp_path / "md" / "2020" / BASE / "images").mkdir(parents=True, exist_ok=True)


def test_read_only_all_files_present_returns_true(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    _create_all_files(tmp_path)
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]
    cp["pdfa_done"] = [URL]
    cp["md_done"] = [URL]
    cp["warc_done"] = [URL]
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post({
            "url": URL, "title": "T", "date": "2020-01-01 10:00",
            "html": "<p>x</p>",
        }, [])
    ctx = FakeContext()
    assert _fully(run_archive(
        ctx, cp, tmp_path, pdf=True, md=True, epub=True, warc=True,
        pdfa=True, read_only=True
    ))
    assert ctx.pages == []


def test_read_only_pdf_done_but_file_missing_returns_false(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]  # checkpoint claims done, file was deleted
    assert _fully(run_archive(FakeContext(), cp, tmp_path, pdf=True, read_only=True)) is False
    # Same checkpoint state with the file present -> True.
    pdf = tmp_path / "pdf" / "2020" / f"{BASE}.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    assert _fully(run_archive(FakeContext(), cp, tmp_path, pdf=True, read_only=True))


def test_pdf_regenerated_when_file_missing_despite_done(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]
    ctx = FakeContext()
    assert _fully(run_archive(ctx, cp, tmp_path, pdf=True))
    assert len(ctx.pages[0].pdf_calls) == 1
    assert (tmp_path / "pdf" / "2020" / f"{BASE}.pdf").exists()


def test_warc_regenerated_when_file_missing_despite_done(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    cp["warc_done"] = [URL]
    assert _fully(run_archive(FakeContext(), cp, tmp_path, warc=True))
    assert (tmp_path / "warc" / "2020" / f"{BASE}.warc").exists()


def test_md_reembedded_when_md_file_missing_despite_done(tmp_path, monkeypatch):
    calls = {"n": 0}

    async def counting_embed(soup, md_post_dir, date_str, write_files=True, post_url=""):
        calls["n"] += 1
        if write_files:
            (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
        return (0, [])

    monkeypatch.setattr(lj_archiver, "embed_images_and_save", counting_embed)
    cp = lj_archiver._empty_checkpoint()
    cp["md_done"] = [URL]
    assert _fully(run_archive(FakeContext(), cp, tmp_path, md=True))
    assert calls["n"] == 1
    assert (tmp_path / "md" / "2020" / f"{BASE}.md").exists()


def test_failed_dedup_and_cleanup_on_success(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()

    failing = FakeContext(lambda: FakePage(goto_raises=True))
    assert _fully(run_archive(failing, cp, tmp_path, pdf=True)) is False
    assert cp["failed"].count(URL) == 1

    # Repeating the failure replaces the entry instead of appending another.
    assert _fully(run_archive(failing, cp, tmp_path, pdf=True)) is False
    assert len(cp["failed"]) == 1
    assert cp["failed"][0] == URL

    # A later success removes the failed entry for this url.
    assert _fully(run_archive(FakeContext(), cp, tmp_path, pdf=True))
    assert cp["failed"] == []
    assert cp["checked"] == [URL]

    # And checked stays deduplicated on a further success.
    assert _fully(run_archive(FakeContext(), cp, tmp_path, pdf=True))
    assert cp["checked"] == [URL]


# --- #4 per-format failures ------------------------------------------------

def test_pdf_failure_returns_false_and_keeps_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext(lambda: FakePage(pdf_raises=True))
    assert _fully(run_archive(ctx, cp, tmp_path, pdf=True)) is False
    assert cp["failed"].count(URL) == 1
    assert URL not in cp["checked"]
    assert URL not in cp["pdf_done"]


# --- #2 PDF/A retry --------------------------------------------------------

def test_pdfa_retried_when_pdf_already_done(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    calls = []

    def converter(pdf_path, pdfa_dir):
        calls.append((pdf_path, pdfa_dir))
        return _good_converter(pdf_path, pdfa_dir)

    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", converter)
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]
    pdf_path = tmp_path / "pdf" / "2020" / f"{BASE}.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    ctx = FakeContext()
    assert _fully(run_archive(ctx, cp, tmp_path, pdf=True, pdfa=True))
    assert len(calls) == 1
    assert cp["pdfa_done"] == [URL]
    assert ctx.pages == []  # PDF/A converted locally, no page


def test_pdfa_without_pdf_generates_pdf_and_converts(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    calls = []

    def converter(pdf_path, pdfa_dir):
        calls.append((pdf_path, pdfa_dir))
        return _good_converter(pdf_path, pdfa_dir)

    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", converter)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext()
    assert _fully(run_archive(ctx, cp, tmp_path, pdf=False, pdfa=True))
    assert len(ctx.pages[0].pdf_calls) == 1
    assert len(calls) == 1
    assert cp["pdfa_done"] == [URL]
    assert cp["pdf_done"] == [URL]


# --- #14 images not re-downloaded ------------------------------------------

def test_md_rerun_does_not_reembed_images(tmp_path, monkeypatch):
    calls = {"n": 0}

    async def counting_embed(soup, md_post_dir, date_str, write_files=True, post_url=""):
        calls["n"] += 1
        if write_files:
            (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
        return (0, [])

    monkeypatch.setattr(lj_archiver, "embed_images_and_save", counting_embed)
    cp = lj_archiver._empty_checkpoint()
    assert _fully(run_archive(
        FakeContext(), cp, tmp_path, md=True, pdf=False, epub=False
    ))
    assert calls["n"] == 1
    assert _fully(run_archive(
        FakeContext(), cp, tmp_path, md=True, pdf=False, epub=False
    ))
    assert calls["n"] == 1


def test_epub_rerun_does_not_reembed_images(tmp_path, monkeypatch):
    calls = {"n": 0}

    async def counting_embed(soup, md_post_dir, date_str, write_files=True, post_url=""):
        calls["n"] += 1
        if write_files:
            (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
        return (0, [])

    monkeypatch.setattr(lj_archiver, "embed_images_and_save", counting_embed)
    cp = lj_archiver._empty_checkpoint()
    assert _fully(run_archive(FakeContext(), cp, tmp_path, md=False, epub=True))
    assert calls["n"] == 1
    assert _fully(run_archive(FakeContext(), cp, tmp_path, md=False, epub=True))
    assert calls["n"] == 1


# --- #6 MD image links (real embed) ----------------------------------------

class _FakeImgResponse:
    status_code = 200
    content = b"\xff\xd8\xff\xe0IMG-BYTES"
    headers = {}

    def iter_content(self, chunk_size=65536):
        yield self.content

    def close(self):
        pass


def test_md_image_links_resolve_relative_to_md_file(tmp_path, monkeypatch):
    def fake_get(url, timeout=None, headers=None, **kwargs):
        return _FakeImgResponse()

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    html = (
        '<html><body><div class="entry-text">hi '
        '<img src="https://example.com/a.jpg"></div></body></html>'
    )
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext(lambda: FakePage(html=html))
    assert _fully(run_archive(ctx, cp, tmp_path, md=True, pdf=False, epub=False))

    md_files = list(tmp_path.rglob("*.md"))
    assert len(md_files) == 1
    md_file = md_files[0]
    content = md_file.read_text(encoding="utf-8")
    base = md_file.stem  # filename_base without .md
    # (a) link is ./<base>/images/<localname>
    assert f"./{base}/images/" in content
    # (b) resolving that relative path from the .md parent finds a real file
    import re as _re
    m = _re.search(r"\((\./[^)]*images/[^)]+)\)", content)
    assert m, content
    assert (md_file.parent / m.group(1)).exists()


# --- #9 lazy directory creation ---------------------------------------------

def test_epub_only_does_not_create_md_dir(tmp_path, monkeypatch):
    # Real embed with requests stubbed: epub-only run must not scatter
    # md/<year>/<base>/images/ but must still collect epub images.
    def fake_get(url, timeout=None, headers=None, **kwargs):
        return _FakeImgResponse()

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    html = (
        '<html><body><div class="entry-text">hi '
        '<img src="https://example.com/a.jpg"></div></body></html>'
    )
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext(lambda: FakePage(html=html))
    assert _fully(run_archive(
        ctx, cp, tmp_path, md=False, epub=True, pdf=False, warc=False
    ))

    assert not (tmp_path / "md").exists()
    assert list(tmp_path.rglob("*.md")) == []
    assert cp["epub_data"] == []
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        loaded = store.get_post(URL)
    assert loaded is not None
    assert len(loaded["images"]) == 1  # binary media stored for EPUB
    assert loaded["images"][0]["status"] == "downloaded"
    # src rewritten to the content-addressed media name in stored html
    assert "./images/" in loaded["html"]
    assert "2020-01-01-1.jpg" not in loaded["html"]


def test_no_pdf_dir_when_pdf_and_pdfa_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    assert _fully(run_archive(
        FakeContext(), cp, tmp_path, pdf=False, pdfa=False, md=True
    ))
    assert not (tmp_path / "pdf").exists()


def test_no_warc_dir_when_warc_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    assert _fully(run_archive(FakeContext(), cp, tmp_path, warc=False, md=True))
    assert not (tmp_path / "warc").exists()


# --- read_only EPUB book file ----------------------------------------------

def _cp_with_epub_entry(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post({
            "url": URL, "title": "T", "date": "2020-01-01 10:00",
            "html": "<p>x</p>",
        }, [])
    return cp


def test_read_only_epub_db_entry_present_returns_true(tmp_path, monkeypatch):
    # Per-post read-only EPUB completeness is the verified yearly-DB
    # entry; the yearly book file is checked per year by run().
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = _cp_with_epub_entry(tmp_path)
    ctx = FakeContext()
    assert _fully(run_archive(
        ctx, cp, tmp_path, epub=True, read_only=True
    ))
    assert ctx.pages == []


def test_read_only_epub_db_entry_missing_returns_false(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    assert _fully(run_archive(
        FakeContext(), cp, tmp_path, epub=True, read_only=True
    )) is False


# --- #8 archive_post goto timeout -------------------------------------------

def test_archive_post_goto_uses_default_page_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "DEFAULT_PAGE_TIMEOUT", 7.5)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext()
    assert _fully(run_archive(ctx, cp, tmp_path, pdf=True))
    assert ctx.pages[0].goto_kwargs
    assert ctx.pages[0].goto_kwargs[0].get("timeout") == 7500


# --- filename collisions: unique per-post names (issue #2) ---------------------

def test_two_posts_same_name_different_ids_do_not_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    info_a = {"url": "https://u.livejournal.com/111111.html",
              "date": "2020-01-01", "time": "10:00", "title": "T"}
    info_b = {"url": "https://u.livejournal.com/222222.html",
              "date": "2020-01-01", "time": "10:00", "title": "T"}
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(info_a), dict(info_b)]

    assert _fully(run_archive(FakeContext(), cp, tmp_path, info_a,
                       pdf=True, md=True, warc=True))
    assert _fully(run_archive(FakeContext(), cp, tmp_path, info_b,
                       pdf=True, md=True, warc=True))

    for ext in ("pdf", "md", "warc"):
        found = list(tmp_path.rglob(f"*.{ext}"))
        assert len(found) == 2, (ext, found)
    base_a = lj_archiver.post_filename_base(
        info_a["url"], "2020-01-01", "10:00", "T", posts=cp["posts"])
    assert (tmp_path / "pdf" / "2020" / f"{base_a}.pdf").exists()
    assert (tmp_path / "md" / "2020" / f"{base_a}.md").exists()
    assert (tmp_path / "warc" / "2020" / f"{base_a}.warc").exists()


def test_id_less_colliding_posts_write_distinct_n_files(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    info_b = {"url": "https://x.test/b-page",
              "date": "2020-01-01", "time": "10:00", "title": "T"}
    info_a = {"url": "https://x.test/a-page",
              "date": "2020-01-01", "time": "10:00", "title": "T"}
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(info_b), dict(info_a)]

    assert _fully(run_archive(FakeContext(), cp, tmp_path, info_b, pdf=True))
    assert _fully(run_archive(FakeContext(), cp, tmp_path, info_a, pdf=True))

    assert (tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.n1.pdf").exists()
    assert (tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.n2.pdf").exists()
    assert len(list(tmp_path.rglob("*.pdf"))) == 2


def _assert_warc_ok(path):
    assert lj_archiver._warc_file_present(path)


def _create_legacy_files(tmp_path):
    pdf = tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.pdf"
    warc = tmp_path / "warc" / "2020" / f"{LEGACY_BASE}.warc"
    md = tmp_path / "md" / "2020" / f"{LEGACY_BASE}.md"
    img = tmp_path / "md" / "2020" / LEGACY_BASE / "images" / "pic.jpg"
    for p in (pdf, warc, md, img):
        p.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    lj_archiver.write_warc(warc, URL, "<html><body>x</body></html>", "2020-01-01T10:00:00Z")
    md.write_text(f"![x](./{LEGACY_BASE}/images/pic.jpg)\n", encoding="utf-8")
    img.write_bytes(b"img")


def test_legacy_files_are_renamed_not_regenerated(tmp_path, monkeypatch):
    calls = {"n": 0}

    async def counting_embed(soup, md_post_dir, date_str, write_files=True, post_url=""):
        calls["n"] += 1
        if write_files:
            (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
        return (0, [])

    monkeypatch.setattr(lj_archiver, "embed_images_and_save", counting_embed)
    _create_legacy_files(tmp_path)
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(POST_INFO)]
    cp["pdf_done"] = [URL]
    cp["md_done"] = [URL]
    cp["warc_done"] = [URL]
    ctx = FakeContext()

    assert _fully(run_archive(ctx, cp, tmp_path, pdf=True, md=True, warc=True))

    assert ctx.pages == []  # renamed files counted complete, no visit
    assert calls["n"] == 0
    new_pdf = tmp_path / "pdf" / "2020" / f"{BASE}.pdf"
    new_md = tmp_path / "md" / "2020" / f"{BASE}.md"
    assert new_pdf.read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
    _assert_warc_ok(tmp_path / "warc" / "2020" / f"{BASE}.warc")
    assert not (tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.pdf").exists()
    assert not (tmp_path / "md" / "2020" / f"{LEGACY_BASE}.md").exists()
    content = new_md.read_text(encoding="utf-8")
    assert f"./{BASE}/images/pic.jpg" in content
    assert (tmp_path / "md" / "2020" / BASE / "images" / "pic.jpg").exists()


def test_read_only_accepts_legacy_files_and_renames_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    _create_legacy_files(tmp_path)
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]
    cp["md_done"] = [URL]
    cp["warc_done"] = [URL]
    ctx = FakeContext()

    assert _fully(run_archive(ctx, cp, tmp_path, pdf=True, md=True, warc=True,
                       read_only=True))

    assert (tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.pdf").exists()
    assert (tmp_path / "md" / "2020" / f"{LEGACY_BASE}.md").exists()
    assert not (tmp_path / "pdf" / "2020" / f"{BASE}.pdf").exists()
    assert ctx.pages == []


def test_past_collision_second_post_regenerates(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    info_a = {"url": "https://u.livejournal.com/111111.html",
              "date": "2020-01-01", "time": "10:00", "title": "T"}
    info_b = {"url": "https://u.livejournal.com/222222.html",
              "date": "2020-01-01", "time": "10:00", "title": "T"}
    legacy_pdf = tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.pdf"
    legacy_pdf.parent.mkdir(parents=True, exist_ok=True)
    legacy_pdf.write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(info_a), dict(info_b)]
    cp["pdf_done"] = [info_a["url"], info_b["url"]]

    ctx_a = FakeContext()
    assert _fully(run_archive(ctx_a, cp, tmp_path, info_a, pdf=True))
    assert ctx_a.pages == []  # renamed, not regenerated
    base_a = lj_archiver.post_filename_base(
        info_a["url"], "2020-01-01", "10:00", "T", posts=cp["posts"])
    assert (tmp_path / "pdf" / "2020" / f"{base_a}.pdf").read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"

    ctx_b = FakeContext()
    assert _fully(run_archive(ctx_b, cp, tmp_path, info_b, pdf=True))
    assert len(ctx_b.pages[0].pdf_calls) == 1  # legacy gone -> regenerate


def test_new_file_wins_over_legacy_when_both_exist(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    new_pdf = tmp_path / "pdf" / "2020" / f"{BASE}.pdf"
    legacy_pdf = tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.pdf"
    for p, data in ((new_pdf, b"%PDF-1.4\n<</Type /Page>>\n%%EOF"), (legacy_pdf, b"%PDF-1.7\n<</Type /Page>>\n%%EOF")):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]
    ctx = FakeContext()

    assert _fully(run_archive(ctx, cp, tmp_path, pdf=True))
    assert ctx.pages == []
    assert new_pdf.read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
    assert legacy_pdf.read_bytes() == b"%PDF-1.7\n<</Type /Page>>\n%%EOF"  # left untouched


# --- Task 3: structured per-format outcomes --------------------------------

def test_result_dict_pdf_created(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    result = run_archive(FakeContext(), cp, tmp_path, pdf=True)
    assert result == {"pdf": "created"}


def test_result_dict_pdf_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext(lambda: FakePage(pdf_raises=True))
    result = run_archive(ctx, cp, tmp_path, pdf=True)
    assert result == {"pdf": "failed"}


def test_result_pdfa_only_dependency_not_a_pdf_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", _good_converter)
    cp = lj_archiver._empty_checkpoint()
    result = run_archive(FakeContext(), cp, tmp_path, pdf=False, pdfa=True)
    assert result["pdfa"] == "created"
    assert "pdf" not in result
    assert result.get("pdf_dependency") is True


def test_result_empty_when_no_formats_requested(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    result = run_archive(FakeContext(), cp, tmp_path)
    assert result == {}
    assert _fully(result) is True


def test_id_less_single_post_keeps_legacy_filename_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    info = {"url": "https://x.test/page",
            "date": "2020-01-01", "time": "10:00", "title": "T"}
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(info)]

    assert _fully(run_archive(FakeContext(), cp, tmp_path, info, pdf=True))
    assert (tmp_path / "pdf" / "2020" / f"{LEGACY_BASE}.pdf").exists()
    assert not (tmp_path / "pdf" / "2020" / f"{BASE}.pdf").exists()

import asyncio
from pathlib import Path

import lj_archiver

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
    def __init__(self, html=POST_HTML, goto_raises=False):
        self._html = html
        self._goto_raises = goto_raises
        self.goto_calls = 0
        self.pdf_calls = []
        self.closed = False

    async def goto(self, url, **kwargs):
        self.goto_calls += 1
        if self._goto_raises:
            raise RuntimeError("navigation failed")
        self.url = url

    async def content(self):
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        Path(path).write_bytes(b"%PDF-fake")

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


def run_archive(context, checkpoint, base_dir, **flags):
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
            dict(POST_INFO),
            base_dir,
            checkpoint,
            pbar=StubPBar(),
            **kwargs,
        )
    )


async def _embed_stub(soup, md_post_dir, date_str):
    return (0, [])


def test_pdfa_not_marked_done_when_conversion_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(
        lj_archiver, "convert_pdf_to_pdfa", lambda pdf_path, pdfa_dir: None
    )
    cp = lj_archiver._empty_checkpoint()

    assert run_archive(FakeContext(), cp, tmp_path, pdf=True, pdfa=True) is True

    assert len(list(tmp_path.rglob("*.pdf"))) == 1
    assert cp["pdfa_done"] == []
    assert cp["pdf_done"] == [URL]
    assert cp["checked"] == [URL]
    assert cp["failed"] == []


def test_pdfa_marked_done_when_conversion_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(
        lj_archiver,
        "convert_pdf_to_pdfa",
        lambda pdf_path, pdfa_dir: pdfa_dir / pdf_path.name,
    )
    cp = lj_archiver._empty_checkpoint()

    assert run_archive(FakeContext(), cp, tmp_path, pdf=True, pdfa=True) is True

    assert len(list(tmp_path.rglob("*.pdf"))) == 1
    assert cp["pdfa_done"] == [URL]
    assert cp["pdf_done"] == [URL]


def test_epub_only_no_md_file_and_no_duplicate_on_rerun(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()

    assert run_archive(FakeContext(), cp, tmp_path, md=False, epub=True) is True

    assert list(tmp_path.rglob("*.md")) == []
    assert cp["md_done"] == []
    assert len(cp["epub_data"]) == 1
    entry = cp["epub_data"][0]
    assert entry["url"] == URL
    assert entry["title"] == "T"
    assert entry["date"] == "2020-01-01 10:00"
    assert "hello" in entry["html"]
    assert entry["images"] == []

    # Second run with the same args must not duplicate epub_data.
    assert run_archive(FakeContext(), cp, tmp_path, md=False, epub=True) is True

    assert list(tmp_path.rglob("*.md")) == []
    assert cp["md_done"] == []
    assert len(cp["epub_data"]) == 1
    assert cp["checked"] == [URL]


def test_md_only_writes_md_and_no_epub_data(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()

    assert run_archive(FakeContext(), cp, tmp_path, md=True, epub=False) is True

    md_files = list(tmp_path.rglob("*.md"))
    assert len(md_files) == 1
    assert "hello" in md_files[0].read_text(encoding="utf-8")
    assert cp["epub_data"] == []
    assert cp["md_done"] == [URL]
    assert cp["checked"] == [URL]


def test_read_only_creates_no_files(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setattr(
        lj_archiver,
        "convert_pdf_to_pdfa",
        lambda pdf_path, pdfa_dir: pdfa_dir / pdf_path.name,
    )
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

    assert result is True
    assert ctx.pages[0].goto_calls >= 1
    assert list(tmp_path.rglob("*.pdf")) == []
    assert list(tmp_path.rglob("*.md")) == []
    assert list(tmp_path.rglob("*.warc")) == []


def test_failed_dedup_and_cleanup_on_success(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()

    failing = FakeContext(lambda: FakePage(goto_raises=True))
    assert run_archive(failing, cp, tmp_path) is False
    assert len([e for e in cp["failed"] if e["url"] == URL]) == 1

    # Repeating the failure replaces the entry instead of appending another.
    assert run_archive(failing, cp, tmp_path) is False
    assert len(cp["failed"]) == 1
    assert cp["failed"][0]["url"] == URL

    # A later success removes the failed entry for this url.
    assert run_archive(FakeContext(), cp, tmp_path) is True
    assert cp["failed"] == []
    assert cp["checked"] == [URL]

    # And checked stays deduplicated on a further success.
    assert run_archive(FakeContext(), cp, tmp_path) is True
    assert cp["checked"] == [URL]

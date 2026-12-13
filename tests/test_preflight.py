"""Task 4: local preflight skips the browser for completed posts."""
from pathlib import Path

import lj_archiver
from test_archive_post import (
    BASE, URL, FakeContext, _cp_with_epub_entry, _embed_stub,
    _good_converter, run_archive,
)


def _write(path, data=b"fake-content"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _complete_cp(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = _cp_with_epub_entry(tmp_path)  # epub entry via legacy JSON
    cp["pdf_done"] = [URL]
    cp["pdfa_done"] = [URL]
    cp["md_done"] = [URL]
    cp["warc_done"] = [URL]
    _write(tmp_path / "pdf" / "2020" / f"{BASE}.pdf", b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    _write(tmp_path / "pdfa" / "2020" / f"{BASE}.pdf", b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    _write(tmp_path / "md" / "2020" / f"{BASE}.md", b"# hi")
    (tmp_path / "md" / "2020" / BASE / "images").mkdir(
        parents=True, exist_ok=True)
    lj_archiver.write_warc(tmp_path / "warc" / "2020" / f"{BASE}.warc",
                           URL, "<html><body>x</body></html>",
                           "2020-01-01T10:00:00Z")
    return cp


def test_fully_complete_post_creates_no_page(tmp_path, monkeypatch):
    cp = _complete_cp(tmp_path, monkeypatch)
    before = {str(p): p.read_bytes()
              for p in tmp_path.rglob("*") if p.is_file()}
    ctx = FakeContext()
    result = run_archive(ctx, cp, tmp_path, pdf=True, md=True, epub=True,
                         warc=True, pdfa=True)
    assert ctx.pages == []
    assert result == {"pdf": "reused", "pdfa": "reused", "md": "reused",
                      "epub": "reused", "warc": "reused"}
    after = {str(p): p.read_bytes()
             for p in tmp_path.rglob("*") if p.is_file()}
    assert after == before  # valid artifacts untouched


def test_missing_only_md_visits_once_and_skips_pdf(tmp_path, monkeypatch):
    cp = _complete_cp(tmp_path, monkeypatch)
    (tmp_path / "md" / "2020" / f"{BASE}.md").unlink()
    ctx = FakeContext()
    result = run_archive(ctx, cp, tmp_path, pdf=True, md=True, epub=True,
                         warc=True, pdfa=True)
    assert len(ctx.pages) == 1
    assert ctx.pages[0].pdf_calls == []
    assert result["md"] == "created"
    assert result["pdf"] == "reused"
    assert (tmp_path / "md" / "2020" / f"{BASE}.md").exists()


def test_missing_only_pdfa_converts_locally_no_page(tmp_path, monkeypatch):
    cp = _complete_cp(tmp_path, monkeypatch)
    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", _good_converter)
    (tmp_path / "pdfa" / "2020" / f"{BASE}.pdf").unlink()
    ctx = FakeContext()
    result = run_archive(ctx, cp, tmp_path, pdf=True, pdfa=True)
    assert ctx.pages == []
    assert result == {"pdf": "reused", "pdfa": "created"}
    assert (tmp_path / "pdfa" / "2020" / f"{BASE}.pdf").exists()


def test_zero_byte_pdf_is_regenerated(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]
    _write(tmp_path / "pdf" / "2020" / f"{BASE}.pdf", b"")
    ctx = FakeContext()
    result = run_archive(ctx, cp, tmp_path, pdf=True)
    assert len(ctx.pages) == 1
    assert len(ctx.pages[0].pdf_calls) == 1
    assert result == {"pdf": "created"}


def test_assess_checkpoint_listing_alone_never_complete(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["pdf_done"] = [URL]
    cp["md_done"] = [URL]
    assessment = lj_archiver.assess_post_outputs(
        tmp_path,
        {"url": URL, "date": "2020-01-01", "time": "10:00", "title": "T"},
        cp, pdf=True, md=True, epub=True, warc=True, pdfa=True)
    assert assessment == {"pdf": False, "pdfa": False, "md": False,
                          "epub": False, "warc": False}


def test_assess_returns_only_requested_formats(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    assessment = lj_archiver.assess_post_outputs(
        tmp_path,
        {"url": URL, "date": "2020-01-01", "time": "10:00", "title": "T"},
        cp, pdf=True, md=False, epub=False, warc=False, pdfa=False)
    assert set(assessment) == {"pdf"}


def test_readonly_missing_never_opens_page(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext()
    result = run_archive(ctx, cp, tmp_path, pdf=True, md=True,
                         read_only=True)
    assert ctx.pages == []
    assert result == {"pdf": "failed", "md": "failed"}

"""F6: atomic artifacts, manifest, PDF/PDF-A/WARC + image validation."""
import argparse
import asyncio
import base64
import hashlib
import os
import subprocess
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

import lj_archiver

VALID_PDF = b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
VALID_PDF2 = b"%PDF-1.7\n<</Type /Page /Count 1>>\nother\n%%EOF"
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-payload"
PNG = b"\x89PNG\r\n\x1a\n" + b"png-payload"
GIF = b"GIF89a" + b"gif-payload"
WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"webp-payload"
BMP = b"BM" + b"bmp-payload"


# ---------------------------------------------------------------- commit

def test_commit_artifact_success_returns_sha256(tmp_path):
    target = tmp_path / "a.pdf"
    sha = lj_archiver.commit_artifact(
        target, lambda tmp: Path(tmp).write_bytes(VALID_PDF),
        lambda tmp: True)
    assert sha == hashlib.sha256(VALID_PDF).hexdigest()
    assert target.read_bytes() == VALID_PDF
    assert list(tmp_path.glob(".*tmp*")) == []


def test_commit_artifact_validator_fail_preserves_previous(tmp_path):
    target = tmp_path / "a.pdf"
    target.write_bytes(b"previous-valid")
    with pytest.raises(ValueError):
        lj_archiver.commit_artifact(
            target, lambda tmp: Path(tmp).write_bytes(b"junk"),
            lambda tmp: False)
    assert target.read_bytes() == b"previous-valid"
    assert list(tmp_path.glob(".*tmp*")) == []
    assert [p.name for p in tmp_path.iterdir()] == ["a.pdf"]


def test_commit_artifact_replace_failure_preserves_previous(
        tmp_path, monkeypatch):
    target = tmp_path / "a.pdf"
    target.write_bytes(b"previous-valid")

    def boom(*args, **kwargs):
        raise OSError("replace blew up")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        lj_archiver.commit_artifact(
            target, lambda tmp: Path(tmp).write_bytes(VALID_PDF),
            lambda tmp: True)
    assert target.read_bytes() == b"previous-valid"
    assert list(tmp_path.glob(".*tmp*")) == []


def test_commit_artifact_async_success_and_failure(tmp_path):
    target = tmp_path / "p.pdf"
    target.write_bytes(b"old")

    async def good(tmp):
        Path(tmp).write_bytes(VALID_PDF)

    sha = asyncio.run(lj_archiver.commit_artifact_async(
        target, good, lambda tmp: True))
    assert sha == hashlib.sha256(VALID_PDF).hexdigest()
    assert target.read_bytes() == VALID_PDF

    async def bad(tmp):
        Path(tmp).write_bytes(b"junk")

    with pytest.raises(ValueError):
        asyncio.run(lj_archiver.commit_artifact_async(
            target, bad, lambda tmp: False))
    assert target.read_bytes() == VALID_PDF
    assert list(tmp_path.glob(".*tmp*")) == []


# ------------------------------------------------------------ pdf bytes

@pytest.mark.parametrize("data,expected", [
    (VALID_PDF, True),
    (VALID_PDF2, True),
    (b"%PDF-1.4\n<</Type /Pages /Count 3>>\n%%EOF", True),
    (b"%PDF-1.4\n<</Type /Page>>", False),          # no EOF
    (b"%PDF-1.4\nno pages here\n%%EOF", False),    # no page/count
    (b"%PDF-1.4\n<</Type /Pages /Count 0>>\n%%EOF", False),
    (b"junk", False),
    (b"", False),
    (b"%PDF-1.4", False),
])
def test_validate_pdf_bytes_matrix(data, expected):
    assert lj_archiver.validate_pdf_bytes(data) is expected


def test_validate_pdf_bytes_eof_must_be_near_end():
    data = b"%PDF-1.4\n<</Type /Page>>\n%%EOF\n" + b"x" * 5000
    assert lj_archiver.validate_pdf_bytes(data) is False


# ---------------------------------------------------------------- pdfa

def _patch_gs_present(monkeypatch):
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/gs" if name == "gs" else None)


def _fake_run_factory(payload, returncode=0, captured=None):
    def fake_run(args, **kwargs):
        if captured is not None:
            captured["args"] = list(args)
            captured["kwargs"] = dict(kwargs)
        out = None
        for arg in args:
            if isinstance(arg, str) and arg.startswith("-sOutputFile="):
                out = Path(arg.split("=", 1)[1])
        if out is not None and payload is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(payload)
        return subprocess.CompletedProcess(args, returncode)
    return fake_run


def test_convert_gs_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver.shutil, "which", lambda name: None)

    def explode(*args, **kwargs):
        raise AssertionError("gs must not run when missing")

    monkeypatch.setattr(lj_archiver.subprocess, "run", explode)
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    assert lj_archiver.convert_pdf_to_pdfa(src, tmp_path / "pdfa") is None


def test_convert_gs_nonzero_exit_returns_none(tmp_path, monkeypatch):
    _patch_gs_present(monkeypatch)
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        _fake_run_factory(b"partial junk", returncode=1))
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    out_dir = tmp_path / "pdfa"
    assert lj_archiver.convert_pdf_to_pdfa(src, out_dir) is None
    assert not (out_dir / "a.pdf").exists()


def test_convert_gs_timeout_returns_none(tmp_path, monkeypatch):
    _patch_gs_present(monkeypatch)

    def fake_run(args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="gs", timeout=kwargs.get("timeout"))

    monkeypatch.setattr(lj_archiver.subprocess, "run", fake_run)
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    assert lj_archiver.convert_pdf_to_pdfa(src, tmp_path / "pdfa") is None


def test_convert_gs_invalid_output_removed_returns_none(
        tmp_path, monkeypatch):
    _patch_gs_present(monkeypatch)
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        _fake_run_factory(b"junk-not-pdf"))
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    out_dir = tmp_path / "pdfa"
    assert lj_archiver.convert_pdf_to_pdfa(src, out_dir) is None
    assert not (out_dir / "a.pdf").exists()


def test_convert_gs_valid_output_and_config(tmp_path, monkeypatch):
    _patch_gs_present(monkeypatch)
    captured = {}
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        _fake_run_factory(VALID_PDF, captured=captured))
    monkeypatch.setenv("LJ_GS_TIMEOUT", "42")
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    out = lj_archiver.convert_pdf_to_pdfa(src, tmp_path / "pdfa")
    assert out is not None
    assert Path(out).read_bytes() == VALID_PDF
    args = captured["args"]
    assert "-dPDFA=2" in args
    assert "-sColorConversionStrategy=RGB" in args
    assert "-dPDFACompatibilityPolicy=1" in args
    assert "-dBATCH" in args
    assert "-dNOPAUSE" in args
    assert "-sDEVICE=pdfwrite" in args
    assert captured["kwargs"].get("timeout") == 42


def test_validate_pdfa_file_verapdf_gate(tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(VALID_PDF)
    # veraPDF absent -> structural only.
    monkeypatch.setattr(lj_archiver.shutil, "which", lambda name: None)
    assert lj_archiver.validate_pdfa_file(path) is True
    # veraPDF present and failing -> False.
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/verapdf" if name == "verapdf" else None)
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1))
    assert lj_archiver.validate_pdfa_file(path) is False
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0))
    assert lj_archiver.validate_pdfa_file(path) is True
    # Structural junk never passes, veraPDF or not.
    path.write_bytes(b"junk")
    assert lj_archiver.validate_pdfa_file(path) is False


# ------------------------------------------------------------------ warc

def _warc_digest(data):
    return "sha1:" + base64.b32encode(
        hashlib.sha1(data).digest()).decode("ascii")


def test_write_warc_digests(tmp_path):
    html = "<p>Мой пост</p>"
    path = tmp_path / "x.warc"
    lj_archiver.write_warc(path, URL, html, "2020-01-01T10:00:00Z")
    text = path.read_bytes().decode("utf-8")
    warcinfo_body = b"software: lj-archiver\r\n"
    assert "WARC-Block-Digest: " + _warc_digest(warcinfo_body) in text
    html_bytes = html.encode("utf-8")
    http_header = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(html_bytes)}\r\n\r\n"
    ).encode("utf-8")
    http_block = http_header + html_bytes
    assert "WARC-Block-Digest: " + _warc_digest(http_block) in text
    assert "WARC-Payload-Digest: " + _warc_digest(html_bytes) in text
    assert lj_archiver._warc_file_present(path) is True


# --------------------------------------------------------- image content

@pytest.mark.parametrize("data,mime,ok,expected_mime", [
    (JPEG, "image/jpeg", True, "image/jpeg"),
    (JPEG, "image/jpeg; charset=binary", True, "image/jpeg"),
    (JPEG, None, True, "image/jpeg"),
    (JPEG, "", True, "image/jpeg"),
    (PNG, "image/png", True, "image/png"),
    (PNG, "image/jpeg", False, None),
    (JPEG, "image/png", False, None),
    (GIF, "image/gif", True, "image/gif"),
    (WEBP, "image/webp", True, "image/webp"),
    (BMP, "image/bmp", True, "image/bmp"),
    (JPEG, "text/html", False, None),
    (b"<html>error page</html>", "text/html", False, None),
    (b"  \n<html>x</html>", None, False, None),
    (b"random-bytes", None, False, None),
    (b"", None, False, None),
    (b"random", "image/png", False, None),
])
def test_validate_image_content_matrix(data, mime, ok, expected_mime):
    result_ok, result_mime, error = lj_archiver._validate_image_content(
        data, mime)
    assert result_ok is ok
    assert result_mime == expected_mime
    assert bool(error) is (not ok)


def _embed(soup, md_dir, post_url="", write_files=True):
    return asyncio.run(lj_archiver.embed_images_and_save(
        soup, md_dir, "2020-01-01", write_files=write_files,
        post_url=post_url))


def _stub_fetch(monkeypatch, data=JPEG, declared=None, captured=None):
    async def fake_fetch(src):
        if captured is not None:
            captured.append(src)
        return {"data": data, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": declared}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)


def test_embed_rejects_html_body(tmp_path, monkeypatch):
    _stub_fetch(monkeypatch, data=b"<html>404 page</html>",
                declared="text/html")
    soup = BeautifulSoup(
        '<div><img src="https://example.com/a.jpg"></div>', "html.parser")
    md_dir = tmp_path / "post"
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 0
    assert len(records) == 1
    assert records[0]["status"] == "retryable_failed"
    assert "invalid image content" in records[0]["error"]
    assert records[0]["data"] is None
    assert not (md_dir / "images" / "2020-01-01-1.jpg").exists()
    assert soup.find("img")["src"] == "https://example.com/a.jpg"


def test_embed_srcset_picks_widest(tmp_path, monkeypatch):
    captured = []
    _stub_fetch(monkeypatch, captured=captured)
    soup = BeautifulSoup(
        '<div><img src="https://example.com/small.jpg" '
        'srcset="https://example.com/small.jpg 400w, '
        'https://example.com/large.jpg 1200w, '
        'https://example.com/mid.jpg 800w"></div>', "html.parser")
    downloaded, records = _embed(soup, tmp_path / "post")
    assert downloaded == 1
    assert captured == ["https://example.com/large.jpg"]
    assert records[0]["source_url"] == "https://example.com/large.jpg"


def test_embed_srcset_picks_largest_density_without_widths(
        tmp_path, monkeypatch):
    captured = []
    _stub_fetch(monkeypatch, captured=captured)
    soup = BeautifulSoup(
        '<div><img srcset="a.jpg 1x, b.jpg 3x, c.jpg 2x"></div>',
        "html.parser")
    downloaded, _records = _embed(
        soup, tmp_path / "post", post_url="https://example.com/p/")
    assert downloaded == 1
    assert captured == ["https://example.com/p/b.jpg"]


def test_embed_picture_source_srcset(tmp_path, monkeypatch):
    captured = []
    _stub_fetch(monkeypatch, captured=captured)
    soup = BeautifulSoup(
        '<picture><source srcset="https://example.com/wide.jpg 900w, '
        'https://example.com/narrow.jpg 300w">'
        '<img src="https://example.com/fallback.jpg"></picture>',
        "html.parser")
    downloaded, _records = _embed(soup, tmp_path / "post")
    assert downloaded == 1
    assert captured == ["https://example.com/wide.jpg"]


def test_embed_data_src_used_when_src_empty(tmp_path, monkeypatch):
    captured = []
    _stub_fetch(monkeypatch, captured=captured)
    soup = BeautifulSoup(
        '<div><img src="" data-src="https://example.com/lazy.jpg"></div>',
        "html.parser")
    downloaded, _records = _embed(soup, tmp_path / "post")
    assert downloaded == 1
    assert captured == ["https://example.com/lazy.jpg"]


def test_embed_data_original_used_when_no_src(tmp_path, monkeypatch):
    captured = []
    _stub_fetch(monkeypatch, captured=captured)
    soup = BeautifulSoup(
        '<div><img data-original="https://example.com/orig.jpg"></div>',
        "html.parser")
    downloaded, _records = _embed(soup, tmp_path / "post")
    assert downloaded == 1
    assert captured == ["https://example.com/orig.jpg"]


def test_embed_relative_src_resolved_against_post_url(
        tmp_path, monkeypatch):
    captured = []
    _stub_fetch(monkeypatch, captured=captured)
    soup = BeautifulSoup(
        '<div><img src="images/pic.jpg"></div>', "html.parser")
    downloaded, _records = _embed(
        soup, tmp_path / "post",
        post_url="https://example.com/blog/post.html")
    assert downloaded == 1
    assert captured == ["https://example.com/blog/images/pic.jpg"]


# ---------------------------------------------------------------- manifest

URL = "https://u.livejournal.com/2020/01/01/1.html"
POST_INFO = {"url": URL, "date": "2020-01-01", "time": "10:00", "title": "T"}
POST_HTML = '<html><body><div class="entry-text">hello</div></body></html>'


class FakePage:
    async def goto(self, url, **kwargs):
        self.url = url
        return None

    async def content(self):
        return POST_HTML

    async def wait_for_timeout(self, timeout):
        return None

    async def pdf(self, path=None, **kwargs):
        Path(path).write_bytes(VALID_PDF)

    async def close(self):
        pass


class FakeContext:
    async def new_page(self):
        return FakePage()


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


async def _embed_stub(soup, md_post_dir, date_str, write_files=True,
                      post_url=""):
    if write_files:
        (Path(md_post_dir) / "images").mkdir(
            parents=True, exist_ok=True)
    return (0, [])


def test_record_artifact_shape():
    cp = lj_archiver._empty_checkpoint()
    lj_archiver.record_artifact(
        cp, "pid1", "pdf", "abc123", "fp9", "2020-01-01T00:00:00Z")
    assert cp["artifacts"]["pid1"]["pdf"] == {
        "sha256": "abc123", "source_fingerprint": "fp9",
        "generated_at": "2020-01-01T00:00:00Z", "valid": True}


def test_archive_post_records_manifest_and_assess_detects_tamper(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    result = asyncio.run(lj_archiver.archive_post(
        FakeContext(), dict(POST_INFO), tmp_path, cp,
        pdf=True, md=True, epub=False, warc=True, pdfa=False,
        read_only=False, pbar=StubPBar()))
    assert lj_archiver._post_fully_archived(result)
    pid = lj_archiver.post_identity_key(POST_INFO)
    paths = lj_archiver._post_paths(tmp_path, POST_INFO, cp)
    for fmt, key in (("pdf", "post_pdf_path"), ("md", "post_md_path"),
                     ("warc", "warc_path")):
        entry = cp["artifacts"][pid][fmt]
        assert entry["sha256"] == hashlib.sha256(
            paths[key].read_bytes()).hexdigest()
        assert entry["valid"] is True
        assert entry["generated_at"]

    manifest = cp["artifacts"][pid]
    assess = lj_archiver.assess_post_outputs(
        tmp_path, POST_INFO, cp, pdf=True, md=False, epub=False,
        warc=False, pdfa=False, manifest=manifest)
    assert assess["pdf"] is True
    # Tamper with another structurally-valid PDF: only the manifest
    # hash can tell it apart from the recorded artifact.
    paths["post_pdf_path"].write_bytes(VALID_PDF2)
    assert lj_archiver.assess_post_outputs(
        tmp_path, POST_INFO, cp, pdf=True, md=False, epub=False,
        warc=False, pdfa=False)["pdf"] is True
    assert lj_archiver.assess_post_outputs(
        tmp_path, POST_INFO, cp, pdf=True, md=False, epub=False,
        warc=False, pdfa=False, manifest=manifest)["pdf"] is False


# ------------------------------------------------------------- headless rule

def _run_args(tmp_path, **over):
    args = argparse.Namespace(
        output=str(tmp_path), verbose=False,
        start_year=2020, end_year=2020,
        pdf=True, md=False, epub=False, warc=False, pdfa=False,
        read_only=False, headless=False,
        username="alice", password="secret",
    )
    for key, value in over.items():
        setattr(args, key, value)
    return args


@pytest.mark.parametrize("over", [{"pdf": True}, {"pdf": False, "pdfa": True}])
def test_run_no_headless_with_pdf_returns_1_before_browser(
        tmp_path, monkeypatch, over):
    def explode():
        raise AssertionError("playwright must never start")

    monkeypatch.setattr(lj_archiver, "async_playwright", explode)
    code = asyncio.run(lj_archiver.run(_run_args(tmp_path, **over)))
    assert code == 1

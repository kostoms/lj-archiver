"""Cross-format regression coverage (review12 §6): PDF, PDF/A, Markdown,
WARC and cross-format consistency.

Everything here is offline and deterministic: no network, no Chromium,
no LiveJournal. A controlled fake Playwright page feeds the production
paths, the optional ``pypdf`` deep parse stays hidden (conftest) so
PDF validation is structural-only unless a test un-hides it itself, and
external tools (Ghostscript, veraPDF) are faked through
``shutil.which``/``subprocess.run`` so the tests never depend on what
happens to be installed on the machine.

Gaps this file adds (all already-passing behaviour, not new logic):
- PDF: real minimal PDF bytes through ``page.pdf`` ->
  ``commit_artifact_async``, manifest hash parity, a failed generation
  preserving the previous valid PDF and its manifest/fingerprint, a
  corrupt existing PDF being detected and regenerated, and invalid
  bytes never being published.
- PDF/A: every Ghostscript failure mode plus a veraPDF rejection publish
  no invalid file and preserve the previous valid one; the manifest stores
  only ``validated``/``unverified`` (never ``invalid``); no new default
  dependency.
- Markdown: front matter edge cases (quoting, colons, Unicode, omission,
  ``comment_count`` 0 vs unavailable), body + comments rendering, image
  link paths, failed-image behaviour (one remote link, no local file,
  still recoverable), and a failed write preserving the previous
  Markdown.
- WARC: full record framing (order, headers, ``Content-Length``, HTTP
  wrapper, record IDs, both digests recomputed independently), corrupt
  files detected and regenerated, a failed writer preserving the previous
  WARC, and legacy-named files migrated instead of rewritten.
- Cross-format: one capture yields coherent outputs, captured HTML is not
  mutated per format, one format failing leaves the others intact, and the
  refresh fingerprint is not advanced past a successful commit.
"""

import asyncio
import base64
import hashlib
import importlib
import json
import subprocess
import uuid
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

import lj_archiver

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
# A genuine one-page PDF 1.4 document (catalog, page tree, content
# stream, font, xref, trailer) — the same real bytes the optional
# real-pypdf integration environment validates. Used as the "browser"
# output so the commit/validate path sees real PDF bytes.
REAL_PDF_BYTES = (FIXTURE_DIR / "minimal_one_page.pdf").read_bytes()
# Structurally broken but header-valid: rejected by validate_pdf_bytes.
NOT_A_PDF = b"%PDF-1.4\ntruncated before the trailer\n"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"jpeg-payload-bytes"

URL = "https://alice.livejournal.com/4242.html"
POST_INFO = {"url": URL, "date": "2020-01-01", "time": "10:00",
             "title": "T"}
# Comments markup matches tests/fixtures/comments_ordinary.html (two
# b-comment nodes), so the real extraction path yields count=2.
PAGE_HTML = (
    '<html><head><title>T</title></head><body>'
    '<div class="entry-text"><p>Entry body</p>'
    '<img src="https://example.com/pic.jpg" alt="a picture"></div>'
    '<div class="comments-wrapper" id="comments"><div class="b-tree">'
    '<div class="b-comment" id="ljc_101">'
    '<div class="b-comment-text">First comment</div></div>'
    '<div class="b-comment" id="ljc_102">'
    '<div class="b-comment-text">Second comment</div></div>'
    '</div></div></body></html>'
)
NO_COMMENTS_HTML = (
    '<html><body><div class="entry-text"><p>Entry body</p></div></body></html>'
)
OLD_HTML = (
    '<html><body><div class="entry-text"><p>Old body</p></div></body></html>'
)


class _FakePage:
    """Controlled Playwright page: real PDF bytes, or a chosen failure."""

    def __init__(self, html=PAGE_HTML, *, pdf_bytes=REAL_PDF_BYTES,
                 pdf_raises=None):
        self._html = html
        self._pdf_bytes = pdf_bytes
        self._pdf_raises = pdf_raises
        self.goto_urls = []
        self.pdf_calls = []
        self.content_calls = 0
        self.closed = False

    async def goto(self, url, **kwargs):
        self.goto_urls.append(url)
        return None

    async def content(self):
        self.content_calls += 1
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def evaluate(self, script):
        return 1000

    async def query_selector_all(self, selector):
        return []

    async def go_back(self):
        return None

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        if self._pdf_raises is not None:
            raise self._pdf_raises
        Path(path).write_bytes(self._pdf_bytes)

    async def close(self):
        self.closed = True


class _FakeContext:
    def __init__(self, page):
        self._page = page
        self.pages = []

    async def new_page(self):
        self.pages.append(self._page)
        return self._page


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path) -> str:
    return lj_archiver._sha256_file(path)


def _warc_digest(data: bytes) -> str:
    return "sha1:" + base64.b32encode(
        hashlib.sha1(data).digest()).decode("ascii")


def _parse_warc_records(data: bytes):
    """Independent WARC 1.0 reader: (headers, body) per record.

    Recomputes nothing; only splits on the declared ``Content-Length``
    and insists on the ``\\r\\n\\r\\n`` record separators, so a wrong
    length or a missing separator makes this helper raise instead of
    silently agreeing with the writer.
    """
    assert data.startswith(b"WARC/1.0\r\n")
    records = []
    pos = 0
    while pos < len(data):
        if data[pos:pos + 2] == b"\r\n":
            pos += 2
            continue
        if data[pos:pos + 1] == b"\r\n":
            raise AssertionError("stray single CRLF between records")
        end = data.find(b"\r\n\r\n", pos)
        assert end != -1, "record header never terminates"
        header_lines = data[pos:end].decode("utf-8").split("\r\n")
        assert header_lines[0] == "WARC/1.0"
        headers = {}
        for line in header_lines[1:]:
            key, sep, value = line.partition(":")
            assert sep, f"malformed WARC header line: {line!r}"
            headers[key.strip()] = value.strip()
        length = int(headers["Content-Length"])
        body_start = end + 4
        body = data[body_start:body_start + length]
        assert len(body) == length, "Content-Length overruns the file"
        assert data[body_start + length:body_start + length + 4] == \
            b"\r\n\r\n", "record body is not followed by CRLFCRLF"
        records.append((headers, body))
        pos = body_start + length + 4
    return records


def _capture_fp(post: dict, page_html: str) -> str:
    """The fingerprint archive_post computes for this capture (F4).

    Rebuilt from the same inputs the production path uses: the entry
    markup, the extracted comments fragment, the extracted meta, and
    the embed pipeline's image candidate rules.
    """
    soup = BeautifulSoup(page_html, "html.parser")
    entry = soup.select_one("div.entry-text")
    comments = lj_archiver.extract_comments_structured(
        soup)["comments_html"]
    meta = lj_archiver.extract_post_meta(soup)
    return lj_archiver.calculate_content_fingerprint({
        "html": str(entry), "comments": comments,
        "title": meta.get("title") or post["title"],
        "date": post["date"], "time": post["time"],
        "tags": meta["tags"], "security": meta["security"],
        "images": lj_archiver._image_candidate_urls(entry, post["url"]),
    })


def _paths_for(base_dir, post):
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(post)]
    return lj_archiver._post_paths(base_dir, post, cp)


def _new_checkpoint(post):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(post)]
    return cp


def _record(cp, post, fmt, path, fingerprint):
    return lj_archiver.record_artifact(
        cp, lj_archiver.post_identity_key(post), fmt,
        _sha256_file(path), fingerprint, "2020-01-01T00:00:00Z")


def _manifest(cp, post, fmt):
    return cp["artifacts"][lj_archiver.post_identity_key(post)][fmt]


def _seed_db(base_dir, post, fingerprint, html=OLD_HTML):
    """One yearly-DB source row carrying a known fingerprint."""
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(base_dir, year) as store:
        pid = store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": html, "fingerprint": fingerprint,
            "last_checked_at": "2000-01-01T00:00:00+00:00",
            "source_status": "ok",
        }, [])
    return pid


def _db_post(base_dir, post):
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(base_dir, year, create=False) as store:
        return store.get_post(post["url"])


def _write_md(paths, text="# old\n"):
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_md_path"].write_text(text, encoding="utf-8")
    (paths["md_post_dir"] / "images").mkdir(parents=True, exist_ok=True)


def _seed_complete(base_dir, post, fingerprint, *, pdf=True, pdfa=False,
                   md=True, warc=True, html=OLD_HTML):
    """A fully archived post on disk plus matching manifest entries."""
    cp = _new_checkpoint(post)
    pid = _seed_db(base_dir, post, fingerprint, html=html)
    paths = _paths_for(base_dir, post)
    if pdf:
        paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
        paths["post_pdf_path"].write_bytes(REAL_PDF_BYTES)
        _record(cp, post, "pdf", paths["post_pdf_path"], fingerprint)
    if pdfa:
        paths["pdfa_path"].parent.mkdir(parents=True, exist_ok=True)
        paths["pdfa_path"].write_bytes(REAL_PDF_BYTES)
        _record(cp, post, "pdfa", paths["pdfa_path"], fingerprint)
    if md:
        _write_md(paths)
        _record(cp, post, "md", paths["post_md_path"], fingerprint)
    if warc:
        paths["warc_path"].parent.mkdir(parents=True, exist_ok=True)
        lj_archiver.write_warc(
            paths["warc_path"], post["url"], html, "2020-01-01T00:00:00Z")
        _record(cp, post, "warc", paths["warc_path"], fingerprint)
    return cp, pid, paths


def _run_archive(context, cp, base_dir, post=None, **flags):
    kwargs = {"pdf": False, "pdfa": False, "md": False, "epub": False,
              "warc": False, "read_only": False, "refresh_post": False}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        context, dict(post or POST_INFO), base_dir, cp,
        pbar=StubPBar(), **kwargs))


async def _embed_images(soup, md_post_dir, date_str, write_files=True,
                        post_url="", **kwargs):
    """Mirror the real embed pipeline's MD side for stubbed tests.

    Creates <md_post_dir>/images and one local file per <img>, exactly
    like production (needed for MD completeness checks).
    """
    if write_files:
        images = Path(md_post_dir) / "images"
        images.mkdir(parents=True, exist_ok=True)
        for idx, img in enumerate(soup.find_all("img"), start=1):
            (images / f"{date_str}-{idx}.jpg").write_bytes(JPEG)
            img["src"] = f"./images/{date_str}-{idx}.jpg"
    return (len(soup.find_all("img")), [])


def _stub_fetch(monkeypatch, data=JPEG, declared=None, error=None,
                status="downloaded"):
    async def fake_fetch(src):
        if error is not None:
            return {"status": status, "error": error, "attempts": 2,
                    "data": None}
        return {"data": data, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": declared}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)


def _no_leftovers(directory: Path):
    return sorted(p.name for p in directory.glob(".*tmp*"))


def _patch_gs(monkeypatch, present=True, verapdf=False):
    """gs/verapdf presence only; subprocess.run is set separately."""
    def fake_which(name):
        if name in ("gs", "gswin64c"):
            return "/fake/gs" if present else None
        if name == "verapdf":
            return "/fake/verapdf" if verapdf else None
        return None

    monkeypatch.setattr(lj_archiver.shutil, "which", fake_which)


def _gs_run_factory(mode, payload=REAL_PDF_BYTES, verapdf_code=0):
    """Fake subprocess.run for Ghostscript/veraPDF.

    mode: valid | nonzero | timeout | invalid (gs wrote junk) |
    oserror (FileNotFoundError). verapdf answers with verapdf_code.
    """
    def fake_run(args, **kwargs):
        argv = list(args)
        if argv and argv[0] == "verapdf":
            return subprocess.CompletedProcess(argv, verapdf_code)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(cmd=argv,
                                            timeout=kwargs.get("timeout"))
        if mode == "oserror":
            raise FileNotFoundError("gs vanished")
        out = None
        for arg in argv:
            if isinstance(arg, str) and arg.startswith("-sOutputFile="):
                out = Path(arg.split("=", 1)[1])
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(payload if mode == "valid"
                            else b"gs-error-output-not-a-pdf")
        return subprocess.CompletedProcess(argv, 0 if mode == "valid" else 1)
    return fake_run


# =====================================================================
# PDF
# =====================================================================

def test_pdf_path_writes_real_bytes_and_manifest_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    page = _FakePage(NO_COMMENTS_HTML)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True)

    assert result["pdf"] == "created"
    assert lj_archiver._post_fully_archived(result)
    paths = _paths_for(tmp_path, POST_INFO)
    # The committed artifact is the real PDF the page produced.
    assert paths["post_pdf_path"].read_bytes() == REAL_PDF_BYTES
    assert len(REAL_PDF_BYTES) > 400  # a real document, not a stub
    assert lj_archiver.validate_pdf_bytes(REAL_PDF_BYTES) is True
    # Manifest hash matches the final committed artifact byte for byte.
    entry = _manifest(cp, POST_INFO, "pdf")
    assert entry["sha256"] == _sha256_file(paths["post_pdf_path"])
    assert entry["source_fingerprint"] == _capture_fp(
        POST_INFO, NO_COMMENTS_HTML)
    assert entry["valid"] is True
    assert cp["pdf_done"] == [URL]
    assert _no_leftovers(paths["pdf_dir"]) == []


def test_invalid_pdf_bytes_are_never_published(tmp_path, monkeypatch):
    # page.pdf "succeeds" but yields junk: validation must fail closed,
    # publish nothing, and record a failure instead.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    page = _FakePage(NO_COMMENTS_HTML, pdf_bytes=NOT_A_PDF)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True)

    assert result["pdf"] == "failed"
    paths = _paths_for(tmp_path, POST_INFO)
    assert not paths["post_pdf_path"].exists()
    assert cp["pdf_done"] == []
    assert "pdf" not in (cp.get("artifacts") or {}).get(
        lj_archiver.post_identity_key(POST_INFO), {})
    assert _no_leftovers(paths["pdf_dir"]) == []


def test_failed_pdf_generation_preserves_previous_valid_pdf_and_manifest(
        tmp_path, monkeypatch):
    # Refresh-changed capture with a failing page.pdf: the previous
    # valid PDF survives untouched and neither the manifest hash nor
    # the stored fingerprint moves forward.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(
        tmp_path, POST_INFO, old_fp, pdf=True, pdfa=False, md=False,
        warc=False)
    before = paths["post_pdf_path"].read_bytes()
    mtime_before = paths["post_pdf_path"].stat().st_mtime_ns
    manifest_before = dict(_manifest(cp, POST_INFO, "pdf"))
    page = _FakePage(PAGE_HTML, pdf_raises=RuntimeError("pdf blew up"))

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True,
                          refresh_post=True)

    assert result["pdf"] == "failed"
    assert lj_archiver._post_fully_archived(result) is False
    assert paths["post_pdf_path"].read_bytes() == before
    assert paths["post_pdf_path"].stat().st_mtime_ns == mtime_before
    assert _manifest(cp, POST_INFO, "pdf") == manifest_before
    assert URL not in cp["pdf_done"]
    assert _no_leftovers(paths["pdf_dir"]) == []


def test_corrupt_existing_pdf_is_detected_and_regenerated(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    cp, _pid, paths = _seed_complete(
        tmp_path, POST_INFO, "old-fp", pdf=True, pdfa=False, md=False,
        warc=False)
    # Tamper with the artifact: structurally invalid AND hash-stale.
    paths["post_pdf_path"].write_bytes(NOT_A_PDF)
    page = _FakePage(NO_COMMENTS_HTML)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True)

    assert result["pdf"] == "created"
    assert paths["post_pdf_path"].read_bytes() == REAL_PDF_BYTES
    assert _manifest(cp, POST_INFO, "pdf")["sha256"] == _sha256_file(
        paths["post_pdf_path"])
    assert page.pdf_calls, "corrupt PDF must be regenerated"


def test_missing_pdf_is_regenerated_from_the_live_page(tmp_path,
                                                       monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    cp = _new_checkpoint(POST_INFO)
    page = _FakePage(NO_COMMENTS_HTML)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True)

    assert result["pdf"] == "created"
    assert len(page.goto_urls) == 1
    paths = _paths_for(tmp_path, POST_INFO)
    assert paths["post_pdf_path"].read_bytes() == REAL_PDF_BYTES


def test_valid_pdf_is_reused_without_a_page(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, fp, pdf=True,
                                     pdfa=False, md=False, warc=False)
    page = _FakePage(NO_COMMENTS_HTML)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True)

    assert result["pdf"] == "reused"
    assert page.goto_urls == []
    assert page.pdf_calls == []
    assert paths["post_pdf_path"].read_bytes() == REAL_PDF_BYTES


# =====================================================================
# PDF/A
# =====================================================================

@pytest.mark.parametrize("mode", ["missing", "nonzero", "timeout",
                                  "invalid", "oserror"])
def test_pdfa_failure_modes_publish_nothing_and_preserve_previous(
        tmp_path, monkeypatch, mode):
    # Every external-tool/step failure must leave the previously valid
    # PDF/A and its manifest entry exactly as they were.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=True,
                                     pdfa=True, md=False, warc=False)
    before = paths["pdfa_path"].read_bytes()
    mtime_before = paths["pdfa_path"].stat().st_mtime_ns
    manifest_before = dict(_manifest(cp, POST_INFO, "pdfa"))
    _patch_gs(monkeypatch, present=(mode != "missing"))
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _gs_run_factory(mode))
    page = _FakePage(PAGE_HTML)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True,
                          pdfa=True, refresh_post=True)

    assert result["pdfa"] == "failed"
    assert paths["pdfa_path"].read_bytes() == before
    assert paths["pdfa_path"].stat().st_mtime_ns == mtime_before
    assert _manifest(cp, POST_INFO, "pdfa") == manifest_before
    assert URL not in cp["pdfa_done"]
    assert "validation" not in manifest_before
    assert _no_leftovers(paths["pdfa_dir"]) == []


def test_pdfa_verapdf_rejection_publishes_nothing(tmp_path, monkeypatch):
    # Ghostscript succeeds, veraPDF is on PATH and rejects: no invalid
    # file may be published and the level must be reported as None.
    _patch_gs(monkeypatch, present=True, verapdf=True)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _gs_run_factory("valid", verapdf_code=1))
    src = tmp_path / "a.pdf"
    src.write_bytes(REAL_PDF_BYTES)
    out_dir = tmp_path / "pdfa"

    assert lj_archiver.convert_pdf_to_pdfa(src, out_dir) is None
    assert not (out_dir / "a.pdf").exists()
    assert _no_leftovers(out_dir) == []
    assert lj_archiver.validate_pdfa_level(out_dir / "a.pdf") is None


def test_pdfa_manifest_level_is_validated_or_unverified_only(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    _patch_gs(monkeypatch, present=True, verapdf=False)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _gs_run_factory("valid"))
    cp = _new_checkpoint(POST_INFO)
    paths = _paths_for(tmp_path, POST_INFO)
    paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_pdf_path"].write_bytes(REAL_PDF_BYTES)

    result = _run_archive(_FakeContext(_FakePage(NO_COMMENTS_HTML)),
                          cp, tmp_path, pdf=True, pdfa=True)

    assert result["pdfa"] == "created"
    entry = _manifest(cp, POST_INFO, "pdfa")
    # veraPDF absent -> structural only, reported as "unverified".
    assert entry["validation"] == "unverified"
    assert entry["validation"] in ("validated", "unverified")
    assert paths["pdfa_path"].read_bytes() == REAL_PDF_BYTES
    assert entry["sha256"] == _sha256_file(paths["pdfa_path"])


def test_pdfa_level_none_never_reaches_the_manifest(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=True,
                                     pdfa=True, md=False, warc=False)
    before = paths["pdfa_path"].read_bytes()
    _patch_gs(monkeypatch, present=True, verapdf=True)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _gs_run_factory("valid", verapdf_code=7))

    result = _run_archive(_FakeContext(_FakePage(NO_COMMENTS_HTML)), cp,
                          tmp_path, pdf=True, pdfa=True, refresh_post=True)

    assert result["pdfa"] == "failed"
    assert paths["pdfa_path"].read_bytes() == before
    # No level was recorded for the failed conversion, and "invalid"
    # is not a manifest value anywhere in the checkpoint.
    assert "validation" not in _manifest(cp, POST_INFO, "pdfa")
    assert "invalid" not in json.dumps(cp.get("artifacts"))


def test_pdfa_invalid_candidate_counts_missing_and_regenerates(
        tmp_path, monkeypatch):
    # A PDF/A file that is not a valid PDF must count missing in the
    # local preflight and be converted from the existing PDF.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    _patch_gs(monkeypatch, present=True)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _gs_run_factory("valid"))
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=True,
                                     pdfa=True, md=False, warc=False)
    paths["pdfa_path"].write_bytes(NOT_A_PDF)

    result = _run_archive(_FakeContext(_FakePage(NO_COMMENTS_HTML)), cp,
                          tmp_path, pdf=True, pdfa=True)

    assert result["pdfa"] == "created"
    assert lj_archiver.validate_pdf_bytes(
        paths["pdfa_path"].read_bytes()) is True
    # PDF was already valid and unchanged: no page visit at all.
    assert _manifest(cp, POST_INFO, "pdfa")["sha256"] == _sha256_file(
        paths["pdfa_path"])


# =====================================================================
# Markdown
# =====================================================================

@pytest.mark.parametrize("title", [
    'He said "hi": yes',
    "colon: and #hash",
    "unicode: Моя запись ✓",
    "trailing space ",
    "back\\slash and 'single'",
])
def test_front_matter_quotes_roundtrip(title):
    fm = lj_archiver.build_markdown_front_matter(
        title=title, date="2020-01-01", time="10:00", url=URL,
        post_id="4242", tags=["alpha", "beta"], security="friends-only",
        comment_count=3)
    line = next(x for x in fm.splitlines() if x.startswith("title: "))
    assert json.loads(line[len("title: "):]) == title


def test_front_matter_key_order_and_json_quoting():
    fm = lj_archiver.build_markdown_front_matter(
        title="T", date="2020-01-01", time="10:00", url=URL,
        post_id="4242", tags=["alpha"], security="public",
        comment_count=0)
    keys = [x.split(":", 1)[0] for x in fm.splitlines()
            if x and x != "---"]
    assert keys == ["title", "date", "time", "url", "post_id", "tags",
                    "security", "comment_count"]
    # Every value is JSON-encoded (a double-quoted scalar, or a flow
    # sequence for a tag list) so no raw user data reaches the block.
    for line in fm.splitlines()[1:-1]:
        value = line.split(": ", 1)[1]
        assert json.loads(value) is not None


def test_front_matter_omits_unavailable_but_keeps_zero_count():
    empty = lj_archiver.build_markdown_front_matter(
        title="T", date="", time="", url="", post_id=None, tags=[],
        security="", comment_count=None)
    keys = [x.split(":", 1)[0] for x in empty.splitlines()
            if x and x != "---"]
    assert keys == ["title"]
    # comment_count 0 is a real measured value; None is unavailable.
    zero = lj_archiver.build_markdown_front_matter(
        title="T", comment_count=0)
    assert "comment_count: 0" in zero.splitlines()
    assert lj_archiver.build_markdown_front_matter(
        title="T", comment_count=None) == "---\ntitle: \"T\"\n---\n"
    # No keys at all -> no front matter block at all.
    assert lj_archiver.build_markdown_front_matter() == ""


def test_front_matter_unicode_is_preserved_literally():
    fm = lj_archiver.build_markdown_front_matter(
        title="Моя запись", tags=["тег"], comment_count=1)
    assert '"Моя запись"' in fm
    assert '"тег"' in fm


def test_md_front_matter_body_and_comments(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    page = _FakePage(PAGE_HTML)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, md=True,
                          epub=True)

    assert result["md"] == "created"
    assert lj_archiver._post_fully_archived(result)
    paths = _paths_for(tmp_path, POST_INFO)
    md_path = paths["post_md_path"]
    assert md_path.is_file()
    text = md_path.read_text(encoding="utf-8")
    fields = {}
    for line in text.splitlines():
        if line and line != "---" and ": " in line:
            key, value = line.split(": ", 1)
            fields[key] = value
            if key == "comment_count":
                continue  # a bare integer, not a quoted scalar
            assert value.startswith('"'), "front matter must be quoted"
    assert json.loads(fields["title"]) == "T"
    assert json.loads(fields["date"]) == "2020-01-01"
    assert json.loads(fields["time"]) == "10:00"
    assert json.loads(fields["url"]) == URL
    assert json.loads(fields["post_id"]) == "4242"
    assert json.loads(fields["comment_count"]) == 2
    # Body plus the comments section.
    assert "Entry body" in text
    assert "## Comments" in text
    assert "First comment" in text
    # Image link uses the per-post dir the .md actually sits beside.
    base = paths["filename_base"]
    assert f"./{base}/images/" in text
    assert (paths["md_post_dir"] / "images").is_dir()
    assert _manifest(cp, POST_INFO, "md")["sha256"] == _sha256_file(md_path)


def test_md_comment_count_zero_is_not_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    page = _FakePage(NO_COMMENTS_HTML)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, md=True,
                          epub=True)

    assert result["md"] == "created"
    paths = _paths_for(tmp_path, POST_INFO)
    text = paths["post_md_path"].read_text(encoding="utf-8")
    assert "comment_count: 0" in text.splitlines()
    assert "## Comments" not in text


def test_md_image_links_use_local_files(tmp_path, monkeypatch):
    # Production image pipeline (only the network fetch is stubbed).
    _stub_fetch(monkeypatch, data=JPEG, declared="image/jpeg")
    page = _FakePage(PAGE_HTML)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, md=True,
                          epub=True)

    assert result["md"] == "created"
    paths = _paths_for(tmp_path, POST_INFO)
    text = paths["post_md_path"].read_text(encoding="utf-8")
    local = f"./{paths['filename_base']}/images/2020-01-01-1.jpg"
    assert text.count(local) == 1
    assert text.count("https://example.com/pic.jpg") == 0
    stored = paths["md_post_dir"] / "images" / "2020-01-01-1.jpg"
    assert stored.read_bytes() == JPEG
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        rows = store.get_post(URL)["images"]
    assert [r["status"] for r in rows] == ["downloaded"]
    assert [r["ordinal"] for r in rows] == [1]


def test_md_failed_image_keeps_one_remote_link_and_is_recoverable(
        tmp_path, monkeypatch):
    _stub_fetch(monkeypatch, error="HTTP 500", status="retryable_failed")
    page = _FakePage(PAGE_HTML)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, md=True,
                          epub=True)

    # The post is still archived with a visible image gap.
    assert result["md"] == "created"
    paths = _paths_for(tmp_path, POST_INFO)
    text = paths["post_md_path"].read_text(encoding="utf-8")
    assert text.count("https://example.com/pic.jpg") == 1
    assert f"./{paths['filename_base']}/images/" not in text
    assert not list((paths["md_post_dir"] / "images").glob("*.jpg"))
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        row = store.get_post(URL)
        assert row["images"][0]["status"] == "retryable_failed"
        db_row = row
    # Later recovery materializes the image and rewrites exactly one
    # link: no duplicate references survive.
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        lj_archiver._materialize_recovered_md_image(
            store, db_row, POST_INFO, tmp_path, cp,
            db_row["images"][0], JPEG,
            {"relative_path": "x.jpg", "mime_type": "image/jpeg"})
    text = paths["post_md_path"].read_text(encoding="utf-8")
    assert text.count("https://example.com/pic.jpg") == 0
    assert text.count(
        f"./{paths['filename_base']}/images/2020-01-01-1.jpg") == 1


def test_md_write_failure_preserves_previous_markdown(tmp_path,
                                                       monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=False,
                                     pdfa=False, md=True, warc=False)
    before = paths["post_md_path"].read_bytes()
    mtime_before = paths["post_md_path"].stat().st_mtime_ns
    manifest_before = dict(_manifest(cp, POST_INFO, "md"))

    def exploding_markdown(*args, **kwargs):
        raise RuntimeError("markdownify failed")

    monkeypatch.setattr(lj_archiver, "markdownify", exploding_markdown)

    result = _run_archive(_FakeContext(_FakePage(PAGE_HTML)), cp, tmp_path,
                          md=True, refresh_post=True)

    assert result["md"] == "failed"
    assert paths["post_md_path"].read_bytes() == before
    assert paths["post_md_path"].stat().st_mtime_ns == mtime_before
    assert _manifest(cp, POST_INFO, "md") == manifest_before
    assert URL not in cp["md_done"]
    assert _no_leftovers(paths["md_dir"]) == []


def test_md_regeneration_replaces_atomically(tmp_path, monkeypatch):
    # A regenerated .md lands whole (never half-written) and keeps the
    # same path: regenerate from the DB with no fetch at all.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=False,
                                    pdfa=False, md=True, warc=False,
                                    html='<html><body><div class="entry-text">'
                                         '<p>DB body</p>'
                                         '<img src="https://e/p.jpg">'
                                         '</div></body></html>')

    def exploding_fetch(src):
        raise AssertionError("regeneration must not refetch images")

    monkeypatch.setattr(lj_archiver, "_fetch_image", exploding_fetch)
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        assert lj_archiver._regenerate_md_from_db(
            store, {"id": pid}, POST_INFO, tmp_path, cp) is True

    text = paths["post_md_path"].read_text(encoding="utf-8")
    assert "DB body" in text
    assert paths["post_md_path"].is_file()
    assert _no_leftovers(paths["md_dir"]) == []


def test_md_regeneration_failure_leaves_previous_file_intact(
        tmp_path, monkeypatch):
    # A failing atomic write must not truncate the existing .md.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=False,
                                    pdfa=False, md=True, warc=False)
    before = paths["post_md_path"].read_bytes()
    real_write = lj_archiver._atomic_write_bytes

    def picky_write(path, data):
        if Path(path) == paths["post_md_path"]:
            raise OSError("disk full")
        return real_write(path, data)

    monkeypatch.setattr(lj_archiver, "_atomic_write_bytes", picky_write)
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        with pytest.raises(OSError):
            lj_archiver._regenerate_md_from_db(
                store, {"id": pid}, POST_INFO, tmp_path, cp)

    assert paths["post_md_path"].read_bytes() == before
    assert _no_leftovers(paths["md_dir"]) == []


# =====================================================================
# WARC
# =====================================================================

def test_warc_framing_digests_and_utf8(tmp_path):
    html = '<p>Мой пост</p><p>unicode ✓</p>'
    path = tmp_path / "x.warc"
    lj_archiver.write_warc(path, URL, html, "2020-01-01T10:00:00Z")
    data = path.read_bytes()
    records = _parse_warc_records(data)
    assert [h["WARC-Type"] for h, _ in records] == ["warcinfo", "response"]
    (info, info_body), (resp, resp_body) = records

    # Required headers on both records.
    for headers in (info, resp):
        assert headers["WARC-Date"] == "2020-01-01T10:00:00Z"
        assert headers["Content-Type"]
        assert headers["WARC-Block-Digest"].startswith("sha1:")
    assert info["Content-Type"] == "application/warc-fields"
    assert resp["Content-Type"] == "application/http;msgtype=response"
    assert resp["WARC-Target-URI"] == URL
    assert info_body == b"software: lj-archiver\r\n"

    # Record IDs: distinct, urn:uuid wrapped, valid UUIDs.
    for headers in (info, resp):
        value = headers["WARC-Record-ID"]
        assert value.startswith("<urn:uuid:") and value.endswith(">")
        uuid.UUID(value[len("<urn:uuid:"):-1])
    assert info["WARC-Record-ID"] != resp["WARC-Record-ID"]

    # Digests recomputed independently of the writer.
    assert info["WARC-Block-Digest"] == _warc_digest(info_body)
    http_header = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(html.encode('utf-8'))}\r\n"
        "\r\n"
    ).encode("utf-8")
    html_bytes = html.encode("utf-8")
    assert resp["WARC-Block-Digest"] == _warc_digest(
        http_header + html_bytes)
    assert resp["WARC-Payload-Digest"] == _warc_digest(html_bytes)
    assert int(resp["Content-Length"]) == len(http_header) + len(html_bytes)

    # HTTP wrapper + UTF-8 payload byte-for-byte.
    header, sep, payload = resp_body.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n"
    assert header.startswith(b"HTTP/1.1 200 OK\r\n")
    assert payload == html_bytes
    assert b"Content-Length: " + str(len(html_bytes)).encode() in header
    assert lj_archiver._warc_file_present(path) is True


def test_warc_utf8_roundtrip_through_archive_post(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    page = _FakePage(PAGE_HTML)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, warc=True,
                          md=True, epub=True)

    assert result["warc"] == "created"
    paths = _paths_for(tmp_path, POST_INFO)
    records = _parse_warc_records(paths["warc_path"].read_bytes())
    resp = dict(records[1][0])
    _, _, payload = records[1][1].partition(b"\r\n\r\n")
    # The archived snapshot is the browser HTML, decoded as UTF-8.
    assert payload.decode("utf-8") == PAGE_HTML
    assert resp["WARC-Payload-Digest"] == _warc_digest(
        PAGE_HTML.encode("utf-8"))
    assert _manifest(cp, POST_INFO, "warc")["sha256"] == _sha256_file(
        paths["warc_path"])
    assert _no_leftovers(paths["warc_dir"]) == []


def test_corrupt_warc_is_detected_and_regenerated(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=False,
                                     pdfa=False, md=False, warc=True)
    good = paths["warc_path"].read_bytes()
    # Truncate mid-body: the declared Content-Length no longer matches.
    paths["warc_path"].write_bytes(good[: len(good) // 2])
    assert lj_archiver._warc_file_present(paths["warc_path"]) is False
    assert lj_archiver.assess_post_outputs(
        tmp_path, POST_INFO, cp, pdf=False, md=False, epub=False,
        warc=True, pdfa=False, manifest=cp["artifacts"][
            lj_archiver.post_identity_key(POST_INFO)])["warc"] is False

    result = _run_archive(_FakeContext(_FakePage(NO_COMMENTS_HTML)), cp,
                          tmp_path, warc=True)

    assert result["warc"] == "created"
    data = paths["warc_path"].read_bytes()
    assert lj_archiver._warc_file_present(paths["warc_path"]) is True
    # The regenerated WARC re-snapshots the current page (the capture
    # time and record IDs necessarily differ from the stale file).
    fresh = _parse_warc_records(data)
    assert [h["WARC-Type"] for h, _ in fresh] == ["warcinfo", "response"]
    assert fresh[1][1].partition(b"\r\n\r\n")[2] == \
        NO_COMMENTS_HTML.encode("utf-8")
    assert _manifest(cp, POST_INFO, "warc")["sha256"] == _sha256(data)


def test_warc_write_failure_preserves_previous_warc(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=False,
                                     pdfa=False, md=False, warc=True)
    before = paths["warc_path"].read_bytes()
    mtime_before = paths["warc_path"].stat().st_mtime_ns
    manifest_before = dict(_manifest(cp, POST_INFO, "warc"))

    def exploding_warc(*args, **kwargs):
        raise RuntimeError("warc write failed")

    monkeypatch.setattr(lj_archiver, "write_warc", exploding_warc)

    result = _run_archive(_FakeContext(_FakePage(PAGE_HTML)), cp,
                          tmp_path, warc=True, refresh_post=True)

    assert result["warc"] == "failed"
    assert paths["warc_path"].read_bytes() == before
    assert paths["warc_path"].stat().st_mtime_ns == mtime_before
    assert _manifest(cp, POST_INFO, "warc") == manifest_before
    assert URL not in cp["warc_done"]
    assert _no_leftovers(paths["warc_dir"]) == []


def test_warc_invalid_writer_output_is_rejected(tmp_path, monkeypatch):
    # A writer that produces garbage must not be published: the old
    # WARC stays and the format reports a failure.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=False,
                                     pdfa=False, md=False, warc=True)
    before = paths["warc_path"].read_bytes()

    def junk_warc(path, url, html, date_iso):
        Path(path).write_bytes(b"not a warc at all")

    monkeypatch.setattr(lj_archiver, "write_warc", junk_warc)

    result = _run_archive(_FakeContext(_FakePage(PAGE_HTML)), cp,
                          tmp_path, warc=True, refresh_post=True)

    assert result["warc"] == "failed"
    assert paths["warc_path"].read_bytes() == before
    assert _no_leftovers(paths["warc_dir"]) == []


def test_legacy_warc_is_migrated_and_reused(tmp_path, monkeypatch):
    # A pre-ID-named WARC counts as complete: it is renamed to the new
    # base and the format is reused without a page visit.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    fp = _capture_fp(POST_INFO, OLD_HTML)
    cp = _new_checkpoint(POST_INFO)
    paths = _paths_for(tmp_path, POST_INFO)
    legacy = paths["legacy_warc_path"]
    legacy.parent.mkdir(parents=True, exist_ok=True)
    lj_archiver.write_warc(
        legacy, POST_INFO["url"], OLD_HTML, "2020-01-01T00:00:00Z")
    assert lj_archiver._warc_file_present(legacy) is True
    _record(cp, POST_INFO, "warc", legacy, fp)
    page = _FakePage(NO_COMMENTS_HTML)

    result = _run_archive(_FakeContext(page), cp, tmp_path, warc=True)

    assert result["warc"] == "reused"
    assert page.goto_urls == []
    assert legacy.exists() is False
    assert lj_archiver._warc_file_present(paths["warc_path"]) is True
    assert _manifest(cp, POST_INFO, "warc")["sha256"] == _sha256_file(
        paths["warc_path"])


# =====================================================================
# Cross-format consistency
# =====================================================================

def test_one_capture_yields_consistent_formats(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    page = _FakePage(PAGE_HTML)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True,
                          pdfa=False, md=True, epub=True, warc=True)

    assert result == {"pdf": "created", "md": "created",
                      "epub": "created", "warc": "created"}
    assert lj_archiver._post_fully_archived(result)
    pid = lj_archiver.post_identity_key(POST_INFO)
    paths = _paths_for(tmp_path, POST_INFO)
    fp = _capture_fp(POST_INFO, PAGE_HTML)

    # Manifest hashes and fingerprints match the final artifacts.
    for fmt, key in (("pdf", "post_pdf_path"), ("md", "post_md_path"),
                     ("warc", "warc_path")):
        entry = _manifest(cp, POST_INFO, fmt)
        assert entry["sha256"] == _sha256_file(paths[key])
        assert entry["source_fingerprint"] == fp
        assert entry["generated_at"]
    assert cp["artifacts"][pid].keys() == {"pdf", "md", "warc"}

    # Title/date agree across Markdown, the yearly store and the WARC.
    md_text = paths["post_md_path"].read_text(encoding="utf-8")
    assert 'title: "T"' in md_text
    assert 'date: "2020-01-01"' in md_text
    assert 'comment_count: 2' in md_text
    db_row = _db_post(tmp_path, POST_INFO)
    assert db_row["title"] == "T"
    assert db_row["date"].startswith("2020-01-01 10:00")
    assert db_row["comment_count"] == 2
    warc_records = _parse_warc_records(paths["warc_path"].read_bytes())
    warc_payload = warc_records[1][1].partition(b"\r\n\r\n")[2]
    warc_html = warc_payload.decode("utf-8")
    assert "Entry body" in warc_html
    assert "First comment" in warc_html
    assert lj_archiver._post_paths(tmp_path, POST_INFO, cp)["warc_path"] \
        == paths["warc_path"]

    # The captured HTML is not mutated per format: the WARC holds the
    # browser HTML verbatim, and the stored source keeps the embed
    # pipeline's local form rather than Markdown's per-post form.
    assert warc_html == PAGE_HTML
    base = paths["filename_base"]
    assert f"./{base}/images/" not in db_row["html"]
    assert "./images/" in db_row["html"]
    assert f"./{base}/images/" in md_text
    assert "./images/" not in md_text


def test_one_format_failure_leaves_the_others_intact(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    page = _FakePage(PAGE_HTML, pdf_raises=RuntimeError("pdf blew up"))
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True,
                          md=True, epub=True, warc=True)

    assert result["pdf"] == "failed"
    assert result["md"] == "created"
    assert result["warc"] == "created"
    paths = _paths_for(tmp_path, POST_INFO)
    # The successful formats are on disk and coherent.
    assert not paths["post_pdf_path"].exists()
    assert lj_archiver._file_present(paths["post_md_path"])
    assert lj_archiver._warc_file_present(paths["warc_path"])
    manifest = cp["artifacts"][lj_archiver.post_identity_key(POST_INFO)]
    assert set(manifest) == {"md", "warc"}
    assert manifest["md"]["sha256"] == _sha256_file(paths["post_md_path"])
    assert manifest["warc"]["sha256"] == _sha256_file(paths["warc_path"])
    # Their completeness is unaffected by the failed format.
    assert lj_archiver.assess_post_outputs(
        tmp_path, POST_INFO, cp, pdf=True, md=False, epub=False,
        warc=True, pdfa=False, manifest=manifest) == {
            "pdf": False, "warc": True}
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        assert store.get_post(URL)["comment_count"] == 2


def test_refresh_failure_does_not_advance_stored_fingerprint(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    old_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, old_fp, pdf=True,
                                     pdfa=False, md=True, warc=True)
    assert _db_post(tmp_path, POST_INFO)["fingerprint"] == old_fp
    # A changed capture whose PDF generation fails.
    failing = _FakePage(PAGE_HTML, pdf_raises=RuntimeError("pdf blew up"))
    failed = _run_archive(_FakeContext(failing), cp, tmp_path, pdf=True,
                          md=True, epub=True, warc=True,
                          refresh_post=True)
    assert failed["pdf"] == "failed"
    assert failed["md"] == "created"
    # Nothing advanced: the stored source and the still-valid PDF
    # manifest keep the old fingerprint.
    assert _db_post(tmp_path, POST_INFO)["fingerprint"] == old_fp
    assert _manifest(cp, POST_INFO, "pdf")["source_fingerprint"] == old_fp
    assert paths["post_pdf_path"].read_bytes() == REAL_PDF_BYTES
    # A later successful run advances it to the new capture.
    good = _FakePage(PAGE_HTML)
    ok = _run_archive(_FakeContext(good), cp, tmp_path, pdf=True, md=True,
                      epub=True, warc=True, refresh_post=True)
    assert lj_archiver._post_fully_archived(ok), ok
    assert _db_post(tmp_path, POST_INFO)["fingerprint"] == _capture_fp(
        POST_INFO, PAGE_HTML)
    assert _manifest(cp, POST_INFO, "pdf")["source_fingerprint"] == \
        _capture_fp(POST_INFO, PAGE_HTML)
    for fmt, key in (("pdf", "post_pdf_path"), ("md", "post_md_path"),
                     ("warc", "warc_path")):
        assert _manifest(cp, POST_INFO, fmt)["sha256"] == _sha256_file(
            paths[key])


def test_refresh_unchanged_preserves_every_format(tmp_path, monkeypatch):
    # Same capture: nothing is regenerated, every artifact and manifest
    # entry stays byte-identical, and the DB is only touched.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_images)
    same_fp = _capture_fp(POST_INFO, OLD_HTML)
    cp, _pid, paths = _seed_complete(tmp_path, POST_INFO, same_fp, pdf=True,
                                     pdfa=True, md=True, warc=True,
                                     html=OLD_HTML)
    before = {key: paths[key].read_bytes()
              for key in ("post_pdf_path", "pdfa_path", "post_md_path",
                          "warc_path")}
    page = _FakePage(OLD_HTML)

    result = _run_archive(_FakeContext(page), cp, tmp_path, pdf=True,
                          pdfa=True, md=True, epub=True, warc=True,
                          refresh_post=True)

    assert lj_archiver._post_fully_archived(result)
    assert result["_refresh"] == "unchanged"
    assert page.pdf_calls == []
    for key, data in before.items():
        assert paths[key].read_bytes() == data


def test_image_state_is_consistent_across_formats(tmp_path, monkeypatch):
    # One image downloads, one fails; the MD and the yearly store must
    # tell the same story and neither invents a local file.
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        if src.endswith("bad.jpg"):
            return {"status": "retryable_failed", "error": "HTTP 500",
                    "attempts": 2, "data": None}
        return {"data": JPEG, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "image/jpeg"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    html = (
        '<html><body><div class="entry-text"><p>Body</p>'
        '<img src="https://example.com/ok.jpg">'
        '<img src="https://example.com/bad.jpg"></div></body></html>'
    )
    page = _FakePage(html)
    cp = _new_checkpoint(POST_INFO)

    result = _run_archive(_FakeContext(page), cp, tmp_path, md=True,
                          epub=True)

    assert result["md"] == "created"
    paths = _paths_for(tmp_path, POST_INFO)
    md_text = paths["post_md_path"].read_text(encoding="utf-8")
    base = paths["filename_base"]
    assert md_text.count(f"./{base}/images/2020-01-01-1.jpg") == 1
    assert md_text.count("https://example.com/bad.jpg") == 1
    assert f"./{base}/images/2020-01-01-2.jpg" not in md_text
    assert not (paths["md_post_dir"] / "images" / "2020-01-01-2.jpg"
                ).exists()
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        rows = store.get_post(URL)["images"]
    assert [r["status"] for r in rows] == ["downloaded",
                                           "retryable_failed"]
    assert [r["ordinal"] for r in rows] == [1, 2]


def test_no_new_default_dependencies():
    """Optional/tool integrations must not become import-time deps.

    A new third-party top-level import (or a new tool requirement in a
    code path) fails here, so it has to be a deliberate, documented
    decision instead of a silent new default dependency.
    """
    import ast

    source = (Path(lj_archiver.__file__)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    system = {
        "__future__", "argparse", "asyncio", "base64", "calendar", "copy",
        "datetime", "errno", "hashlib", "html", "inspect", "io",
        "ipaddress", "json", "logging", "mimetypes", "os", "re", "shutil",
        "socket", "ssl", "sqlite3", "subprocess", "sys", "time",
        "unicodedata", "uuid", "zipfile", "contextlib", "pathlib",
        "typing", "urllib", "email", "fcntl", "msvcrt",
    }
    default_deps = {"dotenv", "requests", "urllib3", "playwright", "bs4",
                    "markdownify", "tqdm", "tinycss2"}
    optional_deps = {"ebooklib", "pypdf"}
    allowed = system | default_deps | optional_deps

    top_level = set()
    every_import = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                every_import.add(alias.name.split(".")[0])
                if node.col_offset == 0:
                    top_level.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                every_import.add(node.module.split(".")[0])
                if node.col_offset == 0:
                    top_level.add(node.module.split(".")[0])
    assert top_level - system == default_deps, (
        "top-level default imports changed: {} vs {}".format(
            sorted(top_level - system), sorted(default_deps)))
    unexpected = every_import - allowed
    assert not unexpected, (
        "new dependency imported anywhere in lj_archiver.py: "
        "{}".format(sorted(unexpected)))


def test_optional_pypdf_is_not_required_in_the_default_suite(monkeypatch):
    # The conftest hides pypdf (sys.modules entry set to None);
    # production validation must stay structural-only and deterministic
    # with or without it.
    with pytest.raises(ImportError):
        importlib.import_module("pypdf")
    assert lj_archiver.validate_pdf_bytes(REAL_PDF_BYTES) is True
    assert lj_archiver.validate_pdf_bytes(NOT_A_PDF) is False


def test_fixture_pdf_is_a_real_multi_object_document():
    # Guard the fixture used as "browser output" in this module.
    data = REAL_PDF_BYTES
    assert data.startswith(b"%PDF-1.4")
    assert data.rstrip().endswith(b"%%EOF")
    assert b"/Type /Page" in data
    assert b"trailer" in data
    assert len(data) > 400


def test_fixture_is_the_shared_minimal_pdf():
    """Same fixture bytes as the optional real-pypdf environment.

    ``tests/test_review12_pdf_real.py`` runs the real parser against
    ``tests/fixtures/minimal_one_page.pdf`` in its own optional
    environment; this module reuses those exact bytes as the fake
    browser's output. No import is attempted here (the default offline
    suite hides ``pypdf``), only the structural verdict is asserted.
    """
    assert REAL_PDF_BYTES == (
        FIXTURE_DIR / "minimal_one_page.pdf").read_bytes()
    assert lj_archiver.validate_pdf_bytes(REAL_PDF_BYTES) is True
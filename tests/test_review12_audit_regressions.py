"""Regression audit: concurrency, CSS escaping and schema safety.

These pin four confirmed defects from the cumulative review11/12
audit: torn reads while promoting a pending revision, CSS escapes and
image-set forms bypassing the CSS sanitizer/validator, the stylesheet
role hardcoded for retried font resources, and unsupported future
schema databases being modified before refusal.
"""

import hashlib
import sqlite3
import zipfile

import pytest

import lj_archiver

YEAR = 2024
URL = "https://alice.livejournal.com/2024/01/01/1.html"
CSS_V2 = b".v2{color:red}"
CSS_V3 = b".v3{color:green}"
FONT_BYTES = b"wOF2-local-font-fixture"
FONT_URL = "https://alice.livejournal.com/font.woff2"


def _entry(html="<p>v1</p>"):
    return {"url": URL, "title": "First", "date": "2024-01-01 10:00",
            "html": html}


def _css_record(ordinal, body, url):
    return {"ordinal": ordinal, "source_url": url, "final_url": url,
            "role": "stylesheet", "status": "downloaded",
            "data": body, "error": "", "attempts": 0, "kind": None,
            "next_retry_at": None, "consumers": "epub"}


def _font_record(ordinal=1):
    return {"ordinal": ordinal, "source_url": FONT_URL,
            "final_url": FONT_URL, "role": "font",
            "status": "downloaded", "data": FONT_BYTES, "error": "",
            "attempts": 0, "kind": None, "next_retry_at": None,
            "consumers": "epub"}


def _sha(body):
    return hashlib.sha256(body).hexdigest()


# --- defect 1: pending promotion reads must happen under the lock ------


def test_promote_pending_reads_inside_write_transaction(
        tmp_path, monkeypatch):
    store = lj_archiver.YearEpubStore(tmp_path, YEAR)
    try:
        pid = store.upsert_post(
            _entry("<p>v1</p>"), [],
            [_css_record(1, CSS_V2, "https://a/2.css")])
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "FP2", "2024-02-02T00:00:00+00:00",
            resources=[_css_record(1, CSS_V2, "https://a/2.css")])
        original = lj_archiver.YearEpubStore._begin_immediate
        fired = []

        def begin_with_peer(self):
            if self is store and not fired:
                fired.append(True)
                with lj_archiver.YearEpubStore(tmp_path, YEAR) as peer:
                    assert peer.upsert_pending_revision(
                        pid, "<p>v3</p>", "FP3",
                        "2024-03-03T00:00:00+00:00",
                        resources=[_css_record(
                            1, CSS_V3, "https://a/3.css")])
            return original(self)

        monkeypatch.setattr(
            lj_archiver.YearEpubStore, "_begin_immediate",
            begin_with_peer)
        assert store.promote_pending_revision(pid) is True
        post = store.get_post(pid)
        assert post["html"] == "<p>v3</p>"
        assert post["fingerprint"] == "FP3"
        assert [r["resource_sha256"] for r in post["resources"]] == [
            _sha(CSS_V3)]
    finally:
        store.close()


# --- defect 2: retried font resource keeps its role --------------------


def test_record_resource_result_uses_existing_font_role(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, YEAR)
    try:
        pid = store.upsert_post(_entry(), [], [_font_record()])
        font_sha = _sha(FONT_BYTES)
        rows = store.get_post(pid)["resources"]
        assert rows[0]["resource_sha256"] == font_sha
        conn = sqlite3.connect(str(store.db_path))
        try:
            conn.execute("DELETE FROM resources WHERE sha256 = ?",
                         (font_sha,))
            conn.commit()
        finally:
            conn.close()
        lj_archiver.record_resource_result(
            store, pid, 1, sha256=font_sha, status="downloaded",
            error="", attempts=2, mime_type="font/woff2",
            size_bytes=len(FONT_BYTES),
            relative_path=f"fonts/{font_sha}.woff2")
        conn = sqlite3.connect(str(store.db_path))
        try:
            role = conn.execute(
                "SELECT role FROM resources WHERE sha256 = ?",
                (font_sha,)).fetchone()[0]
        finally:
            conn.close()
        assert role == "font"
    finally:
        store.close()


# --- defect 3: CSS escapes and image-set bypasses ----------------------


@pytest.mark.parametrize("css", [
    r".x{background-image:\75\72\6c(https://evil.example/a.png)}",
    r'@\69 mport "https://evil.example/x.css"; .x{color:red}',
    '.x{background-image:image-set("https://evil.example/a.png" 1x)}',
    '.x{background-image:-webkit-image-set('
    '"https://evil.example/a.png" 1x)}',
])
def test_safe_epub_css_drops_escaped_or_imageset_refs(css):
    sanitized = lj_archiver._safe_epub_css(css)
    assert "evil.example" not in sanitized
    assert lj_archiver._epub_css_reference_problem(
        "x.css", sanitized) is None


@pytest.mark.parametrize("css", [
    r".x{background-image:\75\72\6c(https://evil.example/a.png)}",
    r'@\69 mport "https://evil.example/x.css"; .x{color:red}',
    '.x{background-image:image-set("https://evil.example/a.png" 1x)}',
    '.x{background-image:-webkit-image-set('
    '"https://evil.example/a.png" 1x)}',
])
def test_css_reference_problem_rejects_escaped_or_imageset(css):
    problem = lj_archiver._epub_css_reference_problem("x.css", css)
    assert problem is not None
    assert "css" in problem.lower()


def test_safe_css_with_string_escape_and_local_url_still_valid():
    css = (r'.x{content:"\2014";background-image:url(../images/x.png)}'
           r'@font-face{font-family:X;src:url(../fonts/b.woff2)}')
    assert lj_archiver._epub_css_reference_problem(
        "x.css", css, {"EPUB/images/x.png", "EPUB/fonts/b.woff2"},
        "EPUB/styles/x.css") is None
    assert "color:red" in lj_archiver._safe_epub_css(
        ".x{background-image:image-set("
        '"https://evil.example/a.png" 1x);color:red}')


def test_style_attribute_drops_escaped_and_imageset_declarations():
    sanitize = lj_archiver._epub_sanitize_style_attribute
    assert sanitize(
        r"background-image:\75\72\6c(https://evil.example/a.png); "
        "color: red") == "color: red"
    assert sanitize(
        'background-image: image-set("https://evil.example/a.png" 1x); '
        "color: red") == "color: red"
    assert sanitize("width: expression(alert(1)); color: red") == (
        "color: red")


def _tiny_book(path, body_xhtml):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:'
            'opendocument:xmlns:container"><rootfiles><rootfile '
            'full-path="EPUB/content.opf"/></rootfiles></container>')
        zf.writestr(
            "EPUB/content.opf",
            '<?xml version="1.0"?><package '
            'xmlns="http://www.idpf.org/2007/opf" version="3.0"/>')
        zf.writestr(
            "EPUB/nav.xhtml",
            '<?xml version="1.0"?><html '
            'xmlns="http://www.w3.org/1999/xhtml"/>')
        zf.writestr("EPUB/chap.xhtml",
                    f"<html><body>{body_xhtml}</body></html>")


@pytest.mark.parametrize("body", [
    r'<div style="background-image:'
    r'\75\72\6c(https://evil.example/a.png)">x</div>',
    '<style>.x{background-image:image-set('
    '"https://evil.example/a.png" 1x)}</style>',
    '<style>.x{background-image:-webkit-image-set('
    '"https://evil.example/a.png" 1x)}</style>',
    r'<style>@\69 mport "https://evil.example/x.css";</style>',
])
def test_validator_rejects_escaped_or_imageset_css(tmp_path, body):
    book = tmp_path / "bad.epub"
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "css" in reason.lower()


def test_validator_rejects_img_srcset_external_ref(tmp_path):
    book = tmp_path / "bad-img-srcset.epub"
    _tiny_book(
        book,
        '<img srcset="https://evil.example/a.png 1x"/>')
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "srcset" in reason and "external" in reason


def test_build_removes_escaped_and_imageset_css_from_book(tmp_path):
    html = (
        '<p>styled</p>'
        '<div style="background-image:'
        r'\75\72\6c(https://evil.example/a.png); color:red">x</div>'
        '<style>.x{background-image:image-set('
        '"https://evil.example/a.png" 1x); color:blue}</style>')
    with lj_archiver.YearEpubStore(tmp_path, YEAR) as store:
        pid = store.upsert_post(_entry(html), [], [])
    report = lj_archiver.build_year_epub(tmp_path, "alice", YEAR, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason
    with zipfile.ZipFile(report["path"]) as zf:
        text = "\n".join(
            zf.read(name).decode("utf-8", "ignore")
            for name in zf.namelist()
            if name.endswith((".xhtml", ".html", ".css")))
    assert "evil.example" not in text
    assert "color:red" in text


# --- defect 4: unsupported future schema must stay untouched -----------


def test_future_schema_db_refused_without_modification(tmp_path):
    db = lj_archiver.epub_db_path(tmp_path, YEAR)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES "
            "('schema_version', '999')")
        conn.commit()
    finally:
        conn.close()
    before_bytes = db.read_bytes()
    before_files = sorted(
        str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    with pytest.raises(RuntimeError, match="999"):
        lj_archiver.YearEpubStore(tmp_path, YEAR, create=True)
    assert db.read_bytes() == before_bytes
    assert sorted(
        str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")) == (
            before_files)
    conn = sqlite3.connect(db)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        version = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert tables == {"meta"}
    assert version == "999"

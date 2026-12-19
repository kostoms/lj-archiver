"""Fourth-review regression specs for issue #27 EPUB security.

Covers base/xml:base self-containment, active tags that previously
failed the whole book build, BOM-prefixed HTML capture and valid legacy
CSS CDO/CDC markers.  The suite is offline and never touches archive*.
"""

import zipfile

import pytest

import lj_archiver


def _tiny_book(path, body_xhtml, extra_members=()):
    """A structurally valid minimal EPUB ZIP for validator tests."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container xmlns="urn:oasis:names:tc:opendocument:'
            'xmlns:container"><rootfiles><rootfile '
            'full-path="EPUB/content.opf"/></rootfiles></container>')
        zf.writestr(
            "EPUB/content.opf",
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'version="3.0"/>')
        zf.writestr(
            "EPUB/nav.xhtml",
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"/>')
        for name, data in extra_members:
            zf.writestr(name, data)
        zf.writestr(
            "EPUB/chap.xhtml",
            f"<html><body>{body_xhtml}</body></html>")


def _seed_year(tmp_path, year, posts):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    try:
        return [store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images) for url, title, date, html, images in posts]
    finally:
        store.close()


def _chapter_text(path):
    with zipfile.ZipFile(path) as zf:
        return "\n".join(
            zf.read(name).decode("utf-8", "ignore")
            for name in zf.namelist()
            if name.lower().endswith((".xhtml", ".html")))


def test_sanitize_xhtml_removes_base_and_xml_base():
    raw = (
        '<div><base href="https://evil.example/">'
        '<p xml:base="https://evil.example/sub/">safe</p></div>')
    out = lj_archiver.sanitize_xhtml(raw)
    assert "<base" not in out.lower()
    assert "xml:base" not in out.lower()
    assert "evil.example" not in out
    assert "safe" in out


@pytest.mark.parametrize("body", [
    '<base href="https://evil.example/"/><p>x</p>',
    '<base href="styles/"/>',
    '<div xml:base="https://evil.example/">x</div>',
])
def test_validator_rejects_base_resolution(body, tmp_path):
    book = tmp_path / "base.epub"
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, reason


def test_build_removes_base_and_xml_base(tmp_path):
    html = (
        '<base href="https://evil.example/"/>'
        '<div xml:base="https://evil.example/">safe</div>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapter_text(report["path"])
    assert "<base" not in chapter.lower()
    assert "xml:base" not in chapter.lower()
    assert "evil.example" not in chapter


@pytest.mark.parametrize("tag", ["applet", "frame", "frameset"])
def test_sanitize_xhtml_removes_active_legacy_tags(tag):
    out = lj_archiver.sanitize_xhtml(
        f"<p>before</p><{tag}>bad</{tag}><p>after</p>")
    assert f"<{tag}" not in out.lower()
    assert "before" in out and "after" in out


def test_build_removes_every_active_tag(tmp_path):
    html = (
        '<p>before</p>'
        '<script>alert(1)</script>'
        '<iframe src="https://evil.example/"></iframe>'
        '<object data="https://evil.example/"></object>'
        '<embed src="https://evil.example/"/>'
        '<form action="https://evil.example/">f</form>'
        '<applet code="x">a</applet>'
        '<frame src="https://evil.example/"/>'
        '<frameset><p>x</p></frameset>'
        '<base href="https://evil.example/"/>'
        '<p>after</p>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapter_text(report["path"])
    for tag in ("script", "iframe", "object", "embed", "form",
                "applet", "frame", "frameset", "base"):
        assert f"<{tag}" not in chapter.lower()


@pytest.mark.parametrize("data", [
    b"\xef\xbb\xbf<html><body>login</body></html>",
    b"\xef\xbb\xbf<!DOCTYPE html><html></html>",
    b"\xef\xbb\xbf<style>.a{color:red}</style>",
    b"\xef\xbb\xbf<script>alert(1)</script>",
])
def test_captured_css_rejects_bom_prefixed_html(data):
    ok, mime, error = lj_archiver._validate_resource_content(
        data, lj_archiver._RESOURCE_ROLE_STYLESHEET)
    assert ok is False
    assert mime is None
    assert error


@pytest.mark.parametrize("data", [
    b"<!-- .a{color:red} -->",
    b"\xef\xbb\xbf<!-- .a{color:red} -->",
    b"/* --> */ .a{color:red}",
    b'.a{content:"-->"}',
])
def test_captured_css_accepts_cdo_and_marker_literals(data):
    ok, mime, error = lj_archiver._validate_resource_content(
        data, lj_archiver._RESOURCE_ROLE_STYLESHEET)
    assert ok is True, error
    assert mime == "text/css"
    assert error == ""


@pytest.mark.parametrize("data", [
    b'x<base href=https://evil.example/>.a{color:red}',
    b'x<base\x0chref="https://evil.example/">.a{color:red}',
    b'x<base href="https://evil.example/;x">.a{color:red}',
    b'x<base href="https://evil.example/<x>">.a{color:red}',
    b'x<base href="x\\"y" https://evil.example/>.a{color:red}',
    b"x<base href=\"x' y\" https://evil.example/>.a{color:red}",
    b'x<base href=x<1 https://evil.example/>.a{color:red}',
    b'x<script>document.cookie</script>.a{color:red}',
    b'.a{background:url(#x<script>document.cookie</script>)}',
    b'<!-- x --><base href="https://evil.example/">.a{color:red}',
    b'\xef\xbb\xbf<!-- x --><html><body>x</body></html>',
    b' \xef\xbb\xbf<html><body>x</body></html>',
    b'\xef\xbb\xbf\xef\xbb\xbf<html><body>x</body></html>',
    b'.a{color:red}<script>alert(1)</script>',
    b'<![CDATA[ .a{color:red} ]]>',
    b'.a{background:url(#<script>document.cookie</script>)}',
    b'.a{background:url(#<script ) > .b{color:red}}',
])
def test_captured_css_rejects_markup_outside_strings(data):
    ok, mime, error = lj_archiver._validate_resource_content(
        data, lj_archiver._RESOURCE_ROLE_STYLESHEET)
    assert ok is False
    assert mime is None
    assert error


def test_captured_css_accepts_markup_literals_inside_strings():
    for data in (b'.a{content:"]]>"}', b'.a{content:"<base>"}'):
        ok, mime, error = lj_archiver._validate_resource_content(
            data, lj_archiver._RESOURCE_ROLE_STYLESHEET)
        assert ok is True, error
        assert mime == "text/css"
        assert error == ""


@pytest.mark.parametrize("data", [
    b'@media (400px<width) { .a{color:red} }',
    b'@container (400px<width) { .a{color:red} }',
])
def test_captured_css_accepts_media_range_syntax(data):
    ok, mime, error = lj_archiver._validate_resource_content(
        data, lj_archiver._RESOURCE_ROLE_STYLESHEET)
    assert ok is True, error
    assert mime == "text/css"
    assert error == ""


def test_cdo_css_sanitizes_and_validates():
    css = "<!-- .a{color:red} -->"
    out = lj_archiver._safe_epub_css(css)
    assert ".a{color:red}" in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", out, {"EPUB/styles/a.css"},
        "EPUB/styles/a.css") is None


def test_validator_rejects_stylesheet_link_to_non_css_member(tmp_path):
    book = tmp_path / "non-css.epub"
    body = ('<html><head>'
            '<link rel="stylesheet" href="styles/a.xhtml"/>'
            '</head><body></body></html>')
    _tiny_book(book, body, [("EPUB/styles/a.xhtml", ".a{color:red}")])
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert ".css" in reason


@pytest.mark.parametrize("css, marker", [
    (b'<!-- x --><base href="https://evil.example/">.a{color:red}',
     b"evil.example"),
    (b'x<base\x0chref="https://evil.example/">.a{color:red}',
     b"evil.example"),
    (b'x<base href="https://evil.example/;x">.a{color:red}',
     b"evil.example"),
    (b'x<base href="x\\"y" https://evil.example/>.a{color:red}',
     b"evil.example"),
    (b"x<base href=\"x' y\" https://evil.example/>.a{color:red}",
     b"evil.example"),
    (b'x<base href=x<1 https://evil.example/>.a{color:red}',
     b"evil.example"),
    (b'.a{background:url(#<script>document.cookie</script>)}',
     b"<script>"),
    (b'.a{background:url(#x<script>document.cookie</script>)}',
     b"<script>"),
    (b'.a{background:url(#<script ) > .b{color:red}}',
     b"<script"),
])
def test_build_drops_captured_css_with_markup_payload(
        tmp_path, css, marker):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    rec = {
        "ordinal": 1, "source_url": "https://x/a.css",
        "final_url": "https://x/a.css", "role": "stylesheet",
        "status": "downloaded",
        "data": css,
        "error": "", "attempts": 0, "kind": None,
        "next_retry_at": None, "consumers": "epub",
    }
    try:
        pid = store.upsert_post(
            {"url": "https://x/a.html", "title": "Alpha",
             "date": "2024-01-01 10:00", "html": "<p>safe</p>"},
            [], [rec])
    finally:
        store.close()
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        assert not any(name.lower().endswith(".css") for name in names)
        payload = b"\n".join(zf.read(name) for name in names)
    assert marker not in payload



def test_validator_scans_uppercase_xhtml_member(tmp_path):
    book = tmp_path / "upper-chapter.epub"
    _tiny_book(book, "<p>chapter</p>", [
        ("EPUB/extra.XHTML",
         '<html><body><img src="https://evil.example/x.png"/></body>'
         '</html>'),
    ])
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "extra.XHTML" in reason

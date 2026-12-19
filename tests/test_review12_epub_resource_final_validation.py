"""Final EPUB resource validation (review12 #24, plan M1: validator
unification plus the P1-P6 regressions).

Milestone M1 is test-only: the unified validator, the extended
``_classify_epub_image_ref`` member resolution and the
``build_year_epub`` neutralizers do not exist yet, so the tests below
are the RED specification of the final behaviour:

- ``_validate_epub_book`` must scan every chapter for ``img@src``,
  ``source@src|srcset``, SVG ``image@href|@xlink:href``,
  ``video@src|poster``, ``audio@src``, ``<use href|xlink:href>``,
  ``style`` attributes, ``<style>`` bodies and
  ``<link rel=stylesheet>`` hrefs, plus every packaged ``.css``
  member (``url()``, ``@import``, ``@font-face src``);
- accepted references are internal fragments, bounded inline
  ``data:`` URIs and relative paths resolving to a real ZIP member
  (``../`` allowed only when the normalized result is a member);
- ``build_year_epub`` must never publish a stale SUCCESS book that
  still carries an external, protocol-relative, ``file:`` or ``ftp:``
  reference, and one media element must not fail the whole year
  (P5);
- stored HTML is never modified and a legacy DB without the styling
  tables still builds.

Two tests pin behaviour that must keep passing while resources are
added: the stored-HTML guard and the legacy-DB guard. The P6
stylesheet-packaging test is RED until M3 packaging exists.
"""

import re
import sqlite3
import zipfile

import pytest
from bs4 import BeautifulSoup

import lj_archiver

# --- tiny hand-built EPUB ZIPs ------------------------------------------

PNG_BYTES = b"LOCAL-PNG-FIXTURE-BYTES"
VIDEO_BYTES = b"LOCAL-VIDEO-FIXTURE-BYTES"
AUDIO_BYTES = b"LOCAL-AUDIO-FIXTURE-BYTES"
CSS_BYTES = b".chapter{color:red}"
CHILD_CSS_BYTES = b".child{color:blue}"
FONT_BYTES = b"wOF2-local-font-fixture"

# review12 §5: a relative reference is safe only when the normalized
# member exists, so the fixture book really carries these members.
LOCAL_MEMBERS = (
    ("EPUB/images/x.png", PNG_BYTES),
    ("EPUB/media/clip.mp4", VIDEO_BYTES),
    ("EPUB/media/audio.mp3", AUDIO_BYTES),
    ("EPUB/styles/a.css", CSS_BYTES),
    ("EPUB/styles/child.css", CHILD_CSS_BYTES),
    ("EPUB/fonts/b.woff2", FONT_BYTES),
)

# review12 §8.29: an attribute-free, case-insensitive scan of every
# chapter/CSS/SVG member for external references. The protocol-relative
# branch must not re-match the "//" of a scheme, nor the "//" of an
# in-word path, hence the lookbehind.
_EXTERNAL_RE = re.compile(
    r"""(?i)\b(?:https?|ftp|file)://[^\s"'<>]+"""
    r"""|(?<![\w:])//[A-Za-z0-9][-\w.]*/""")
# XML namespace declarations (and ebooklib's epub:prefix mapping) are
# not references: the writer always emits them, so the final-ZIP scan
# must not flag them.
_NAMESPACE_ATTR_RE = re.compile(
    r"""(?i)\s+(?:xmlns(?::\w+)?|epub:prefix)\s*=\s*(?:"[^"]*"|'[^']*')""")


def _tiny_book(path, body_xhtml, extra_members=(), chapter=None):
    """A structurally valid minimal EPUB ZIP for validator unit tests.

    ``extra_members`` are ``(member_name, bytes)`` pairs placed beside
    the chapter (e.g. ``("EPUB/images/x.png", b"x")``); ``chapter``
    overrides the chapter member name, so a chapter living in a
    sub-directory can exercise ``../`` resolution.
    """
    chapter = chapter or "EPUB/chap.xhtml"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml",
                    '<?xml version="1.0"?>'
                    '<container xmlns="urn:oasis:names:tc:opendocument:'
                    'xmlns:container"><rootfiles><rootfile '
                    'full-path="EPUB/content.opf"/></rootfiles></container>')
        zf.writestr("EPUB/content.opf",
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'version="3.0"/>')
        zf.writestr("EPUB/nav.xhtml",
                    '<?xml version="1.0"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml"/>')
        for name, data in extra_members:
            zf.writestr(name, data)
        zf.writestr(chapter, body_xhtml)


def _wrap(body):
    return f'<html><body>{body}</body></html>'


# --- classifier: local member resolution --------------------------------


def test_classify_epub_ref_resolves_local_member_paths():
    """review12 §5: ``member_paths``/``source_member`` turn a relative
    reference into an in-book resource only when it really is one."""
    classify = lj_archiver._classify_epub_image_ref
    members = {name for name, _ in LOCAL_MEMBERS}
    source = "EPUB/styles/a.css"
    assert classify("../images/x.png", None, member_paths=members,
                    source_member=source) == "embedded"
    assert classify("../fonts/b.woff2", None, member_paths=members,
                    source_member=source) == "embedded"
    assert classify("./../styles/child.css", None, member_paths=members,
                    source_member=source) == "embedded"
    assert classify("#frag", None, member_paths=members,
                    source_member=source) == "internal"
    bounded = "data:image/png;base64,iVBORw0KGgo="
    assert classify(bounded, None, member_paths=members,
                    source_member=source) == "data"
    # A relative reference that leaves the member set, and every
    # network/filesystem form, stays unsafe.
    assert classify("../images/missing.png", None, member_paths=members,
                    source_member=source) == "relative-unresolved"
    assert classify("../etc/passwd", None, member_paths=members,
                    source_member=source) == "relative-unresolved"
    for value in ("https://c/x.css", "HTTPS://c/x.css", "//c/x.css",
                  "file:///etc/x.css", "ftp://c/x.css"):
        assert classify(value, None, member_paths=members,
                        source_member=source) not in (
            "absent", "internal", "embedded", "data"), value


# --- validator: chapters ------------------------------------------------


def test_validate_epub_accepts_local_resources_and_bounded_data(tmp_path):
    # review12 §5: in-book resources, bounded inline data URLs,
    # internal fragments and http(s)/mailto hyperlinks are accepted.
    body = _wrap(
        '<img src="images/x.png"/>'
        '<img src="data:image/png;base64,iVBORw0KGgo="/>'
        '<svg><image href="images/x.png"/></svg>'
        '<svg><image xlink:href="images/x.png"/></svg>'
        '<svg><use href="#icon"/></svg>'
        '<video poster="images/x.png"></video>'
        '<a href="#top">t</a><a href="https://example.com/x">o</a>'
        '<a href="mailto:a@b.example">m</a>'
        '<div style="background-image:url(images/x.png)">x</div>')
    book = tmp_path / "ok.epub"
    _tiny_book(book, body, LOCAL_MEMBERS)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


def test_validate_epub_accepts_relative_member_paths(tmp_path):
    # A chapter in a sub-directory uses ``../`` references; each one
    # must resolve to a real ZIP member, including the newly scanned
    # video/audio src and the style attribute.
    body = (
        '<html><head>'
        '<link rel="stylesheet" href="../styles/a.css"/>'
        '</head><body>'
        '<img src="../images/x.png"/>'
        '<svg><image href="../images/x.png"/></svg>'
        '<video src="../media/clip.mp4"></video>'
        '<audio src="../media/audio.mp3"></audio>'
        '<div style="background-image:url(../images/x.png)">x</div>'
        '</body></html>')
    book = tmp_path / "relative.epub"
    _tiny_book(book, body, LOCAL_MEMBERS, chapter="EPUB/text/chap.xhtml")
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


def test_validate_epub_rejects_relative_reference_escaping_the_book(
        tmp_path):
    # ``../../`` outside the ZIP, and any other unresolved local
    # reference, must fail the book even when it looks "local".
    for ref in ("../../etc/passwd", "../images/missing.png",
                "../images/sub/x.png"):
        body = _wrap(f'<img src="{ref}"/>')
        book = tmp_path / "escape.epub"
        _tiny_book(book, body, LOCAL_MEMBERS, chapter="EPUB/text/c.xhtml")
        ok, reason = lj_archiver._validate_epub_book(book)
        assert not ok, ref
        assert "relative-unresolved" in reason


@pytest.mark.parametrize("fragment", [
    '<video controls src="https://c/v.mp4"></video>',
    '<video controls src="HTTPS://c/v.mp4"></video>',
    '<video controls src="//c/v.mp4"></video>',
    '<video controls src="ftp://c/v.mp4"></video>',
    '<video controls src="file:///tmp/v.mp4"></video>',
    '<audio src="https://c/a.mp3"></audio>',
    '<audio src="//c/a.mp3"></audio>',
    '<svg><use href="https://c/s.svg#x"/></svg>',
    '<svg><use xlink:href="https://c/s.svg#y"/></svg>',
    '<svg><use xlink:href="//c/s.svg#z"/></svg>',
    '<svg><use href="ftp://c/s.svg#w"/></svg>',
    '<svg><use xlink:href="file:///tmp/s.svg#v"/></svg>',
])
def test_validate_epub_rejects_external_media_and_use_refs(
        tmp_path, fragment):
    # review12 #24 P1/P2/P3: video src, audio src and SVG use href are
    # newly scanned attributes; nothing remote may survive.
    book = tmp_path / "media.epub"
    _tiny_book(book, _wrap(fragment))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, fragment
    assert "reference" in reason


@pytest.mark.parametrize("fragment", [
    # P4: inline CSS background-image.
    '<div style="background-image:url(https://c/bg.png)glyph">x</div>',
    '<div style="background-image:URL(HTTPS://c/b.png)glyph">x</div>',
    '<div style="background-image:url(//c/b.png)glyph">x</div>',
    '<div style="background-image:url(file:///tmp/b.png)glyph">x</div>',
    '<div style="background-image:url(ftp://c/b.png)glyph">x</div>',
    '<div style="background:url(data:image/svg+xml,<svg/)glyph">x</div>',
    # Embedded <style> bodies.
    '<style>body{background-image:url(https://c/b.png)}</style>',
    '<style>body{background:URL(HTTPS://c/b.png)}</style>',
    '<style>body{background:url(//c/b.png)}</style>',
    '<style>body{background:url(file:///tmp/b.png)}</style>',
    '<style>body{background:url(ftp://c/b.png)}</style>',
    '<style>@import url(https://c/x.css);</style>',
    '<style>@import "https://c/x.css";</style>',
    '<style>@import url("//c/x.css");</style>',
    '<style>@import url("ftp://c/x.css");</style>',
    # Linked stylesheets.
    '<link rel="stylesheet" href="https://c/a.css"/>',
    '<link rel="stylesheet" href="//c/a.css"/>',
    '<link rel="stylesheet" href="file:///tmp/a.css"/>',
    # Unsafe hyperlink schemes.
    '<a href="javascript:alert(1)">j</a>',
    '<a href="file:///etc/passwd">f</a>',
    '<a href="data:text/html,x">d</a>',
    '<a href="ftp://c/x">t</a>',
])
def test_validate_epub_rejects_unsafe_css_and_a_hrefs(tmp_path, fragment):
    # review12 §5: every scheme that cannot exist offline fails the
    # book, in style attributes, <style> bodies and link hrefs.
    book = tmp_path / "css.epub"
    _tiny_book(book, _wrap(fragment))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, fragment
    low = reason.lower()
    assert ("css" in low or "reference" in low or "scheme" in low), reason


def test_validate_epub_rejects_dangling_css_link_href(tmp_path):
    book = tmp_path / "dangling.epub"
    body = ('<html><head>'
            '<link rel="stylesheet" href="styles/missing.css"/>'
            '</head><body></body></html>')
    _tiny_book(book, body, LOCAL_MEMBERS)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "relative-unresolved" in reason


def test_validate_epub_rejects_style_attribute_data_smuggling(tmp_path):
    # A data: URI that is not base64 (svg+xml) is unbounded and
    # script-capable, so it is refused even though "data:" is safe.
    body = _wrap('<div style="background-image:url('
                 'data:image/svg+xml,<svg onload=alert(1)>)">x</div>')
    book = tmp_path / "smuggle.epub"
    _tiny_book(book, body, LOCAL_MEMBERS)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "style attribute" in reason


# --- validator: packaged CSS members ------------------------------------


@pytest.mark.parametrize("css,label", [
    (b".a{background-image:url(https://c/b.png)}", "url-external"),
    (b".a{background-image:URL(HTTPS://c/b.png)}", "url-uppercase"),
    (b".a{background-image:url(//c/b.png)}", "url-protocol-relative"),
    (b".a{background-image:url(file:///tmp/b.png))}", "url-file-scheme"),
    (b".a{background-image:url(ftp://c/b.png))}", "url-ftp-scheme"),
    (b".a{background-image:url(../etc/passwd.png)}", "url-escapes-book"),
    (b'@import url("https://c/x.css");', "import-external"),
    (b'@import "//c/x.css";', "import-protocol-relative"),
    (b'@import url("ftp://c/x.css");', "import-ftp-scheme"),
    (b"@font-face{font-family:X;src:url(https://c/f.woff2)}",
     "font-face-external"),
    (b"@font-face{font-family:X;src:url(../fonts/missing.woff2)}",
     "font-face-unresolved"),
    (b"@font-face{font-family:X;src:url(https://c/f.woff2)"
     b" format(\"woff2\"),url(https://c/g.woff2)}",
     "font-face-two-srcs"),
    (b".a{background-image:url(data:image/png;base64,"
     + b"A" * 5000 + b")}", "data-uri-oversized"),
])
def test_validate_epub_rejects_unsafe_packaged_css(tmp_path, css, label):
    book = tmp_path / "packaged.epub"
    members = [m for m in LOCAL_MEMBERS if m[0] != "EPUB/styles/a.css"]
    members.append(("EPUB/styles/a.css", css))
    _tiny_book(book, _wrap('<p>ok</p>'), members)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, label
    assert "styles/a.css" in reason


def test_validate_epub_accepts_local_packaged_css_and_fonts(tmp_path):
    css = (
        b".a{background-image:url(../images/x.png)}\n"
        b"@import url(\"child.css\");\n"
        b"@import url(\"./child.css\") screen;\n"
        b"@font-face{font-family:X;src:url(../fonts/b.woff2)"
        b" format(\"woff2\")}\n"
        b".b{background-image:url(data:image/png;base64,iVBORw0KGgo=)}\n"
    )
    book = tmp_path / "packaged-ok.epub"
    members = [m for m in LOCAL_MEMBERS if m[0] != "EPUB/styles/a.css"]
    members.append(("EPUB/styles/a.css", css))
    _tiny_book(book, _wrap('<p>ok</p>'), members)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


def test_validate_epub_rejects_unresolvable_css_url(tmp_path):
    css = b".a{background-image:url(../images/missing.png)}"
    book = tmp_path / "unresolved.epub"
    members = [m for m in LOCAL_MEMBERS if m[0] != "EPUB/styles/a.css"]
    members.append(("EPUB/styles/a.css", css))
    _tiny_book(book, _wrap('<p>ok</p>'), members)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "styles/a.css" in reason


# --- builder: P1-P6 end-to-end ------------------------------------------


def _img(ordinal, data=PNG_BYTES, name="x.png",
         url="https://example.com/x.png"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": "downloaded", "data": data, "error": "",
            "attempts": 1}


def _seed_year(tmp_path, year, posts):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    try:
        return [store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images) for url, title, date, html, images in posts]
    finally:
        store.close()


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return [(name, zf.read(name)) for name in zf.namelist()]


def _chapters_text(path):
    return "\n".join(
        data.decode("utf-8", "ignore") for name, data in _members(path)
        if name.endswith((".xhtml", ".html")))


def _external_references(members):
    """(member, match) for every external reference in the final ZIP.

    review12 §8.29: every ``.xhtml``/``.html``/``.css``/``.svg`` member
    is scanned attribute-free, so a reference hidden in a comment, a
    text node or a CSS declaration is caught too.
    """
    found = []
    for name, data in members:
        if not name.endswith((".xhtml", ".html", ".css", ".svg")):
            continue
        text = _NAMESPACE_ATTR_RE.sub(
            "", data.decode("utf-8", "ignore"))
        found.extend((name, m.group(0))
                     for m in _EXTERNAL_RE.finditer(text))
    return found


def _assert_self_contained_book(report, ids, forbidden):
    """The year builds and no forbidden reference survives the ZIP."""
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapters_text(report["path"])
    for token in forbidden:
        assert token not in chapter, token


def test_build_neutralizes_external_video_and_audio_src(tmp_path):
    # review12 #24 P1/P2: the element and its fallback text survive,
    # the remote src does not, and one media post must not fail the
    # whole year book.
    html = (
        '<p>clip</p>'
        '<video controls src="https://c/v.mp4">fallback</video>'
        '<video controls src="HTTPS://c/v.mp4"></video>'
        '<video controls src="//c/v.mp4"></video>'
        '<video controls src="ftp://c/v.mp4"></video>'
        '<video controls src="file:///tmp/v.mp4"></video>'
        '<audio src="https://c/a.mp3">no audio</audio>'
        '<audio src="//c/a.mp3"></audio>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    _assert_self_contained_book(
        report, ids, ["https://c/", "//c/", "ftp://c/", "file:///"])
    chapter = _chapters_text(report["path"])
    assert "clip" in chapter and "fallback" in chapter
    assert "no audio" in chapter


def test_build_drops_external_svg_use_href(tmp_path):
    # review12 #24 P3: an external sprite sheet cannot be fetched and
    # EPUB forbids the reference, so the <use> element is dropped
    # while an internal #fragment <use> is kept.
    html = (
        '<p>icon</p>'
        '<svg><use href="https://c/s.svg#x"/></svg>'
        '<svg><use xlink:href="https://c/s.svg#y"/></svg>'
        '<svg><use xlink:href="//c/s.svg#z"/></svg>'
        '<svg viewBox="0 0 8 8"><use href="#local"/></svg>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    _assert_self_contained_book(report, ids, ["https://c/", "//c/"])
    chapter = _chapters_text(report["path"])
    assert "#local" in chapter
    assert "https://c/s.svg" not in chapter


def test_build_sanitizes_inline_style_background_image(tmp_path):
    # review12 #24 P4: CSS inside a style attribute is sanitized, so
    # no network background image survives into the chapter.
    html = (
        '<p>styling</p>'
        '<div style="background-image:url(https://c/bg.png)glyph">a</div>'
        '<div style="background-image:URL(HTTPS://c/b.png)glyph">b</div>'
        '<div style="background-image:url(//c/b2.png)glyph">c</div>'
        '<div style="background-image:url(file:///tmp/b.png)glyph">d</div>'
        '<div style="background-image:url(ftp://c/b3.png)glyph">e</div>'
        '<div style="color:red">safe</div>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    _assert_self_contained_book(
        report, ids, ["https://c/", "//c/", "ftp://c/", "file:///"])
    chapter = _chapters_text(report["path"])
    # The safe declaration is not collateral damage.
    assert "color:red" in chapter
    assert "styling" in chapter and ">safe<" in chapter


def test_build_video_poster_uses_placeholder(tmp_path):
    # review12 #24 P5: one embedded video poster must not make the
    # whole year book unbuildable; every poster becomes the in-book
    # placeholder image instead of a remote reference.
    html = (
        '<p>poster</p>'
        '<video controls poster="https://c/p.jpg"></video>'
        '<video controls poster="//c/p2.jpg"></video>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    chapter = _chapters_text(report["path"])
    placeholder = f"images/{lj_archiver.PLACEHOLDER_IMAGE_NAME}"
    assert chapter.count(placeholder) >= 2
    assert "https://c/" not in chapter and "//c/" not in chapter
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason


def test_build_packages_or_deliberately_removes_stylesheets(tmp_path):
    # review12 #24 M1: P6. sanitize_xhtml silently drops <style> and
    # <link rel=stylesheet> today, so the post's own CSS never
    # reaches the book; M3 must package (or deliberately remove) it.
    html = (
        '<p>css</p>'
        '<style>.chapter{color:red}</style>'
        '<link rel="stylesheet" href="styles/a.css">')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    chapter = _chapters_text(report["path"])
    packaged = [name for name, _ in _members(report["path"])
                if name.endswith(".css")]
    soup = BeautifulSoup(chapter, "html.parser")
    assert soup.find("style") is not None or packaged
    assert _external_references(_members(report["path"])) == []


def test_final_zip_has_no_external_references(tmp_path):
    # review12 #24 §8.29: scan every chapter/CSS/SVG member of the
    # produced book, attribute-free and case-insensitively. External
    # hyperlinks are a documented limit (§9), so the fixture carries
    # resource references only. RED until M3 packaging exists.
    html = (
        '<p>mixed</p>'
        '<img src="./images/x.png"/>'
        '<video controls src="https://c/v.mp4" poster="https://c/p.jpg">'
        'fallback</video>'
        '<audio src="//c/a.mp3"></audio>'
        '<svg><use href="https://c/s.svg#x"/></svg>'
        '<div style="background-image:url(https://c/bg.png)glyph">a</div>'
        '<style>.c{background-image:url(https://c/b.png)}</style>'
        '<link rel="stylesheet" href="https://c/a.css">')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html,
         [_img(1)])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    assert _external_references(_members(report["path"])) == []


def test_build_does_not_modify_stored_html(tmp_path):
    # review12 #24 §2: nothing is written into posts.html, so
    # content_sha256, the fingerprint and the captured HTML stay
    # byte-identical across build and validation.
    html = (
        '<p>keep</p>'
        '<video controls src="https://c/v.mp4" poster="https://c/p.jpg">'
        'fallback</video>'
        '<audio src="https://c/a.mp3"></audio>'
        '<svg><use href="https://c/s.svg#x"/></svg>'
        '<div style="background-image:url(https://c/bg.png)glyph">a</div>'
        '<style>.c{color:red}</style>'
        '<link rel="stylesheet" href="https://c/a.css">'
        '<img src="https://c/i.png"/>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        before = store.get_post(ids[0])["html"]
    lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        after = store.get_post(ids[0])["html"]
    assert after == before == html


def test_legacy_db_without_resource_rows_still_builds(tmp_path):
    # review12 #24 §1: a legacy readable DB without the styling
    # tables behaves exactly as today (no stylesheets, CSS-less
    # chapters, a valid book) and read-only opens do not require the
    # new tables.
    html = ('<p>legacy</p>'
            '<video controls src="https://c/v.mp4">fallback</video>'
            '<svg><use href="https://c/s.svg#x"/></svg>'
            '<img src="./images/x.png"/>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html,
         [_img(1)])])
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, 2024)))
    try:
        for table in ("resources", "post_resources",
                      "pending_post_resources"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=False) as store:
        row = store.get_post(ids[0])
        assert row is not None
        assert (row.get("resources") or []) == []
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        before = store.get_post(ids[0])["html"]
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    _assert_self_contained_book(report, ids, ["https://c/"])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        after = store.get_post(ids[0])["html"]
    assert after == before

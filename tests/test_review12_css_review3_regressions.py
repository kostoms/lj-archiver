"""Third independent-review regression specs for issue #27 EPUB CSS.

Each case is a literal string or a tiny in-memory EPUB ZIP.  The suite
is offline and never reads ``archive*/`` or ``.env``.
"""

import zipfile

import pytest

import lj_archiver

STYLE_MEMBERS = {"EPUB/chap.xhtml", "EPUB/styles/child.css"}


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


def _style_problem(css, members=STYLE_MEMBERS):
    return lj_archiver._epub_css_reference_problem(
        "EPUB/chap.xhtml", css, members, "EPUB/chap.xhtml", "<style>")


# --- 1. XHTML <style> is XML-transparent -------------------------------


@pytest.mark.parametrize("css", [
    "u<!--x-->rl(https://evil.example/x.png)",
    "u<![CDATA[]]>rl(https://evil.example/x.png)",
    '@im<!--x-->port "https://evil.example/x.css"; .a{color:red}',
    "u<?x?>rl(https://evil.example/x.png)",
    "u&#114;l(https://evil.example/x.png)",
    ".a{color:var(--x, u&#114;l(https://evil.example/x.png))}",
])
def test_style_context_rejects_xml_transparent_payloads(css, tmp_path):
    out = lj_archiver._safe_epub_style_css(css)
    assert "evil.example" not in out, css
    assert _style_problem(css) is not None, css
    assert _style_problem(out) is None, out
    assert lj_archiver._safe_epub_style_css(out) == out

    book = tmp_path / "xml-transparent.epub"
    _tiny_book(book, f"<style>{css}</style>")
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, (css, reason)


def test_style_context_keeps_safe_outer_cdata_and_plain_css(tmp_path):
    wrapped = "<![CDATA[ .a{color:red} ]]>"
    out = lj_archiver._safe_epub_style_css(wrapped)
    assert "color:red" in out and ".a" in out
    assert "<![CDATA[" not in out and "]]>" not in out
    assert _style_problem(wrapped) is None
    assert _style_problem(".a{color:red}") is None
    assert lj_archiver._safe_epub_style_css(".a{color:red}") == (
        ".a{color:red}")

    book = tmp_path / "style-safe.epub"
    _tiny_book(book, f"<style>{wrapped}</style>")
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


# --- 2. Unexpected top-level closing brace -----------------------------


@pytest.mark.parametrize("payload,needle", [
    ("url(https://evil.example/x)", "evil.example"),
    ("url(javascript:alert(1))", "javascript"),
])
def test_unexpected_top_level_brace_keeps_safe_rule(payload, needle):
    css = f".a{{color:red}} background:{payload}}}"
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out and ".a" in out
    assert needle not in out.lower()
    assert "url(" not in out.lower()
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/x.css", out, {"EPUB/styles/x.css"},
        "EPUB/styles/x.css") is None


@pytest.mark.parametrize("payload,needle", [
    ("url(https://evil.example/x)", "evil.example"),
    ("url(javascript:alert(1))", "javascript"),
])
def test_unexpected_top_level_brace_malformed_only_is_safe(payload, needle):
    out = lj_archiver._safe_epub_css(f"background:{payload}}}")
    assert out.strip() == "" or needle not in out.lower()
    assert "url(" not in out.lower()
    assert lj_archiver._safe_epub_css(out) == out


# --- 3. CDATA may not inject active markup through sanitize_xhtml -----


def test_sanitize_xhtml_cdata_script_is_escaped_or_removed():
    raw = ('<div class="entry"><body><![CDATA[<script>'
           'alert(document.cookie)</script>]]></body></div>')
    out = lj_archiver.sanitize_xhtml(raw)
    assert "<script" not in out.lower()


def test_sanitize_xhtml_cdata_style_is_escaped_or_removed():
    raw = ('<div><![CDATA[<style>.a{background:url('
           'https://evil.example/x.png)}</style>]]></div>')
    out = lj_archiver.sanitize_xhtml(raw)
    lowered = out.lower()
    assert "<style" not in lowered
    assert "<script" not in lowered


@pytest.mark.parametrize("body", [
    "<script>alert(1)</script>",
    "<svg:script>alert(1)</svg:script>",
])
def test_validator_rejects_direct_and_namespaced_script(tmp_path, body):
    book = tmp_path / "script.epub"
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, (body, reason)


def test_validator_accepts_escaped_script_text(tmp_path):
    book = tmp_path / "escaped.epub"
    _tiny_book(book, "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>")
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


# --- 4. Mixed CDATA/BOM CSS capture and uppercase packaged members -----


@pytest.mark.parametrize("data", [
    b"<![CDATA[ x ]]>.a{color:red}",
    b"\xef\xbb\xbf<![CDATA[ x ]]>.a{color:red}",
])
def test_captured_css_rejects_mixed_cdata_with_or_without_bom(data):
    ok, mime, error = lj_archiver._validate_resource_content(
        data, lj_archiver._RESOURCE_ROLE_STYLESHEET)
    assert ok is False
    assert mime is None
    assert error


def test_captured_css_accepts_pure_css_payload():
    ok, mime, error = lj_archiver._validate_resource_content(
        b".a{color:red}", lj_archiver._RESOURCE_ROLE_STYLESHEET)
    assert ok is True
    assert mime == "text/css"
    assert error == ""


@pytest.mark.parametrize("linked", [True, False])
def test_validator_rejects_uppercase_css_member(tmp_path, linked):
    css = b".a{background:url(https://evil.example/x.png)}"
    body = ('<link rel="stylesheet" href="styles/a.CSS"/>' if linked
            else "<p>ok</p>")
    book = tmp_path / f"upper-{linked}.epub"
    _tiny_book(book, body, (("EPUB/styles/a.CSS", css),))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, (linked, reason)


# --- 5. Namespaced style/script elements -------------------------------


@pytest.mark.parametrize("tag", ["svg:style", "xhtml:style"])
def test_sanitize_xhtml_removes_namespaced_style(tag):
    css = ".a{background:url(https://evil.example/x.png)}"
    out = lj_archiver.sanitize_xhtml(f"<div><{tag}>{css}</{tag}></div>")
    lowered = out.lower()
    assert f"<{tag}" not in lowered
    assert "evil.example" not in lowered


@pytest.mark.parametrize("body", [
    "<svg:style>.a{background:url(https://evil.example/x.png)}</svg:style>",
    "<xhtml:style>.a{background:url(https://evil.example/x.png)}"
    "</xhtml:style>",
    "<svg:script>alert(1)</svg:script>",
])
def test_validator_rejects_namespaced_active_markup(tmp_path, body):
    book = tmp_path / "namespaced.epub"
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok, (body, reason)


# --- 6. Local @import is packaged-CSS-only -----------------------------


@pytest.mark.parametrize("css", [
    '@import "styles/child.css"; .a{color:red}',
    '@import url("styles/child.css") screen; .a{color:red}',
])
def test_style_context_rejects_local_import(css):
    problem = _style_problem(css)
    assert problem is not None
    assert "import" in problem.lower() or "css" in problem.lower()


def test_packaged_context_still_accepts_resolved_local_import():
    members = {"EPUB/styles/a.css", "EPUB/styles/child.css"}
    css = '@import url("child.css"); .a{color:red}'
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", css, members, "EPUB/styles/a.css") is None

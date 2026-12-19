"""Regression specs for the independent review of issue #27."""

import time
import zipfile

import pytest

import lj_archiver


def _tiny_book(path, body_xhtml, extra_members=()):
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
        zf.writestr("EPUB/chap.xhtml", body_xhtml)


def _wrap(body):
    return f"<html><body>{body}</body></html>"


def test_legacy_cdo_cdc_wrappers_parse_inner_css():
    css = "<!-- .a{color:red} -->"
    stream = lj_archiver._css_tokenize(css)
    assert stream.malformed_at is None
    kinds = [token.kind for token in stream.tokens]
    assert "cdo" in kinds and "cdc" in kinds
    assert "comment" not in kinds
    out = lj_archiver._safe_epub_css(css)
    assert out == css
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", css) is None

    hidden_import = (
        r'<!-- @\69 mport "https\3a \2f \2f evil.example/x.css";'
        " --> .b{color:red}")
    assert lj_archiver._epub_css_reference_problem(
        "x.css", hidden_import) is not None
    out = lj_archiver._safe_epub_css(hidden_import)
    assert "evil.example" not in out and ".b{color:red}" in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None

    hidden_url = (
        r'<!-- .a{background:\75\72\6c("https\3a \2f \2f '
        r'evil.example/x.png")} --> .b{color:red}')
    assert lj_archiver._epub_css_reference_problem(
        "x.css", hidden_url) is not None
    out = lj_archiver._safe_epub_css(hidden_url)
    assert "evil.example" not in out and ".b{color:red}" in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None


@pytest.mark.parametrize("value", [
    "da\tta:image/png;base64,iVBORw0KGgo=",
    "da\tta:image/svg+xml,<svg onload=alert(1)>",
    "da\tta:image/png;base64," + "A" * 5000,
])
def test_css_reference_class_rejects_tab_in_data_scheme(value):
    assert lj_archiver._css_reference_class(value) == "unsupported"


def test_data_scheme_bypass_is_sanitized_and_rejected():
    css = (
        '.a{background:url("da\\9 ta:image/svg+xml,'
        '<svg onload=alert(1)>"); color:red}')
    assert lj_archiver._css_policy_problem(css) is not None
    out = lj_archiver._safe_epub_css(css)
    assert "url(" not in out and "data:" not in out
    assert "color:red" in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", css) is not None
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None

    style = lj_archiver._epub_sanitize_style_attribute(
        'background:url("da\\9 ta:image/png;base64,iVBORw0KGgo="); '
        "color:red")
    assert "url(" not in style and "color:red" in style

    oversized = (
        '.a{background:url("da\\9 ta:image/png;base64,'
        + "A" * 5000 + '"); color:red}')
    out = lj_archiver._safe_epub_css(oversized)
    assert "url(" not in out and "color:red" in out


def test_import_target_string_with_nested_supports_url():
    members = {"EPUB/styles/a.css", "EPUB/styles/child.css"}
    css = (
        '@import "https://evil.example/a.css" '
        'supports(background: url("child.css"));\n.a{color:red}')
    refs = lj_archiver._css_discover_references(
        css, base_url="https://example.test/styles/a.css")
    assert [ref.kind for ref in refs] == ["import", "url"]
    assert refs[0].value == "https://evil.example/a.css"
    assert refs[0].resolved_url == "https://evil.example/a.css"
    assert refs[1].value == "child.css"
    assert refs[1].resolved_url == (
        "https://example.test/styles/child.css")
    assert lj_archiver._css_policy_problem(
        css, member_paths=members,
        source_member="EPUB/styles/a.css",
        allow_local_members=True, allow_import=True) is not None
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", css, members,
        "EPUB/styles/a.css") is not None
    out = lj_archiver._safe_epub_css(css)
    assert "@import" not in out and "evil.example" not in out
    assert ".a{color:red}" in out
    assert lj_archiver._safe_epub_css(out) == out

    nested = (
        '@import "child.css" '
        'supports(background: url("https://evil.example/x.png"));')
    assert lj_archiver._css_policy_problem(
        nested, member_paths=members,
        source_member="EPUB/styles/a.css",
        allow_local_members=True, allow_import=True) is not None

    malformed = "@import supports(background: url(child.css));"
    refs = lj_archiver._css_discover_references(malformed)
    assert [ref.kind for ref in refs] == ["url"]
    assert lj_archiver._css_policy_problem(
        malformed, member_paths=members,
        source_member="EPUB/styles/a.css",
        allow_local_members=True, allow_import=True) is not None


def test_malformed_top_level_prefix_is_truncated_and_idempotent():
    css = ".a{color:red}\n@import url(https://evil.example/x)]"
    out = lj_archiver._safe_epub_css(css)
    assert "evil.example" not in out and "@import" not in out
    assert ".a{color:red}" in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None

    declaration = (
        ".a{color:red;background:url(https://evil.example/x)]}")
    out = lj_archiver._safe_epub_css(declaration)
    assert "evil.example" not in out and "color:red" in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None


def test_var_taint_propagation_is_linear():
    count = 8000
    chain = [
        f"--v{index}:var(--v{index - 1})"
        for index in range(count - 1, 0, -1)
    ]
    chain.append("--v0:url(https://evil.example/a.png)")
    css = (
        ":root{" + ";".join(chain) + "} "
        f".a{{background:var(--v{count - 1}); color:red}}")
    started = time.monotonic()
    analysis = lj_archiver._css_policy_analyze(css)
    elapsed = time.monotonic() - started
    assert "--v0" in analysis.tainted_vars
    assert f"--v{count - 1}" in analysis.tainted_vars
    assert elapsed < 5.0


def test_custom_property_names_are_case_sensitive():
    bad_chain = (
        ":root{--U:url(https://evil.example/a.png);"
        "--V:var(--U);--W:var(--V)} "
        ".a{background:var(--W); color:red}")
    analysis = lj_archiver._css_policy_analyze(bad_chain)
    assert {"--U", "--V", "--W"} <= set(analysis.tainted_vars)
    out = lj_archiver._safe_epub_css(bad_chain)
    assert "evil.example" not in out
    assert "background:var(--W)" not in out
    assert ".a{" in out and "color:red" in out

    case_split = (
        ":root{--Bad:url(https://evil.example/a.png);--bad:red} "
        ".a{background:var(--Bad); color:var(--bad)}")
    analysis = lj_archiver._css_policy_analyze(case_split)
    assert "--Bad" in analysis.tainted_vars
    assert "--bad" not in analysis.tainted_vars
    out = lj_archiver._safe_epub_css(case_split)
    assert "evil.example" not in out
    assert "background:var(--Bad)" not in out
    assert "--bad:red" in out
    assert "color:var(--bad)" in out


@pytest.mark.parametrize("value", [
    "data:image/svg+xml;base64,PHN2ZyBvbmxvYWQ9YWxlcnQoMSk+",
    "data:;base64,AAAA",
])
def test_svg_and_empty_mime_data_uris_are_rejected(value):
    assert lj_archiver._css_reference_class(value) == "unsupported"
    css = f".a{{background:url({value}); color:red}}"
    assert lj_archiver._css_policy_problem(css) is not None
    out = lj_archiver._safe_epub_css(css)
    assert "data:" not in out and "color:red" in out
    assert lj_archiver._epub_css_reference_problem("x.css", css) is not None
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None


def test_valid_data_uris_still_accepted():
    png = "data:image/png;base64,iVBORw0KGgo="
    font = "data:font/woff2;base64,d09GMg=="
    assert lj_archiver._css_reference_class(png) == "data"
    assert lj_archiver._css_reference_class(font) == "data"
    css = (f".a{{background:url({png})}} "
           f"@font-face{{font-family:X;src:url({font})}}")
    assert lj_archiver._css_policy_problem(css) is None


def test_xhtml_style_cdata_wrapper_is_preserved(tmp_path):
    css = "<![CDATA[ .a { color: red } ]]>"
    # Direct stylesheet sanitizing never unwraps CDATA: only the XHTML
    # <style> context below may unwrap one matching wrapper.
    out = lj_archiver._safe_epub_css(css)
    assert "color: red" not in out
    assert "<![CDATA[" not in out and "]]>" not in out
    assert out.strip() == ""
    assert lj_archiver._safe_epub_css(out) == out

    members = {"EPUB/chap.xhtml"}
    assert lj_archiver._epub_css_reference_problem(
        "chap.xhtml", css, members, "EPUB/chap.xhtml", "<style>") is None
    unsafe = (
        "<![CDATA[ .a{background:url("
        "https://evil.example/x.png)} ]]>")
    assert lj_archiver._epub_css_reference_problem(
        "chap.xhtml", unsafe, members,
        "EPUB/chap.xhtml", "<style>") is not None
    assert lj_archiver._safe_epub_css(
        "<![CDATA[ .a{background:url("
        "https://evil.example/x.png)} ]]>"
    ) == ""
    assert lj_archiver._epub_css_reference_problem(
        "x.css", css, members, "EPUB/styles/x.css") is not None

    style_css = lj_archiver._epub_style_css_text(
        "<style><![CDATA[ .a { color: red } ]]></style>")
    assert ".a" in style_css and "color: red" in style_css
    assert "<![CDATA[" not in style_css and "]]>" not in style_css

    safe_book = tmp_path / "cdata-safe.epub"
    _tiny_book(safe_book, _wrap(
        "<style><![CDATA[ .a{color:red} ]]></style>"))
    ok, reason = lj_archiver._validate_epub_book(safe_book)
    assert ok, reason

    bad_book = tmp_path / "cdata-unsafe.epub"
    _tiny_book(bad_book, _wrap(
        "<style><![CDATA[ .a{background:url("
        "https://evil.example/x.png)} ]]></style>"))
    ok, reason = lj_archiver._validate_epub_book(bad_book)
    assert not ok and "css" in reason.lower()

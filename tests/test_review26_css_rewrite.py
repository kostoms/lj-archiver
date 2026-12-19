"""Member-relative CSS rewriting and member-aware sanitizers (#26).

Task 4 of docs/superpowers/plans/2026-12-19-css-resources.md. This
file is RED until the member-context helpers land:

- ``_epub_member_relative_ref`` turns one book member into the
  relative reference another member needs, refusing escapes;
- ``_epub_rewrite_css_refs`` replaces only references whose resolved
  URL is packaged, using the #27 discovery/span primitives and never
  reserializing the untouched bytes;
- ``_safe_epub_css``/``_safe_epub_style_css`` accept an optional member
  context, so rewritten local references classify ``embedded`` while
  the default call keeps dropping local references and imports;
- ``_epub_rewrite_style_attribute`` and ``_epub_style_css_text``
  rewrite inline sources only when the context is supplied.
"""

import pytest

import lj_archiver


def test_member_relative_ref_uses_book_directories():
    rel = lj_archiver._epub_member_relative_ref
    assert rel("EPUB/styles/a.css", "EPUB/images/x.png") == "../images/x.png"
    assert rel("styles/a.css", "fonts/f.woff2") == "../fonts/f.woff2"
    assert rel("EPUB/abc.xhtml", "EPUB/images/x.png") == "images/x.png"
    assert rel("abc.xhtml", "images/x.png") == "images/x.png"
    with pytest.raises(ValueError):
        rel("styles/a.css", "../../etc/passwd")


def test_rewrite_css_refs_maps_only_packaged_members():
    sha = "a" * 64
    css = ('.a{background:url(../img/x.png)} '
           '.b{background:url(https://cdn.example/y.png)} '
           '.c{background:url(#frag)} '
           '.d{background:url(data:image/png;base64,iVBORw0KGgo=)}')
    mapping = {lj_archiver._resource_url_key(
        "https://e.test/img/x.png"): f"images/{sha}.png"}
    out = lj_archiver._epub_rewrite_css_refs(
        css, base_url="https://e.test/styles/main.css",
        source_member="styles/main.css", url_members=mapping)
    assert f"url(../images/{sha}.png)" in out
    assert "cdn.example/y.png" in out and "#frag" in out
    assert "data:image/png;base64,iVBORw0KGgo=" in out
    assert out.replace(f"url(../images/{sha}.png)",
                       "url(../img/x.png)") == css


def test_safe_epub_css_with_member_context_keeps_rewritten_refs():
    css = ('.a{background:url(../images/x.png)} '
           '@font-face{font-family:X;src:url(../fonts/f.woff2) '
           'format("woff2")}')
    members = {"EPUB/images/x.png", "EPUB/fonts/f.woff2"}
    assert lj_archiver._safe_epub_css(
        css, member_paths=members,
        source_member="EPUB/styles/main.css") == css


def test_safe_epub_css_default_still_drops_local_refs_and_imports():
    css = ".a{background:url(../images/x.png)} @import url('b.css');"
    out = lj_archiver._safe_epub_css(css)
    assert "../images/x.png" not in out
    assert "@import" not in out


def test_rewrite_style_attribute_keeps_safe_declarations_and_local_image():
    sha = "a" * 64
    value = ("color:red; background-image:url(https://e.test/bg.png); "
             "border-image:url(https://evil.example/b.png) 30")
    mapping = {lj_archiver._resource_url_key(
        "https://e.test/bg.png"): f"images/{sha}.png"}
    out = lj_archiver._epub_rewrite_style_attribute(
        value, base_url="https://e.test/post",
        source_member="EPUB/abc.xhtml", url_members=mapping,
        member_paths={f"EPUB/images/{sha}.png"})
    assert "color:red" in out
    assert f"url(images/{sha}.png)" in out
    assert "evil.example" not in out


def test_rewrite_style_attribute_preserves_safe_ref_free_text():
    value = "color: red; margin: 0 auto"
    assert lj_archiver._epub_rewrite_style_attribute(
        value, base_url="https://e/post", source_member="EPUB/a.xhtml",
        url_members={}, member_paths=set()) == value


def test_epub_style_css_text_rewrites_with_context_only():
    sha = "a" * 64
    html = '<style>.a{background:url(https://e.test/bg.png)}</style>'
    mapping = {lj_archiver._resource_url_key(
        "https://e.test/bg.png"): f"images/{sha}.png"}
    out = lj_archiver._epub_style_css_text(
        html, base_url="https://e.test/post",
        source_member="styles/0.css", url_members=mapping,
        member_paths={f"EPUB/images/{sha}.png"})
    assert f"url(../images/{sha}.png)" in out
    # The default call keeps the current sanitizer behavior: the
    # external reference is dropped, so no CSS text survives.
    assert lj_archiver._epub_style_css_text(html) == ""

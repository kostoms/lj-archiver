"""EPUB stylesheet packaging (review12 #24, plan M2+M3).

M2 is a conservative, in-repo CSS scanner (no tinycss2, no new
dependency, no network) and M3 packages what it accepts. This file is
the RED specification of that behaviour:

- ``_safe_epub_css`` keeps declarations that can exist in an offline
  book and *removes the whole declaration* when it carries an unsafe
  ``url()``, an ``@import``, or a script-capable construct
  (``javascript:``, ``expression(``, ``behavior``, ``-moz-binding``);
- ``_epub_style_css_text`` extracts only the sanitized text of the
  ``<style>`` elements of a stored fragment (never the ``<link>``
  elements, never the input itself);
- ``_epub_css_member_name`` is content-addressed and stable, so the
  same stylesheet is packaged once per book;
- ``build_year_epub`` packages the sanitized CSS as
  ``styles/<sha>.css`` and links it from the chapter, leaving the
  stored HTML untouched and the final ZIP free of external references.
"""

import zipfile

import lj_archiver


# --- scanner: safe declarations are kept --------------------------------


def test_safe_epub_css_keeps_safe_declarations():
    # review12 §3: the scanner is conservative, not destructive;
    # declarations that need no resource survive byte-identically.
    css = ".chapter{color:red}"
    assert lj_archiver._safe_epub_css(css) == css
    css = ("p{font-size:12pt;margin:0 auto}\n"
           "@media screen{.b{background:url(#frag)}}\n"
           "/* a comment */\n.c{content:\"a;b\"}")
    out = lj_archiver._safe_epub_css(css)
    assert "font-size:12pt" in out
    assert "margin:0 auto" in out
    assert "background:url(#frag)" in out
    assert 'content:"a;b"' in out


def test_safe_epub_css_removes_unsafe_url_declarations():
    # review12 §3 rules 2/7/8: the declaration is the unit of removal,
    # never the whole stylesheet and never a ``none`` substitution.
    css = ".chapter{color:red;background-image:url(https://c/b.png)}"
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out
    assert "background-image" not in out
    assert "https://c/" not in out
    for value in ("HTTPS://c/b.png", "//c/b.png", "file:///tmp/b.png",
                  "ftp://c/b.png", "blob:c/b.png", "about:blank",
                  "images/missing.png", "unterminated"):
        css = f".chapter{{background-image:url({value})}}"
        out = lj_archiver._safe_epub_css(css)
        assert ".chapter" not in out, value
        assert value not in out, value
    # A rule whose every declaration is unsafe disappears completely.
    css = ".a{background-image:url(https://c/b.png)}.b{color:red}"
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out and ".b" in out
    assert ".a" not in out and "https://c/" not in out


def test_safe_epub_css_keeps_bounded_data_uri_declarations():
    # review12 §4: a bounded, base64 inline data URI is accepted by the
    # existing helper; anything unbounded/script-capable is not.
    img = ("data:image/png;base64,"
           "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC"
           "0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")
    font = "data:font/woff2;base64,d09GMg=="
    out = lj_archiver._safe_epub_css(
        f".chapter{{color:red;background-image:url({img})}}")
    assert "color:red" in out
    assert img in out
    face = f"@font-face{{font-family:X;src:url({font})}}"
    assert font in lj_archiver._safe_epub_css(face)
    smashed = "data:image/svg+xml,<svg onload=alert(1)>"
    out = lj_archiver._safe_epub_css(
        f".a{{color:red;background:url({smashed})}}")
    assert "color:red" in out
    assert "svg" not in out and "color:red;background" not in out
    oversized = "data:image/png;base64," + "A" * 5000
    out = lj_archiver._safe_epub_css(f".a{{background:url({oversized})}}")
    assert "AAAAA" not in out


def test_safe_epub_css_removes_dangerous_css_and_imports():
    # review12 §3: CSS that reaches the book must carry no active
    # content and no external stylesheet at all (nothing is fetched).
    css = (
        '@import url("https://c/x.css");\n'
        '@import "//c/x.css";\n'
        '@charset "utf-8";\n'
        ".a{color:red;behavior:url(x.htc)}\n"
        ".b{-moz-binding:url(x.xml)}\n"
        ".c{width:expression(alert(1))}\n"
        ".d{background:url(javascript:alert(1))}\n"
        ".e{color:blue}")
    out = lj_archiver._safe_epub_css(css)
    assert "color:blue" in out
    assert "-moz-binding" not in out and "behavior" not in out
    assert "expression(" not in out and "javascript:" not in out
    assert "@import" not in out
    assert "https://c/" not in out and "//c/" not in out
    # @charset is inert encoding metadata and is dropped from packaged CSS.
    assert "@charset" not in out


def test_safe_epub_css_removes_nested_and_font_face_external_sources():
    # review12 §3 rules 4/5/6: nested at-rules and @font-face src are
    # scanned with the same linear scanner; the declaration is removed.
    css = ("@media print{.a{background:url(https://c/b.png)}"
           ".b{color:red}}\n"
           "@font-face{font-family:X;src:url(https://c/f.woff2)}")
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out
    assert "font-family:X" in out
    assert "src" not in out
    assert "https://c/" not in out
    # A nested @import is found at any brace depth.
    css = "@media print{@import url(https://c/x.css);.b{color:red}}"
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out
    assert "@import" not in out and "https://c/" not in out


# --- extraction from stored HTML ---------------------------------------


def test_epub_style_css_text_extracts_style_elements_only():
    # review12 #24 P6: the post's own <style> text is captured before
    # sanitize_xhtml removes the element; a <link> is never a source.
    html = ('<p>css</p>'
            '<style>.chapter{color:red}</style>'
            '<link rel="stylesheet" href="styles/a.css">')
    original = html
    out = lj_archiver._epub_style_css_text(html)
    assert out == ".chapter{color:red}"
    assert html == original  # the input fragment is never mutated
    # Several <style> elements are combined in document order, each one
    # sanitized on its own.
    html = ('<style>.a{color:red}</style><p>x</p>'
            '<style>.b{background:url(https://c/b.png)}</style>')
    out = lj_archiver._epub_style_css_text(html)
    assert out == ".a{color:red}"
    assert "https://c/" not in out
    # No <style> (or nothing but an external <link>) means no CSS.
    assert lj_archiver._epub_style_css_text('<p>x</p>') == ""
    assert lj_archiver._epub_style_css_text(
        '<link rel="stylesheet" href="https://c/a.css">') == ""
    assert lj_archiver._epub_style_css_text("") == ""


# --- packaged member name ----------------------------------------------


def test_epub_css_member_name_is_content_addressed():
    # review12 §4: styles/<sha>.css, content hash, stable across calls
    # so one stylesheet is packaged once per book.
    css = ".chapter{color:red}"
    name = lj_archiver._epub_css_member_name(css)
    assert name == lj_archiver._epub_css_member_name(css)
    assert name != lj_archiver._epub_css_member_name(css + "\n")
    assert name.startswith("styles/") and name.endswith(".css")
    digest = name[len("styles/"):-len(".css")]
    assert len(digest) == 16
    assert all(ch in "0123456789abcdef" for ch in digest)
    assert digest == lj_archiver.hashlib.sha256(
        css.encode("utf-8")).hexdigest()[:16]


# --- builder integration -----------------------------------------------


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


def test_build_packages_inline_style_once_and_links_it(tmp_path):
    # review12 #24 M3: the sanitized CSS is packaged as
    # styles/<sha>.css, linked from the chapter, deduplicated across
    # posts, and the stored HTML stays byte-identical.
    html = ('<p>css</p>'
            '<style>.chapter{color:red;'
            'background-image:url(https://c/b.png)}</style>'
            '<link rel="stylesheet" href="https://c/a.css">')
    other = ('<p>same</p>'
             '<style>.chapter{color:red;'
             'background-image:url(https://c/b.png)}</style>')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, []),
        ("https://x/b.html", "Beta", "2024-02-01 10:00", other, [])])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        before = [store.get_post(pid)["html"] for pid in ids]
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    css_members = [name for name, _ in members if name.endswith(".css")]
    assert len(css_members) == 1, css_members
    css_bytes = dict(members)[css_members[0]]
    text = css_bytes.decode("utf-8")
    assert "color:red" in text
    assert "https://c/" not in text
    assert "background-image" not in text
    digest = css_members[0][len("EPUB/styles/"):-len(".css")]
    assert len(digest) == 16
    chapters = "\n".join(
        data.decode("utf-8", "ignore") for name, data in members
        if name.endswith(".xhtml"))
    assert f'href="styles/{digest}.css"' in chapters
    assert 'rel="stylesheet"' in chapters
    assert "https://c/" not in chapters
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert [store.get_post(pid)["html"] for pid in ids] == before


def test_build_drops_unusable_css_completely(tmp_path):
    # review12 §3 rule 8: a fragment whose whole CSS is unusable builds
    # without a packaged member and without any external reference.
    html = ('<p>css</p>'
            '<style>@import url("https://c/x.css");'
            '.a{background:url(https://c/b.png)}</style>'
            '<link rel="stylesheet" href="https://c/a.css">')
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    assert [name for name, _ in members if name.endswith(".css")] == []
    chapters = "\n".join(
        data.decode("utf-8", "ignore") for name, data in members
        if name.endswith((".xhtml", ".html")))
    assert "https://c/" not in chapters
    assert "<style" not in chapters.lower() and "stylesheet" not in chapters
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
"""Pure CSS discovery for CSS-only EPUB resources (#26).

Task 2 of docs/superpowers/plans/2026-12-19-css-resources.md. Four
pure, local helpers:

- ``_css_discover_references(..., declarations_only=True)`` reads a
  ``style`` attribute declaration list exactly like a stylesheet;
- ``_resource_url_key`` is the stable http(s) correlation key used by
  capture and build (fragment stripped, scheme/host lowercased,
  default ports dropped, protocol-relative treated as https);
- ``_css_expand_import_sources`` follows only captured stylesheets
  reachable through discovered ``@import`` refs, in seed order, once,
  bounded by depth/source caps and cycles, and never fetches;
- ``_epub_html_css_sources`` yields ``<style>`` bodies and ``style``
  attributes in document order, unwrapping one CDATA wrapper.

Everything here is offline and deterministic. This file is RED until
the helpers land.
"""

import lj_archiver


def test_discover_references_declarations_only_reads_style_attributes():
    css = ('background-image:url(../img/bg.png); color:red; '
           'border-image:url(https://cdn.test/b.png) 30')
    refs = lj_archiver._css_discover_references(
        css, "https://example.test/2024/01/01/1.html",
        declarations_only=True)
    assert [r.kind for r in refs] == ["url", "url"]
    assert refs[0].value == "../img/bg.png"
    assert refs[0].resolved_url == "https://example.test/2024/01/img/bg.png"
    assert refs[1].value == "https://cdn.test/b.png"


def test_resource_url_key_normalizes_fragments_ports_and_protocol_relative():
    key = lj_archiver._resource_url_key
    assert key("HTTPS://Example.TEST:443/a.png#x") == \
        key("https://example.test/a.png")
    assert key("//cdn.example.test/a.png") == \
        key("https://cdn.example.test/a.png")
    assert key("http://Example.TEST:80/a.png?q=1") == \
        key("http://example.test/a.png?q=1")
    assert key("http://example.test:8080/a.png") != \
        key("http://example.test/a.png")
    for bad in ("", "images/a.png", "data:image/png;base64,QQ==",
                "#frag", "file:///tmp/a.png", "mailto:x@y"):
        assert key(bad) == ""


def test_css_expand_import_sources_follows_captured_imports_in_order():
    a = ".a{background:url(a.png)} @import url('b.css');"
    b = ".b{background:url(b.png)}"
    url_a, url_b = "https://e/css/a.css", "https://e/css/b.css"
    seeds = [{"key": "css:a", "css_text": a, "base_url": url_a,
              "declarations_only": False}]
    css_by_url = {
        lj_archiver._resource_url_key(url_b):
            {"key": "css:b", "css_text": b, "base_url": url_b,
             "declarations_only": False},
    }
    out = lj_archiver._css_expand_import_sources(seeds, css_by_url)
    assert [(row["base_url"], row["depth"]) for row in out] == [
        (url_a, 0), (url_b, 1)]


def test_css_expand_import_sources_stops_cycles_and_depth_limits():
    a = "@import url(b.css);"
    b = "@import url(a.css);"
    seeds = [{"key": "a", "css_text": a,
              "base_url": "https://e/a.css", "declarations_only": False}]
    by_url = {
        lj_archiver._resource_url_key("https://e/a.css"): seeds[0],
        lj_archiver._resource_url_key("https://e/b.css"):
            {"key": "b", "css_text": b,
             "base_url": "https://e/b.css", "declarations_only": False},
    }
    out = lj_archiver._css_expand_import_sources(seeds, by_url)
    assert [row["key"] for row in out] == ["a", "b"]  # cycle stopped
    # A chain deeper than the cap is truncated, never unbounded.
    deep = {}
    for i in range(12):
        url = f"https://e/{i}.css"
        deep[lj_archiver._resource_url_key(url)] = {
            "key": str(i), "base_url": url,
            "css_text": (f"@import url('{i + 1}.css');"
                         if i < 11 else ".x{color:red}"),
            "declarations_only": False}
    out = lj_archiver._css_expand_import_sources(
        [deep[lj_archiver._resource_url_key("https://e/0.css")]], deep)
    assert max(row["depth"] for row in out) == 8


def test_epub_html_css_sources_covers_style_elements_and_attributes():
    html = ('<style>.a{background:url(a.png)}</style>'
            '<p style="background:url(b.png)">x</p>'
            '<style><![CDATA[.c{color:red}]]></style>'
            '<p style="">empty</p>')
    sources = lj_archiver._epub_html_css_sources(
        html, "https://e/post")
    assert [s["declarations_only"] for s in sources] == [
        False, True, False]
    assert sources[0]["css_text"] == ".a{background:url(a.png)}"
    assert sources[1]["css_text"] == "background:url(b.png)"
    assert sources[2]["css_text"] == ".c{color:red}"
    assert all(s["base_url"] == "https://e/post" for s in sources)
    assert all(s["key"].startswith("inline:") for s in sources)


def test_html_css_sources_do_not_change_or_interpret_markup():
    html = '<style>.a{color:red}</style><script>x</script>'
    assert lj_archiver._epub_html_css_sources(html, "https://e/p") == [
        {"key": "inline:0", "css_text": ".a{color:red}",
         "base_url": "https://e/p", "declarations_only": False}]

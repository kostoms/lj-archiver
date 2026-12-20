"""Review13 #29: tinycss2 is the only production CSS syntax parser."""

import asyncio

import lj_archiver


def test_tinycss2_dependency_is_declared_and_compatible():
    from importlib.metadata import metadata
    version = metadata("tinycss2")
    assert version["Version"] == "1.4.0"
    assert version["Requires-Python"] >= "3.8"


def test_no_custom_tokenizer_or_span_splicer_remains():
    for name in ("_css_tokenize", "_css_apply_replacements",
                 "_css_escape_string", "_css_unquoted_url_safe",
                 "_css_salvage_preview", "_css_render_removals"):
        assert not hasattr(lj_archiver, name), name


def test_parse_bytes_uses_bom_and_charset():
    doc, encoding = lj_archiver._css_parse_bytes(
        b'\xef\xbb\xbf.a{content:"\xd0\xbf"}')
    assert doc.malformed_at is None
    assert encoding is not None
    text = lj_archiver._css_serialize(doc.children)
    assert "\u043f" in text

    doc, encoding = lj_archiver._css_parse_bytes(
        b'@charset "utf-8"; .a{color:red}')
    assert doc.malformed_at is None
    assert encoding is not None


def test_structured_serialization_preserves_important_and_vendor_css():
    css = (".a{-webkit-transform:rotate(1deg)!important;"
           "unknown-prop:foo;color:var(--x, red)}")
    assert lj_archiver._css_policy_problem(css) is None
    assert lj_archiver._safe_epub_css(css) == css
    out = lj_archiver._css_rewrite_references(
        css, lambda ref: None)
    assert out == css


def test_rewrite_is_structural_not_regex_string_replacement():
    css = '.a{background:url("a b.png")}'
    out = lj_archiver._css_rewrite_references(
        css, lambda ref: '../images/x.png')
    assert "url(" in out and "images/x.png" in out
    refs = lj_archiver._css_discover_references(out)
    assert [ref.value for ref in refs] == ["../images/x.png"]


def test_import_conditions_survive_structured_rewrite():
    members = {"EPUB/styles/a.css", "EPUB/styles/child.css"}
    css = ('@import "child.css" layer(theme) '
           'supports(display: grid) screen; .a{color:red}')
    rewritten = lj_archiver._css_rewrite_references(
        css, lambda ref: "child.css"
        if ref.kind == "import" else None,
        base_url="https://e.example/styles/a.css")
    assert "layer(theme)" in rewritten
    assert "supports(display: grid)" in rewritten
    assert "screen" in rewritten
    out = lj_archiver._safe_epub_css(
        rewritten, member_paths=members,
        source_member="EPUB/styles/a.css", allow_import=True)
    assert "@import" in out
    assert "layer(theme)" in out and "screen" in out
    assert "color:red" in out


def test_namespace_uri_is_not_a_resource_reference():
    css = ('@namespace url("http://www.w3.org/1999/xhtml"); '
           '.a{color:red}')
    assert lj_archiver._css_discover_references(css) == []
    assert lj_archiver._css_policy_problem(css) is None
    out = lj_archiver._safe_epub_css(css)
    assert "url(" not in out
    assert '@namespace "http://www.w3.org/1999/xhtml";' in out


def test_malformed_css_never_returns_original_unprocessed_bytes():
    bad = '.a{color:red}.b{background:url(https://evil.example/x'
    out = lj_archiver._safe_epub_css(bad)
    assert "evil.example" not in out
    assert "@import" not in out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None


def test_capture_stylesheet_order_media_inline_and_import_relations():
    class Response:
        def __init__(self, url, body, resource_type="stylesheet",
                     mime="text/css"):
            self.url = url
            self.status = 200
            self.headers = {"content-type": mime}
            self.redirected_from = None
            self._body = body
            self.request = type("Request", (), {
                "url": url, "resource_type": resource_type})()

        async def body(self):
            return self._body

    parent = "https://alice.example/css/parent.css"
    child = "https://alice.example/css/child.css"
    second = "https://alice.example/css/second.css"
    collector = lj_archiver._PageResourceCollector()
    # Network completion order deliberately differs from DOM order.
    for url, body in ((second, b".b{color:blue}"),
                      (child, b".child{color:green}"),
                      (parent, b'@import "child.css"; .a{color:red}')):
        collector.on_response(Response(url, body))
    stylesheets = [
        {"href": parent, "text": "", "source_type": "link",
         "media": "screen", "disabled": False, "rel": "stylesheet",
         "parent_href": "", "import_position": 0, "position": 0},
        {"href": child, "text": "", "source_type": "import",
         "media": "", "disabled": False, "rel": "",
         "parent_href": parent, "import_position": 0, "position": 0},
        {"href": second, "text": "", "source_type": "link",
         "media": "print", "disabled": False, "rel": "stylesheet",
         "parent_href": "", "import_position": 1, "position": 1},
        {"href": "", "text": ".inline{color:black}",
         "source_type": "style", "media": "print", "disabled": False,
         "rel": "", "parent_href": "", "import_position": 2,
         "position": 2},
    ]
    records = asyncio.run(lj_archiver._drain_page_resources(
        collector, "https://alice.example/post.html",
        stylesheets=stylesheets))
    styles = [r for r in records
              if r["role"] == lj_archiver._RESOURCE_ROLE_STYLESHEET]
    assert [r["source_url"] for r in styles[:3]] == [
        parent, child, second]
    assert styles[0]["media"] == "screen"
    assert styles[1]["source_stylesheet"] == parent
    assert styles[2]["media"] == "print"
    assert styles[2]["position"] == 1
    inline = [r for r in styles
              if str(r["source_url"]).startswith("inline:")]
    assert inline and inline[0]["media"] == "print"
    assert inline[0]["data"] == b".inline{color:black}"


def test_styling_fingerprint_tracks_order_media_and_imports_not_retries():
    def record(**over):
        row = {"role": "stylesheet", "source_url": "https://e/a.css",
               "final_url": "https://e/a.css",
               "base_url": "https://e/a.css", "sha256": "a" * 64,
               "status": "downloaded", "position": 0, "media": "",
               "disabled": 0, "rel": "stylesheet", "alternate": 0,
               "source_stylesheet": "", "import_position": None,
               "source_type": "link", "mime_type": "text/css",
               "size_bytes": 10, "attempts": 3,
               "next_retry_at": "2030-01-01T00:00:00Z",
               "error": "operational noise"}
        row.update(over)
        return row

    base = lj_archiver._styling_fingerprint([record()])
    assert base == lj_archiver._styling_fingerprint([
        record(attempts=99, next_retry_at=None, error="other")])
    assert base != lj_archiver._styling_fingerprint([
        record(position=1)])
    assert base != lj_archiver._styling_fingerprint([
        record(media="print")])
    assert base != lj_archiver._styling_fingerprint([
        record(source_stylesheet="https://e/parent.css")])
    assert base != lj_archiver._styling_fingerprint([
        record(sha256="b" * 64)])

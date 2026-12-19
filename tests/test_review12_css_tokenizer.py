"""RED specification for the in-repo CSS tokenizer/parser and the pure
reference discovery/rewrite API (issue #27, plan Tasks 1 and 2)."""

import zipfile

import pytest

import lj_archiver


def test_tokenizer_spans_and_decoded_values():
    css = ('/* note */ @media screen { .a { color: red; '
           'content: "a;b\\2014"; width: calc(100% - var(--gap)); '
           'background: url(../images/x.png) } }')
    stream = lj_archiver._css_tokenize(css)
    assert stream.malformed_at is None
    assert "".join(css[t.start:t.end] for t in stream.tokens) == css
    kinds = [t.kind for t in stream.tokens]
    assert "comment" in kinds and "at" in kinds and "function" in kinds
    assert "string" in kinds and "url" in kinds
    strings = [t for t in stream.tokens if t.kind == "string"]
    assert strings[0].value == "a;b\u2014"
    assert strings[0].quote == '"'
    assert strings[0].value_start == css.index('a;b')  # inner content
    urls = [t for t in stream.tokens if t.kind == "url"]
    assert urls[0].value == "../images/x.png"
    assert urls[0].quote == ""
    assert urls[0].escaped is False


def test_tokenizer_escaped_identifiers_and_string_escapes():
    css = (r'@\69 mport "https://e/x.css"; '
           r'.x{background-image:\75\72\6c(https://e/a.png); '
           r'content:"\2014"}')
    stream = lj_archiver._css_tokenize(css)
    assert stream.malformed_at is None
    at = [t for t in stream.tokens if t.kind == "at"][0]
    assert at.value == "import" and at.escaped is True
    fn = [t for t in stream.tokens if t.kind == "function"][0]
    assert fn.value.lower() == "url" and fn.escaped is True
    strings = [t for t in stream.tokens if t.kind == "string"]
    assert strings[-1].value == "\u2014" and strings[-1].escaped is False


@pytest.mark.parametrize("malformed", [
    "/*", '"abc', "'abc", "url(https://e/x", "url(a b)", "url(a",
    "a\\", 'a{"b\nc"}', 'url(a"b)',
])
def test_tokenizer_malformed_input_returns_prefix_without_raising(malformed):
    stream = lj_archiver._css_tokenize(malformed)
    assert stream.malformed_at is not None
    assert stream.malformed_reason
    assert all(0 <= t.start <= t.end <= stream.malformed_at
               for t in stream.tokens)


def test_parser_builds_nested_rules_at_rules_and_declarations():
    css = ('@media screen { .a { color: red; '
           '& .b { margin: 0 auto } } } '
           '@font-face { font-family: X; src: url(data:font/woff2;base64,d09GMg==) } '
           '@keyframes fade { from { opacity: 0 } 50% { opacity: .5 } }')
    doc = lj_archiver._css_parse(css)
    assert doc.malformed_at is None
    assert [n.kind for n in doc.children] == ["at-rule", "at-rule", "at-rule"]
    media = doc.children[0]
    assert media.name == "media"
    rule = media.children[0]
    assert rule.kind == "rule" and rule.children[0].kind == "declaration"
    assert rule.children[0].name == "color"
    assert css[rule.children[0].value_start:rule.children[0].value_end].strip() == "red"
    nested = rule.children[1]
    assert nested.kind == "rule" and nested.children[0].name == "margin"
    face = doc.children[1]
    assert face.name == "font-face"
    assert [d.name for d in face.children] == ["font-family", "src"]
    keyframes = doc.children[2]
    assert keyframes.name == "keyframes"
    assert all(c.kind == "rule" for c in keyframes.children)


def test_parser_rejects_excessive_nesting_and_never_raises():
    css = ".a{" * 100 + "color:red" + "}" * 100
    doc = lj_archiver._css_parse(css)
    assert doc.malformed_at is not None
    assert "nesting" in doc.malformed_reason.lower()
    for bad in ("", "{", "}", "a{b", "a{color:red", "@media{",
                'a{content:"unterminated}', "url(a b)", "a{color:red}}"):
        result = lj_archiver._css_parse(bad)
        assert isinstance(result, lj_archiver._CssDocument)


def test_parser_preserves_valid_modern_css_spans():
    css = ('@charset "utf-8";\n'
           '@supports (display: grid) { .g { display: grid; '
           'gap: calc(1rem + var(--gap, 2px)) } }\n'
           '@font-face { font-family: X; '
           'unicode-range: U+0000-00FF; src: url(#frag) }\n'
           '/* keep */ .outer { color: red; & > .inner { color: blue } }')
    doc = lj_archiver._css_parse(css)
    assert doc.malformed_at is None
    assert all(doc.source[n.start:n.end] for n in doc.children)
    assert any(n.name == "charset" for n in doc.children)
    supports = [n for n in doc.children if n.name == "supports"][0]
    assert supports.children[0].children[1].name == "gap"


def test_discover_references_kinds_values_and_spans():
    css = ('@import "css/base.css" screen; '
           '@import url(../x.css); '
           '.a{background:url("../img/a.png"); color:red} '
           '@font-face{src:url(../fonts/f.woff2) format("woff2"), '
           'url(data:font/woff2;base64,d09GMg==)} '
           '.b{src:"../fonts/g.woff2"}')
    refs = lj_archiver._css_discover_references(css)
    assert [r.kind for r in refs] == [
        "import", "import", "url", "url", "url", "src-string"]
    assert [r.value for r in refs] == [
        "css/base.css", "../x.css", "../img/a.png", "../fonts/f.woff2",
        "data:font/woff2;base64,d09GMg==", "../fonts/g.woff2"]
    assert refs[0].quote == '"' and refs[1].quote == ""
    assert refs[2].quote == '"'
    for r in refs:
        assert css[r.start:r.end].startswith(("url(", '"', "'"))
        assert css[r.value_start:r.value_end] == r.raw
    assert lj_archiver._css_discover_references(css) == refs


def test_discover_references_uses_declaring_stylesheet_base_url():
    base = "https://example.test/static/css/main.css"
    css = ('.a{background:url(../img/a.png)} '
           '.b{background:url(//cdn.test/x.png)} '
           '.c{background:url(data:image/png;base64,iVBORw0KGgo=)} '
           '.d{background:url(#frag)}')
    refs = lj_archiver._css_discover_references(css, base_url=base)
    assert all(r.base_url == base for r in refs)
    assert refs[0].resolved_url == "https://example.test/static/img/a.png"
    assert refs[1].resolved_url == "https://cdn.test/x.png"
    assert refs[2].resolved_url is None and refs[3].resolved_url is None
    assert all(r.resolved_url is None for r in
               lj_archiver._css_discover_references(css))


def test_discover_references_ignores_inert_strings_and_comments():
    css = ('/* url(https://e/x.png) */ .a{content:"url(https://e/x)"; '
           'width:calc(100% - var(--gap)); unicode-range:U+0000-00FF}')
    assert lj_archiver._css_discover_references(css) == []


def test_discover_references_decodes_string_escapes_and_drops_malformed_tail():
    css = r'.a{background:url("https\3a //evil.example/a")} .b{'
    refs = lj_archiver._css_discover_references(css)
    assert len(refs) == 1
    assert refs[0].value == "https://evil.example/a"
    assert refs[0].resolved_url is None
    assert lj_archiver._css_discover_references(
        ".a{background:url(https://evil.example/a") == []


def test_rewrite_references_preserves_untouched_source_bytes():
    css = ('/* keep */ @media screen { .a { color: red; '
           'background: url("../img/a.png"); width: calc(100% - var(--gap)) '
           '} .b { background: url(https://e/x.png) } }')
    calls = []

    def resolver(ref):
        calls.append((ref.kind, ref.value, ref.resolved_url))
        if ref.value == "../img/a.png":
            return "../assets/a.png"
        return None

    out = lj_archiver._css_rewrite_references(
        css, resolver, base_url="https://e.test/css/main.css")
    assert calls[0] == ("url", "../img/a.png",
                        "https://e.test/img/a.png")
    assert '"../assets/a.png"' in out
    assert out.replace('"../assets/a.png"', '"../img/a.png"') == css
    assert lj_archiver._css_rewrite_references(css, lambda r: None) == css


def test_rewrite_references_quotes_or_escapes_replacements():
    css = '.a{background:url(../a.png)} .b{background:url(../b.png)}'
    out = lj_archiver._css_rewrite_references(
        css, lambda r: 'data:image/png;base64,QQ==' if r.value == "../a.png"
        else 'has space)')
    assert 'url("data:image/png;base64,QQ==")' in out
    assert 'url("has space)")' in out
    # unquoted safe replacement stays unquoted
    out2 = lj_archiver._css_rewrite_references(
        css, lambda r: "../x.png")
    assert "url(../x.png)" in out2


def test_apply_replacements_rejects_overlap_and_bad_bounds():
    assert lj_archiver._css_apply_replacements(
        "abcdef", [(1, 3, "X"), (4, 5, "Y")]) == "aXdYf"
    for edits in ([(1, 4, "X"), (2, 3, "Y")], [(-1, 1, "X")],
                  [(0, 99, "X")]):
        with pytest.raises(ValueError):
            lj_archiver._css_apply_replacements("abcdef", edits)


def test_css_reference_class_vocabulary_and_data_uri_bounds():
    classify = lj_archiver._css_reference_class
    assert classify(None) == "absent"
    assert classify("   ") == "absent"
    assert classify("#frag") == "internal"
    assert classify("https://e/a.png") == "external"
    assert classify("//host/a.png") == "external"
    for value in ("file:///tmp/a.png", "ftp://e/a.png",
                  "javascript:alert(1)", "blob:e/a",
                  "data:image/svg+xml,<svg onload=alert(1)>",
                  "data:image/png;base64," + "A" * 5000):
        assert classify(value) == "unsupported", value
    assert classify("data:image/png;base64,iVBORw0KGgo=") == "data"
    assert classify("data:font/woff2;base64,d09GMg==") == "data"
    assert classify("../images/x.png",
                    member_paths={"EPUB/images/x.png"},
                    source_member="EPUB/styles/a.css") == "embedded"
    assert classify("images/x.png", available_stems={"x"}) == "embedded"
    assert classify("../images/missing.png",
                    member_paths={"EPUB/images/x.png"},
                    source_member="EPUB/styles/a.css") == "relative-unresolved"
    assert classify("../../outside.png",
                    member_paths={"EPUB/images/x.png"},
                    source_member="EPUB/styles/a.css") == "relative-unresolved"


# --- Task 3: shared CSS policy analyzer ---------------------------------


def test_policy_rejects_escapes_outside_strings_and_allows_string_escapes():
    for css in (
        r".x{background-image:\75\72\6c(https://evil.example/a.png)}",
        r'@\69 mport "https://evil.example/x.css"; .x{color:red}',
        r'.x{background:url("https\3a //evil.example/a")}',
    ):
        analysis = lj_archiver._css_policy_analyze(css)
        assert analysis.findings, css
        assert any(f.code in ("escape", "unsafe-reference")
                   for f in analysis.findings)
    safe = r'.x{content:"\2014"; color:red}'
    assert lj_archiver._css_policy_problem(safe) is None
    assert lj_archiver._css_policy_problem(
        r'.x{background-image:\75\72\6c(https://e/a)}') is not None


def test_policy_rejects_external_protocol_relative_file_ftp_and_unresolved():
    bad = ("https://e/a.png", "HTTPS://e/a.png", "//e/a.png",
           "file:///tmp/a.png", "ftp://e/a.png", "blob:e/a",
           "about:blank", "images/missing.png")
    for value in bad:
        css = f".x{{background:url({value})}}"
        finding = lj_archiver._css_policy_problem(css)
        assert finding is not None and finding.code == "unsafe-reference", value
        assert finding.ref_class in ("external", "unsupported",
                                     "relative-unresolved")
    assert lj_archiver._css_policy_problem(
        ".x{background:url(https://e/a)}") is not None
    assert lj_archiver._css_policy_problem(
        ".x{background:url(#frag)}") is None
    assert lj_archiver._css_policy_problem(
        ".x{background:url(data:image/png;base64,iVBORw0KGgo=)}") is None


def test_policy_rejects_banned_functions_and_script_constructs():
    for css in (
        '.x{background-image:image-set("https://e/a.png" 1x)}',
        '.x{background-image:-webkit-image-set("https://e/a.png" 1x)}',
        '.x{background-image:image("https://e/a.png")}',
        '.x{background-image:cross-fade(url(#a), url(#b), 50%)}',
        '.x{background-image:src("https://e/a.png")}',
        ".x{width:expression(alert(1))}",
        ".x{behavior:url(x.htc)}",
        ".x{-moz-binding:url(x.xml)}",
        ".x{background:javascript:alert(1)}",
    ):
        assert lj_archiver._css_policy_problem(css) is not None, css
    assert lj_archiver._css_policy_problem(
        ".x{content:'image-set(not a function)'; width:calc(1px + 2px)}"
    ) is None


def test_policy_accepts_local_member_fragments_and_bounded_data_by_context():
    css = (".a{background:url(../images/x.png)} "
           ".b{background:url(#frag)} "
           ".c{background:url(data:image/png;base64,iVBORw0KGgo=)}")
    assert lj_archiver._css_policy_problem(css) is not None
    assert lj_archiver._css_policy_problem(
        css, member_paths={"EPUB/images/x.png"},
        source_member="EPUB/styles/a.css", allow_local_members=True) is None
    assert lj_archiver._css_policy_problem(
        ".a{background:url(../images/missing.png)}",
        member_paths={"EPUB/images/x.png"},
        source_member="EPUB/styles/a.css", allow_local_members=True) is not None
    assert lj_archiver._css_policy_problem(
        '@import url("child.css");',
        member_paths={"EPUB/styles/child.css"},
        source_member="EPUB/styles/a.css", allow_local_members=True,
        allow_import=False) is not None
    assert lj_archiver._css_policy_problem(
        '@import url("child.css");',
        member_paths={"EPUB/styles/child.css"},
        source_member="EPUB/styles/a.css", allow_local_members=True,
        allow_import=True) is None


def test_policy_var_smuggling_taints_custom_property_chains():
    bad = (":root{--bg:url(https://evil.example/a.png)} "
           ".a{background:var(--bg)}")
    analysis = lj_archiver._css_policy_analyze(bad)
    assert "--bg" in analysis.tainted_vars
    assert any(f.code in ("unsafe-reference", "var-smuggle")
               for f in analysis.findings)
    chain = (":root{--a:var(--bad);--bad:url(https://evil.example/a)} "
             ".x{background:var(--a); color:red}")
    a2 = lj_archiver._css_policy_analyze(chain)
    assert {"--bad", "--a"} <= set(a2.tainted_vars)
    for css in (
        ".x{background:var(--x, url(https://evil.example/a))}",
        ".x{background:url(var(--x))}",
        ".x{background:var(not-a-custom-prop)}",
    ):
        assert lj_archiver._css_policy_problem(css) is not None, css
    safe = (":root{--gap:4px;--color:red} "
            ".x{width:calc(100% - var(--gap)); color:var(--color, red)}")
    assert lj_archiver._css_policy_problem(safe) is None
    assert lj_archiver._css_policy_problem(
        ".x{color:var(--unknown-from-elsewhere)}") is None


def test_policy_scrubs_or_rejects_unsafe_comments_only():
    assert lj_archiver._css_policy_problem(
        "/* ordinary note */ .x{color:red}") is None
    bad = lj_archiver._css_policy_problem(
        "/* url(https://evil.example/x) */ .x{color:red}")
    assert bad is not None and bad.code == "unsafe-comment"
    assert lj_archiver._css_policy_problem(
        "/* see https://evil.example/x */") is not None
    assert lj_archiver._css_policy_problem(
        "/* see //cdn.evil.example/x */") is not None


def test_policy_preserves_safe_modern_css_and_at_rules():
    css = ('@charset "utf-8"; @media screen { .a { color: red } } '
           '@supports (display: grid) { .g { display: grid } } '
           '@font-face { font-family: X; unicode-range: U+0000-00FF; '
           'src: url(data:font/woff2;base64,d09GMg==) } '
           '@keyframes fade { from { opacity: 0 } 50% { opacity: .5 } } '
           '.outer { width: calc(100% - var(--gap)); '
           '& > .inner { content: "a;b\\2014" } }')
    assert lj_archiver._css_policy_problem(css) is None


# --- Task 4: sanitizer and style-attribute integration -------------------


def test_safe_epub_css_preserves_valid_css_verbatim():
    css = (
        '@charset "utf-8";\n'
        '/* keep this comment */\n'
        '@media screen { .a { color: red; margin: 0 auto } }\n'
        '@supports (display: grid) { .g { display: grid; '
        'gap: calc(1rem + var(--gap, 2px)) } }\n'
        '@font-face { font-family: X; unicode-range: U+0000-00FF; '
        'src: url(data:font/woff2;base64,d09GMg==) }\n'
        '@keyframes fade { from { opacity: 0 } 50% { opacity: .5 } }\n'
        '.outer { color: var(--color, red); content: "a;b\\2014"; '
        '& > .inner { background: url(#frag) } }\n')
    assert lj_archiver._safe_epub_css(css) == css


def test_safe_epub_css_drops_only_unsafe_declarations_and_imports():
    css = (".a{color:red;background:url(https://evil.example/a);"
           "font-size:12pt} "
           "@media print{@import url(https://evil.example/x.css);"
           ".b{background:url(https://evil.example/b);color:blue}} "
           ".c{background:url(https://evil.example/c)}")
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out and "font-size:12pt" in out
    assert "color:blue" in out
    assert "evil.example" not in out and "@import" not in out
    assert ".c" not in out and "background" not in out


def test_safe_epub_css_rejects_escapes_banned_functions_and_var_smuggling():
    css = (
        r'.a{background-image:\75\72\6c(https://evil.example/a); color:red} '
        '.b{background-image:image-set("https://evil.example/b" 1x); '
        'color:blue} '
        ':root{--u:url(https://evil.example/u);--v:var(--u)} '
        '.c{background:var(--v); color:green} '
        '.d{background:var(--ok, url(https://evil.example/d)); color:black} '
        '.e{width:calc(100% - var(--gap)); color:white}')
    out = lj_archiver._safe_epub_css(css)
    assert "evil.example" not in out
    assert "image-set" not in out and "var(--v)" not in out
    assert "color:red" in out and "color:blue" in out
    assert "color:green" in out and "color:black" in out
    assert "color:white" in out and "calc(100% - var(--gap))" in out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None


def test_safe_epub_css_malformed_input_truncates_and_is_idempotent():
    for css in (
        ".a{color:red}.b{background:url(https://evil.example/x",
        '.a{color:red}.b{content:"unterminated https://evil.example/x}',
        ".a{color:red}.b{background:url(https://evil.example/x)}/* open",
        ".a{color:red} @media screen { .b { color: blue }",
    ):
        out = lj_archiver._safe_epub_css(css)
        assert "evil.example" not in out
        assert lj_archiver._safe_epub_css(out) == out
        assert lj_archiver._epub_css_reference_problem("x.css", out) is None
    assert lj_archiver._safe_epub_css(".chapter{background:url(unterminated") == ""


def test_safe_epub_css_comment_only_or_all_unsafe_returns_empty():
    assert lj_archiver._safe_epub_css("/* nothing else */") == ""
    assert lj_archiver._safe_epub_css(
        '@import url("https://c/x.css");\n/* nothing else */') == ""
    assert lj_archiver._safe_epub_css(
        "/* url(https://evil.example/x) */ .a{color:red}") == (
            " " * len("/* url(https://evil.example/x) */") + " .a{color:red}")


def test_style_attribute_preserves_safe_declarations_and_drops_unsafe():
    sanitize = lj_archiver._epub_sanitize_style_attribute
    assert sanitize(
        r"background-image:\75\72\6c(https://evil.example/a.png); "
        "color: red") == "color: red"
    assert sanitize(
        'background-image: image-set("https://evil.example/a.png" 1x); '
        "color: red") == "color: red"
    assert sanitize("width: expression(alert(1)); color: red") == (
        "color: red")
    assert sanitize(
        "color: red; --u: url(https://evil.example/u); "
        "background: var(--u); margin: 0") == "color: red; margin: 0"
    assert sanitize(
        "background: url(images/x.png); color: red",
        available_stems={"abc"}) == "color: red"
    assert sanitize(
        "background: url(images/abc.png); color: red",
        available_stems={"abc"}) == (
            "background: url(images/abc.png); color: red")
    assert sanitize("color:red; background:url(https://evil.example/a") == (
        "color:red")
    assert lj_archiver._epub_css_declaration_is_safe("color: red") is True
    assert lj_archiver._epub_css_declaration_is_safe(
        "color: red; background: url(https://evil.example/a)") is False


# --- Task 5: validator and builder wiring -------------------------------


def _tiny_book(path, body_xhtml, extra_members=()):
    """A structurally valid minimal EPUB ZIP for validator tests."""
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
        zf.writestr("EPUB/chap.xhtml", body_xhtml)


def _wrap(body):
    return f'<html><body>{body}</body></html>'


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return [(name, zf.read(name)) for name in zf.namelist()]


def _seed_year(tmp_path, year, posts):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    try:
        return [store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images) for url, title, date, html, images in posts]
    finally:
        store.close()


def test_epub_css_reference_problem_formats_shared_findings():
    assert lj_archiver._epub_css_reference_problem(
        "x.css", ".a{color:red}") is None
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", '.a{background:url(https://evil.example/a)}')
    assert problem is not None and "x.css" in problem
    assert "unsafe css url()" in problem and "external" in problem
    assert "evil.example" in problem
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", r".a{background-image:\75\72\6c(https://e/a)}")
    assert "unsafe css construct" in problem
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", '.a{background:url(https://e/a)}', where="style attribute")
    assert "style attribute" in problem


def test_validator_accepts_local_css_imports_members_and_safe_css():
    members = {"EPUB/styles/a.css", "EPUB/styles/child.css",
               "EPUB/images/x.png", "EPUB/fonts/b.woff2"}
    css = (
        b'.a{background-image:url(../images/x.png)}\n'
        b'@import url("child.css");\n'
        b'@import url("./child.css") screen;\n'
        b'@font-face{font-family:X;src:url(../fonts/b.woff2) format("woff2")}\n'
        b'.b{background:url(data:image/png;base64,iVBORw0KGgo=)}\n'
        b'@media screen{.c{color:red;width:calc(100% - var(--gap))}}\n')
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", css.decode(), members,
        "EPUB/styles/a.css") is None


def test_validator_rejects_malformed_css_conservatively(tmp_path):
    for css in ("/* open", '.a{content:"unterminated}',
                ".a{background:url(https://e/a", ".a{color:red",
                r".a{background:\75\72\6c(https://e/a)}"):
        assert lj_archiver._epub_css_reference_problem(
            "x.css", css) is not None, css
    body = _wrap(
        '<div style="color:red; '
        '/* url(https://evil.example/x) */">x</div>')
    book = tmp_path / "malformed.epub"
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "css" in reason.lower()


def test_validator_rejects_unsafe_css_in_all_carriers(tmp_path):
    cases = (
        ("style-attribute",
         _wrap('<div style="background-image:'
               r'\75\72\6c(https://evil.example/a.png); '
               'color:red">x</div>'),
         (), None),
        ("style-element",
         _wrap('<style>.a{background-image:image-set('
               '"https://evil.example/a.png" 1x); color:red}</style>'),
         (), None),
        ("style-comment",
         _wrap('<style>/* url(https://evil.example/x) */ '
               '.a{color:red}</style>'),
         (), None),
        ("packaged-css",
         _wrap("<p>ok</p>"),
         (("EPUB/styles/a.css",
           b":root{--u:url(https://evil.example/u)} "
           b".a{background:var(--u)}"),),
         "styles/a.css"),
    )
    for label, body, extra, expected in cases:
        book = tmp_path / f"{label}.epub"
        _tiny_book(book, body, extra)
        ok, reason = lj_archiver._validate_epub_book(book)
        assert not ok, label
        assert "css" in reason.lower(), (label, reason)
        if expected is not None:
            assert expected in reason, (label, reason)


def test_validator_style_text_includes_comments_and_multiple_nodes(tmp_path):
    safe = tmp_path / "safe-comment.epub"
    _tiny_book(safe, _wrap(
        "<style>/* note */ .a{color:red}</style>"))
    ok, reason = lj_archiver._validate_epub_book(safe)
    assert ok, reason
    bad = tmp_path / "unsafe-comment.epub"
    _tiny_book(bad, _wrap(
        "<style>/* url(https://evil.example/x) */ .a{color:red}</style>"))
    ok, reason = lj_archiver._validate_epub_book(bad)
    assert not ok
    assert "css" in reason.lower()


def test_build_year_epub_uses_shared_policy_and_preserves_safe_css(tmp_path):
    style = (
        "/* keep */\n"
        "@font-face { font-family: X; unicode-range: U+0000-00FF }\n"
        "@media screen { .a { color: red } }\n"
        "@supports (display: grid) { .g { display: grid } }\n"
        "@keyframes fade { from { opacity: 0 } 50% { opacity: .5 } }\n"
        ".outer { width: calc(100% - var(--gap)); "
        "color: var(--color, red) }\n"
        r".escaped { background-image: \75\72\6c(https://evil.example/e) }"
        "\n"
        '.banned { background-image: image-set('
        '"https://evil.example/i" 1x) }\n'
        ":root { --u: url(https://evil.example/u) }\n"
        ".smuggle { background: var(--u) }")
    html = "<p>css</p><style>" + style + "</style>"
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        before = store.get_post(ids[0])["html"]
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS", report["error"]
    packaged = "\n".join(
        data.decode("utf-8", "ignore")
        for name, data in _members(report["path"])
        if name.endswith(".css"))
    assert packaged
    for safe in ("/* keep */", "@font-face", "unicode-range", "@media",
                 "@supports", "@keyframes", "calc(100% - var(--gap))"):
        assert safe in packaged, safe
    assert "evil.example" not in packaged
    assert "image-set" not in packaged and "var(--u)" not in packaged
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        after = store.get_post(ids[0])["html"]
    assert after == before == html


def test_all_css_entry_points_share_parser_and_policy(monkeypatch):
    calls = {"parse": 0, "policy": 0}
    real_parse = lj_archiver._css_parse
    real_policy = lj_archiver._css_policy_analyze

    def counting_parse(*args, **kwargs):
        calls["parse"] += 1
        return real_parse(*args, **kwargs)

    def counting_policy(*args, **kwargs):
        calls["policy"] += 1
        return real_policy(*args, **kwargs)

    monkeypatch.setattr(lj_archiver, "_css_parse", counting_parse)
    monkeypatch.setattr(
        lj_archiver, "_css_policy_analyze", counting_policy)

    before = dict(calls)
    assert lj_archiver._safe_epub_css(".a{color:red}") == ".a{color:red}"
    assert calls["policy"] > before["policy"]
    assert calls["parse"] > before["parse"]

    before = dict(calls)
    assert lj_archiver._epub_sanitize_style_attribute(
        "color: red") == "color: red"
    assert calls["policy"] > before["policy"]

    before = dict(calls)
    assert lj_archiver._epub_css_reference_problem(
        "x.css", ".a{color:red}") is None
    assert calls["policy"] > before["policy"]

    before = dict(calls)
    refs = lj_archiver._css_discover_references(
        ".a{background:url(#frag)}")
    assert [r.value for r in refs] == ["#frag"]
    assert calls["parse"] > before["parse"]

    for legacy in (
        "_EPUB_CSS_URL_RE", "_EPUB_CSS_IMPORT_RE", "_EPUB_CSS_FONT_SRC_RE",
        "_EPUB_CSS_DANGEROUS_TOKENS", "_epub_css_blank_comments",
        "_epub_css_cut", "_epub_css_chunk_is_safe", "_epub_css_rewrite",
    ):
        assert not hasattr(lj_archiver, legacy), legacy

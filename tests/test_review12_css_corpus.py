"""Focused CSS corpus tests for issue #27 (plan Task 6).

Every case is a literal stylesheet string or a minimal in-memory EPUB
ZIP: the suite is offline and never reads ``archive*/`` or ``.env``.
Only the stdlib (``zipfile``) and ``lj_archiver`` are imported.
"""

import zipfile

import lj_archiver


def test_css_corpus_escaped_identifiers_and_string_escapes():
    escaped_url = (
        r".x{background-image:\75\72\6c(https://evil.example/a.png)}")
    out = lj_archiver._safe_epub_css(escaped_url + ".y{color:red}")
    assert "evil.example" not in out
    assert out == ".y{color:red}"
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", escaped_url)
    assert problem is not None
    assert "unsafe css construct" in problem

    escaped_import = (
        r'@\69 mport "https://evil.example/x.css"; .x{color:red}')
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", escaped_import)
    assert problem is not None
    assert "unsafe css construct" in problem
    out = lj_archiver._safe_epub_css(escaped_import)
    assert "evil.example" not in out
    assert ".x{color:red}" in out

    safe = r'.x{content:"\2014"; color:red}'
    assert lj_archiver._css_policy_problem(safe) is None
    assert lj_archiver._safe_epub_css(safe) == safe

    hidden = r'.x{background:url("https\3a //evil.example/a")}'
    finding = lj_archiver._css_policy_problem(hidden)
    assert finding is not None
    assert finding.code == "unsafe-reference"
    assert finding.ref_class == "external"
    refs = lj_archiver._css_discover_references(hidden)
    assert [ref.value for ref in refs] == ["https://evil.example/a"]
    problem = lj_archiver._epub_css_reference_problem("x.css", hidden)
    assert problem is not None and "external" in problem


def test_css_corpus_comments_preserved_and_unsafe_comments_scrubbed():
    css = ("/* ordinary note */ .a{color:red}\n"
           "/* second: no marker */ .b{margin:0}")
    assert lj_archiver._safe_epub_css(css) == css

    unsafe = "/* url(https://evil.example/x) */"
    scrubbed = lj_archiver._safe_epub_css(unsafe + " .a{color:red}")
    assert scrubbed == " " * len(unsafe) + " .a{color:red}"
    problem = lj_archiver._epub_css_reference_problem("x.css", unsafe)
    assert problem is not None
    assert "unsafe css construct" in problem
    assert "comment" in problem

    assert lj_archiver._safe_epub_css("/* nothing else */") == ""

    mixed = ("/* keep */ .a{color:red} "
             "/* url(https://evil.example/x) */ "
             "/* see //cdn.evil.example/x */ .b{margin:0}")
    sanitized = lj_archiver._safe_epub_css(mixed)
    assert "/* keep */" in sanitized
    assert "https://" not in sanitized
    assert "//cdn" not in sanitized
    assert "evil.example" not in sanitized


def test_css_corpus_nested_functions_calc_var_and_quoted_strings():
    css = (':root{--gap:4px;--c:rgb(1, 2, 3)} '
           '.a{width:calc(100% - var(--gap)); '
           'color:var(--c, rgb(1, 2, 3)); '
           'content:"a;b{c}d\\"e"}')
    assert lj_archiver._css_policy_problem(css) is None
    assert lj_archiver._css_discover_references(css) == []
    assert lj_archiver._safe_epub_css(css) == css
    members = {"EPUB/styles/a.css"}
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", css, members, "EPUB/styles/a.css") is None


def test_css_corpus_import_forms_and_media_queries():
    css = ('@import "https://evil.example/a.css"; '
           '@import url(//cdn.evil.example/b.css); '
           '@import url(data:text/css;base64,YXtiY30=); '
           '@media screen{@import url(https://evil.example/c.css); '
           '.a{color:red}} '
           '.b{color:blue}')
    out = lj_archiver._safe_epub_css(css)
    assert "@import" not in out
    assert "evil.example" not in out
    assert "cdn" not in out
    assert "data:text/css" not in out
    assert ".a{color:red}" in out
    assert ".b{color:blue}" in out

    members = {"EPUB/styles/a.css", "EPUB/styles/child.css"}
    cases = (
        ('@import "https://evil.example/a.css";', "external"),
        ('@import url(//cdn.evil.example/b.css);', "external"),
        ('@import url(data:text/css;base64,YXtiY30=);', "unsupported"),
        ('@import "missing.css";', "relative-unresolved"),
    )
    for bad, ref_class in cases:
        problem = lj_archiver._epub_css_reference_problem(
            "EPUB/styles/a.css", bad, members, "EPUB/styles/a.css")
        assert problem is not None, bad
        assert ref_class in problem, (bad, problem)
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", '@import "child.css";', members,
        "EPUB/styles/a.css") is None
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", '@import "child.css";',
        {"EPUB/styles/a.css"}, "EPUB/styles/a.css") is not None

    base = "https://example.test/static/css/main.css"
    disc = ('@import "child.css"; '
            '@import url(//cdn.test/x.css); '
            '@import url(data:text/css;base64,YQ==);')
    refs = lj_archiver._css_discover_references(disc, base_url=base)
    assert [ref.kind for ref in refs] == ["import", "import", "import"]
    assert [ref.value for ref in refs] == [
        "child.css", "//cdn.test/x.css", "data:text/css;base64,YQ=="]
    assert refs[0].resolved_url == (
        "https://example.test/static/css/child.css")
    assert refs[1].resolved_url == "https://cdn.test/x.css"
    assert refs[2].resolved_url is None


def test_css_corpus_image_set_and_other_bypass_functions():
    cases = (
        ('image-set("https://evil.example/a.png" 1x)', "image-set"),
        ('-webkit-image-set("https://evil.example/b.png" 1x)',
         "-webkit-image-set"),
        ('image("https://evil.example/c.png")', "image"),
        ('cross-fade(url(#a), url(#b), 50%)', "cross-fade"),
        ('src("https://evil.example/e.woff2")', "src"),
    )
    for value, label in cases:
        css = f".x{{background-image:{value}; color:red}}"
        finding = lj_archiver._css_policy_problem(css)
        assert finding is not None, label
        assert finding.code == "banned-function", label
        assert lj_archiver._epub_css_reference_problem(
            "x.css", css) is not None, label
        out = lj_archiver._safe_epub_css(css)
        assert "evil.example" not in out, label
        assert "color:red" in out, label
        assert label not in out, label

    safe = ".x{content:'image-set(not a function)'; color:red}"
    assert lj_archiver._css_policy_problem(safe) is None
    assert lj_archiver._safe_epub_css(safe) == safe


def test_css_corpus_var_smuggling_and_safe_custom_properties():
    direct = (":root{--bg:url(https://evil.example/a.png)} "
              ".a{background:var(--bg); color:red}")
    out = lj_archiver._safe_epub_css(direct)
    assert "evil.example" not in out
    assert "var(--bg)" not in out
    assert "color:red" in out

    chained = (":root{--a:var(--bad);--bad:url(https://evil.example/a)} "
               ".x{background:var(--a); color:blue}")
    out = lj_archiver._safe_epub_css(chained)
    assert "evil.example" not in out
    assert "var(--a)" not in out
    assert "color:blue" in out

    fallback = (".x{background:var(--x, url(https://evil.example/a)); "
                "color:green}")
    out = lj_archiver._safe_epub_css(fallback)
    assert "evil.example" not in out
    assert "color:green" in out

    for bad in (".x{background:url(var(--x)); color:red}",
                ".x{background:var(not-a-custom-prop); color:red}",
                ".x{color:var(--); color:red}"):
        assert lj_archiver._css_policy_problem(bad) is not None, bad
        out = lj_archiver._safe_epub_css(bad)
        assert "var(" not in out, bad
        assert "color:red" in out, bad

    safe = (":root{--gap:4px;--color:red} "
            ".x{width:calc(100% - var(--gap)); color:var(--color, red)}")
    assert lj_archiver._css_policy_problem(safe) is None
    assert lj_archiver._safe_epub_css(safe) == safe

    undefined = ".x{color:var(--other-from-elsewhere); margin:0}"
    assert lj_archiver._css_policy_problem(undefined) is None
    assert lj_archiver._safe_epub_css(undefined) == undefined


def _tiny_book(path, body_xhtml):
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
        zf.writestr("EPUB/chap.xhtml", body_xhtml)


def test_css_corpus_malformed_strings_comments_urls_and_blocks(tmp_path):
    lexical = (
        '.a{content:"unterminated}',
        "/* open",
        ".a{background:url(https://evil.example/x",
        "a\\",
        "url(a b)",
    )
    for css in lexical:
        stream = lj_archiver._css_tokenize(css)
        assert stream.malformed_at is not None, css
        assert stream.malformed_reason, css

    structural = (".a{color:red", "a{color:red}}", "@media screen{")
    for css in lexical + structural:
        doc = lj_archiver._css_parse(css)
        assert isinstance(doc, lj_archiver._CssDocument), css
        assert doc.malformed_at is not None, css
        out = lj_archiver._safe_epub_css(css)
        assert lj_archiver._safe_epub_css(out) == out, css
        assert "evil.example" not in out, css
        assert lj_archiver._epub_css_reference_problem(
            "x.css", css) is not None, css

    tail = (".a{background:url(#frag)} "
            ".b{background:url(https://evil.example/x")
    refs = lj_archiver._css_discover_references(tail)
    assert [ref.value for ref in refs] == ["#frag"]
    assert lj_archiver._css_discover_references(
        ".a{background:url(https://evil.example/a") == []

    body = "<html><body><style>.a{color:red</style></body></html>"
    book = tmp_path / "malformed-css.epub"
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "css" in reason.lower()


def test_css_corpus_bounded_data_uri_limits_and_mime():
    png = "data:image/png;base64,iVBORw0KGgo="
    font = "data:font/woff2;base64,d09GMg=="
    css = (f".a{{background:url({png})}} "
           f"@font-face{{font-family:X;src:url({font})}}")
    assert lj_archiver._css_reference_class(png) == "data"
    assert lj_archiver._css_reference_class(font) == "data"
    assert lj_archiver._css_policy_problem(css) is None
    assert lj_archiver._safe_epub_css(css) == css
    assert lj_archiver._epub_css_reference_problem("x.css", css) is None

    prefix = "data:image/x;base64,"
    exact = prefix + "A" * (4096 - len(prefix))
    over = prefix + "A" * (4097 - len(prefix))
    assert len(exact) == 4096 and len(over) == 4097
    assert lj_archiver._css_reference_class(exact) == "data"
    assert lj_archiver._css_reference_class(over) == "unsupported"

    exact_css = f".a{{background:url({exact})}}"
    over_css = f".a{{background:url({over})}}"
    assert lj_archiver._safe_epub_css(exact_css) == exact_css
    assert lj_archiver._epub_css_reference_problem(
        "x.css", exact_css) is None
    assert lj_archiver._safe_epub_css(over_css) == ""
    assert lj_archiver._epub_css_reference_problem(
        "x.css", over_css) is not None

    for value in ("data:image/svg+xml,PHN2Zz4=",
                  "data:text/css;base64,Ym9keXt9",
                  "data:image/png;base64,@@@"):
        unsafe_css = f".a{{background:url({value}); color:red}}"
        assert lj_archiver._css_reference_class(value) == "unsupported"
        assert lj_archiver._css_policy_problem(unsafe_css) is not None
        out = lj_archiver._safe_epub_css(unsafe_css)
        assert "data:" not in out, value
        assert "color:red" in out, value
        assert lj_archiver._epub_css_reference_problem(
            "x.css", unsafe_css) is not None, value

    refs = lj_archiver._css_discover_references(
        css, base_url="https://example.test/a.css")
    assert [ref.value for ref in refs] == [png, font]
    assert all(ref.resolved_url is None for ref in refs)


def test_css_corpus_discovery_base_urls_and_rewrite_roundtrip():
    base = "https://example.test/static/css/main.css"
    css = ('@import "child.css"; '
           '.a{background:url(../img/a.png)} '
           '.b{background:url(//cdn.test/x.png)} '
           '.c{background:url(data:image/png;base64,iVBORw0KGgo=)} '
           '.d{background:url(#frag)}')
    refs = lj_archiver._css_discover_references(css, base_url=base)
    assert [ref.kind for ref in refs] == [
        "import", "url", "url", "url", "url"]
    assert [ref.value for ref in refs] == [
        "child.css", "../img/a.png", "//cdn.test/x.png",
        "data:image/png;base64,iVBORw0KGgo=", "#frag"]
    assert [ref.resolved_url for ref in refs] == [
        "https://example.test/static/css/child.css",
        "https://example.test/static/img/a.png",
        "https://cdn.test/x.png", None, None]
    assert all(ref.base_url == base for ref in refs)
    for ref in refs:
        assert css[ref.value_start:ref.value_end] == ref.raw
        assert 0 <= ref.start <= ref.value_start
        assert ref.value_end <= ref.end <= len(css)
    assert lj_archiver._css_discover_references(
        css, base_url=base) == refs

    calls = []
    mapping = {
        "child.css": "css/child.css",
        "../img/a.png": "../assets/a.png",
        "//cdn.test/x.png": "../img/cdn.png",
        "data:image/png;base64,iVBORw0KGgo=": None,
        "#frag": None,
    }

    def resolver(ref):
        calls.append(ref.value)
        return mapping[ref.value]

    rewritten = lj_archiver._css_rewrite_references(
        css, resolver, base_url=base)
    assert calls == [ref.value for ref in refs]
    expected = (
        css.replace('"child.css"', '"css/child.css"')
        .replace("url(../img/a.png)", "url(../assets/a.png)")
        .replace("url(//cdn.test/x.png)", "url(../img/cdn.png)"))
    assert rewritten == expected
    assert lj_archiver._css_rewrite_references(
        css, resolver, base_url=base) == rewritten
    assert lj_archiver._css_rewrite_references(
        css, lambda ref: None, base_url=base) == css


def test_css_corpus_preserves_valid_modern_css():
    css = (
        '@charset "utf-8";\n'
        '/* preserved comment */\n'
        '@layer base, theme;\n'
        '@layer base {\n'
        '  @media screen { .a { color: red; margin: 0 auto } }\n'
        '  @supports (display: grid) {\n'
        '    .g { display: grid; gap: calc(1rem + var(--gap, 2px)) }\n'
        '  }\n'
        '}\n'
        '@font-face {\n'
        '  font-family: X; unicode-range: U+0000-00FF;\n'
        '  src: url(data:font/woff2;base64,d09GMg==)\n'
        '}\n'
        '@keyframes fade {\n'
        '  from { opacity: 0 }\n'
        '  50% { opacity: .5 }\n'
        '}\n'
        '@page { margin: 1cm }\n'
        '.outer {\n'
        '  --color: red;\n'
        '  color: var(--color, red);\n'
        '  content: "a;b\\2014";\n'
        '  & > .inner { color: blue }\n'
        '}\n')
    assert lj_archiver._css_policy_problem(css) is None
    assert lj_archiver._safe_epub_css(css) == css
    members = {"EPUB/styles/a.css"}
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", css, members, "EPUB/styles/a.css") is None
    refs = lj_archiver._css_discover_references(css)
    assert len(refs) == 1
    assert refs[0].kind == "url"
    assert refs[0].value == "data:font/woff2;base64,d09GMg=="
    assert refs[0].resolved_url is None

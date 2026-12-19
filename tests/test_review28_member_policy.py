"""Issue #28: every XHTML/SVG member is scanned."""

import zipfile

import pytest

import lj_archiver


def _wrap(body):
    return f"<html><body>{body}</body></html>"


def _tiny_book(path, body, extra_members=(), chapter="EPUB/chap.xhtml"):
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
        zf.writestr("EPUB/nav.xhtml",
                    '<?xml version="1.0"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml"/>')
        for name, data in extra_members:
            zf.writestr(name, data)
        zf.writestr(chapter, body)


@pytest.mark.parametrize("markup", [
    "<script>alert(1)</script>",
    "<SCRIPT>alert(1)</SCRIPT>",
    "<svg><script>alert(1)</script></svg>",
    "<svg:script>alert(1)</svg:script>",
    '<iframe src="chapter.xhtml"></iframe>',
    '<object data="images/x.png"></object>',
    '<embed src="images/x.png">',
    '<form action="https://e/go"></form>',
    '<portal src="chapter.xhtml"></portal>',
    '<bgsound src="chapter.xhtml">',
    '<param name="movie" value="chapter.xhtml">',
])
def test_active_elements_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "active element" in reason


@pytest.mark.parametrize("markup", [
    '<meta http-equiv="refresh" content="0;url=chapter.xhtml">',
    '<link rel="preload" href="chapter.xhtml">',
    '<link rel="prefetch" href="chapter.xhtml">',
])
def test_active_meta_and_link_rels_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "active" in reason.lower()


@pytest.mark.parametrize("markup", [
    '<body background="https://e/b.png">',
    '<table background="//e/b.png"><tr><td>x</td></tr></table>',
    '<blockquote cite="https://e/source">q</blockquote>',
    '<img longdesc="https://e/desc">',
    '<div href="images/missing.png">x</div>',
    '<div profile="https://e/profile">x</div>',
    '<button formaction="https://e/go">go</button>',
    '<map><area href="javascript:alert(1)" alt="a"></map>',
    '<img srcset="images/x.png 1x, https://e/x.png 2x">',
    '<img lowsrc="https://e/x.png">',
    '<img dynsrc="https://e/x.png">',
    '<svg><image xlink:href="https://e/x.svg#i"></image></svg>',
])
def test_url_bearing_attributes_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    low = reason.lower()
    assert "unsafe" in low or "active" in low or "unsupported" in low


@pytest.mark.parametrize("markup", [
    '<a href=" jav&#x09;ascript:alert(1)">x</a>',
    '<img src="java&#9;script:alert(1)">',
    '<img src="HTTPS://e/x.png">',
    '<img src="//e/x.png">',
    '<img src="file:///etc/passwd">',
    '<img src="data:text/html,&lt;script&gt;alert(1)&lt;/script&gt;">',
    '<a href="ftp://e/x">x</a>',
])
def test_obfuscated_references_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    low = reason.lower()
    assert "scheme" in low or "reference" in low or "unsafe" in low


@pytest.mark.parametrize("markup", [
    '<p onclick="alert(1)">x</p>',
    '<svg onload="alert(1)"></svg>',
    '<img onerror="alert(1)">',
    '<body ONMOUSEOVER="alert(1)"></body>',
])
def test_event_handler_attributes_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "event handler" in reason.lower()


def test_stylesheet_link_scans_namespaced_href(tmp_path):
    book = tmp_path / "book.epub"
    members = (("EPUB/styles/a.css", b".a{color:red}"),)
    _tiny_book(
        book,
        _wrap('<link rel="stylesheet" href="styles/a.css" '
              'xlink:href="https://evil.example/x.css">'),
        members)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "unsafe" in reason.lower()


@pytest.mark.parametrize("markup", [
    '<!DOCTYPE svg SYSTEM "https://evil.example/x.dtd"><svg/>',
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0//EN" '
    '"https://evil.example/x.dtd"><html/>',
    '<!DOCTYPE html [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
    '<html><body>&xxe;</body></html>',
    '<?xml-model href="https://evil.example/x.rng"?><html/>',
])
def test_external_doctypes_and_xml_model_are_rejected(
        tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, markup)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "DOCTYPE" in reason or "processing instruction" in reason


def test_usemap_rejects_control_and_whitespace(tmp_path):
    for value in ("#x\x00", "#a b"):
        book = tmp_path / f"bad{len(value)}.epub"
        _tiny_book(book, _wrap(f'<map usemap="{value}"></map>'))
        ok, reason = lj_archiver._validate_epub_book(book)
        assert not ok
        assert "usemap" in reason


def test_external_xml_stylesheet_pi_is_rejected(tmp_path):
    book = tmp_path / "book.epub"
    body = (
        '<?xml-stylesheet type="text/css" '
        'href="https://evil.example/x.css"?>'
        '<html><body><p>x</p></body></html>')
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "xml-stylesheet" in reason


def test_local_xml_model_and_stylesheet_pis_are_accepted(tmp_path):
    book = tmp_path / "book.epub"
    members = (
        ("EPUB/schema.rng", b"<grammar/>"),
        ("EPUB/styles/a.css", b".a{color:red}"),
    )
    body = (
        '<?xml-model href="schema.rng"?>'
        '<?xml-stylesheet type="text/css" href="styles/a.css"?>'
        '<html><body><p>x</p></body></html>')
    _tiny_book(book, body, members)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


def test_standard_w3c_public_doctype_is_accepted(tmp_path):
    book = tmp_path / "book.epub"
    body = (
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
        '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">'
        '<html><body><p>x</p></body></html>')
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


def test_safe_references_and_namespaced_svg_are_accepted(tmp_path):
    book = tmp_path / "book.epub"
    members = (("EPUB/images/x.png", b"PNG"),)
    body = _wrap(
        '<img src=" images/x.png " srcset="images/x.png 1x">'
        '<a href="#frag">f</a><a href="https://e/">e</a>'
        '<a href="mailto:a@b">m</a>'
        '<svg xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<use href="#icon"></use>'
        '<image href="images/x.png"></image></svg>'
        '<map name="m"><area href="#frag" alt="a"></map>')
    _tiny_book(book, body, members)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


def test_standalone_svg_member_is_scanned(tmp_path):
    bad = tmp_path / "bad.epub"
    _tiny_book(
        bad, _wrap("<p>ok</p>"),
        (("EPUB/art.svg",
          '<svg xmlns="http://www.w3.org/2000/svg">'
          '<script>alert(1)</script></svg>'),))
    ok, reason = lj_archiver._validate_epub_book(bad)
    assert not ok and "active element" in reason

    good = tmp_path / "good.epub"
    _tiny_book(
        good, _wrap("<p>ok</p>"),
        (("EPUB/art.svg",
          '<svg xmlns="http://www.w3.org/2000/svg">'
          '<rect fill="url(#g)" stroke="red"/></svg>'),))
    ok, reason = lj_archiver._validate_epub_book(good)
    assert ok, reason


def test_benign_smil_animation_is_accepted(tmp_path):
    book = tmp_path / "book.epub"
    body = _wrap(
        '<svg><rect x="0" fill="red">'
        '<animate attributeName="x" values="0;10" dur="1s"/>'
        '<animate attributeName="fill" values="red;blue"/>'
        '<animateTransform attributeName="transform" '
        'type="rotate" from="0" to="90"/>'
        '</rect></svg>')
    _tiny_book(book, body)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


@pytest.mark.parametrize("markup", [
    '<svg><set attributeName="href" '
    'to="https://evil.example/x"></set></svg>',
    '<svg><animate attributeName="href" '
    'values="#a;https://evil.example/x"/></svg>',
    '<svg><animate attributeName="fill" '
    'values="red;url(https://evil.example/p#x)"/></svg>',
    '<svg><set attributeName="style" '
    'to="background:url(https://evil.example/x)"></set></svg>',
    '<svg><set attributeName="onclick" to="alert(1)"></set></svg>',
])
def test_smil_retargeting_urls_paint_and_handlers_is_rejected(
        tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert ("active" in reason.lower()
            or "unsafe" in reason.lower())


def test_svg_presentation_attributes_reject_external_paint(tmp_path):
    book = tmp_path / "book.epub"
    _tiny_book(
        book, _wrap(
            '<svg><rect fill="url(https://e/p.svg#x)"/></svg>'))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok and "css" in reason.lower()


def test_srcdoc_is_active_and_recurses_with_depth_limit(tmp_path):
    simple = tmp_path / "simple.epub"
    _tiny_book(
        simple,
        _wrap('<div srcdoc="&lt;script&gt;alert(1)&lt;/script&gt;">x</div>'))
    ok, reason = lj_archiver._validate_epub_book(simple)
    assert not ok
    assert "script" in reason or "srcdoc" in reason

    nested = "<div srcdoc=\"&lt;p&gt;ok&lt;/p&gt;\"></div>"
    for _ in range(lj_archiver._EPUB_MAX_SRCDOC_DEPTH + 2):
        nested = (
            '<div srcdoc="'
            + nested.replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;")
            + '"></div>')
    deep = tmp_path / "deep.epub"
    _tiny_book(deep, _wrap(nested))
    ok, reason = lj_archiver._validate_epub_book(deep)
    assert not ok
    assert "depth" in reason.lower()


def test_safe_srcdoc_is_still_active_content(tmp_path):
    book = tmp_path / "book.epub"
    _tiny_book(
        book,
        _wrap('<div srcdoc="&lt;p&gt;safe&lt;/p&gt;">x</div>'))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "srcdoc" in reason


def test_scan_node_budget_is_enforced():
    text = "<html><body>" + ("<p>x</p>" * 5) + "</body></html>"
    budget = [3]
    problem = lj_archiver._epub_scan_member(
        "EPUB/chap.xhtml", text, {"EPUB/chap.xhtml"}, set(),
        budget=budget)
    assert "budget" in problem.lower()


def test_malformed_member_returns_verdict(tmp_path):
    book = tmp_path / "book.epub"
    _tiny_book(book, b"<html><body><p><<script")
    ok, reason = lj_archiver._validate_epub_book(book)
    assert isinstance(ok, bool)
    assert isinstance(reason, str)

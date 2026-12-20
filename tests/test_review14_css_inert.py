"""Review14 #38: drop @charset and stringify @namespace in packaged CSS."""

import zipfile

import lj_archiver


def test_charset_is_removed_after_decoding():
    css = '@charset "windows-1251"; .a{color:red}'
    out = lj_archiver._safe_epub_css(css)
    assert "@charset" not in out
    assert ".a{color:red}" in out


def test_namespace_url_becomes_a_string():
    css = ('@namespace svg url("http://www.w3.org/2000/svg"); '
           'svg|rect{fill:red}')
    out = lj_archiver._safe_epub_css(css)
    assert "url(" not in out
    assert '@namespace svg "http://www.w3.org/2000/svg";' in out
    assert "svg|rect" in out


def test_namespace_string_is_unchanged():
    css = '@namespace "http://www.w3.org/1999/xhtml"; .a{color:red}'
    assert lj_archiver._safe_epub_css(css) == css


def test_ordinary_css_fast_path_is_byte_identical():
    css = '.a{background:url(#frag);color:red}'
    assert lj_archiver._safe_epub_css(css) == css


def test_namespace_uri_is_not_discovered_as_a_reference():
    css = '@namespace url("http://www.w3.org/1999/xhtml"); .a{color:red}'
    assert lj_archiver._css_discover_references(css) == []
    assert lj_archiver._css_policy_problem(css) is None


def test_packaged_css_removes_charset_and_namespace_url(tmp_path):
    from test_review12_epub_resource_packaging import _res, _seed

    css = (
        '@charset "windows-1251";\n'
        '@namespace svg url("http://www.w3.org/2000/svg");\n'
        'svg|rect { fill: red }\n'
        '.a { background: url(https://evil.example/x.png); color: blue }'
    ).encode("utf-8")
    pid = _seed(tmp_path, [
        _res(1, body=css, url="https://alice.example/main.css")])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    with zipfile.ZipFile(report["path"]) as zf:
        css_members = [zf.read(name).decode("utf-8")
                       for name in zf.namelist()
                       if name.endswith(".css")]
    text = "\n".join(css_members)
    assert "@charset" not in text
    assert "url(" not in text
    assert '@namespace svg "http://www.w3.org/2000/svg";' in text
    assert "svg|rect" in text
    assert "color: blue" in text
    assert "evil.example" not in text
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason

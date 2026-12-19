"""Review13 #30/#31: cascade order, media, imports and head packaging."""

import hashlib
import zipfile

import lj_archiver

URL = "https://alice.livejournal.com/2024/01/01/1.html"
PNG1 = b"\x89PNG\r\n\x1a\n" + b"review13-one"
PNG2 = b"\x89PNG\r\n\x1a\n" + b"review13-two"


def _entry(html="<p>hi</p>"):
    return {"url": URL, "title": "First", "date": "2024-01-01 10:00",
            "html": html}


def _res(ordinal, *, body, url, role="stylesheet", final_url=None,
         position=None, media="", disabled=0, rel="stylesheet",
         alternate=0, base_url="", source_stylesheet="",
         import_position=None, source_type="link", status="downloaded"):
    return {
        "ordinal": ordinal, "role": role, "source_url": url,
        "final_url": final_url or url, "status": status,
        "data": body, "error": "", "attempts": 0, "kind": None,
        "next_retry_at": None, "consumers": "epub", "position": position,
        "media": media, "disabled": disabled, "rel": rel,
        "alternate": alternate,
        "base_url": base_url or (final_url or url),
        "source_stylesheet": source_stylesheet,
        "import_position": import_position, "source_type": source_type,
    }


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _chapter(path):
    return "\n".join(
        data.decode("utf-8", "ignore")
        for name, data in _members(path).items()
        if name.endswith(".xhtml") and "nav" not in name)


def test_head_links_preserve_order_media_and_imports(tmp_path):
    parent_url = "https://alice.example/css/parent.css"
    child_url = "https://alice.example/css/child.css"
    second_url = "https://alice.example/css/second.css"
    parent_css = (b'@import "child.css"; '
                  b'.p{background:url(../img/p.png)}')
    child_css = b'.c{background:url(../img/c.png)}'
    second_css = b'.s{color:blue}'
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [], [
            _res(1, body=parent_css, url=parent_url, position=0,
                 media="screen"),
            _res(2, body=child_css, url=child_url, position=0,
                 source_stylesheet=parent_url, source_type="import",
                 import_position=0),
            _res(3, body=second_css, url=second_url, position=1,
                 media="print"),
            _res(4, body=PNG1, url="https://alice.example/img/p.png",
                 role="image", position=2),
            _res(5, body=PNG2, url="https://alice.example/img/c.png",
                 role="image", position=3),
        ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    chapter = _chapter(report["path"])
    assert chapter.count('rel="stylesheet"') == 2
    assert 'media="screen"' in chapter and 'media="print"' in chapter
    assert chapter.index('media="screen"') < chapter.index('media="print"')
    css_text = {name: data.decode() for name, data in members.items()
                if name.endswith(".css")}
    assert len(css_text) == 3
    assert any('@import "' in text for text in css_text.values())
    assert any('../images/' in text for text in css_text.values())
    assert lj_archiver._validate_epub_book(
        report["path"], [pid])[0]


def test_identical_css_from_two_bases_keeps_independent_dependencies(
        tmp_path):
    css = b".icon{background:url(icon.png)}"
    url_a = "https://a.example/css/main.css"
    url_b = "https://b.example/theme/main.css"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [], [
            _res(1, body=css, url=url_a, position=0),
            _res(2, body=css, url=url_b, position=1),
            _res(3, body=PNG1, url="https://a.example/css/icon.png",
                 role="image", position=2),
            _res(4, body=PNG2, url="https://b.example/theme/icon.png",
                 role="image", position=3),
        ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    sha1 = hashlib.sha256(PNG1).hexdigest()
    sha2 = hashlib.sha256(PNG2).hexdigest()
    css_texts = [data.decode() for name, data in members.items()
                 if name.endswith(".css")]
    assert len(css_texts) == 2
    text = "\n".join(css_texts)
    assert f"images/{sha1}.png" in text
    assert f"images/{sha2}.png" in text
    assert f"EPUB/images/{sha1}.png" in members
    assert f"EPUB/images/{sha2}.png" in members
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_inline_style_media_is_packaged_in_head_and_disabled_is_skipped(
        tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry("<style>.x{color:red}</style>"), [], [
            _res(1, body=b".inline{color:red}", url="inline:#0",
                 position=0, media="print", source_type="style"),
            _res(2, body=b".off{color:gray}",
                 url="https://e.example/off.css", position=1,
                 disabled=1),
        ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    chapter = _chapter(report["path"])
    assert 'media="print"' in chapter
    assert ".off" not in chapter
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_legacy_inline_style_media_survives_without_capture_metadata(
        tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry('<style media="print">.legacy{color:red}</style>'),
            [], [])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    chapter = _chapter(report["path"])
    assert 'media="print"' in chapter
    assert ".legacy" not in chapter  # only in the packaged CSS head link
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_validator_rejects_stylesheet_link_inside_body(tmp_path):
    book = tmp_path / "body-link.epub"
    with zipfile.ZipFile(book, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container><rootfiles>'
            '<rootfile full-path="EPUB/content.opf"/></rootfiles>'
            '</container>')
        zf.writestr("EPUB/content.opf",
                    '<?xml version="1.0"?><package version="3.0"/>')
        zf.writestr("EPUB/nav.xhtml", "<html><body/></html>")
        zf.writestr("EPUB/styles/a.css", ".a{color:red}")
        zf.writestr(
            "EPUB/chap.xhtml",
            '<html><body><link rel="stylesheet" '
            'href="styles/a.css"/></body></html>')
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "head" in reason.lower()

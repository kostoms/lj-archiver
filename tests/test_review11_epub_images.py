"""Image URL normalization and final-EPUB artifact validation (review11 §6).

The builder must not let external network / filesystem / unsupported
image references survive into the generated book, must keep valid
embedded relative references, must not rewrite the stored HTML, and
the produced ZIP itself must be checked by _validate_epub_book.
"""

import hashlib
import zipfile

import lj_archiver


def _img(ordinal, name, data, url="https://example.com/x.jpg",
         status="downloaded"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": status, "data": data,
            "error": "" if status == "downloaded" else "HTTP 404",
            "attempts": 1}


def _seed_year(tmp_path, year, posts):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    try:
        return [store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images) for url, title, date, html, images in posts]
    finally:
        store.close()


def _chapters_text(path):
    with zipfile.ZipFile(path) as zf:
        return "\n".join(
            zf.read(n).decode("utf-8", "ignore")
            for n in zf.namelist() if n.endswith(".xhtml"))


# --- classifier ---------------------------------------------------------------------


def test_image_ref_classification_matrix():
    cls = lj_archiver._classify_epub_image_ref
    stems = {"abc123"}
    assert cls(None, stems) == "absent"
    assert cls("", stems) == "absent"
    assert cls("images/abc123.jpg", stems) == "embedded"
    assert cls("./images/abc123.jpg", stems) == "embedded"
    assert cls("/images/abc123.jpg", stems) == "embedded"
    assert cls("images/abc123.jpg#frag", stems) == "embedded"
    assert cls("data:image/png;base64,iVBORw0KGgo=", stems) == "data"
    assert cls("#icon", stems) == "internal"
    for value in (
        "https://cdn.example.com/image.jpg",
        "HTTPS://cdn.example.com/image.jpg",
        "http://cdn.example.com/image.jpg",
        "//cdn.example.com/image.jpg",
        "ftp://cdn.example.com/image.jpg",
        "file:///etc/passwd",
    ):
        assert cls(value, stems).startswith(
            "external") or cls(value, stems) == "unsupported", value
    for value in (
        "images/missing.jpg",
        "./images/missing.jpg",
        "other/missing.jpg",
        "/etc/passwd.jpg",
    ):
        assert cls(value, stems) == "relative-unresolved", value


def test_image_ref_case_insensitive_schemes():
    cls = lj_archiver._classify_epub_image_ref
    assert cls("HTTPS://cdn.example.com/image.jpg") in (
        "external", "unsupported")
    assert cls("Ftp://cdn.example.com/image.jpg") == "unsupported"
    assert cls("DAtA:image/png;base64,AAAA") == "data"


# --- end artifact validation -------------------------------------------------------


def _tiny_book(path, body_xhtml, image_entries=()):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml",
                    '<?xml version="1.0"?>'
                    '<container xmlns="urn:oasis:names:tc:opendocument:'
                    'xmlns:container"><rootfiles><rootfile '
                    'full-path="content.opf"/></rootfiles></container>')
        zf.writestr("content.opf",
                    '<?xml version="1.0"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" '
                    'version="3.0"/>')
        zf.writestr("nav.xhtml",
                    '<?xml version="1.0"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml"/>')
        for name, data in image_entries:
            zf.writestr(name, data)
        zf.writestr("chap.xhtml", body_xhtml)


def test_validate_epub_rejects_external_image_ref(tmp_path):
    book = tmp_path / "bad.epub"
    _tiny_book(book, '<html><body>'
                     '<img src="https://cdn.example.com/image.jpg"/>'
                     '</body></html>')
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "external" in reason or "unsupported" in reason


def test_validate_epub_rejects_unsafe_srcset(tmp_path):
    book = tmp_path / "bad-srcset.epub"
    _tiny_book(book, '<html><body><source srcset="'
                     'https://cdn.example.com/a.jpg 1x"/>'
                     '</body></html>')
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok


def test_validate_epub_allows_embedded_and_data_image_refs(tmp_path):
    book = tmp_path / "good.epub"
    body = (
        '<html><body>'
        '<img src="images/abc.jpg"/>'
        '<img src="data:image/png;base64,iVBORw0KGgo="/>'
        '<svg><image href="images/abc.jpg"/></svg>'
        '</body></html>')
    _tiny_book(book, body, image_entries=[("images/abc.jpg", b"x")])
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


# --- builder integration ------------------------------------------------------------


def test_build_replaces_every_external_image_reference(tmp_path):
    html = (
        '<p>matrix</p>'
        '<img src="https://cdn.example.com/image.jpg"/>'
        '<img src="HTTPS://cdn.example.com/image.jpg"/>'
        '<img src="http://cdn.example.com/image.jpg"/>'
        '<img src="//cdn.example.com/image.jpg"/>'
        '<img src="ftp://cdn.example.com/image.jpg"/>'
        '<img src="file:///etc/passwd"/>'
        '<img src="./images/local-image.jpg"/>'
        '<img src="images/local-image.jpg"/>'
    )
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    chapter = _chapters_text(report["path"])
    placeholder = f"images/{lj_archiver.PLACEHOLDER_IMAGE_NAME}"
    # Every external/unsupported/unresolved reference became the
    # in-book placeholder; nothing external or filesystem-like
    # survives into the produced ZIP.
    assert chapter.count(placeholder) >= 8
    assert "cdn.example.com" not in chapter
    assert "etc/passwd" not in chapter
    assert "local-image.jpg" not in chapter
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason


def test_build_preserves_embedded_and_data_image_references(tmp_path):
    data = b"GOOD-IMAGE-BYTES"
    sha = hashlib.sha256(data).hexdigest()
    html = (
        '<p>ok</p>'
        '<img src="./images/good.jpg"/>'
        '<img src="images/good.jpg"/>'
        '<img src="data:image/png;base64,iVBORw0KGgo="/>'
    )
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html,
         [_img(1, "good.jpg", data)])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    chapter = _chapters_text(report["path"])
    assert f"images/{sha}.jpg" in chapter
    assert "data:image/png;base64,iVBORw0KGgo=" in chapter
    assert "cdn.example.com" not in chapter
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason


def test_build_does_not_modify_stored_html(tmp_path):
    html = '<p>keep</p><img src="https://gone.example.com/a.jpg"/>'
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html, [])])
    before = lj_archiver.YearEpubStore(tmp_path, 2024).get_post(ids[0])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        after = store.get_post(ids[0])
    assert after["html"] == before["html"] == html
"""Issue #28: the builder neutralizes what the validator refuses."""

import hashlib
import zipfile

import lj_archiver

PNG_BYTES = b"LOCAL-PNG-FIXTURE-BYTES"


def _img(ordinal, data=PNG_BYTES, name="x.png",
         url="https://example.com/x.png"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": "downloaded", "data": data, "error": "",
            "attempts": 1}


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


def _chapters_text(path):
    return "\n".join(
        data.decode("utf-8", "ignore") for name, data in _members(path)
        if name.endswith((".xhtml", ".html")))


def _build(tmp_path, html, images=None):
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html,
         images or [])])
    return ids, lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, ids)


def test_builder_neutralizes_url_attributes_and_keeps_hyperlinks(tmp_path):
    html = (
        '<p>attrs</p>'
        '<?xml-stylesheet type="text/css" '
        'href="https://evil.example/x.css"?>'
        '<p onclick="alert(1)">handler</p>'
        '<table background="https://evil/bg.png">'
        '<tr><td background="ftp://evil/t.png">c</td></tr></table>'
        '<blockquote cite="https://evil/source">q</blockquote>'
        '<div href="https://evil/x" longdesc="https://evil/y">d</div>'
        '<button formaction="https://evil/go">go</button>'
        '<a href="https://example.com/ok">ok</a>'
        '<a href="mailto:a@b">mail</a>'
        '<a href="ftp://evil/bad">bad</a>'
        '<map name="m"><area href="javascript:alert(1)" alt="a"></map>'
        '<img src="images/x.png" longdesc="https://evil/desc">')
    ids, report = _build(tmp_path, html, [_img(1)])
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapters_text(report["path"])
    for token in ("evil", "formaction", "longdesc", "background=",
                  "cite=", "ftp://", "onclick", "xml-stylesheet"):
        assert token not in chapter, token
    assert 'href="https://example.com/ok"' in chapter
    assert "mailto:a@b" in chapter


def test_builder_rewrites_svg_image_and_drops_unsafe_paint(tmp_path):
    sha = hashlib.sha256(PNG_BYTES).hexdigest()
    alias = f"images/{sha}.jpg"
    html = (
        '<p>svg</p>'
        '<svg xmlns:xlink="http://www.w3.org/1999/xlink">'
        f'<image href="{alias}" width="8" height="8"></image>'
        f'<image xlink:href="{alias}" width="8" height="8"></image>'
        '<image href="https://evil/x.png"></image>'
        '<rect fill="url(https://evil/p.svg#x)" stroke="red"></rect>'
        '</svg>')
    ids, report = _build(tmp_path, html, [_img(1)])
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapters_text(report["path"])
    canonical = f"images/{sha}.png"
    assert chapter.count(canonical) >= 2
    assert "evil" not in chapter
    assert 'stroke="red"' in chapter
    assert "fill=" not in chapter


def test_builder_removes_active_elements_not_stripped_by_sanitizer(
        tmp_path):
    html = (
        '<p>active</p>'
        '<portal src="chapter.xhtml"></portal>'
        '<bgsound src="chapter.xhtml">'
        '<param name="movie" value="chapter.xhtml">'
        '<svg><animate attributeName="href" '
        'to="https://evil.example/x"></animate></svg>'
        '<a href="https://example.com/ok">ok</a>')
    ids, report = _build(tmp_path, html)
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapters_text(report["path"])
    for token in ("portal", "bgsound", "param", "animate"):
        assert token not in chapter.lower(), token
    assert 'href="https://example.com/ok"' in chapter


def test_stricter_validation_failure_preserves_previous_book(
        tmp_path, monkeypatch):
    first = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00",
         "<p>first</p>", [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, first)
    assert report["status"] == "SUCCESS", report["error"]
    target = report["path"]
    before = target.read_bytes()

    second = _seed_year(tmp_path, 2024, [
        ("https://x/b.html", "Beta", "2024-02-02 11:00",
         "<p>second</p>", [])])
    ids = first + second
    real_write = lj_archiver.epub.write_epub

    def corrupt_manifest(path, book, *args, **kwargs):
        real_write(path, book, *args, **kwargs)
        with zipfile.ZipFile(path) as zf:
            members = [(name, zf.read(name)) for name in zf.namelist()]
        opf = next(name for name, _ in members if name.endswith(".opf"))
        rewritten = []
        for name, data in members:
            if name == opf:
                text = data.decode("utf-8")
                text = text.replace(
                    "<manifest>",
                    '<manifest><item id="evil" href="https://evil/x.js" '
                    'media-type="application/javascript"/>')
                data = text.encode("utf-8")
            rewritten.append((name, data))
        with zipfile.ZipFile(path, "w") as zf:
            for name, data in rewritten:
                zf.writestr(name, data)

    monkeypatch.setattr(lj_archiver.epub, "write_epub",
                        corrupt_manifest)
    failed = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert failed["status"] == "FAILED"
    assert target.read_bytes() == before

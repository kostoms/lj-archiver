"""Build-time resource catalog and CSS/image/font packaging (#26).

Task 5 of docs/superpowers/plans/2026-12-19-css-resources.md. This
file is RED until the catalog and member-aware packaging land:

- a read-only catalog maps every packaged font/image row and post
  image URL to its EPUB member and reads each downloaded row's bytes
  at most once;
- captured CSS is rewritten against its own base URL, sanitized with
  member context and packaged as ``styles/<sha256>.css`` once per
  emitted content;
- inline ``<style>`` CSS and ``style`` attributes are rewritten
  relative to the chapter/styles member and sanitized, while the
  stored HTML stays byte-identical;
- CSS-only images and fonts become their own members and are counted
  in ``resources_embedded``;
- only packaged changes move ``source_generation``.
"""

import hashlib
import re
import zipfile

import lj_archiver

URL = "https://alice.livejournal.com/2024/01/01/1.html"
URL2 = "https://alice.livejournal.com/2024/02/02/2.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
PNG = b"\x89PNG\r\n\x1a\n" + b"packaging-fixture"
FONT_BYTES = b"wOF2-local-font-fixture"
CSS_BYTES = b".chapter{color:red}"

# review12 §8.29: an attribute-free, case-insensitive scan of every
# chapter/CSS/SVG member of the final book.
_EXTERNAL_RE = re.compile(
    r"""(?i)\b(?:https?|ftp|file)://[^\s"'<>]+"""
    r"""|(?<![\w:])//[A-Za-z0-9][-\w.]*/""")
_NAMESPACE_ATTR_RE = re.compile(
    r"""(?i)\s+(?:xmlns(?::\w+)?|epub:prefix)\s*=\s*(?:"[^"]*"|'[^']*')""")


def _entry(url=URL, title="First", date="2024-01-01 10:00",
           html="<p>hi</p>"):
    return {"url": url, "title": title, "date": date, "html": html}


def _res(ordinal, body=CSS_BYTES, role="stylesheet", url=CSS_URL,
         status="downloaded", data=None):
    return {"ordinal": ordinal, "source_url": url, "final_url": url,
            "role": role, "status": status,
            "data": body if data is None else data,
            "error": "", "attempts": 0, "kind": None,
            "next_retry_at": None, "consumers": "epub"}


def _seed(tmp_path, resources, year=2024, url=URL, title="First",
          date="2024-01-01 10:00", html="<p>hi</p>"):
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        return store.upsert_post(
            _entry(url, title, date, html), [], resources)


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return [(name, zf.read(name)) for name in zf.namelist()]


def _chapters_text(path):
    return "\n".join(
        data.decode("utf-8", "ignore") for name, data in _members(path)
        if name.endswith((".xhtml", ".html")))


def _external_references(members):
    found = []
    for name, data in members:
        if not name.endswith((".xhtml", ".html", ".css", ".svg")):
            continue
        text = _NAMESPACE_ATTR_RE.sub("", data.decode("utf-8", "ignore"))
        found.extend((name, m.group(0))
                     for m in _EXTERNAL_RE.finditer(text))
    return found


def test_build_rewrites_css_background_image_to_packaged_member(tmp_path):
    css = b".bg{background-image:url(../img/bg.png)}"
    pid = _seed(tmp_path, [
        _res(1, body=css, url=CSS_URL),
        _res(2, body=PNG, role="image",
             url="https://alice.livejournal.com/img/bg.png"),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    sha = hashlib.sha256(PNG).hexdigest()
    assert f"EPUB/images/{sha}.png" in members
    css_members = [n for n in members if n.endswith(".css")]
    assert len(css_members) == 1
    text = members[css_members[0]].decode()
    assert f"url(../images/{sha}.png)" in text
    assert "../img/bg.png" not in text
    chapter = _chapters_text(report["path"])
    assert f'href="styles/{css_members[0].rsplit("/", 1)[1]}"' in chapter
    assert report["resources_embedded"] == 2
    assert report["resources_unavailable"] == 0
    assert _external_references(_members(report["path"])) == []
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_build_rewrites_font_face_src_to_packaged_font(tmp_path):
    font = b"wOF2-fixture-font"
    css = (b'@font-face{font-family:X;'
           b'src:url(../fonts/f.woff2) format("woff2")}')
    pid = _seed(tmp_path, [
        _res(1, body=css, url=CSS_URL),
        _res(2, body=font, role="font",
             url="https://alice.livejournal.com/fonts/f.woff2"),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    sha = hashlib.sha256(font).hexdigest()
    assert f"EPUB/fonts/{sha}.woff2" in members
    text = "".join(v.decode() for k, v in members.items()
                   if k.endswith(".css"))
    assert f"url(../fonts/{sha}.woff2)" in text
    assert report["resources_embedded"] == 2
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_build_rewrites_inline_style_attribute_image(tmp_path):
    sha = hashlib.sha256(PNG).hexdigest()
    html = ('<p>x</p><div style="color:red;'
            'background-image:url(https://alice.livejournal.com/img/bg.png)">'
            'a</div>')
    pid = _seed(tmp_path, [
        _res(1, body=PNG, role="image",
             url="https://alice.livejournal.com/img/bg.png"),
    ], html=html)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as before:
        stored_before = before.get_post(pid)["html"]
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    chapter = _chapters_text(report["path"])
    assert f"url(images/{sha}.png)" in chapter
    assert "color:red" in chapter
    assert "alice.livejournal.com/img/bg.png" not in chapter
    assert f"EPUB/images/{sha}.png" in dict(_members(report["path"]))
    assert lj_archiver.YearEpubStore(tmp_path, 2024).get_post(pid)[
        "html"] == stored_before


def test_build_rewrites_inline_style_element_image(tmp_path):
    sha = hashlib.sha256(PNG).hexdigest()
    html = ('<p>x</p><style>.a{background:'
            'url(https://alice.livejournal.com/img/bg.png)}</style>')
    pid = _seed(tmp_path, [
        _res(1, body=PNG, role="image",
             url="https://alice.livejournal.com/img/bg.png"),
    ], html=html)
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    assert f"EPUB/images/{sha}.png" in members
    text = "".join(v.decode() for k, v in members.items()
                   if k.endswith(".css"))
    assert f"url(../images/{sha}.png)" in text
    assert report["resources_embedded"] == 2
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_shared_stylesheet_and_image_package_once(tmp_path):
    css = b".bg{background:url(../img/bg.png)}"
    image_url = "https://alice.livejournal.com/img/bg.png"
    pid1 = _seed(tmp_path, [_res(1, body=css), _res(2, body=PNG,
                 role="image", url=image_url)])
    pid2 = _seed(tmp_path, [_res(1, body=css), _res(2, body=PNG,
                 role="image", url=image_url)],
                 url=URL2, title="Second", date="2024-02-02 11:00",
                 html="<p>two</p>")
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024,
                                         [pid1, pid2])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    assert len([n for n in members if n.endswith(".css")]) == 1
    assert len([n for n in members if n.startswith("EPUB/images/")]) == 1
    assert report["resources_embedded"] == 2
    assert lj_archiver._validate_epub_book(
        report["path"], [pid1, pid2])[0]


def test_unmapped_css_image_declaration_is_removed(tmp_path):
    css = (b'.a{background:url(../img/missing.png);color:red} '
           b'.b{background:url(https://evil.example/x.png)}')
    pid = _seed(tmp_path, [_res(1, body=css)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    text = "".join(v.decode() for k, v in _members(report["path"])
                   if k.endswith(".css"))
    assert "color:red" in text
    assert "missing.png" not in text and "evil.example" not in text
    assert _external_references(_members(report["path"])) == []


def test_css_image_generation_bumps_only_for_packaged_changes(tmp_path):
    image_url = "https://alice.livejournal.com/img/bg.png"
    css = b".bg{background:url(../img/bg.png)}"
    failed = _res(2, body=None, role="image", url=image_url,
                  status="retryable_failed")
    recovered = _res(2, body=PNG, role="image", url=image_url)
    pid = _seed(tmp_path, [_res(1, body=css), failed])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
        # A still-failed retry leaves the packaged book byte-identical.
        lj_archiver.record_resource_result(
            store, pid, 2, status="retryable_failed",
            error="HTTP 503 again", attempts=2, kind="transient",
            next_retry_at="2030-01-01T00:00:00+00:00")
        assert store.source_generation() == gen
        # A recovered image changes the packaged output (CSS ref now
        # resolves and an image member appears): bump.
        store.upsert_post(_entry(), [], [_res(1, body=css), recovered])
        assert store.source_generation() == gen + 1
        # Identical re-upsert: no bump.
        gen = store.source_generation()
        store.upsert_post(_entry(), [], [_res(1, body=css), recovered])
        assert store.source_generation() == gen

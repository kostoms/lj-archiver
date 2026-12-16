"""EPUB captured-resource packaging (review12 #24, plan M6).

Milestone M6 of docs/superpowers/plans/2026-12-14-review12-epub-resources.md:
the stylesheets and fonts captured by M4 and persisted by M5 become real
book items. This file is the specification of that packaging and it is
RED until the implementation lands:

- a captured stylesheet is packaged as ``styles/<sha>.css`` (one member
  per content hash) and linked from its chapters with a local
  ``<link rel="stylesheet">``;
- a captured font is packaged as ``fonts/<sha>.<ext>`` once per content
  hash, so two posts (or two URLs) carrying the same bytes share one
  member and one manifest entry;
- the persisted CSS is rewritten/sanitized with the conservative
  in-repo scanner before it is packaged: ``@import``, external,
  protocol-relative, ``file:``/``ftp:`` and script-capable declarations
  are removed, and a stylesheet that sanitizes to nothing is dropped
  instead of packaged empty;
- every captured row is verified from local bytes only (no network):
  the file must be readable, within the per-role byte cap, match the
  row's SHA-256 and pass the content check, otherwise the row is
  counted as unavailable and nothing it referenced is published;
- a missing or corrupt file still fails the year closed (no book is
  replaced), a legacy DB without the resource tables builds exactly as
  before, and the stored HTML stays byte-identical.
"""

import hashlib
import re
import sqlite3
import zipfile

import lj_archiver

URL = "https://alice.livejournal.com/2024/01/01/1.html"
URL2 = "https://alice.livejournal.com/2024/02/02/2.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
FONT_URL = "https://alice.livejournal.com/css/font.woff2"
CSS_BYTES = b".chapter{color:red}"
FONT_BYTES = b"wOF2-local-font-fixture"
# A stylesheet the scanner accepts only after removing the unsafe parts.
UNSAFE_CSS_BYTES = (
    b'@import url("https://c/x.css");\n'
    b".a{color:red;background-image:url(https://c/b.png)}\n"
    b".b{behavior:url(x.htc)}\n"
    b".c{color:blue}")
# A stylesheet whose every declaration is unsafe: nothing survives.
EMPTY_CSS_BYTES = b'@import url("https://c/x.css");\n/* nothing else */'
# Valid SHA-256 (verified by _verify_post_dict) but not a stylesheet.
HTML_CSS_BYTES = b"<html><body>login wall</body></html>"

# review12 §8.29: an attribute-free, case-insensitive scan of every
# chapter/CSS/SVG member of the final book.
_EXTERNAL_RE = re.compile(
    r"""(?i)\b(?:https?|ftp|file)://[^\s"'<>]+"""
    r"""|(?<![\w:])//[A-Za-z0-9][-\w.]*/""")
_NAMESPACE_ATTR_RE = re.compile(
    r"""(?i)\s+(?:xmlns(?::\w+)?|epub:prefix)\s*=\s*(?:"[^"]*"|'[^']*')""")


def _res(ordinal, body=CSS_BYTES, role="stylesheet", url=CSS_URL,
         status="downloaded"):
    """One captured resource record (the _drain_page_resources shape)."""
    return {"ordinal": ordinal, "source_url": url, "final_url": url,
            "role": role, "status": status, "data": body, "error": "",
            "attempts": 0, "kind": None, "next_retry_at": None,
            "consumers": "epub"}


def _seed(tmp_path, resources, year=2024, url=URL, title="First",
          date="2024-01-01 10:00", html="<p>hi</p>"):
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        return store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            [], resources)


def _drop_resource_tables(tmp_path, year=2024):
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, year)))
    try:
        for table in ("resources", "post_resources",
                      "pending_post_resources"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return [(name, zf.read(name)) for name in zf.namelist()]


def _chapters_text(path):
    return "\n".join(
        data.decode("utf-8", "ignore") for name, data in _members(path)
        if name.endswith((".xhtml", ".html")))


def _external_references(members):
    """(member, match) for every external reference in the final ZIP."""
    found = []
    for name, data in members:
        if not name.endswith((".xhtml", ".html", ".css", ".svg")):
            continue
        text = _NAMESPACE_ATTR_RE.sub("", data.decode("utf-8", "ignore"))
        found.extend((name, m.group(0))
                     for m in _EXTERNAL_RE.finditer(text))
    return found


def _sha(data):
    return hashlib.sha256(data).hexdigest()


# --- member naming and media paths --------------------------------------


def test_resource_member_name_only_accepts_content_addressed_names():
    # The stored, content-addressed name is reused only inside the
    # book's own media directories and only for the row's own hash, so
    # a tampered row can neither escape the media dirs nor name a
    # member its bytes do not back.
    sha = "a" * 64
    assert lj_archiver._epub_resource_member_name(
        sha, f"styles/{sha}.css") == f"styles/{sha}.css"
    assert lj_archiver._epub_resource_member_name(
        sha, f"fonts/{sha}.woff2") == f"fonts/{sha}.woff2"
    for bad in ("", None, "styles/x.css", f"styles/{'b' * 64}.css",
                f"styles/{sha}.png", f"fonts/{sha}.bin",
                "../../etc/passwd", "styles/../x.css", "images/x.png",
                f"/styles/{sha}.css", f"styles/{sha}.css/x"):
        assert lj_archiver._epub_resource_member_name(sha, bad) is None, bad


def test_resource_media_path_never_leaves_its_media_dir(tmp_path):
    # The role decides the directory (styles/ or fonts/), only the last
    # path segment is used, and a row naming the image media dir is
    # still read from where its bytes live.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert lj_archiver._epub_resource_media_path(
            store, "font", "fonts/x.woff2") == (
                lj_archiver.epub_fonts_dir(tmp_path, 2024) / "x.woff2")
        assert lj_archiver._epub_resource_media_path(
            store, "stylesheet", "styles/x.css") == (
                lj_archiver.epub_styles_dir(tmp_path, 2024) / "x.css")
        assert lj_archiver._epub_resource_media_path(
            store, "stylesheet", "../../etc/passwd") == (
                lj_archiver.epub_styles_dir(tmp_path, 2024) / "passwd")
        assert lj_archiver._epub_resource_media_path(
            store, "stylesheet", "images/x.png") == (
                lj_archiver.epub_media_dir(tmp_path, 2024) / "x.png")


def test_read_resource_bytes_verifies_hash_and_content(tmp_path):
    # A readable, in-cap, hash-matching, content-valid resource yields
    # its bytes; anything else is refused with a reason.
    for directory in (lj_archiver.epub_styles_dir(tmp_path, 2024),
                      lj_archiver.epub_fonts_dir(tmp_path, 2024)):
        directory.mkdir(parents=True, exist_ok=True)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert lj_archiver._read_epub_resource_bytes(
            lj_archiver.epub_styles_dir(tmp_path, 2024) / "nope.css",
            _sha(CSS_BYTES), "stylesheet", "text/css")[0] is None
        path = lj_archiver.epub_styles_dir(tmp_path, 2024) / "a.css"
        path.write_bytes(HTML_CSS_BYTES)
        data, detail = lj_archiver._read_epub_resource_bytes(
            path, _sha(HTML_CSS_BYTES), "stylesheet", "text/css")
        assert data is None and detail
        # A file whose bytes do not match the row's hash is refused.
        data, detail = lj_archiver._read_epub_resource_bytes(
            path, _sha(CSS_BYTES), "stylesheet", "text/css")
        assert data is None and "hash mismatch" in detail
        path.write_bytes(CSS_BYTES)
        data, mime = lj_archiver._read_epub_resource_bytes(
            path, _sha(CSS_BYTES), "stylesheet", "text/css")
        assert data == CSS_BYTES and mime == "text/css"
        font = lj_archiver.epub_fonts_dir(tmp_path, 2024) / "a.woff2"
        font.write_bytes(FONT_BYTES)
        data, mime = lj_archiver._read_epub_resource_bytes(
            font, _sha(FONT_BYTES), "font", "font/woff2")
        assert data == FONT_BYTES and mime == "font/woff2"
        # A declared media type that disagrees with the bytes is refused.
        data, detail = lj_archiver._read_epub_resource_bytes(
            font, _sha(FONT_BYTES), "font", "text/css")
        assert data is None and detail


# --- builder integration -------------------------------------------------


def test_captured_stylesheet_is_packaged_and_linked(tmp_path):
    # M6: the captured stylesheet becomes styles/<sha>.css, the chapter
    # links it locally, and the book validates.
    pid = _seed(tmp_path, [_res(1)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    sha = _sha(CSS_BYTES)
    member = f"EPUB/styles/{sha}.css"
    assert member in members
    assert members[member] == CSS_BYTES
    chapter = _chapters_text(report["path"])
    assert 'rel="stylesheet"' in chapter
    assert f'href="styles/{sha}.css"' in chapter
    assert report["resources_embedded"] == 1
    assert report["resources_unavailable"] == 0
    assert _external_references(_members(report["path"])) == []
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_captured_font_is_packaged_once_per_content_hash(tmp_path):
    # The same font served to two posts (and to two URLs) is one
    # member, one manifest entry and one embedded resource.
    pid1 = _seed(tmp_path, [_res(1, body=FONT_BYTES, role="font",
                                 url=FONT_URL)])
    pid2 = _seed(tmp_path, [_res(1, body=FONT_BYTES, role="font",
                                 url=FONT_URL),
                            _res(2, body=FONT_BYTES, role="font",
                                 url="https://alice.livejournal.com/css/"
                                     "other.woff2")],
                 url=URL2, title="Second", date="2024-02-02 11:00",
                 html="<p>two</p>")
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid1, pid2])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    sha = _sha(FONT_BYTES)
    font_members = [name for name in members
                    if name.startswith("EPUB/fonts/")]
    assert font_members == [f"EPUB/fonts/{sha}.woff2"]
    assert members[f"EPUB/fonts/{sha}.woff2"] == FONT_BYTES
    assert report["resources_embedded"] == 1
    assert report["resources_unavailable"] == 0
    ok, reason = lj_archiver._validate_epub_book(report["path"],
                                                 [pid1, pid2])
    assert ok, reason


def test_same_stylesheet_from_two_urls_is_linked_once(tmp_path):
    # Deduplication is by content hash, not by URL: one member, and
    # one local <link> per chapter.
    pid = _seed(tmp_path, [
        _res(1, body=CSS_BYTES, url=CSS_URL),
        _res(2, body=CSS_BYTES,
             url="https://alice.livejournal.com/css/other.css")])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    css_members = [name for name in members if name.endswith(".css")]
    assert css_members == [f"EPUB/styles/{_sha(CSS_BYTES)}.css"]
    chapter = _chapters_text(report["path"])
    assert chapter.count(f'href="styles/{_sha(CSS_BYTES)}.css"') == 1
    assert report["resources_embedded"] == 1
    assert report["resources_unavailable"] == 0


def test_captured_unsafe_css_is_removed_before_packaging(tmp_path):
    # review12 §3: the conservative scanner keeps the safe
    # declarations and drops every unsafe one, so no external,
    # protocol-relative or script-capable reference reaches the ZIP.
    pid = _seed(tmp_path, [_res(1, body=UNSAFE_CSS_BYTES)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    css_members = [name for name in members if name.endswith(".css")]
    assert len(css_members) == 1, css_members
    text = members[css_members[0]].decode("utf-8")
    assert "color:red" in text and "color:blue" in text
    assert "background-image" not in text
    assert "behavior" not in text
    assert "@import" not in text
    assert "https://c/" not in text and "//c/" not in text
    chapter = _chapters_text(report["path"])
    assert 'rel="stylesheet"' in chapter
    assert f'href="{css_members[0][len("EPUB/"):]}"' in chapter
    assert "https://c/" not in chapter
    assert report["resources_embedded"] == 1
    assert _external_references(_members(report["path"])) == []
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_captured_css_that_sanitizes_to_nothing_is_dropped(tmp_path):
    # A stylesheet the scanner cannot keep at all is not packaged and
    # not linked; the row is reported as unavailable.
    pid = _seed(tmp_path, [_res(1, body=EMPTY_CSS_BYTES)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    assert [name for name, _ in members if name.endswith(".css")] == []
    assert "stylesheet" not in _chapters_text(report["path"])
    assert report["resources_embedded"] == 0
    assert report["resources_unavailable"] == 1
    assert _external_references(members) == []
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_captured_resource_with_invalid_bytes_is_not_packaged(tmp_path):
    # A row whose bytes are not the media they claim (a login wall
    # served as text/css) is refused by the content check: the row is
    # counted as unavailable and nothing is published.
    pid = _seed(tmp_path, [_res(1, body=HTML_CSS_BYTES)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    assert [name for name, _ in members if name.endswith(".css")] == []
    assert report["resources_embedded"] == 0
    assert report["resources_unavailable"] == 1
    assert _external_references(members) == []
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_oversize_captured_resource_is_not_packaged(tmp_path, monkeypatch):
    # The per-role byte cap is re-applied when the bytes are read for
    # packaging (it bounds what is embedded, not only what is read).
    monkeypatch.setattr(lj_archiver, "MAX_CSS_BYTES", len(CSS_BYTES) - 1)
    pid = _seed(tmp_path, [_res(1)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    assert [name for name, _ in members if name.endswith(".css")] == []
    assert report["resources_embedded"] == 0
    assert report["resources_unavailable"] == 1
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_missing_captured_resource_fails_the_build_closed(tmp_path):
    # A downloaded row whose file disappeared fails the year before
    # anything is published: the previous book survives untouched.
    pid = _seed(tmp_path, [_res(1)])
    stored = lj_archiver.epub_styles_dir(tmp_path, 2024) / (
        _sha(CSS_BYTES) + ".css")
    stored.unlink()
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "FAILED"
    assert "resource file missing" in report["error"]
    assert report["path"] is None
    assert not lj_archiver.epub_book_path(tmp_path, "alice", 2024).exists()


def test_corrupt_captured_resource_fails_the_build_closed(tmp_path):
    # Same for a file whose bytes no longer match the row's hash.
    pid = _seed(tmp_path, [_res(1)])
    stored = lj_archiver.epub_styles_dir(tmp_path, 2024) / (
        _sha(CSS_BYTES) + ".css")
    stored.write_bytes(b"tampered bytes of the same length!")
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "FAILED"
    assert "resource hash mismatch" in report["error"]
    assert not lj_archiver.epub_book_path(tmp_path, "alice", 2024).exists()


def test_counters_report_every_resource_row_outcome(tmp_path):
    # Every captured row is reported: good rows are embedded, the
    # unusable ones (not downloaded, bad content) are not.
    pid = _seed(tmp_path, [
        _res(1, body=CSS_BYTES),
        _res(2, body=FONT_BYTES, role="font", url=FONT_URL),
        dict(_res(3, body=b"p{color:blue}",
                  url="https://alice.livejournal.com/css/3.css"),
             status="skipped", data=None, error="blocked scheme"),
        dict(_res(4, body=b"p{color:green}",
                  url="https://alice.livejournal.com/css/4.css"),
             status="retryable_failed", data=None, error="HTTP 503"),
        _res(5, body=HTML_CSS_BYTES,
             url="https://alice.livejournal.com/css/5.css")])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    assert f"EPUB/styles/{_sha(CSS_BYTES)}.css" in members
    assert f"EPUB/fonts/{_sha(FONT_BYTES)}.woff2" in members
    assert len([name for name in members if name.endswith(".css")]) == 1
    assert report["resources_embedded"] == 2
    assert report["resources_unavailable"] == 3
    assert _external_references(_members(report["path"])) == []
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_build_never_refetches_a_resource(tmp_path, monkeypatch):
    # M6/D4: a book is assembled from stored bytes only. The single
    # HTTP downloader is booby-trapped, so a build that packaged (or
    # retried) a captured resource over the network fails here.
    def _no_download(src):
        raise AssertionError(f"build fetched a resource: {src}")

    monkeypatch.setattr(lj_archiver, "_fetch_image", _no_download)
    pid = _seed(tmp_path, [
        _res(1),
        dict(_res(2, body=b"p{color:green}",
                  url="https://alice.livejournal.com/css/4.css"),
             status="retryable_failed", data=None, error="HTTP 503")])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    assert f"EPUB/styles/{_sha(CSS_BYTES)}.css" in members
    assert report["resources_embedded"] == 1
    assert report["resources_unavailable"] == 1
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_legacy_db_without_resource_rows_still_builds(tmp_path):
    # A store whose resource tables were dropped behaves exactly as
    # before M4: no captured resource is packaged and none is missing.
    pid = _seed(tmp_path, [_res(1)])
    _drop_resource_tables(tmp_path)
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = _members(report["path"])
    assert not [name for name, _ in members
                if name.startswith(("EPUB/styles/", "EPUB/fonts/"))]
    assert "stylesheet" not in _chapters_text(report["path"])
    assert report["resources_embedded"] == 0
    assert report["resources_unavailable"] == 0
    ok, reason = lj_archiver._validate_epub_book(report["path"], [pid])
    assert ok, reason


def test_build_does_not_modify_stored_html(tmp_path):
    # review12 #24 §2: the association is structural, so packaging a
    # captured stylesheet never rewrites the stored html or its hash.
    html = ('<p>keep</p>'
            '<style>.c{color:red}</style>'
            '<link rel="stylesheet" href="https://c/a.css">'
            '<img src="https://c/i.png"/>'
            '<div style="color:red">safe</div>')
    pid = _seed(tmp_path, [_res(1), _res(2, body=FONT_BYTES, role="font",
                                         url=FONT_URL)],
                html=html)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        before = store.get_post(pid)
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        after = store.get_post(pid)
    assert after["html"] == before["html"] == html
    assert after["content_sha256"] == before["content_sha256"]
    assert report["resources_embedded"] == 2
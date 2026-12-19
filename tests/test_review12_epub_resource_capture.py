"""EPUB stylesheet/font capture and persistence (review12 #24).

Milestones M4 (capture layer) and M5 (store + schema) of
docs/superpowers/plans/2026-12-14-review12-epub-resources.md. The
specification pinned here:

- schema: three ``CREATE TABLE IF NOT EXISTS`` objects + one guarded
  ``posts.pending_resources_captured`` column, added WITHOUT bumping
  ``schema_version`` (design D1) and idempotent on every create=True
  open; a legacy or read-only store without them reads zero rows and
  never writes/crashes;
- capture: ``_PageResourceCollector`` records response metadata
  synchronously, ``_drain_page_resources`` reads each eligible body
  once (text/css, font/*, the page's own HTML response metadata) and
  produces ``resource_records`` shaped like the ``post_images``
  records; Playwright is faked, so there is no browser and no network
  in this file;
- persistence: ``upsert_post``/``upsert_pending_revision`` carry the
  H5 tri-state for resources (``None`` preserves, ``[]`` clears, a
  list replaces) without touching the stored html, and promotion
  swaps pending rows so promoted html is never published against the
  superseded revision's stylesheets;
- generation: a write that changes the book-visible output advances
  ``source_generation`` — a packaged (downloaded) stylesheet/font row
  added to the book does, while a row that is packaged as nothing
  (failed capture, retry-only metadata) does not (review12 §4 / #25,
  where ``upsert_post``/``promote_pending_revision`` bump on a
  before/after visible-signature change instead of unconditionally) —
  and corrupt generation metadata still fails closed (#21).
"""

import asyncio
import hashlib
import sqlite3
from pathlib import Path

import pytest

import lj_archiver

URL = "https://alice.livejournal.com/2024/01/01/1.html"
URL2 = "https://alice.livejournal.com/2024/02/02/2.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
FONT_URL = "https://alice.livejournal.com/css/font.woff2"
CSS_BYTES = b".chapter{color:red}"
FONT_BYTES = b"wOF2-local-font-fixture"


# --- fixtures -----------------------------------------------------------

class _FakeResponse:
    """Minimal Playwright Response stand-in.

    ``body()`` counts its calls, so a test can prove the body is
    drained exactly once and never touched inside the event handler.
    ``hang=True`` makes it never return, to exercise the drain's
    timeout; ``raises`` makes it fail like an already-dropped body.
    """

    def __init__(self, url, status=200, mime="text/css", body=b"",
                 resource_type="stylesheet", request_url=None,
                 raises=None, content_length=None,
                 redirected_from=None, hang=False):
        self.url = url
        self.status = status
        self.headers = {"content-type": mime}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        self.redirected_from = redirected_from
        self._body = body
        self._raises = raises
        self._hang = hang
        self.body_reads = 0
        self.request = type("Request", (), {
            "url": request_url if request_url is not None else url,
            "resource_type": resource_type})()

    async def body(self):
        self.body_reads += 1
        if self._hang:
            await asyncio.sleep(3600)
        if self._raises is not None:
            raise self._raises
        return self._body


class _FakePage:
    """Page stand-in with the ``on(event, handler)`` event API."""

    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def emit(self, event, payload):
        for handler in self.handlers.get(event, []):
            handler(payload)


def _css(url=CSS_URL, body=CSS_BYTES, mime="text/css", **kwargs):
    return _FakeResponse(url, mime=mime, body=body, **kwargs)


def _font(url=FONT_URL, body=FONT_BYTES, mime="font/woff2", **kwargs):
    return _FakeResponse(url, mime=mime, body=body,
                         resource_type="font", **kwargs)


def _page(*responses):
    """A page with a collector already attached and responses emitted
    in page-load order (metadata only, no body read yet)."""
    page = _FakePage()
    collector = lj_archiver._PageResourceCollector()
    assert lj_archiver._attach_page_resource_collector(page, collector)
    for response in responses:
        page.emit("response", response)
    return page, collector


def _drain(*responses):
    page, collector = _page(*responses)
    records = asyncio.run(lj_archiver._drain_page_resources(collector, URL))
    return records, collector, page


def _entry(url=URL, title="First", date="2024-01-01 10:00",
           html="<p>hi</p>"):
    return {"url": url, "title": title, "date": date, "html": html}


def _resource_rec(ordinal=1, body=CSS_BYTES, role="stylesheet",
                  url=CSS_URL, status="downloaded"):
    return {"ordinal": ordinal, "source_url": url, "final_url": url,
            "role": role, "status": status, "data": body, "error": "",
            "attempts": 0, "kind": None, "next_retry_at": None,
            "consumers": "epub"}


def _post_resources(tmp_path, pid, year=2024):
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, year)))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM post_resources WHERE post_id = ?"
            " ORDER BY ordinal", (pid,))]
    finally:
        conn.close()


def _pending_resources(tmp_path, pid, year=2024):
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, year)))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM pending_post_resources WHERE post_id = ?"
            " ORDER BY ordinal", (pid,))]
    finally:
        conn.close()


def _seed(tmp_path, year=2024, resources=None, url=URL, title="First",
          date="2024-01-01 10:00", html="<p>hi</p>"):
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        return store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            [], resources)


def _meta(tmp_path, year, key):
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, year)))
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def _tamper(tmp_path, year, key, value):
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, year)))
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        conn.commit()
    finally:
        conn.close()


def _legacy_v1_db(tmp_path, year, html="<p>legacy</p>", url=URL):
    """A schema-v1-shaped DB with no resource tables at all."""
    db = lj_archiver.epub_db_path(tmp_path, year)
    db.parent.mkdir(parents=True, exist_ok=True)
    pid = lj_archiver.epub_entry_id(url, "First", "2024-01-01 10:00")
    digest = hashlib.sha256(html.encode("utf-8")).hexdigest()
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT"
            " NOT NULL);"
            "CREATE TABLE posts (id TEXT PRIMARY KEY, url TEXT,"
            " year INTEGER NOT NULL, title TEXT NOT NULL, date TEXT"
            " NOT NULL, html TEXT NOT NULL, content_sha256 TEXT NOT"
            " NULL, captured_at TEXT NOT NULL);"
            "CREATE TABLE images (sha256 TEXT PRIMARY KEY,"
            " relative_path TEXT NOT NULL, mime_type TEXT NOT NULL,"
            " size_bytes INTEGER NOT NULL);"
            "CREATE TABLE post_images (post_id TEXT NOT NULL,"
            " ordinal INTEGER NOT NULL, source_url TEXT NOT NULL,"
            " image_sha256 TEXT, status TEXT NOT NULL,"
            " PRIMARY KEY (post_id, ordinal));"
            "INSERT INTO meta(key, value) VALUES ('schema_version',"
            " '1');")
        conn.execute(
            "INSERT INTO posts (id, url, year, title, date, html,"
            " content_sha256, captured_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (pid, url, year, "First", "2024-01-01 10:00", html, digest,
             "2024-01-01T00:00:00+00:00"))
        conn.commit()
    finally:
        conn.close()
    return pid


# --- §1 persistent schema ------------------------------------------------

def test_migration_creates_resource_tables_on_a_legacy_db(tmp_path):
    # review12 §1: a v1 DB opened with create=True gains the three
    # tables + the guarded column, with schema_version still '2' (D1).
    pid = _legacy_v1_db(tmp_path, 2024)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        cols = {r[1] for r in
                store._conn.execute("PRAGMA table_info(posts)")}
        assert "pending_resources_captured" in cols
        for table in ("resources", "post_resources",
                      "pending_post_resources"):
            assert store._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = ?", (table,)).fetchone() is not None, table
        assert store._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0] == "2"
        assert store.get_post(pid)["resources"] == []


def test_schema_stays_v2_and_migration_is_idempotent(tmp_path):
    # review12 §8.41: two opens leave zero resource rows and keep the
    # documented version (no v3, EPUB_SUPPORTED_SCHEMA_VERSIONS).
    with lj_archiver.YearEpubStore(tmp_path, 2024):
        pass
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0] == lj_archiver.EPUB_SCHEMA_VERSION == "2"
        assert store._conn.execute(
            "SELECT COUNT(*) FROM post_resources").fetchone()[0] == 0
        assert store._conn.execute(
            "SELECT COUNT(*) FROM resources").fetchone()[0] == 0


def test_readonly_store_without_resource_tables_reads_empty(tmp_path):
    # review12 §8.42: a v1-shaped DB read with create=False yields an
    # empty resource list instead of raising, and writes nothing.
    pid = _legacy_v1_db(tmp_path, 2024)
    before = lj_archiver.epub_db_path(tmp_path, 2024).read_bytes()
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=False) as store:
        post = store.get_post(pid)
        assert post is not None
        assert post["resources"] == []
        assert store.get_post(pid)["html"] == "<p>legacy</p>"
    assert lj_archiver.epub_db_path(tmp_path, 2024).read_bytes() == before


def test_tables_dropped_behind_the_api_read_empty_and_still_write(
        tmp_path):
    # A store whose resource tables were dropped after creation must
    # tolerate both reads and writes (no crash, no rows created).
    pid = _seed(tmp_path)
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, 2024)))
    try:
        for table in ("post_resources", "pending_post_resources",
                      "resources"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as ro:
        assert ro.get_post(pid)["resources"] == []
        assert ro.snapshot_posts()[1][0]["resources"] == []
        assert ro._verify_post_dict(ro.get_post(pid))[0] is True
    # create=True re-adds them (IF NOT EXISTS), so the store works on.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.upsert_post(
            _entry(), [], [_resource_rec()]) == pid
    assert len(_post_resources(tmp_path, pid)) == 1


# --- §7 upsert_post tri-state -------------------------------------------

def test_resource_tri_state_none_preserves_list_replaces_empty_clears(
        tmp_path):
    pid = _seed(tmp_path, resources=[_resource_rec()])
    assert len(_post_resources(tmp_path, pid)) == 1

    # None = metadata-only re-upsert: rows preserved.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(html="<p>hi v2</p>"), [], None)
    assert len(_post_resources(tmp_path, pid)) == 1

    # A list replaces them (two rows, different hashes).
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(
            _entry(html="<p>hi v3</p>"), [],
            [_resource_rec(1, body=CSS_BYTES),
             _resource_rec(2, body=b"p{color:blue}",
                           url="https://alice.livejournal.com/css/2.css")])
    rows = _post_resources(tmp_path, pid)
    assert [r["ordinal"] for r in rows] == [1, 2]

    # [] = confirmed zero: cleared.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [], [])
    assert _post_resources(tmp_path, pid) == []


def test_resource_rows_roundtrip_and_dedup(tmp_path):
    # review12 §8.33: one SHA-256 = one stored file and one pool row;
    # two posts carrying the same stylesheet share it.
    pid1 = _seed(tmp_path, resources=[_resource_rec()])
    pid2 = _seed(tmp_path, resources=[_resource_rec()], url=URL2,
                 title="Second", date="2024-02-02 11:00",
                 html="<p>other</p>")
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        rows = store._conn.execute(
            "SELECT * FROM resources").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["sha256"] == hashlib.sha256(
            CSS_BYTES).hexdigest()
        assert row["relative_path"] == f"styles/{row['sha256']}.css"
        assert row["mime_type"] == "text/css"
        assert row["size_bytes"] == len(CSS_BYTES)
        stored = (store.styles_dir / row["relative_path"].split("/")[-1])
        assert stored.read_bytes() == CSS_BYTES
        for pid in (pid1, pid2):
            res = store.get_post(pid)["resources"]
            assert len(res) == 1
            assert res[0]["status"] == "downloaded"
            assert res[0]["role"] == "stylesheet"
            assert res[0]["source_url"] == CSS_URL
            assert res[0]["final_url"] == CSS_URL
            assert res[0]["relative_path"] == row["relative_path"]
            assert res[0]["consumers"] == "epub"
            assert res[0]["attempt_count"] == 0
            assert res[0]["kind"] is None


def test_resource_bytes_are_deduplicated_by_content_not_url(tmp_path):
    # The same bytes served from two URLs are one resource row, and
    # the stored name never follows the (possibly wrong) URL.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(), [],
            [_resource_rec(1, url="https://a.example.com/a.css"),
             _resource_rec(2, body=CSS_BYTES,
                           url="https://b.example.com/b.css")])
        rows = _post_resources(tmp_path, pid)
    assert [r["ordinal"] for r in rows] == [1, 2]
    assert rows[0]["resource_sha256"] == rows[1]["resource_sha256"]


def test_upsert_post_never_modifies_stored_html(tmp_path):
    # review12 §2/§7: association is structural, so the html bytes
    # (and its content hash) are exactly what the caller passed.
    html = '<p>x</p><style>p{color:red}</style>'
    pid = _seed(tmp_path, resources=[_resource_rec()], html=html)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        post = store.get_post(pid)
        assert post["html"] == html
        assert post["content_sha256"] == hashlib.sha256(
            html.encode("utf-8")).hexdigest()


def test_resource_write_is_atomic_before_the_transaction(tmp_path,
                                                         monkeypatch):
    # A failure while storing bytes leaves no rows and no bump: the
    # caller's transaction never references media that is not there.
    pid = _seed(tmp_path)
    gen_before = _meta(tmp_path, 2024, "source_generation")

    real_write = lj_archiver._atomic_write_bytes

    def selective(path, data):
        if "styles" in str(path):
            raise OSError("disk full")
        return real_write(path, data)

    monkeypatch.setattr(lj_archiver, "_atomic_write_bytes", selective)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        with pytest.raises(OSError):
            store.upsert_post(_entry(), [], [_resource_rec()])
    assert _post_resources(tmp_path, pid) == []
    assert _meta(tmp_path, 2024, "source_generation") == gen_before
    assert lj_archiver.YearEpubStore(tmp_path, 2024).get_post(
        pid)["html"] == "<p>hi</p>"


# --- pending revisions --------------------------------------------------

def test_pending_resource_capture_promotes_with_its_html(tmp_path):
    # review12 §7/§8.36: the pending revision carries its own resource
    # rows, so promotion pairs them with the promoted html.
    pid = _seed(tmp_path, resources=[_resource_rec(body=CSS_BYTES)])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "NEW-FP", "2024-02-02T00:00:00+00:00",
            resources=[_resource_rec(body=b"p{color:blue}")]) is True
        # Captured flag is 1 (an explicit list incl. [] was stored).
        flag = store._conn.execute(
            "SELECT pending_resources_captured FROM posts"
            " WHERE id = ?", (pid,)).fetchone()[0]
        assert flag == 1
        assert len(_pending_resources(tmp_path, pid)) == 1
        # Main rows are untouched until promotion.
        assert _post_resources(tmp_path, pid)[0][
            "resource_sha256"] == hashlib.sha256(
                CSS_BYTES).hexdigest()
        assert store.promote_pending_revision(pid) is True
        rows = _post_resources(tmp_path, pid)
        assert len(rows) == 1
        assert rows[0]["resource_sha256"] == hashlib.sha256(
            b"p{color:blue}").hexdigest()
        assert store.get_post(pid)["fingerprint"] == "NEW-FP"
    assert _pending_resources(tmp_path, pid) == []


def test_pending_resources_zero_clears_on_promotion(tmp_path):
    # A pending capture that confirmed zero stylesheets publishes a
    # chapter with none (no stale link to the old revision's CSS).
    pid = _seed(tmp_path, resources=[_resource_rec()])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "NEW-FP", "2024-02-02T00:00:00+00:00",
            resources=[]) is True
        assert store.promote_pending_revision(pid) is True
    assert _post_resources(tmp_path, pid) == []


def test_pending_unknown_resources_preserve_main_rows(tmp_path):
    # H5/§7: captured flag falsy -> promotion preserves the main rows
    # (a capture that never drained resources is not a confirmation).
    pid = _seed(tmp_path, resources=[_resource_rec()])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "NEW-FP", "2024-02-02T00:00:00+00:00",
            resources=None) is True
        assert not store._conn.execute(
            "SELECT pending_resources_captured FROM posts"
            " WHERE id = ?", (pid,)).fetchone()[0]
        assert store.promote_pending_revision(pid) is True
        rows = _post_resources(tmp_path, pid)
        assert len(rows) == 1
        assert rows[0]["resource_sha256"] == hashlib.sha256(
            CSS_BYTES).hexdigest()
        assert store.get_post(pid)["fingerprint"] == "NEW-FP"


def test_superseded_pending_resource_rows_are_dropped(tmp_path):
    # Stale pending rows must never pair with the superseding html.
    pid = _seed(tmp_path)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "MID-FP", "2024-02-02T00:00:00+00:00",
            resources=[_resource_rec()]) is True
        assert store.upsert_pending_revision(
            pid, "<p>v3</p>", "NEW-FP", "2024-03-02T00:00:00+00:00",
            resources=None) is True
        assert _pending_resources(tmp_path, pid) == []
        assert store.promote_pending_revision(pid) is True
        assert _post_resources(tmp_path, pid) == []


def test_clear_pending_revision_drops_pending_resources(tmp_path):
    pid = _seed(tmp_path, resources=[_resource_rec()])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "NEW-FP", "2024-02-02T00:00:00+00:00",
            resources=[_resource_rec()]) is True
        assert store.clear_pending_revision(pid) is True
        assert _pending_resources(tmp_path, pid) == []
        assert len(_post_resources(tmp_path, pid)) == 1


# --- §2 capture layer ---------------------------------------------------

def test_capture_records_css_and_font_with_post_image_shape():
    records, _collector, _page = _drain(_css(), _font())
    assert [r["role"] for r in records] == ["stylesheet", "font"]
    first, second = records
    assert first["status"] == "downloaded"
    assert first["ordinal"] == 1
    assert first["source_url"] == CSS_URL
    assert first["final_url"] == CSS_URL
    assert first["data"] == CSS_BYTES
    assert first["mime_type"] == "text/css"
    assert first["size_bytes"] == len(CSS_BYTES)
    assert first["sha256"] == hashlib.sha256(
        CSS_BYTES).hexdigest()
    assert first["attempts"] == 0
    assert first["kind"] is None
    assert first["next_retry_at"] is None
    assert first["consumers"] == "epub"
    assert first["error"] == ""
    # The post-image record keys are all present (same shape).
    for key in ("ordinal", "source_url", "final_url", "sha256",
                "relative_path", "status", "data", "error", "attempts",
                "mime_type", "size_bytes", "kind", "consumers", "role"):
        assert key in first, key
    assert second["mime_type"] == "font/woff2"
    assert second["relative_path"] is None  # the store assigns it


def test_capture_ignores_non_styling_responses():
    image = _FakeResponse("https://c/a.png", mime="image/png",
                          body=b"\x89PNG\r\n\x1a\nx",
                          resource_type="image")
    xhr = _FakeResponse("https://c/api.json", mime="application/json",
                        body=b"{}", resource_type="xhr")
    document = _FakeResponse(
        URL, mime="text/html", body=b"<html></html>",
        resource_type="document")
    records, collector, _page = _drain(image, xhr, document, _css())
    assert [r["source_url"] for r in records] == [CSS_URL]
    # The page's HTML response is kept as metadata only: its bytes are
    # already page.content(), so it is never packaged or persisted.
    assert collector.document["final_url"] == URL
    assert collector.document["resource_type"] == "document"
    assert document.body_reads == 0


def test_capture_reads_one_body_once_and_skips_noise():
    css = _css()
    font = _font()
    records, collector, _page = _drain(css, font, css)
    assert [r["source_url"] for r in records] == [CSS_URL, FONT_URL]
    # exactly one drain per body, never inside the event handler; the
    # same Response object reported twice is recorded (and read) once.
    assert css.body_reads == 1
    assert font.body_reads == 1
    assert len(collector.responses) == 2


def test_capture_preserves_load_order():
    b = _css(url="https://a.example.com/b.css", body=b"b{}")
    a = _css(url="https://a.example.com/a.css", body=b"a{}")
    c = _css(url="https://a.example.com/c.css", body=b"c{}")
    records, _collector, _page = _drain(b, a, c)
    assert [r["source_url"] for r in records] == [
        "https://a.example.com/b.css",
        "https://a.example.com/a.css",
        "https://a.example.com/c.css"]
    assert [r["ordinal"] for r in records] == [1, 2, 3]


def test_capture_keeps_identical_bodies_from_different_urls():
    # review13 #30: blob dedup is physical; usage associations remain
    # per source URL so each base resolves its own dependencies.
    records, _collector, _page = _drain(
        _css(), _css(url="https://cdn.example.com/other.css"))
    assert len(records) == 2
    assert [r["source_url"] for r in records] == [
        CSS_URL, "https://cdn.example.com/other.css"]
    assert records[0]["sha256"] == records[1]["sha256"]


def test_capture_rejects_unsupported_url_schemes_and_hosts():
    for bad in ("file:///etc/passwd", "ftp://alice/x.css",
                "data:text/css,p{}", "blob:xyz", "about:blank",
                "//alice.livejournal.com/css/main.css",
                "https://127.0.0.1/x.css",
                "https://[::1]/x.css", "https://user:pw@alice.example/x.css",
                "https://localhost/x.css", "https://intranet/x.css",
                "https://alice.example:9999/x.css"):
        records, _collector, _page = _drain(_css(url=bad))
        assert len(records) == 1, bad
        assert records[0]["status"] == "skipped", (bad, records)
        assert records[0]["data"] is None, bad
        assert records[0]["error"], bad
    for host, port in (("alice.livejournal.com", 8080),
                       ("alice.livejournal.com", 8443)):
        records, _collector, _page = _drain(
            _css(url=f"http://{host}:{port}/a.css"))
        assert records[0]["status"] == "downloaded", (host, port)


def test_capture_skips_a_missing_final_url():
    records, _collector, _page = _drain(_css(url=""))
    assert len(records) == 1
    assert records[0]["status"] == "skipped"
    assert "final url" in records[0]["error"]


def test_capture_skips_non_200_statuses():
    records, _collector, _page = _drain(_css(status=404),
                                        _css(status=302),
                                        _css(status=200))
    assert [r["status"] for r in records] == ["skipped", "skipped",
                                               "downloaded"]
    assert "404" in records[0]["error"]


def test_capture_refuses_oversize_css_and_fonts():
    cap = lj_archiver.MAX_CSS_BYTES
    records, _collector, _page = _drain(
        _css(body=b"x" * (cap + 1)),
        _font(body=b"wOF2" + b"x" * lj_archiver.MAX_FONT_BYTES))
    assert [r["status"] for r in records] == ["skipped", "skipped"]
    assert "too large" in records[0]["error"]
    assert "too large" in records[1]["error"]
    # A lying Content-Length is honoured before the body is read.
    lying = _css(body=b"x" * 10, content_length=cap + 1)
    records, _collector, _page = _drain(lying)
    assert records[0]["status"] == "skipped"
    assert lying.body_reads == 0


def test_capture_refuses_non_css_font_content_types():
    records, _collector, _page = _drain(
        _css(body=CSS_BYTES, mime="image/png"),
        _css(body=b"<html>login wall</html>"),
        _css(body=CSS_BYTES, mime="application/octet-stream"),
        _font(body=b"\xff\xd8\xff\xe0not-a-font", mime="font/woff2"),
        _font(body=FONT_BYTES, mime="text/html"))
    assert all(r["status"] == "skipped" for r in records), records
    assert all(r["error"] for r in records)


def test_capture_enforces_per_post_count_caps():
    many = [_css(url=f"https://alice.livejournal.com/css/{i}.css",
                 body=("." + str(i) + "{color:red}").encode())
            for i in range(lj_archiver.MAX_CSS_PER_POST + 3)]
    records, _collector, _page = _drain(*many)
    downloaded = [r for r in records if r["status"] == "downloaded"]
    assert len(downloaded) == lj_archiver.MAX_CSS_PER_POST
    assert all(r["error"] for r in records
               if r["status"] == "skipped")


def test_capture_enforces_the_per_post_byte_cap(monkeypatch):
    # The per-post byte cap is lowered so the bound itself is visible:
    # with the production value it can only be reached by combining
    # many stylesheets and fonts, which the count caps already bound.
    monkeypatch.setattr(lj_archiver, "MAX_RESOURCE_BYTES_PER_POST",
                        len(CSS_BYTES) + 8)
    records, _collector, _page = _drain(
        _css(url="https://a.example.com/1.css", body=CSS_BYTES),
        _css(url="https://a.example.com/2.css", body=b"p{color:blue}"))
    assert records[0]["status"] == "downloaded"
    assert records[1]["status"] == "skipped"
    assert "byte cap" in records[1]["error"]


def test_capture_skips_an_unknown_role():
    # An image/other response is not a styling resource: it is not
    # even recorded, so unrelated page traffic never reaches the store.
    image = _FakeResponse("https://c/a.png", mime="image/png",
                          body=b"\x89PNG\r\n\x1a\n", resource_type="image")
    records, collector, _page = _drain(image)
    assert records == []
    assert collector.responses == []
    assert image.body_reads == 0


def test_capture_refuses_too_many_redirects():
    # redirected_from is a chain; a hop count above the image
    # redirect limit is refused (no pinned refetch is attempted here).
    last = _FakeResponse("https://a.example.com/6.css", mime="text/css",
                         body=b"{}")
    node = last
    for _index in range(lj_archiver.MAX_IMAGE_REDIRECTS + 2):
        node = _FakeResponse(
            f"https://a.example.com/{_index}.css", mime="text/css",
            body=b"{}", redirected_from=node)
    records, _collector, _page = _drain(node)
    assert records[0]["status"] == "skipped"
    assert "redirect" in records[0]["error"]


def test_capture_body_error_is_retryable_failed():
    broken = _css(raises=RuntimeError("body was already dropped"))
    records, _collector, _page = _drain(broken, _css())
    assert records[0]["status"] == "retryable_failed"
    assert "unreadable" in records[0]["error"]
    assert records[0]["data"] is None
    assert records[1]["status"] == "downloaded"


def test_capture_body_timeout_is_retryable_failed(monkeypatch):
    # A hung body() must not wedge the run: wait_for cancels it and
    # the row is recorded retryable.
    monkeypatch.setattr(
        lj_archiver, "_RESOURCE_BODY_TIMEOUT_SECONDS", 0.01)
    records, _collector, _page = _drain(_css(hang=True))
    assert records[0]["status"] == "retryable_failed"
    assert "unreadable" in records[0]["error"]


def test_collector_metadata_is_synchronous_and_survives_bad_events():
    page = _FakePage()
    collector = lj_archiver._PageResourceCollector()
    lj_archiver._attach_page_resource_collector(page, collector)
    # No event API (FakePage in test_archive_post.py) -> no capture,
    # never a failure.
    class NoEvents:
        pass

    assert lj_archiver._attach_page_resource_collector(
        NoEvents(), collector) is False
    # A malformed response object must not raise inside the handler.
    page.emit("response", object())
    assert collector.responses == []


def test_capture_records_no_rows_for_page_level_only_html(tmp_path):
    # review12 §9: the stored html never names a captured stylesheet;
    # the association is structural (post_resources rows only), so no
    # DOM rewrite happens anywhere in the capture path.
    records, _collector, _page = _drain(_css())
    pid = _seed(tmp_path, resources=records)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.get_post(pid)["html"] == "<p>hi</p>"
        assert len(store.get_post(pid)["resources"]) == 1


POST_HTML = ('<html><body><div class="entry-text">hello</div></body>'
             '</html>')


# --- archive_post integration -------------------------------------------


async def _embed_stub(soup, md_post_dir, date_str, write_files=True,
                      post_url=""):
    """No images, like tests/test_archive_post.py::_embed_stub."""
    return (0, [])


async def _embed_images_stub(soup, md_post_dir, date_str,
                             write_files=True, post_url=""):
    """One downloaded image, so the md/epub branch writes a ledger
    even when only md is missing."""
    if write_files:
        (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
    return (1, [{"ordinal": 1, "source_url": "https://c/a.png",
                 "local_name": "a.png", "status": "downloaded",
                 "data": b"\\x89PNG\\r\\n\\x1a\\nnot-a-real-image",
                 "error": "", "attempts": 1}])


def _capture_page(css):
    """A page that reports ``css`` as a response during navigation."""

    class CapturePage:
        def __init__(self):
            self.handlers = {}
            self.closed = False

        def on(self, event, handler):
            self.handlers.setdefault(event, []).append(handler)

        def _emit(self):
            for handler in self.handlers.get("response", []):
                handler(css)

        async def goto(self, url, **kwargs):
            self.url = url
            self._emit()

        async def content(self):
            return POST_HTML

        async def wait_for_timeout(self, timeout):
            return None

        async def close(self):
            self.closed = True

    return CapturePage


class _Context:
    def __init__(self, factory):
        self._factory = factory
        self.pages = []

    async def new_page(self):
        page = self._factory()
        self.pages.append(page)
        return page


_PBAR = type("PBar", (), {"set_description": lambda *a, **k: None})()


def test_capture_in_archive_post_persists_rows(tmp_path, monkeypatch):
    # End-to-end wiring: the collector is attached right after
    # context.new_page(), drained after the final page.content(), and
    # the records reach post_resources.
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    result = asyncio.run(lj_archiver.archive_post(
        _Context(_capture_page(_css())),
        {"url": URL, "date": "2024-01-01", "time": "10:00",
         "title": "First"}, tmp_path, cp, pbar=_PBAR,
        pdf=False, md=False, epub=True, warc=False, pdfa=False,
        read_only=False))
    assert lj_archiver._post_fully_archived(result), result
    pid = lj_archiver.epub_entry_id(URL, "First", "2024-01-01 10:00")
    rows = _post_resources(tmp_path, pid)
    assert len(rows) == 1, rows
    assert rows[0]["status"] == "downloaded"
    assert rows[0]["source_url"] == CSS_URL
    assert rows[0]["role"] == "stylesheet"
    assert rows[0]["consumers"] == "epub"
    stored = (lj_archiver.epub_styles_dir(tmp_path, 2024)
              / rows[0]["resource_sha256"]).with_suffix(".css")
    assert stored.read_bytes() == CSS_BYTES
    assert rows[0]["mime_type"] == "text/css"
    assert rows[0]["final_url"] == CSS_URL


def test_md_only_rerun_preserves_captured_resources(tmp_path,
                                                    monkeypatch):
    # A run whose EPUB is already complete does not drain (and must
    # not clear) the captured resources of an existing post: the
    # tri-state passes None, not [].
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_images_stub)
    cp = lj_archiver._empty_checkpoint()
    post = {"url": URL, "date": "2024-01-01", "time": "10:00",
            "title": "First"}
    assert lj_archiver._post_fully_archived(asyncio.run(
        lj_archiver.archive_post(
            _Context(_capture_page(_css())), post, tmp_path, cp,
            pbar=_PBAR, pdf=False, md=True, epub=True, warc=False,
            pdfa=False, read_only=False)))
    pid = lj_archiver.epub_entry_id(URL, "First", "2024-01-01 10:00")
    assert len(_post_resources(tmp_path, pid)) == 1
    # Make md missing again (the epub DB row stays complete), so the
    # second run re-embeds md without redraining resources.
    for images in (tmp_path / "md").rglob("images"):
        for path in sorted(images.glob("*")):
            path.unlink()
    assert lj_archiver._post_fully_archived(asyncio.run(
        lj_archiver.archive_post(
            _Context(_capture_page(_css())), post, tmp_path, cp,
            pbar=_PBAR, pdf=False, md=True, epub=True, warc=False,
            pdfa=False, read_only=False)))
    rows = _post_resources(tmp_path, pid)
    assert len(rows) == 1, rows
    assert rows[0]["status"] == "downloaded"


# --- §7 generations -----------------------------------------------------

def test_resource_write_advances_source_generation(tmp_path):
    _seed(tmp_path)
    assert _meta(tmp_path, 2024, "source_generation") == "1"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(html="<p>v2</p>"), [],
                          [_resource_rec()])
        assert store.source_generation() == 2
        assert store.published_generation() == 0
    assert _meta(tmp_path, 2024, "source_generation") == "2"


def test_record_resource_result_retry_only_does_not_bump(tmp_path):
    # review12 §7/§8.35: a still-failed retry leaves the book
    # byte-identical, so the generation must not move.
    pid = _seed(tmp_path, resources=[
        dict(_resource_rec(), status="retryable_failed",
             data=None, error="HTTP 503")])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
        lj_archiver.record_resource_result(
            store, pid, 1, status="retryable_failed",
            error="HTTP 503 again", attempts=2, kind="transient",
            next_retry_at="2030-01-01T00:00:00+00:00")
        assert store.source_generation() == gen
        rows = _post_resources(tmp_path, pid)
        assert rows[0]["attempt_count"] == 2
        assert rows[0]["kind"] == "transient"
        # A failed -> failed status change packages nothing: no bump.
        lj_archiver.record_resource_result(
            store, pid, 1, status="skipped", error="gone")
        assert store.source_generation() == gen
        # A recovered hash IS book-visible: it bumps again.
        gen = store.source_generation()
        lj_archiver.record_resource_result(
            store, pid, 1, sha256="a" * 64, status="downloaded",
            error="", relative_path=f"styles/{'a' * 64}.css",
            mime_type="text/css", size_bytes=len(CSS_BYTES))
        assert store.source_generation() == gen + 1


def test_corrupt_generation_metadata_fails_closed(tmp_path):
    # #21: a corrupt counter aborts the resource write and rolls the
    # whole mutation back; the value stays unreadable afterwards.
    pid = _seed(tmp_path)
    _tamper(tmp_path, 2024, "source_generation", "bogus")
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        with pytest.raises(ValueError):
            store.upsert_post(_entry(), [], [_resource_rec()])
    assert _post_resources(tmp_path, pid) == []
    assert _meta(tmp_path, 2024, "source_generation") == "bogus"


def test_promote_with_resources_bumps_once(tmp_path):
    pid = _seed(tmp_path, resources=[_resource_rec()])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "NEW-FP", "2024-02-02T00:00:00+00:00",
            resources=[_resource_rec()]) is True
        assert store.source_generation() == gen  # pending: no bump
        assert store.promote_pending_revision(pid) is True
        assert store.source_generation() == gen + 1


# --- build path ---------------------------------------------------------

def test_build_reads_persisted_resources_without_breaking(tmp_path):
    # review12 §8.31: packaging captured stylesheets as book items is
    # a follow-up milestone; until then the build must ignore them
    # safely (and report them) whether present or absent.
    pid = _seed(tmp_path, resources=[
        _resource_rec(), _resource_rec(2, body=FONT_BYTES, role="font",
                                       url=FONT_URL)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report
    assert report["resources_embedded"] == 2
    assert report["resources_unavailable"] == 0
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as ro:
        assert ro.get_post(pid)["resources"][0]["status"] == "downloaded"
    # The same book without any captured resource.
    empty = _seed(tmp_path, url=URL2, title="Second",
                  date="2024-02-02 11:00", html="<p>none</p>")
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid, empty])
    assert report["status"] == "SUCCESS", report
    assert report["resources_embedded"] == 2
    assert report["resources_unavailable"] == 0


def test_build_counts_unavailable_resources(tmp_path):
    pid = _seed(tmp_path, resources=[
        dict(_resource_rec(1), status="retryable_failed", data=None,
             error="HTTP 503")])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report
    assert report["resources_embedded"] == 0
    assert report["resources_unavailable"] == 1


def test_verify_post_detects_a_corrupt_resource_file(tmp_path):
    pid = _seed(tmp_path, resources=[_resource_rec()])
    stored = (lj_archiver.epub_styles_dir(tmp_path, 2024)
              / hashlib.sha256(CSS_BYTES).hexdigest())
    stored = stored.with_name(stored.name + ".css")
    assert stored.is_file()
    stored.write_bytes(b"tampered bytes of the same length!")
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        ok, reason = store.verify_post(pid)
    assert ok is False
    assert "resource hash mismatch" in reason


def test_missing_resource_file_is_reported_not_fatal(tmp_path):
    pid = _seed(tmp_path, resources=[
        _resource_rec(1),
        _resource_rec(2, body=FONT_BYTES, role="font", url=FONT_URL)])
    stored = (lj_archiver.epub_styles_dir(tmp_path, 2024)
              / hashlib.sha256(CSS_BYTES).hexdigest())
    stored.with_name(stored.name + ".css").unlink()
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        ok, reason = store.verify_post(pid)
    assert ok is False
    assert "resource file missing" in reason
    # A failed row never invalidates the post either.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(
            _entry(), [],
            [dict(_resource_rec(1), status="retryable_failed",
                  data=None, error="nope"),
                 _resource_rec(2, body=FONT_BYTES, role="font",
                               url=FONT_URL)])
        assert store.verify_post(pid)[0] is True
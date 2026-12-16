"""Fail-closed source_generation bumps (review12 §3, issue #21).

meta['source_generation'] counts every book-visible mutation of the
published (main) book content and is bumped in the caller's own write
transaction. The counter must be derived from a strict read of the
stored value: a missing row starts from 0, but a present-but-corrupt
value ('bogus', negative, ...) must abort the caller's transaction
instead of being silently coerced to 0 by ``CAST(value AS INTEGER)``,
which would reset the counter and fake "nothing changed".

The tests pin:
- valid missing-meta stores bump 1, 2, 3 ... and store plain decimals
  (one bump per book-visible change: an identical re-upsert is not
  one, review12 §4);
- a corrupt value makes every book-visible mutation
  (``upsert_post``, ``promote_pending_revision``, the bumping branch of
  ``record_image_result``, ``rewrite_post_image_src``) raise, roll the
  whole mutation back (post, images and meta untouched) and still read
  as corrupt afterwards;
- retry-only image updates, metadata-only re-upserts and unrelated
  metadata writes keep their no-bump behaviour;
- ``build_year_epub`` publishes nothing from corrupt metadata;
- ``sqlite3.Error`` propagates out of the helper.
"""

import sqlite3

import pytest

import lj_archiver

URL1 = "https://alice.livejournal.com/2024/01/01/1.html"
URL2 = "https://alice.livejournal.com/2024/02/02/2.html"


def _entry(url=URL1, title="First", date="2024-01-01 10:00",
           html="<p>hi</p>"):
    return {"url": url, "title": title, "date": date, "html": html}


def _img(ordinal=1, data=None, status="retryable_failed",
         url="https://example.com/a.jpg", name="2024-01-01-1.jpg"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": status, "data": data,
            "error": "" if status == "downloaded" else "HTTP 503",
            "attempts": 1 if status == "downloaded" else 3}


def _db(tmp_path, year=2024):
    return str(lj_archiver.epub_db_path(tmp_path, year))


def _meta(tmp_path, year, key):
    """Raw meta value (None when the row is absent)."""
    conn = sqlite3.connect(_db(tmp_path, year))
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def _tamper(tmp_path, year, key, value):
    """Write one meta row directly, bypassing the store API."""
    conn = sqlite3.connect(_db(tmp_path, year))
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value))
        conn.commit()
    finally:
        conn.close()


class _Result:
    """Stand-in for a sqlite3 cursor."""

    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    """Minimal sqlite3.Connection stand-in for the bump unit tests.

    ``value`` is what the generation SELECT returns; a select error is
    raised for every read and a write error for every other statement,
    so both the strict read and the write reach of the helper are
    covered.
    """

    def __init__(self, value="3", read_error=None, write_error=None):
        self.value = value
        self.read_error = read_error
        self.write_error = write_error
        self.calls = []
        self.writes = []

    def execute(self, sql, params=()):
        self.calls.append(" ".join(sql.split()))
        self.writes.append((self.calls[-1], tuple(params)))
        if "SELECT" in sql:
            if self.read_error is not None:
                raise self.read_error
            return _Result(None if self.value is None else (self.value,))
        if self.write_error is not None:
            raise self.write_error
        return _Result(None)


def _bump(conn):
    return lj_archiver.YearEpubStore._bump_source_generation(conn)


# --- valid metadata: missing row starts at zero ------------------------


def test_fresh_store_bumps_from_missing_meta(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.source_generation() == 0
        assert _meta(tmp_path, 2024, "source_generation") is None
        store.upsert_post(_entry(), [_img(1)])
        assert store.source_generation() == 1
        # Plain decimal text, not a CAST-derived string.
        assert _meta(tmp_path, 2024, "source_generation") == "1"
        # review12 §4: an identical re-upsert is not a book change.
        store.upsert_post(_entry(), [_img(1)])
        assert store.source_generation() == 1
        store.upsert_post(
            _entry(url=URL2, title="Second",
                   date="2024-02-02 11:00"), [])
        assert store.source_generation() == 2
        assert _meta(tmp_path, 2024, "source_generation") == "2"
        # A changed post title IS a book change.
        store.upsert_post(_entry(title="Renamed"), [_img(1)])
        assert store.source_generation() == 3
        assert _meta(tmp_path, 2024, "source_generation") == "3"
        # published_generation is only written by mark_published().
        assert store.published_generation() == 0


def test_bump_starts_at_zero_when_row_deleted(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [])
    assert _meta(tmp_path, 2024, "source_generation") == "1"
    conn = sqlite3.connect(_db(tmp_path, 2024))
    try:
        conn.execute(
            "DELETE FROM meta WHERE key = 'source_generation'")
        conn.commit()
    finally:
        conn.close()
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        # A book-visible change: the missing row starts from zero.
        store.upsert_post(_entry(html="<p>edited</p>"), [])
        assert store.source_generation() == 1
    assert _meta(tmp_path, 2024, "source_generation") == "1"


def test_bump_rejects_sql_cast_of_valid_value(tmp_path):
    """The helper must never emit CAST(value AS INTEGER)."""
    conn = _FakeConn(value="41")
    _bump(conn)
    write = conn.calls[-1]
    assert "CAST" not in write.upper()
    assert "ON CONFLICT" in write
    assert conn.calls[0].startswith("SELECT")


# --- corrupt metadata: mutations fail closed ---------------------------


def test_upsert_post_fails_closed_on_corrupt_generation(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(html="<p>original</p>"), [_img(1)])
        assert store.source_generation() == 1
    _tamper(tmp_path, 2024, "source_generation", "bogus")

    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        with pytest.raises(ValueError, match="invalid generation "
                                             "metadata"):
            store.upsert_post(
                _entry(html="<p>replaced</p>"),
                [_img(1, status="unavailable", data=None,
                      url="https://example.com/b.jpg")])
        # The caller's transaction rolled the mutation back.
        post = store.get_post(pid)
        assert post["html"] == "<p>original</p>"
        assert len(post["images"]) == 1
        assert post["images"][0]["status"] == "retryable_failed"
        assert post["images"][0]["image_sha256"] is None
        # ... and the corrupt byte survived untouched.
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
        with pytest.raises(ValueError):
            store.source_generation()
    finally:
        store.close()


def test_failed_upsert_leaves_no_new_post_or_images(tmp_path):
    # Create the year database first, then corrupt its generation.
    with lj_archiver.YearEpubStore(tmp_path, 2024):
        pass
    _tamper(tmp_path, 2024, "source_generation", "bogus")
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        with pytest.raises(ValueError):
            store.upsert_post(_entry(title="Never", html="<p>new</p>"),
                              [_img(1)])
        assert store.get_post(URL1) is None
        assert store.get_post("Never") is None
        conn = store._conn
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0
        assert (conn.execute("SELECT COUNT(*) FROM post_images")
                .fetchone()[0] == 0)
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
    finally:
        store.close()


def test_upsert_post_fails_closed_on_negative_generation(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [])
    _tamper(tmp_path, 2024, "source_generation", "-2")
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        with pytest.raises(ValueError, match="negative generation"):
            store.upsert_post(_entry(html="<p>changed</p>"), [])
        assert _meta(tmp_path, 2024, "source_generation") == "-2"
        assert store.get_post(URL1)["html"] == "<p>hi</p>"
    finally:
        store.close()


def test_promote_pending_revision_fails_closed(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(html="<p>main</p>"), [])
        assert store.upsert_pending_revision(
            pid, "<p>pending</p>", "fp2",
            "2024-01-02T00:00:00+00:00") is True
    _tamper(tmp_path, 2024, "source_generation", "bogus")

    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        with pytest.raises(ValueError, match="invalid generation "
                                             "metadata"):
            store.promote_pending_revision(pid)
        # Nothing promoted, nothing cleared, meta untouched.
        assert store.get_post(pid)["html"] == "<p>main</p>"
        pending = store.get_pending_revision(pid)
        assert pending is not None
        assert pending["html"] == "<p>pending</p>"
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
    finally:
        store.close()


def test_record_image_result_fails_closed_when_bumping(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(html='<p>x <img src="https://example.com/a.jpg"></p>'),
            [_img(1)])
        info = store.store_image_bytes(
            b"RECOVERED", "x.jpg", "https://example.com/a.jpg")
    _tamper(tmp_path, 2024, "source_generation", "bogus")

    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        with pytest.raises(ValueError, match="invalid generation "
                                             "metadata"):
            store.record_image_result(
                pid, 1, info["sha256"], "downloaded", "", 2,
                info["mime_type"], info["size_bytes"],
                info["relative_path"])
        # The book-visible image row was rolled back too.
        row = store.get_post(pid)["images"][0]
        assert row["status"] == "retryable_failed"
        assert row["image_sha256"] is None
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
    finally:
        store.close()


def test_record_image_result_retry_only_still_does_not_bump(tmp_path):
    """A still-failed retry changes no book-visible state: it must not
    touch the (corrupt) generation at all, so no failure is raised."""
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(html='<p>x <img src="https://example.com/a.jpg"></p>'),
            [_img(1)])
    _tamper(tmp_path, 2024, "source_generation", "bogus")
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        store.record_image_result(
            pid, 1, None, "retryable_failed", "HTTP 503", 2)
        row = store.get_post(pid)["images"][0]
        assert row["status"] == "retryable_failed"
        assert row["attempt_count"] == 2
        assert row["last_error"] == "HTTP 503"
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
    finally:
        store.close()


def test_rewrite_post_image_src_fails_closed(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(html='<p>x <img src="https://example.com/a.jpg"></p>'),
            [_img(1)])
        info = store.store_image_bytes(
            b"REWRITTEN", "y.jpg", "https://example.com/a.jpg")
    _tamper(tmp_path, 2024, "source_generation", "bogus")

    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        with pytest.raises(ValueError, match="invalid generation "
                                             "metadata"):
            store.rewrite_post_image_src(
                pid, "https://example.com/a.jpg", info["relative_path"])
        assert store.get_post(pid)["html"] == (
            '<p>x <img src="https://example.com/a.jpg"></p>')
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
    finally:
        store.close()


def test_no_bump_paths_leave_valid_generation_alone(tmp_path):
    """Regression: writes that are not book-visible still do not bump."""
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(html="<p>main</p>"), [])
        assert store.source_generation() == 1
        store.upsert_pending_revision(
            pid, "<p>pending</p>", "fp2",
            "2024-01-02T00:00:00+00:00")
        assert store.source_generation() == 1
        store.clear_pending_revision(pid)
        assert store.source_generation() == 1
        # A metadata-only re-upsert (image_records=None) preserves the
        # existing rows AND leaves the book-visible output identical,
        # so review12 §4 keeps the generation where it was.
        store.upsert_post(_entry(html="<p>main</p>"), None,
                          comments_status="partial")
        assert store.source_generation() == 1
        assert store.get_post(pid)["comments_status"] == "partial"
        # A real book change still advances it.
        store.upsert_post(_entry(html="<p>main v2</p>"), None)
        assert store.source_generation() == 2


# --- publication must not happen from corrupt state --------------------


def test_build_year_epub_fails_on_corrupt_generation(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [])
        assert store.source_generation() == 1
    _tamper(tmp_path, 2024, "source_generation", "bogus")

    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "FAILED"
    assert "source_generation" in str(report["error"])
    assert report["published_generation"] == 0
    assert not lj_archiver.epub_book_path(tmp_path, "alice", 2024).exists()
    leftovers = list(
        lj_archiver.epub_book_path(tmp_path, "alice", 2024).parent.glob(
            f".{lj_archiver.epub_book_path(tmp_path, 'alice', 2024).name}"
            ".tmp.*"))
    assert leftovers == []
    # Nothing was marked published and the corruption is still visible.
    assert _meta(tmp_path, 2024, "published_generation") is None
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as ro:
        with pytest.raises(ValueError):
            ro.source_generation()
        assert ro.published_generation() == 0


# --- the helper itself -------------------------------------------------


def test_bump_helper_missing_row_writes_one():
    conn = _FakeConn(value=None)
    _bump(conn)
    assert conn.calls[0].startswith("SELECT value FROM meta")
    assert "ON CONFLICT" in conn.calls[-1]
    assert "CAST" not in conn.calls[-1].upper()


def test_bump_helper_increments_plain_decimal():
    conn = _FakeConn(value="41")
    _bump(conn)
    assert "CAST" not in " ".join(conn.calls).upper()
    assert conn.writes[-1] == (
        "INSERT INTO meta(key, value) VALUES ('source_generation', ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("42",))


def test_bump_helper_rejects_corrupt_value():
    for bad in ("bogus", "", "1.5", " 12x"):
        conn = _FakeConn(value=bad)
        with pytest.raises(ValueError, match="invalid generation "
                                             "metadata"):
            _bump(conn)
    conn = _FakeConn(value="-1")
    with pytest.raises(ValueError, match="negative generation metadata"):
        _bump(conn)


def test_bump_helper_propagates_sqlite_errors():
    read = _FakeConn(
        read_error=sqlite3.OperationalError("database is locked"))
    with pytest.raises(sqlite3.Error):
        _bump(read)
    write = _FakeConn(
        write_error=sqlite3.OperationalError("disk I/O error"))
    with pytest.raises(sqlite3.Error):
        _bump(write)
    assert write.calls[-1].startswith("INSERT INTO meta")
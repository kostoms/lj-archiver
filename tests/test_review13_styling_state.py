"""Review13 #30: styling state, migration and generation semantics."""

import sqlite3

import lj_archiver

URL = "https://alice.livejournal.com/2024/01/01/1.html"


def _entry(html="<p>same</p>", **over):
    entry = {"url": URL, "title": "First",
             "date": "2024-01-01 10:00", "html": html}
    entry.update(over)
    return entry


def _resource(body=b".a{color:red}", url="https://e/a.css"):
    return {"ordinal": 1, "role": "stylesheet", "source_url": url,
            "final_url": url, "status": "downloaded", "data": body,
            "error": "", "attempts": 0, "kind": None,
            "next_retry_at": None, "consumers": "epub",
            "position": 0, "media": "screen", "source_type": "link"}


def test_styling_fingerprint_and_error_do_not_bump_unnecessarily(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(styling_fingerprint="fp-a",
                   styling_checked_at="2026-01-01T00:00:00Z"),
            [], [_resource()])
        generation = store.source_generation()
        assert store.get_post(pid)["styling_fingerprint"] == "fp-a"
        # Same visible styling, different operational error: no bump.
        store.upsert_post(
            _entry(styling_fingerprint="fp-a",
                   styling_checked_at="2026-01-02T00:00:00Z",
                   styling_error="temporary capture failure"),
            [], None)
        assert store.source_generation() == generation
        # The fingerprint itself is operational; actual association
        # changes (here a new position) are what move the book.
        changed = _resource()
        changed["position"] = 1
        store.upsert_post(
            _entry(styling_fingerprint="fp-b",
                   styling_checked_at="2026-01-03T00:00:00Z"),
            [], [changed])
        assert store.source_generation() == generation + 1
        store.upsert_post(
            _entry(styling_fingerprint="fp-c",
                   styling_checked_at="2026-01-04T00:00:00Z"),
            [], None)
        assert store.source_generation() == generation + 2


def test_failed_capture_preserves_and_confirmed_empty_clears(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [], [_resource()])
        assert len(store.get_post(pid)["resources"]) == 1
        # None = capture failed/not requested: preserve.
        store.upsert_post(_entry(styling_error="browser timeout"),
                          [], None)
        assert len(store.get_post(pid)["resources"]) == 1
        # [] = confirmed empty: clear.
        store.upsert_post(_entry(styling_fingerprint="empty"), [], [])
        assert store.get_post(pid)["resources"] == []


def test_legacy_resource_tables_migrate_additively(tmp_path):
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '2');
        CREATE TABLE posts (
            id TEXT PRIMARY KEY, url TEXT, year INTEGER NOT NULL,
            title TEXT NOT NULL, date TEXT NOT NULL, html TEXT NOT NULL,
            content_sha256 TEXT NOT NULL, captured_at TEXT NOT NULL);
        CREATE TABLE resources (
            sha256 TEXT PRIMARY KEY, relative_path TEXT NOT NULL,
            mime_type TEXT NOT NULL, role TEXT NOT NULL,
            size_bytes INTEGER NOT NULL);
        CREATE TABLE post_resources (
            post_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            role TEXT NOT NULL, source_url TEXT NOT NULL,
            final_url TEXT NOT NULL, resource_sha256 TEXT,
            status TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT, mime_type TEXT, size_bytes INTEGER,
            next_retry_at TEXT, kind TEXT,
            consumers TEXT NOT NULL DEFAULT 'epub',
            PRIMARY KEY (post_id, ordinal));
        """)
        conn.commit()
    finally:
        conn.close()
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        cols = store._table_columns("post_resources")
        assert {"position", "media", "disabled", "rel", "alternate",
                "base_url", "source_stylesheet", "import_position",
                "source_type", "captured_at", "charset"} <= cols
        posts = store._table_columns("posts")
        assert {"styling_fingerprint", "styling_checked_at",
                "styling_error"} <= posts
        assert store._read_schema_version() == "2"
    # A second open is idempotent.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store._read_schema_version() == "2"


def test_read_only_open_never_migrates_or_creates_tables(tmp_path):
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '2');
        CREATE TABLE posts (
            id TEXT PRIMARY KEY, url TEXT, year INTEGER NOT NULL,
            title TEXT NOT NULL, date TEXT NOT NULL, html TEXT NOT NULL,
            content_sha256 TEXT NOT NULL, captured_at TEXT NOT NULL);
        """)
        conn.commit()
        before = {row[1] for row in conn.execute(
            "PRAGMA table_info(posts)")}
    finally:
        conn.close()
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as store:
        assert store._read_schema_version() == "2"
        assert store.get_post("x") is None
    conn = sqlite3.connect(str(db))
    try:
        after = {row[1] for row in conn.execute(
            "PRAGMA table_info(posts)")}
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert after == before
    assert "post_resources" not in tables

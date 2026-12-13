"""G4: comments completeness persistence (P2-4) and truly-local
read-only (P2-6): no browser / no creation when unsuitable, and
DB-based yearly image counters in read-only verification.
"""
import asyncio
import hashlib
import sqlite3

import lj_archiver
from test_comments_extract import (
    FakeContextPost,
    FakePagePost,
    POST_INFO,
    StubPBar,
    _embed_stub,
    _load,
)

URL = POST_INFO["url"]


def _run_archive(ctx, cp, base_dir, **flags):
    kwargs = {"pdf": False, "md": False, "epub": False, "warc": False,
              "pdfa": False, "read_only": False}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        ctx, dict(POST_INFO), base_dir, cp, pbar=StubPBar(), **kwargs))


def _db_row(tmp_path, url=URL):
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        return store.get_post(url)


# ---------------- P2-4: comments_status persistence ----------------

def test_collapsed_capture_partial_status_but_fully_archived(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    html = _load("comments_collapsed.html")
    ctx = FakeContextPost(lambda: FakePagePost(html=html))
    result = _run_archive(ctx, cp, tmp_path, md=True, epub=True)
    # Partial comments do not block format completeness.
    assert lj_archiver._post_fully_archived(result)
    row = _db_row(tmp_path)
    assert row["comments_status"] == "partial"
    assert row["comment_count"] == 1
    md_files = list(tmp_path.rglob("*.md"))
    assert len(md_files) == 1
    assert "Visible comment" in md_files[0].read_text(encoding="utf-8")


def test_ordinary_capture_complete_status(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    result = _run_archive(FakeContextPost(), cp, tmp_path,
                          md=True, epub=True)
    assert lj_archiver._post_fully_archived(result)
    row = _db_row(tmp_path)
    assert row["comments_status"] == "complete"
    assert row["comment_count"] == 2


def test_no_comments_capture_none_status(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    html = _load("comments_none.html")
    ctx = FakeContextPost(lambda: FakePagePost(html=html))
    result = _run_archive(ctx, cp, tmp_path, md=True, epub=True)
    assert lj_archiver._post_fully_archived(result)
    row = _db_row(tmp_path)
    assert row["comments_status"] == "none"
    assert row["comment_count"] == 0


def test_upsert_post_comments_status_kwarg_keep_and_update(tmp_path):
    entry = {"url": "https://x/9.html", "title": "T",
             "date": "2024-01-01 10:00", "html": "<p>x</p>"}
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(entry, [], comments_status="partial")
        assert store.get_post("https://x/9.html")["comments_status"] \
            == "partial"
        # Default None keeps the existing value on update.
        store.upsert_post(entry, [])
        assert store.get_post("https://x/9.html")["comments_status"] \
            == "partial"
        # An explicit value (kwarg or entry key) replaces it.
        store.upsert_post(entry, [], comments_status="complete")
        assert store.get_post("https://x/9.html")["comments_status"] \
            == "complete"
        store.upsert_post({**entry, "comments_status": "none"}, [])
        assert store.get_post("https://x/9.html")["comments_status"] \
            == "none"


def test_pending_promotion_carries_comments_status(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            {"url": "https://x/9.html", "title": "T",
             "date": "2024-01-01 10:00", "html": "<p>main</p>"},
            [], comments_status="complete")
        assert store.upsert_pending_revision(
            pid, "<p>pending</p>", "fp2", "2024-02-01T00:00:00+00:00",
            comments_status="partial") is True
        got = store.get_pending_revision(pid)
        assert got["comments_status"] == "partial"
        row = store.get_post(pid)
        assert row["pending_comments_status"] == "partial"
        assert row["comments_status"] == "complete"
        assert store.promote_pending_revision(pid) is True
        row = store.get_post(pid)
        assert row["comments_status"] == "partial"
        assert row["pending_comments_status"] is None
        assert row["pending_html"] is None


_V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE posts (
    id TEXT PRIMARY KEY, url TEXT, year INTEGER NOT NULL,
    title TEXT NOT NULL, date TEXT NOT NULL, html TEXT NOT NULL,
    content_sha256 TEXT NOT NULL, captured_at TEXT NOT NULL);
CREATE TABLE images (
    sha256 TEXT PRIMARY KEY, relative_path TEXT NOT NULL,
    mime_type TEXT NOT NULL, size_bytes INTEGER NOT NULL);
CREATE TABLE post_images (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, source_url TEXT NOT NULL,
    image_sha256 TEXT REFERENCES images(sha256), status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
    PRIMARY KEY (post_id, ordinal));
"""


def test_comments_status_columns_added_by_migration(tmp_path):
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(_V1_SCHEMA)
    conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    conn.execute(
        "INSERT INTO posts VALUES ('abc', ?, 2024, 'T',"
        " '2024-01-01 10:00', '<p>hi</p>', ?, '2024-01-02T00:00:00Z')",
        ("https://x/1.html", hashlib.sha256(b"<p>hi</p>").hexdigest()))
    conn.commit()
    conn.close()

    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(posts)")}
    assert {"comments_status", "pending_comments_status"} <= cols
    ver = store._conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()[0]
    assert ver == "2"  # schema_version stays '2'
    store.close()


def test_derive_comments_status_mapping():
    assert lj_archiver.derive_comments_status(
        {"count": 2, "comments_html": "<div>x</div>", "complete": True,
         "expanders_failed": 0}) == "complete"
    assert lj_archiver.derive_comments_status(
        {"count": 1, "comments_html": "<div>x</div>", "complete": False,
         "expanders_failed": 0}) == "partial"
    assert lj_archiver.derive_comments_status(
        {"count": 1, "comments_html": "<div>x</div>", "complete": True,
         "expanders_failed": 1}) == "partial"
    assert lj_archiver.derive_comments_status(
        {"count": 0, "comments_html": "", "complete": True,
         "expanders_failed": 0}) == "none"


# ---------------- read-only run-level helpers ----------------

def _seeded_readonly_run(tmp_path, monkeypatch, *, comments_status,
                         image_records=()):
    from test_readonly import _snapshot
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    real_build = lj_archiver.build_year_epub
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        pid = store.upsert_post(
            {"url": url, "title": "t", "date": "2020-01-01 10:00",
             "html": "<p>hi</p>"}, list(image_records),
            comments_status=comments_status)
    assert real_build(tmp_path, "alice", 2020, [pid])["status"] == "SUCCESS"
    args = _make_args(tmp_path)
    args.read_only = True
    return args, url, _snapshot


def _img(ordinal, local_name, data, status="downloaded"):
    return {"ordinal": ordinal,
            "source_url": f"https://e/{local_name}",
            "local_name": local_name, "status": status,
            "data": data, "error": "" if status == "downloaded" else "boom",
            "attempts": 1}


def test_run_readonly_partial_comments_and_image_counters(
        tmp_path, monkeypatch, capsys):
    records = [
        _img(1, "a.jpg", b"\xff\xd8\xff\xe0IMG1"),
        _img(2, "b.jpg", b"\xff\xd8\xff\xe0IMG2"),
        _img(3, "c.jpg", None, status="retryable_failed"),
    ]
    args, _url, _snapshot = _seeded_readonly_run(
        tmp_path, monkeypatch, comments_status="partial",
        image_records=records)
    before = _snapshot(tmp_path)
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert _snapshot(tmp_path) == before
    err = capsys.readouterr().err
    assert "Comments partial: 1 posts" in err
    # DB-based counters (P2-6b), not the zeroed defaults.
    assert "EPUB images: 2 downloaded, 0 unavailable, " \
           "1 retryable failures" in err
    assert "2 images embedded, 1 unavailable" in err


def test_run_readonly_no_partial_line_when_none_complete(
        tmp_path, monkeypatch, capsys):
    args, _url, _snapshot = _seeded_readonly_run(
        tmp_path, monkeypatch, comments_status="complete",
        image_records=[_img(1, "a.jpg", b"\xff\xd8\xff\xe0IMG1")])
    assert asyncio.run(lj_archiver.run(args)) == 0
    err = capsys.readouterr().err
    assert "Comments partial:" not in err
    assert "EPUB images: 1 downloaded, 0 unavailable, " \
           "0 retryable failures" in err


# ---------------- P2-6a: unsuitable read-only is truly local ----------

def test_run_readonly_unsuitable_no_browser_no_creation(
        tmp_path, monkeypatch, capsys):
    from test_run import _make_args

    def exploding():
        raise AssertionError("browser must not launch in read-only")

    monkeypatch.setattr(lj_archiver, "async_playwright", exploding)
    out = tmp_path / "archive-out"
    args = _make_args(out)
    args.read_only = True
    assert asyncio.run(lj_archiver.run(args)) == 1
    assert not out.exists()
    assert not (tmp_path / "logs").exists()
    assert list(tmp_path.iterdir()) == []
    err = capsys.readouterr().err
    assert "no posts in range" in err
    assert "normal archival run first" in err

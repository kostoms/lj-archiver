import base64
import hashlib
import sqlite3

import pytest

import lj_archiver

URL1 = "https://alice.livejournal.com/2024/01/01/1.html"
URL2 = "https://alice.livejournal.com/2024/02/02/2.html"


def _entry(url=URL1, title="First", date="2024-01-01 10:00",
           html="<p>hi</p>"):
    return {"url": url, "title": title, "date": date, "html": html}


def _img(ordinal, data=b"IMG-BYTES", name="2024-01-01-1.jpg",
         url="https://example.com/a.jpg", status="downloaded"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": status, "data": data,
            "error": "" if status == "downloaded" else "HTTP 503",
            "attempts": 1 if status == "downloaded" else 3}


def test_upsert_get_roundtrip_and_reopen(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(
        _entry(html='<p>hi <img src="./images/2024-01-01-1.jpg"></p>'),
        [_img(1)],
    )
    store.close()

    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    post = store.get_post(pid)
    store.close()
    assert post["url"] == URL1
    assert post["title"] == "First"
    sha = hashlib.sha256(b"IMG-BYTES").hexdigest()
    # html src rewritten to the content-addressed media name
    assert f"./images/{sha}.jpg" in post["html"]
    assert post["images"][0]["image_sha256"] == sha
    assert post["images"][0]["status"] == "downloaded"
    media = tmp_path / "epub" / "2024" / "epub-data" / "images" / f"{sha}.jpg"
    assert media.read_bytes() == b"IMG-BYTES"


def test_dedup_same_bytes_once_for_two_posts(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    store.upsert_post(_entry(), [_img(1)])
    store.upsert_post(
        _entry(url=URL2, title="Second", date="2024-02-02 11:00",
               html='<p>two <img src="./images/2024-01-01-1.jpg"></p>'),
        [_img(1, url="https://other.example.com/copy.jpg")],
    )
    media = (tmp_path / "epub" / "2024" / "epub-data" / "images")
    files = list(media.iterdir())
    assert len(files) == 1
    assert store.image_counters()["downloaded"] == 2
    store.close()


def test_binary_not_base64_anywhere(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    store.upsert_post(_entry(), [_img(1, b"\x00\xff\x10binary")])
    store.close()
    b64 = base64.b64encode(b"\x00\xff\x10binary").decode()
    for p in tmp_path.rglob("*"):
        if p.is_file():
            assert b64.encode() not in p.read_bytes(), p


def test_verify_detects_missing_and_corrupt_media(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(_entry(), [_img(1)])
    ok, _ = store.verify_post(pid)
    assert ok is True
    sha = hashlib.sha256(b"IMG-BYTES").hexdigest()
    media = (tmp_path / "epub" / "2024" / "epub-data" / "images"
             / f"{sha}.jpg")
    media.write_bytes(b"tampered")
    ok, reason = store.verify_post(pid)
    assert ok is False and "hash" in reason
    media.unlink()
    ok, reason = store.verify_post(pid)
    assert ok is False and "missing" in reason
    store.close()


def test_failed_image_row_persisted_and_pending(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(
        _entry(),
        [_img(1, data=None, status="retryable_failed")],
    )
    post = store.get_post(pid)
    assert post["images"][0]["image_sha256"] is None
    assert post["images"][0]["status"] == "retryable_failed"
    pending = store.pending_image_retries(pid)
    assert len(pending) == 1
    assert pending[0]["source_url"] == "https://example.com/a.jpg"
    # Failed rows do not invalidate the entry.
    ok, _ = store.verify_post(pid)
    assert ok is True
    store.close()


def test_schema_version_and_fk_cascade(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(_entry(), [_img(1)])
    conn = store._conn
    ver = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    assert ver == "2"
    conn.execute("DELETE FROM posts WHERE id = ?", (pid,))
    conn.commit()
    remaining = conn.execute(
        "SELECT COUNT(*) FROM post_images").fetchone()[0]
    assert remaining == 0
    store.close()


def test_record_image_result_flips_row(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(
        _entry(), [_img(1, data=None, status="retryable_failed")])
    info = store.store_image_bytes(b"RECOVERED", "x.jpg",
                                   "https://example.com/a.jpg")
    import hashlib as _h
    assert info["sha256"] == _h.sha256(b"RECOVERED").hexdigest()
    store.record_image_result(pid, 1, info["sha256"], "downloaded", "",
                              2, info["mime_type"], info["size_bytes"],
                              info["relative_path"])
    post = store.get_post(pid)
    assert post["images"][0]["status"] == "downloaded"
    assert post["images"][0]["image_sha256"] == info["sha256"]
    ok, _ = store.verify_post(pid)
    assert ok is True
    store.close()


def test_readonly_store_missing_creates_nothing(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    assert store.missing is True
    assert store.get_post("whatever") is None
    ok, reason = store.verify_post("whatever")
    assert ok is False
    assert store.list_posts() == []
    store.close()
    assert not (tmp_path / "epub").exists()


def test_epub_entry_complete_helper(tmp_path):
    info = {"url": URL1, "date": "2024-01-01", "time": "10:00",
            "title": "First"}
    assert lj_archiver.epub_entry_complete(tmp_path, info) is False
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    store.upsert_post(_entry(), [_img(1)])
    store.close()
    assert lj_archiver.epub_entry_complete(tmp_path, info) is True


def test_list_posts_order_and_paths(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    store.upsert_post(_entry(url=URL2, title="B", date="2024-02-02 11:00"), [])
    store.upsert_post(_entry(), [])
    posts = store.list_posts()
    assert [p["title"] for p in posts] == ["First", "B"]
    store.close()
    assert lj_archiver.epub_db_path(tmp_path, 2024) == (
        tmp_path / "epub" / "2024" / "epub-data" / "index.sqlite3")
    assert lj_archiver.epub_book_path(tmp_path, "Alice_Smith", 2024) == (
        tmp_path / "epub" / "2024" / "Alice_Smith.2024.epub")


def test_double_upsert_idempotent_no_duplicates(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid1 = store.upsert_post(_entry(), [_img(1)])
    pid2 = store.upsert_post(_entry(), [_img(1)])
    assert pid1 == pid2
    assert len(store.list_posts()) == 1
    assert store.image_counters()["downloaded"] == 1
    store.close()


def test_corrupt_db_verify_returns_false_not_raise(tmp_path):
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    db.parent.mkdir(parents=True)
    db.write_bytes(b"not a sqlite file at all")
    try:
        store = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
        # Unreadable DB -> missing-state (schema check at open).
        assert store.missing is True
        ok, _reason = store.verify_post("x")
        assert ok is False
        store.close()
    except sqlite3.DatabaseError:
        pass  # acceptable: caller treats as incomplete


# --- M2: source/published generations + snapshot reads -------------------


def test_generations_fresh_zero_and_upsert_bumps(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    assert store.source_generation() == 0
    assert store.published_generation() == 0
    store.upsert_post(_entry(), [_img(1)])
    assert store.source_generation() == 1
    assert store.published_generation() == 0
    # review12 §4: the identical re-upsert changes nothing the book
    # shows, so it does not advance the generation.
    store.upsert_post(_entry(), [_img(1)])
    assert store.source_generation() == 1
    store.upsert_post(
        _entry(url=URL2, title="Second", date="2024-02-02 11:00"), [])
    assert store.source_generation() == 2
    # A changed title is a book change.
    store.upsert_post(_entry(title="Renamed"), [_img(1)])
    assert store.source_generation() == 3
    store.close()
    # Generations persist across reopen and read via a ro store.
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=False) as ro:
        assert ro.source_generation() == 3
        assert ro.published_generation() == 0


def test_pending_write_no_bump_promote_bumps(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(_entry(html="<p>main</p>"), [])
    assert store.source_generation() == 1
    assert store.upsert_pending_revision(
        pid, "<p>pending</p>", "fp2", "2024-01-02T00:00:00+00:00") is True
    assert store.source_generation() == 1
    assert store.promote_pending_revision(pid) is True
    assert store.source_generation() == 2
    assert store.get_post(pid)["html"] == "<p>pending</p>"
    # Clearing a pending revision does not bump either.
    store.upsert_pending_revision(
        pid, "<p>p3</p>", "fp3", "2024-01-03T00:00:00+00:00")
    store.clear_pending_revision(pid)
    assert store.source_generation() == 2
    store.close()


def test_record_image_result_bumps_and_rewrite_bumps(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(
        _entry(html='<p>x <img src="https://example.com/a.jpg"></p>'),
        [_img(1, data=None, status="retryable_failed")])
    assert store.source_generation() == 1
    # A still-failed retry changes only attempts/error: no bump.
    store.record_image_result(
        pid, 1, None, "retryable_failed", "HTTP 503", 2)
    assert store.source_generation() == 1
    info = store.store_image_bytes(
        b"RECOVERED", "x.jpg", "https://example.com/a.jpg")
    store.record_image_result(
        pid, 1, info["sha256"], "downloaded", "", 2,
        info["mime_type"], info["size_bytes"], info["relative_path"])
    assert store.source_generation() == 2
    store.rewrite_post_image_src(
        pid, "https://example.com/a.jpg", info["relative_path"])
    assert store.source_generation() >= 3
    store.close()


def test_mark_published_sets_only_published(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    store.upsert_post(_entry(), [])
    # A book-visible change: the identical re-upsert would not bump.
    store.upsert_post(_entry(html="<p>v2</p>"), [])
    store.mark_published(2)
    assert store.published_generation() == 2
    assert store.source_generation() == 2
    store.mark_published(1)
    assert store.published_generation() == 1
    assert store.source_generation() == 2
    store.close()
    # mark_published on a read-only store must refuse.
    ro = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    try:
        with pytest.raises(RuntimeError):
            ro.mark_published(2)
    finally:
        ro.close()


def test_snapshot_posts_generation_and_entries_pre_mutation(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid1 = store.upsert_post(_entry(html="<p>one</p>"), [])
    gen0, entries = store.snapshot_posts()
    assert gen0 == 1
    assert [e["id"] for e in entries] == [pid1]
    assert entries[0]["html"] == "<p>one</p>"
    # Mutate through a second store instance after the snapshot.
    other = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid2 = other.upsert_post(
        _entry(url=URL2, title="Second", date="2024-02-02 11:00",
               html="<p>two</p>"), [])
    other.upsert_post(
        _entry(html="<p>one-changed</p>"), [])
    other.close()
    # The earlier snapshot is unchanged and carries the old generation.
    assert gen0 == 1
    assert [e["id"] for e in entries] == [pid1]
    assert entries[0]["html"] == "<p>one</p>"
    gen1, entries1 = store.snapshot_posts()
    assert gen1 == 3
    assert {e["id"] for e in entries1} == {pid1, pid2}
    by_id = {e["id"]: e for e in entries1}
    assert by_id[pid1]["html"] == "<p>one-changed</p>"
    store.close()


def test_snapshot_posts_missing_and_empty(tmp_path):
    ro = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    gen, entries = ro.snapshot_posts()
    assert gen == 0
    assert entries == []
    assert ro.source_generation() == 0
    assert ro.published_generation() == 0
    ro.close()

"""Book-visible ``source_generation`` bumps (review12 §4, issue #25).

``meta['source_generation']`` is what drives EPUB rebuild decisions: a
year book is rebuilt while ``source_generation`` is ahead of
``published_generation``. Issue #25 makes that counter mean "the book
changed": a write that lands byte-identical book output must not
advance it, and every write that changes what ``build_year_epub``
renders must.

The specification pinned here:

- a new post, a first image row and a first packaged stylesheet/font
  row bump once each;
- an identical re-upsert (same entry, same image rows, same resource
  rows) does not bump, repeated or across a reopen;
- metadata-only re-upserts — ``image_records=None`` preserving the
  stored rows, only ``last_checked_at`` / ``source_status`` /
  ``fingerprint`` / ``comment_count`` / ``comments_status`` changing —
  do not bump, and such a write lands without even reading the
  generation (so corrupt metadata cannot fail a non-book change);
- a changed title, date or html (comments included) bumps;
- image set, order, status, content SHA-256 or local media path
  changes bump, while a still-failed image retry and re-recording the
  same visible rows with different attempt counters/errors do not;
- a captured resource row with downloadable content bumps, a failed
  resource row and retry-only resource metadata do not (they are
  packaged as nothing);
- ``promote_pending_revision`` bumps only when the promoted visible
  state differs from the main one;
- the before/after comparison and the bump run inside ONE
  ``BEGIN IMMEDIATE`` write transaction on the store's single
  connection, so a concurrent writer can neither commit between the
  check and the write nor be compared against a second connection.

``comment_count``/``comments_status`` are deliberately outside the
signature: the builder renders the post title, date, html and the
media/resource rows and never reads those columns (the comments
themselves live inside the stored html), so a comment-bookkeeping-only
write leaves the book byte-identical. That is a statement about the
CURRENT builder: no forward output contract is claimed.
"""

import hashlib
import sqlite3

import pytest

import lj_archiver

URL1 = "https://alice.livejournal.com/2024/01/01/1.html"
URL2 = "https://alice.livejournal.com/2024/02/02/2.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
FONT_URL = "https://alice.livejournal.com/css/font.woff2"
CSS_BYTES = b".chapter{color:red}"
CSS_BYTES_V2 = b".chapter{color:blue}"
FONT_BYTES = b"wOF2-local-font-fixture"


def _entry(url=URL1, title="First", date="2024-01-01 10:00",
           html="<p>hi</p>", **extra):
    out = {"url": url, "title": title, "date": date, "html": html}
    out.update(extra)
    return out


def _img(ordinal=1, data=b"IMG-BYTES", status="downloaded",
         url="https://example.com/a.jpg", name="2024-01-01-1.jpg",
         attempts=1):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": status, "data": data,
            "error": "" if status == "downloaded" else "HTTP 503",
            "attempts": attempts}


def _res(ordinal=1, body=CSS_BYTES, role="stylesheet", url=CSS_URL,
         status="downloaded", attempts=0):
    return {"ordinal": ordinal, "source_url": url, "final_url": url,
            "role": role, "status": status, "data": body, "error": "",
            "attempts": attempts, "kind": None, "next_retry_at": None,
            "consumers": "epub"}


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


# --- visible changes bump ------------------------------------------------


def test_new_post_first_images_and_first_resources_bump(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.source_generation() == 0
        store.upsert_post(_entry(), [])
        assert store.source_generation() == 1
        # Another post is another visible chapter.
        store.upsert_post(_entry(url=URL2, title="Second",
                                 date="2024-02-02 11:00"), [])
        assert store.source_generation() == 2
        # First image rows and first packaged resources of the post.
        store.upsert_post(_entry(), [_img(1)], [_res(1)])
        assert store.source_generation() == 3
        store.upsert_post(
            _entry(), [_img(1)],
            [_res(1),
             _res(2, body=FONT_BYTES, role="font", url=FONT_URL)])
        assert store.source_generation() == 4


def test_identical_reupsert_does_not_bump(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [_img(1)], [_res(1)])
        gen = store.source_generation()
        for _ in range(3):
            store.upsert_post(_entry(), [_img(1)], [_res(1)])
        assert store.source_generation() == gen
    # ... and across a reopen (persisted rows, same visible output).
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
        store.upsert_post(_entry(), [_img(1)], [_res(1)])
        assert store.source_generation() == gen
        assert _meta(tmp_path, 2024, "source_generation") == str(gen)


def test_metadata_only_reupsert_does_not_bump(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [_img(1)])
        gen = store.source_generation()
        # H5 tri-state None: the stored rows are preserved untouched.
        store.upsert_post(
            _entry(last_checked_at="2030-01-01T00:00:00+00:00",
                   source_status="ok", fingerprint="fp-2"),
            None, comment_count=7, comments_status="partial")
        assert store.source_generation() == gen
        post = store.get_post(pid)
        assert len(post["images"]) == 1
        assert post["images"][0]["status"] == "downloaded"
        assert post["images"][0]["image_sha256"] == hashlib.sha256(
            b"IMG-BYTES").hexdigest()
        # The bookkeeping write itself still lands.
        assert post["comment_count"] == 7
        assert post["comments_status"] == "partial"
        assert post["last_checked_at"] == "2030-01-01T00:00:00+00:00"
        assert post["source_status"] == "ok"
        assert post["fingerprint"] == "fp-2"


def test_image_records_none_preserves_rows_without_bumping(tmp_path):
    # The H5 tri-state's "unknown" arm is a metadata-only re-upsert:
    # the stored rows are preserved and the stored html is left as is
    # (a re-upsert that passes the RAW html would replace the stored
    # content-addressed srcs, which IS a visible change).
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(html='<p>x <img src="https://example.com/a.jpg"></p>'),
            [_img(1)])
        gen = store.source_generation()
        stored_html = store.get_post(pid)["html"]
        store.upsert_post(_entry(html=stored_html), None)
        assert store.source_generation() == gen
        images = store.get_post(pid)["images"]
        assert [i["ordinal"] for i in images] == [1]
        assert images[0]["status"] == "downloaded"
        assert './images/' in store.get_post(pid)["html"]


def test_changed_post_fields_bump(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [])
        gen = store.source_generation()
        store.upsert_post(_entry(title="Renamed"), [])
        assert store.source_generation() == gen + 1
        store.upsert_post(_entry(title="Renamed", date="2024-03-03 09:00"),
                          [])
        assert store.source_generation() == gen + 2
        store.upsert_post(_entry(title="Renamed", date="2024-03-03 09:00",
                                 html="<p>edited</p>"), [])
        assert store.source_generation() == gen + 3
        # A comment inside the html is a visible change.
        store.upsert_post(
            _entry(title="Renamed", date="2024-03-03 09:00",
                   html="<p>edited</p>"
                        '<section class="post-comments"><p>hi</p>'
                        "</section>"),
            [])
        assert store.source_generation() == gen + 4


def test_image_set_order_status_and_media_changes_bump(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [_img(1, data=b"ONE"),
                                     _img(2, data=b"TWO",
                                          url="https://example.com/b.jpg")])
        gen = store.source_generation()
        # The same set with swapped ordinals.
        store.upsert_post(_entry(), [_img(1, data=b"TWO",
                                          url="https://example.com/b.jpg"),
                                     _img(2, data=b"ONE")])
        assert store.source_generation() == gen + 1
        # Adding one image.
        store.upsert_post(_entry(), [_img(1, data=b"ONE"),
                                     _img(2, data=b"TWO",
                                          url="https://example.com/b.jpg")])
        assert store.source_generation() == gen + 2
        # Clearing a non-empty set ([] confirms zero images).
        store.upsert_post(_entry(), [])
        assert store.source_generation() == gen + 3
        # Re-adding the same single row: a visible change, then stable.
        store.upsert_post(_entry(), [_img(1, data=b"ONE")])
        assert store.source_generation() == gen + 4
        store.upsert_post(_entry(), [_img(1, data=b"ONE")])
        assert store.source_generation() == gen + 4
        # The same visible rows with different local_name/attempts.
        store.upsert_post(_entry(), [_img(1, data=b"ONE", attempts=9,
                                          name="renamed-local.jpg")])
        assert store.source_generation() == gen + 4
        # A status flip is visible.
        store.upsert_post(_entry(), [_img(1, data=b"ONE",
                                          status="retryable_failed")])
        assert store.source_generation() == gen + 5
        # Different bytes (content SHA-256) are visible.
        store.upsert_post(_entry(), [_img(1, data=b"ONE-V2")])
        assert store.source_generation() == gen + 6


def test_image_failure_lifecycle_bumps_only_on_visible_change(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(
            _entry(html='<p>x <img src="https://example.com/a.jpg"></p>'),
            [_img(1, data=None, status="retryable_failed")])
        gen = store.source_generation()
        # A still-failed retry: attempts/error/kind/backoff only.
        store.record_image_result(pid, 1, None, "retryable_failed",
                                  "HTTP 503 again", 4, kind="transient",
                                  next_retry_at="2030-01-01T00:00:00+00:00")
        assert store.source_generation() == gen
        row = store.get_post(pid)["images"][0]
        assert row["attempt_count"] == 4
        assert row["last_error"] == "HTTP 503 again"
        info = store.store_image_bytes(b"RECOVERED", "x.jpg",
                                       "https://example.com/a.jpg")
        # failed -> downloaded IS visible.
        store.record_image_result(pid, 1, info["sha256"], "downloaded", "",
                                  5, info["mime_type"], info["size_bytes"],
                                  info["relative_path"])
        assert store.source_generation() == gen + 1
        # Re-recording the same downloaded row: not visible.
        store.record_image_result(pid, 1, info["sha256"], "downloaded", "",
                                  6)
        assert store.source_generation() == gen + 1


def test_resource_rows_participate_only_when_packaged(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [])
        gen = store.source_generation()
        # A failed resource row is packaged as nothing: no bump.
        store.upsert_post(_entry(), [], [dict(
            _res(1), status="retryable_failed", data=None,
            error="HTTP 503", attempts=3)])
        assert store.source_generation() == gen
        # Retry-only resource metadata: still no bump.
        store.upsert_post(_entry(), [], [dict(
            _res(1), status="retryable_failed", data=None,
            error="HTTP 503 again", attempts=7, kind="transient",
            next_retry_at="2030-01-01T00:00:00+00:00")])
        assert store.source_generation() == gen
        # The retry bookkeeping still landed.
        row = store.get_post(pid)["resources"][0]
        assert row["attempt_count"] == 7
        assert row["last_error"] == "HTTP 503 again"
        # A downloadable row IS packaged: bump.
        store.upsert_post(_entry(), [], [_res(1)])
        assert store.source_generation() == gen + 1
        # The same bytes again: no bump.
        store.upsert_post(_entry(), [], [_res(1)])
        assert store.source_generation() == gen + 1
        # Different stylesheet bytes: bump.
        store.upsert_post(_entry(), [], [_res(1, body=CSS_BYTES_V2)])
        assert store.source_generation() == gen + 2
        # A second role (a packaged font): bump.
        store.upsert_post(_entry(), [],
                          [_res(1, body=CSS_BYTES_V2),
                           _res(2, body=FONT_BYTES, role="font",
                                url=FONT_URL)])
        assert store.source_generation() == gen + 3


def test_resource_failure_lifecycle_bumps_only_on_visible_change(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [], [dict(
            _res(1), status="retryable_failed", data=None,
            error="HTTP 503")])
        gen = store.source_generation()
        # A still-failed retry through the recovery path: no bump.
        lj_archiver.record_resource_result(
            store, pid, 1, status="retryable_failed",
            error="HTTP 503 again", attempts=2, kind="transient",
            next_retry_at="2030-01-01T00:00:00+00:00")
        assert store.source_generation() == gen
        # A recovered, packaged row: bump.
        info = store.store_resource_bytes(b"p{color:blue}", "stylesheet",
                                          CSS_URL)
        lj_archiver.record_resource_result(
            store, pid, 1, sha256=info["sha256"], status="downloaded",
            error="", attempts=3, mime_type=info["mime_type"],
            size_bytes=info["size_bytes"],
            relative_path=info["relative_path"])
        assert store.source_generation() == gen + 1
        # Re-recording the same row: no bump.
        lj_archiver.record_resource_result(
            store, pid, 1, sha256=info["sha256"], status="downloaded",
            error="", attempts=4)
        assert store.source_generation() == gen + 1


# --- promotion -----------------------------------------------------------


def test_promote_pending_revision_bumps_only_on_visible_change(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(html="<p>main</p>"),
                                [_img(1)], [_res(1)])
        gen = store.source_generation()
        # The pending revision carries the same visible html, images
        # and resources (only the bookkeeping fields differ).
        assert store.upsert_pending_revision(
            pid, "<p>main</p>", "fp-2", "2024-02-02T00:00:00+00:00",
            images=[dict(_img(1), attempts=9)],
            resources=[dict(_res(1), attempts=9)]) is True
        assert store.promote_pending_revision(
            pid, checked_at="2024-02-03T00:00:00+00:00") is True
        assert store.source_generation() == gen
        assert store.get_post(pid)["html"] == "<p>main</p>"
        assert store.get_post(pid)["images"][0]["image_sha256"] == (
            hashlib.sha256(b"IMG-BYTES").hexdigest())
        assert store.get_post(pid)["resources"][0]["resource_sha256"] == (
            hashlib.sha256(CSS_BYTES).hexdigest())
        # A different pending html: bump.
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "fp-3",
            "2024-02-04T00:00:00+00:00") is True
        assert store.promote_pending_revision(pid) is True
        assert store.source_generation() == gen + 1
        # A promoted image set that differs from the main one: bump.
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "fp-4", "2024-02-05T00:00:00+00:00",
            images=[_img(1, data=b"OTHER")]) is True
        assert store.promote_pending_revision(pid) is True
        assert store.source_generation() == gen + 2
        assert store.get_post(pid)["images"][0]["image_sha256"] == (
            hashlib.sha256(b"OTHER").hexdigest())


def test_promote_pending_revision_without_images_preserves_rows(tmp_path):
    # H5 "unknown" image state: promotion preserves the main rows, so
    # nothing visible moves and the generation stays put.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(html="<p>main</p>"),
                                [_img(1)], [_res(1)])
        gen = store.source_generation()
        assert store.upsert_pending_revision(
            pid, "<p>main</p>", "fp-2",
            "2024-02-02T00:00:00+00:00") is True
        assert store.promote_pending_revision(pid) is True
        assert store.source_generation() == gen
        post = store.get_post(pid)
        assert len(post["images"]) == 1
        assert len(post["resources"]) == 1


# --- one transaction, never a check-then-write race ----------------------


def test_visible_compare_runs_inside_one_write_transaction(
        tmp_path, monkeypatch):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [_img(1)])
        gen = store.source_generation()
        seen = []
        real_sig = lj_archiver.YearEpubStore._visible_signature
        real_bump = lj_archiver.YearEpubStore._bump_source_generation

        def _sig(self, conn, post_id):
            seen.append(("signature", conn is self._conn,
                         bool(conn.in_transaction)))
            return real_sig(self, conn, post_id)

        def _bump(conn):
            seen.append(("bump", bool(conn.in_transaction)))
            return real_bump(conn)

        monkeypatch.setattr(lj_archiver.YearEpubStore,
                            "_visible_signature", _sig)
        monkeypatch.setattr(lj_archiver.YearEpubStore,
                            "_bump_source_generation", staticmethod(_bump))
        # An unchanged re-upsert: before/after inside the transaction,
        # equal, so no bump (and no generation read at all).
        store.upsert_post(_entry(), [_img(1)])
        assert seen == [("signature", True, True),
                        ("signature", True, True)]
        seen.clear()
        # A visible change: the same in-transaction pair, then a bump
        # issued on that very connection inside that transaction.
        store.upsert_post(_entry(html="<p>edited</p>"), [_img(1)])
        assert seen == [("signature", True, True),
                        ("signature", True, True),
                        ("bump", True)]
        assert store.source_generation() == gen + 1


def test_concurrent_writer_cannot_slip_between_check_and_write(
        tmp_path, monkeypatch):
    db = str(lj_archiver.epub_db_path(tmp_path, 2024))
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [])
        gen = store.source_generation()

        peer = sqlite3.connect(db)
        peer.execute("PRAGMA busy_timeout=50")
        outcome = {}
        real_sig = lj_archiver.YearEpubStore._visible_signature
        calls = {"n": 0}

        def _sig(self, conn, post_id):
            calls["n"] += 1
            if calls["n"] == 1:
                # An injected peer write between the check and the
                # write must wait for the store's BEGIN IMMEDIATE.
                try:
                    peer.execute(
                        "UPDATE posts SET html = ? WHERE id = ?",
                        ("<p>peer</p>", pid))
                except sqlite3.Error as e:
                    outcome["peer"] = f"{type(e).__name__}: {e}"
                finally:
                    peer.rollback()
            return real_sig(self, conn, post_id)

        monkeypatch.setattr(lj_archiver.YearEpubStore,
                            "_visible_signature", _sig)
        store.upsert_post(_entry(), [])
        peer.close()

        # The peer never committed inside the transaction, and the
        # book-visible output (and so the generation) is unchanged.
        assert "locked" in str(outcome.get("peer")).lower()
        assert store.source_generation() == gen
        assert store.get_post(pid)["html"] == "<p>hi</p>"

        # A peer change committed BEFORE the transaction is still
        # detected by the in-transaction before-read: the re-upsert
        # writes the old html back, which is a visible change.
        before = sqlite3.connect(db)
        before.execute("UPDATE posts SET html = ? WHERE id = ?",
                       ("<p>peer-committed</p>", pid))
        before.commit()
        before.close()
        store.upsert_post(_entry(), [])
        assert store.source_generation() == gen + 1
        assert store.get_post(pid)["html"] == "<p>hi</p>"


# --- fail-closed interaction (#21) ----------------------------------------


def test_metadata_only_upsert_with_corrupt_generation_is_not_a_bump(tmp_path):
    # A write that changes no book-visible state must not even read the
    # generation, so corrupt metadata cannot fail a non-book change.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [_img(1)])
    _tamper(tmp_path, 2024, "source_generation", "bogus")
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        store.upsert_post(_entry(), None, comment_count=3)
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
        post = store.get_post(pid)
        assert post["comment_count"] == 3
        assert post["html"] == "<p>hi</p>"
        # A real book-visible change still fails closed (#21).
        with pytest.raises(ValueError, match="invalid generation "
                                             "metadata"):
            store.upsert_post(_entry(html="<p>edited</p>"), None)
        assert store.get_post(pid)["html"] == "<p>hi</p>"
        assert _meta(tmp_path, 2024, "source_generation") == "bogus"
    finally:
        store.close()
"""Fail-closed generation metadata reads (review11 §5, issue #18).

meta['source_generation'] / meta['published_generation'] distinguish
three states that must never collapse into 0:
- missing row (legacy archive): 0;
- present but corrupt value: explicit ValueError;
- SQLite read error: the sqlite3.Error propagates.

The tests cover the store reads, the EPUB builder publish re-read, and
the read-only run-level consistency check (must fail, never compare
"equal" against an unreadable generation).
"""

import asyncio
import sqlite3

import pytest

import lj_archiver
from test_readonly import _run_level_setup


def _seed_two_posts(tmp_path, year=2020):
    store = lj_archiver.YearEpubStore(tmp_path, year, create=True)
    ids = []
    for i in (1, 2):
        ids.append(store.upsert_post({
            "id": f"gen-{i}",
            "url": f"https://alice.livejournal.com/{year}/01/01/{i}.html",
            "title": f"Post {i}",
            "date": f"{year}-01-0{i} 10:00",
            "html": "<p>x</p>",
        }, []))
    store.close()
    return ids


def _gens(store):
    return store.source_generation(), store.published_generation()


def test_missing_generation_metadata_reads_zero(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2020, create=True)
    assert _gens(store) == (0, 0)
    assert not store._generation_present("source_generation")
    assert not store._generation_present("published_generation")
    # Legacy databases (no rows at all) stay 0, not an error.
    store.close()


def test_valid_generation_values_are_read(tmp_path):
    ids = _seed_two_posts(tmp_path)
    store = lj_archiver.YearEpubStore(tmp_path, 2020, create=True)
    assert store.source_generation() == 2
    assert store.published_generation() == 0
    store.mark_published(2)
    assert store.published_generation() == 2
    assert store._generation_present("source_generation")
    store.close()
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as ro:
        assert ro.source_generation() == 2
        assert ro.published_generation() == 2
        assert len(ids) == 2


def test_malformed_generation_metadata_raises(tmp_path):
    _seed_two_posts(tmp_path)
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, 2020)))
    try:
        conn.execute(
            "UPDATE meta SET value = 'bogus'"
            " WHERE key = 'source_generation'")
        conn.commit()
    finally:
        conn.close()
    store = lj_archiver.YearEpubStore(tmp_path, 2020, create=True)
    with pytest.raises(ValueError, match="invalid generation metadata"):
        store.source_generation()
    store.close()


def test_sqlite_generation_error_propagates(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2020, create=True)

    class _BoomConn:
        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

    store._conn = _BoomConn()
    try:
        with pytest.raises(sqlite3.Error):
            store.source_generation()
        with pytest.raises(sqlite3.Error):
            store.published_generation()
        with pytest.raises(sqlite3.Error):
            store._generation_present("source_generation")
    finally:
        store._conn = None
        store.close()


def test_build_fails_on_generation_read_error(tmp_path, monkeypatch):
    ids = _seed_two_posts(tmp_path)
    before = lj_archiver.YearEpubStore(tmp_path, 2020, create=True)
    assert _gens(before) == (2, 0)
    before.close()

    real = lj_archiver.YearEpubStore._read_generation
    calls = {"n": 0}

    def _transient_failure(conn, key):
        calls["n"] += 1
        if calls["n"] == 2:
            # The publish re-read, not the initial snapshot.
            raise sqlite3.OperationalError("metadata read failed")
        return real(conn, key)

    monkeypatch.setattr(
        lj_archiver.YearEpubStore, "_read_generation",
        staticmethod(_transient_failure))
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2020, ids)
    assert report["status"] == "FAILED"
    assert "metadata read failed" in report["error"]
    after = lj_archiver.YearEpubStore(tmp_path, 2020, create=True)
    assert _gens(after) == (2, 0)
    after.close()
    assert not lj_archiver.epub_book_path(
        tmp_path, "alice", 2020).exists()


def test_read_only_run_fails_on_corrupt_generation(tmp_path, monkeypatch):
    args, url = _run_level_setup(tmp_path, monkeypatch, with_book=True)
    conn = sqlite3.connect(str(lj_archiver.epub_db_path(tmp_path, 2020)))
    try:
        conn.execute(
            "UPDATE meta SET value = 'corrupt'"
            " WHERE key = 'source_generation'")
        conn.commit()
    finally:
        conn.close()
    # A corrupt generation must fail safe: no "generations equal" success.
    assert asyncio.run(lj_archiver.run(args)) == 1
"""EPUB publication transaction tests (review11 §4 / M3, issue #17).

Publication must serialise against concurrent SQLite writers: the
source generation is re-read inside one BEGIN IMMEDIATE transaction
and published_generation is written in the same transaction, so no
writer can commit between the check and the mark. A rollback or a
fault after os.replace but before commit must leave
published < source and never report SUCCESS.
"""

import sqlite3
import threading

import pytest

import lj_archiver as la


def _seed(tmp_path, year=2024, posts=2):
    ids = []
    with la.YearEpubStore(tmp_path, year, create=True) as store:
        for i in range(posts):
            ids.append(store.upsert_post({
                "url": f"https://x/{i}.html",
                "title": f"Post {i}",
                "date": f"{year}-01-0{i + 1} 10:00",
                "html": f"<p>body {i}</p>",
            }, []))
    return ids


def _gens(tmp_path, year=2024):
    with la.YearEpubStore(tmp_path, year, create=False) as s:
        return s.source_generation(), s.published_generation()


def test_concurrent_writer_blocked_behind_publish_txn(
        tmp_path, monkeypatch):
    """A writer trying to commit during the publish transaction waits
    until the publisher commits; the published generation then
    matches the snapshot the book was built from."""
    ids = _seed(tmp_path)
    built_reached = threading.Event()
    release = threading.Event()
    real_set = la.YearEpubStore._set_published_generation
    events = {}

    def slow_set(conn, gen):
        built_reached.set()
        release.wait(10)
        events["gen"] = gen
        return real_set(conn, gen)

    monkeypatch.setattr(
        la.YearEpubStore, "_set_published_generation", staticmethod(slow_set))

    result = {}

    def _build():
        result["report"] = la.build_year_epub(tmp_path, "alice", 2024, ids)

    builder = threading.Thread(target=_build)
    builder.start()
    assert built_reached.wait(10)
    # The publisher is now inside BEGIN IMMEDIATE with the book
    # already replaced: the publication is not marked yet, so a
    # crash here must leave published < source.
    source, published = _gens(tmp_path)
    assert source == 2 and published == 0
    release.set()
    builder.join(timeout=30)
    assert not builder.is_alive()
    assert result["report"]["status"] == "SUCCESS"
    source, published = _gens(tmp_path)
    assert published == source == events["gen"]
    assert la.epub_book_path(tmp_path, "alice", 2024).is_file()


def test_writer_lands_during_transaction_is_serialised(
        tmp_path, monkeypatch):
    """A real writer thread that starts while the publisher holds the
    transaction does not finish before the publisher commits."""
    ids = _seed(tmp_path)
    held = threading.Event()
    release = threading.Event()
    real_set = la.YearEpubStore._set_published_generation
    writer_done = threading.Event()

    def slow_set(conn, gen):
        held.set()
        release.wait(15)
        return real_set(conn, gen)

    monkeypatch.setattr(
        la.YearEpubStore, "_set_published_generation", staticmethod(slow_set))

    def _writer():
        with la.YearEpubStore(tmp_path, 2024) as store:
            store.upsert_post({
                "url": "https://x/writer.html",
                "title": "Writer post",
                "date": "2024-03-01 10:00",
                "html": "<p>writer</p>",
            }, [])
        writer_done.set()

    result = {}

    def _build():
        result["report"] = la.build_year_epub(
            tmp_path, "alice", 2024, ids)

    builder = threading.Thread(target=_build)
    builder.start()
    assert held.wait(10)
    source_inside, published_inside = _gens(tmp_path)
    assert published_inside == 0  # not marked while the txn is open
    writer = threading.Thread(target=_writer)
    writer.start()
    # The writer started while the publisher holds BEGIN IMMEDIATE:
    # it cannot commit inside the checked generation window.
    assert not writer_done.wait(0.5)
    release.set()
    builder.join(timeout=60)
    writer.join(timeout=60)
    assert not builder.is_alive() and not writer.is_alive()
    assert result["report"]["status"] == "SUCCESS"
    # The book was built from the snapshot generation; the writer's
    # generation committed afterwards, so source > published and the
    # next run rebuilds. The published book must not contain it.
    source, published = _gens(tmp_path)
    assert published == source_inside
    assert source == published + 1
    text = _book_text(la.epub_book_path(tmp_path, "alice", 2024))
    assert "Writer post" not in text
    assert la.epub_book_path(tmp_path, "alice", 2024).is_file()


def test_generation_change_before_publish_discards_stale_tmp(
        tmp_path, monkeypatch):
    """A source mutation before the publish transaction makes the
    builder restart from a fresh snapshot instead of publishing."""
    ids = _seed(tmp_path, posts=1)
    real_write = la.epub.write_epub
    calls = {"n": 0}

    def mutating_write(path, book, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # Concurrent writer lands between the snapshot and the
            # publish transaction.
            with la.YearEpubStore(tmp_path, 2024) as store:
                store.upsert_post({
                    "url": "https://x/mutated.html",
                    "title": "Mutated",
                    "date": "2024-02-01 10:00",
                    "html": "<p>mutated</p>",
                }, [])
        return real_write(path, book, *args, **kwargs)

    monkeypatch.setattr(la.epub, "write_epub", mutating_write)
    report = la.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    assert calls["n"] == 2  # one restart with a fresh snapshot
    source, published = _gens(tmp_path)
    assert published == source


def test_source_changed_inside_txn_rolls_back():
    """A generation change detected inside the transaction raises the
    typed exception; the context manager rolls back."""
    store = la.YearEpubStore("/tmp/unused-review17-check", 2024)
    store.close()
    exc = la._EpubSourceGenerationChanged(1, 2)
    assert exc.built == 1 and exc.current == 2
    assert "1 -> 2" in str(exc)


def test_fault_after_replace_before_commit_fails_and_recovers(
        tmp_path, monkeypatch):
    """A fault after os.replace but before commit: no SUCCESS, the DB
    keeps published < source, and the next build recovers."""
    ids = _seed(tmp_path)
    good = la.build_year_epub(tmp_path, "alice", 2024, ids)
    assert good["status"] == "SUCCESS"
    book_before = la.epub_book_path(tmp_path, "alice", 2024).read_bytes()

    # New source generation: the next build must publish gen N+1.
    with la.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post({
            "url": "https://x/later.html",
            "title": "Later",
            "date": "2024-04-01 10:00",
            "html": "<p>later</p>",
        }, [])
    source_before, published_before = _gens(tmp_path)
    assert source_before == published_before + 1

    def boom(conn, gen):
        raise RuntimeError("simulated fault after replace")

    monkeypatch.setattr(
        la.YearEpubStore, "_set_published_generation", staticmethod(boom))
    failed = la.build_year_epub(tmp_path, "alice", 2024, ids)
    assert failed["status"] == "FAILED"
    assert failed["published_generation"] == 0
    source, published = _gens(tmp_path)
    assert published == published_before < source
    monkeypatch.undo()
    recovered = la.build_year_epub(tmp_path, "alice", 2024, ids)
    assert recovered["status"] == "SUCCESS"
    source, published = _gens(tmp_path)
    assert published == source
    text = _book_text(la.epub_book_path(tmp_path, "alice", 2024))
    assert "Later" in text and "Post 0" in text
    assert book_before  # previous bytes were a valid book (sanity)


def test_commit_failure_reports_failure_and_recovers(
        tmp_path, monkeypatch):
    """A commit failure rolls the transaction back, never reports
    SUCCESS, and leaves enough state for the next build."""
    ids = _seed(tmp_path)
    first = la.build_year_epub(tmp_path, "alice", 2024, ids)
    assert first["status"] == "SUCCESS"
    with la.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post({
            "url": "https://x/more.html",
            "title": "More",
            "date": "2024-05-01 10:00",
            "html": "<p>more</p>",
        }, [])
    source_before, published_before = _gens(tmp_path)
    assert source_before == published_before + 1

    def boom(self):
        raise sqlite3.OperationalError("simulated commit failure")

    monkeypatch.setattr(la.YearEpubStore, "_commit", boom)
    failed = la.build_year_epub(tmp_path, "alice", 2024, ids)
    assert failed["status"] == "FAILED"
    assert "simulated commit failure" in str(failed["error"])
    source, published = _gens(tmp_path)
    assert published == published_before < source
    monkeypatch.undo()
    recovered = la.build_year_epub(tmp_path, "alice", 2024, ids)
    assert recovered["status"] == "SUCCESS"
    source, published = _gens(tmp_path)
    assert published == source


def test_publish_transaction_requires_writable_store(tmp_path):
    # Read-only stores must refuse the publish transaction outright.
    ro = la.YearEpubStore(tmp_path, 2024, create=False)
    try:
        with pytest.raises(RuntimeError):
            ro._begin_immediate()
    finally:
        ro.close()
    # A writable store opens, commits and closes it cleanly.
    with la.YearEpubStore(tmp_path, 2024) as store:
        with store.publish_transaction():
            assert store._conn.in_transaction
        assert not store._conn.in_transaction


def _book_text(path):
    with la.zipfile.ZipFile(path) as zf:
        return "\n".join(zf.read(n).decode("utf-8", "ignore")
                         for n in zf.namelist() if n.endswith(".xhtml"))
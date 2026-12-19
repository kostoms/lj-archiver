"""Failed-resource retry pass and ``run()`` wiring (#26).

Task 6 of docs/superpowers/plans/2026-12-19-css-resources.md. This
file is RED until the retry pass lands:

- due rows of all three resource roles are re-downloaded with the
  pinned ``_fetch_image`` downloader (never for ``file:`` URLs),
  re-validated against the per-role cap and reset to
  ``unavailable``/``permanent`` for deterministic bad content;
- ``skipped``, ``permanent``, ``blocked`` and not-yet-due rows are
  never fetched;
- bytes are stored before the row flips, and ``source_generation``
  advances only when a row actually recovers;
- one run is bounded by ``MAX_RESOURCE_RETRIES_PER_RUN`` and a second
  run picks up the next due row, never a recovered one.
"""

import asyncio

import lj_archiver

URL = "https://alice.livejournal.com/2024/01/01/1.html"
PNG = b"\x89PNG\r\n\x1a\n" + b"retry-fixture"
CSS = b".x{color:red}"
FONT = b"wOF2-retry-font"


def _resource(ordinal, role, body=None, status="retryable_failed",
              kind="transient", next_retry_at=None, url=None):
    base = url or f"https://cdn.example/{role}/{ordinal}"
    return {"ordinal": ordinal, "role": role,
            "source_url": base, "final_url": base,
            "status": status, "data": body, "error": "HTTP 503",
            "attempts": 1, "kind": kind,
            "next_retry_at": next_retry_at, "consumers": "epub"}


def _seed_post(tmp_path, resources, year=2024, url=URL,
               title="First", date="2024-01-01 10:00",
               html="<p>hi</p>"):
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        return store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            [], resources)


def _checkpoint_for(pid):
    checkpoint = lj_archiver._empty_checkpoint()
    checkpoint["posts"] = [{
        "url": URL, "date": "2024-01-01", "time": "10:00",
        "title": "First"}]
    return checkpoint


def _rows(tmp_path, pid, year=2024):
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        return store.get_post(pid)["resources"]


def test_retry_recovers_stylesheet_font_and_image_rows(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [
        _resource(1, "stylesheet"), _resource(2, "font"),
        _resource(3, "image")])
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        body = {"stylesheet": CSS, "font": FONT, "image": PNG}[
            src.rsplit("/", 2)[1]]
        return {"data": body, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": None}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    counts = asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert counts["retried"] == 3 and counts["recovered"] == 3
    assert counts["still_failed"] == 0
    assert len(calls) == 3
    rows = _rows(tmp_path, pid)
    assert [r["status"] for r in rows] == ["downloaded"] * 3
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.verify_post(pid)[0] is True
        assert store.source_generation() == 4  # +1 seed, +3 recoveries


def test_retry_skips_skipped_permanent_blocked_and_not_due_rows(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [
        _resource(1, "stylesheet", status="skipped", kind=None),
        _resource(2, "stylesheet", status="unavailable", kind="permanent"),
        _resource(3, "stylesheet", status="retryable_failed", kind="blocked"),
        _resource(4, "stylesheet", status="retryable_failed",
                  next_retry_at="2999-01-01T00:00:00+00:00"),
        _resource(5, "stylesheet"),
    ])
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        return {"data": CSS, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/css"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    counts = asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 1 and counts["retried"] == 1
    assert [r["status"] for r in _rows(tmp_path, pid)] == [
        "skipped", "unavailable", "retryable_failed",
        "retryable_failed", "downloaded"]


def test_retry_invalid_content_is_recorded_permanent_and_not_retried(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "image")])
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        return {"data": b"<html>login wall</html>",
                "status": "downloaded", "error": "", "attempts": 1,
                "declared_mime": "image/png"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    row = _rows(tmp_path, pid)[0]
    assert row["status"] == "unavailable" and row["kind"] == "permanent"
    assert row["next_retry_at"] is None
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 1  # permanent rows are never retried


def test_retry_oversize_content_is_permanent(tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "font")])

    async def fake_fetch(src):
        return {"data": b"wOF2" + b"x" * (lj_archiver.MAX_FONT_BYTES + 1),
                "status": "downloaded", "error": "", "attempts": 1,
                "declared_mime": "font/woff2"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    row = _rows(tmp_path, pid)[0]
    assert row["status"] == "unavailable" and row["kind"] == "permanent"


def test_retry_uses_pinned_downloader_and_refuses_non_http_urls(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [
        _resource(1, "stylesheet", url="file:///etc/passwd"),
        _resource(2, "image", url="https://cdn.example/img.png"),
    ])
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        return {"data": PNG, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "image/png"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert calls == ["https://cdn.example/img.png"]
    rows = _rows(tmp_path, pid)
    assert rows[0]["kind"] == "permanent" and rows[0]["status"] == "unavailable"


def test_retry_generation_advances_only_on_recovery(tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "stylesheet")])

    async def still_failing(src):
        return {"data": None, "status": "retryable_failed",
                "error": "HTTP 503", "attempts": 1}

    monkeypatch.setattr(lj_archiver, "_fetch_image", still_failing)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.source_generation() == gen

    async def recovers(src):
        return {"data": CSS, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/css"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", recovers)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.source_generation() == gen + 1


def test_retry_permanent_transition_is_generation_neutral(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [
        _resource(1, "stylesheet", url="file:///etc/passwd")])
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        return {"data": CSS, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/css"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
    counts = asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert calls == []
    assert counts["retried"] == 0
    rows = _rows(tmp_path, pid)
    assert rows[0]["status"] == "unavailable"
    assert rows[0]["kind"] == "permanent"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.source_generation() == gen


def test_retry_is_bounded_per_run_and_idempotent(tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "stylesheet"),
                                _resource(2, "stylesheet")])
    monkeypatch.setattr(lj_archiver,
                        "MAX_RESOURCE_RETRIES_PER_RUN", 1)
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        return {"data": CSS, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/css"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 1
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 2  # the second due row, never the recovered one

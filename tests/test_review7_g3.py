"""Review7 G3: month retry backoff (P2-3), known-posts dedup
by identity (§9.1), empty format selection rejected (P2-7).
"""
import asyncio
import datetime
import json

import lj_archiver
from lj_archiver import (
    _empty_checkpoint,
    known_posts_in_range,
    month_keys_due,
    record_month_failure,
)
from test_recovery import (
    _Holder,
    _build_stub,
    _install_browser,
    _make_args,
    _post,
    _saved_checkpoint,
    _seed_checkpoint,
    _seed_db,
)

TODAY = datetime.date(2026, 6, 15)
UTC = datetime.timezone.utc


def _success_month(next_retry_at=None, with_success=True):
    attempt = {"status": "failed", "attempts": 1,
               "last_try": "2026-06-15T10:00:00Z", "error": "boom"}
    if next_retry_at is not None:
        attempt["next_retry_at"] = next_retry_at
    return {
        "known_posts": {},
        "last_success": ({"fetched_at": "2026-06-01T00:00:00Z",
                          "observed_count": 0} if with_success else None),
        "last_attempt": attempt,
    }


def _window_cp(failed_key="2026-06", next_retry_at="2026-06-15T10:00:05Z",
               with_success=True):
    cp = _empty_checkpoint()
    for m in range(1, 7):
        key = f"2026-{m:02d}"
        if key == failed_key:
            cp["months"][key] = _success_month(
                next_retry_at, with_success=with_success)
        else:
            cp["months"][key] = {
                "known_posts": {},
                "last_success": {"fetched_at": "2026-06-01T00:00:00Z",
                                 "observed_count": 0},
                "last_attempt": {"status": "ok", "attempts": 0,
                                 "last_try": "2026-06-01T00:00:00Z",
                                 "error": ""},
            }
    return cp


# --- P2-3: record_month_failure next_retry_at -------------------------------

def test_record_month_failure_sets_increasing_next_retry_at():
    cp = _empty_checkpoint()
    record_month_failure(cp, "2026-06", "boom", "2026-06-15T10:00:00Z")
    first = cp["months"]["2026-06"]["last_attempt"]["next_retry_at"]
    record_month_failure(cp, "2026-06", "boom", "2026-06-15T10:00:00Z")
    second = cp["months"]["2026-06"]["last_attempt"]["next_retry_at"]
    # RETRY_DELAY is pinned to 5.0 by tests/conftest.py: attempt 1
    # backs off 5s, attempt 2 backs off 10s, formatted like
    # _utc_now_iso (``...Z``).
    assert first == "2026-06-15T10:00:05Z"
    assert second == "2026-06-15T10:00:10Z"
    assert first < second


def test_record_month_failure_naive_attempted_at_treated_as_utc():
    cp = _empty_checkpoint()
    record_month_failure(cp, "2026-06", "boom", "2026-06-15T10:00:00")
    assert cp["months"]["2026-06"]["last_attempt"]["next_retry_at"] \
        == "2026-06-15T10:00:05Z"


# --- P2-3: month_keys_due backoff gate ---------------------------------------

def test_failed_month_in_window_not_due_before_next_retry():
    cp = _window_cp()
    due = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2)
    assert due == ["2026-05", "2026-04"]


def test_failed_month_due_after_next_retry():
    cp = _window_cp()
    later = datetime.datetime(2026, 6, 15, 10, 0, 6, tzinfo=UTC)
    due = month_keys_due(cp, 2026, 2026, later, refresh_months=2)
    assert due == ["2026-06", "2026-05", "2026-04"]


def test_failed_month_without_success_not_due_before_retry():
    cp = _window_cp(failed_key="2026-05", with_success=False)
    due = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2)
    assert "2026-05" not in due
    later = datetime.datetime(2026, 6, 15, 10, 0, 6, tzinfo=UTC)
    due_after = month_keys_due(cp, 2026, 2026, later, refresh_months=2)
    assert "2026-05" in due_after


def test_rescan_overrides_month_backoff():
    cp = _window_cp()
    due_all = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2,
                             rescan="all")
    assert "2026-06" in due_all
    due_year = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2,
                              rescan="2026")
    assert "2026-06" in due_year


def test_unparseable_next_retry_at_is_due():
    cp = _window_cp(next_retry_at="not-a-date")
    due = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2)
    assert "2026-06" in due


def test_missing_next_retry_at_is_due():
    # _window_cp(next_retry_at=None) leaves the key out entirely,
    # like legacy failed attempts recorded before backoff existed.
    cp = _window_cp(next_retry_at=None)
    assert "next_retry_at" not in cp["months"]["2026-06"]["last_attempt"]
    due = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2)
    assert "2026-06" in due


# --- §9.1: known_posts_in_range dedup by identity ----------------------------

def _known(post_id, url, title, last_seen, date_str="2024-01-15"):
    post = {"url": url, "date": date_str, "time": "10:00",
            "title": title, "last_seen": last_seen}
    if post_id is not None:
        post["post_id"] = post_id
    return post


def test_known_posts_dedup_by_post_id_latest_last_seen_wins():
    cp = _empty_checkpoint()
    cp["months"]["2024-01"] = {"known_posts": {"42": _known(
        "42", "https://e.com/2024/01/15/42.html", "old",
        "2024-02-01T00:00:00Z")}}
    cp["months"]["2024-02"] = {"known_posts": {
        "42": _known("42", "https://e.com/2024/01/15/42.html", "new",
                     "2024-03-01T00:00:00Z"),
        "43": _known("43", "https://e.com/2024/02/01/43.html", "other",
                     "2024-03-01T00:00:00Z", date_str="2024-02-01"),
    }}
    result = known_posts_in_range(cp, 2024, 2024)
    assert len(result) == 2
    by_id = {p["post_id"]: p for p in result}
    assert by_id["42"]["title"] == "new"
    assert by_id["42"]["last_seen"] == "2024-03-01T00:00:00Z"
    assert by_id["43"]["title"] == "other"


def test_known_posts_dedup_tie_later_month_wins():
    cp = _empty_checkpoint()
    cp["months"]["2024-01"] = {"known_posts": {"42": _known(
        "42", "https://e.com/42.html", "jan", "2024-02-01T00:00:00Z")}}
    cp["months"]["2024-02"] = {"known_posts": {"42": _known(
        "42", "https://e.com/42.html", "feb", "2024-02-01T00:00:00Z")}}
    result = known_posts_in_range(cp, 2024, 2024)
    assert len(result) == 1
    assert result[0]["title"] == "feb"


def test_known_posts_dedup_missing_last_seen_sorts_lowest():
    cp = _empty_checkpoint()
    cp["months"]["2024-01"] = {"known_posts": {"42": _known(
        "42", "https://e.com/42.html", "dated",
        "2024-02-01T00:00:00Z")}}
    undated = _known("42", "https://e.com/42.html", "undated", "")
    cp["months"]["2024-02"] = {"known_posts": {"42": undated}}
    result = known_posts_in_range(cp, 2024, 2024)
    assert len(result) == 1
    assert result[0]["title"] == "dated"


def test_known_posts_dedup_by_normalized_url_without_post_id():
    cp = _empty_checkpoint()
    cp["months"]["2024-01"] = {"known_posts": {"a": _known(
        None, "http://e.com/2024/01/01/7.html/", "old",
        "2024-02-01T00:00:00Z", date_str="2024-01-01")}}
    cp["months"]["2024-02"] = {"known_posts": {"b": _known(
        None, "https://e.com/2024/01/01/7.html", "new",
        "2024-03-01T00:00:00Z", date_str="2024-01-01")}}
    result = known_posts_in_range(cp, 2024, 2024)
    assert len(result) == 1
    assert result[0]["title"] == "new"


def test_known_posts_legacy_fallback_dedups_too():
    cp = _empty_checkpoint()
    cp["posts"] = [
        _known("42", "https://e.com/42.html", "old",
               "2024-02-01T00:00:00Z"),
        _known("42", "https://e.com/42.html", "new",
               "2024-03-01T00:00:00Z"),
        _known("43", "https://e.com/43.html", "other",
               "2024-03-01T00:00:00Z"),
    ]
    result = known_posts_in_range(cp, 2024, 2024)
    assert len(result) == 2
    by_id = {p["post_id"]: p for p in result}
    assert by_id["42"]["title"] == "new"


# --- P2-7: empty format selection -------------------------------------------

def _no_formats_args(tmp_path, **over):
    base = {"pdf": False, "md": False, "epub": False, "warc": False,
            "pdfa": False}
    base.update(over)
    return _make_args(tmp_path, **base)


def test_run_no_formats_rejected_before_browser(tmp_path, monkeypatch):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps(cp), encoding="utf-8")
    before = path.read_bytes()

    def explode():
        raise AssertionError("playwright must never start")

    monkeypatch.setattr(lj_archiver, "async_playwright", explode)
    code = asyncio.run(lj_archiver.run(
        _no_formats_args(tmp_path, retry_failed_only=False)))
    assert code == 1
    assert path.read_bytes() == before


def test_run_no_formats_rejected_in_read_only(tmp_path, monkeypatch):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps(cp), encoding="utf-8")
    before = path.read_bytes()

    def explode():
        raise AssertionError("playwright must never start")

    monkeypatch.setattr(lj_archiver, "async_playwright", explode)
    code = asyncio.run(lj_archiver.run(
        _no_formats_args(tmp_path, retry_failed_only=False,
                         read_only=True)))
    assert code == 1
    assert path.read_bytes() == before


def test_run_no_cli_formats_recovery_still_proceeds(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/08/08/8.html",
                 "2024-08-08")
    _seed_db(tmp_path, 2024, info, "<p>stored</p>")
    _seed_checkpoint(tmp_path, [info],
                     [(info, "md", "md blew up", "transient")])
    _build_stub(monkeypatch, [])
    # All CLI formats off; recovery derives formats from failures.
    args = _no_formats_args(tmp_path, retry_failed_only=True)
    code = asyncio.run(lj_archiver.run(args))
    assert code == 0
    assert holder.all_gotos() == [info["url"]]
    assert len(list((tmp_path / "md" / "2024").glob("*.md"))) == 1
    assert _saved_checkpoint(tmp_path)["post_failures"] == {}

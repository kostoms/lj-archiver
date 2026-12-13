import json
from datetime import date

import pytest

import lj_archiver
from lj_archiver import (
    _empty_checkpoint,
    known_posts_in_range,
    load_checkpoint,
    merge_month_posts,
    migrate_checkpoint_v2,
    month_key,
    month_keys_due,
    post_identity_key,
    record_month_failure,
)


def _post(url, date_str, time_str="10:00", title="t", **extra):
    post = {"url": url, "date": date_str, "time": time_str,
            "title": title}
    post.update(extra)
    return post


def _success_cp(keys):
    cp = _empty_checkpoint()
    for key in keys:
        cp["months"][key] = {
            "known_posts": {},
            "last_success": {"fetched_at": "2020-01-01T00:00:00",
                             "observed_count": 0},
            "last_attempt": {"status": "ok", "attempts": 0,
                             "last_try": "2020-01-01T00:00:00",
                             "error": ""},
        }
    return cp


# --- empty checkpoint / identity helpers -------------------------------------

def test_empty_checkpoint_v2_shape():
    assert _empty_checkpoint() == {
        "schema": 2,
        "meta": {},
        "months": {},
        "posts": [],
        "pdf_done": [],
        "md_done": [],
        "pdfa_done": [],
        "warc_done": [],
        "checked": [],
        "epub_data": [],
        "failed": [],
        "post_failures": {},
        "artifacts": {},
        "pending_revisions": {},
        "tombstones": {"failed": {}, "failures": {}, "pending": {}},
    }


def test_month_key_zero_padded():
    assert month_key(2026, 6) == "2026-06"
    assert month_key(2026, 12) == "2026-12"
    assert month_key(999, 1) == "0999-01"


def test_post_identity_key_prefers_post_id():
    post = {"post_id": "123", "url": "https://example.com/x/123.html"}
    assert post_identity_key(post) == "123"


def test_post_identity_key_falls_back_to_normalized_url():
    # Numeric-ID URLs extract the ID (canonical across key forms);
    # id-less URLs fall back to the normalized URL.
    assert post_identity_key({"post_id": "", "url": "https://e.com/a/1.html/"}) \
        == "1"
    assert post_identity_key({"url": "https://e.com/a/1.html"}) == "1"
    assert post_identity_key({"url": "https://e.com/about/"}) \
        == "https://e.com/about"


# --- merge_month_posts ---------------------------------------------------------

def test_merge_adds_new_posts_and_returns_count():
    cp = _empty_checkpoint()
    posts = [
        _post("https://e.com/2024/01/01/1.html", "2024-01-01"),
        _post("https://e.com/2024/01/02/2.html", "2024-01-02"),
    ]
    added = merge_month_posts(cp, "2024-01", posts, "2024-02-01T00:00:00")
    assert added == 2
    month = cp["months"]["2024-01"]
    assert len(month["known_posts"]) == 2
    for known in month["known_posts"].values():
        assert known["first_seen"] == "2024-02-01T00:00:00"
        assert known["last_seen"] == "2024-02-01T00:00:00"
        assert known["post_id"]
    assert month["last_success"] == {
        "fetched_at": "2024-02-01T00:00:00", "observed_count": 2}
    assert month["last_attempt"] == {
        "status": "ok", "attempts": 0,
        "last_try": "2024-02-01T00:00:00", "error": ""}


def test_merge_subset_keeps_absent_post_and_preserves_first_seen():
    cp = _empty_checkpoint()
    p1 = _post("https://e.com/1.html", "2024-01-01", title="one")
    p2 = _post("https://e.com/2.html", "2024-01-02", title="two")
    merge_month_posts(cp, "2024-01", [p1, p2], "2024-02-01T00:00:00")
    updated = dict(p1, title="one-updated")
    added = merge_month_posts(cp, "2024-01", [updated],
                              "2024-03-01T00:00:00")
    assert added == 0
    known = cp["months"]["2024-01"]["known_posts"]
    assert set(known) == {"1", "2"}
    assert known["1"]["title"] == "one-updated"
    assert known["1"]["first_seen"] == "2024-02-01T00:00:00"
    assert known["1"]["last_seen"] == "2024-03-01T00:00:00"
    # Absent post untouched (T7: merge subset must never delete).
    assert known["2"]["last_seen"] == "2024-02-01T00:00:00"


def test_merge_empty_observed_still_sets_last_success():
    cp = _empty_checkpoint()
    p1 = _post("https://e.com/1.html", "2024-01-01")
    merge_month_posts(cp, "2024-01", [p1], "2024-02-01T00:00:00")
    added = merge_month_posts(cp, "2024-01", [], "2024-03-01T00:00:00")
    assert added == 0
    month = cp["months"]["2024-01"]
    assert len(month["known_posts"]) == 1
    assert month["last_success"] == {
        "fetched_at": "2024-03-01T00:00:00", "observed_count": 0}


def test_merge_uses_post_id_identity_when_present():
    cp = _empty_checkpoint()
    post = _post("https://e.com/1.html", "2024-01-01", post_id="42")
    merge_month_posts(cp, "2024-01", [post], "2024-02-01T00:00:00")
    assert list(cp["months"]["2024-01"]["known_posts"]) == ["42"]


# --- record_month_failure ------------------------------------------------------

def test_record_month_failure_increments_and_keeps_known_and_success():
    cp = _empty_checkpoint()
    p1 = _post("https://e.com/1.html", "2024-01-01")
    merge_month_posts(cp, "2024-01", [p1], "2024-02-01T00:00:00")
    known_before = dict(cp["months"]["2024-01"]["known_posts"])
    success_before = dict(cp["months"]["2024-01"]["last_success"])
    record_month_failure(cp, "2024-01", "boom", "2024-03-01T00:00:00")
    month = cp["months"]["2024-01"]
    assert month["known_posts"] == known_before
    assert month["last_success"] == success_before
    assert month["last_attempt"] == {
        "status": "failed", "attempts": 1,
        "last_try": "2024-03-01T00:00:00", "error": "boom",
        # Attempt 1 backoff: RETRY_DELAY (5.0s, pinned in conftest).
        "next_retry_at": "2024-03-01T00:00:05Z"}
    record_month_failure(cp, "2024-01", ValueError("again"),
                         "2024-03-02T00:00:00")
    assert month["last_attempt"]["attempts"] == 2
    assert month["last_attempt"]["error"] == "again"
    assert month["known_posts"] == known_before
    assert month["last_success"] == success_before


def test_record_month_failure_creates_skeleton_for_unknown_month():
    cp = _empty_checkpoint()
    record_month_failure(cp, "2024-03", "nope", "2024-04-01T00:00:00")
    month = cp["months"]["2024-03"]
    assert month["known_posts"] == {}
    assert month["last_success"] is None
    assert month["last_attempt"]["attempts"] == 1
    assert month["last_attempt"]["status"] == "failed"


# --- month_keys_due ------------------------------------------------------------

TODAY = date(2026, 6, 15)


def test_month_keys_due_refresh_window_when_all_have_success():
    keys = [month_key(2026, m) for m in range(1, 13)]
    cp = _success_cp(keys)
    due = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2)
    assert due == ["2026-06", "2026-05", "2026-04"]


def test_month_keys_due_missing_success_outside_window():
    keys = [month_key(2025, m) for m in range(1, 13)]
    keys += [month_key(2026, m) for m in range(1, 13)]
    cp = _success_cp([k for k in keys if k != "2025-01"])
    due = month_keys_due(cp, 2025, 2027, TODAY, refresh_months=2)
    assert due == ["2026-06", "2026-05", "2026-04", "2025-01"]


def test_month_keys_due_future_months_never_due():
    cp = _empty_checkpoint()
    due = month_keys_due(cp, 2026, 2027, TODAY, refresh_months=2)
    assert due == sorted(due, reverse=True)
    assert all(key <= "2026-06" for key in due)
    assert "2026-07" not in due
    assert not any(key.startswith("2027") for key in due)
    assert due[0] == "2026-06"
    assert due[-1] == "2026-01"


def test_month_keys_due_refresh_zero_only_current_via_window():
    keys = [month_key(2026, m) for m in range(1, 13)]
    cp = _success_cp(keys)
    due = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=0)
    assert due == ["2026-06"]


def test_month_keys_due_rescan_year_only_that_year():
    keys = [month_key(y, m) for y in (2024, 2025) for m in range(1, 13)]
    cp = _success_cp(keys)
    due = month_keys_due(cp, 2024, 2025, TODAY, refresh_months=0,
                         rescan="2024")
    assert due == [month_key(2024, m) for m in range(12, 0, -1)]


def test_month_keys_due_rescan_all_covers_range_descending():
    keys = [month_key(y, m) for y in (2024, 2025) for m in range(1, 13)]
    cp = _success_cp(keys)
    due = month_keys_due(cp, 2024, 2025, TODAY, refresh_months=0,
                         rescan="all")
    assert len(due) == 24
    assert due[0] == "2025-12"
    assert due[-1] == "2024-01"
    assert due == sorted(due, reverse=True)


# --- known_posts_in_range --------------------------------------------------------

def test_known_posts_in_range_narrow_and_widen():
    cp = _empty_checkpoint()
    p24 = _post("https://e.com/2024.html", "2024-05-01")
    p25_late = _post("https://e.com/2025b.html", "2025-03-02", "11:00")
    p25_early = _post("https://e.com/2025a.html", "2025-03-02", "09:00")
    p_bad = _post("https://e.com/bad.html", "not-a-date")
    merge_month_posts(cp, "2024-05", [p24, p_bad],
                      "2024-06-01T00:00:00")
    merge_month_posts(cp, "2025-03", [p25_late, p25_early],
                      "2025-04-01T00:00:00")
    only25 = known_posts_in_range(cp, 2025, 2025)
    assert [p["url"] for p in only25] == [
        "https://e.com/2025a.html", "https://e.com/2025b.html"]
    both = known_posts_in_range(cp, 2024, 2025)
    assert [p["url"] for p in both] == [
        "https://e.com/2024.html",
        "https://e.com/2025a.html",
        "https://e.com/2025b.html"]
    # Unparseable-date known post stays excluded (never matched range).
    assert "https://e.com/bad.html" not in [p["url"] for p in both]


def test_known_posts_in_range_fallback_to_legacy_when_months_empty():
    cp = _empty_checkpoint()
    cp["posts"] = [
        _post("https://e.com/2025.html", "2025-01-01"),
        _post("https://e.com/2024.html", "2024-01-01"),
        _post("https://e.com/bad.html", "garbage"),
    ]
    result = known_posts_in_range(cp, 2024, 2024)
    assert [p["url"] for p in result] == ["https://e.com/2024.html"]
    result = known_posts_in_range(cp, 2024, 2025)
    assert [p["url"] for p in result] == [
        "https://e.com/2024.html", "https://e.com/2025.html"]


def test_known_posts_in_range_missing_months_key_uses_legacy():
    cp = {"posts": [_post("https://e.com/2024.html", "2024-01-01")]}
    result = known_posts_in_range(cp, 2024, 2024)
    assert [p["url"] for p in result] == ["https://e.com/2024.html"]


# --- migrate_checkpoint_v2 ---------------------------------------------------

def _legacy_checkpoint():
    return {
        "meta": {"username": "alice", "start_year": 2024,
                 "end_year": 2025},
        "posts": [
            _post("https://e.com/1.html", "2024-01-15"),
            _post("https://e.com/2.html", "2024-02-01"),
            _post("https://e.com/3.html", "2025-01-01"),
            {"url": "https://e.com/nodate.html"},
            _post("https://e.com/bad.html", "2024/01/01"),
        ],
        "pdf_done": ["https://e.com/1.html"],
        "md_done": [],
        "epub_data": [{"url": "https://e.com/1.html"}],
        "warc_done": ["https://e.com/2.html"],
        "pdfa_done": [],
        "checked": ["https://e.com/1.html"],
        "failed": [
            "https://e.com/fail1.html",
            {"url": "https://e.com/fail2.html", "reason": "x"},
            {"reason": "no url"},
            "",
        ],
    }


def test_migrate_v2_groups_posts_backup_and_preserves_done_lists(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    legacy = _legacy_checkpoint()
    original = json.dumps(legacy, indent=2).encode("utf-8")
    path.write_bytes(original)

    migrated = migrate_checkpoint_v2(legacy, path)

    assert migrated["schema"] == 2
    assert set(migrated["months"]) == {"2024-01", "2024-02", "2025-01"}
    known1 = migrated["months"]["2024-01"]["known_posts"]["1"]
    assert known1["post_id"] == "1"
    assert known1["first_seen"] == ""
    assert known1["last_seen"] == ""
    # Ungroupable posts stay in the legacy list, untouched.
    assert len(migrated["posts"]) == 5
    assert migrated["pdf_done"] == ["https://e.com/1.html"]
    assert migrated["warc_done"] == ["https://e.com/2.html"]
    assert migrated["checked"] == ["https://e.com/1.html"]
    assert migrated["epub_data"] == [{"url": "https://e.com/1.html"}]
    assert migrated["meta"]["username"] == "alice"
    assert migrated["meta"]["start_year"] == 2024
    assert migrated["artifacts"] == {}
    assert migrated["post_failures"] == {
        "https://e.com/fail1.html": {
            "url": "https://e.com/fail1.html",
            "first_failed": "", "formats": {}},
        "https://e.com/fail2.html": {
            "url": "https://e.com/fail2.html",
            "first_failed": "", "formats": {}},
    }
    bak = tmp_path / "checkpoint.json.v1.bak"
    assert bak.read_bytes() == original


def test_migrate_v2_idempotent_backup_created_once(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    legacy = _legacy_checkpoint()
    original = json.dumps(legacy).encode("utf-8")
    path.write_bytes(original)
    migrate_checkpoint_v2(legacy, path)
    bak = tmp_path / "checkpoint.json.v1.bak"
    mtime = bak.stat().st_mtime_ns
    content = bak.read_bytes()
    again = migrate_checkpoint_v2(legacy, path)
    assert again is legacy
    assert bak.stat().st_mtime_ns == mtime
    assert bak.read_bytes() == content == original
    total_known = sum(len(m["known_posts"])
                      for m in legacy["months"].values())
    assert total_known == 3


def test_migrate_v2_backup_failure_raises_and_leaves_original(
        tmp_path, monkeypatch):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    legacy = _legacy_checkpoint()
    original = json.dumps(legacy).encode("utf-8")
    path.write_bytes(original)

    def failing_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(lj_archiver.os, "replace", failing_replace)
    with pytest.raises(RuntimeError):
        migrate_checkpoint_v2(legacy, path)
    assert path.read_bytes() == original
    assert legacy.get("schema") != 2


def test_load_checkpoint_migrates_v1_file_and_backup_exists(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    legacy = _legacy_checkpoint()
    original = json.dumps(legacy, indent=2).encode("utf-8")
    path.write_bytes(original)

    loaded = load_checkpoint(tmp_path)

    assert loaded["schema"] == 2
    assert set(loaded["months"]) == {"2024-01", "2024-02", "2025-01"}
    assert loaded["pdf_done"] == ["https://e.com/1.html"]
    assert loaded["post_failures"]
    bak = tmp_path / "checkpoint.json.v1.bak"
    assert bak.read_bytes() == original


def test_load_checkpoint_schema3_returns_empty(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps({"schema": 3, "posts": [
        {"url": "https://e.com/1.html"}]}), encoding="utf-8")
    assert load_checkpoint(tmp_path) == _empty_checkpoint()


def test_load_checkpoint_v2_file_unchanged_no_backup(tmp_path):
    cp = _empty_checkpoint()
    cp["posts"] = [_post("https://e.com/1.html", "2024-01-01")]
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps(cp), encoding="utf-8")
    loaded = load_checkpoint(tmp_path)
    assert loaded == cp
    assert not (tmp_path / "checkpoint.json.v1.bak").exists()


def test_load_checkpoint_backup_failure_raises(tmp_path, monkeypatch):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    original = json.dumps(_legacy_checkpoint()).encode("utf-8")
    path.write_bytes(original)

    def failing_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(lj_archiver.os, "replace", failing_replace)
    with pytest.raises(RuntimeError):
        load_checkpoint(tmp_path)
    assert path.read_bytes() == original


# --- refresh_checkpoint_meta (username-only identity) -------------------------

def test_refresh_same_user_range_change_keeps_posts():
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://e.com/1.html", "date": "2024-01-01"}]
    cp["months"]["2024-01"] = {
        "known_posts": {}, "last_success": {"fetched_at": "x"},
        "last_attempt": None}
    cp["meta"] = {"username": "alice", "start_year": 2019,
                  "end_year": 2021}
    out = lj_archiver.refresh_checkpoint_meta(cp, "alice", 2020, 2021)
    assert out["posts"] == [
        {"url": "https://e.com/1.html", "date": "2024-01-01"}]
    assert "2024-01" in out["months"]
    assert out["meta"] == {"username": "alice", "start_year": 2020,
                            "end_year": 2021}


def test_refresh_canonical_same_user_keeps_posts():
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://e.com/1.html"}]
    cp["meta"] = {"username": "Alice_Smith", "start_year": 2019,
                  "end_year": 2021}
    out = lj_archiver.refresh_checkpoint_meta(cp, "alice-smith", 2020, 2021)
    assert out["posts"] == [{"url": "https://e.com/1.html"}]


def test_refresh_different_user_clears_posts_and_epub_data():
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://e.com/1.html"}]
    cp["epub_data"] = [{"url": "https://e.com/1.html"}]
    cp["_epub_url_set"] = {"https://e.com/1.html"}
    cp["pdf_done"] = ["https://e.com/1.html"]
    cp["meta"] = {"username": "bob", "start_year": 2020, "end_year": 2021}
    out = lj_archiver.refresh_checkpoint_meta(cp, "alice", 2020, 2021)
    assert out["posts"] == []
    assert out["epub_data"] == []
    assert "_epub_url_set" not in out
    assert out["pdf_done"] == ["https://e.com/1.html"]

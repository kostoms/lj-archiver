"""Multi-process archiving tests (checkpoint lock+merge, claims, ...).

Sections: P1 checkpoint lock + merge-on-save (below), then P2 claims
and P3 sqlite/epub concurrency append their tests to this file.
"""

import copy
import json

import pytest

import lj_archiver
from lj_archiver import (
    _checkpoint_lock,
    _empty_checkpoint,
    load_checkpoint,
    merge_checkpoints,
    save_checkpoint,
)

U1 = "https://alice.livejournal.com/1.html"
U2 = "https://alice.livejournal.com/2.html"
U3 = "https://alice.livejournal.com/3.html"

T0 = "2025-01-01T00:00:00+00:00"
T1 = "2025-01-02T00:00:00+00:00"
T2 = "2025-01-03T00:00:00+00:00"
T3 = "2025-01-04T00:00:00+00:00"
T9 = "2025-01-10T00:00:00+00:00"


def _cp(**over):
    cp = _empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020,
                  "end_year": 2021}
    cp.update(over)
    return cp


# --- merge_checkpoints: done-lists -----------------------------------------

def test_merge_done_lists_union_disk_order_then_memory():
    disk = _cp(pdf_done=[U1, U2], md_done=[U3], checked=[U1])
    memory = _cp(pdf_done=[U2, U3], md_done=[U1, U3], checked=[])
    merged = merge_checkpoints(disk, memory)
    assert merged["pdf_done"] == [U1, U2, U3]
    assert merged["md_done"] == [U3, U1]
    assert merged["checked"] == [U1]
    assert merged["warc_done"] == []


def test_merge_empty_inputs_give_empty_shape():
    merged = merge_checkpoints({}, {})
    assert merged["schema"] == 2
    assert merged["meta"] == {}
    assert merged["posts"] == []
    assert merged["months"] == {}
    assert merged["post_failures"] == {}


def test_merge_is_pure_inputs_unchanged():
    disk = _cp(months={"2024-01": {"known_posts": {
        "1": {"post_id": "1", "first_seen": T1, "last_seen": T1}}}})
    memory = _cp(pdf_done=[U1])
    disk_before = copy.deepcopy(disk)
    memory_before = copy.deepcopy(memory)
    merged = merge_checkpoints(disk, memory)
    assert disk == disk_before
    assert memory == memory_before
    # Mutating the result must not leak into the inputs.
    merged["months"]["2024-01"]["known_posts"]["1"]["title"] = "x"
    merged["pdf_done"].append(U2)
    assert disk == disk_before
    assert memory == memory_before


# --- merge_checkpoints: meta / schema ---------------------------------------

def test_merge_meta_disk_username_wins_years_from_memory():
    disk = _cp(meta={"username": "alice", "start_year": 2019,
                     "end_year": 2019})
    memory = _cp(meta={"username": "bob", "start_year": 2020,
                       "end_year": 2021})
    merged = merge_checkpoints(disk, memory)
    assert merged["meta"] == {"username": "alice", "start_year": 2020,
                              "end_year": 2021}


def test_merge_meta_memory_username_when_disk_empty():
    disk = _cp(meta={"username": "", "start_year": 2019})
    memory = _cp(meta={"username": "alice"})
    merged = merge_checkpoints(disk, memory)
    assert merged["meta"]["username"] == "alice"
    assert merged["meta"]["start_year"] == 2019


def test_merge_schema_is_max():
    disk = _cp(schema=1)
    memory = _cp(schema=2)
    assert merge_checkpoints(disk, memory)["schema"] == 2
    assert merge_checkpoints(memory, disk)["schema"] == 2


# --- merge_checkpoints: legacy lists ----------------------------------------

def test_merge_posts_union_by_url_memory_wins():
    disk = _cp(posts=[{"url": U1, "title": "old"},
                      {"url": U2, "title": "disk"}])
    memory = _cp(posts=[{"url": U1, "title": "new"},
                        {"url": U3, "title": "mem"}])
    merged = merge_checkpoints(disk, memory)
    assert merged["posts"] == [{"url": U1, "title": "new"},
                               {"url": U2, "title": "disk"},
                               {"url": U3, "title": "mem"}]


def test_merge_failed_union_str_and_dict_memory_wins():
    disk = _cp(failed=[U1, {"url": U2, "reason": "disk"}])
    memory = _cp(failed=[{"url": U2, "reason": "mem"}, U3])
    merged = merge_checkpoints(disk, memory)
    assert merged["failed"] == [U1, {"url": U2, "reason": "mem"}, U3]


def test_merge_epub_data_union_by_id_else_url_memory_wins():
    disk = _cp(epub_data=[{"id": "a", "v": 1}, {"url": U2, "v": 1}])
    memory = _cp(epub_data=[{"id": "a", "v": 2}, {"url": U3, "v": 3}])
    merged = merge_checkpoints(disk, memory)
    assert merged["epub_data"] == [{"id": "a", "v": 2},
                                   {"url": U2, "v": 1},
                                   {"url": U3, "v": 3}]


# --- merge_checkpoints: months ----------------------------------------------

def test_merge_months_known_union_and_winners():
    disk_month = {
        "known_posts": {
            "1": {"post_id": "1", "url": U1, "title": "old",
                  "first_seen": T1, "last_seen": T2},
            "2": {"post_id": "2", "url": U2,
                  "first_seen": T1, "last_seen": T1},
        },
        "last_success": {"fetched_at": T2, "observed_count": 5},
        "last_attempt": {"status": "failed", "attempts": 3,
                         "last_try": T2, "error": "disk"},
    }
    mem_month = {
        "known_posts": {
            "1": {"post_id": "1", "url": U1, "title": "new",
                  "first_seen": T0, "last_seen": T3},
            "3": {"post_id": "3", "url": U3,
                  "first_seen": T3, "last_seen": T3},
        },
        "last_success": {"fetched_at": T1, "observed_count": 9},
        "last_attempt": {"status": "ok", "attempts": 1,
                         "last_try": T9, "error": ""},
    }
    disk = _cp(months={"2024-01": disk_month})
    memory = _cp(months={"2024-01": mem_month,
                         "2024-02": {"known_posts": {},
                                     "last_success": None,
                                     "last_attempt": None}})
    merged = merge_checkpoints(disk, memory)
    month = merged["months"]["2024-01"]
    assert set(month["known_posts"]) == {"1", "2", "3"}
    entry1 = month["known_posts"]["1"]
    # Later last_seen (memory) wins as a whole record ...
    assert entry1["title"] == "new"
    assert entry1["last_seen"] == T3
    # ... but first_seen is the earlier of the two.
    assert entry1["first_seen"] == T0
    # last_success: later fetched_at (disk) kept whole.
    assert month["last_success"] == {"fetched_at": T2,
                                     "observed_count": 5}
    # last_attempt: later last_try (memory) wins, attempts = max.
    assert month["last_attempt"]["status"] == "ok"
    assert month["last_attempt"]["last_try"] == T9
    assert month["last_attempt"]["attempts"] == 3
    # Memory-only month survives.
    assert "2024-02" in merged["months"]


def test_merge_month_known_missing_last_seen_treated_as_empty():
    disk = _cp(months={"2024-01": {"known_posts": {
        "1": {"post_id": "1", "title": "disk", "last_seen": T1}}}})
    memory = _cp(months={"2024-01": {"known_posts": {
        "1": {"post_id": "1", "title": "mem"}}}})
    merged = merge_checkpoints(disk, memory)
    # Disk has a real last_seen, memory has none: disk wins.
    assert merged["months"]["2024-01"]["known_posts"]["1"]["title"] \
        == "disk"


# --- merge_checkpoints: post_failures / artifacts / pending -----------------

def test_merge_post_failures_more_attempts_then_later_last_try():
    disk = _cp(post_failures={"1": {
        "url": U1, "first_failed": T1,
        "formats": {
            "pdf": {"kind": "transient", "attempts": 2,
                    "last_try": T2, "last_error": "disk-pdf"},
            "md": {"kind": "transient", "attempts": 1,
                   "last_try": T9, "last_error": "disk-md"},
        }}})
    memory = _cp(post_failures={"1": {
        "url": U1, "first_failed": T0,
        "formats": {
            "pdf": {"kind": "transient", "attempts": 5,
                    "last_try": T1, "last_error": "mem-pdf"},
            "md": {"kind": "transient", "attempts": 1,
                   "last_try": T1, "last_error": "mem-md"},
        }}})
    merged = merge_checkpoints(disk, memory)
    rec = merged["post_failures"]["1"]
    # pdf: more attempts (memory) wins despite earlier last_try.
    assert rec["formats"]["pdf"]["attempts"] == 5
    assert rec["formats"]["pdf"]["last_error"] == "mem-pdf"
    # md: tie on attempts -> later last_try (disk) wins.
    assert rec["formats"]["md"]["last_error"] == "disk-md"
    # Non-format keys come from the overall winner (memory: more
    # attempts) when present.
    assert rec["url"] == U1
    assert rec["first_failed"] == T0


def test_merge_post_failures_nonformat_fallback_to_other_side():
    disk = _cp(post_failures={"1": {
        "url": U1, "first_failed": T1,
        "formats": {"pdf": {"attempts": 1, "last_try": T1}}}})
    memory = _cp(post_failures={"1": {
        "formats": {"pdf": {"attempts": 9, "last_try": T9}}}})
    merged = merge_checkpoints(disk, memory)
    rec = merged["post_failures"]["1"]
    # Memory wins the format but has no url/first_failed: disk's used.
    assert rec["formats"]["pdf"]["attempts"] == 9
    assert rec["url"] == U1
    assert rec["first_failed"] == T1


def test_merge_artifacts_later_generated_at_wins():
    disk = _cp(artifacts={"1": {
        "pdf": {"sha256": "d", "generated_at": T2},
        "md": {"sha256": "d-md", "generated_at": T9}}})
    memory = _cp(artifacts={"1": {
        "pdf": {"sha256": "m", "generated_at": T1},
        "epub": {"sha256": "m-ep", "generated_at": T1}}})
    merged = merge_checkpoints(disk, memory)
    arts = merged["artifacts"]["1"]
    # pdf: disk generated later -> disk kept.
    assert arts["pdf"]["sha256"] == "d"
    # md: disk only. epub: memory only.
    assert arts["md"]["sha256"] == "d-md"
    assert arts["epub"]["sha256"] == "m-ep"


def test_merge_pending_revisions_union_memory_wins():
    disk = _cp(pending_revisions={"1": {"fingerprint": "disk"},
                                  "2": {"fingerprint": "disk2"}})
    memory = _cp(pending_revisions={"1": {"fingerprint": "mem"},
                                    "3": {"fingerprint": "mem3"}})
    merged = merge_checkpoints(disk, memory)
    assert merged["pending_revisions"] == {
        "1": {"fingerprint": "mem"},
        "2": {"fingerprint": "disk2"},
        "3": {"fingerprint": "mem3"},
    }


def test_merge_private_keys_from_memory_and_unknown_keys():
    disk = _cp(_session={"disk": True}, future_disk_key={"a": 1})
    memory = _cp(_session={"mem": True}, future_mem_key=42)
    merged = merge_checkpoints(disk, memory)
    assert merged["_session"] == {"mem": True}
    # Unknown top-level keys: memory if present, else disk.
    assert merged["future_disk_key"] == {"a": 1}
    assert merged["future_mem_key"] == 42


# --- merge_checkpoints: tombstones (deliberate clears) -----------------------

def test_merge_tombstoned_pending_not_resurrected():
    disk = _cp(pending_revisions={"1": {"fingerprint": "d"},
                                  "2": {"fingerprint": "d2"}})
    memory = _cp(pending_revisions={})
    memory["_merge_tombstones"] = {"pending_revisions": {"1"}}
    merged = merge_checkpoints(disk, memory)
    assert merged["pending_revisions"] == {"2": {"fingerprint": "d2"}}


def test_merge_tombstoned_failed_not_resurrected():
    disk = _cp(failed=[U1, {"url": U2, "reason": "x"}])
    memory = _cp(failed=[])
    memory["_merge_tombstones"] = {"failed": {U1}}
    merged = merge_checkpoints(disk, memory)
    assert merged["failed"] == [{"url": U2, "reason": "x"}]


def test_merge_tombstoned_post_failure_format_dropped():
    disk = _cp(post_failures={"1": {
        "url": U1,
        "formats": {"pdf": {"attempts": 1, "last_try": T1},
                    "md": {"attempts": 1, "last_try": T1}}}})
    memory = _cp()
    memory["_merge_tombstones"] = {"post_failures": {("1", "pdf")}}
    merged = merge_checkpoints(disk, memory)
    # pdf tombstoned away; md (disk-only) survives the union.
    assert set(merged["post_failures"]["1"]["formats"]) == {"md"}
    # Tombstoning the last remaining format drops the post entirely.
    memory["_merge_tombstones"] = {
        "post_failures": {("1", "pdf"), ("1", "md")}}
    merged = merge_checkpoints(disk, memory)
    assert merged["post_failures"] == {}


def test_clear_then_save_does_not_resurrect_failure(tmp_path):
    # Mirrors recovery: clear a recorded failure, save, reload.
    cp = _cp()
    lj_archiver.record_format_failure(
        cp, "1", U1, "pdf", "boom", kind="transient", now=T1)
    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)
    lj_archiver.clear_format_failure(loaded, "1", "pdf")
    save_checkpoint(tmp_path, loaded)
    assert load_checkpoint(tmp_path)["post_failures"] == {}
    assert load_checkpoint(tmp_path)["failed"] == []


def test_clear_failed_then_save_does_not_resurrect(tmp_path):
    cp = _cp(failed=[U1, U2])
    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)
    lj_archiver._clear_failed(loaded, U1)
    save_checkpoint(tmp_path, loaded)
    assert load_checkpoint(tmp_path)["failed"] == [U2]


def test_clear_pending_then_save_does_not_resurrect(tmp_path):
    cp = _cp(pending_revisions={"1": {"fingerprint": "fp",
                                     "html": "<p>x</p>"}})
    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)
    lj_archiver._tombstone_add(loaded, "pending_revisions", "1")
    loaded["pending_revisions"].pop("1", None)
    save_checkpoint(tmp_path, loaded)
    assert load_checkpoint(tmp_path)["pending_revisions"] == {}


def test_rerecord_after_clear_wins_over_disk(tmp_path):
    cp = _cp()
    lj_archiver.record_format_failure(
        cp, "1", U1, "pdf", "old", kind="transient", now=T1)
    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)
    lj_archiver.clear_format_failure(loaded, "1", "pdf")
    lj_archiver.record_format_failure(
        loaded, "1", U1, "pdf", "new", kind="transient", now=T9)
    save_checkpoint(tmp_path, loaded)
    rec = load_checkpoint(tmp_path)["post_failures"]["1"]
    assert rec["formats"]["pdf"]["last_error"] == "new"
    assert rec["formats"]["pdf"]["attempts"] == 1


# --- _checkpoint_lock --------------------------------------------------------

def test_lock_file_created_and_reacquirable(tmp_path):
    lock_file = tmp_path / (lj_archiver.CHECKPOINT_FILE + ".lock")
    with _checkpoint_lock(tmp_path):
        assert lock_file.is_file()
    # Re-acquiring after release must not block (in-process).
    with _checkpoint_lock(tmp_path):
        assert lock_file.is_file()


def test_lock_actually_excludes_second_fd_while_held(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    with _checkpoint_lock(tmp_path):
        probe = open(tmp_path / (lj_archiver.CHECKPOINT_FILE + ".lock"),
                     "a+")
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            probe.close()
    # After release a non-blocking flock succeeds.
    probe = open(tmp_path / (lj_archiver.CHECKPOINT_FILE + ".lock"), "a+")
    try:
        fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
    finally:
        probe.close()


# --- save_checkpoint: two-process simulation ---------------------------------

def test_two_loaded_copies_save_sequentially_disk_is_union(tmp_path):
    seed = _cp(posts=[{"url": U1, "date": "2024-01-01"},
                      {"url": U2, "date": "2024-01-02"}])
    lj_archiver.merge_month_posts(
        seed, "2024-01",
        [{"url": U1, "date": "2024-01-01"}, {"url": U2, "date": "2024-01-02"}],
        T0)
    save_checkpoint(tmp_path, seed)

    cp_a = load_checkpoint(tmp_path)
    cp_b = load_checkpoint(tmp_path)

    # Process A: post 1 PDF done + month 2024-01 fetched successfully.
    lj_archiver.add_unique(cp_a, "pdf_done", U1)
    lj_archiver.merge_month_posts(
        cp_a, "2024-01", [{"url": U1, "date": "2024-01-01"}], T9)

    # Process B (stale copy): post 2 MD done + a format failure.
    lj_archiver.add_unique(cp_b, "md_done", U2)
    lj_archiver.record_format_failure(
        cp_b, "2", U2, "md", "boom", kind="transient", now=T3)

    save_checkpoint(tmp_path, cp_a)
    save_checkpoint(tmp_path, cp_b)

    raw = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))
    assert raw["pdf_done"] == [U1]
    assert raw["md_done"] == [U2]
    assert raw["post_failures"]["2"]["formats"]["md"]["last_error"] \
        == "boom"
    assert "1" in raw["months"]["2024-01"]["known_posts"]
    assert "2" in raw["months"]["2024-01"]["known_posts"]
    assert raw["meta"]["username"] == "alice"

    loaded = load_checkpoint(tmp_path)
    assert loaded["pdf_done"] == [U1]
    assert loaded["md_done"] == [U2]
    assert U2 in loaded["failed"] or "2" in loaded["post_failures"]

    # B's in-memory state converged to the union after its save.
    assert U1 in cp_b["pdf_done"]


def test_save_with_missing_or_corrupt_disk_file(tmp_path):
    cp = _cp(pdf_done=[U1])
    save_checkpoint(tmp_path, cp)
    # Corrupt the disk file: the next save must not crash and the
    # in-memory state must win.
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        "{ corrupt", encoding="utf-8")
    save_checkpoint(tmp_path, cp)
    assert load_checkpoint(tmp_path)["pdf_done"] == [U1]


def test_save_converges_memory_and_strips_privates(tmp_path):
    cp = _cp(pdf_done=[U1])
    cp["_session_state"] = {"n": 1}
    save_checkpoint(tmp_path, cp)
    # Private key kept in memory (converged), absent from disk.
    assert cp["_session_state"] == {"n": 1}
    raw = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))
    assert "_session_state" not in raw
    assert raw["pdf_done"] == [U1]


def test_failed_save_does_not_mutate_caller(tmp_path, monkeypatch):
    import os as _os

    cp = _cp(pdf_done=[U1])
    before = copy.deepcopy(cp)

    def failing_replace(src, dst):
        raise OSError("simulated replace failure")

    with monkeypatch.context() as mp:
        mp.setattr(_os, "replace", failing_replace)
        with pytest.raises(OSError, match="simulated replace failure"):
            save_checkpoint(tmp_path, cp)
    assert cp == before
    assert not (tmp_path / lj_archiver.CHECKPOINT_FILE).exists()
    # Lock was released despite the failure: a normal save works.
    save_checkpoint(tmp_path, cp)
    assert load_checkpoint(tmp_path)["pdf_done"] == [U1]


def test_sequential_saves_same_process_no_deadlock(tmp_path):
    cp = _cp()
    for url in (U1, U2, U3):
        lj_archiver.add_unique(cp, "checked", url)
        save_checkpoint(tmp_path, cp)
    assert load_checkpoint(tmp_path)["checked"] == [U1, U2, U3]

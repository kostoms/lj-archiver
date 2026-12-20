"""Multi-process archiving tests (checkpoint lock+merge, claims, ...).

Sections: P1 checkpoint lock + merge-on-save (below), then P2 claims
and P3 sqlite/epub concurrency append their tests to this file.
"""

import asyncio
import copy
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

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

def _tomb(**over):
    tomb = {"failed": {}, "failures": {}, "pending": {}}
    tomb.update(over)
    return tomb


def test_merge_tombstoned_pending_not_resurrected():
    disk = _cp(pending_revisions={"1": {"fingerprint": "d"},
                                  "2": {"fingerprint": "d2"}})
    memory = _cp(pending_revisions={}, tombstones=_tomb(pending={"1": T9}))
    merged = merge_checkpoints(disk, memory)
    assert merged["pending_revisions"] == {"2": {"fingerprint": "d2"}}


def test_merge_tombstoned_failed_not_resurrected():
    disk = _cp(failed=[U1, {"url": U2, "reason": "x"}])
    memory = _cp(failed=[], tombstones=_tomb(failed={U1: T9}))
    merged = merge_checkpoints(disk, memory)
    assert merged["failed"] == [{"url": U2, "reason": "x"}]


def test_merge_tombstoned_post_failure_format_dropped():
    disk = _cp(post_failures={"1": {
        "url": U1,
        "formats": {"pdf": {"attempts": 1, "last_try": T1},
                    "md": {"attempts": 1, "last_try": T1}}}})
    memory = _cp(tombstones=_tomb(failures={"1|pdf": T9}))
    merged = merge_checkpoints(disk, memory)
    # pdf tombstoned away; md (disk-only) survives the union.
    assert set(merged["post_failures"]["1"]["formats"]) == {"md"}
    # Tombstoning the last remaining format drops the post entirely.
    memory = _cp(tombstones=_tomb(failures={"1|pdf": T9, "1|md": T9}))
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
    lj_archiver._record_tombstone(loaded, "pending", "1")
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


def test_save_checkpoint_fail_closed_when_flock_raises(
        tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    cp = _cp(pdf_done=[U1])
    save_checkpoint(tmp_path, cp)
    before = (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes()
    cp2 = load_checkpoint(tmp_path)
    lj_archiver.add_unique(cp2, "pdf_done", U2)

    def boom(_fd, _op):
        raise OSError("lock syscall failed")

    monkeypatch.setattr(fcntl, "flock", boom)
    with pytest.raises(RuntimeError, match="cannot lock checkpoint"):
        save_checkpoint(tmp_path, cp2)
    assert (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes() == before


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


# ===========================================================================
# P2 (M1): per-post flock claims + loop integration. Lease/heartbeat/
# staleness machinery deleted: _pid_alive, touch_own_claims,
# _claim_heartbeat_*, _sweep_stale_claims, CLAIM_* constants gone.
# ===========================================================================

LIVE_PID = 987654


@pytest.fixture(autouse=True)
def _isolate_own_claims():
    registry = getattr(lj_archiver, "_OWN_CLAIMS", None)

    def _reset():
        if registry:
            for fh in list(registry.values()):
                try:
                    fh.close()
                except Exception:
                    pass
            registry.clear()

    _reset()
    yield
    _reset()


def _write_claim(tmp_path, identity, pid, mtime_age=None, raw=None):
    path = lj_archiver._claim_path(tmp_path, identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
    else:
        path.write_text(json.dumps(
            {"pid": pid, "started_at": lj_archiver._utc_now_iso()}),
            encoding="utf-8")
    if mtime_age is not None:
        old = time.time() - mtime_age
        os.utime(path, (old, old))
    return path


def _flock_claim(tmp_path, identity):
    """Raw flock holder simulating a peer process: (path, fh)."""
    fcntl = pytest.importorskip("fcntl")
    path = lj_archiver._claim_path(tmp_path, identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return path, fh


def _read_lock_pid(path):
    return json.loads(path.read_text(encoding="utf-8"))["pid"]


def _log_text(tmp_path):
    parts = []
    for log_path in sorted((tmp_path / "logs").glob("archiver_*.log")):
        parts.append(
            log_path.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


# --- claim path -----------------------------------------------------------------

def test_claim_path_stable_and_short_for_long_identity(tmp_path):
    long_identity = "https://alice.livejournal.com/2020/01/01/" \
        + "x" * 300 + ".html"
    path_a = lj_archiver._claim_path(tmp_path, long_identity)
    path_b = lj_archiver._claim_path(tmp_path, long_identity)
    assert path_a == path_b
    assert path_a.parent == tmp_path / ".claims"
    assert len(path_a.name) <= 40
    assert path_a.suffix == ".lock"
    other = lj_archiver._claim_path(tmp_path, long_identity + "y")
    assert other != path_a


# --- acquire_post_claim (flock) -------------------------------------------------

def test_acquire_creates_lock_file_with_diagnostic_pid(tmp_path):
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1", pid=111) == "acquired"
    path = lj_archiver._claim_path(tmp_path, "post:1")
    assert path.is_file()
    assert path.suffix == ".lock"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["pid"] == 111
    assert data["started_at"]
    lj_archiver.release_post_claim(tmp_path, "post:1", pid=111)


def test_acquire_default_pid_is_own_process(tmp_path):
    assert lj_archiver.acquire_post_claim(tmp_path, "post:1") == "acquired"
    assert _read_lock_pid(
        lj_archiver._claim_path(tmp_path, "post:1")) == os.getpid()
    lj_archiver.release_post_claim(tmp_path, "post:1")


def test_acquire_busy_when_flock_held_by_other_fd(tmp_path):
    # flock conflicts are per open-file-description, even in-process:
    # acquire's own open()+flock must report "busy" while a raw fd
    # holds the lock, and succeed once that fd is closed.
    _path, fh = _flock_claim(tmp_path, "post:1")
    try:
        assert lj_archiver.acquire_post_claim(
            tmp_path, "post:1") == "busy"
    finally:
        fh.close()
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1") == "acquired"
    lj_archiver.release_post_claim(tmp_path, "post:1")


def test_acquire_reentrant_when_registered(tmp_path):
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1", pid=111) == "acquired"
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1", pid=111) == "acquired"
    lj_archiver.release_post_claim(tmp_path, "post:1", pid=111)
    assert lj_archiver._claim_path(
        tmp_path, "post:1") not in lj_archiver._OWN_CLAIMS


def test_release_frees_lock_and_file_remains(tmp_path):
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1", pid=111) == "acquired"
    lj_archiver.release_post_claim(tmp_path, "post:1", pid=111)
    path = lj_archiver._claim_path(tmp_path, "post:1")
    # Stable lock files are never deleted by release.
    assert path.is_file()
    assert path not in lj_archiver._OWN_CLAIMS
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1", pid=222) == "acquired"
    lj_archiver.release_post_claim(tmp_path, "post:1", pid=222)


def test_simulated_crash_raw_close_frees_lock(tmp_path):
    assert lj_archiver.acquire_post_claim(tmp_path, "post:1") == "acquired"
    path = lj_archiver._claim_path(tmp_path, "post:1")
    fh = lj_archiver._OWN_CLAIMS[path]
    fd = fh.fileno()
    del lj_archiver._OWN_CLAIMS[path]
    os.close(fd)  # crash: fd closed without unlock/release bookkeeping
    try:
        fh.close()
    except Exception:
        pass
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1") == "acquired"
    lj_archiver.release_post_claim(tmp_path, "post:1")


def test_acquire_fs_error_raises_oserror_not_busy(tmp_path):
    (tmp_path / ".claims").write_text("not a dir", encoding="utf-8")
    with pytest.raises(OSError):
        lj_archiver.acquire_post_claim(tmp_path, "post:1")


# --- release_post_claim -----------------------------------------------------------

def test_release_missing_is_noop(tmp_path):
    # No .claims dir at all, and a dir without the lock file.
    lj_archiver.release_post_claim(tmp_path, "post:nope", pid=111)
    (tmp_path / ".claims").mkdir(parents=True, exist_ok=True)
    lj_archiver.release_post_claim(tmp_path, "post:nope", pid=111)
    assert not lj_archiver._OWN_CLAIMS


def test_release_all_own_claims_frees_locks(tmp_path):
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1") == "acquired"
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:2") == "acquired"
    lj_archiver._release_all_own_claims()
    assert not lj_archiver._OWN_CLAIMS
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:1") == "acquired"
    lj_archiver._release_all_own_claims()
    # Lock files themselves remain (stable, never deleted).
    assert lj_archiver._claim_path(tmp_path, "post:1").is_file()
    assert lj_archiver._claim_path(tmp_path, "post:2").is_file()


# --- run() integration --------------------------------------------------------------

def test_run_skips_post_claimed_by_peer_then_processes_after_unlock(
        tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url1 = "https://alice.livejournal.com/2020/01/01/1.html"
    url2 = "https://alice.livejournal.com/2020/01/02/2.html"
    post1, post2 = _post(url1), _post(url2)
    calls = _setup_with_posts(
        tmp_path, monkeypatch, [post1, post2], {url1: True, url2: True})
    identity1 = lj_archiver.post_identity_key(post1)
    claim1, peer_fh = _flock_claim(tmp_path, identity1)
    monkeypatch.setattr(lj_archiver, "LJ_CLAIM_WAIT_SECONDS", 0)
    try:
        # M4: the reclaim pass retries the skipped post, finds it
        # still claimed, and counts it as failed -> exit 1.
        assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
        assert calls == [url2]
        log = _log_text(tmp_path)
        assert "Skipped (claimed by another process): 1" in log
        # Peer lock file and our own (released) lock file both remain.
        assert claim1.is_file()
        assert lj_archiver._claim_path(
            tmp_path, lj_archiver.post_identity_key(post2)).is_file()
    finally:
        peer_fh.close()
    # Second run after the peer released (fd closed): post processed.
    calls2 = _setup_with_posts(
        tmp_path, monkeypatch, [post1, post2], {url1: True, url2: True})
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert calls2 == [url1, url2]


def test_run_processes_post_with_unlocked_lock_file(tmp_path, monkeypatch):
    # A leftover .lock file whose flock is free (owner crashed) no
    # longer blocks: flock just succeeds on the stable file.
    from test_run import _make_args, _post, _setup_with_posts

    url1 = "https://alice.livejournal.com/2020/01/01/1.html"
    url2 = "https://alice.livejournal.com/2020/01/02/2.html"
    post1, post2 = _post(url1), _post(url2)
    calls = _setup_with_posts(
        tmp_path, monkeypatch, [post1, post2], {url1: True, url2: True})
    _write_claim(tmp_path, lj_archiver.post_identity_key(post1), LIVE_PID)

    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert calls == [url1, url2]
    assert "Skipped (claimed by another process)" not in _log_text(
        tmp_path)
    claims_dir = tmp_path / ".claims"
    assert not list(claims_dir.glob("*.claim"))


def test_run_claim_oserror_counts_post_failed(tmp_path, monkeypatch):
    # .claims as a regular file: acquire raises OSError -> honest
    # per-post failure (exit 1, archive not attempted), never a skip.
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    calls = _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                              {url: True})
    (tmp_path / ".claims").write_text("not a dir", encoding="utf-8")

    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert calls == []
    log = _log_text(tmp_path)
    assert "Skipped (claimed by another process)" not in log
    saved = load_checkpoint(tmp_path)
    reasons = [str(e.get("reason") or e) if isinstance(e, dict) else str(e)
               for e in saved.get("failed") or []]
    assert any(url in r or url in str(saved.get("failed")) for r in reasons) \
        or any(url in str(e) for e in (saved.get("failed") or []))


def test_run_no_skipped_line_when_nothing_skipped(tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    calls = _setup_with_posts(
        tmp_path, monkeypatch, [_post(url)], {url: True})
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert calls == [url]
    assert "Skipped (claimed by another process)" not in _log_text(
        tmp_path)


# --- read-only: never claims ----------------------------------------------------------

def test_readonly_run_leaves_preexisting_claim_untouched(
        tmp_path, monkeypatch):
    from test_readonly import _run_level_setup, _snapshot

    args, url = _run_level_setup(tmp_path, monkeypatch, with_book=True)
    post = {"url": url}
    claim = _write_claim(
        tmp_path, lj_archiver.post_identity_key(post), LIVE_PID)
    before_bytes = claim.read_bytes()
    before = _snapshot(tmp_path)
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert _snapshot(tmp_path) == before
    assert claim.read_bytes() == before_bytes


def test_readonly_run_creates_no_claims_dir(tmp_path, monkeypatch):
    from test_readonly import _run_level_setup, _snapshot

    args, _url = _run_level_setup(tmp_path, monkeypatch, with_book=True)
    before = _snapshot(tmp_path)
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert not (tmp_path / ".claims").exists()
    assert _snapshot(tmp_path) == before


# --- recovery integration ------------------------------------------------------------

def _recovery_fake_archive(calls):
    async def fake_archive_post(context, post_info, base_dir,
                                checkpoint, **kwargs):
        calls.append(post_info["url"])
        lj_archiver.clear_format_failure(
            checkpoint, lj_archiver.post_identity_key(post_info), "pdf")
        return {"pdf": "created"}
    return fake_archive_post


def test_recovery_skips_post_claimed_by_peer(tmp_path, monkeypatch):
    from test_recovery import (
        _Holder, _install_browser, _make_args as _rec_args,
        _run_log_text, _seed_checkpoint)

    _install_browser(monkeypatch, _Holder())
    post = {"url": U1, "date": "2025-01-02", "time": "10:00", "title": "T"}
    _seed_checkpoint(
        tmp_path, [post], [(post, "pdf", "boom", "transient")])
    _claim, peer_fh = _flock_claim(
        tmp_path, lj_archiver.post_identity_key(post))
    calls = []
    monkeypatch.setattr(
        lj_archiver, "archive_post", _recovery_fake_archive(calls))
    try:
        assert asyncio.run(lj_archiver.run(_rec_args(tmp_path))) == 0
    finally:
        peer_fh.close()
    assert calls == []
    assert "Skipped (claimed by another process): 1" in _run_log_text(
        tmp_path)
    assert lj_archiver._claim_path(
        tmp_path, lj_archiver.post_identity_key(post)).is_file()


def test_recovery_processes_post_with_unlocked_lock_file(
        tmp_path, monkeypatch):
    from test_recovery import (
        _Holder, _install_browser, _make_args as _rec_args,
        _seed_checkpoint)

    _install_browser(monkeypatch, _Holder())
    post = {"url": U1, "date": "2025-01-02", "time": "10:00", "title": "T"}
    _seed_checkpoint(
        tmp_path, [post], [(post, "pdf", "boom", "transient")])
    _write_claim(
        tmp_path, lj_archiver.post_identity_key(post), LIVE_PID)
    calls = []
    monkeypatch.setattr(
        lj_archiver, "archive_post", _recovery_fake_archive(calls))
    assert asyncio.run(lj_archiver.run(_rec_args(tmp_path))) == 0
    assert calls == [U1]
    # Stable lock file remains after release (never deleted).
    assert lj_archiver._claim_path(
        tmp_path, lj_archiver.post_identity_key(post)).is_file()


def test_recovery_claim_oserror_counts_still_failed(tmp_path, monkeypatch):
    from test_recovery import (
        _Holder, _install_browser, _make_args as _rec_args,
        _run_log_text, _seed_checkpoint)

    _install_browser(monkeypatch, _Holder())
    post = {"url": U1, "date": "2025-01-02", "time": "10:00", "title": "T"}
    _seed_checkpoint(
        tmp_path, [post], [(post, "pdf", "boom", "transient")])
    (tmp_path / ".claims").write_text("not a dir", encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        lj_archiver, "archive_post", _recovery_fake_archive(calls))
    assert asyncio.run(lj_archiver.run(_rec_args(tmp_path))) == 1
    assert calls == []
    assert "Still failed" in _run_log_text(tmp_path)


# --- month claims in collect_due_months -----------------------------------------------

def test_collect_due_months_skips_month_claimed_by_peer(
        tmp_path, monkeypatch):
    from datetime import date

    from lj_archiver import _empty_checkpoint, collect_due_months
    from test_collect_posts import RoutingPage, _one_post_html

    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    _peer_path, peer_fh = _flock_claim(tmp_path, "month:2026-03")
    html = {(2026, m): _one_post_html(2026, m) for m in range(1, 7)}
    page = RoutingPage(html)
    cp = _empty_checkpoint()
    try:
        posts = asyncio.run(collect_due_months(
            page, "https://example.livejournal.com", cp, tmp_path, "alice",
            2026, 2026, today=date(2026, 6, 15)))
    finally:
        peer_fh.close()
    visited = [u for u in page.goto_calls]
    assert not any("/2026/03/" in u for u in visited)
    assert any("/2026/01/" in u for u in visited)
    assert any("/2026/06/" in u for u in visited)
    # A claimed month is neither fetched nor recorded as failed.
    assert cp.get("_failed_months") == []
    assert "2026-03" not in cp.get("months", {})
    assert posts
    # Fetched months released their locks (files remain); peer's too.
    assert lj_archiver._claim_path(
        tmp_path, "month:2026-03").is_file()
    assert lj_archiver._claim_path(
        tmp_path, "month:2026-01").is_file()
    assert not lj_archiver._OWN_CLAIMS


def test_collect_due_months_claim_oserror_records_month_failure(
        tmp_path, monkeypatch):
    from datetime import date

    from lj_archiver import _empty_checkpoint, collect_due_months
    from test_collect_posts import RoutingPage

    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    (tmp_path / ".claims").write_text("not a dir", encoding="utf-8")
    page = RoutingPage()
    cp = _empty_checkpoint()
    asyncio.run(collect_due_months(
        page, "https://example.livejournal.com", cp, tmp_path, "alice",
        2026, 2026, today=date(2026, 6, 15)))
    assert page.goto_calls == []
    assert "2026-03" in (cp.get("_failed_months") or [])
    assert cp["months"]["2026-03"]["last_attempt"]["status"] == "failed"


def test_collect_due_months_save_false_creates_no_claims(
        tmp_path, monkeypatch):
    from datetime import date

    from lj_archiver import _empty_checkpoint, collect_due_months
    from test_collect_posts import RoutingPage

    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    asyncio.run(collect_due_months(
        RoutingPage(), "https://example.livejournal.com", cp, tmp_path,
        "alice", 2026, 2026, today=date(2026, 6, 15), save=False))
    assert not (tmp_path / ".claims").exists()


# ===========================================================================
# P3: SQLite/EPUB concurrency hardening (busy_timeout/WAL, EPUB tmp names)
# ===========================================================================

def _p3_entry(post_id, i):
    return {"id": post_id,
            "url": f"https://alice.livejournal.com/2024/07/01/"
                   f"{post_id}.html",
            "title": f"Post {post_id}",
            "date": f"2024-07-{(i % 28) + 1:02d} 10:00",
            "html": "<p>x</p>"}


def _p3_image(i, letter):
    return {"ordinal": 1,
            "source_url": f"https://example.com/{letter}{i}.jpg",
            "local_name": f"{letter}{i}.jpg", "status": "downloaded",
            "data": f"IMG-{letter}-{i}".encode(),
            "error": "", "attempts": 1}


def _sidecars(tmp_path, year=2024):
    db = lj_archiver.epub_db_path(tmp_path, year)
    return (tmp_path / "epub" / str(year) / "epub-data"
            / (db.name + "-wal"),
            tmp_path / "epub" / str(year) / "epub-data"
            / (db.name + "-shm"))


def test_two_writer_stores_interleave_upserts_no_lock_errors(tmp_path):
    store_a = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    store_b = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    try:
        # Both writer connections wait out contention (30s) instead
        # of failing with "database is locked".
        for store in (store_a, store_b):
            busy = store._conn.execute(
                "PRAGMA busy_timeout").fetchone()[0]
            assert busy == 30000
        for i in range(25):
            store_a.upsert_post(
                _p3_entry(f"a-{i}", i), [_p3_image(i, "a")])
            store_b.upsert_post(
                _p3_entry(f"b-{i}", i), [_p3_image(i, "b")])
    finally:
        store_a.close()
        store_b.close()

    db = lj_archiver.epub_db_path(tmp_path, 2024)
    raw = sqlite3.connect(str(db))
    try:
        mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == "wal"
        count = raw.execute(
            "SELECT COUNT(*) FROM posts").fetchone()[0]
        assert count == 50
    finally:
        raw.close()

    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert len(store.list_posts()) == 50
        sha_a0 = hashlib.sha256(b"IMG-a-0").hexdigest()
        assert store.get_post("a-0")["images"][0][
            "image_sha256"] == sha_a0
        sha_b24 = hashlib.sha256(b"IMG-b-24").hexdigest()
        assert store.get_post("b-24")["images"][0][
            "image_sha256"] == sha_b24


def test_readonly_store_on_wal_db_works_and_leaves_no_sidecars(
        tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=True) as store:
        pid = store.upsert_post(
            _p3_entry("ro-1", 0), [_p3_image(0, "r")])
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    wal, shm = _sidecars(tmp_path)
    # Last writer close checkpoints and removes the sidecars.
    assert not wal.exists() and not shm.exists()
    raw = sqlite3.connect(str(db))
    try:
        mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        raw.close()
    assert mode == "wal"
    before = db.read_bytes()

    ro = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    assert ro.missing is False
    busy = ro._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert busy == 30000
    post = ro.get_post(pid)
    assert post["title"] == "Post ro-1"
    ok, _reason = ro.verify_post(pid)
    assert ok is True
    ro.close()

    # Read-only zero-modification guarantee on a WAL database: a
    # mode=ro open may transiently create -wal/-shm, but closing the
    # store must leave the tree exactly as it was.
    assert db.read_bytes() == before
    assert not wal.exists() and not shm.exists()


def test_readonly_close_while_writer_active_does_not_disturb(
        tmp_path):
    writer = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    pid1 = writer.upsert_post(_p3_entry("live-1", 0), [_p3_image(0, "l")])
    # A read-only store closing while the writer is still open must
    # not disturb the writer (its WAL sidecar cleanup is a probe
    # connection, and SQLite only removes sidecars when the probe
    # is the last connection).
    ro = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    assert ro.get_post(pid1)["title"] == "Post live-1"
    ro.close()
    pid2 = writer.upsert_post(_p3_entry("live-2", 1), [_p3_image(1, "l")])
    writer.close()

    wal, shm = _sidecars(tmp_path)
    assert not wal.exists() and not shm.exists()
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=False) as store:
        assert store.get_post(pid1) is not None
        assert store.get_post(pid2) is not None
        assert len(store.list_posts()) == 2
    assert not wal.exists() and not shm.exists()


def test_readonly_store_missing_db_creates_no_db_file(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    assert store.missing is True
    assert store.get_post("whatever") is None
    assert store.list_posts() == []
    store.close()
    assert not lj_archiver.epub_db_path(tmp_path, 2024).exists()
    assert not (tmp_path / "epub").exists()


def test_build_year_epub_tmp_path_unique_per_build(
        tmp_path, monkeypatch):
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=True) as store:
        pid = store.upsert_post(_p3_entry("epub-1", 0), [])
    target = lj_archiver.epub_book_path(tmp_path, "alice", 2024)

    real_replace = os.replace
    replaced = []

    def spy(src, dst):
        replaced.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    report1 = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid])
    report2 = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid])
    assert report1["status"] == report2["status"] == "SUCCESS"
    assert target.is_file()

    book_srcs = [src for src, dst in replaced if dst == target]
    assert len(book_srcs) == 2
    # Two builds (e.g. two processes building the same year) must
    # never share a tmp path.
    assert book_srcs[0] != book_srcs[1]
    for src in book_srcs:
        assert src.parent == target.parent
        assert src.name.startswith(".")
        assert ".tmp." in src.name
        assert str(os.getpid()) in src.name
    leftovers = [p for p in target.parent.iterdir()
                 if ".tmp." in p.name]
    assert leftovers == []


# --- legacy *.claim litter cleanup -------------------------------------------------------

def test_cleanup_legacy_removes_only_claim_files(tmp_path):
    claims = tmp_path / ".claims"
    claims.mkdir(parents=True)
    legacy = claims / "abc123.claim"
    lock = claims / "def456.lock"
    legacy.write_text("{}", encoding="utf-8")
    lock.write_text("{}", encoding="utf-8")
    lj_archiver._cleanup_legacy_claim_files(tmp_path)
    assert not legacy.exists()
    assert lock.is_file()


def test_cleanup_legacy_missing_dir_is_noop(tmp_path):
    lj_archiver._cleanup_legacy_claim_files(tmp_path)
    assert not (tmp_path / ".claims").exists()


def test_run_cleans_legacy_claim_files_at_start(tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    calls = _setup_with_posts(
        tmp_path, monkeypatch, [_post(url)], {url: True})
    claims = tmp_path / ".claims"
    claims.mkdir(parents=True, exist_ok=True)
    legacy = claims / "leftover.claim"
    legacy.write_text("{}", encoding="utf-8")
    stable = claims / "stable.lock"
    stable.write_text("", encoding="utf-8")
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert calls == [url]
    assert not legacy.exists()
    assert stable.is_file()


def test_readonly_run_does_not_clean_legacy_claims(tmp_path, monkeypatch):
    from test_readonly import _run_level_setup

    args, _url = _run_level_setup(tmp_path, monkeypatch, with_book=True)
    claims = tmp_path / ".claims"
    claims.mkdir(parents=True, exist_ok=True)
    legacy = claims / "leftover.claim"
    legacy.write_text("{}", encoding="utf-8")
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert legacy.is_file()


# ===========================================================================
# M3: persisted checkpoint tombstones (no stale-peer resurrection)
# ===========================================================================

T5 = "2025-01-05T00:00:00+00:00"
T6 = "2025-01-06T00:00:00+00:00"


def _freeze_now(monkeypatch, ts):
    monkeypatch.setattr(lj_archiver, "_utc_now_iso", lambda: ts)


def _raw(tmp_path):
    return json.loads((tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
        encoding="utf-8"))


def test_empty_checkpoint_shape_includes_tombstones():
    assert _empty_checkpoint()["tombstones"] == {
        "failed": {}, "failures": {}, "pending": {}}


def test_tombstones_persisted_on_clear_and_reload(tmp_path, monkeypatch):
    cp = _cp()
    lj_archiver.record_format_failure(
        cp, "1", U1, "pdf", "boom", kind="transient", now=T1)
    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)
    _freeze_now(monkeypatch, T2)
    lj_archiver.clear_format_failure(loaded, "1", "pdf")
    save_checkpoint(tmp_path, loaded)
    raw = _raw(tmp_path)
    assert raw["tombstones"]["failures"] == {"1|pdf": T2}
    assert raw["tombstones"]["failed"] == {U1: T2}
    assert load_checkpoint(tmp_path)["tombstones"]["failures"] == {
        "1|pdf": T2}


def test_stale_peer_does_not_resurrect_cleared_failure(tmp_path, monkeypatch):
    cp = _cp()
    lj_archiver.record_format_failure(
        cp, "1", U1, "pdf", "boom", kind="transient", now=T1)
    save_checkpoint(tmp_path, cp)
    proc_b = load_checkpoint(tmp_path)  # loaded before A's clear
    proc_a = load_checkpoint(tmp_path)
    _freeze_now(monkeypatch, T2)
    lj_archiver.clear_format_failure(proc_a, "1", "pdf")
    save_checkpoint(tmp_path, proc_a)
    save_checkpoint(tmp_path, proc_b)
    raw = _raw(tmp_path)
    assert raw["post_failures"] == {}
    assert U1 not in raw["failed"]
    assert raw["tombstones"]["failures"] == {"1|pdf": T2}


def test_newer_failure_survives_tombstone(tmp_path, monkeypatch):
    cp = _cp()
    lj_archiver.record_format_failure(
        cp, "1", U1, "pdf", "boom", kind="transient", now=T1)
    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)
    _freeze_now(monkeypatch, T2)
    lj_archiver.clear_format_failure(loaded, "1", "pdf")
    save_checkpoint(tmp_path, loaded)
    lj_archiver.record_format_failure(
        loaded, "1", U1, "pdf", "again", kind="transient", now=T3)
    save_checkpoint(tmp_path, loaded)
    rec = _raw(tmp_path)["post_failures"]["1"]
    assert rec["formats"]["pdf"]["last_error"] == "again"
    assert rec["formats"]["pdf"]["last_try"] == T3


def test_recording_after_clear_pops_tombstone(tmp_path, monkeypatch):
    cp = _cp()
    lj_archiver.record_format_failure(
        cp, "1", U1, "pdf", "boom", kind="transient", now=T1)
    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)
    _freeze_now(monkeypatch, T2)
    lj_archiver.clear_format_failure(loaded, "1", "pdf")
    lj_archiver.record_format_failure(
        loaded, "1", U1, "pdf", "new", kind="transient", now=T3)
    save_checkpoint(tmp_path, loaded)
    raw = _raw(tmp_path)
    assert raw["post_failures"]["1"]["formats"]["pdf"][
        "last_error"] == "new"
    assert raw["tombstones"]["failures"] == {}
    assert raw["tombstones"]["failed"] == {}
    assert U1 in raw["failed"]


def test_pending_merge_later_captured_at_wins_both_directions():
    disk = _cp(pending_revisions={"1": {"fingerprint": "disk",
                                        "captured_at": T5}})
    memory = _cp(pending_revisions={"1": {"fingerprint": "mem",
                                          "captured_at": T3}})
    merged = merge_checkpoints(disk, memory)
    # Stale memory must not overwrite the newer disk pending.
    assert merged["pending_revisions"]["1"]["fingerprint"] == "disk"
    merged = merge_checkpoints(memory, disk)
    assert merged["pending_revisions"]["1"]["fingerprint"] == "disk"


def test_tombstoned_pending_not_resurrected_by_stale_peer():
    tomb = {"failed": {}, "failures": {}, "pending": {"1": T6}}
    disk = _cp(pending_revisions={"1": {"fingerprint": "d",
                                        "captured_at": T5}},
               tombstones=copy.deepcopy(tomb))
    memory = _cp(pending_revisions={"1": {"fingerprint": "stale",
                                          "captured_at": T5}})
    merged = merge_checkpoints(disk, memory)
    assert merged["pending_revisions"] == {}
    assert merged["tombstones"]["pending"] == {"1": T6}


def test_failed_legacy_string_stale_peer_no_resurrect(tmp_path, monkeypatch):
    save_checkpoint(tmp_path, _cp(failed=[U1, U2]))
    stale = load_checkpoint(tmp_path)
    proc_a = load_checkpoint(tmp_path)
    _freeze_now(monkeypatch, T2)
    lj_archiver._clear_failed(proc_a, U1)
    save_checkpoint(tmp_path, proc_a)
    save_checkpoint(tmp_path, stale)
    raw = _raw(tmp_path)
    assert raw["failed"] == [U2]
    assert raw["tombstones"]["failed"] == {U1: T2}


def test_merge_tombstones_union_keeps_later_ts():
    disk = _cp(tombstones={"failed": {U1: T1}, "failures": {"1|pdf": T1},
                           "pending": {}})
    memory = _cp(tombstones={"failed": {}, "failures": {"1|pdf": T3,
                                                        "2|md": T2},
                             "pending": {"1": T2}})
    merged = merge_checkpoints(disk, memory)
    assert merged["tombstones"] == {
        "failed": {U1: T1}, "failures": {"1|pdf": T3, "2|md": T2},
        "pending": {"1": T2}}


def test_load_normalizes_partial_and_junk_tombstones(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps(
        {"schema": 2, "tombstones": {"failed": {U1: T2},
                                     "pending": "junk"}}),
        encoding="utf-8")
    assert load_checkpoint(tmp_path)["tombstones"] == {
        "failed": {U1: T2}, "failures": {}, "pending": {}}
    path.write_text(json.dumps({"schema": 2, "tombstones": "junk"}),
                    encoding="utf-8")
    assert load_checkpoint(tmp_path)["tombstones"] == {
        "failed": {}, "failures": {}, "pending": {}}


# ===========================================================================
# M4: atomic owner init, transactional SQLite migration, reclaim pass
# ===========================================================================

# --- atomic checkpoint owner init -------------------------------------------

def test_owner_init_persists_immediately_on_fresh_dir(tmp_path):
    cp = _empty_checkpoint()
    assert lj_archiver._ensure_checkpoint_owner(
        tmp_path, cp, "alice", 2020, 2021) is True
    # Disk meta is persisted NOW, not at the first later save.
    assert _raw(tmp_path)["meta"] == {
        "username": "alice", "start_year": 2020, "end_year": 2021}
    assert cp["meta"]["username"] == "alice"


def test_owner_init_second_user_refused_disk_unchanged(tmp_path):
    assert lj_archiver._ensure_checkpoint_owner(
        tmp_path, _empty_checkpoint(), "alice", 2020, 2021) is True
    before = (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes()
    cp_b = _empty_checkpoint()
    assert lj_archiver._ensure_checkpoint_owner(
        tmp_path, cp_b, "bob", 2020, 2021) is False
    assert (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes() == before
    assert _raw(tmp_path)["meta"]["username"] == "alice"


def test_owner_init_canonical_variant_proceeds(tmp_path):
    assert lj_archiver._ensure_checkpoint_owner(
        tmp_path, _empty_checkpoint(), "Alice_Smith", 2020, 2021) is True
    before = (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes()
    assert lj_archiver._ensure_checkpoint_owner(
        tmp_path, _empty_checkpoint(), "alice-smith", 2020, 2021) is True
    # The first writer's raw username stays on disk.
    assert (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes() == before
    assert _raw(tmp_path)["meta"]["username"] == "Alice_Smith"


def test_run_foreign_disk_owner_refused_before_browser(
        tmp_path, monkeypatch):
    from test_run import _make_args

    save_checkpoint(tmp_path, _cp(
        meta={"username": "bob", "start_year": 2020, "end_year": 2020}))
    before = (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes()

    def exploding_playwright():
        raise AssertionError("browser must not launch")

    monkeypatch.setattr(lj_archiver, "async_playwright",
                        exploding_playwright)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert (tmp_path / lj_archiver.CHECKPOINT_FILE).read_bytes() == before


# --- SQLite migration transaction ---------------------------------------------

_M4_V1_SCHEMA = """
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


def _seed_v1_db(tmp_path, year=2024):
    db = lj_archiver.epub_db_path(tmp_path, year)
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(_M4_V1_SCHEMA)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        conn.execute(
            "INSERT INTO posts VALUES ('abc', ?, 2024, 'T',"
            " '2024-03-10 10:00', '<p>hi</p>', ?, '2024-03-11T00:00:00Z')",
            ("https://alice.livejournal.com/abc.html",
             hashlib.sha256(b"<p>hi</p>").hexdigest()))
        conn.commit()
    finally:
        conn.close()
    return db


def test_migration_v1_db_opened_twice_sequentially(tmp_path):
    _seed_v1_db(tmp_path)
    for _ in range(2):
        with lj_archiver.YearEpubStore(tmp_path, 2024,
                                       create=True) as store:
            cols = [r[1] for r in store._conn.execute(
                "PRAGMA table_info(posts)")]
            assert len(cols) == len(set(cols))  # each column once
            for name, _decl in lj_archiver._SCHEMA_V2_POSTS_COLUMNS:
                assert name in cols
            img_cols = [r[1] for r in store._conn.execute(
                "PRAGMA table_info(post_images)")]
            for name, _decl in lj_archiver._SCHEMA_V2_POST_IMAGES_COLUMNS:
                assert name in img_cols
            assert store._read_schema_version() == "2"
            assert store.get_post("abc")["title"] == "T"


def test_migration_check_and_alter_inside_transaction(
        tmp_path, monkeypatch):
    _seed_v1_db(tmp_path)
    seen = []
    orig = lj_archiver.YearEpubStore._table_columns

    def spy(self, table):
        seen.append(self._conn.in_transaction)
        return orig(self, table)

    monkeypatch.setattr(lj_archiver.YearEpubStore, "_table_columns", spy)
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=True):
        pass
    assert seen and all(seen)  # BEGIN IMMEDIATE held during check+alter


def test_migration_tolerates_duplicate_column_race(tmp_path, monkeypatch):
    # A peer that migrated between our column check and ALTER leaves
    # us with a stale empty column snapshot: duplicate-column errors
    # must be swallowed as already-migrated, not crash the open.
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=True):
        pass
    orig = lj_archiver.YearEpubStore._table_columns
    calls = {"n": 0}

    def stale_once(self, table):
        calls["n"] += 1
        if calls["n"] == 1:
            return set()
        return orig(self, table)

    monkeypatch.setattr(lj_archiver.YearEpubStore, "_table_columns",
                        stale_once)
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=True) as store:
        cols = {r[1] for r in store._conn.execute(
            "PRAGMA table_info(posts)")}
        assert {"fingerprint", "pending_html"} <= cols
        assert store._read_schema_version() == "2"


# --- second-pass reclaim of skipped posts --------------------------------------

def _counting_acquire(mode):
    """Fake acquire_post_claim; mode: 'busy-then-real'|'busy'|'err2'."""
    real = lj_archiver.acquire_post_claim
    counts = {}
    order = []

    def fake(base_dir, identity, *args, **kwargs):
        counts[identity] = counts.get(identity, 0) + 1
        order.append(identity)
        if mode == "busy":
            return "busy"
        if counts[identity] == 1:
            return "busy"
        if mode == "err2":
            raise OSError("claims dir vanished")
        return real(base_dir, identity)

    return fake, counts, order


def test_run_reclaim_processes_post_released_after_first_pass(
        tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url1 = "https://alice.livejournal.com/2020/01/01/1.html"
    url2 = "https://alice.livejournal.com/2020/01/02/2.html"
    post1, post2 = _post(url1), _post(url2)
    calls = _setup_with_posts(
        tmp_path, monkeypatch, [post1, post2], {url1: True, url2: True})
    fake, _counts, _order = _counting_acquire("busy-then-real")
    monkeypatch.setattr(lj_archiver, "acquire_post_claim", fake)
    monkeypatch.setattr(lj_archiver, "LJ_CLAIM_WAIT_SECONDS", 0.1)

    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    # Main pass archived nothing (both busy); reclaim pass got both,
    # in original order.
    assert calls == [url1, url2]
    # First-pass skips still counted in the summary.
    assert "Skipped (claimed by another process): 2" in _log_text(tmp_path)


def test_run_reclaim_still_busy_counts_failed_exit1(tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    calls = _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                              {url: True})
    fake, _counts, _order = _counting_acquire("busy")
    monkeypatch.setattr(lj_archiver, "acquire_post_claim", fake)
    monkeypatch.setattr(lj_archiver, "LJ_CLAIM_WAIT_SECONDS", 0)

    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert calls == []  # archive_post never attempted
    log = _log_text(tmp_path)
    assert "Skipped (claimed by another process): 1" in log
    assert "Partially archived: 1" in log


def test_run_reclaim_strict_still_busy_stops_second_pass(
        tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url1 = "https://alice.livejournal.com/2020/01/01/1.html"
    url2 = "https://alice.livejournal.com/2020/01/02/2.html"
    post1, post2 = _post(url1), _post(url2)
    calls = _setup_with_posts(
        tmp_path, monkeypatch, [post1, post2], {url1: True, url2: True})
    fake, _counts, order = _counting_acquire("busy")
    monkeypatch.setattr(lj_archiver, "acquire_post_claim", fake)
    monkeypatch.setattr(lj_archiver, "LJ_CLAIM_WAIT_SECONDS", 0)
    args = _make_args(tmp_path)
    args.strict = True

    assert asyncio.run(lj_archiver.run(args)) == 1
    assert calls == []
    id1 = lj_archiver.post_identity_key(post1)
    id2 = lj_archiver.post_identity_key(post2)
    # First pass tries both; the reclaim pass stops after the first
    # still-busy post under --strict.
    assert order == [id1, id2, id1]


def test_run_reclaim_acquire_oserror_counts_failed(tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    calls = _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                              {url: True})
    fake, _counts, _order = _counting_acquire("err2")
    monkeypatch.setattr(lj_archiver, "acquire_post_claim", fake)
    monkeypatch.setattr(lj_archiver, "LJ_CLAIM_WAIT_SECONDS", 0.1)

    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert calls == []

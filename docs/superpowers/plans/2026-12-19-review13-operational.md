# Review13 Operational Fixes Plan (#32)

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the four review13 operational defects: reclaim-pass claim
waiting, per-process log identity, bounded/tie-safe tombstones, and
non-blocking Ghostscript/veraPDF validators.

**Architecture:** Keep the monolith. Add a bounded wait around the existing
flock claim (used by the reclaim pass only), make log filenames carry the PID
plus a collision-safe suffix, prune tombstone maps by a deterministic newest-N
rule, and move synchronous validator calls behind `asyncio.to_thread` while
leaving the synchronous public functions intact.

## Global constraints
- A failed/timed-out claim remains an honest failure; no false checkpoint
  `failed` entries while merely waiting.
- No changes to comment-refresh policy, publication locking or SQLite schema.
- Offline tests only; no real Ghostscript/veraPDF required.
- Production lines <= 88 characters.

### Task 1: Reclaim-pass claim wait
- [ ] Add `LJ_CLAIM_WAIT_SECONDS` (default 900) and `LJ_CLAIM_POLL_SECONDS`
      (default 3), clamped to 2..5 seconds.
- [ ] `acquire_post_claim(..., wait_seconds=0)` polls while busy; returns
      `"busy"` only at timeout. Default stays immediate for existing callers.
- [ ] Reclaim pass passes the configured wait; first pass stays non-blocking.
- [ ] Tests: neighbour releases before timeout -> acquired; timeout -> busy;
      no `_record_failure` while waiting; owner death -> acquired honestly.

### Task 2: Per-process logs
- [ ] Filename `archiver_<utcstamp>_<pid>_<uuid4hex>.log`, so two processes
      started in the same second cannot share a file.
- [ ] Include PID in the file format (`%(process)d`) and keep lazy creation.
- [ ] Tests: two `setup_logging` calls in one process/same second produce
      distinct filenames containing the PID; emitted rows carry the PID.

### Task 3: Bounded, tie-safe tombstones
- [ ] `_tombstone_drops` only drops when the tombstone is strictly newer than
      the entry (`tomb_ts > entry_ts`); equal-second writes survive.
- [ ] `_prune_tombstones` keeps the newest `LJ_TOMBSTONE_MAX_PER_SECTION`
      (default 2000) per section, deterministically, on save/merge.
- [ ] Tests: 5,000 entries prune to the cap; equal-second entry survives;
      strictly newer tombstone still drops; existing recovery semantics pass.

### Task 4: Async external validators
- [ ] Add `convert_pdf_to_pdfa_async` and `validate_pdfa_level_async`
      using `asyncio.to_thread`.
- [ ] Await them from the async archive paths; synchronous functions and
      timeouts are unchanged.
- [ ] Tests: event-loop ticker keeps running while a fake validator blocks;
      timeout/error results are preserved; call sites are async.

### Verification
- [ ] Targeted tests, full offline `pytest -q`, `pyflakes`,
      `py_compile`, `git diff --check`, `--help`, <=88 columns.

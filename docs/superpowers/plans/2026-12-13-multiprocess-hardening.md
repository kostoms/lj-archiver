# Multi-Process Hardening (review10) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Close every finding of review10 against the multi-process implementation (HEAD 8652d01): flock-based claims instead of the lease/takeover scheme, fail-closed checkpoint lock, generation-based EPUB publish consistency, persisted checkpoint tombstones, atomic owner init, race-safe SQLite migration, honest cross-format claim semantics, and mandatory REAL multiprocess tests.

**Tech Stack:** Python ≥3.9 stdlib (`fcntl.flock`/`msvcrt`, `sqlite3`), existing code. No new deps. Offline tests only.

## Global Constraints

- No CLI/env changes. Read-only still creates nothing.
- Subagents commit locally per task; controller verifies full suite + diff, pushes to Forgejo.
- Added lines ≤88; pyflakes clean on lj_archiver.py.

---

### Task M1: flock claims + fail-closed checkpoint lock

**Files:** Modify `lj_archiver.py`; rewrite claims tests in `tests/test_multiprocess.py`.

- Claim files `<base>/.claims/<sha32(identity)>.lock` are STABLE lock files, never deleted. `acquire_post_claim(base_dir, identity) -> 'acquired'|'busy'` (raises `OSError` on FS errors): open `a+`, `flock(LOCK_EX|LOCK_NB)`; would-block → close → `'busy'`; success → write diagnostic JSON `{pid, started_at}` (truncate+flush, errors only logged), keep fd in registry keyed by path (re-entrant same process → `'acquired'`). `release_post_claim` unlocks+closes fd, never unlinks, never raises. Crash/kill releases the OS lock automatically — no heartbeat, no staleness, no takeover window.
- Delete lease machinery: `touch_own_claims`, `_claim_heartbeat_loop`, `_claim_heartbeat_scope`, `_sweep_stale_claims`, `CLAIM_HEARTBEAT_INTERVAL`, `CLAIM_STALE_SECONDS`, `_pid_alive` (if unused elsewhere). `_release_all_own_claims` adapted to close fds; called at all scope exits (audit every acquire site pairs with release in `finally`).
- Loop integration: `'busy'` → existing skip paths (normal `skipped_shared`, recovery skipped rows, month claim skip). `OSError` from acquire → honest per-post failure (normal: failed_count + failure record + strict semantics; month: `record_month_failure`; recovery: still-failed row), never silent skip.
- Legacy litter: startup (writable modes) best-effort unlink of old `<base>/.claims/*.claim` files.
- `_checkpoint_lock` fail-closed: no fcntl/msvcrt or lock syscall raises `OSError` → `raise RuntimeError(...)` chained; save propagates (main FATAL exit 1). No more proceed-unlocked warning path.
- Tests: acquired→second fd busy; release→reacquire; simulated crash (close raw fd) → reacquire; `.claims` is a file → OSError not busy; fail-closed lock (monkeypatch flock to raise) → save raises RuntimeError, disk unchanged; run integration with flock-held claim. Flag every rewritten P2 claim test.

Commit: `fix: flock-based post claims (no lease/takeover race), fail-closed checkpoint lock`

### Task M2: EPUB source/published generations + snapshot build + publish lock

**Files:** Modify `lj_archiver.py` (YearEpubStore, build_year_epub, run EPUB stage, recovery rebuilds, stats); tests `tests/test_epub_store.py`/`tests/test_epub_yearly.py` + new cases in `tests/test_multiprocess.py`.

- DB `meta` gains `source_generation`, `published_generation` (int, default 0; schema stays '2', read default 0 for old DBs). EVERY mutation txn (upsert_post insert/update, promote_pending_revision, record_image_result, pending stores if they change source-of-truth, migration imports) bumps `source_generation` by 1 in the SAME transaction.
- `build_year_epub`: one snapshot read (BEGIN … COMMIT/ROLLBACK around all SELECTs; collect post rows + images + generation); build from snapshot only; publish under per-year flock (`epub/<year>/.epub-build.lock`, stable file): re-read `published_generation` and current generation inside lock — if published already == snapshot generation and book validates → skip replace; else os.replace, then bump `published_generation = snapshot generation` in a short txn (still under lock). Crash between replace and mark → next build re-validates book vs generation and re-marks without trusting the skip heuristic. Result report gains generations.
- Skip heuristic in run() replaced: rebuild year iff `source_generation != published_generation` OR book missing/invalid (`_validate_epub_book` vs snapshot ids). `_epub_changed_years` may remain as a hint but never as sole truth; cross-process DB generations decide.
- Tests: generation bumps on upsert/promote/image-result; build twice unchanged → second is no-op publish (published_generation unchanged, book mtime/content same); crash simulation: replace book file manually with valid book for gen N but published_generation=N-1 → next build re-marks published=N without error/duplicate; concurrent publish test belongs to M5 (spawn), unit here: lock held → second build waits/blocks briefly then succeeds (in-process thread test acceptable here; spawn in M5).

Commit: `fix: EPUB publish generations + snapshot reads + per-year publish lock`

### Task M3: persisted checkpoint tombstones

**Files:** Modify `lj_archiver.py` (checkpoint shape/load/save/merge, clear sites, pending store); tests `tests/test_multiprocess.py`, `tests/test_checkpoint.py`.

- checkpoint.json gains persisted `tombstones` section: `{failed: {url: ts}, format_failures: {"post|fmt": ts}, pending: {identity: ts}}` (ISO timestamps). `_clear_failed` / `clear_format_failure` / `_clear_ckpt_pending` / DB-pending clear sites record tombstones in the checkpoint dict (new private helper `_add_tombstone(cp, section, key)` also keeps session `_merge_tombstones` semantics replaced by persisted ones — remove session-only mechanism, migrate its producers).
- `merge_checkpoints`: tombstones union by key keeping max ts; application: remove failed urls / post_failures (post,format) / pending identities whose tombstone ts >= entry's relevant ts (failed: entry ts fields — legacy failed entries may lack ts → treat missing ts as oldest → tombstone wins; post_failures per-format last_try; pending captured_at). Stale peer's older pending must not overwrite newer confirmed state: pending merge winner by `captured_at` (later wins), tombstone ≥ captured_at removes.
- Backward compat: old checkpoints without `tombstones` → `{}`; old software reading new checkpoint ignores unknown key (documented; schema stays 2).
- Tests: two-process resurrection scenario (A clears failure, saves; stale B with old failure saves later → disk still cleared); pending captured_at ordering both directions; tombstone persists across save/load round-trip (present in JSON file).

Commit: `fix: persist checkpoint merge tombstones with timestamps (no stale-peer resurrection)`

### Task M4: atomic owner init + SQLite migration txn + skipped-post reclaim pass

**Files:** Modify `lj_archiver.py` (run() startup, YearEpubStore._migrate_schema_v2, _process_posts loop); tests.

- Owner init: in run() before browser, under `_checkpoint_lock`: re-read disk checkpoint; if meta username empty → set meta {username, start_year, end_year} and save immediately (atomic init); if foreign → existing refusal. Two fresh different-user runs: first init wins, second sees foreign at its locked re-check → refusal BEFORE any download. (Keep in-memory foreign check as fast path too.)
- `_migrate_schema_v2`: wrap check+ALTERs in `BEGIN IMMEDIATE` … `COMMIT` (rollback on error), re-check schema inside txn; concurrent creators on fresh DB serialize on sqlite write lock + busy_timeout.
- Skipped-post reclaim: after the post loop in normal mode, if `skipped_shared > 0`: second pass over the skipped posts (retry acquire; brief sleep 0 — immediate reclaim attempt only, no long waiting): acquired → process normally (same body); still busy → count as failed (honest exit 1, summary failed). Track skipped post_infos list during first pass. Recovery mode: rows skipped as busy at their phase are re-attempted once at phase end in `_run_recovery`; still busy → still-failed. (Per-format locks from review §5 considered and rejected in favour of post lock + this reclaim: a post processed by another pid with different formats is completed for THOSE formats; reclaim pass then processes missing requested formats in this run. Document in README M5.)
- Tests: owner-init race (two checkpoint dicts fresh, different users, locked init sequence → second refused; simulated sequentially with real lock file); migration race unit (two stores create same fresh DB sequentially/interleaved → no dup-column error); reclaim: claim held during first pass then released (fake archive_post releases after first loop? simulate: pre-lock claim, stub archive_post that unlocks on first call of another post... simpler: unit-test second pass by holding then releasing claim between passes via run-loop test with flock fd closed by the stub) → post processed in same run exit 0; still-busy at end → exit 1.

Commit: `fix: atomic owner init, transactional sqlite migration, reclaim pass for skipped posts`

### Task M5: real multiprocess tests + docs

**Files:** New `tests/test_multiprocess_real.py`; modify `README.md`, `README.ru.md`, `CHANGELOG.md`, plan-review notes.

- Real spawn tests (`multiprocessing` get_context('spawn') or subprocess of a helper script under tests/; children import lj_archiver with same pinned env; NO network/browser; use tmp dirs; Barrier/Event synchronisation; generous timeouts, join with timeout, terminate stragglers):
  1. claims: N=8 children race acquire same identity → exactly one 'acquired', rest 'busy'.
  2. crash recovery: child acquires + exits abruptly (os._exit) → parent acquires successfully.
  3. checkpoint: 16 children each save distinct done-posts/failures → final disk = union.
  4. fail-closed: child with monkeypatched flock failure → save raises, disk unchanged (in-child assert via exit code/output file).
  5. sqlite: 8 children create same year DB + upsert distinct posts concurrently → no errors, count == total.
  6. migration race: children open pre-v2-shaped DB (created by test with v1 schema) concurrently → all succeed, final schema v2.
  7. EPUB publish race: two children build same year concurrently (seeded DB) → book valid (`_validate_epub_book`), published_generation consistent; crash-after-replace (child killed between replace and mark via env-controlled hook? simpler: build, manually reset published_generation to old value in DB, rebuild → book valid + generation re-marked, no error).
  8. different formats (§5 scenario): child A flock-holds claim; main run() with fake archive_post... if full run() spawn too heavy, simulate two-process claim+reclaim semantics at helper level plus M4 unit tests; document.
  9. owner init: two children fresh dir different usernames via init helper → exactly one proceeds.
- Docs: README banner/parallel section updated (flock claims, lock files never deleted, fail-closed checkpoint, generations, reclaim pass, §5 semantics: post completed by peer for peer's formats; your missing formats processed by reclaim pass in same run); CHANGELOG 'Fixed (review10 pass)' bullets; remove heartbeat/180s/sweep mentions.
- Full suite incl. real-process tests; commit: `test: real multiprocess spawn tests for claims/checkpoint/sqlite/epub races; docs updated`

## Controller verification after each task
Full `venv/bin/python -m pytest -q`, pyflakes, diff spot-check, push. Close Forgejo issue after M5.

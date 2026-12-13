# Multi-Process Archiving into One Archive — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Any number of lj-archiver processes may run concurrently against ONE archive directory without conflicts and without duplicate post downloads: started downloads are marked with the owning process, dead owners' work is reclaimed.

**Architecture:** Three mechanisms. (1) Checkpoint saves become lock+merge: an exclusive advisory file lock (`checkpoint.json.lock`, `fcntl.flock`, `msvcrt` fallback) serialises save cycles; under the lock the on-disk checkpoint is re-read and merged with the in-memory state (`merge_checkpoints`), then written atomically — no lost updates. (2) Per-post claims are atomic claim files `<base>/.claims/<identity>.claim` created with `O_CREAT|O_EXCL`; content `{pid, started_at}`; heartbeat is the file mtime refreshed by a background asyncio task; a claim is stale when its pid is dead (`os.kill(pid, 0)`) or its heartbeat is older than the stale threshold — stale claims are taken over. (3) SQLite yearly stores get `busy_timeout` + WAL so concurrent writers wait instead of erroring; EPUB build temp files become unique per process.

**Tech Stack:** Python ≥3.9 stdlib (`fcntl`/`msvcrt`, `os.kill`, `sqlite3`), existing Playwright/asyncio code. No new dependencies.

## Global Constraints

- Existing CLI/env flags unchanged; multi-process safety is always on (no new opt-in flag).
- Read-only mode never creates claims, lock files, or any other files (zero-modification guarantee preserved).
- Claim files are the authoritative ownership mechanism (atomic `O_EXCL` is race-free; a `claims` dict inside whole-file-rewritten checkpoint.json would resurrect stale entries — deliberately rejected, to be explained in docs).
- All tests offline (conftest isolation: env pins, fake DNS, socket blocking); liveness is tested with fake pids + monkeypatched `_pid_alive`.
- Added lines ≤88 chars; `venv/bin/python -m pyflakes lj_archiver.py` clean; full suite green after every task.
- Subagents commit locally per task; controller verifies (full pytest + diff spot-check) and pushes to Forgejo origin.

## Review Focus

1. save_checkpoint callers all over the code (monthly, periodic, pending-immediate, final) — merge must be correct for every key, never resurrect deliberately cleared state (e.g. `pending_revisions` cleared, `failed` cleared by `_clear_failed`).
2. A crashed process leaves: its claim file, possibly a stale `checkpoint.json.lock` file (flock is released by OS on fd close — lock FILE may remain, that's fine), sqlite `-wal` files. Next runs must reclaim cleanly.
3. Heartbeat refresher must not outlive the run (cancel in finally) and must touch only own claims.
4. Read-only test that snapshots the whole archive tree must still pass (no `.claims/`, no `.lock` created).

---

### Task P1: Checkpoint lock + merge-on-save

**Files:**
- Modify: `lj_archiver.py` (`save_checkpoint`, new `merge_checkpoints`, lock helper)
- Test: `tests/test_multiprocess.py` (new), extend `tests/test_checkpoint.py` if needed

**Interfaces:**
- Produces: `_checkpoint_lock(base_dir)` context manager (exclusive, cross-process; `fcntl.flock` POSIX / `msvcrt.locking` Windows; best-effort no-op if neither available); `merge_checkpoints(disk: dict, memory: dict) -> dict` (pure); `save_checkpoint(base_dir, checkpoint)` now: acquire lock → re-read disk checkpoint raw (no migration side effects) → `merged = merge_checkpoints(disk, checkpoint)` → atomic write (existing tmp+fsync+replace) → replace caller's dict contents with merged (memory converges: `checkpoint.clear(); checkpoint.update(merged)`).
- Merge rules: done-lists (`pdf_done`, `md_done`, `warc_done`, `pdfa_done`, `checked`) union in disk order then memory extras; legacy `failed` union (strings; dict entries keyed by url kept from memory if present else disk); `months`: per month merge like `merge_month_posts` semantics — `known_posts` union by identity (later `last_seen` wins), `last_success` = later `fetched_at`, `last_attempt` = later `last_try` with `attempts` = max; `post_failures`: per post per format keep entry with more `attempts` (tie: later `last_try`); `artifacts`: union by post id, per format disk wins unless memory has same post+format with `generated_at` >= disk; `pending_revisions`: union by identity, memory wins (the process that just stored a pending revision owns it) — EXCEPT a pending revision cleared in memory-during-this-save must not resurrect: track cleared identities? Simpler rule: pending_revisions = disk entries minus identities in memory's `_pending_cleared` private set (maintained by `_clear_ckpt_pending`/`clear_pending_revision` call sites? — decide minimal: union, memory value wins; a cleared entry resurrecting is acceptable because promotion re-checks DB pending too and formats regenerate; document limitation). `meta`: disk wins (owner guard already enforced at load; both processes same user). `posts` (legacy list): union by url. Private `_`-keys: memory's kept, never persisted (existing stripping).
- Existing behavior preserved: atomic tmp+fsync+os.replace, re-raise on failure, tmp cleanup; `.v1.bak` migration untouched.

- [ ] Step 1: Write failing tests in `tests/test_multiprocess.py`: merge_checkpoints unions (lists, months with failed+success mix, post_failures max-attempts, artifacts, pending union memory-wins); simulated two-process save: cp_a and cp_b loaded from same disk state, each adds different done-posts/failures, both `save_checkpoint` → disk contains union; lock helper basic acquire/release (same process re-entry would block — test with timeout/non-blocking probe or just context manager enter/exit + file exists).
- [ ] Step 2: Run, confirm RED.
- [ ] Step 3: Implement lock helper + merge + save refactor.
- [ ] Step 4: Full suite green (watch test_checkpoint.py save/load/merge expectations).
- [ ] Step 5: Commit: `feat: lock-protected merge-on-save for checkpoint.json (multi-process safe)`

### Task P2: Post claims (acquire/release/liveness/heartbeat) + loop integration

**Files:**
- Modify: `lj_archiver.py` (claims helpers; `run()` normal + `_run_recovery` loops; summary)
- Test: `tests/test_multiprocess.py` (claims + run integration)

**Interfaces:**
- Produces: `CLAIM_HEARTBEAT_INTERVAL = 20`, `CLAIM_STALE_SECONDS = 180` constants; `_pid_alive(pid) -> bool` (`os.kill(pid,0)`: ok→True, PermissionError→True, ProcessLookupError→False, Overflow/OSError→False); `_claim_path(base_dir, identity) -> Path` (`.claims/` dir; filename = identity with non `[A-Za-z0-9._-]` replaced by `_`, truncated to 200 chars — watch identity can be long URL; use sha256(identity)[:32] + pid-independent suffix? Use `hashlib.sha256(identity.encode()).hexdigest()[:32] + '.claim'` — stable, short, collision-safe enough); `acquire_post_claim(base_dir, identity, pid=None) -> bool` (loop ≤3: mkdir `.claims`, `os.open(O_CREAT|O_EXCL|O_WRONLY)`, write JSON `{pid, started_at}`, fsync-ish close → True; on FileExists: read claim (tolerate torn/empty → treat as stale after mtime check), if `_pid_alive(claim_pid)` and mtime age ≤ CLAIM_STALE_SECONDS → False (held); if own pid → True (re-entrant); else stale → unlink + retry); `release_post_claim(base_dir, identity, pid=None)` (unlink only if file's pid == ours); `touch_post_claims(paths)` / registry `_OWN_CLAIMS: set[Path]` + async `_claim_heartbeat_loop()` task refreshing mtimes via `os.utime` every CLAIM_HEARTBEAT_INTERVAL, started in `run()` around `_process_posts`.
- `run()` normal loop: before `archive_post(...)` for a post: if not read_only: `if not acquire_post_claim(base_dir, post_identity_key(post_info)):` → `skipped_shared += 1`, logger.info, continue (no strict abort, no rate-limit sleep). Release in `finally` after archive_post returns (success or failure). Summary: `Skipped (claimed by another process): N` only when N>0; skipped posts do NOT affect exit code (owned elsewhere), do not count as success or failed.
- `_run_recovery(...)` loop: same acquire/skip/release around the per-post recovery work (its archive_post / local-PDF paths).
- Month claims in `collect_due_months`: identity `month:YYYY-MM`; skip month fetch when live-claimed (not failure, no failure record, log info); release after month done. Heartbeat covers it (same registry).
- Read-only: never acquire (both loops already branch on read_only; assert in test via tree snapshot).

- [ ] Step 1: Failing tests: acquire creates file with pid; second acquire same identity different fake pid + monkeypatch `_pid_alive=True` → False; `_pid_alive` False → takeover succeeds; stale mtime (os.utime old) → takeover; release by non-owner keeps file; release by owner removes; run() integration: pre-claim post by fake live pid → archive attempted 0 times for it (fake archive_post records), summary line present, exit 0; pre-claim by dead pid (monkeypatch) → processed.
- [ ] Step 2: RED run.
- [ ] Step 3: Implement helpers + heartbeat task + loop integration + summary counter.
- [ ] Step 4: Full suite green (watch test_run/test_recovery/test_readonly).
- [ ] Step 5: Commit: `feat: per-post process claims with heartbeat and dead-owner takeover, no duplicate downloads`

### Task P3: SQLite/EPUB concurrency hardening + integration tests

**Files:**
- Modify: `lj_archiver.py` (`YearEpubStore` connect pragmas; `build_year_epub` tmp naming)
- Test: `tests/test_multiprocess.py` (store interleave, epub tmp uniqueness), maybe `tests/test_epub_store.py`

**Interfaces:**
- `YearEpubStore.__init__` create=True: after connect execute `PRAGMA busy_timeout=30000` and `PRAGMA journal_mode=WAL` (best-effort try/except; WAL files `-wal`/`-shm` acceptable); create=False (read-only URI): only `busy_timeout` via connect timeout param (`sqlite3.connect(..., timeout=30)` equivalent) — do not set WAL on read-only connections.
- `build_year_epub`: tmp book path includes pid+uuid (check current tmp naming; two processes must never share a tmp path).
- Tests: two `YearEpubStore` instances on same year dir alternate upserts (50 posts) → no `database is locked`, final count correct; epub tmp path under concurrent build contains pid (or just assert two builds produce valid books sequentially after simulated overlap — keep simple: assert tmp naming helper includes pid+uuid by building two books for same year in-process and validating both).

- [ ] Step 1: Failing tests.
- [ ] Step 2: RED.
- [ ] Step 3: Implement pragmas + tmp uniqueness.
- [ ] Step 4: Full suite green.
- [ ] Step 5: Commit: `fix: sqlite busy_timeout/WAL and per-process EPUB build temp files for concurrent runs`

### Task P4: Docs

**Files:**
- Modify: `README.md`, `README.ru.md` (mirrored), `CHANGELOG.md`

- [ ] Step 1: README: replace the banner's "own output dir per process" workaround text with real multi-process support: any number of processes into one archive; per-post claims (.claims/) mark which pid downloads what; dead-owner claims reclaimed (pid liveness + heartbeat); checkpoint saves merged under lock; `Skipped (claimed by another process)` summary line; `.claims/` + `checkpoint.json.lock` in archive structure; note claims assume same-machine pids (local archive dir).
- [ ] Step 2: CHANGELOG [Unreleased] Added bullets.
- [ ] Step 3: Suite green; commit: `docs: multi-process archiving into one archive`; push; close Forgejo issue.

## Global tests (controller verification after each task)
`venv/bin/python -m pytest -q` full; `venv/bin/python -m pyflakes lj_archiver.py`; diff spot-check of merge rules and claim races.

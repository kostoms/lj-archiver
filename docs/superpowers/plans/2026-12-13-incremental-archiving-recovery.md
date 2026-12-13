# Reliable Incremental Archiving, Content Refresh and Failure Recovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Evolve lj-archiver into a reliable incremental archiver for scheduled runs: month-ledger discovery without revisiting archived posts, optional content refresh (off by default) regenerating only on real change, an independent per-format failure ledger, archive-wide failure-only recovery, hardened comments extraction/login/HTTP handling, and validated atomic artifact writes.

**Architecture:** Single-file Python module `lj_archiver.py` (do NOT split in this series). Three independent operations: discovery (calendar months ledger), content refresh (fingerprint-compared, opt-in), failure recovery (archive-wide `--retry-failed-only`). Yearly SQLite EPUB stores remain authoritative for EPUB sources/images; `checkpoint.json` (schema v2) holds username identity, month ledger, format completion lists, failure ledger and artifact manifest. All new behavior is offline-testable with existing fakes; no real LJ credentials/network in tests.

**Tech Stack:** Python ≥3.9 stdlib (`sqlite3`, `hashlib`, `json`, `datetime`), Playwright, BeautifulSoup, requests, ebooklib, urllib3 (pinned downloader), tqdm, pytest (offline fakes).

**Spec:** `docs/superpowers/plans/2026-12-13-yearly-epub-sqlite-reliability.md` (previous series, implemented) and the assignment of 2026-12-13 (sections 1–18) that this plan decomposes.

## Global Constraints

- Keep existing CLI/env compatibility; new flags only ADD.
- `checkpoint.json` stays in archive root; yearly layout `epub/<year>/epub-data/index.sqlite3` + `images/` + `UserName.<year>.epub` unchanged.
- Local archive data is append-only with respect to discovery: a post disappearing from LJ never deletes local artifacts or DB records.
- A failed month refresh never discards the previous successful month data.
- Content refresh is DISABLED by default (`--refresh-posts-days 0`).
- Never overwrite valid artifacts with unverified captures; replace only after generation + structural validation (atomic tmp + `os.replace`).
- Checkpoint identity = username only (owner guard). Year range is a run parameter, never checkpoint identity, and changing range never deletes ledger data outside the range.
- Use stdlib `sqlite3`; never store image bytes as Base64 in SQLite; never store them in `checkpoint.json`.
- Tests are fully offline (conftest pins `LJ_*` env, fake DNS, socket blocking). Real-Chromium lifecycle test uses local content only (`data:`/file pages), no LJ network, skips if Chromium unavailable.
- Baseline at plan start: HEAD `f614dfc`, 281 tests passing. Full suite must stay green after every feature commit.
- Commits are local on `master`; controller (not subagent) pushes to Forgejo origin and closes the issue.

## Controller Rulings (recorded before implementation)

1. **`--strict` definition (assignment §13 leaves it undefined):** fail-fast — stop processing further posts after the first failed post (later years/months in recovery mode are also skipped), exit 1. Without `--strict`, current behavior (continue + exit 1 at end because failures remain) is unchanged.
2. **§11.3 E2E lifecycle:** implemented as a real-Chromium local-content test (launch, context, local page capture incl. `page.pdf()` smoke, close) instead of a full LJ login flow — no credentials/network in the test suite. Login logic itself is unit-tested with fakes.
3. **MD YAML front matter (§9):** PyYAML is not a dependency; emit scalars with JSON double-quoting (valid YAML 1.2 double-quoted scalars) via `json.dumps(value, ensure_ascii=False)`. No string concatenation of unescaped user data. No new dependency.
4. **Yearly DB schema v2:** `posts` gains `fingerprint TEXT`, `last_checked_at TEXT`, `source_status TEXT`; `post_images` gains `alt_text TEXT`, `consumers TEXT NOT NULL DEFAULT 'epub,md'`, `next_retry_at TEXT`, `kind TEXT`. Migration via `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` when opening with `create=True`; `meta.schema_version` becomes `'2'`, supported versions `{'1','2'}`.
5. **Local PDF generation in recovery (§6.3):** stored HTML is rendered with `page.set_content()` on a fresh page (no LJ navigation) and `page.pdf()` writes to a tmp file in the target dir, then validated + `os.replace`.
6. **PDF/A validation (§10.2):** complete = Ghostscript exit 0 within timeout AND output passes `_pdf_file_present` structure check AND (veraPDF present on PATH → must pass) OR (veraPDF absent → structural check only; README documents that full PDF/A compliance is not guaranteed without veraPDF). Never mark complete on exit code alone.
7. **Image-retry recording for MD-only runs:** every image fetched for MD and/or EPUB is recorded as a `post_images` ledger row in the yearly DB (even when EPUB is disabled), so MD recovery works without reopening the post. This creates `epub/<year>/epub-data/` for MD-only archives — intended by §7.
8. **Checkpoint schema refusal (§14):** `load_checkpoint` on an unknown future `schema` value (>2) returns an empty checkpoint and logs an error (existing corrupt-checkpoint behavior), and `run()` refuses to start a *writing* run when a checkpoint file exists with an unsupported schema (detected before load normalization) — to avoid destroying newer state. Read-only reports it as an error too.
9. **`source_fingerprint` for artifact manifest (§9.3):** stored per post in checkpoint `artifacts:{post_id:{fmt:{sha256, source_fingerprint, generated_at, valid}}}`; `source_fingerprint` from `calculate_content_fingerprint` when a capture exists (EPUB store), else `null`.

## Review Focus

1. Month-ledger merge accidentally deleting known posts of a failed/empty month (T2/T6/T7) — data loss in scheduled runs is the worst outcome.
2. Recovery mode reopening fully-archived posts or redownloading successful images (T19/T22) — defeats the feature and hammers LJ.
3. Content refresh overwriting good artifacts with an error/interstitial page (T13) — validate capture before fingerprint compare/replace.
4. Failure-ledger kind misclassification causing permanent failures to be retried by cron (T18) or transient failures to be suppressed forever.
5. Statistics/exit-code drift: recovered in this run but still counted failed, or failed year build counted as per-post failures (previous series invariants must hold).

---

### Task F0: Real-browser lifecycle E2E test (Phase 0)

**Files:**
- Create: `tests/test_browser_lifecycle.py`
- Modify: none (test-only)

**Interfaces:**
- Produces: `test_real_chromium_lifecycle_local_page` — launches real Playwright Chromium headless, opens a local `data:` HTML page, exercises `context.new_page()` + content extraction with BeautifulSoup on real `page.content()`, generates a PDF via `page.pdf()` to tmp, asserts `%PDF-` header, closes context/browser; `pytest.skip` if Chromium executable missing. Also asserts context lifetime pattern used by `run()` (one context for the whole loop) is exercisable end-to-end locally.

- [ ] **Step 1: Write the failing test** (import guard, skip logic)
- [ ] **Step 2: Run it** — Run: `venv/bin/python -m pytest tests/test_browser_lifecycle.py -q` — Expected: PASS locally (Chromium present), SKIP on machines without it
- [ ] **Step 3: Commit** — `test: real Chromium lifecycle smoke on local content`

### Task F1a: Checkpoint schema v2, month ledger helpers, migration (Phase 1a)

**Files:**
- Modify: `lj_archiver.py` (`_empty_checkpoint`, `load_checkpoint`, `refresh_checkpoint_meta`, new helpers after `save_checkpoint`)
- Test: `tests/test_month_ledger.py` (new), update `tests/test_checkpoint.py` where v2 shape is asserted

**Interfaces:**
- Produces:
  - `_empty_checkpoint()` → `{'schema': 2, 'meta': {}, 'months': {}, 'posts': [], 'pdf_done': [], 'md_done': [], 'pdfa_done': [], 'warc_done': [], 'checked': [], 'epub_data': [], 'failed': [], 'post_failures': {}, 'artifacts': {}}`
  - `month_key(year, month) -> 'YYYY-MM'`
  - `post_identity_key(post) -> str` — `post_id` if present else canonical URL
  - `merge_month_posts(checkpoint, month_key_str, observed_posts, fetched_at) -> int` (added count; merges `{**prev, **post, 'first_seen': prev.get('first_seen', fetched_at), 'last_seen': fetched_at}`; never deletes absent posts; sets `last_success={fetched_at, observed_count}` and `last_attempt={status:'ok', attempts:0, ...}`)
  - `record_month_failure(checkpoint, month_key_str, error, attempted_at)` (increments `last_attempt.attempts`, sets status `'failed'`, `last_try`, `error`; does not touch `known_posts`/`last_success`)
  - `month_keys_due(checkpoint, start_year, end_year, today, refresh_months, rescan) -> list[str]` — months in `[start_year-01 .. end_year-12]` clamped to current month; due if no `last_success`, or month is within the last `refresh_months` months relative to today's month (current month always due when `refresh_months>=0`), or `rescan` covers it (`'all'` or str(year)); sorted descending (newest first, matching current collection order)
  - `known_posts_in_range(checkpoint, start_year, end_year) -> list[dict]` — union of all `months[*].known_posts` values whose `date` year in range, sorted by `(date, time, url)`; falls back to legacy `posts` list when `months` empty
  - `migrate_checkpoint_v2(checkpoint, checkpoint_path) -> checkpoint` — if `schema != 2`: write one-time backup `checkpoint.json.v1.bak` (only if not exists, atomic copy), group legacy `posts` into `months` by `date[:7]` as `known_posts` (with `first_seen`/`last_seen` = `None`→ set to empty string? use `''`), set `schema=2`, `meta={'username': old meta username or ''}`, init `post_failures={}` converting legacy `failed` entries (strings or dicts) via F2 shape stub `{post_id or url: {'url': url, 'first_failed': '', 'formats': {}}}`; preserve all done-lists. Idempotent; called from `load_checkpoint` after type normalization; failure to back up → log error and keep original checkpoint unchanged (raise? log + return original normalized v1 — controller ruling: log error, continue with in-memory v2 but do not save until backup succeeds... simpler: if backup write fails, raise RuntimeError so run aborts before touching anything).
  - `load_checkpoint`: after normalization, if `schema` missing/1 → `migrate_checkpoint_v2`; if `schema > 2` → log error, return empty (Ruling 8 handles refusal in `run()` by peeking the raw file schema before load).
  - `refresh_checkpoint_meta` simplified: identity is username only — if stored username canonical-mismatches new username, clear `epub_data` refs (legacy) as before; `meta` becomes `{'username': username}`; `months` and done-lists always preserved. `checkpoint_matches` kept for compat but no longer gates posts reuse (F1b).
- Consumes: existing `_canonical_username`, `foreign_checkpoint_owner` (owner guard semantics unchanged), `save_checkpoint` (strips `_`-private keys).

- [ ] **Step 1: Write failing tests** — merge keeps absent post (T7 unit), failure keeps known+last_success (T2 unit), empty observed still sets last_success (T6 unit), due-window math (T4: today 2026-06, refresh_months=2 → due current+prev2 when last_success old; not due outside window; rescan='2024' only 2024 months), migration groups legacy posts by month + preserves done-lists + creates `.bak` once + idempotent second run, `known_posts_in_range` narrow/widen (T5 unit).
- [ ] **Step 2: Run tests** — Expected: FAIL (helpers missing / old shape)
- [ ] **Step 3: Implement** helpers + migration + load wiring.
- [ ] **Step 4: Run tests** — `venv/bin/python -m pytest tests/test_month_ledger.py tests/test_checkpoint.py -q` — Expected: PASS (update test_checkpoint expectations for v2 shape/meta where needed)
- [ ] **Step 5: Commit** — `feat: checkpoint schema v2, month ledger merge/failure helpers, v1 migration`

### Task F1b: Fault-tolerant discovery collection + CLI (Phase 1b)

**Files:**
- Modify: `lj_archiver.py` (`collect_posts` rework or new `collect_due_months`, `run()`, `build_parser`), `tests/test_collect_posts.py`, `tests/test_run.py`, `tests/test_cli.py`

**Interfaces:**
- Produces:
  - `collect_due_months(page, base_url, checkpoint, username, start_year, end_year, *, today=None, refresh_months=2, rescan=None, pbar=None) -> list[dict]` — for each due month (descending): fetch calendar HTML (existing retry/status logic per month), `parse_month_page`, `merge_month_posts(..., fetched_at=now_iso())`, `save_checkpoint` after EVERY month (success or failure); on failure `record_month_failure` + log error, continue with other months; returns `known_posts_in_range(...)`. NEVER raises for a single failed month (previous behavior raised RuntimeError aborting everything — discovery must be fault-tolerant now; `last_success` absence makes the month due again next run). Empty successful month is remembered via `last_success`.
  - `run()` discovery: load checkpoint → owner guard → if `retry_failed_only` (F3) skip discovery; else `posts = collect_due_months(...)` when browser available; in read-only local mode use `known_posts_in_range` without browser (existing local_only suitability becomes: posts non-empty in range — update accordingly). Normal-mode posts source switches from checkpoint `posts` cache to ledger union; `checkpoint['posts']` kept in sync as the union list for backward compat (tests/other code reading it).
  - CLI: `--refresh-months` (int, default 2, env `LJ_REFRESH_MONTHS`), `--rescan` (str `all` or year int, default None, env `LJ_RESCAN`), parse validation: `--rescan` invalid value → parser error exit 2.
  - Help epilog updated with the two new env vars.
- Consumes: F1a helpers, existing `parse_month_page`, `retry_async(label=...)`, `save_checkpoint`.

- [ ] **Step 1: Write failing tests** — T1 (run2 discovers new post in current month via FakePage calendar change, post pages not opened for already-archived in F1 scope: collection only), T2 (failing month retains 100 known posts, other months collected, no raise), T3 (checkpoint saved after each month: count saves == months attempted), T4 (window), T6 (empty month not refetched next run), T8 (backdated post found only after `--rescan`), range widen includes older known posts without refetch (T5 integration), CLI parse/defaults/env for new flags.
- [ ] **Step 2: Run tests** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run full suite** — Expected: PASS (281 + new; update old collect/run tests that assumed abort-on-failure or posts-cache behavior).
- [ ] **Step 5: Commit** — `feat: fault-tolerant month-ledger discovery (--refresh-months/--rescan)`

### Task F2: Per-format failure ledger (Phase 2)

**Files:**
- Modify: `lj_archiver.py` (failure helpers near `_record_failure`, `archive_post` satisfaction/failure wiring, `run()` stats), `tests/test_failure_ledger.py` (new), `tests/test_archive_post.py` (update expectations)

**Interfaces:**
- Produces:
  - `FAILURE_KINDS = {'transient', 'permanent', 'blocked', 'suspect'}`
  - `classify_failure(fmt, *, status=None, exception=None, message='') -> kind` — logic: HTTP 404/410 → permanent; 408/425/429/5xx → transient; 401/403/login/captcha markers → blocked; missing-selector/unexpected-layout markers → suspect; `OSError`/disk → transient; `TimeoutError`/Playwright timeout → transient; default transient.
  - `record_format_failure(checkpoint, post_id, url, fmt, error, kind, now_iso_fn) -> None` — creates/updates `post_failures[post_id] = {'url': url, 'first_failed': <first ts>, 'formats': {fmt: {'kind', 'attempts'+1, 'last_error', 'last_try', 'next_retry_at'}}}`; `next_retry_at` = now + backoff (only for transient/suspect; permanent/blocked → `None`). Legacy `failed` list entry also maintained (url string) for compat.
  - `clear_format_failure(checkpoint, post_id, fmt)` — removes that fmt entry; removes post entry when `formats` empty; removes url from legacy `failed` when post entry gone.
  - `failure_retry_due(entry, now) -> bool` — transient/suspect with `next_retry_at` reached (or None → due), permanent/blocked → False.
  - `failure_backoff_seconds(attempts) -> int` — `min(RETRY_DELAY * (2 ** (attempts - 1)), 3600)` with `RETRY_DELAY` env-tunable (existing const).
  - `archive_post` returns per-format outcome dict internally? Keep `-> bool` public contract for existing tests, but record per-format failures via helpers at each `except` site (PDF/PDF-A/MD/WARC/EPUB-source) using `classify_failure`; satisfaction block uses helpers instead of `_record_failure(str)`. Image failures recorded per-image in F3; here record md/epub format failure when embed produced failures? No — image failures are NOT format failures (partial copy accepted, documented); only non-image format exceptions record here. (Image ledger is F3.)
  - `run()` final stats: after existing per-format blocks, add `Pending failures:` section listing counts per kind from `post_failures` (only when non-empty), e.g. `  transient: 2 posts (PDF: 1, MD: 1)`.
- Consumes: F1a `post_failures` init, `post_identity_key`.

- [ ] **Step 1: Write failing tests** — T14 (PDF raises, MD/WARC succeed → result has only `pdf` failure entry with attempts=1, kind transient for generic Exception; md/warc cleared), classify matrix (404 permanent, 500 transient, captcha blocked, selector suspect), backoff doubling + cap, clear-only-corresponding-format, legacy `failed` list sync.
- [ ] **Step 2: Run tests** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run full suite** — PASS.
- [ ] **Step 5: Commit** — `feat: structured per-format failure ledger with kinds and retry scheduling`

### Task F3: Failure-only recovery mode + image ledger (Phase 3)

**Files:**
- Modify: `lj_archiver.py` (yearly DB schema v2 migration in `YearEpubStore`, `upsert_post` image-row writing for MD too, `record_image_result` extension, new `run_recovery(...)` or recovery branch in `run()`, CLI `--retry-failed-only`/`--retry-permanent`, `embed_images_and_save` returns structured records consumed by both), `tests/test_recovery.py` (new), `tests/test_epub_store.py`, `tests/test_images.py`

**Interfaces:**
- Produces:
  - Yearly DB schema v2 (Ruling 4): `YearEpubStore._ensure_schema()` migrates v1 DBs (`ALTER TABLE ADD COLUMN` for missing columns, updates meta to `'2'`); `EPUB_SUPPORTED_SCHEMA_VERSIONS = {'1', '2'}`.
  - `post_images` rows now written for MD consumption too: `upsert_post` accepts image records with `source_url, ordinal, alt_text, status, sha256, mime_type, local_name, error, attempts, kind, next_retry_at, consumers` (`'epub,md'` or subset based on enabled formats at capture). `record_image_result(store, post_id, ordinal, *, status, sha256, mime_type, local_name, error, kind, next_retry_at)` updates the row.
  - `pending_image_retries(store) -> list[dict]` — rows with `status='failed'` and kind transient (or permanent when `include_permanent=True`) and retry due.
  - `run()` recovery branch (`--retry-failed-only`): does NOT collect months, does NOT open fully-archived posts. For every year directory under `base_dir/epub/*` with a DB (archive-wide, ignoring selected range): open store, gather (a) `post_failures` entries for posts whose year == DB year (post year from DB `posts.date` or ledger), (b) pending image retries. For failed PDF with stored HTML in DB → generate locally via `set_content` page (`_generate_pdf_from_html(page, html, tmp_path)` helper; requires browser context — launch browser but never navigate to LJ for these; if no browser needed at all (only images/books), still fine to launch for uniformity, but calendar/post-page navigation count must be 0). For other failed formats needing source (MD body, WARC) → open post page once (real navigation allowed only then), regenerate outstanding formats only. Image retry: `_fetch_image` (pinned) → `store_image_bytes` → update row → MD: materialize file into `md/<year>/<base>/images/` + rewrite `.md` placeholder link to `./<base>/images/<name>` (and alt text) via reading current `.md`, replacing the exact placeholder markdown for that ordinal (embed records keep `placeholder_md` text? simpler: regenerate the whole `.md` from stored HTML via existing embed pipeline with `write_files=True` but reusing stored image bytes — acceptable and simpler; MUST NOT redownload successful images: embed pipeline gains `known_images: {source_url: (local_name, bytes_path)}` reuse map from DB).
  - After repairs: rebuild only affected yearly books (`build_year_epub` for years with an image recovery or epub-source recovery); print recovery summary (pending at start, recovered, still failed per kind/format, books rebuilt, `Calendar pages fetched: 0`, `Successful outputs untouched: yes`).
  - `--retry-permanent`: includes permanent failures (post 404s, image 404/410) in eligibility; without it they are reported as still failed, never attempted.
  - `--strict` (Ruling 1): in recovery, stop at first unrecovered failure.
- Consumes: F2 ledger (`failure_retry_due`, `clear_format_failure`), F1 ledger (post urls/years), pinned `_fetch_image`, `build_year_epub`, DB schema v2.

- [ ] **Step 1: Write failing tests** — T16 (failures in 2024+2025 both recovered in one archive-wide run though range args select only 2025), T17 (failed PDF regenerated from DB HTML, FakePage.goto never called with LJ post URL), T18 (permanent 404 not attempted without flag; attempted with `--retry-permanent`), T19 (calendar goto count 0), T20 (MD image recovered → `.md` references local file, placeholder gone), T21 (EPUB image recovered → only affected year book rebuilt: capture `build_year_epub` calls), T22 (successful image bytes not refetched: counting `_fetch_image` stub), T15 (deleted-archived post: source_status unavailable recorded in DB, post not re-opened on later recovery runs).
- [ ] **Step 2: Run tests** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run full suite** — PASS.
- [ ] **Step 5: Commit** — `feat: --retry-failed-only archive-wide recovery (local PDF, EPUB+MD image retries)`

### Task F4: Content refresh with fingerprints (Phase 4)

**Files:**
- Modify: `lj_archiver.py` (`calculate_content_fingerprint`, capture structuring in `archive_post`, DB `fingerprint`/`last_checked_at`/`source_status` writes, `run()` refresh selection, CLI `--refresh-posts-days`/`--refresh-posts-all`), `tests/test_content_refresh.py` (new)

**Interfaces:**
- Produces:
  - `calculate_content_fingerprint(capture: dict) -> str` — `capture` keys `html, comments, title, date, time, tags, security, images` (images = list of source urls in order); normalize HTML by collapsing whitespace runs via regex on the string; payload `json.dumps(..., sort_keys=True, ensure_ascii=False, separators=(',', ':'))`; sha256 hex.
  - Capture dict built in `archive_post` from the fetched page (entry html, comments html from F5 extractor when available else `''`, title/date/time/tags/security from post_info/DOM (tags/security best-effort `''` when absent), image source urls in order). Stored fingerprint compared against DB `posts.fingerprint` for the post.
  - `run()` selection: default days=0 → refresh list empty (normal preflight skip unchanged). `--refresh-posts-days N>0` → posts (from ledger, in range) with `(today - post_date).days <= N` and not fully complete-by-preflight get reopened for fingerprint check **even if formats complete** (this is the explicit opt-in). `--refresh-posts-all` → all posts in range. Refresh check happens BEFORE preflight skip decision for selected posts only.
  - Unchanged → update DB `last_checked_at` only (no file writes; EPUB book not rebuilt).
  - Changed → `upsert_post` with new html/fingerprint (new source revision), clear affected format completions for missing formats only by regenerating every *enabled* format through existing `archive_post`-equivalent generation path; formats not enabled reported as stale in stats (`Stale (not requested):` line when fingerprint differs but format disabled). Generation failure preserves previous artifact (F6 atomicity; until F6 lands, existing satisfaction logic must not mark failed format done and must record F2 failure).
  - 404/410 during refresh → DB `source_status='unavailable'`, keep artifacts, clear nothing, do not count post as failed-archival (stats: `source unavailable: N` separate counter).
- Consumes: F1b ledger posts, F2 failures, yearly DB v2 columns, existing generation code paths.

- [ ] **Step 1: Write failing tests** — T9 (default: complete post not opened — FakePage goto count 0 for it), T10 (`--refresh-posts-days 90`: changed post within window → all enabled formats regenerated, fingerprint updated), T11 (unchanged → no artifact mtime/content change, `last_checked_at` updated), T12 (old post edited: default untouched; `--refresh-posts-all` regenerates), T13 (refresh fetch raises/garbage → old artifacts intact, fingerprint unchanged).
- [ ] **Step 2: Run tests** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run full suite** — PASS.
- [ ] **Step 5: Commit** — `feat: opt-in content refresh (--refresh-posts-days/--refresh-posts-all) via fingerprints`

### Task F5: Comments extraction, expander safety, HTTP/login hardening, EPUB sanitisation, MD front matter (Phase 5)

**Files:**
- Modify: `lj_archiver.py` (`extract_post_and_comments` replacing entry-only capture in `build_capture`/`archive_post`, `expand_comments` hardening, `login`, `archive_post` goto handling via `retry_async` returning response, `create_epub`/`build_year_epub` sanitisation, MD writing), `tests/fixtures/comments_*.html` (new sanitised fixtures), `tests/test_comments_extract.py` (new), update `tests/test_comments_login.py`, `tests/test_epub_yearly.py`

**Interfaces:**
- Produces:
  - `extract_comments_structured(soup) -> dict` — `{'comments_html': str, 'count': int, 'expanders_found': int, 'expanders_clicked': int, 'expanders_failed': int, 'complete': bool}`; locates comment container independently of entry (existing `has_comments` selectors), serializes comment subtree HTML (outside entry div), recursively counts comment nodes (heuristic: elements with LJ comment classes/ids present in fixtures), `complete` = no failed expanders and no lazy-load markers.
  - `expand_comments(page)` hardened: click candidates restricted to elements matching LJ expander selectors (buttons/links inside comment container with expander classes — reuse existing `COMMENT_KEYWORDS` only as text filter PLUS must be inside comments container and must NOT be `<a href>` navigating away: skip anchors with `href` starting `http` to other paths or `#` comment-permalink patterns defined by fixtures); record `page.url` before each click; after click if `page.url != before` → `page.go_back()` best-effort, count as failed, stop expanding. Returns stats dict merged into capture completeness.
  - Capture in `archive_post`: `entry_html` (inside container) + `comments_html` appended for MD/EPUB export (MD: after entry markdown; EPUB chapter: entry + comments section), WARC/PDF get full page as today. `comment_count` stored in DB capture metadata (new `posts` column? reuse fingerprint payload + add `comment_count` to `calculate_content_fingerprint` capture; persist count in checkpoint `artifacts`? Simplest: store in DB via `source_status` no — add column in F4 schema? F4 already adds columns; F5 adds `comment_count INTEGER` via same ALTER migration guarded by table_info check, meta stays '2' during this series).
  - `sanitize_xhtml(html_str) -> str` — BeautifulSoup parse, remove `script/style/iframe/form/object/embed/link/meta`, strip `on*` attributes, `javascript:` hrefs/srcs, `srcdoc`; serialize body contents. Applied in `build_year_epub` to stored HTML before chapter creation (stored original unchanged).
  - MD front matter: when writing `.md`, prepend `---\nyaml...---\n` with keys title/date/time/url/post_id/tags/security/comment_count (omit empty), values via `json.dumps` quoting (Ruling 3).
  - `login(context, page, username, password, storage_state_path=None)`: after submit, `wait_for_selector` an authenticated-only selector (from existing code/fixtures, e.g. user menu) with timeout = page timeout; detect captcha/bad-credentials text → `blocked` classification recorded by caller; if `storage_state_path` given → `context.storage_state(path=...)` with `0o600` chmod best-effort; if file exists at start → `context.storage_state` load via new context creation in `run()` (pass through). CLI `--storage-state` (env `LJ_STORAGE_STATE`).
  - Goto handling in `archive_post`: capture response status via wrapped goto (`_goto_with_status` returns `(response, status)`); 404/410 → permanent failure record + `source_status='unavailable'` (when post already archived) + return False-with-retention semantics: post counts as archived-complete, not failed (stats distinction in F4 counters); 403/captcha-wall/adult-confirm → blocked; 429/5xx after retries → transient. Error-page guard: if entry container missing → suspect failure, never write artifacts from that capture.
- Consumes: F4 capture/fingerprint, F2 classify/record, existing selectors/fixtures.

- [ ] **Step 1: Write failing tests** — T25 (fixture with comments outside entry container → MD and EPUB chapter contain comment text), T26 (nested fixture → parent/child order preserved, count correct), T27 (fixture anchor "Add comment" with href → never clicked, `page.url` unchanged, expanders_failed=0), T28 (goto 403/captcha fixture → blocked record, no artifacts written), sanitize_xhtml strips script/onClick/javascript:/iframe but keeps text/images, front matter escapes quotes/colons in title, login waits for selector (fake page `wait_for_selector` called; captcha text → blocked), storage_state saved with 0o600 (fake context records call).
- [ ] **Step 2: Run tests** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run full suite** — PASS (update fakes: FakePage needs `wait_for_selector`, `go_back`, `url` attrs).
- [ ] **Step 5: Commit** — `feat: independent comments extraction, safe expansion, HTTP/login handling, XHTML sanitisation, MD front matter`

### Task F6: Atomic artifacts, manifest, PDF/PDF-A/WARC validation, image content validation (Phase 6)

**Files:**
- Modify: `lj_archiver.py` (`archive_post` write paths via `commit_artifact`, `convert_pdf_to_pdfa`, `write_warc` digests, `embed_images_and_save` srcset/data-src + content validation, `build_parser`/`run()` headless rule, `assess_post_outputs` using manifest+validation), `tests/test_artifact_integrity.py` (new), update `tests/test_archive_post.py`, `tests/test_images.py`, `tests/test_warc.py`

**Interfaces:**
- Produces:
  - `commit_artifact(path: Path, write_fn, validator) -> str` (sha256 hex) — `tmp = path.with_name(f'.{path.name}.tmp.{pid}.{uuid}')`, `write_fn(tmp)`, flush handled by writer, `validator(tmp) -> bool` else raise `ValueError` + unlink tmp (previous valid file untouched), `os.replace(tmp, path)`, return sha256 of file bytes. For `page.pdf()`: `write_fn = lambda tmp: page.pdf(path=str(tmp))` awaited variant `commit_artifact_async`.
  - `validate_pdf_bytes(data: bytes) -> bool` — starts `%PDF-`, contains `%%EOF` within last 1024 bytes, page count ≥1 via regex `rb'/Type\s*/Page[^s]'` count ≥1 or `/Count N` N≥1 (best-effort structural).
  - `validate_pdfa_file(path) -> bool` — `_pdf_file_present` + (verapdf if `shutil.which('verapdf')`: run with timeout 120s, exit 0 required) else structural only (Ruling 6).
  - `convert_pdf_to_pdfa` upgraded: `gs` args include `-dPDFA=2 -sColorConversionStrategy=RGB -dPDFACompatibilityPolicy=1` (best-effort complete config w/o ICC files guaranteed), `subprocess.run(..., timeout=LJ_GS_TIMEOUT default 300)`, validates output via `validate_pdfa_file` before returning path; gs missing → warn + None (existing semantics).
  - `write_warc`: add `X-Archive-Info`? Add digests: headers `WARC-Block-Digest: sha1:<base32>` + `WARC-Payload-Digest` for response records (stdlib hashlib+b32encode), keep record structure valid for `_warc_file_present`.
  - Artifact manifest: on successful commit, `checkpoint['artifacts'][post_id][fmt] = {'sha256': ..., 'source_fingerprint': <DB fingerprint or None>, 'generated_at': iso, 'valid': True}` via `record_artifact(checkpoint, post_id, fmt, sha256, fingerprint, ts)`.
  - `embed_images_and_save`: sources from `img[src]`, `img[data-src]`, `img[data-original]`, `img[srcset]`, `picture source[srcset]` (pick largest width descriptor, else first); relative resolved with `urljoin(post_url, src)`; content validation `_validate_image_content(data, mime_from_headers) -> (ok, mime, error)` — sniff signature must match allowed set and agree with declared MIME family (jpeg/png/gif/webp/bmp/avif? keep existing sniff set + `image/avif` header-only reject if no signature... keep: sniffed ext required; declared mime if present must share family with sniffed, else reject), HTML payloads rejected (`data.lstrip()[:15]` contains `<` → reject).
  - Startup rule: in `run()`/parser validation — if `(pdf or pdfa)` and not headless → logger.error + return 1 before browser launch (clear message).
  - `assess_post_outputs`: keep existence checks; add manifest check when entry present: sha mismatch with file → treat as missing for that format (recovery path), `valid: False` recorded? Just treat missing.
- Consumes: F2/F3/F4 structures.

- [ ] **Step 1: Write failing tests** — T29 (validator fails/os.replace target pre-existing valid file preserved, tmp cleaned), T30 (gs missing → None; gs fake script exit≠0 → None/invalid; timeout fake → None; valid structure fake → path), T23 (HTTP 200 text/html body rejected, status failed, placeholder used), T24 (signature/mime matrix: PNG bytes + image/jpeg header → reject; jpeg bytes + image/jpeg → ok; random bytes → reject), srcset picks widest, data-src used when src empty, headless rule returns 1 before browser (exploding playwright fake), manifest sha recorded + tampered file treated missing by assess.
- [ ] **Step 2: Run tests** — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run full suite** — PASS.
- [ ] **Step 5: Commit** — `feat: atomic validated artifacts, manifest hashes, PDF/A config, image content validation`

### Task F7: Docs + final cleanup (Phase 7)

**Files:**
- Modify: `README.md`, `README.ru.md`, `CHANGELOG.md`, `.env.example`
- Review: whole-range diff `f614dfc..HEAD`

**Interfaces:**
- Produces: docs for month ledger, append-only retention, discovery vs refresh defaults, `--refresh-months/--rescan/--refresh-posts-days/--refresh-posts-all/--retry-failed-only/--retry-permanent/--strict/--storage-state` (+env vars in tables/help epilog), failure kinds, deleted-post retention, backdated limitation wording, old-post-edit limitation of `--refresh-posts-days`, comment-refresh cost note, cron examples (daily discovery, weekly refresh 90d, periodic retry-failed-only), storage-state security notes, WARC scope (HTML snapshot, not replayable capture), PDF/A guarantee wording (veraPDF), headless-PDF rule. CHANGELOG `[Unreleased]` bullets per feature. No outdated JSON-architecture claims.

- [ ] **Step 1: Update docs** (EN/RU parity).
- [ ] **Step 2: Run full suite + py_compile + --help** — Expected: all PASS, help exit 0.
- [ ] **Step 3: Commit** — `docs: incremental archiving, recovery, refresh and failure semantics`
- [ ] **Step 4:** Controller pushes all commits, comments/closes the Forgejo issue, final report.

## Execution Order & Orchestration

Sequential: F0 → F1a → F1b → F2 → F3 → F4 → F5 → F6 → F7. One fresh `general` subagent per task (tests + code + local verification + local commit with the exact message above; subagent does NOT push). Controller verifies after each (full pytest + `git show --stat` review), records rulings in the ledger, pushes at F1b/F3/F4/F6 milestones. After F7: one fresh whole-branch review subagent on `f614dfc..HEAD`; Critical/Important findings → one fix pass by a subagent; minors → ledger.

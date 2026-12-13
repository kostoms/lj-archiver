# Yearly EPUB SQLite Storage, Preflight Skipping, Per-Format Statistics Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the assignment in `/home/kostos/tmp/20261213.Задание_по_ЖЖ-архиверу.md` (16 sections): tqdm-safe logging, independent progress bars, per-format statistics, local preflight that never opens a browser page for completed posts, retryable/persisted image failures, per-year SQLite EPUB stores with SHA-256-deduplicated binary media, per-year EPUB books, safe legacy migration, and read-only support for the new layout.

**Architecture:** Keep the monolith (`lj_archiver.py`) and the existing checkpoint/PDF/PDF-A/MD/WARC layout. Add a `YearEpubStore` (stdlib `sqlite3`, one `index.sqlite3` per year under `epub/<year>/epub-data/` plus binary `images/`), a pure local `assess_post_outputs()` preflight used before `context.new_page()`, structured per-format results returned by `archive_post()`, and a `build_year_epub()` that renders one year atomically from its DB. Legacy `epub-data/<id>.json` files and inline checkpoint entries are migrated into the DBs idempotently; originals are never deleted. The old root `<username>_lj_archive.epub` is no longer produced.

**Tech Stack:** Python ≥3.9 stdlib (`sqlite3`, `hashlib`, `zipfile`), existing deps only (Playwright, BS4, markdownify, requests, tqdm, EbookLib). No new dependencies.

**Spec:** `/home/kostos/tmp/20261213.Задание_по_ЖЖ-архиверу.md` (788 lines, §§1–16). Implementation order follows §16 with the preflight-before-DB adaptation noted in Global Constraints.

## Global Constraints

- CLI flags and `LJ_*` env vars unchanged; `checkpoint.json` stays in the archive root; PDF/PDF-A/MD/WARC directory structures unchanged.
- No root-level `epub-data/` for new data and no single all-years EPUB. New layout is exactly §7: `epub/<year>/epub-data/index.sqlite3`, `epub/<year>/epub-data/images/<sha256>.<ext>`, `epub/<year>/<UserName>.<year>.epub` (username case preserved, sanitized via existing `sanitize_filename`).
- Checkpoint alone never proves completion: every format's completeness is verified against files on disk (and, for EPUB, the yearly DB + media hashes) — extends the rule already encoded in `archive_post`'s satisfaction block.
- Never silently overwrite a valid artifact; never mark complete before write + verification; all operations idempotent and resumable.
- DB writes use transactions with `PRAGMA foreign_keys=ON`; image files are written atomically (unique tmp in the same dir + `os.replace`) **before** the DB row referencing them is committed.
- Read-only mode creates nothing: no DB creation, no migration, no checkpoint/book writes; it opens existing DBs with SQLite URI `mode=ro` and reports missing/corrupt/legacy-not-migrated components per post.
- Legacy migration never deletes or overwrites legacy JSON files, inline checkpoint entries, or the old global EPUB; the old book is left in place (it is simply no longer regenerated or treated as current).
- Failed image downloads: retryable statuses (connection/timeout, 408, 425, 429, 5xx) are retried within the run (≤3 attempts, `Retry-After` honored, else bounded exponential backoff) and persisted as `retryable_failed` for the next run; 404/410 are `unavailable` after one attempt per run. A post whose only EPUB gap is retryable failed images is repaired locally from stored `source_url`s — no browser visit — then its year book is rebuilt.
- EPUB source completeness ≠ image completeness ≠ year book-build status: reported separately (§5). A failed year build never increments per-post failures; the run still exits 1.
- Schema deviation from §7's sketch (deliberate): `posts.url` is nullable with a partial unique index `WHERE url IS NOT NULL`, because legacy entries may have no URL (id then derives from `title|date` via the existing `epub_entry_id`). A `meta(key TEXT PRIMARY KEY, value TEXT)` table stores `schema_version`.
- `archive_post()` currently calls `context.new_page()` at line ~1300, before path resolution (~1348) and read-only checks (~1391). The preflight refactor moves all local resolution/completeness checks above page creation; filename bases come from the existing `_filename_bases_for(checkpoint, post_info)` cache (purely local).
- `embed_images_and_save()` currently returns `(count, [(local_name, base64)])` and breaks immediately on non-200 (line ~397). Its return value changes to structured image records (Task 5); MD src rewriting (`./images/<name>`, then `./<base>/images/<name>` in Markdown) is preserved.
- Tests stay offline (existing `tests/conftest.py` pins `LJ_*` env and blocks sockets). Interactive scripts are run with `venv/bin/python -m pytest`.
- Commits are local-topic commits on `master`, pushed to Forgejo `origin` (HTTP) after each task group, as in previous issues. Issue for this work: Forgejo `#4` (created with this plan).

## Review Focus

1. **Preflight false-positive:** a file exists but is empty/corrupt/truncated (e.g. zero-byte PDF after a crash) — treated as complete, never regenerated. Pin: zero-byte/tiny artifacts count as missing in `assess_post_outputs()` and in the satisfaction check; test per format.
2. **Migration interruption:** crash between writing a media file and committing its DB row, or mid-loop over legacy refs — rerun must converge without duplicates or data loss, and must not delete the legacy JSON. Pin: idempotent re-run test + "originals untouched" assertions.
3. **Cross-year/cross-post leakage:** a 2025-12-31 post collected from a 2026 calendar page lands in the 2024 DB/book; a same-username range change rebuilds only requested years. Pin: year derived from `post_info['date'][:4]`, never from processing order; rebuild-one-year test asserts other years' book bytes/mtimes unchanged.
4. **Retryable-image trap:** preflight declares a post complete while a `retryable_failed` image is pending, so it is never retried (regression of the documented "partial copy accepted" behavior). Pin: pending retryable image ⇒ locally repaired without a page, then book rebuilt; permanent 404 ⇒ complete with `unavailable` count.
5. **Statistics double-counting / wrong exit code:** PDF/A generated as a PDF dependency counted as a requested PDF success; a failed year build counted as N post failures; a fully-reused run reporting `created > 0`. Pin: invariant checks (`complete+failed=total`, `created+reused=complete`) asserted in test_run/run-summary tests for mixed scenarios.

---

### Task 1: tqdm-safe logging (`TqdmLoggingHandler`)

**Files:**
- Modify: `lj_archiver.py` (`setup_logging`, ~L74–106)
- Test: `tests/test_logging.py` (new)

**Interfaces:**
- Produces: `class TqdmLoggingHandler(logging.Handler)` with `emit()` using `tqdm.write(self.format(record), file=sys.stderr)` + `handleError` on exception (§3 sketch verbatim). `setup_logging()` keeps file/error handlers, levels, formatters, and `logger.handlers.clear()` idempotency; only the console handler class changes (stdout → stderr via tqdm.write).

- [ ] **Step 1: Write failing tests**

```python
def test_console_handler_uses_tqdm_write(tmp_path, monkeypatch, capsys):
    lg_archiver.setup_logging(tmp_path, verbose=False)
    lg_archiver.logger.info("hello")
    err = capsys.readout.err(); out = capsys.readout.out
    assert "hello" in err and "hello" not in out

def test_setup_logging_idempotent(tmp_path, monkeypatch):
    lg_archiver.setup_logging(tmp_path); lg_archiver.setup_logging(tmp_path)
    assert len(lg_archiver.logger.handlers) == 3  # file, errors, console
```

- [ ] **Step 2: Run, verify FAIL** (`StreamHandler(sys.stdout)` — message lands in stdout)
- [ ] **Step 3: Implement** the handler class above `setup_logging`; swap `StreamHandler(sys.stdout)` → `TqdmLoggingHandler()`. No other logging changes.
- [ ] **Step 4: Run** `pytest tests/test_logging.py -q` → PASS; full suite green.
- [ ] **Step 5: Commit** `fix: route console logging through tqdm.write (stderr)`

### Task 2: Independent progress bars

**Files:**
- Modify: `lj_archiver.py` (`run()` ~L1594–1751; `collect_posts` already owns its month bar)
- Test: `tests/test_run.py` (extend)

**Interfaces:**
- Consumes: Task 1 logging (bars/logs no longer corrupt each other).
- Produces: `run()` no longer uses one bar for everything: the month-scanning bar stays inside `collect_posts`; a dedicated processing bar (`desc="Archiving posts"`, total = number of posts) is created after collection and closed before EPUB building; EPUB years get fresh bars in Task 8 (`build_year_epub` owns its bar). `archive_post()` still receives the processing bar only to `set_description(f"Processing: …")`. No `pbar.reset()`/`set_description("Creating EPUB")` reuse of a completed bar remains.

- [ ] **Step 1: Failing test** — stub `collect_posts`/`archive_post`/`create_epub` (existing run-test patterns); record every `tqdm` instance created (monkeypatch `lj_archiver.tqdm` with a recording fake) and assert: collecting bar ≠ processing bar; processing bar is closed before the EPUB stub runs; no bar is reused after reaching 100%.
- [ ] **Step 2: Run, verify FAIL.**
- [ ] **Step 3: Implement** — restructure `run()` bar lifecycle: remove the outer `with tqdm(total=0, desc="Initializing")` spanning the whole run; browser/login without a bar (or a short-lived one closed immediately); processing bar created fresh with `total=len(posts)`; EPUB block no longer touches it. Keep `pbar.update(1)` per post and periodic saves unchanged.
- [ ] **Step 4: Run** focused + full suite.
- [ ] **Step 5: Commit** `refactor: separate progress bars per stage (collect/process/epub)`

### Task 3: Structured per-format results + statistics

**Files:**
- Modify: `lj_archiver.py` (`archive_post` return ~L1215–1550; `run()` summary ~L1750–1760)
- Test: `tests/test_archive_post.py`, `tests/test_run.py` (extend/update)

**Interfaces:**
- Produces: `archive_post(...) -> dict` — per-format outcome for every **requested** format:
  `{"pdf": "created"|"reused"|"failed", "pdfa": …, "md": …, "epub": …, "warc": …}`
  (epub = source-entry outcome; year-book outcome is separate, Task 8). `"reused"` = already valid before this run (preflight-verified, incl. read-only). Bool-era callers/tests updated: truthiness helper `_post_fully_archived(result) -> bool` (all values `created`/`reused`).
- Produces: `class FormatStats` (or plain dict factory `new_format_stats()`) with `total/complete/created/reused/failed`, method `record(fmt, outcome)` and `assert_invariants()` used by tests; `total` set from `len(checkpoint["posts"])` for every enabled format. PDF/A-without-PDF: the generated PDF is recorded only as a dependency note in the result (`"pdf_dependency": True`), never as a `pdf` counter row entry (disabled formats are not displayed, §5).
- Produces: `format_summary(stats, epub_year_reports, base_dir, args) -> list[str]` — pure function rendering the §5 example layout (only enabled formats; EPUB source block; per-year book block). `run()` logs its lines and returns `0` iff every enabled per-post format has `failed == 0` **and** every required year build succeeded (Task 8 hook; until then, EPUB build failure ⇒ 1 as today).

- [ ] **Step 1: Failing tests** — (a) fake-context `archive_post`: all formats created; all reused (preset files+checkpoint); one format failing (raising `page.pdf`) ⇒ that format `failed`, others `created`/`reused`; PDF/A-only with missing PDF ⇒ `pdfa=created`, no `pdf` key, `pdf_dependency` set. (b) `format_summary` exact-block assertions incl. disabled formats omitted. (c) run-level: mixed created/reused counts in summary; exit 1 when any format failed.
- [ ] **Step 2: Run, verify FAIL.**
- [ ] **Step 3: Implement** — thread outcomes through the existing satisfaction block (reuse its per-format conditions verbatim so created/reused classification matches today's done/undone logic); keep `_record_failure`/`_clear_failed`/checkpoint semantics unchanged; replace `success_count`/`failed_count` in `run()` with `FormatStats` (keep a derived `failed_count` for the legacy stale-book branches until Task 8 replaces them).
- [ ] **Step 4: Run** focused + full suite (update existing bool-asserting tests to the dict API).
- [ ] **Step 5: Commit** `feat: per-format statistics (created/reused/failed) in summary`

### Task 4: Local preflight + browser-free completion (pre-DB EPUB check)

**Files:**
- Modify: `lj_archiver.py` (extract preflight from `archive_post` ~L1293–1427; restructure `archive_post` head)
- Test: `tests/test_archive_post.py` (extend), `tests/test_preflight.py` (new)

**Interfaces:**
- Produces: `assess_post_outputs(base_dir, post_info, checkpoint, *, pdf, md, epub, warc, pdfa) -> dict[str, bool]` — pure local check, no browser, no writes: file existence **and non-trivial size** for PDF/PDF-A/WARC; MD file + `images/` dir; EPUB via `_epub_data_contains` **plus** `load_epub_entry()` returning a dict with non-empty `html` (current JSON storage; Task 6 swaps the EPUB clause to DB verification behind the same signature). Checkpoint listing alone never suffices (a listed-but-missing file ⇒ incomplete, matching today's satisfaction rules).
- Produces: `archive_post()` restructured: (1) resolve filename/paths locally, (2) legacy-rename migration (unchanged, normal mode only), (3) preflight — if every requested format is complete ⇒ return all-`reused` result **without** `context.new_page()` (read-only keeps its current missing-list reporting on top of the same assessment); (4) if the only gap is PDF/A and the PDF exists ⇒ convert locally, no page; (5) otherwise create the page once and generate only missing formats (existing blocks gain the preflight's `missing` set as their gate, replacing inline `url not in … or not exists` conditions). Page is closed in `finally` only when created.
- Rate-limit sleep in `run()` is skipped for fully-reused posts (no network happened) — implement via the returned result (all reused ⇒ no sleep).

- [ ] **Step 1: Failing tests** — FakeContext counting `new_page` calls: fully-complete post ⇒ 0 pages, result all `reused`, files' bytes/mtime untouched; missing only MD ⇒ page created once, `page.pdf` never called, only MD regenerated; missing only PDF/A with PDF present ⇒ 0 pages, converter called; zero-byte PDF with checkpoint entry ⇒ regenerated (page created); read-only missing-format reporting unchanged.
- [ ] **Step 2: Run, verify FAIL** (today `new_page` is unconditional).
- [ ] **Step 3: Implement** per Interfaces; keep `_rename_legacy_file`/`_migrate_legacy_markdown` behavior and order (rename before assessment so renamed files count as complete).
- [ ] **Step 4: Run** focused + full suite.
- [ ] **Step 5: Commit** `feat: local preflight skips browser for completed posts`

### Task 5: Image retry policy + structured image results

**Files:**
- Modify: `lj_archiver.py` (`embed_images_and_save` ~L348–408)
- Test: `tests/test_images.py` (extend/rewrite)

**Interfaces:**
- Produces: `async def embed_images_and_save(soup, md_post_dir, date_str, write_files=True) -> tuple[int, list[dict]]` where each record is
  `{"ordinal": int, "source_url": str, "local_name": str, "status": "downloaded"|"retryable_failed"|"unavailable", "data": bytes|None, "error": str, "attempts": int}`.
  Callers (Task 6's store writer) persist `data` as binary media; the MD branch writes `local_path` exactly as today. The old `(name, base64)` list is retired together with its last caller in Task 6.
- Retry policy (§9): attempts ≤ `MAX_RETRIES` (3, env `LJ_MAX_RETRIES`); retry on `requests` exceptions (connection/timeout — note `asyncio.to_thread` wraps sync `requests.get`, so any `RequestException`) and statuses {408, 425, 429} ∪ 5xx; honor `Retry-After` (delta-seconds; HTTP-date parsed via `email.utils.parsedate_to_datetime`), capped at 120s; otherwise backoff `RETRY_DELAY * 2**attempt` (5s/10s defaults, monkeypatchable in tests as today). 404/410 (and other 4xx) ⇒ single attempt, status `unavailable`. Every attempt logged with URL + attempt # + status/exception; final outcome logged. `Retry-After` sleep goes through `asyncio.sleep` (tests monkeypatch `RETRY_DELAY=0` and a fake `sleep` recorder — no real waits).
- Unavailable/retryable images keep the original `<img src>` untouched (better than today's broken `./images/...` rewrite, which only happens on success) — MD and EPUB both show the remote/broken reference visibly; statistics count them separately.

- [ ] **Step 1: Failing tests** — fake `requests.get` (sequence stubs): 503→200 retried then downloaded; 404 single attempt `unavailable`; 429 with `Retry-After: 7` sleeps ≥7 (recorded fake sleep, `RETRY_DELAY` patched); connection error ×3 ⇒ `retryable_failed` with `attempts=3`; 500×3 ⇒ `retryable_failed`; records carry ordinal/source_url; MD file written only for downloaded.
- [ ] **Step 2: Run, verify FAIL.**
- [ ] **Step 3: Implement** per Interfaces; update the one MD caller to consume records (`data` unused until Task 6 writes media).
- [ ] **Step 4: Run** focused + full suite.
- [ ] **Step 5: Commit** `feat: retry retryable HTTP image failures, structured image records`

### Task 6: Year EPUB SQLite store (`YearEpubStore`)

**Files:**
- Modify: `lj_archiver.py` (new section after `create_epub`; `EPUB_DATA_DIRNAME` handling)
- Test: `tests/test_epub_store.py` (new)

**Interfaces:**
- Paths: `epub_year_dir(base_dir, year) -> Path` (`epub/<year>`), `epub_db_path(base_dir, year)`, `epub_media_dir(base_dir, year)`, `epub_book_path(base_dir, username, year)` (`epub/<year>/<sanitized_username>.<year>.epub`, username case preserved).
- `class YearEpubStore`:
  - `__init__(base_dir, year, *, create=True)` — opens/creates `index.sqlite3`, `PRAGMA foreign_keys=ON`, applies schema v1 + `meta.schema_version='1'` if absent; `create=False` opens URI `mode=ro` and raises/returns missing-state if the file absent (read-only, Task 9).
  - Schema: §7's `posts`/`images`/`post_images` + `meta`, with FK `post_images.post_id REFERENCES posts(id) ON DELETE CASCADE`, `post_images.image_sha256 REFERENCES images(sha256)`; `posts.url` nullable + partial unique index (see Global Constraints); index on `posts(year, date)`.
  - `upsert_post(entry: dict, images: list[dict]) -> str` — entry `{url,title,date,html}` (+ optional `id`); post id = `epub_entry_id(url,title,date)`; year from `date[:4]` (asserted == store year by caller); `content_sha256 = sha256(html)`; for each downloaded image record: sha256 of `data`, atomic binary write to `images/<sha><ext>` (ext from record/`mime` guess, sanitized), `INSERT OR IGNORE` into `images`, upsert `post_images` row (ordinals preserved); failed records ⇒ rows with `image_sha256 NULL`, `status`, `attempt_count`, `last_error`. Single transaction; media files written before commit. Returns post id. Re-upsert replaces html/images deterministically (idempotent).
  - `get_post(post_id_or_url) -> dict|None` — `{url,title,date,html,images:[{ordinal,source_url,sha256,status,attempt_count,last_error,relative_path,mime_type}]}` ordered by ordinal.
  - `verify_post(post_id) -> tuple[bool, str]` — row exists, url/title/date valid, `content_sha256` matches stored html, every `downloaded` image file exists and its sha256 matches; failed rows do not invalidate (reported via stats). Reason string for logs.
  - `list_posts() -> list[dict]` — metadata+`id`s ordered by `(date, title)` for book building; `pending_image_retries(post_id) -> list[dict]` — `retryable_failed` rows.
  - `record_image_result(post_id, ordinal, sha256_or_None, status, error, attempts)` — used by the local retry pass (Task 7/8 wiring) to flip a row after successful verified store.
  - `stats() -> dict` — `valid/missing/corrupt` counts are computed by callers against the expected post list; store provides per-post verify + image counters `{downloaded, unavailable, retryable_failed}`.
- `epub_entry_complete(store, post_id) -> bool` — thin wrapper over `verify_post` for preflight (swap-in point from Task 4).

- [ ] **Step 1: Failing tests** — create store in `tmp_path`, upsert post with 2 images (same bytes twice ⇒ one media file, two `post_images` rows), reopen store (survives restart), `get_post` round-trip (html byte-identical, binary not base64 anywhere on disk: assert no media file content decodes/is base64-text and DB has no base64 blob), duplicate content via different URLs deduped, tampered media file ⇒ `verify_post` False, missing media ⇒ False, failed image row persisted, schema_version meta present, FK cascade sanity.
- [ ] **Step 2: Run, verify FAIL** (no store yet).
- [ ] **Step 3: Implement** per Interfaces. Wire `archive_post`'s `need_epub` branch to `YearEpubStore.upsert_post` with Task 5's records (html = `str(entry_div)` after src rewriting to `./images/<local_name>` for downloaded; failed keep original src) and drop `_epub_note_ref` usage there; preflight EPUB clause switches to `epub_entry_complete` (JSON path deleted in Task 7 together with `write_epub_entry`/`load_epub_entry` once migration lands — keep both until then).
- [ ] **Step 4: Run** focused + full suite (update `test_archive_post` epub assertions to DB reads).
- [ ] **Step 5: Commit** `feat: per-year SQLite EPUB store with binary deduped media`

### Task 7: Legacy migration + local image-retry pass

**Files:**
- Modify: `lj_archiver.py` (`run()` after `load_checkpoint`; replace `migrate_epub_data` JSON→refs logic)
- Test: `tests/test_epub_migration.py` (new), update `tests/test_epub_storage.py`

**Interfaces:**
- Produces: `migrate_legacy_epub(base_dir, checkpoint) -> dict` returning a report `{"migrated": n, "already": n, "failed": [{"url", "error"}]}`:
  - Sources, in order: checkpoint `epub_data` refs → `epub-data/<id>.json` via existing `load_epub_entry`; inline entries with `html` (pre-refs legacy).
  - Per entry: year from `date[:4]` (unparseable ⇒ failed report, entry untouched); base64-decode images → bytes → Task 5-shaped records (`ordinal` by list order, `source_url` = stored name is **not** a URL — record the local name; status `downloaded`); `YearEpubStore(year).upsert_post(...)`; verify via `verify_post`; only then count as migrated. Failures (missing/corrupt JSON, bad base64, verify mismatch) ⇒ report entry + log error, legacy source untouched, post remains recoverable online (preflight sees no DB entry ⇒ visits LJ).
  - Idempotent: if the DB post already verifies, skip re-import (`already`). Safe after interruption at any point (media write or transaction).
  - On success per entry: remove its ref from `checkpoint["epub_data"]` (DB becomes authoritative, §11); the JSON file itself is **not deleted**. Inline entries likewise removed from checkpoint once imported.
- `run()` (normal mode only, after owner guard, before browser launch): call migration, log report summary (migrated/already/failed + failed URLs), persist checkpoint if refs changed. Read-only: never migrate; assess treats un-migrated legacy-only posts as EPUB-incomplete (Task 9 surfaces them).
- Produces: `retry_pending_epub_images(base_dir, checkpoint) -> dict` — for each expected post (checkpoint `posts` with epub requested) whose DB entry verifies but has `retryable_failed` rows: re-download those `source_url`s with Task 5's policy (local, no page), store media, `record_image_result`, count `{retried, recovered, still_failed}`. Called in `run()` after post processing, before book building (Task 8); a post repaired here counts its EPUB source as `reused` (it was preflight-incomplete only due to images — stats hook: `archive_post` result for it is `reused` for epub, the retry pass adjusts image counters in the year report).

- [ ] **Step 1: Failing tests** — legacy fixture (root `epub-data/<id>.json` + checkpoint ref + old global epub file): migration creates `epub/2024/epub-data/index.sqlite3` + binary media, old JSON/book bytes unchanged, checkpoint ref removed; inline-entry migration; corrupt JSON ⇒ failed report, source intact, checkpoint ref retained; rerun ⇒ `already`, no dup rows/files; interrupted-style rerun (pre-seeded partial media/row) converges; retry pass: DB post with `retryable_failed` row + stubbed 200 download ⇒ row `downloaded`, media present; 503 ⇒ still `retryable_failed`.
- [ ] **Step 2: Run, verify FAIL.**
- [ ] **Step 3: Implement** per Interfaces; delete `write_epub_entry`/`load_epub_entry`/`_epub_entry_path` and the JSON branch of `migrate_epub_data` once no caller remains (keep until this task's tests pass with DB-only paths); `load_checkpoint` no longer calls JSON migration (migration lives in `run()`), keeping load pure.
- [ ] **Step 4: Run** focused + full suite.
- [ ] **Step 5: Commit** `feat: migrate legacy epub-data JSON into yearly SQLite stores`

### Task 8: Per-year EPUB generation (`build_year_epub`)

**Files:**
- Modify: `lj_archiver.py` (replace `create_epub` and `run()`'s EPUB block ~L1684–1748)
- Test: `tests/test_epub_yearly.py` (new), rewrite `tests/test_epub.py` expectations

**Interfaces:**
- Produces: `build_year_epub(base_dir, username, year, expected_post_ids: list[str]) -> dict` returning a year report
  `{"year", "status": "SUCCESS"|"FAILED", "chapters": int, "images_embedded": int, "images_unavailable": int, "path": Path|None, "error": str|None}`:
  - Opens the year store read-only-ish (create=False semantics; missing DB ⇒ FAILED report, no empty book — and no DB file created by a build).
  - Loads expected posts; any missing/corrupt (`verify_post` False) ⇒ FAILED report naming the post, previous book preserved, no replacement written (§7 integrity: never silently skip then claim complete).
  - Chapters ordered by `(date, title)`; stable `file_name=f"{post_id}.xhtml"`; hierarchical TOC via `epub.EpubSection` per month (`"2025" → "January" → chapters`) with flat ordered `toc` fallback structure EbookLib accepts (verify in tests by unzipping the result and asserting `toc.ncx`/`nav` contain month sections or at minimum all chapter titles in order).
  - Images: per post, downloaded rows only; book file_name `images/<sha><ext>` added **once per sha** per book (dedup inside the book); chapter html srcs rewritten from `./images/<local_name>` via ordinal→sha map (failed images keep their original src). `images_unavailable` counts chapters' failed rows; `images_embedded` counts unique embedded media.
  - Title `f"{username} — LiveJournal Archive {year}"`; language detected from that year's titles/html (existing Cyrillic heuristic); identifier deterministic (`lj-archive-{username}-{year}`, no timestamp — rebuilds are byte-stable modulo zip metadata).
  - Atomic: `epub.write_epub` to unique tmp in target dir → validate with `zipfile.ZipFile` (readable, contains `mimetype`, `META-INF/container.xml`, `.opf`, nav) and chapter count == expected → `os.replace`. Any failure ⇒ tmp removed, previous book untouched, FAILED report.
  - Progress: own `tqdm(total=len(posts), desc=f"Building EPUB {year}")`, updated per chapter, closed on exit; **no bar when there are no posts** (caller skips empty years entirely — no report row, no file).
- `run()` EPUB block replaced: group checkpoint posts by year (from `date[:4]`) within `[start_year, end_year]`; for each non-empty year call `build_year_epub` with that year's expected post ids (mapped url→store id); collect reports; log via `format_summary`; exit 1 if any year FAILED. The old global-path/stale-book branches and `epub_path` parameter are deleted; read-only per-post EPUB check becomes "DB entry verifies" (Task 9), and the `total == 0` read-only book check is dropped (no posts ⇒ no years ⇒ nothing to verify).

- [ ] **Step 1: Failing tests** — two years of DB fixtures ⇒ two books at `epub/<y>/<user>.<y>.epub`, each containing only its year's posts in chronological order; month TOC present; identical image bytes in two posts ⇒ one `images/<sha>…` item referenced by both chapters; rebuild 2025 ⇒ 2024 book bytes unchanged; corrupt one entry ⇒ FAILED, previous book preserved byte-identical; empty year ⇒ no call/no file/no bar (record tqdm creations); failed build ⇒ run exit 1 but other year SUCCESS and per-post stats unaffected.
- [ ] **Step 2: Run, verify FAIL.**
- [ ] **Step 3: Implement** per Interfaces; remove `create_epub` (base64-era) once callers/tests are migrated.
- [ ] **Step 4: Run** focused + full suite.
- [ ] **Step 5: Commit** `feat: yearly EPUB books built atomically from SQLite stores`

### Task 9: Read-only mode for the new structure

**Files:**
- Modify: `lj_archiver.py` (`archive_post` read-only branch; `assess_post_outputs` EPUB clause)
- Test: `tests/test_readonly.py` (new) + existing read-only tests updated

**Interfaces:**
- Read-only EPUB completeness = yearly DB exists (opened `mode=ro`; absence ⇒ incomplete, nothing created), `verify_post` by post id True. Legacy-only posts (JSON exists, DB absent) ⇒ reported missing `"epub"` with the log additionally noting migration is pending (no migration performed).
- Read-only never: creates DB/media dirs, migrates, writes books, renames legacy-named files (existing rule), or modifies checkpoint — asserted by tree-snapshot tests (paths+bytes before/after equal).

- [ ] **Step 1: Failing tests** — complete archive (DB+media+book) ⇒ read-only True, tree unchanged, no sqlite file created in a fresh dir; missing DB ⇒ False + log; corrupt media hash ⇒ False; legacy JSON present but unmigrated ⇒ False and still unmigrated afterwards.
- [ ] **Step 2: Run, verify FAIL.**
- [ ] **Step 3: Implement** per Interfaces (preflight's EPUB clause already routes through the store with `create=False`).
- [ ] **Step 4: Run** full suite.
- [ ] **Step 5: Commit** `feat: read-only verification understands yearly SQLite EPUB layout`

### Task 10: Documentation + full regression

**Files:**
- Modify: `README.md`, `README.ru.md`, `CHANGELOG.md`
- Test: full suite

**Interfaces:**
- README: new structure tree (`epub/<year>/…`, no root `epub-data/`, no `<user>_lj_archive.epub`), yearly books, SQLite media dedup, migration behavior (legacy files kept, old global book kept but no longer regenerated), per-format statistics example, three completion levels distinguished (per-post / images / year book), image-retry behavior replacing the old "partial copy, delete .md to retry" note (DB-backed retry on next runs; MD-file deletion still forces MD regeneration). Trade-offs list updated (periodic checkpoint saves unchanged).
- CHANGELOG `[Unreleased]`: Changed (yearly SQLite EPUB storage, yearly books, preflight skipping, per-format stats, image retries) + note that the old global EPUB/`epub-data` are legacy-read-only-no-longer-written.

- [ ] **Step 1: Verify** `venv/bin/python -m pytest -q && venv/bin/python -m py_compile lj_archiver.py && venv/bin/python lj_archiver.py --help` (exit 0; `--help` unchanged).
- [ ] **Step 2: Manual smoke (offline-safe):** run `--read-only` against a synthetic tmp archive built by tests' fixtures — not against any real `archive*` dir.
- [ ] **Step 3: Commit** `docs: yearly EPUB SQLite storage, migration, per-format stats` and push; comment + close Forgejo issue `#4` via API (same credential pattern as issues #1–#3).

---

## Self-Review

**1. Spec coverage:** §3 logging → Task 1. §4 bars → Tasks 2+8. §5 statistics → Tasks 3+8. §6 preflight → Task 4 (+DB clause in 6/9, PDF/A-local in 4, book-rebuild-local in 8, image-retry-local in 7). §7 SQLite/media → Task 6. §8 yearly books → Task 8. §9 image retries → Tasks 5+7. §10 migration → Task 7. §11 checkpoint/DB authority → Tasks 4/6/7. §12 read-only → Task 9. §13 docs → Task 10. §14 tests → embedded per task (logging/stats/preflight/SQLite/yearly/retries/migration suites). §15 DoD → verified in Task 10 + per-task gates. §16 order → preserved, with preflight (step 3) landing before the DB exists (temporary JSON-based EPUB clause, swapped in Task 6) so each stage stays independently green.

**2. Step scan:** Every task has a concrete failing-test step with exact assertions, an implementation step naming functions/signatures/paths from its Interfaces block, verified commands, and a commit. No-server/no-network constraints are pinned in Global Constraints. The two schema deviations (nullable url, `meta` table) are decided up front rather than left to implementers.

**3. Type consistency:** `archive_post` result dict keys (`pdf/pdfa/md/epub/warc` → `created|reused|failed`, plus `pdf_dependency`) are produced in Task 3 and consumed by `FormatStats.record` and `run()`; Task 4's preflight reuses the same outcome vocabulary. `YearEpubStore` method names (`upsert_post`, `get_post`, `verify_post`, `record_image_result`) are defined in Task 6 and consumed unchanged in Tasks 7–9. Image record shape defined in Task 5, consumed in Tasks 6–7. `build_year_epub` report keys defined in Task 8, consumed by `format_summary` (Task 3's renderer gains the year block then — implementer must keep the key names `status/chapters/images_embedded/images_unavailable/path`).

**4. Review Focus:** five items listed above; each maps to a pinned test in Tasks 4 (zero-byte artifacts), 7 (interruption idempotence), 8 (year isolation/rebuild-one-year), 7 (retryable-image local repair), and 3 (stats invariants/exit codes).

**5. Proportion:** ~10 tasks for a 16-section spec across logging, stats, HTTP retries, storage, migration, and book generation — each independently shippable. Bodies are specified only where behavior is non-obvious (retry policy, migration ledger, atomic build validation); pure plumbing is left to the implementer.

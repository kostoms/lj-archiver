# EPUB Checkpoint Performance Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove the quadratic cost of EPUB archiving: `checkpoint.json` must stop storing full post HTML and base64 images, `_epub_data_contains` must be O(1), and checkpoint serialization must not happen after every post.

**Architecture:** Split state from content. Each EPUB entry is stored once in its own file under `epub-data/<id>.json`; the checkpoint keeps only a small ref (`id`, `url`, `title`, `date`). Legacy checkpoints with inline `epub_data` are migrated in place (idempotently) at load/run time. Checkpoint saves in the post loop become periodic (every 10 posts) plus a final save; entry files are written immediately per post, so a crash loses at most the periodic window of refs — redoing those posts overwrites the same deterministic entry files.

**Tech Stack:** Python 3.9+, stdlib only for new code (`hashlib`, `json`, `os`); existing test stack (pytest, offline fakes).

## Global Constraints

- Tests stay fully offline (no network/LJ/Chromium); new tests use tmp dirs and fakes like the existing suite.
- Local git only per-task commits; push to Forgejo `origin` after each verified task is acceptable (remote exists, HTTP origin with stored credentials).
- Never read `archive*` directories or `.env` values in tests.
- Backward compatibility: a checkpoint written by the old code (inline `epub_data` with `html`/`images`, possibly without `url` on legacy entries) must load and migrate without data loss. Downgrade compatibility is explicitly NOT provided: an old binary reading a migrated checkpoint (refs without html) would build an incomplete EPUB — document this in CHANGELOG.
- `epub_data` key name in the checkpoint dict is kept (now a list of refs) to minimize churn in `refresh_checkpoint_meta`, `run()`, and tests; its docstrings/comments must be updated to say "refs".
- Entry identity is deterministic: `id = sha256(url)[:32]`; for legacy entries without `url`, `sha256(title + "|" + date)[:32]`. Same post reprocessed overwrites the same file — no duplicates, no orphan accumulation for the same archive.
- Atomicity pattern reused: write tmp file in the same directory + `os.replace` (as in `save_checkpoint`).

## Review Focus

1. Crash mid-migration: entry files written but checkpoint not yet replaced — rerun must re-migrate idempotently to the same filenames, losing nothing.
2. Username change clears refs (existing rule: previous user's posts must not leak into the book); orphaned `epub-data/*.json` files from the previous user remain on disk in v1 — known limitation, possible follow-up cleanup task. Refs themselves must never survive a username change.
3. Entry file missing/corrupt at EPUB build time: run must fail (non-zero exit), log the post URL, and build the book without that entry rather than crash or silently omit it.
4. Periodic saves lose up to 9 posts of progress on a hard crash/kill — acceptable because entry files are already durable and redo is idempotent; normal completion always ends with a final save.
5. Private in-memory index (`_epub_url_set`) must never be serialized into `checkpoint.json` (sets are not JSON-serializable and would break `save_checkpoint`).

---

### Task 1: EPUB entry storage outside the checkpoint (+ legacy migration)

**Files:**
- Modify: `lj_archiver.py` (constants near `CHECKPOINT_FILE`; helpers after `_epub_data_contains`; call migration from `load_checkpoint` or at `run()` start — decide in Step 3, prefer `load_checkpoint` so all callers benefit... note `load_checkpoint` currently returns data without saving; migration marks refs in memory and the next `save_checkpoint` persists them. Loading entry files is NOT done at load time.)
- Create: `tests/test_epub_storage.py`
- Modify tests if needed: `tests/test_checkpoint.py` (load normalization)

**Interfaces:**
- Produces:
  - `EPUB_DATA_DIRNAME = "epub-data"`
  - `epub_entry_id(url: str, title: str = "", date: str = "") -> str` — sha256 hexdigest `[:32]` of url, or of `title|date` when url empty.
  - `write_epub_entry(base_dir: Path, entry: dict) -> dict` — writes `entry` (keys url/title/date/html/images) atomically to `base_dir/epub-data/<id>.json`, returns ref `{"id", "url", "title", "date"}` (url may be `""` for legacy).
  - `load_epub_entry(base_dir: Path, ref: dict) -> dict | None` — returns parsed entry or `None` on missing/corrupt file.
  - `migrate_epub_data(base_dir: Path, cp: dict) -> dict` — for each `cp["epub_data"]` item: if it has `html` (inline legacy) → `write_epub_entry`; if it already is a ref (has `id`, no `html`) → keep; replace list with refs; idempotent.
- Consumes: existing `_empty_checkpoint`, `load_checkpoint` normalization.

- [ ] **Step 1: Write failing tests**

```python
def test_write_and_load_epub_entry_roundtrip(tmp_path): ...
def test_migrate_legacy_inline_entries_becomes_refs(tmp_path): ...
def test_migrate_is_idempotent(tmp_path): ...
def test_migrate_legacy_entry_without_url(tmp_path): ...
def test_checkpoint_after_migration_has_no_html_or_images(tmp_path): ...
```

Assertions: roundtrip returns the original entry; after migration `cp["epub_data"]` items have `id/url/title/date` and no `html`/`images` keys; `json.dumps(cp)` contains neither the html nor base64 payload; migrated files exist; second migration returns identical refs.

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_epub_storage.py -q`
Expected: FAIL (helpers not defined).

- [ ] **Step 3: Implement storage helpers + migration**

Implement the four functions above. Call `migrate_epub_data` in `load_checkpoint` after type normalization (only when `base_dir/epub-data` files need writing; wrap per-entry errors: log error, keep the inline entry as-is so no data is lost, continue). Ensure `save_checkpoint` excludes any keys starting with `_` (needed already for Task 2's index — do it here defensively via `{k: v for k, v in checkpoint.items() if not k.startswith("_")}`).

- [ ] **Step 4: Run tests to verify GREEN + full suite**

Run: `venv/bin/python -m pytest -q`
Expected: PASS (existing tests unaffected; nothing consumes refs yet).

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_epub_storage.py
git commit -m "feat: store EPUB entries in epub-data/ files with legacy migration"
```

### Task 2: O(1) contains, archive_post writes refs, run() builds EPUB from refs

**Files:**
- Modify: `lj_archiver.py` (`_epub_data_contains` ~L546, `refresh_checkpoint_meta`, `archive_post` need_epub block ~L1074/L1093-1100, `run()` EPUB block ~L1262-1310)
- Modify tests: `tests/test_archive_post.py`, `tests/test_run.py`, `tests/test_checkpoint.py` (existing epub_data literals become refs / use `write_epub_entry`)

**Interfaces:**
- Consumes (Task 1): `write_epub_entry`, `load_epub_entry`, `epub_entry_id`.
- Produces:
  - `_epub_url_set(cp) -> set[str]` — lazily built and cached in `cp["_epub_url_set"]` from ref urls (and legacy inline entries pre-migration); `_epub_contains` then O(1) by url, with the title+date fallback only for legacy entries lacking `url` (fallback may remain a scan over legacy entries only — after migration there are none, so steady-state is O(1)).
  - `_epub_note_ref(cp, ref)` — appends ref and updates the cached set.
  - `refresh_checkpoint_meta`: when it clears `epub_data` (username change), also drop `cp["_epub_url_set"]`.
  - `archive_post`: on `need_epub`, calls `write_epub_entry(base_dir, epub_entry)` and `_epub_note_ref(...)` instead of appending the inline entry. Satisfaction check unchanged in meaning (ref present).
  - `run()` EPUB block: filter refs by `_entry_in_range(ref)` (date is in the ref — no file loading for excluded entries); load in-range entries via `load_epub_entry`; missing/corrupt entry → `logger.error` with url, `failed_count += 1`, skip that entry, still build the book from the rest. Empty-refs/stale-book logic (fourth review pass) unchanged but keyed on refs.

- [ ] **Step 1: Write failing tests**

Update/add in `tests/test_epub_storage.py`: `_epub_data_contains` true after `_epub_note_ref` without scanning (functional: refs present → True; cleared → False). Update `test_archive_post` epub tests: after a run, `cp["epub_data"]` holds a ref (no `html` key) and `load_epub_entry` returns the html; rerun does not rewrite (embed stub call count stays). Update `test_run` epub tests: preset refs + entry files via `write_epub_entry`; filter-by-range still passes only in-range entries (capture via stubbed `create_epub`); missing entry file → run returns 1 and book built from remaining entries; existing empty-filter stale-book test adapted to refs.

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_epub_storage.py tests/test_archive_post.py tests/test_run.py -q`
Expected: FAIL (refs not produced / contains still scans inline entries).

- [ ] **Step 3: Implement wiring**

As per Interfaces. Keep `_epub_data_contains(cp, url, title, date)` signature (3 call sites).

- [ ] **Step 4: Run full suite**

Run: `venv/bin/python -m pytest -q`
Expected: PASS, all updated tests green.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_epub_storage.py tests/test_archive_post.py tests/test_run.py tests/test_checkpoint.py
git commit -m "feat: EPUB entries as refs with O(1) index; build book from epub-data files"
```

### Task 3: Periodic checkpoint saves in the post loop

**Files:**
- Modify: `lj_archiver.py` (`CHECKPOINT_SAVE_EVERY = 10` constant near `MAX_RETRIES`; `run()` post loop save call)
- Modify tests: `tests/test_run.py`

**Interfaces:**
- Consumes: `save_checkpoint` unchanged.
- Produces: in the post loop, save only when `idx % CHECKPOINT_SAVE_EVERY == 0`, plus one unconditional final save after the loop (before the EPUB block). The existing save after `collect_posts` stays.

- [ ] **Step 1: Write failing test**

`test_run_saves_checkpoint_periodically`: preset 25 posts (fake `archive_post` True), counting wrapper around `save_checkpoint`; assert saves during processing == 3 (posts 10, 20, final) — excluding any load-time save (migration in Task 1 must not save during load; if it does, adjust the count expectation and document it in the test).

- [ ] **Step 2: Run test to verify RED**

Run: `venv/bin/python -m pytest tests/test_run.py::test_run_saves_checkpoint_periodically -q`
Expected: FAIL (save called 25 times).

- [ ] **Step 3: Implement**

Replace the per-post `save_checkpoint(base_dir, checkpoint)` with the periodic condition + final save after the loop. Comment why: entry files are durable per post; refs are small; a crash loses at most `CHECKPOINT_SAVE_EVERY - 1` ref registrations.

- [ ] **Step 4: Run full suite; Expected: PASS.**

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_run.py
git commit -m "perf: save checkpoint every 10 posts plus a final save"
```

### Task 4: Docs, changelog, final verification

**Files:**
- Modify: `README.md`, `README.ru.md`, `CHANGELOG.md`, `CONTRIBUTING.md` (only if it documents checkpoint behavior)

- [ ] **Step 1: Docs**

README Archive Structure: add `epub-data/` next to `checkpoint.json`; note entries are per-post JSON files and the checkpoint holds refs. Troubleshooting/Known Trade-offs: periodic saves (crash may redo up to 9 posts; EPUB entry files are not lost), legacy checkpoint auto-migration on first load, no downgrade compatibility. CHANGELOG `[Unreleased]`: Changed bullets for the split storage, O(1) index, periodic saves.

- [ ] **Step 2: Verify**

Run: `venv/bin/python -m pytest -q && venv/bin/python -m py_compile lj_archiver.py && venv/bin/python lj_archiver.py --help`
Expected: all pass, `--help` exit 0.

- [ ] **Step 3: Size sanity check (offline, synthetic)**

Small script/test: build a checkpoint with N=200 refs via the new code path and assert `len(json.dumps(cp))` stays O(N) small (e.g. `< 200 * 200` bytes) regardless of entry html/images sizes — this is the regression test for the original issue. Add it to `tests/test_epub_storage.py` if not covered by Task 1 assertions.

- [ ] **Step 4: Commit + push**

```bash
git add README.md README.ru.md CHANGELOG.md tests/test_epub_storage.py
git commit -m "docs: document epub-data storage, migration, periodic checkpoint saves"
git push origin master
```

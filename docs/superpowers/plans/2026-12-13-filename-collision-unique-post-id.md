# Filename Collision Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give every journal post a unique, stable filename so two different posts can never overwrite each other's PDF/PDF/A/Markdown/WARC files, and migrate existing archives (old-style filenames) forward automatically on the next run.

**Architecture:** One pure helper builds the new filename base `{date}_{time}.{sanitized_title}.{suffix}`, where `suffix` is the first 12 hex chars of `sha256(normalize_url(url))` — the URL is the post's real identity, so the suffix is unique per post (and per journal, since the canonical URL contains the username host) regardless of date/time/title collisions from `sanitize_filename()` truncation/replacements. `archive_post` computes both the new base and the legacy base; in normal mode it renames legacy files (PDF, PDF/A, WARC, the Markdown file + its `images/` companion dir, fixing image links inside the Markdown) to the new names before the existing existence/done checks, so an existing archive is migrated in place without re-downloading. Read-only mode never renames but accepts a legacy file as satisfying the existence check.

**Tech Stack:** Python ≥3.9, stdlib only (`hashlib` already imported for `epub_entry_id`), existing offline pytest suite with `FakePage`/`FakeContext` fixtures.

**Spec:** Forgejo issue #2 «Возможна потеря постов из-за совпадения имён файлов» (P1, archive integrity). This plan file; no separate spec doc.

## Global Constraints

- Tests are offline only (no network, no real LiveJournal): reuse the fake-page patterns in `tests/test_archive_post.py`; run with `venv/bin/python -m pytest -q`.
- Monolith stays: no module split; new pure helpers live next to `sanitize_filename()` / `normalize_url()` in `lj_archiver.py`.
- Checkpoint format does not change: done-tracking stays keyed by URL (`pdf_done`, `md_done`, …). No checkpoint migration.
- Never read the contents of `archive*/` directories or `.env` values while working on this.
- Local git commits only per task; push to `origin master` (Forgejo, HTTP) after the final task.
- EPUB is unaffected: book filename is already per-username (`{username}_lj_archive.epub`), per-post EPUB entry files are already keyed by URL hash (`epub_entry_id`, `lj_archiver.py:438`), and chapter image names are index-prefixed in `create_epub`.

## Design decisions (made here, not left to the implementer)

1. **Suffix = short URL hash, not the LJ numeric post ID.** `sha256(normalize_url(url))[:12]`. Rejected alternatives: the numeric ID from `/(\d+)\.html$` (URL forms vary — old `/users/…`, date-path style — and whether itemids are globally unique across journals is not guaranteed; the hash of the canonical URL covers every form and includes the username host). 12 hex chars = 48 bits, collision probability negligible for personal archives. Trade-off accepted: suffix is opaque; the readable `{date}_{time}.{title}` prefix stays.
2. **Codified byte budget:** title is capped at 100 chars / 200 UTF-8 bytes by `sanitize_filename()` (`lj_archiver.py:154-165`, `SANITIZE_MAX_BYTES=200`, tuned as "200 + 22 < 255B limit"). The suffix adds 13 bytes (`"." + 12 hex`); worst case is `17 (date_time.) + 200 (title) + 13 (suffix) + 4 (.pdf) = 234 bytes < 255`. No change to the cap needed; a test pins the worst case.
3. **Migration = rename, not regenerate.** On the first run after upgrade, `archive_post` renames legacy → new per format **before** the done/existence logic (and never in read-only mode). If both new and legacy exist, new wins and legacy is left untouched. If a rename fails, log a warning and continue — the existence checks then simply regenerate that format at the new path (correct, just re-downloads). The Markdown companion dir is renamed too, and `./{legacy_base}/images/` links inside the Markdown are rewritten to `./{new_base}/images/`, otherwise migrated Markdown would link to a nonexistent directory.
4. **Already-collided archives are only partially healable.** If two posts already shared one legacy file, the first post processed renames it (its content may actually be the other post's — undetectable in general), and the second finds no legacy file left and regenerates correctly. Document this limitation and the manual cure (delete the suspect new-suffix file; the next run regenerates it because "done" requires the file to exist).
5. **Per-username subdirectories are out of scope here** (separate future issue if wanted). The URL-hash suffix already prevents cross-journal filename collisions in a shared output directory, and moving everything under `archive/<username>/` would relocate `checkpoint.json` and break existing archives far more invasively than this fix. EPUB filename and EPUB entry files have no cross-user collision today.

## Review Focus

1. Two posts with identical date, minute-precision time, and sanitized title but different URLs must produce different files in **all** formats (the overwriting bug).
2. Two different raw titles that sanitize to the same string (e.g. `A/B` vs `A?B`, or titles differing only after the 100-char truncation) must still get different filenames.
3. An existing archive with only legacy filenames and a checkpoint marking posts done must be migrated by renaming — no `page.pdf()` recall, no embed/image re-download — and migrated Markdown image links must resolve to the renamed `images/` dir.
4. Read-only mode against an un-migrated archive (legacy files only) must report complete, and must not rename anything.
5. A past collision in a legacy archive: after the first post renames the shared legacy file, the second post (different URL, same legacy base) must regenerate its file instead of believing the renamed one is its own.
6. Worst-case filename byte length (long emoji/Cyrillic title + suffix + `.pdf`) stays ≤ 255 bytes.

---

### Task 1: Pure filename helpers

**Files:**
- Modify: `lj_archiver.py` (helpers after `normalize_url`, ~line 177; add line-length-safe wrapping ≤88 chars like the rest of the recent code)
- Test: `tests/test_post_filename.py` (new)

**Interfaces:**
- Produces: `post_url_suffix(url: str) -> str` — 12 hex chars of `sha256(normalize_url(url).encode("utf-8"))`.
- Produces: `legacy_filename_base(date_str: str, time_str: str, title: str) -> str` — the current formula `f"{date_str}_{time_str.replace(':', '-')}.{sanitize_filename(title)}"` (kept byte-for-byte identical to today's `lj_archiver.py:1132` for migration).
- Produces: `post_filename_base(url, date_str, time_str, title) -> str` — `f"{legacy_filename_base(...)}.{post_url_suffix(url)}"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_same_datetime_and_title_different_urls_get_different_bases():
    a = post_filename_base("https://alice.livejournal.com/111.html",
                           "2020-05-12", "14:30", "My post")
    b = post_filename_base("https://alice.livejournal.com/222.html",
                           "2020-05-12", "14:30", "My post")
    assert a != b
    assert a.startswith("2020-05-12_14-30.My_post.")

def test_titles_sanitizing_to_same_string_still_differ_by_url():
    a = post_filename_base(U1, "2020-05-12", "14:30", "A/B")
    b = post_filename_base(U2, "2020-05-12", "14:30", "A?B")
    assert a != b  # both sanitize to A_B; suffix differs

def test_suffix_is_stable_and_url_form_insensitive():
    assert post_url_suffix("http://alice.livejournal.com/1.html") == \
        post_url_suffix("https://alice.livejournal.com/1.html")

def test_legacy_base_matches_current_formula_exactly():
    assert legacy_filename_base("2020-05-12", "14:30", "My post") == \
        "2020-05-12_14-30.My_post"

def test_long_title_with_suffix_stays_within_255_bytes():
    base = post_filename_base(U1, "2020-05-12", "14:30", "😀" * 100)
    assert len(f"{base}.pdf".encode("utf-8")) <= 255
```

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_post_filename.py -q`
Expected: FAIL with `ImportError`/`NameError` (helpers do not exist).

- [ ] **Step 3: Implement the three helpers in `lj_archiver.py`**

Place them right after `normalize_url` (after line 175). `hashlib` is already imported (used by `epub_entry_id`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_post_filename.py -q`
Expected: PASS (5 tests). Full suite still green.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_post_filename.py
git commit -m "feat: pure post filename helpers with URL-hash suffix"
```

### Task 2: Wire new filenames into archive_post + legacy rename migration

**Files:**
- Modify: `lj_archiver.py` (`archive_post` filename/path block ~lines 1130-1151, read-only block ~1153-1180, Markdown link rewrite ~line 1229)
- Test: `tests/test_archive_post.py` (update hardcoded `BASE` expectations to the helper; add migration/collision/read-only tests using its existing `FakePage`/`FakeContext` and `_embed_stub` patterns)

**Interfaces:**
- Consumes: `post_filename_base`, `legacy_filename_base` from Task 1.
- Produces: migration helpers (module-level, next to the filename helpers):
  - `_rename_legacy_file(legacy: Path, new: Path) -> None` — if `new` missing and `legacy` exists: `legacy.rename(new)` (creating `new.parent` first); any `OSError` → `logger.warning(...)`, never raise.
  - `_migrate_legacy_markdown(legacy_base: str, new_base: str, legacy_md: Path, new_md: Path, legacy_dir: Path, new_dir: Path) -> None` — rename companion dir if new dir missing and legacy dir exists; rename md file (reading its text and replacing `./{legacy_base}/images/` with `./{new_base}/images/` before writing to the new path — do not leave the old file behind); failures logged, never raised.

- [ ] **Step 1: Write the failing tests**

Integration tests in `tests/test_archive_post.py` style (preset checkpoint done-lists, fake page/env):

```python
def test_two_posts_same_name_different_urls_do_not_overwrite(): ...
    # post A (url1) pdf done; archive post B (same date/time/title, url2):
    # a second, distinct .pdf file appears; A's file content untouched.

def test_legacy_files_are_renamed_not_regenerated(): ...
    # legacy-named pdf + md file + md/images dir on disk, checkpoint done:
    # after archive_post: files exist under NEW names with same bytes,
    # page.pdf NOT called, embed stub NOT called, legacy names gone,
    # md content links point to ./{new_base}/images/ and resolve on disk.

def test_read_only_accepts_legacy_files_and_renames_nothing(): ...
    # only legacy files exist, all formats requested -> True; legacy paths still present.

def test_past_collision_second_post_regenerates(): ...
    # one legacy pdf file, checkpoint pdf_done=[url1, url2] (same legacy base):
    # archive url1 -> legacy renamed to url1's new name;
    # archive url2 -> page.pdf called again (regenerates its own file).
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_archive_post.py -q -k "overwrite or legacy or collision"`
Expected: FAIL (old single-name behavior; files collide / no rename).

- [ ] **Step 3: Implement**

In `archive_post`, replace the filename block:

```python
safe_title = sanitize_filename(stored_title)
year = date_str[:4]
filename_base = post_filename_base(url, date_str, time_str, stored_title)
legacy_base = legacy_filename_base(date_str, time_str, stored_title)
```

Define new paths from `filename_base` (unchanged code) and legacy paths from `legacy_base` alongside. Then:

- **Normal mode, before the `read_only` branch:** if `legacy_base != filename_base`: `_rename_legacy_file` for pdf/pdfa/warc pairs; `_migrate_legacy_markdown(...)` for the md pair.
- **Read-only mode:** each existence check becomes `new.exists() or legacy.exists()` (md: `(new_md.exists() or legacy_md.exists()) and (new_dir/"images").exists() or (legacy_dir/"images").exists()` — accept either complete pair).
- Update the `archive_post` docstring "File Naming" section and the top-level naming comment to the new pattern with the suffix explained.
- Update existing tests that hardcode on-disk filenames (`BASE` constant ~line 208ff, the `"2020-01-01_10-00.T.pdf"` literal ~line 334) to build expected names via `post_filename_base(...)` / `legacy_filename_base(...)` instead of string literals.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python -m pytest -q`
Expected: PASS — whole suite green (141 existing + new), including the read-only/file-existence tests from previous passes updated to new names.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_archive_post.py
git commit -m "fix: unique per-post filenames (URL-hash suffix) with legacy rename migration"
```

### Task 3: Docs (README EN/RU + CHANGELOG)

**Files:**
- Modify: `README.md`, `README.ru.md` (Archive Structure naming pattern line and tree example; Troubleshooting/Known Trade-offs note)
- Modify: `CHANGELOG.md` (`[Unreleased]` → new `### Fixed` subsection at the top of the Unreleased list)

**Interfaces:**
- Consumes: final naming pattern from Task 2. No code changes.

- [ ] **Step 1: Update naming documentation**

Pattern becomes `{date}_{time}.{sanitized_title}.{12-hex URL hash}.{ext}` with one sentence why (URL is the post identity; prevents overwrites when date/time/title coincide). Tree example filenames gain the `.<hash>` segment.

- [ ] **Step 2: Document migration + past-collision limitation**

Add to Known Trade-offs / Известные компромиссы (renumber carefully, EN and RU identically):

- Existing archives are renamed automatically on the next run (old names → new names, Markdown links fixed); nothing is re-downloaded if the checkpoint already marks posts done.
- If two posts collided under the old naming, one file was already overwritten in the past and cannot be recovered by renaming; after migration, delete a suspect file (and for Markdown its `images/` folder) and re-run — it will be regenerated because a format counts as done only when its file exists.

- [ ] **Step 3: CHANGELOG entry**

Under `## [Unreleased]`, new top subsection `### Fixed (filename collisions)`: per-post filenames now end with a 12-char hash of the canonical post URL before the extension; legacy-named files are renamed automatically on the next run; note the past-collision limitation. Also one bullet under `### Changed` if a subsection is preferred — pick `Fixed` only, keep it singular.

- [ ] **Step 4: Verify and commit**

Run: `venv/bin/python -m pytest -q && venv/bin/python -m py_compile lj_archiver.py`
Expected: all green.

```bash
git add README.md README.ru.md CHANGELOG.md
git commit -m "docs: document unique per-post filenames and legacy rename migration"
git push origin master
```

---

## Self-review notes

- Spec coverage: unique suffix (Tasks 1-2), sanitize-collision source (Task 1 test 2 + suffix by construction), overwrite consequence (Task 2 test 1), checkpoint-by-URL interplay (migration before existence checks; past-collision test 4), docs (Task 3). Per-username directories: explicitly deferred with rationale (decision 5) — a separate issue if the user wants the layout change anyway.
- Review Focus items 1-6 map to tests: 1→Task2 test 1 (ALL formats? assert pdf + md + warc distinct paths; pdfa uses same base as pdf by construction `convert_pdf_to_pdfa(pdf_path.name)`), 2→Task1 test 2, 3→Task2 test 2, 4→Task2 test 3, 5→Task2 test 4, 6→Task1 test 5.
- No interface drift: helpers are produced in Task 1 with exact signatures and consumed unchanged in Task 2; docs consume the final pattern in Task 3.

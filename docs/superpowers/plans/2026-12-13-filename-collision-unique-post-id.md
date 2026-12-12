# Filename Collision Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give every journal post a unique, stable filename so two different posts can never overwrite each other's PDF/PDF/A/Markdown/WARC files, and migrate existing archives (old-style filenames) forward automatically on the next run.

**Architecture:** The post's LiveJournal ID, extracted from its URL, becomes the filename suffix: `{date}_{time}.{sanitized_title}.{post_id}`. A post whose URL has no extractable ID keeps the current name unchanged — unless another ID-less post in the same run would produce the same legacy name, in which case the colliding ID-less posts get sequential synthetic suffixes `n1`, `n2`, … (letter-prefixed so they can never be mistaken for a real post ID), assigned deterministically by sorted URL. `archive_post` computes both the new base and the legacy base; in normal mode it renames legacy files (PDF, PDF/A, WARC, the Markdown file + its `images/` companion dir, fixing image links inside the Markdown) to the new names before the existing existence/done checks, so an existing archive is migrated in place without re-downloading. Read-only mode never renames but accepts a legacy file as satisfying the existence check. Additionally, `run()` refuses to operate on an archive directory whose checkpoint belongs to a different username: `checkpoint.json` meta already stores the owner username, and a mismatch (canonicalized for case/`_` vs `-`) aborts with an explanatory error and exit code 1 before the browser is even launched — one output directory is one journal, enforced instead of merely documented.

**Tech Stack:** Python ≥3.9, stdlib only (`re`, `urllib.parse` already used), existing offline pytest suite with `FakePage`/`FakeContext` fixtures.

**Spec:** Forgejo issue #2 «Возможна потеря постов из-за совпадения имён файлов» (P1, archive integrity). This plan file; no separate spec doc.

## Global Constraints

- Tests are offline only (no network, no real LiveJournal): reuse the fake-page patterns in `tests/test_archive_post.py`; run with `venv/bin/python -m pytest -q`.
- Monolith stays: no module split; new pure helpers live next to `sanitize_filename()` / `normalize_url()` in `lj_archiver.py`.
- Checkpoint format does not change: done-tracking stays keyed by URL (`pdf_done`, `md_done`, …). The filename resolution cache is a private in-memory key (`_filename_bases`, stripped by `save_checkpoint` like `_epub_url_set`) and is never persisted.
- One output directory = one journal, enforced by the checkpoint owner guard (decision 8), not just documented. Post IDs are unique within a journal; that is the uniqueness basis for the suffix.
- Never read the contents of `archive*/` directories or `.env` values while working on this.
- Local git commits only per task; push to `origin master` (Forgejo, HTTP) after the final task.
- EPUB is unaffected: book filename is already per-username (`{username}_lj_archive.epub`), per-post EPUB entry files are already keyed by URL hash (`epub_entry_id`, `lj_archiver.py:438`), and chapter image names are index-prefixed in `create_epub`.

## Design decisions (made here, not left to the implementer)

1. **Suffix = the post's LJ ID extracted from the URL** (`/(\d+)\.html$` on the last path segment of `normalize_url(url)`), e.g. `2020-05-12_14-30.My_Post.123456789.pdf`. Within one journal the ID is unique, human-meaningful, and stable. (A URL-hash suffix was considered and rejected by the user in favour of the readable ID.)
2. **ID-less posts: no suffix unless they collide.** If `extract_post_id` returns `None` and no other ID-less post in the current post list shares the same legacy base, the filename is exactly today's name (zero churn for such posts). If two or more ID-less posts share a legacy base, they get `.n1`, `.n2`, … assigned in sorted-URL order (deterministic across runs given the same post list). The `n` prefix guarantees a synthetic suffix can never look like a real post ID. A mixed group (one post with ID, one without, same legacy base) is **not** a collision: names are `base.{id}` vs `base` and already differ. Grouping for ID-less peers uses a filesystem-safe key — `NFC(legacy_base).casefold()` — so titles differing only by letter case (`Post` vs `post`) or by Unicode normalization form (NFC vs NFD `café`) also count as colliding and get `n*` suffixes; this keeps names unique on case-/normalization-insensitive filesystems (Windows/macOS), not just Linux.
3. **Collision groups are computed once per run, not per post.** `build_filename_bases(posts)` groups by legacy base; `archive_post` caches the resulting `url → base` dict in `checkpoint["_filename_bases"]` on first use (private key, never serialized). This avoids re-scanning/sanitizing all posts for every post (the O(N²) mistake from issue #1 must not come back). If `post_info` is not in the cached map (direct/unit calls without a `posts` list), fall back to computing its base with `posts=[post_info]`.
4. **Migration = rename, not regenerate.** On the first run after upgrade, `archive_post` renames legacy → new per format **before** the done/existence logic (and never in read-only mode; skipped entirely when new base == legacy base). If both new and legacy exist, new wins and legacy is left untouched. If a rename fails, log a warning and continue — the existence checks then simply regenerate that format at the new path (correct, just re-downloads). The Markdown companion dir is renamed too, and `./{legacy_base}/images/` links inside the Markdown are rewritten to `./{new_base}/images/`, otherwise migrated Markdown would link to a nonexistent directory.
5. **No per-username subdirectories.** The tool archives the user's own journal into an output directory; per-user subdirs are unnecessary complexity and would relocate `checkpoint.json`, breaking existing archives. Instead, cross-journal reuse of a directory is *refused* by the owner guard (decision 8). Document "one output directory per journal" in README.
8. **Checkpoint owner guard (hard error on wrong directory).** `checkpoint.json` meta stores the username the archive was made for. In `run()`, immediately after `load_checkpoint` (before login/browser launch, in both normal and read-only modes), if a stored owner exists and does not match `--username` under canonicalization (strip, lowercase, `_` → `-`, so `Alice_Smith` ≡ `alice-smith`), log an explanation — directory belongs to user X, you passed Y, use a separate `--output` per journal (or `--username X` for this directory; to start over use an empty directory, merely deleting `checkpoint.json` in a populated dir risks collisions with leftover files) — and return 1 without touching anything. A checkpoint with no stored owner (absent file, empty/absent meta, legacy pre-meta file) does not block: the current username is adopted and recorded by the existing `refresh_checkpoint_meta` flow. The guard relies on `checkpoint.json` being present; deleting it defeats the guard (documented residual risk). Note this supersedes the previous "username change discards posts/epub_data and continues" behaviour of `run()` — `refresh_checkpoint_meta` itself is unchanged (still only reachable for same-user range changes and legacy adoption), and its epub-clearing on direct username change remains as defence in depth for non-`run()` callers.
6. **Already-collided archives are only partially healable.** If two posts already shared one legacy file, the first post processed renames it (its content may actually be the other post's — undetectable in general), and the second finds no legacy file left and regenerates correctly. Document this limitation and the manual cure (delete the suspect suffixed file; the next run regenerates it because "done" requires the file to exist).
7. **Codified byte budget:** title is capped at 100 chars / 200 UTF-8 bytes by `sanitize_filename()` (`lj_archiver.py:154-165`, `SANITIZE_MAX_BYTES=200`, tuned as "200 + 22 < 255B limit"). The suffix adds ≤13 bytes for realistic LJ IDs (≤12 digits + dot) and 3-4 bytes for `n1`/`n2`; worst realistic case `17 (date_time.) + 200 (title) + 13 (suffix) + 4 (.pdf) = 234 bytes < 255`. No change to the cap needed; a test pins the worst case with a 12-digit ID.

## Review Focus

1. Two posts with identical date, minute-precision time, and sanitized title but different LJ IDs must produce different files in **all** formats (the overwriting bug).
2. Two different raw titles that sanitize to the same string (e.g. `A/B` vs `A?B`, or titles differing only after the 100-char truncation) must still get different filenames (via differing post IDs).
3. ID-less URLs: one such post alone keeps today's exact filename; two ID-less posts sharing a legacy base get `n1`/`n2` by sorted URL; a mixed ID/ID-less pair sharing a legacy base does not collide and the ID-less one gets no suffix.
4. An existing archive with only legacy filenames and a checkpoint marking posts done must be migrated by renaming — no `page.pdf()` recall, no embed/image re-download — and migrated Markdown image links must resolve to the renamed `images/` dir.
5. Read-only mode against an un-migrated archive (legacy files only) must report complete, and must not rename anything.
6. A past collision in a legacy archive: after the first post renames the shared legacy file, the second post (different URL, same legacy base) must regenerate its file instead of believing the renamed one is its own.
7. Worst-case filename byte length (long emoji/Cyrillic title + 12-digit ID suffix + `.pdf`) stays ≤ 255 bytes; filename resolution for many posts is built once (cache), not recomputed per post.
8. Every filename-collision variant has a dedicated test: identical date/time/title with different IDs; titles colliding via sanitize replacements (`A/B` vs `A?B`), via spaces-vs-underscores (`My post` vs `My_post`), via 100-char truncation, via byte-cap truncation (Cyrillic/emoji), via empty/punctuation-only titles → `untitled`; case-only differences (ID-less → `n*`); Unicode normalization differences (ID-less → `n*`); ID-less single/pair/trio; mixed ID + ID-less; same post re-run (stable name, no duplicates, http/https/query/trailing-slash URL forms give the same suffix).
9. Wrong-directory protection: checkpoint with a different stored username → `run()` returns 1 before launching the browser or touching files, with the explanation logged; same username in a format variant (`alice-smith` vs `alice_smith`, case) proceeds; checkpoint without meta (legacy) adopts the current username instead of blocking.

---

### Task 1: Pure filename helpers

**Files:**
- Modify: `lj_archiver.py` (helpers after `normalize_url`, ~line 177; keep added lines ≤88 chars like the rest of the recent code)
- Test: `tests/test_post_filename.py` (new)

**Interfaces:**
- Produces: `extract_post_id(url: str) -> str | None` — last path segment of `normalize_url(url)` matching `(\d+)\.html$`, else `None`.
- Produces: `legacy_filename_base(date_str: str, time_str: str, title: str) -> str` — the current formula `f"{date_str}_{time_str.replace(':', '-')}.{sanitize_filename(title)}"` (byte-for-byte today's `lj_archiver.py:1132`, kept for migration).
- Produces: `post_filename_base(url, date_str, time_str, title, posts=()) -> str` — peer-aware single-post naming: ID → `legacy.{id}`; ID-less → `legacy` if it is the only ID-less post with that legacy base among `posts` (itself included), else `legacy.n{k}` with `k` = 1-based position among those ID-less peers sorted by URL.
- Produces: `build_filename_bases(posts) -> dict[str, str]` — `url → base` for a whole post list (dicts with `url`/`date`/`time`/`title`), applying the same rules with one grouping pass. `archive_post` will cache this; `post_filename_base` must agree with it for every post in the list.

- [ ] **Step 1: Write the failing tests**

```python
def test_post_id_suffix_from_url():  # Review Focus 1
    assert post_filename_base(
        "https://alice.livejournal.com/123456789.html",
        "2020-05-12", "14:30", "My post",
    ) == "2020-05-12_14-30.My_post.123456789"

def test_same_name_different_ids_differ():  # Review Focus 1+2
    a = post_filename_base(U1, "2020-05-12", "14:30", "A/B")
    b = post_filename_base(U2, "2020-05-12", "14:30", "A?B")  # both sanitize to A_B
    assert a != b

def test_id_less_single_post_keeps_legacy_name():  # Review Focus 3
    assert post_filename_base(
        "https://alice.livejournal.com/about",  # no numeric .html tail
        "2020-05-12", "14:30", "My post",
    ) == "2020-05-12_14-30.My_post"

def test_id_less_colliding_posts_get_n_suffixes_by_sorted_url():  # Focus 3
    p1 = {"url": "https://x.test/b-page", "date": "2020-05-12",
          "time": "14:30", "title": "My post"}
    p2 = {"url": "https://x.test/a-page", "date": "2020-05-12",
          "time": "14:30", "title": "My post"}
    bases = build_filename_bases([p1, p2])
    assert bases[p2["url"]].endswith(".n1")  # a-page sorts first
    assert bases[p1["url"]].endswith(".n2")

def test_mixed_id_and_id_less_same_base_do_not_collide():  # Focus 3
    with_id = {"url": "https://x.test/42.html", ...same date/time/title...}
    without_id = {"url": "https://x.test/page", ...same...}
    bases = build_filename_bases([with_id, without_id])
    assert bases[without_id["url"]] == legacy_filename_base(...)
    assert bases[with_id["url"]].endswith(".42")

def test_extract_post_id_forms():
    assert extract_post_id("https://x.livejournal.com/42.html") == "42"
    assert extract_post_id("http://x.livejournal.com/42.html?a=1") == "42"  # normalized
    assert extract_post_id("https://x.livejournal.com/2020/01/01/1.html") == "1"
    assert extract_post_id("https://x.livejournal.com/about") is None

def test_long_title_with_id_suffix_stays_within_255_bytes():  # Focus 7
    base = post_filename_base(
        "https://alice.livejournal.com/123456789012.html",
        "2020-05-12", "14:30", "😀" * 100)
    assert len(f"{base}.pdf".encode("utf-8")) <= 255
```

Plus one dedicated test per remaining Review Focus 8 variant (same file):
- sanitize-replacement collisions: `A/B` vs `A?B`, `A:B` vs `A|B` (different IDs → distinct);
- space-vs-underscore: `My post` vs `My_post` (different IDs → distinct);
- 100-char truncation: `"a"*100 + "X"` vs `"a"*100 + "Y"` (different IDs → distinct);
- byte-cap truncation: `"п"*100 + "X"` vs `"п"*100 + "Y"` (different IDs → distinct, ≤255B);
- empty titles: `""`, `"   "`, `"..."` all sanitize to `untitled` (different IDs → distinct);
- case-only titles `Post`/`post`: with IDs → distinct by ID; ID-less → `.n1`/`.n2` (casefold grouping);
- Unicode normalization: `café` NFC vs NFD, ID-less → `.n1`/`.n2`;
- ID-less trio → `.n1`/`.n2`/`.n3` by sorted URL; ID-less posts with different titles/dates → no suffix;
- URL forms of the same post (`http`/`https`, trailing `/`, `?mode=reply`) → identical suffix;
- duplicate URL entries in the post list → same base;
- agreement: for a mixed post list, `post_filename_base(p..., posts)` equals `build_filename_bases(posts)[p.url]` for every post.

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_post_filename.py -q`
Expected: FAIL with `ImportError`/`NameError` (helpers do not exist).

- [ ] **Step 3: Implement the four helpers in `lj_archiver.py`**

Place them right after `normalize_url` (after line 175). `post_filename_base` with a `posts` argument computes peers by filtering `posts` (defaulting to just the post itself) — its result must match `build_filename_bases(posts)[url]`; implement one in terms of a shared grouping core to guarantee that.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_post_filename.py -q`
Expected: PASS. Full suite still green.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_post_filename.py
git commit -m "feat: post filename helpers (LJ ID suffix, n1/n2 fallback for ID-less collisions)"
```

### Task 2: Wire new filenames into archive_post + legacy rename migration

**Files:**
- Modify: `lj_archiver.py` (`archive_post` filename/path block ~lines 1130-1151, read-only block ~1153-1180, Markdown link rewrite ~line 1229)
- Test: `tests/test_archive_post.py` (update hardcoded `BASE` expectations to the helpers; add migration/collision/read-only tests using its existing `FakePage`/`FakeContext` and `_embed_stub` patterns)

**Interfaces:**
- Consumes: `build_filename_bases`, `post_filename_base`, `legacy_filename_base` from Task 1.
- Produces: `_filename_bases_for(checkpoint: dict, post_info: dict) -> dict[str, str]` — returns `checkpoint["_filename_bases"]`, building it once via `build_filename_bases(checkpoint.get("posts") or [post_info])`; if `post_info["url"]` is absent from the built map, add its single-post base via `post_filename_base(..., posts=[post_info])`.
- Produces: `_rename_legacy_file(legacy: Path, new: Path) -> None` — if `new` missing and `legacy` exists: `legacy.rename(new)` (creating `new.parent` first); any `OSError` → `logger.warning(...)`, never raise.
- Produces: `_migrate_legacy_markdown(legacy_base, new_base, legacy_md, new_md, legacy_dir, new_dir) -> None` — rename companion dir if new dir missing and legacy dir exists; move the md file to the new path with `./{legacy_base}/images/` links rewritten to `./{new_base}/images/`; failures logged, never raised.

- [ ] **Step 1: Write the failing tests**

Integration tests in `tests/test_archive_post.py` style (preset checkpoint done-lists, fake page/env):

```python
def test_two_posts_same_name_different_ids_do_not_overwrite(): ...
    # post A (url .../111.html) pdf done; archive post B (same date/time/title,
    # url .../222.html): a second, distinct .pdf appears; A's file untouched.
    # Repeat the distinctness assertion for .md and .warc paths.

def test_id_less_colliding_posts_write_distinct_files(): ...
    # two ID-less URLs, same date/time/title, checkpoint["posts"]=[both]:
    # archiving both yields .n1/.n2 files, no overwrite.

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

Run: `venv/bin/python -m pytest tests/test_archive_post.py -q -k "overwrite or legacy or collision or id_less"`
Expected: FAIL (old single-name behavior; files collide / no rename).

- [ ] **Step 3: Implement**

In `archive_post`, replace the filename block:

```python
year = date_str[:4]
filename_base = _filename_bases_for(checkpoint, post_info).get(
    url, post_filename_base(url, date_str, time_str, stored_title))
legacy_base = legacy_filename_base(date_str, time_str, stored_title)
```

Define new paths from `filename_base` (unchanged code) and legacy paths from `legacy_base` alongside. Then:

- **Normal mode, before the `read_only` branch:** if `legacy_base != filename_base`: `_rename_legacy_file` for pdf/pdfa/warc pairs; `_migrate_legacy_markdown(...)` for the md pair.
- **Read-only mode:** each existence check becomes `new.exists() or legacy.exists()` (md: either complete pair — new md + new images dir, or legacy md + legacy images dir).
- Update the `archive_post` docstring "File Naming" section to the new pattern, documenting the ID suffix and the `n1`/`n2` fallback.
- Update existing tests that hardcode on-disk filenames (`BASE` constant ~line 208ff, the `"2020-01-01_10-00.T.pdf"` literal ~line 334) to build expected names via `post_filename_base(...)` / `build_filename_bases(...)` instead of string literals. Note the test URL `https://u.livejournal.com/2020/01/01/1.html` extracts ID `1`, so expected names end with `.1`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python -m pytest -q`
Expected: PASS — whole suite green (141 existing + new), including the read-only/file-existence tests from previous passes updated to new names.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_archive_post.py
git commit -m "fix: per-post filenames with LJ ID suffix (n1/n2 fallback) + legacy rename migration"
```

### Task 3: Checkpoint owner guard in run()

**Files:**
- Modify: `lj_archiver.py` (pure predicate next to `checkpoint_matches` ~line 583; early check in `run()` right after `load_checkpoint` ~line 1325)
- Test: `tests/test_checkpoint.py` (predicate unit tests), `tests/test_run.py` (integration)

**Interfaces:**
- Produces: `_canonical_username(username: str) -> str` — `strip().lower().replace("_", "-")` (non-str/empty → `""`).
- Produces: `foreign_checkpoint_owner(cp: dict, username: str) -> str | None` — the stored owner username iff meta has a non-empty string `username` whose canonical form differs from the given one; otherwise `None` (match, or no owner recorded: absent/empty/non-dict meta).
- `run()` behaviour: after `checkpoint = load_checkpoint(base_dir)`, if `foreign_checkpoint_owner(...)` is not `None`: `logger.error` the explanation (directory, stored owner, given username, separate `--output` per journal / correct `--username` / fresh empty directory advice) and `return 1` — before `async_playwright`, login, or any file writes. Applies in read-only mode too (same early position).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_checkpoint.py — predicate matrix
def test_foreign_owner_exact_match_is_none(): ...
def test_foreign_owner_different_user_returns_owner(): ...
def test_foreign_owner_case_and_underscore_variants_match(): ...
    # meta "Alice_Smith" vs arg "alice-smith" and vice versa -> None
def test_foreign_owner_missing_or_empty_meta_is_none(): ...
    # {}, {"meta": {}}, {"meta": {"username": ""}}, {"meta": None} -> None

# tests/test_run.py — integration (preset checkpoint file via _setup_with_posts)
def test_run_refuses_foreign_username_without_browser(tmp_path, monkeypatch):
    # meta username "alice", args.username "bob": async_playwright replaced
    # with a raiser; run() == 1 and checkpoint file bytes unchanged.
def test_run_allows_username_format_variant(tmp_path, monkeypatch):
    # meta "alice-smith", args "alice_smith" (collect stubbed): run proceeds -> 0.
def test_run_legacy_checkpoint_without_meta_adopts_username(tmp_path, monkeypatch):
    # checkpoint file with no "meta" key: run proceeds and the saved
    # checkpoint afterwards records meta.username == args.username.
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_checkpoint.py tests/test_run.py -q -k "foreign or refuses or variant or adopts"`
Expected: FAIL (`foreign_checkpoint_owner` undefined; run() currently proceeds).

- [ ] **Step 3: Implement**

Predicate after `checkpoint_matches`. In `run()`, insert the check immediately after `checkpoint = load_checkpoint(base_dir)` (logger is already configured there) and before the tqdm/browser block. Keep every added line ≤88 chars.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python -m pytest -q`
Expected: PASS — whole suite green, including all previous `run()` tests (their fixtures use matching username `alice`).

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_checkpoint.py tests/test_run.py
git commit -m "fix: refuse to run on an archive directory belonging to another username"
```

### Task 4: Docs (README EN/RU + CHANGELOG)

**Files:**
- Modify: `README.md`, `README.ru.md` (Archive Structure naming pattern line and tree example; Troubleshooting/Known Trade-offs notes)
- Modify: `CHANGELOG.md` (`[Unreleased]` → new `### Fixed` subsection at the top of the Unreleased list)

**Interfaces:**
- Consumes: final naming pattern from Task 2. No code changes.

- [ ] **Step 1: Update naming documentation**

Pattern becomes `{date}_{time}.{sanitized_title}.{post_id}.{ext}` (posts whose URL carries no LJ ID keep the plain name, getting a synthetic `.n1`/`.n2` suffix only if another such post would otherwise collide). Tree example filenames gain the `.<id>` segment. State the enforced rule: **one output directory per journal** — the checkpoint records its owner username and the program refuses to run on a directory belonging to a different `--username` (exit 1 with an explanation), in the Archive Structure bullets and by correcting the Interrupted Archiving paragraph / trade-off №2, which currently describe username-change-and-continue behaviour superseded by the owner guard.

- [ ] **Step 2: Document migration + past-collision limitation**

Add to Known Trade-offs / Известные компромиссы (renumber carefully, EN and RU identically):

- Existing archives are renamed automatically on the next run (old names → ID-suffixed names, Markdown links fixed); nothing is re-downloaded if the checkpoint already marks posts done.
- If two posts collided under the old naming, one file was already overwritten in the past and cannot be recovered by renaming; after migration, delete a suspect file (and for Markdown its `images/` folder) and re-run — it will be regenerated because a format counts as done only when its file exists.
- Re-running with a different `--username` on the same output directory now stops with an error (exit 1) instead of switching journals in place: use a separate `--output` per journal. To start a journal over, use an empty directory — deleting only `checkpoint.json` from a populated archive directory is not enough, leftover files (including the EPUB book of the other user) may then collide or be mistaken for current.

- [ ] **Step 3: CHANGELOG entry**

Under `## [Unreleased]`, new top subsection `### Fixed (filename collisions)`: per-post filenames now end with the LJ post ID from the post URL (ID-less URLs keep the plain name, or get `.n1`/`.n2` on collision); legacy-named files are renamed automatically on the next run; past-collision limitation noted. Add a `### Changed` bullet: running with a `--username` different from the one stored in the directory's `checkpoint.json` now exits 1 with an explanation instead of switching the archive to the new user in place (use a separate `--output` per journal).

- [ ] **Step 4: Verify and commit**

Run: `venv/bin/python -m pytest -q && venv/bin/python -m py_compile lj_archiver.py`
Expected: all green.

```bash
git add README.md README.ru.md CHANGELOG.md
git commit -m "docs: document LJ-ID filename suffix, legacy rename migration, one journal per output dir"
git push origin master
```

---

## Self-review notes

- Spec coverage: ID suffix (Tasks 1-2), all sanitize/truncation/case/Unicode collision variants (Task 1 test matrix, Review Focus 8), ID-less fallback with `n`-prefix (Task 1 tests, Task 2 test 2), overwrite consequence (Task 2 test 1), checkpoint-by-URL interplay (migration before existence checks; past-collision test 5), read-only (test 4), checkpoint owner guard (Task 3), docs (Task 4). Per-username directories: explicitly rejected with rationale (decision 5), per user instruction.
- Review Focus items 1-9 map to tests: 1→Task2 test 1 (pdf+md+warc distinct; pdfa shares pdf's base by construction via `convert_pdf_to_pdfa(post_pdf_path.name)`), 2→Task1 matrix, 3→Task1 tests 3-5 + Task2 test 2, 4→Task2 test 3, 5→Task2 test 4, 6→Task2 test 5, 7→Task1 byte test + cache design (decision 3), 8→Task1 full matrix + Task2 tests, 9→Task3 predicate + run() integration tests.
- No interface drift: helpers produced in Task 1 with exact signatures; Task 2 consumes them unchanged; Task 3 predicate is independent; docs consume the final pattern in Task 4.
- Known accepted edge: `n`-numbering is derived from the current post list (sorted URLs); if a new ID-less colliding post appears in a later collection, numbers of existing group members can shift, their files then miss the existence check and are regenerated under the new names (correct content, extra download, orphaned old `n*` files). Rare (requires ID-less URLs), accepted.

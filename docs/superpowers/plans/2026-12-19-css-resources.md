# EPUB CSS-only Resources, Font Packaging and Failed-Resource Retry Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the remaining review12 gap for Forgejo issue #26: capture images/fonts referenced only from captured or stored CSS, package them as content-addressed EPUB members, rewrite safe CSS/style references to those members, and locally retry failed resource rows with the pinned downloader — without changing stored HTML, the archive layout, the v2 schema, the dependency set, or the #27 CSS guarantees.

**Architecture:** Keep the monolith (`lj_archiver.py`) and the existing yearly `YearEpubStore`. Add a fourth content-addressed resource role, `image`, stored in the existing `resources` pool under `images/<sha>.<ext>` (never in `post_images`, whose ordinals are chapter image slots). The Playwright collector records image-response **metadata only**; at the single drain point, CSS references (linked stylesheets, their captured `@import`s, inline `<style>` bodies and `style` attributes from the stored fragment) are discovered with the #27 pure APIs and correlated with those browser responses. Referenced image bodies are read once from the live Playwright response when available, otherwise the row is `retryable_failed` and the new pinned retry pass can recover it. At build time a read-only catalog maps source URLs to members; captured and inline CSS is rewritten with the #27 span-preserving rewriter, then sanitized with the shared analyzer using member context, and each packaged hash is added once. Stored HTML is never mutated: all rewriting happens on the in-memory fragment/CSS.

**Tech Stack:** Python >=3.9, existing `lj_archiver.py` dependencies only (no new import; BeautifulSoup, sqlite3, urllib.parse are already used). Offline pytest (`venv/bin/python -m pytest -q`), `pyflakes`, `py_compile`, `git diff --check`.

**Spec:** Forgejo issue `#26` — “[P2] EPUB: CSS-only resources, font packaging and failed-resource retry”. Base: `2250039` (`#27` CSS tokenizer/parser/policy/discovery complete). This plan file is the spec; the earlier context is `docs/superpowers/plans/2026-12-14-review12-epub-resources.md` and `docs/superpowers/plans/2026-12-17-css-tokenizer.md`.

## Global Constraints

- **Monolith, no new dependency.** All new code lives in `lj_archiver.py`; tests live in `tests/`. `tests/test_review12_cross_format.py::test_no_new_default_dependencies` must stay green. Do not import `dataclasses`, `collections`, `posixpath`, `html5lib`, `tinycss2` or any new third-party module.
- **Schema stays version `"2"`.** `EPUB_SCHEMA_VERSION`/`EPUB_SUPPORTED_SCHEMA_VERSIONS` are unchanged and no DDL migration is added: `resources.role` is unconstrained TEXT and the `images/` media directory already exists. `tests/test_review12_epub_resource_capture.py::test_schema_stays_v2_and_migration_is_idempotent` and `:test_migration_creates_resource_tables_on_a_legacy_db` must pass untouched.
- **Layout unchanged.** `epub/<year>/epub-data/index.sqlite3`, `.../images/<sha>.<ext>` (post images and now CSS-only images), `.../styles/<sha>.css`, `.../fonts/<sha>.<ext>`, `epub/<year>/<User>.<year>.epub`.
- **Stored HTML is byte-identical.** `posts.html` and `content_sha256` are never modified by capture, packaging or retry. `tests/test_review12_epub_resource_capture.py::test_upsert_post_never_modifies_stored_html`, `tests/test_review12_epub_resource_packaging.py::test_build_does_not_modify_stored_html`, and `tests/test_review12_epub_resource_final_validation.py::test_build_does_not_modify_stored_html` stay green.
- **No browser, network or optional tools in the default suite.** Playwright is faked; `_fetch_image` is monkeypatched in retry tests. Tests never read `archive*/`, `.env`, or any credential file.
- **Preserve #27 policy.** Do not relax the banned `image-set()`/`image()`/`cross-fade()`/`src()`/script rules, the escape/var/comment rules, or the fail-closed removal of unsafe declarations. The plan only adds member-aware rewriting *before* the existing policy pass.
- **Preserve review12 #24 behavior when the new features are not used.** Default calls to `_safe_epub_css`, `_safe_epub_style_css`, `_epub_sanitize_style_attribute`, `_epub_css_declaration_is_safe`, `_epub_css_reference_problem`, `_epub_resource_member_name(sha, rel)` and `_drain_page_resources(collector, url)` keep their signatures/behavior. Existing stylesheet/font capture, packaging and generation tests pass unchanged.
- **Fail closed, never crash or hang.** Malformed CSS, unreadable bodies, a missing table, a corrupt row, a bad MIME/signature or a policy-refused URL becomes a recorded row/status or a wrapped `ValueError`, never an unhandled exception that aborts a post or publishes an unsafe book.
- **Added production lines <= 88 characters.** Test code should stay readable; production line length is verified in Task 7.
- **Docs mirrored:** update `README.md`, `README.ru.md` and `CHANGELOG.md` under `[Unreleased]` with the exact new limits and the remaining honest limitations.

## Review Focus

These are the input classes most likely to bite a user; each line names the test that pins it.

1. **CSS URL base and redirect correlation.** A relative `url()` must resolve against the declaring stylesheet URL (not the page URL), a `@import`ed sheet must use its own base, a protocol-relative reference must not become a network fetch without a scheme, and a response that redirected must still match by final URL. [Tests: Task 2 `test_discover_references_uses_each_stylesheet_base_url`; Task 3 `test_css_background_image_matches_a_redirected_response_by_final_url`]
2. **Unavailable/unobserved images and retry eligibility.** A browser response whose body Playwright already dropped must become `retryable_failed` with backoff, an unobserved image must be `skipped` and never fetched implicitly, and a permanent 404/invalid-content row must never be retried. [Tests: Task 3 `test_css_image_body_unreadable_is_retryable_failed_with_backoff`, `test_css_image_ref_without_a_browser_response_is_skipped_not_fetched`; Task 6 `test_retry_skips_skipped_permanent_blocked_and_not_due_rows`, `test_retry_invalid_content_is_recorded_permanent_and_not_retried`]
3. **Packaged member naming and relative rewriting.** A packaged CSS file must not point at a missing member when it moves from `styles/` to `images/`/`fonts/`, shared CSS must package once per emitted content, and chapter style attributes must resolve from the chapter directory. [Tests: Task 4 `test_member_relative_ref_uses_book_directories`, `test_rewrite_css_refs_maps_images_and_fonts`; Task 5 `test_build_rewrites_css_background_image_to_packaged_member`, `test_build_rewrites_inline_style_attribute_image`]
4. **Generation only on packaged output changes.** A still-failed image/resource retry or a skipped row must not bump `source_generation`; a recovered image row, a changed packaged member or a changed stylesheet URL mapping must. [Tests: Task 1 `test_visible_signature_tracks_image_role_and_urls`; Task 5 `test_css_image_generation_bumps_only_for_packaged_changes`; Task 6 `test_retry_generation_advances_only_on_recovery`]
5. **Retry download safety and atomicity.** The retry pass must use the existing pinned downloader (SSRF/redirect/size checks), re-run signature/MIME checks, write bytes before flipping the row, and stop at a bounded per-run budget. [Tests: Task 6 `test_retry_uses_pinned_downloader_and_refuses_non_http_urls`, `test_retry_is_bounded_per_run_and_idempotent`]

---

## Stable Data Model and Semantics (decided here)

### Resource roles and media layout

```python
_RESOURCE_ROLE_STYLESHEET = "stylesheet"   # existing
_RESOURCE_ROLE_FONT = "font"               # existing
_RESOURCE_ROLE_IMAGE = "image"             # new: CSS-only images
_RESOURCE_ROLES = frozenset({
    _RESOURCE_ROLE_STYLESHEET, _RESOURCE_ROLE_FONT, _RESOURCE_ROLE_IMAGE,
})
```

- `resources.sha256` remains the primary key. `resources.relative_path` for the new role is `images/<sha256><ext>`, where `ext` comes from the bytes' signature (`_sniff_image_ext`) and falls back to the URL's safe extension (`_image_ext`) only when the signature is absent. The bytes live in `epub-data/images/`.
- If the same SHA-256 already exists in the legacy `images` table (a post `<img>`), `store_resource_bytes(..., "image")` reuses that row's `relative_path`/`mime_type`; the resource pool then references the same file instead of duplicating it.
- `post_resources.role` carries `image`; `post_resources.ordinal` is still per-post capture order. This is deliberately **not** `post_images`: a CSS background is not a chapter image slot and must never perturb chapter image ordinals, alt text or the MD image ledger.
- No CSS-row schema change: a captured `stylesheet` row already has `source_url`/`final_url`, which is the base URL used to resolve its CSS references.

### Capture semantics (`_PageResourceCollector` / `_drain_page_resources`)

- `collector.responses` stays exactly what it is today: `stylesheet`, `font`, and the page `document` metadata. `collector.image_responses` is a new metadata-only list for `resource_type == "image"`; the event handler never awaits and never reads a body.
- The single drain point is still after the final `page.content()`, but it now receives the HTML fragment whose inline CSS will actually be packaged: `_entry_html_with_comments(str(entry_div), comments_html)`. This is what makes inline `<style>`/`style` references correspond to bytes the builder can rewrite.
- CSS sources are:
  1. every successfully drained captured stylesheet body, with base URL `final_url or source_url`;
  2. every `<style>` body and `style` attribute in the supplied HTML fragment, with base URL = the post/page URL (`<style>` bodies parse as stylesheets, style attributes as declaration lists);
  3. captured stylesheet bodies reached by a discovered `@import` among those sources (never a remote fetch), bounded by depth and cycle rules.
- A discovered CSS reference is resolved with `urljoin(base_url, value)`. `data:`, `#fragment`, empty and unparseable refs are ignored. A reference that is not an absolute http(s) URL after resolution is recorded as `skipped` (when it is a real CSS ref) and never fetched.
- Correlation is by normalized URL (`_resource_url_key`): source URL and final URL of the browser response are both indexed. Browser image responses that no CSS references are metadata only and create no row (existing `test_capture_ignores_non_styling_responses` behavior).
- The image bytes are read once from the matched live response at drain time (`response.body()` with the existing 30 s timeout and `MAX_IMAGE_BYTES`/`Content-Length` checks). If the body is gone, the row becomes `retryable_failed` with `kind`/`next_retry_at` computed by the existing `_image_kind_and_retry` backoff. An unobserved CSS image becomes `skipped` with `error = "image response not observed in capture (not fetched)"`; it is never fetched implicitly.
- Any image ref whose URL policy, redirect count, status, MIME/signature, per-image cap, per-post count cap (`MAX_CSS_IMAGES_PER_POST = 32`) or per-post byte cap (`MAX_CSS_IMAGE_BYTES_PER_POST = 8 * 1024 * 1024`) fails is recorded as `skipped` with the reason. Bytes are deduplicated by SHA-256 in the pool; rows are deduplicated by resolved URL (the same URL from ten declarations is one row), and two URLs serving identical bytes are two rows pointing at one pool file.
- Nothing here changes `_RESOURCE_CAPTURE_TYPES` for `collector.responses`; images are a separate metadata bucket so existing stylesheet/font tests and ordering stay stable.

### Build semantics (packaging)

- A read-only catalog (`_epub_resource_catalog`) is built once per snapshot from the posts actually included in the book. It:
  - verifies/downloads nothing (local bytes only), reading each `(role, sha, relative_path)` once;
  - maps normalized `source_url`/`final_url` of every valid `font`/`image` resource row, plus every post image's `source_url`, to its EPUB-relative member (`fonts/<...>`, `images/<...>`);
  - collects the member-path set used by the #27 classifier (`EPUB/` + member) and the chapter members.
- Captured stylesheet rows are rewritten for each distinct `(raw_sha, base_url)` pair:
  1. `_epub_rewrite_css_refs` maps only references whose resolved URL exists in `url_members`; image targets become `../images/...` and font targets `../fonts/...` relative to `styles/`;
  2. `_safe_epub_css(..., member_paths=..., source_member="EPUB/styles/0.css")` runs the unchanged shared policy; rewritten local refs classify `embedded` and survive, external/unresolved declarations are removed exactly as today;
  3. `@import` is still dropped by the sanitizer (no network, no import graph in the book); an imported captured stylesheet is packaged and linked in its own right because it has its own resource row;
  4. the packaged member is `styles/<sha256(packaged_text)>.css`, so two base URLs that rewrite to different bytes never collide, and safe CSS with no refs keeps its existing raw-SHA name (`packaged_text == raw_text`);
  5. a stylesheet that sanitizes to empty is counted unavailable and linked nowhere.
- Inline `<style>` CSS is rewritten the same way with the post URL as base, then packaged with the existing 16-char `_epub_css_member_name` contract and linked after captured stylesheets (preserving the current cascade order). Inline `style` attributes are rewritten against the chapter member (`<pid>.xhtml` → `images/...`) and sanitized only if a rewrite or an unsafe declaration requires it; safe attributes without map hits remain byte-identical.
- `image` resource rows are added once as `epub.EpubImage(file_name="images/<name>")`; they are counted in `resources_embedded` (not `images_embedded`, which stays post `<img>` media).
- `_visible_signature` includes only `downloaded` resource rows with a valid content-addressed member, now with the row's role, source URL and final URL. A failed/skipped row is invisible; a recovered/changed row or a URL-mapping change bumps. Raw-SHA changes that sanitize to the same packaged CSS may over-bump; this is an accepted conservative residual (the alternative would move build rewriting into the store signature).

### Retry semantics (`retry_pending_epub_resources`)

- New store query `pending_resource_retries` returns rows of any `_RESOURCE_ROLE` with `status != 'downloaded'`, excluding `status == 'skipped'` always, and excluding `kind in ('permanent', 'blocked')` (or legacy `unavailable`) unless `include_permanent=True`.
- Due time uses the existing `next_retry_at` semantics (`_parse_iso_datetime`; `None`/unparseable means due).
- The retry pass is run only in non-read-only mode, before generation decisions, like `retry_pending_epub_images`. For each due row (deterministic order `post_id, ordinal`, at most `MAX_RESOURCE_RETRIES_PER_RUN = 200` rows per run):
  1. refuse a non-http(s) `source_url` and `_resource_url_policy` failures without fetching; record `unavailable`/`kind='permanent'`;
  2. fetch with the existing `_fetch_image` (pinned IP/TLS, per-hop redirect validation, SSRF checks, 32 MiB hard read cap, retry/backoff policy);
  3. enforce the per-role cap (`MAX_CSS_BYTES`, `MAX_FONT_BYTES`, `MAX_IMAGE_BYTES`) and `_validate_resource_content` (its new `image` branch uses `_validate_image_content`);
  4. an invalid/oversize body is deterministic: `status='unavailable'`, `kind='permanent'`, `next_retry_at=None` — never retried again;
  5. transient/network/5xx results use the existing `classify_failure`/`_image_kind_and_retry` backoff and become `retryable_failed`;
  6. a successful body is stored with `store_resource_bytes` first (atomic `_atomic_write_bytes`, SHA-256 dedup), then `record_resource_result(..., status='downloaded')` in the store's transaction;
  7. `record_resource_result` bumps `source_generation` only when status or resource SHA actually changes, so a still-failed retry is generation-neutral.
- Runs are idempotent: a recovered row is no longer selected, duplicate concurrent writes converge on one content-addressed file, and a crash after the file write before the row update leaves an orphan file only (never a `downloaded` row without bytes).

---

### Task 1: Image resource role, storage, validation, member naming and visible signature

**Files:**
- Modify: `lj_archiver.py` (role constants around line 1407; `_swap_pending_resources` around 3098; `_prepare_pending_resource_rows` around 2739; `store_resource_bytes`/`_resource_dir` around 3365-3449; `record_resource_result` around 4012; `_visible_signature` around 2491; `_validate_resource_content` around 6456; `_epub_resource_member_name`/`_epub_resource_media_path`/`_read_epub_resource_bytes` around 6225-6300; `upsert_post` around 3504)
- Test: Create `tests/test_review26_resource_role.py` (offline, only `hashlib`, `pytest`, `lj_archiver`, `tmp_path`).

**Interfaces:**
```python
_RESOURCE_ROLE_IMAGE = "image"
_RESOURCE_ROLES = frozenset({
    _RESOURCE_ROLE_STYLESHEET, _RESOURCE_ROLE_FONT, _RESOURCE_ROLE_IMAGE,
})

def _normalize_resource_role(role, default=_RESOURCE_ROLE_STYLESHEET) -> str:
    """Role when it is in _RESOURCE_ROLES, else default."""

def _image_ext_for_mime(mime) -> str:
    """.jpg/.png/.gif/.webp/.bmp for a known image MIME, else '.bin'."""

def _resource_byte_cap(role) -> int:
    """MAX_FONT_BYTES for font, MAX_IMAGE_BYTES for image, else MAX_CSS_BYTES."""

def _epub_resource_member_name(resource_sha256, relative_path,
                               role=None):
    """As today for role=None (styles/ + fonts/ only). role='image' also
    accepts images/<sha>.<jpg|png|gif|webp|bmp>. Anything else is None."""

class YearEpubStore:
    def store_resource_bytes(self, data, role, local_name="",
                             source_url="") -> dict:
        # role image: reuse an existing images-table row for this SHA when
        # present, else images/<sha><sniffed ext>; target is media_dir.
```

- [ ] **Step 1: Write failing tests**

Create `tests/test_review26_resource_role.py` with these tests (helpers at top: `PNG = b"\x89PNG\r\n\x1a\n" + b"bg-fixture"`, `JPG = b"\xff\xd8\xff\xe0" + b"bg-fixture"`, `_entry(...)`, `_seed`):

```python
def test_image_role_is_stored_in_the_content_addressed_pool(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"bg-fixture"
    sha = hashlib.sha256(png).hexdigest()
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        info = store.store_resource_bytes(
            png, "image", "", "https://alice.example/bg.png")
        assert info == {
            "sha256": sha,
            "relative_path": f"images/{sha}.png",
            "mime_type": "image/png",
            "size_bytes": len(png),
        }
        assert (lj_archiver.epub_media_dir(tmp_path, 2024)
                / f"{sha}.png").read_bytes() == png
        pid = store.upsert_post(
            {"url": "https://alice.example/1.html", "title": "T",
             "date": "2024-01-01 10:00", "html": "<p>x</p>"}, [],
            [{"ordinal": 1, "role": "image",
              "source_url": "https://alice.example/bg.png",
              "final_url": "https://alice.example/bg.png",
              "status": "downloaded", "sha256": sha,
              "relative_path": info["relative_path"],
              "mime_type": "image/png", "size_bytes": len(png),
              "attempts": 0, "consumers": "epub"}])
        post = store.get_post(pid)
        assert post["resources"][0]["role"] == "image"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.verify_post(pid)[0] is True

def test_image_role_reuses_an_existing_image_pool_file(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"shared"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        image = store.store_image_bytes(png, "x.png", "https://e/x.png")
        resource = store.store_resource_bytes(
            png, "image", "", "https://e/x.png")
        assert resource["relative_path"] == image["relative_path"]
        assert resource["mime_type"] == image["mime_type"]
        assert len(list((lj_archiver.epub_media_dir(tmp_path, 2024))
                        .glob("*.png"))) == 1

def test_validate_resource_content_accepts_only_image_signatures():
    png = b"\x89PNG\r\n\x1a\n" + b"x"
    assert lj_archiver._validate_resource_content(
        png, "image", "image/png") == (True, "image/png", "")
    assert lj_archiver._validate_resource_content(
        png, "image", "text/css")[0] is False
    assert lj_archiver._validate_resource_content(
        b"<html>login wall</html>", "image", "image/png")[0] is False
    assert lj_archiver._validate_resource_content(
        b"wOF2-not-an-image", "image")[0] is False

def test_resource_member_name_accepts_images_only_with_the_image_role():
    sha = "a" * 64
    assert lj_archiver._epub_resource_member_name(
        sha, f"images/{sha}.png") is None
    assert lj_archiver._epub_resource_member_name(
        sha, f"images/{sha}.png", "image") == f"images/{sha}.png"
    for bad in (f"images/{'b' * 64}.png", f"images/{sha}.bin",
                f"styles/{sha}.css", "../../etc/passwd", None, ""):
        assert lj_archiver._epub_resource_member_name(
            sha, bad, "image") is None, bad

def test_resource_media_path_reads_image_role_from_the_media_dir(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert lj_archiver._epub_resource_media_path(
            store, "image", "images/x.png") == (
                lj_archiver.epub_media_dir(tmp_path, 2024) / "x.png")

def test_visible_signature_tracks_image_role_and_urls(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"sig"
    sha = hashlib.sha256(png).hexdigest()
    row = {"ordinal": 1, "role": "image",
           "source_url": "https://e/bg.png",
           "final_url": "https://e/bg.png", "status": "downloaded",
           "sha256": sha, "relative_path": f"images/{sha}.png",
           "mime_type": "image/png", "size_bytes": len(png)}
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [], [])
        gen = store.source_generation()
        # A failed row packages nothing: no bump.
        store.upsert_post(_entry(), [],
                          [dict(row, status="retryable_failed", sha256=None,
                                relative_path=None, data=None)])
        assert store.source_generation() == gen
        # A downloaded, packageable image row is visible: bump.
        store.upsert_post(_entry(), [], [dict(row, data=png)])
        assert store.source_generation() == gen + 1
        # Identical re-upsert: no bump.
        gen = store.source_generation()
        store.upsert_post(_entry(), [], [dict(row, data=png)])
        assert store.source_generation() == gen
        # Same bytes, different mapping URL: it can change build output.
        store.upsert_post(_entry(), [],
                          [dict(row, final_url="https://e/other.png",
                                data=png)])
        assert store.source_generation() == gen + 1

def test_pending_promotion_swaps_image_role_rows(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"pending"
    sha = hashlib.sha256(png).hexdigest()
    record = {"ordinal": 1, "role": "image",
              "source_url": "https://e/bg.png",
              "final_url": "https://e/bg.png", "status": "downloaded",
              "data": png, "attempts": 0, "consumers": "epub"}
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [], [])
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "fp-2", "2024-02-02T00:00:00+00:00",
            resources=[record]) is True
        assert store.promote_pending_revision(pid) is True
        rows = store.get_post(pid)["resources"]
        assert rows[0]["role"] == "image"
        assert rows[0]["relative_path"] == f"images/{sha}.png"
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review26_resource_role.py -q`
Expected: FAIL with `AttributeError`/`KeyError`/assertion differences (`_RESOURCE_ROLE_IMAGE` missing, image path not stored).

- [ ] **Step 3: Implement role plumbing**

- Add `_RESOURCE_ROLE_IMAGE`, extend `_RESOURCE_ROLES`, add `_normalize_resource_role` and `_image_ext_for_mime` / `_resource_byte_cap`.
- Replace every hard-coded fallback `role if role in _RESOURCE_ROLES else _RESOURCE_ROLE_STYLESHEET` with `_normalize_resource_role(role)` in `upsert_post`, `_prepare_pending_resource_rows`, `_swap_pending_resources`, `record_resource_result`.
- In `store_resource_bytes`, handle image before font:
  - look for an existing `resources` row first (unchanged);
  - else look for an existing `images` row with the same SHA and an `images/` relative path; reuse it;
  - else `ext = _sniff_image_ext(data) or _image_ext(basis, mime)`, `relative_path = f"images/{sha}{ext}"`;
  - target = `self.media_dir / Path(relative_path).name`; keep the existing intact/re-write logic.
- In `_swap_pending_resources`, image rows become `images/<sha><_image_ext_for_mime(mime)>`; keep styles/fonts branches.
- In `_validate_resource_content`, branch on image before font: return `_validate_image_content(data, declared_mime)`.
- Extend `_epub_resource_member_name` with the optional `role=None` parameter and image extension whitelist; keep the existing 2-arg behavior byte-identical.
- `_epub_resource_media_path`: role `image` or prefix `images` uses `store.media_dir`; role `font`/prefix `fonts` uses fonts; otherwise styles.
- `_read_epub_resource_bytes`: use `_resource_byte_cap(role)`.
- `_visible_signature`: query `pr.source_url, pr.final_url` too; include image role rows only when `status == "downloaded"` and `_epub_resource_member_name(sha, rel, role)` is not None; signature tuple entries include `role`, `sha`, `rel`, `mime`, `_resource_url_key(source_url)`, `_resource_url_key(final_url)`.
- Update the resource-table comments: the pool now carries stylesheets, fonts and CSS-only images; `post_images` remains chapter-only.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review26_resource_role.py tests/test_review12_epub_resource_capture.py tests/test_review12_epub_resource_packaging.py tests/test_review12_visible_bumps.py -q`
Expected: PASS. The new role must not change any existing counter/row semantics.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review26_resource_role.py
git commit -m "feat: add image resource role for CSS-only EPUB media (#26)"
```

---

### Task 2: Pure CSS reference discovery for declarations, URL keys, captured `@import` expansion and HTML CSS sources

**Files:**
- Modify: `lj_archiver.py` (CSS section after `_epub_unwrap_style_cdata` around line 5932 and around `_css_discover_references` line 5334; no behavior change to existing callers)
- Test: Create `tests/test_review26_css_discovery.py` (offline; only `lj_archiver` and pytest).

**Interfaces:**
```python
_CSS_IMPORT_MAX_DEPTH = 8
_CSS_IMPORT_MAX_SOURCES = 64

def _css_discover_references(css_text, base_url=None, *,
                             declarations_only=False) -> list[_CssReference]:
    """Existing pure discovery; declarations_only=True parses a style
    attribute declaration list (via _css_parse(..., declarations_only=True)).
    All existing behavior for the default call is unchanged."""

def _resource_url_key(value) -> str:
    """Stable http(s) correlation key: strip fragment, lowercase
    scheme/host, drop default ports, protocol-relative -> https.
    Returns '' for empty/relative/data/non-http(s)/unparseable values."""

def _css_expand_import_sources(seeds, css_by_url, *,
                               max_depth=_CSS_IMPORT_MAX_DEPTH,
                               max_sources=_CSS_IMPORT_MAX_SOURCES):
    """Return seed dicts in traversal order, each with an added "depth".

    seeds: iterable of dicts {"key", "css_text", "base_url",
    "declarations_only"}. css_by_url maps _resource_url_key(url) to a
    seed dict. Depth-first in seed order; each seed key once; a
    discovered @import whose resolved URL key is in css_by_url is
    followed unless already visited, depth > max_depth, or the total
    source cap is reached. Returned dicts preserve key/css_text/
    base_url/declarations_only and carry the integer depth. Never
    fetches; non-captured imports are ignored."""

def _epub_html_css_sources(html_text, page_url="") -> list[dict]:
    """Seed dicts for every non-empty <style> body and style attribute
    in document order. Keys are 'inline:<index>'; base_url=page_url;
    declarations_only is False for <style>, True for style attributes;
    style text has one outer CDATA wrapper unwrapped. Never mutates input."""
```

- [ ] **Step 1: Write failing tests**

Create `tests/test_review26_css_discovery.py`:

```python
def test_discover_references_declarations_only_reads_style_attributes():
    css = ('background-image:url(../img/bg.png); color:red; '
           'border-image:url(https://cdn.test/b.png) 30')
    refs = lj_archiver._css_discover_references(
        css, "https://example.test/2024/01/01/1.html",
        declarations_only=True)
    assert [r.kind for r in refs] == ["url", "url"]
    assert refs[0].value == "../img/bg.png"
    assert refs[0].resolved_url == "https://example.test/2024/01/img/bg.png"
    assert refs[1].value == "https://cdn.test/b.png"

def test_resource_url_key_normalizes_fragments_ports_and_protocol_relative():
    key = lj_archiver._resource_url_key
    assert key("HTTPS://Example.TEST:443/a.png#x") == \
        key("https://example.test/a.png")
    assert key("//cdn.example.test/a.png") == \
        key("https://cdn.example.test/a.png")
    assert key("http://Example.TEST:80/a.png?q=1") == \
        key("http://example.test/a.png?q=1")
    assert key("http://example.test:8080/a.png") != \
        key("http://example.test/a.png")
    for bad in ("", "images/a.png", "data:image/png;base64,QQ==",
                "#frag", "file:///tmp/a.png", "mailto:x@y"):
        assert key(bad) == ""

def test_css_expand_import_sources_follows_captured_imports_in_order():
    a = ".a{background:url(a.png)} @import url('b.css');"
    b = ".b{background:url(b.png)}"
    url_a, url_b = "https://e/css/a.css", "https://e/css/b.css"
    seeds = [{"key": "css:a", "css_text": a, "base_url": url_a,
              "declarations_only": False}]
    css_by_url = {
        lj_archiver._resource_url_key(url_b):
            {"key": "css:b", "css_text": b, "base_url": url_b,
             "declarations_only": False},
    }
    out = lj_archiver._css_expand_import_sources(seeds, css_by_url)
    assert [(row["base_url"], row["depth"]) for row in out] == [
        (url_a, 0), (url_b, 1)]

def test_css_expand_import_sources_stops_cycles_and_depth_limits():
    a = "@import url(b.css);"
    b = "@import url(a.css);"
    seeds = [{"key": "a", "css_text": a,
              "base_url": "https://e/a.css", "declarations_only": False}]
    by_url = {
        lj_archiver._resource_url_key("https://e/a.css"): seeds[0],
        lj_archiver._resource_url_key("https://e/b.css"):
            {"key": "b", "css_text": b,
             "base_url": "https://e/b.css", "declarations_only": False},
    }
    out = lj_archiver._css_expand_import_sources(seeds, by_url)
    assert [row["key"] for row in out] == ["a", "b"]  # cycle stopped
    # A chain deeper than the cap is truncated, never unbounded.
    deep = {}
    for i in range(12):
        url = f"https://e/{i}.css"
        deep[lj_archiver._resource_url_key(url)] = {
            "key": str(i), "base_url": url,
            "css_text": (f"@import url('{i + 1}.css');"
                         if i < 11 else ".x{color:red}"),
            "declarations_only": False}
    out = lj_archiver._css_expand_import_sources(
        [deep[lj_archiver._resource_url_key("https://e/0.css")]], deep)
    assert max(row["depth"] for row in out) == 8

def test_epub_html_css_sources_covers_style_elements_and_attributes():
    html = ('<style>.a{background:url(a.png)}</style>'
            '<p style="background:url(b.png)">x</p>'
            '<style><![CDATA[.c{color:red}]]></style>'
            '<p style="">empty</p>')
    sources = lj_archiver._epub_html_css_sources(
        html, "https://e/post")
    assert [s["declarations_only"] for s in sources] == [
        False, True, False]
    assert sources[0]["css_text"] == ".a{background:url(a.png)}"
    assert sources[1]["css_text"] == "background:url(b.png)"
    assert sources[2]["css_text"] == ".c{color:red}"
    assert all(s["base_url"] == "https://e/post" for s in sources)
    assert all(s["key"].startswith("inline:") for s in sources)

def test_html_css_sources_do_not_change_or_interpret_markup():
    html = '<style>.a{color:red}</style><script>x</script>'
    assert lj_archiver._epub_html_css_sources(html, "https://e/p") == [
        {"key": "inline:0", "css_text": ".a{color:red}",
         "base_url": "https://e/p", "declarations_only": False}]
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review26_css_discovery.py -q`
Expected: FAIL (`TypeError: _css_discover_references() got an unexpected keyword argument`, missing helpers).

- [ ] **Step 3: Implement the pure helpers**

- Add the keyword-only `declarations_only` pass-through: `_css_discover_references` calls `_css_parse(css_text, declarations_only=declarations_only)` and the existing `_css_document_references`.
- Implement `_resource_url_key` with `urlsplit`/`urlunsplit`, no new imports; strip the fragment, normalize scheme/host case, omit the default port, preserve non-default port/path/query. A `//host/path` value is treated as `https:` for correlation only; it never authorizes a fetch (`_resource_url_policy` still refuses protocol-relative inputs).
- Implement `_css_expand_import_sources` iteratively (explicit stack/list; no recursion needed). For each source, call `_css_discover_references(row["css_text"], row["base_url"], declarations_only=row["declarations_only"])`; follow only `kind == "import"` refs whose `resolved_url` key is in `css_by_url`. Skip a target already visited, deeper than `max_depth`, or beyond `max_sources`. Preserve seed order, then import source order; return the exact dict fields in the interface.
- Implement `_epub_html_css_sources` with `BeautifulSoup(str(html_text or ""), "html.parser")`; walk elements in document order, collect style bodies first/attrs at their position; use `_epub_unwrap_style_cdata` for style bodies; skip blank text. Return fresh dicts; never mutate the input.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review26_css_discovery.py tests/test_review12_css_tokenizer.py tests/test_review12_css_corpus.py -q`
Expected: PASS (the default discovery/rewrite behavior is unchanged).

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review26_css_discovery.py
git commit -m "feat: add CSS declaration discovery and captured import expansion (#26)"
```

---

### Task 3: Collector image metadata and CSS-only image capture at the drain point

**Files:**
- Modify: `lj_archiver.py` (`MAX_*` constants around 6303; `_PageResourceCollector` around 6491; `_drain_page_resources` around 6580; `archive_post` drain call around 11422 and comments extraction around 11482)
- Test: Create `tests/test_review26_css_capture.py` (offline fake Playwright classes; no network).

**Interfaces:**
```python
_RESOURCE_IMAGE_TYPES = frozenset({"image"})
MAX_CSS_IMAGES_PER_POST = 32
MAX_CSS_IMAGE_BYTES_PER_POST = 8 * 1024 * 1024

class _PageResourceCollector:
    responses: list[dict]        # unchanged: stylesheet/font/document
    image_responses: list[dict]  # new: metadata only, never body-read here
    document: dict | None

async def _drain_page_resources(collector, page_url="", html_text=""):
    """Existing stylesheet/font records first (unchanged order/semantics),
    then role='image' records discovered from captured CSS, their
    captured @imports and the inline <style>/style attributes in
    html_text. Returns records shaped like the existing resource records.
    Existing 2-arg calls behave exactly as today when no CSS references
    an image."""
```

- [ ] **Step 1: Write failing tests**

Create `tests/test_review26_css_capture.py` with `_FakeResponse`/`_FakePage`/`_page`/`_drain` helpers copied from `tests/test_review12_epub_resource_capture.py`, plus `_img(url, body=PNG, **kwargs)`, `_drain(*responses, html_text="")` and a `_redirect_chain(n)` helper that builds `n` nested `redirected_from` stand-ins:

```python
PNG = b"\x89PNG\r\n\x1a\n" + b"capture-fixture"
URL = "https://alice.livejournal.com/2024/01/01/1.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
IMG_URL = "https://alice.livejournal.com/img/bg.png"

def test_collector_records_image_metadata_without_reading_the_body():
    img = _img(IMG_URL)
    page, collector = _page(img)
    assert collector.responses == []
    assert [m["source_url"] for m in collector.image_responses] == [IMG_URL]
    assert img.body_reads == 0
    assert asyncio.run(lj_archiver._drain_page_resources(collector)) == []

def test_css_background_image_is_captured_from_the_matching_response():
    css = _css(body=b".x{background:url(../img/bg.png)}")
    img = _img(IMG_URL)
    records, _collector, _page = _drain(css, img)
    assert [r["role"] for r in records] == ["stylesheet", "image"]
    image = records[1]
    assert image["status"] == "downloaded"
    assert image["source_url"] == IMG_URL
    assert image["final_url"] == IMG_URL
    assert image["data"] == PNG
    assert image["mime_type"] == "image/png"
    assert image["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert img.body_reads == 1

def test_css_background_image_matches_a_redirected_response_by_final_url():
    css = _css(body=b".x{background:url(../img/bg.png)}")
    img = _img("https://cdn.example/bg.png",
               request_url="https://alice.livejournal.com/img/bg.png")
    records, _collector, _page = _drain(css, img)
    assert records[1]["status"] == "downloaded"
    assert records[1]["source_url"] == IMG_URL
    assert records[1]["final_url"] == "https://cdn.example/bg.png"

def test_style_attribute_and_style_element_images_are_captured():
    html = ('<style>.a{background:url(img/one.png)}</style>'
            '<div style="background:url(img/two.png)">x</div>')
    one = _img("https://alice.livejournal.com/2024/01/01/img/one.png")
    two = _img("https://alice.livejournal.com/2024/01/01/img/two.png")
    records, _collector, _page = _drain(one, two, html_text=html)
    assert [r["role"] for r in records] == ["image", "image"]
    assert [r["source_url"] for r in records] == [
        one.url, two.url]
    assert all(r["status"] == "downloaded" for r in records)

def test_captured_imported_stylesheet_images_are_processed_once():
    a = _css(url="https://alice.livejournal.com/css/a.css",
             body=b"@import url('b.css'); .a{background:url(bg.png)}")
    b = _css(url="https://alice.livejournal.com/css/b.css",
             body=b"@import url('a.css'); .b{background:url(bg.png)}")
    img = _img("https://alice.livejournal.com/css/bg.png")
    records, _collector, _page = _drain(a, b, img)
    images = [r for r in records if r["role"] == "image"]
    assert len(images) == 1
    assert images[0]["status"] == "downloaded"
    assert img.body_reads == 1

def test_css_image_ref_without_a_browser_response_is_skipped_not_fetched():
    css = _css(body=b".x{background:url(../img/missing.png)}")
    records, _collector, _page = _drain(css)
    image = records[1]
    assert image["status"] == "skipped"
    assert "not observed" in image["error"]
    assert image["data"] is None

@pytest.mark.parametrize("case", ["status", "mime", "scheme", "length",
                                  "redirects"])
def test_css_image_capture_refuses_policy_status_mime_size_and_redirects(case):
    css = _css(body=b".x{background:url(../img/bg.png)}")
    if case == "status":
        img = _img(IMG_URL, status=404)
    elif case == "mime":
        img = _img(IMG_URL, mime="text/css")
    elif case == "scheme":
        css = _css(
            body=b".x{background:url(ftp://alice.example/bg.png)}")
        img = _img("ftp://alice.example/bg.png")
    elif case == "length":
        img = _img(IMG_URL, content_length=lj_archiver.MAX_IMAGE_BYTES + 1)
    else:
        img = _img(IMG_URL)
        img.redirected_from = _redirect_chain(
            lj_archiver.MAX_IMAGE_REDIRECTS + 1)
    records, _collector, _page = _drain(css, img)
    image = records[1]
    assert image["status"] == "skipped"
    assert image["error"]
    assert image["data"] is None

def test_css_image_body_unreadable_is_retryable_failed_with_backoff():
    css = _css(body=b".x{background:url(../img/bg.png)}")
    img = _img(IMG_URL, raises=RuntimeError("body dropped"))
    records, _collector, _page = _drain(css, img)
    image = records[1]
    assert image["status"] == "retryable_failed"
    assert image["kind"] in ("transient", "suspect")
    assert image["next_retry_at"]
    assert "body dropped" in image["error"]
    assert image["attempts"] == 0

def test_css_image_rows_dedup_by_url_but_share_a_hash_across_urls():
    css = _css(body=(b".a{background:url(../img/bg.png)}"
                     b".b{background:url(../img/bg.png)}"))
    img = _img(IMG_URL)
    records, _collector, _page = _drain(css, img)
    assert len([r for r in records if r["role"] == "image"]) == 1
    css2 = _css(body=b".c{background:url(../img/other.png)}")
    img2 = _img("https://alice.livejournal.com/img/other.png")
    records, _collector, _page = _drain(css, img, css2, img2)
    images = [r for r in records if r["role"] == "image"]
    assert len(images) == 2
    assert images[0]["sha256"] == images[1]["sha256"]

def test_css_image_capture_enforces_per_post_count_and_byte_caps(monkeypatch):
    monkeypatch.setattr(lj_archiver, "MAX_CSS_IMAGES_PER_POST", 1)
    css = _css(body=(b".a{background:url(../img/a.png)}"
                     b".b{background:url(../img/b.png)}"))
    a = _img("https://alice.livejournal.com/img/a.png")
    b = _img("https://alice.livejournal.com/img/b.png")
    records, _collector, _page = _drain(css, a, b)
    images = [r for r in records if r["role"] == "image"]
    assert [r["status"] for r in images] == ["downloaded", "skipped"]
    assert "cap" in images[1]["error"]
```

Add an archive-integration test in this file using the existing `_capture_page` pattern:
`test_archive_post_persists_css_only_image_rows` — fake page HTML is `<div class="entry-text"><style>.x{background:url(https://c/bg.png)}</style></div>`, emits one CSS response referencing the image and one image response, `embed_images_and_save` stub returns no images; after `archive_post(... epub=True ...)` assert `post_resources` has roles `["stylesheet", "image"]`, image file exists under `epub-data/images/`, stored HTML is unchanged.

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review26_css_capture.py -q`
Expected: FAIL (`image_responses` missing; no image records; HTML arg unsupported).

- [ ] **Step 3: Implement metadata capture and drain**

- `_PageResourceCollector.on_response`: route `resource_type == "image"` metadata into `image_responses` (dedupe by `id(response)` with the existing `_seen` set); keep stylesheet/font/document routing exactly as now. `_metadata` may compute `role="image"` for those entries.
- `_drain_page_resources`: keep the existing stylesheet/font loop and record shape. Add optional `html_text=""`.
- Build the CSS source list:
  - seeds from every downloaded stylesheet record: `{"key": f"css:{sha}:{_resource_url_key(final_url or source_url)}", "css_text": data.decode("utf-8", "replace"), "base_url": final_url or source_url, "declarations_only": False}`; index by `_resource_url_key(base_url)` for import expansion;
  - `_epub_html_css_sources(html_text, page_url)` seeds.
  - `_css_expand_import_sources(...)`; for each returned source call `_css_discover_references(..., declarations_only=row["declarations_only"])`.
- For each discovered ref in source order:
  - ignore `import` refs (the expanded sources already cover captured CSS);
  - use `ref.resolved_url`; ignore `None`;
  - skip if the URL matches a captured font or stylesheet row (they already have rows);
  - dedupe by `_resource_url_key(resolved)`;
  - find the image metadata by key in a dict built from `collector.image_responses` source and final URLs;
  - no metadata ⇒ append `skipped` record with the "not observed" error and continue;
  - enforce `_resource_url_policy(final_url)`, redirect cap (`<= MAX_IMAGE_REDIRECTS`), `status == 200`, `content_length <= MAX_IMAGE_BYTES`, per-post count/byte caps;
  - read body with `asyncio.wait_for(response.body(), _RESOURCE_BODY_TIMEOUT_SECONDS)`; on exception append `retryable_failed` with `_image_kind_and_retry("retryable_failed", str(e), 0)`; on non-bytes append `retryable_failed` with a retry backoff;
  - cap `len(data) <= MAX_IMAGE_BYTES`;
  - `_validate_image_content(data, meta["mime"])`; failure ⇒ `skipped` (browser served a deterministic bad payload);
  - `sha = sha256(data)`, count unique bytes against `MAX_CSS_IMAGE_BYTES_PER_POST`, append a downloaded record with role image, URL fields, data, sha, canonical MIME and size.
- Assign ordinals after all records are assembled (existing code already does this at the end); stylesheet/font records keep their existing positions; images follow in CSS discovery order.
- Move the `archive_post` drain call from before entry extraction to after `comments_html`/`comments_status` are computed, passing `html_text=_entry_html_with_comments(str(entry_div), comments_html)`; keep the `"epub" in missing_set` gate and the best-effort exception wrapper.
- Update comments/docstrings in the collector/drain section to say image responses are metadata-only until CSS discovery.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review26_css_capture.py tests/test_review12_epub_resource_capture.py tests/test_archive_post.py -q`
Expected: PASS; existing stylesheet/font capture and archive-post wiring are unchanged when no CSS image is referenced.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review26_css_capture.py
git commit -m "feat: capture images referenced only from CSS (#26)"
```

---

### Task 4: Member-relative CSS rewriting and member-aware sanitizer entry points

**Files:**
- Modify: `lj_archiver.py` (CSS rewrite/sanitizer section around 5334-6215; no builder wiring yet)
- Test: Create `tests/test_review26_css_rewrite.py`.

**Interfaces:**
```python
def _epub_member_relative_ref(source_member, target_member) -> str:
    """Relative reference from one EPUB-relative member to another,
    ignoring an optional leading 'EPUB/'. 'styles/a.css' -> 'images/x.png'
    is '../images/x.png'; '<pid>.xhtml' -> 'images/x.png' is 'images/x.png'.
    Both members must stay inside the book; otherwise ValueError."""

def _epub_rewrite_css_refs(css_text, *, base_url, source_member,
                           url_members, declarations_only=False) -> str:
    """Rewrite ONLY refs whose _resource_url_key(resolved_url) exists in
    url_members, to the target member relative to source_member. Unmapped
    refs (external, data, #fragment, unresolved local) are left byte-
    identical for the policy pass to reject/keep. Uses the #27 discovery
    and span-splice primitives; never reserializes the rest."""

def _safe_epub_css(css_text, *, member_paths=None, source_member=None,
                   allow_import=False) -> str:
    """Existing sanitizer. When member_paths is not None the shared
    analyzer gets allow_local_members=True, allow_import as passed and
    the member context, so rewritten relative refs classify 'embedded'
    and survive. Default (member_paths=None) keeps the exact current
    behavior: no local refs, every @import removed."""

def _safe_epub_style_css(css_text, *, member_paths=None, source_member=None,
                         allow_import=False) -> str:
    """CDATA/markup guard + _safe_epub_css with the same context args."""

def _epub_rewrite_style_attribute(value, *, base_url, source_member,
                                  url_members, member_paths) -> str:
    """Declaration-list rewrite + sanitize. Returns the original string
    unchanged when no ref maps and every declaration is already safe;
    otherwise splices mapped targets and drops unsafe declarations via
    _epub_sanitize_style_attribute(member context)."""

def _epub_style_css_text(html_str, *, base_url="", source_member="styles/0.css",
                         url_members=None, member_paths=None) -> str:
    """Existing extraction with optional rewrite/sanitize context.
    Default args reproduce the current output byte-for-byte."""
```

- [ ] **Step 1: Write failing tests**

Create `tests/test_review26_css_rewrite.py`:

```python
def test_member_relative_ref_uses_book_directories():
    rel = lj_archiver._epub_member_relative_ref
    assert rel("EPUB/styles/a.css", "EPUB/images/x.png") == "../images/x.png"
    assert rel("styles/a.css", "fonts/f.woff2") == "../fonts/f.woff2"
    assert rel("EPUB/abc.xhtml", "EPUB/images/x.png") == "images/x.png"
    assert rel("abc.xhtml", "images/x.png") == "images/x.png"
    with pytest.raises(ValueError):
        rel("styles/a.css", "../../etc/passwd")

def test_rewrite_css_refs_maps_only_packaged_members():
    sha = "a" * 64
    css = ('.a{background:url(../img/x.png)} '
           '.b{background:url(https://cdn.example/y.png)} '
           '.c{background:url(#frag)} '
           '.d{background:url(data:image/png;base64,iVBORw0KGgo=)}')
    mapping = {lj_archiver._resource_url_key(
        "https://e.test/img/x.png"): f"images/{sha}.png"}
    out = lj_archiver._epub_rewrite_css_refs(
        css, base_url="https://e.test/styles/main.css",
        source_member="styles/main.css", url_members=mapping)
    assert f"url(../images/{sha}.png)" in out
    assert "cdn.example/y.png" in out and "#frag" in out
    assert "data:image/png;base64,iVBORw0KGgo=" in out
    assert out.replace(f"url(../images/{sha}.png)",
                       "url(../img/x.png)") == css

def test_safe_epub_css_with_member_context_keeps_rewritten_refs():
    css = ('.a{background:url(../images/x.png)} '
           '@font-face{font-family:X;src:url(../fonts/f.woff2) '
           'format("woff2")}')
    members = {"EPUB/images/x.png", "EPUB/fonts/f.woff2"}
    assert lj_archiver._safe_epub_css(
        css, member_paths=members,
        source_member="EPUB/styles/main.css") == css

def test_safe_epub_css_default_still_drops_local_refs_and_imports():
    css = ".a{background:url(../images/x.png)} @import url('b.css');"
    out = lj_archiver._safe_epub_css(css)
    assert "../images/x.png" not in out
    assert "@import" not in out

def test_rewrite_style_attribute_keeps_safe_declarations_and_local_image():
    sha = "a" * 64
    value = ("color:red; background-image:url(https://e.test/bg.png); "
             "border-image:url(https://evil.example/b.png) 30")
    mapping = {lj_archiver._resource_url_key(
        "https://e.test/bg.png"): f"images/{sha}.png"}
    out = lj_archiver._epub_rewrite_style_attribute(
        value, base_url="https://e.test/post",
        source_member="EPUB/abc.xhtml", url_members=mapping,
        member_paths={f"EPUB/images/{sha}.png"})
    assert "color:red" in out
    assert f"url(images/{sha}.png)" in out
    assert "evil.example" not in out

def test_rewrite_style_attribute_preserves_safe_ref_free_text():
    value = "color: red; margin: 0 auto"
    assert lj_archiver._epub_rewrite_style_attribute(
        value, base_url="https://e/post", source_member="EPUB/a.xhtml",
        url_members={}, member_paths=set()) == value

def test_epub_style_css_text_rewrites_with_context_only():
    sha = "a" * 64
    html = ('<style>.a{background:url(https://e.test/bg.png)}</style>')
    mapping = {lj_archiver._resource_url_key(
        "https://e.test/bg.png"): f"images/{sha}.png"}
    out = lj_archiver._epub_style_css_text(
        html, base_url="https://e.test/post",
        source_member="styles/0.css", url_members=mapping,
        member_paths={f"EPUB/images/{sha}.png"})
    assert f"url(../images/{sha}.png)" in out
    assert lj_archiver._epub_style_css_text(html) == (
        ".a{background:url(https://e.test/bg.png)}")
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review26_css_rewrite.py -q`
Expected: FAIL (helpers missing, sanitizer rejects keyword args).

- [ ] **Step 3: Implement rewriting and member-aware sanitizer**

- Implement `_epub_member_relative_ref` with plain string segment manipulation (strip one leading `EPUB/`, reject a target that resolves outside the book). It is the inverse safety property of `_epub_resolved_member`.
- Implement `_epub_rewrite_css_refs` with `_css_discover_references(css_text, base_url, declarations_only=...)` and `_css_rewrite_references` using a resolver closure. For each ref, resolve `_resource_url_key(ref.resolved_url)`; if found, return `_epub_member_relative_ref(source_member, target_member)`; else `None`. Never return external values.
- Extend `_safe_epub_css`: forward `member_paths`/`source_member` into both `_css_policy_analyze` calls (initial and salvage), with `allow_local_members=member_paths is not None` and `allow_import=allow_import and member_paths is not None`. Keep the default path bit-identical. Keep the current unconditional `@import` removal in `_css_render_removals` (the builder still emits no imports).
- Extend `_safe_epub_style_css` with the same keyword-only arguments and forward them.
- Implement `_epub_rewrite_style_attribute`: rewrite first; if `_epub_css_declaration_is_safe(rewritten, member_paths=..., source_member=...)` is True return `rewritten`; else return `_epub_sanitize_style_attribute(rewritten, member_paths=..., source_member=...)`. Return the exact input when no ref mapped and it is safe.
- Extend `_epub_style_css_text` with the keyword-only context: for each `<style>` tag, unwrap CDATA, optionally rewrite with `base_url`/`source_member`/`url_members`, then `_safe_epub_style_css(..., member_paths=..., source_member=("EPUB/" + source_member.lstrip("EPUB/")))`; join non-empty parts with `"\n"` exactly as today. The `EPUB/` normalization is required because `_epub_resolved_member` resolves against the literal member names in `member_paths`; the rewrite-side `source_member` stays book-relative (`styles/0.css`).
- Do not change `_epub_css_reference_problem`, `_css_discover_references` defaults, or the validator.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review26_css_rewrite.py tests/test_review12_css_tokenizer.py tests/test_review12_css_corpus.py tests/test_review12_epub_css_packaging.py -q`
Expected: PASS; default sanitizer output is unchanged.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review26_css_rewrite.py
git commit -m "feat: add member-aware CSS rewriting for EPUB resources (#26)"
```

---

### Task 5: Build-time resource catalog, CSS/image/font packaging and generation wiring

**Files:**
- Modify: `lj_archiver.py` (`build_year_epub` around 6988-7452; new catalog/helpers near `_epub_resource_member_name` around 6225; `_epub_css_member_name` stays for inline CSS)
- Test: Create `tests/test_review26_css_packaging.py`.

**Interfaces:**
```python
def _epub_resource_catalog(store, posts) -> dict:
    """Read-only catalog for the posts actually included in the book.

    Returns {
      "resources": {sha256: {
          "role", "relative_path", "mime_type", "data", "packageable",
          "reason",  # "" when packageable
      }},
      "post_rows": {post_id: [dict with ordinal, role, sha256,
          relative_path, source_url, final_url, status, error, packageable,
          reason]},
      "url_members": {url_key: member},  # image/font URLs + post image URLs
      "member_paths": {"EPUB/" + member, ...},  # post images + resources
    }

    Every downloaded rows' bytes are read through
    _read_epub_resource_bytes at most once (cached by role+sha+path);
    content/cap failures become packageable=False with the same reason
    the current builder reports as 'unavailable'. Nothing is fetched and
    the DB is never written."""

def _epub_package_stylesheet(css_text, *, base_url, url_members,
                             member_paths) -> str:
    """_epub_rewrite_css_refs(..., source_member='styles/0.css') then
    _safe_epub_css(..., member_paths=..., source_member='EPUB/styles/0.css').
    Returns the sanitized text; '' when nothing survives."""

def _epub_packaged_css_member_name(css_text) -> str:
    """styles/<sha256(css_text)>.css (full 64 hex). For unchanged safe
    captured CSS this equals the existing raw-SHA member name."""
```

- [ ] **Step 1: Write failing tests**

Create `tests/test_review26_css_packaging.py` with helpers mirroring `tests/test_review12_epub_resource_packaging.py` (`_seed`, `_res`, `_members`, `_chapters_text`, `_external_references`, `PNG`, `FONT_BYTES`, `CSS_BYTES`). `_res` gains a role/path-aware body selector:

```python
def _res(ordinal, body=CSS_BYTES, role="stylesheet", url=CSS_URL,
         status="downloaded", data=None):
    return {"ordinal": ordinal, "source_url": url, "final_url": url,
            "role": role, "status": status,
            "data": body if data is None else data,
            "error": "", "attempts": 0, "kind": None,
            "next_retry_at": None, "consumers": "epub"}
```

Tests:

```python
def test_build_rewrites_css_background_image_to_packaged_member(tmp_path):
    css = b'.bg{background-image:url(../img/bg.png)}'
    pid = _seed(tmp_path, [
        _res(1, body=css, url=CSS_URL),
        _res(2, body=PNG, role="image",
             url="https://alice.livejournal.com/img/bg.png"),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    sha = hashlib.sha256(PNG).hexdigest()
    assert f"EPUB/images/{sha}.png" in members
    css_members = [n for n in members if n.endswith(".css")]
    assert len(css_members) == 1
    text = members[css_members[0]].decode()
    assert f"url(../images/{sha}.png)" in text
    assert "../img/bg.png" not in text
    chapter = _chapters_text(report["path"])
    assert f'href="styles/{css_members[0].rsplit("/", 1)[1]}"' in chapter
    assert report["resources_embedded"] == 2
    assert report["resources_unavailable"] == 0
    assert _external_references(_members(report["path"])) == []
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]

def test_build_rewrites_font_face_src_to_packaged_font(tmp_path):
    font = b"wOF2-fixture-font"
    css = (b'@font-face{font-family:X;'
           b'src:url(../fonts/f.woff2) format("woff2")}')
    pid = _seed(tmp_path, [
        _res(1, body=css, url=CSS_URL),
        _res(2, body=font, role="font",
             url="https://alice.livejournal.com/fonts/f.woff2"),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    sha = hashlib.sha256(font).hexdigest()
    assert f"EPUB/fonts/{sha}.woff2" in members
    text = "".join(v.decode() for k, v in members.items()
                   if k.endswith(".css"))
    assert f"url(../fonts/{sha}.woff2)" in text
    assert report["resources_embedded"] == 2
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]

def test_build_rewrites_inline_style_attribute_image(tmp_path):
    sha = hashlib.sha256(PNG).hexdigest()
    html = ('<p>x</p><div style="color:red;'
            'background-image:url(https://alice.livejournal.com/img/bg.png)">'
            'a</div>')
    pid = _seed(tmp_path, [
        _res(1, body=PNG, role="image",
             url="https://alice.livejournal.com/img/bg.png"),
    ], html=html)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as before:
        stored_before = before.get_post(pid)["html"]
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    chapter = _chapters_text(report["path"])
    assert f"url(images/{sha}.png)" in chapter
    assert "color:red" in chapter
    assert "alice.livejournal.com/img/bg.png" not in chapter
    assert f"EPUB/images/{sha}.png" in dict(_members(report["path"]))
    assert lj_archiver.YearEpubStore(tmp_path, 2024).get_post(pid)[
        "html"] == stored_before

def test_build_rewrites_inline_style_element_image(tmp_path):
    sha = hashlib.sha256(PNG).hexdigest()
    html = ('<p>x</p><style>.a{background:'
            'url(https://alice.livejournal.com/img/bg.png)}</style>')
    pid = _seed(tmp_path, [
        _res(1, body=PNG, role="image",
             url="https://alice.livejournal.com/img/bg.png"),
    ], html=html)
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    assert f"EPUB/images/{sha}.png" in members
    text = "".join(v.decode() for k, v in members.items()
                   if k.endswith(".css"))
    assert f"url(../images/{sha}.png)" in text
    assert report["resources_embedded"] == 2
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]

def test_shared_stylesheet_and_image_package_once(tmp_path):
    css = b'.bg{background:url(../img/bg.png)}'
    image_url = "https://alice.livejournal.com/img/bg.png"
    pid1 = _seed(tmp_path, [_res(1, body=css), _res(2, body=PNG,
                 role="image", url=image_url)])
    pid2 = _seed(tmp_path, [_res(1, body=css), _res(2, body=PNG,
                 role="image", url=image_url)],
                 url=URL2, title="Second", date="2024-02-02 11:00",
                 html="<p>two</p>")
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024,
                                         [pid1, pid2])
    assert report["status"] == "SUCCESS", report["error"]
    members = dict(_members(report["path"]))
    assert len([n for n in members if n.endswith(".css")]) == 1
    assert len([n for n in members if n.startswith("EPUB/images/")]) == 1
    assert report["resources_embedded"] == 2
    assert lj_archiver._validate_epub_book(
        report["path"], [pid1, pid2])[0]

def test_unmapped_css_image_declaration_is_removed(tmp_path):
    css = (b'.a{background:url(../img/missing.png);color:red} '
           b'.b{background:url(https://evil.example/x.png)}')
    pid = _seed(tmp_path, [_res(1, body=css)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    text = "".join(v.decode() for k, v in _members(report["path"])
                   if k.endswith(".css"))
    assert "color:red" in text
    assert "missing.png" not in text and "evil.example" not in text
    assert _external_references(_members(report["path"])) == []

def test_css_image_generation_bumps_only_for_packaged_changes(tmp_path):
    image_url = "https://alice.livejournal.com/img/bg.png"
    css = b'.bg{background:url(../img/bg.png)}'
    failed = _res(2, body=None, role="image", url=image_url,
                  status="retryable_failed")
    recovered = _res(2, body=PNG, role="image", url=image_url)
    pid = _seed(tmp_path, [_res(1, body=css), failed])
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
        # A still-failed retry leaves the packaged book byte-identical.
        lj_archiver.record_resource_result(
            store, pid, 2, status="retryable_failed",
            error="HTTP 503 again", attempts=2, kind="transient",
            next_retry_at="2030-01-01T00:00:00+00:00")
        assert store.source_generation() == gen
        # A recovered image changes the packaged output (CSS ref now
        # resolves and an image member appears): bump.
        store.upsert_post(_entry(), [], [_res(1, body=css), recovered])
        assert store.source_generation() == gen + 1
        # Identical re-upsert: no bump.
        gen = store.source_generation()
        store.upsert_post(_entry(), [], [_res(1, body=css), recovered])
        assert store.source_generation() == gen
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review26_css_packaging.py -q`
Expected: FAIL (no image member, CSS declaration dropped, catalog missing).

- [ ] **Step 3: Implement catalog and packaging**

- Add `_epub_resource_catalog` (read-only: no writes, no network) after `_epub_resource_member_name`/`_read_epub_resource_bytes`:
  - iterate `posts` and their resource rows; for each downloaded row, call `_epub_resource_member_name(sha, rel, role)`; when `None`, mark `packageable=False` with a reason and keep the existing unavailable counter behavior;
  - read bytes once per `(role, sha, rel)` via `_read_epub_resource_bytes(_epub_resource_media_path(store, role, rel), sha, role, mime)`; failures set `packageable=False` and `reason`;
  - populate `url_members` from every packageable resource row's `_resource_url_key(source_url)` and `_resource_url_key(final_url)`;
  - populate `url_members` from every **downloaded** post image row (one with a `relative_path`) `_resource_url_key(source_url)` -> `images/<Path(relative_path).name>`;
  - `member_paths` includes `EPUB/` + every downloaded post image relative path, every packageable image/font member, and `EPUB/<pid>.xhtml` for each included post. Stylesheet packaged members are added to the set as they are created (not needed for refs, but harmless).
- In `build_year_epub`, after `posts` is finalized/sorted, call `catalog = _epub_resource_catalog(store, posts)`. Do this inside the snapshot/restart loop so a restarted build re-reads fresh rows.
- Replace the per-post resource row loop:
  - image: if packageable add `epub.EpubImage(file_name=member, content=data)` once; `added_resources.add(member)`; count unavailable otherwise;
  - font: keep the existing `EpubItem(uid=f"font_{sha}", ...)` logic but source bytes from the catalog; dedupe by member;
  - stylesheet: `packaged = _epub_package_stylesheet(row["data"].decode("utf-8", "replace"), base_url=row["final_url"] or row["source_url"], url_members=catalog["url_members"], member_paths=catalog["member_paths"])`; empty ⇒ unavailable; member = `_epub_packaged_css_member_name(packaged)`; append to `resource_links` once per member; add `EpubItem(uid=f"style_{member}", file_name=member, media_type="text/css", content=packaged.encode())` once; `added_resources.add(member)`.
- For inline `<style>` CSS: call `_epub_style_css_text(post["html"], base_url=post.get("url") or "", source_member="styles/0.css", url_members=catalog["url_members"], member_paths=catalog["member_paths"])`; keep `_epub_css_member_name` and the existing link-last behavior.
- For style attributes: after `dom = BeautifulSoup(post_html, "html.parser")`, iterate every tag with a `style` attribute:
  - `new_value = _epub_rewrite_style_attribute(old, base_url=post.get("url") or "", source_member=f"EPUB/{post['id']}.xhtml", url_members=catalog["url_members"], member_paths=catalog["member_paths"])`;
  - if `new_value != old`: set it or delete the attribute when empty; mark `post_html_changed=True`;
  - after the loop, if changed (or existing `_fix_*` logic changed it), re-serialize `post_html = str(dom)`. Keep the old `_style_tags` fallback only for attrs the rewrite could not handle; do not double-sanitize.
- Keep the existing placeholder/media/SVG logic untouched.
- Keep report keys and add image resource members to `resources_embedded` via `added_resources` (do not count post `<img>` media there).
- `_visible_signature` already extended in Task 1; no further store changes.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review26_css_packaging.py tests/test_review12_epub_resource_packaging.py tests/test_review12_epub_css_packaging.py tests/test_review12_epub_resource_final_validation.py tests/test_review12_epub_resource_capture.py -q`
Expected: PASS. Existing test expectations for stylesheet/font member names, counters, stored HTML and legacy DB behavior stay valid.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review26_css_packaging.py
git commit -m "feat: package CSS-only images and rewrite CSS members (#26)"
```

---

### Task 6: Failed-resource retry pass and `run()` wiring

**Files:**
- Modify: `lj_archiver.py` (`YearEpubStore.pending_image_retries` around 3883; new `pending_resource_retries`; new `retry_pending_epub_resources` after `retry_pending_epub_images` around 4300; `run()` retry block around 14006)
- Test: Create `tests/test_review26_resource_retry.py`.

**Interfaces:**
```python
MAX_RESOURCE_RETRIES_PER_RUN = 200

def _resource_row_due(row, include_permanent, now_dt) -> bool:
    """False for status 'skipped'; permanent/blocked only with
    include_permanent; otherwise the _image_row_due due-time rule."""

class YearEpubStore:
    def pending_resource_retries(self, post_id=None, *,
                                 include_permanent=False, now=None):
        """Due rows from post_resources in all roles, ordered by
        post_id, ordinal. Same row shape as get_post()['resources']."""

async def retry_pending_epub_resources(base_dir, checkpoint) -> dict:
    """Local pinned re-download of due failed resource rows.

    Returns {"retried", "recovered", "still_failed", "recovered_years"}
    exactly like retry_pending_epub_images. Only http(s) source URLs;
    never retries skipped/permanent/blocked rows; deterministic order;
    at most MAX_RESOURCE_RETRIES_PER_RUN fetches per call."""
```

- [ ] **Step 1: Write failing tests**

Create `tests/test_review26_resource_retry.py` with a `_seed_post` helper and an async fake fetch:

```python
PNG = b"\x89PNG\r\n\x1a\n" + b"retry-fixture"
CSS = b".x{color:red}"
FONT = b"wOF2-retry-font"

def _resource(ordinal, role, body=None, status="retryable_failed",
              kind="transient", next_retry_at=None, url=None):
    return {"ordinal": ordinal, "role": role,
            "source_url": url or f"https://e/{role}/{ordinal}",
            "final_url": url or f"https://e/{role}/{ordinal}",
            "status": status, "data": body, "error": "HTTP 503",
            "attempts": 1, "kind": kind,
            "next_retry_at": next_retry_at, "consumers": "epub"}

def test_retry_recovers_stylesheet_font_and_image_rows(tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [
        _resource(1, "stylesheet"), _resource(2, "font"),
        _resource(3, "image")])
    calls = []
    async def fake_fetch(src):
        calls.append(src)
        body = {"stylesheet": CSS, "font": FONT, "image": PNG}[
            src.rsplit("/", 2)[1]]
        return {"data": body, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": None}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    counts = asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert counts["retried"] == 3 and counts["recovered"] == 3
    assert counts["still_failed"] == 0
    rows = _rows(tmp_path, pid)
    assert [r["status"] for r in rows] == ["downloaded"] * 3
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.verify_post(pid)[0] is True
        assert store.source_generation() == 4  # +1 seed, +3 recoveries

def test_retry_skips_skipped_permanent_blocked_and_not_due_rows(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [
        _resource(1, "stylesheet", status="skipped", kind=None),
        _resource(2, "stylesheet", status="unavailable", kind="permanent"),
        _resource(3, "stylesheet", status="retryable_failed", kind="blocked"),
        _resource(4, "stylesheet", status="retryable_failed",
                  next_retry_at="2999-01-01T00:00:00+00:00"),
        _resource(5, "stylesheet"),
    ])
    calls = []
    async def fake_fetch(src):
        calls.append(src)
        return {"data": CSS, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/css"}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    counts = asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 1 and counts["retried"] == 1
    assert [r["status"] for r in _rows(tmp_path, pid)] == [
        "skipped", "unavailable", "retryable_failed",
        "retryable_failed", "downloaded"]

def test_retry_invalid_content_is_recorded_permanent_and_not_retried(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "image")])
    calls = []
    async def fake_fetch(src):
        calls.append(src)
        return {"data": b"<html>login wall</html>", "status": "downloaded",
                "error": "", "attempts": 1, "declared_mime": "image/png"}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    row = _rows(tmp_path, pid)[0]
    assert row["status"] == "unavailable" and row["kind"] == "permanent"
    assert row["next_retry_at"] is None
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 1  # permanent rows are never retried

def test_retry_oversize_content_is_permanent(tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "font")])
    async def fake_fetch(src):
        return {"data": b"wOF2" + b"x" * (lj_archiver.MAX_FONT_BYTES + 1),
                "status": "downloaded", "error": "", "attempts": 1,
                "declared_mime": "font/woff2"}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    row = _rows(tmp_path, pid)[0]
    assert row["status"] == "unavailable" and row["kind"] == "permanent"

def test_retry_uses_pinned_downloader_and_refuses_non_http_urls(
        tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [
        _resource(1, "stylesheet", url="file:///etc/passwd"),
        _resource(2, "image", url="https://e/img.png"),
    ])
    calls = []
    async def fake_fetch(src):
        calls.append(src)
        return {"data": PNG, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "image/png"}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert calls == ["https://e/img.png"]
    rows = _rows(tmp_path, pid)
    assert rows[0]["kind"] == "permanent" and rows[0]["status"] == "unavailable"

def test_retry_generation_advances_only_on_recovery(tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "stylesheet")])
    async def still_failing(src):
        return {"data": None, "status": "retryable_failed",
                "error": "HTTP 503", "attempts": 1}
    monkeypatch.setattr(lj_archiver, "_fetch_image", still_failing)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        gen = store.source_generation()
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.source_generation() == gen
    async def recovers(src):
        return {"data": CSS, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/css"}
    monkeypatch.setattr(lj_archiver, "_fetch_image", recovers)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.source_generation() == gen + 1

def test_retry_is_bounded_per_run_and_idempotent(tmp_path, monkeypatch):
    pid = _seed_post(tmp_path, [_resource(1, "stylesheet"),
                                _resource(2, "stylesheet")])
    monkeypatch.setattr(lj_archiver,
                        "MAX_RESOURCE_RETRIES_PER_RUN", 1)
    calls = []
    async def fake_fetch(src):
        calls.append(src)
        return {"data": CSS, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/css"}
    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 1
    asyncio.run(lj_archiver.retry_pending_epub_resources(
        tmp_path, _checkpoint_for(pid)))
    assert len(calls) == 2  # the second due row, never the recovered one
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review26_resource_retry.py -q`
Expected: FAIL (missing store query/function/constant).

- [ ] **Step 3: Implement retry semantics**

- Add `_resource_row_due` reusing `_image_row_due` after special-casing `status == "skipped"`.
- Add `YearEpubStore.pending_resource_retries` with the same table-existence guard/read-only behavior as `pending_image_retries`; return empty on missing table/connection.
- Add `retry_pending_epub_resources` after `retry_pending_epub_images`:
  - group checkpoint posts by year exactly like the image retry;
  - for each year store, for each post, `verify_post` first; get due rows;
  - stop after `MAX_RESOURCE_RETRIES_PER_RUN` fetches across the run (return `retried` count);
  - refuse non-http(s) `source_url`/`_resource_url_policy` without calling `_fetch_image`; record `status="unavailable"`, `kind="permanent"`, `next_retry_at=None`;
  - fetch with `_fetch_image`; `attempts = row.attempt_count + outcome.attempts`;
  - on downloaded, enforce role cap (`_resource_byte_cap`) and `_validate_resource_content(data, role, outcome.declared_mime)`; invalid/oversize -> `unavailable`/`permanent`;
  - valid -> `info = store.store_resource_bytes(data, role, "", src)`, `record_resource_result(post_id, ordinal, info["sha256"], "downloaded", "", attempts, info["mime_type"], info["size_bytes"], info["relative_path"], kind=None, next_retry_at=None)`, increment recovered/recovered_years;
  - failed -> `kind, nxt = _image_kind_and_retry(outcome["status"], outcome["error"], attempts)`; if the error text contains a blocked/SSRF marker (`blocked`, `non-public`, `refused`), force `kind="permanent"` and `next_retry_at=None`; otherwise `status` stays `retryable_failed` and `next_retry_at` is scheduled. Never overwrite `skipped`.
  - catch `sqlite3.Error` per post/year and continue (same as image retry).
- Wire `run()` inside `if not args.read_only`, immediately after the image retry call: call `retry_pending_epub_resources`, log a matching summary when `retried`, merge `recovered_years` into `_epub_hint_years`. Do not call it in read-only mode.
- Update comments in the resource capture section that previously said local retry was deferred.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review26_resource_retry.py tests/test_epub_migration.py tests/test_fix_h1.py tests/test_fix_h3.py tests/test_fix_h5.py tests/test_fixpass2.py tests/test_recovery.py -q`
Expected: PASS; existing image retry behavior is untouched.

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review26_resource_retry.py
git commit -m "feat: add pinned failed-resource retry for EPUB (#26)"
```

---

### Task 7: Documentation, cross-checks and final verification

**Files:**
- Modify: `README.md` (the "EPUB Stylesheets and Captured Resources" section around lines 365-375 and the generation/limitations bullets around lines 537-539)
- Modify: `README.ru.md` (mirror the same sections around lines 366-375 and 540-542)
- Modify: `CHANGELOG.md` (`[Unreleased]`)
- No production-code change expected beyond fixes revealed by the full suite; any fix stays in the shared helpers.

**Interfaces:**
- Consumes all Task 1-6 interfaces unchanged. No new public API.

- [x] **Step 1: Update `README.md`**

- In the capture paragraph, state that image responses referenced from captured CSS (linked stylesheets, captured `@import`s, inline `<style>`, `style` attributes) are recorded metadata-only and the needed bytes are read once at the drain point; CSS-only images are stored in `epub-data/images/<sha>.<ext>` through the `image` resource role, never as chapter `post_images`.
- In the packaging paragraph, state that safe `url()`/`@font-face src` references are rewritten to packaged relative members (`../images/<sha>.<ext>`, `../fonts/<sha>.<ext>`), that each packaged hash is added once, and that `resources_embedded` now includes CSS-only images.
- Replace the “Images referenced only from CSS are not captured” limit with the honest limits: only browser-observed CSS images are captured (an unobserved image is a `skipped` row and is not fetched during capture); image `image-set()` **string** forms remain rejected by the #27 policy while `url()` forms are discovered; SVG/CSS image formats outside the supported signatures are skipped; `@import` is still removed from the packaged CSS (imported captured sheets are linked separately); Playwright may already have dropped a body (recorded retryable and repaired by the retry pass).
- Replace the “There is no local retry/recovery for resources” limit with the retry description: due transient/suspect rows of all three roles are retried locally with the pinned image downloader; `skipped`, `permanent` and `blocked` rows are never retried; each body is re-validated (signature vs MIME, per-role cap) and stored atomically; a still-failed retry does not advance the generation.
- Extend the generation bullet: image resource rows are part of the book-visible signature (role, SHA, path, MIME, source/final URL); failed/skipped rows are invisible.
- Keep the existing claims about no fetching during build and stored HTML never changing.

- [x] **Step 2: Mirror `README.ru.md`**

Translate the same changes into the corresponding «Таблицы стилей EPUB и захваченные ресурсы» and «Поколение растёт только при изменениях, видимых в книге» sections; keep exact member/layout names and the same limitations.

- [x] **Step 3: Update `CHANGELOG.md`**

Under `[Unreleased]`, add:
- `### Added (EPUB CSS-only resources, review12 #26)` with bullets for the image resource role (`epub-data/images/<sha>.<ext>` in the content-addressed resource pool), metadata-only image response capture, CSS discovery across linked/inline/imported CSS, member-aware `url()`/`@font-face src` rewriting, and the pinned failed-resource retry pass (all roles; skipped/permanent excluded).
- `### Changed` bullet noting `_visible_signature` now includes book-visible image resource rows and URL mappings, while failed/skipped rows remain generation-neutral.
- `### Limitations` bullets matching the README honest limits: browser-observed only, `image-set()` string forms still banned, no remote CSS fetching, Playwright-dropped bodies recover via retry, raw-SHA changes that sanitize to identical bytes may conservatively rebuild.

- [x] **Step 4: Full verification**

Run:
```bash
venv/bin/python -m pytest -q
venv/bin/python -m pyflakes lj_archiver.py \
    tests/test_review26_resource_role.py \
    tests/test_review26_css_discovery.py \
    tests/test_review26_css_capture.py \
    tests/test_review26_css_rewrite.py \
    tests/test_review26_css_packaging.py \
    tests/test_review26_resource_retry.py \
    tests/test_review26_review_regressions.py
venv/bin/python -m py_compile lj_archiver.py
git diff --check
git diff -U0 -- lj_archiver.py | grep '^+' | grep -v '^+++' \
    | awk 'length($0) > 89 { print; bad=1 } END { exit bad }'
venv/bin/python lj_archiver.py --help
```
Expected: full offline suite PASS including `test_no_new_default_dependencies` and every existing review12 EPUB resource/CSS test; pyflakes/py_compile clean; `git diff --check` clean; no added production line over 88 chars; `--help` exits 0.

- [x] **Step 5: Commit**

```bash
git add README.md README.ru.md CHANGELOG.md
git commit -m "docs: document CSS-only EPUB resources and resource retry (#26)"
```

---

## Existing tests that must keep passing unchanged

`tests/test_review12_epub_resource_capture.py`,
`tests/test_review12_epub_resource_packaging.py`,
`tests/test_review12_epub_css_packaging.py`,
`tests/test_review12_epub_resource_final_validation.py`,
`tests/test_review12_css_tokenizer.py`,
`tests/test_review12_css_corpus.py`,
`tests/test_review12_css_review_regressions.py`,
`tests/test_review12_css_review2_regressions.py`,
`tests/test_review12_css_review3_regressions.py`,
`tests/test_review12_css_review4_regressions.py`,
`tests/test_review12_audit_regressions.py`,
`tests/test_review12_visible_bumps.py`,
`tests/test_review12_generation_bump.py`,
`tests/test_review12_cross_format.py`,
`tests/test_epub*.py`,
`tests/test_archive_post.py`,
`tests/test_epub_migration.py`, `tests/test_fix_h1.py`, `tests/test_fix_h3.py`,
`tests/test_fix_h5.py`, `tests/test_fixpass2.py`, `tests/test_recovery.py`.

## Self-Review

- **Spec coverage:** F1 = Tasks 2-3 (metadata-only collector, #27 discovery for linked/inline/style/imported CSS, URL resolution/correlation, policy/MIME/size/redirect caps, cycle/depth limits, no remote CSS fetch); F2 = Tasks 1, 4, 5 (image role/pool, signature/MIME/size validation, URL-to-member mapping, safe CSS/`@font-face src`/style-attribute rewriting, package-once, chapter links, generation only for packageable rows, stored HTML untouched); F3 = Task 6 (pinned `_fetch_image`, URL/SSRF/redirect/size/content checks, attempts/next_retry_at/kind/backoff reuse, no permanent/skipped retries, bytes-before-row atomicity, bounded/idempotent pass); F4 = new test files, README/README.ru/CHANGELOG, line-length/dependency checks.
- **No TBD/placeholder:** every interface has a concrete signature and return shape; every task has named tests, exact assertions and commands; schema remains v2 with the migration decision stated.
- **Type consistency:** `_RESOURCE_ROLE_IMAGE`/`_normalize_resource_role`/`_resource_byte_cap`/`_image_ext_for_mime` are used consistently in Tasks 1, 3, 5, 6; `_resource_url_key` is the only URL-correlation key in capture/build; `_css_discover_references(..., declarations_only=...)`, `_css_expand_import_sources`, `_epub_html_css_sources`, `_epub_rewrite_css_refs`, `_epub_package_stylesheet`, `_epub_packaged_css_member_name`, `_epub_resource_catalog` are defined once and consumed by later tasks; retry counts/recovered_years match `retry_pending_epub_images`.
- **Review Focus coverage:** every line maps to a named test in the owning task (Task 2/3/5/6); no uncovered focus item remains.
- **Backward compatibility:** `_epub_resource_member_name(sha, rel)` and `_drain_page_resources(collector, url)` remain valid; default sanitizer/discovery behavior is unchanged; schema stays `"2"`; legacy/read-only stores read zero resource rows and never write.
- **Known residual, explicitly documented:** the visible signature uses raw resource SHA + URL, so a raw stylesheet change that sanitizes to identical packaged bytes can conservatively rebuild once. `image-set()` string-form targets remain policy-banned; only `url()` tokens inside `image-set()` are discoverable. Capture remains limited to browser-observed responses and the documented caps.

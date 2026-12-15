# Review12 #24 — EPUB stylesheet/resource capture and packaging

**Date:** 2026-12-15
**Source:** external review `2026-12-13 review12` §2 (CSS/EPUB surface) and §7
(resource capture/packaging)
**Base:** `a44717a` (918 passed / 6 skipped)
**Issue:** Forgejo `#24` (review12 §2+§7). **Not** #25 (visible-only
`source_generation` bumps) — that issue keeps the unconditional
`upsert_post` bump; this plan only *adds* bump sites that are already
visible-only.

## Goal

Make the yearly EPUB book self-contained and faithful to the live page
**without** changing stored HTML, the DB schema version, the archive
layout, the atomic-replacement contract, or the dependency set:

- capture the stylesheets (and `@font-face` fonts) the post page actually
  loaded, deduplicated by content hash, and persist them beside the post;
- keep inline `style` attributes, embedded `<style>` and linked
  stylesheets in the chapter, but with every `url()` / `@import` /
  `@font-face src` either rewritten to an in-book path or removed;
- extend `_validate_epub_book` so the *final ZIP* is proven free of
  external, protocol-relative, `file:` and otherwise unsupported
  references in HTML **and** CSS **AND** SVG;
- close three pre-existing holes found while surveying (below) that make
  today's book either fail or silently keep external refs.

## Architecture

Monolith stays (`lj_archiver.py`), stdlib `sqlite3` only, **no new
dependency** (`tests/test_review12_cross_format.py::test_no_new_default_dependencies`
must keep passing, so the CSS tooling is written in-repo).

New layers, all pure/testable:

1. `_css_*` — a *conservative, offset-preserving* CSS scanner + rewriter
   (regex + brace matching; never reserializes CSS).
2. `_PageResourceCollector` / `_drain_page_responses` — Playwright
   response-body capture for `stylesheet`/`font` (cross-origin safe:
   `response.body()`, not CSSOM).
3. `YearEpubStore.resources` rows (`resources`, `post_resources`,
   `pending_post_resources`) + bytes under
   `epub/<year>/epub-data/styles/` and `.../fonts/`.
4. `build_year_epub` packaging: `epub.EpubItem(uid=..., file_name=...)`
   for `styles/<sha>.css` and `fonts/<sha>.<ext>`, `chapter.add_link(...)`
   for stylesheets, images/fonts reused from the existing pools.
5. One unified validator that resolves every reference against the ZIP
   member list.

## Global constraints

- `schema_version` stays **`"2"`**; `EPUB_SUPPORTED_SCHEMA_VERSIONS`
  unchanged. New objects are `CREATE TABLE IF NOT EXISTS` + one guarded
  `ALTER TABLE`, exactly the `_PENDING_POST_IMAGES_DDL` /
  `_SCHEMA_V2_*` precedent.
- Layout unchanged: `epub/<year>/epub-data/index.sqlite3`,
  `epub/<year>/epub-data/images/<sha>.<ext>` (existing),
  **new** `epub/<year>/epub-data/styles/<sha>.css` and
  `epub/<year>/epub-data/fonts/<sha>.<ext>`, `epub/<year>/<User>.<year>.epub`.
- `posts.html` is never modified by this work. `upsert_post`'s existing
  image rewriting (`_rewrite_stored_image_srcs`) stays byte-identical.
- Replacement stays atomic: tmp file → `_validate_epub_book` →
  `os.replace` → `published_generation` in the same `BEGIN IMMEDIATE`
  transaction, under the per-year `_epub_publish_lock`.
- Offline tests only; added lines ≤ 88 chars; `pyflakes lj_archiver.py`
  clean; no network, no Chromium in the default suite (Playwright is
  faked, as in `tests/test_review12_cross_format.py`).
- Docs mirrored: `README.md`, `README.ru.md`, `CHANGELOG.md`,
  `.env.example` only if an env switch is accepted (see D3).

## Pre-existing holes this milestone must close (verified by probes against `a44717a`)

Pinned as regression tests in M1 (they are §2/§7 requirements, not new
features):

| # | Probe (stored html fragment) | Today at `a44717a` | Required |
|---|---|---|---|
| P1 | `<video controls src="https://c/v.mp4">` | **SUCCESS**, chapter keeps `src="https://c/v.mp4"` | no external ref in ZIP |
| P2 | `<audio src="https://c/a.mp3">` | **SUCCESS**, external `src` survives | same |
| P3 | `<svg><use href="https://c/s.svg#x"/></svg>` | **SUCCESS**, external `use` survives | drop `<use>` |
| P4 | `<div style="background-image:url(https://c/bg.png)…">` | **SUCCESS**, external URL inside `style` survives | CSS in `style` sanitized |
| P5 | `<video … poster="https://c/p.jpg">` | **whole year build FAILS** (`unsafe poster reference (external)`) | poster → placeholder |
| P6 | `<link rel=stylesheet href="…">`, `<style>` in html | silently dropped by `sanitize_xhtml` | packaged or removed, deliberately |

P5 is the dangerous one: one embedded video makes the *year* book
unbuildable (§8 "failed generation/validation preserving previous
book" is already satisfied by the existing fail path, but the outcome is
wrong).

---

## §1 Persistent schema (minimal, explicit)

Three new objects + one guarded column. `resources` is the
content-addressed pool for non-image media; `post_resources` is the
per-post association; `pending_post_resources` mirrors the H1
pending-image design so a promoted revision never pairs new html with the
old revision's stylesheets.

```sql
CREATE TABLE IF NOT EXISTS resources (
    sha256 TEXT PRIMARY KEY,
    relative_path TEXT NOT NULL,      -- 'styles/<sha>.css' | 'fonts/<sha>.woff2'
    mime_type TEXT NOT NULL,
    role TEXT NOT NULL,               -- 'stylesheet' | 'font'
    size_bytes INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS post_resources (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,        -- capture (load) order; diagnostic only
    role TEXT NOT NULL,              -- 'stylesheet' | 'font'
    source_url TEXT NOT NULL,        -- URL as requested (pre-redirect)
    final_url TEXT,                  -- response.url after redirects
    resource_sha256 TEXT REFERENCES resources(sha256),
    status TEXT NOT NULL,            -- downloaded|unavailable|retryable_failed|skipped
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    mime_type TEXT,
    size_bytes INTEGER,
    next_retry_at TEXT,
    kind TEXT,                       -- transient|suspect|permanent|blocked|NULL
    consumers TEXT NOT NULL DEFAULT 'epub',
    PRIMARY KEY (post_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_post_resources_sha
    ON post_resources(resource_sha256);

CREATE TABLE IF NOT EXISTS pending_post_resources (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    fingerprint TEXT,
    ordinal INTEGER NOT NULL,
    role TEXT NOT NULL,
    source_url TEXT NOT NULL,
    final_url TEXT,
    resource_sha256 TEXT,
    status TEXT NOT NULL,
    error TEXT,
    attempts INTEGER DEFAULT 0,
    mime_type TEXT,
    size_bytes INTEGER,
    next_retry_at TEXT,
    kind TEXT,
    consumers TEXT,
    PRIMARY KEY (post_id, ordinal)
);
```

`posts.pending_resources_captured INTEGER` via the existing guarded-ALTER
tuple (`schema_version` stays `"2"`), with the H5 tri-state semantics:
`NULL/0` = unknown → promotion preserves main rows; `1` = the capture
supplied an explicit list (incl. `[]` = confirmed zero).

Deliberate omissions (documented, not accidental):

- **No CSS rows for inline `style` / embedded `<style>`.** They are part
  of `posts.html`; a row would add no dedup value, no retry value and no
  association value.
- **No `media` column.** Stylesheet order and the `media` attribute are
  DOM properties of the `<link>` elements that live in `posts.html`; the
  sanitizer preserves them (see §3). `post_resources.ordinal` records
  *capture* order only (used as a stable tie-breaker / diagnostic), never
  as cascade order.
- **No rows for CSS-referenced images.** A `url()` that names an image
  resolves against the post's existing `post_images` rows by `source_url`
  (§3); otherwise the declaration is dropped. This keeps the network
  surface and DB growth bounded by what the page already fetched.

### Migration / compatibility

- Legacy v1→v2 DBs: `_migrate_schema_v2()` gains the three
  `CREATE TABLE IF NOT EXISTS` statements and the guarded column. Runs on
  every `create=True` open, idempotent, in the existing `BEGIN IMMEDIATE`
  block (so concurrent creators serialize). A legacy DB therefore opens
  with zero `post_resources` rows and behaves exactly as today: no
  stylesheets in the book, CSS-less chapters, `_validate_epub_book`
  passes.
- Read-only opens (`create=False`) never write; reads use
  `_table_columns("post_resources")`/table-existence guards (the
  `_pending_images_table_exists` pattern) so a v1 DB read read-only
  returns empty resource lists instead of raising.
- **`schema_version` is advanced ⇒** (only if the controller insists,
  see D1): `EPUB_SCHEMA_VERSION = "3"`,
  `EPUB_SUPPORTED_SCHEMA_VERSIONS = frozenset({"2","3"})`, a
  `_migrate_schema_v3()` that stamps `"3"`, and the *existing* refusal
  path for a too-new DB keeps working unchanged. Cost: an older binary
  refuses v3 DBs (documented in README/CHANGELOG). Recommendation: **do
  not advance** — the change is purely additive and the v2 precedent
  (`pending_post_images`) exists precisely for this.

---

## §2 Capture → rows → build (exact data flow)

### Integration points in `lj_archiver.py`

| Site | Line at `a44717a` | Change |
|---|---|---|
| `archive_post` | `7945` `page = await context.new_page()` | attach `_PageResourceCollector` (`page.on("response", collector.on_response)`, guarded by `getattr`) |
| `archive_post` | `8047` (after the final `html = await page.content()`) | `resource_records = await _drain_page_resources(collector, url)` — the single drain point, before any store write |
| `archive_post` | `8335` `if need_epub or (need_md and image_records):` | `store.upsert_post(epub_entry, image_records, resource_records, comments_status=…)` (`8363`) |
| `archive_post` | `8415` refresh-changed fallback upsert | same new argument (`_capture_resources = resource_records if need_images else None`) |
| `archive_post` | `8488` `upsert_pending_revision(...)` | new `resources=_capture_resources` kwarg |
| `run()` | `10605` `retry_pending_epub_images(...)` | optional M6: `retry_pending_epub_resources(...)` (see D4) |
| `sanitize_xhtml` | `3687`–`3725` | `style`/`link` leave the removal path; CSS is sanitized/rewritten instead (M3) |
| `_validate_epub_book` | `3602`–`3675` | add CSS/SVG/`style`/`video`/`audio`/`use`/`a href` branches (M4) |
| `build_year_epub` | `3900`–`4010` | package CSS/fonts, `add_link`, poster/`src` neutralization (M3) |
| `migrate_legacy_epub` | `3409` | `upsert_post(..., records, None)` — legacy entries carry no resources |

### What the capture layer records

Per eligible response, in page-load order:

| Field | Source |
|---|---|
| `role` | `stylesheet` / `font`, derived from the declared media type (then a signature sniff) |
| `source_url` | `response.request.url` (pre-redirect) |
| `final_url` | `response.url` (after redirects) |
| `mime_type` | `Content-Type` (declared), validated against the sniffed bytes |
| `size_bytes`, `sha256` | from the body bytes (content hash = dedup key) |
| `status` | `downloaded` / `skipped` (cap / non-200 / bad mime) |
| `attempt_count`, `kind`, `next_retry_at` | `0`, `None`, `None` for the browser path (one attempt, no retry policy) |
| `consumers` | `"epub"` |
| stored path | `styles/<sha>.css` / `fonts/<sha>.<ext>` on disk, uri-free |

Records are shaped exactly like the image records
(`{"ordinal","source_url","local_name","status","data","error",…}`), so
`upsert_post` stores bytes through the same
"media before the DB transaction" rule.

### Why Playwright `response.body()` and not CSSOM

Cross-origin stylesheets are opaque to `CSSRules` (`SecurityError`), so
CSSOM cannot enumerate the rules the page actually applied.
`response.body()` is not origin-restricted. The collector keeps only
cheap sync metadata in the event handler and awaits bodies once, at the
single drain point — no awaiting inside the handler, so page progress is
not delayed. Playwright keeps the body while the `Response` object is
alive; if it was already dropped, `body()` raises and the row is recorded
as `skipped` (honest limitation, documented in §9).

### Post association without touching HTML

Association is purely structural: `post_resources(post_id, ordinal)`
plus `resources(sha256)` → `relative_path`. Nothing is written into
`posts.html`, so `content_sha256`, the refresh fingerprint, the WARC
snapshot and the MD output are all unaffected. At build time the
fragment's own `<link>`/`<style>`/`style` attributes (in
`sanitize_xhtml`'s output) are rewritten by resolving URLs against
`post_resources` (by `final_url`/`source_url`) and `post_images` (by
`source_url`), so the persisted css→resource mapping is what makes the
rewrite deterministic.

---

## §3 CSS handling

### `_css_*` in-repo scanner (conservative by construction)

```
_css_strip_comments(text) -> str          # same-length blanking, offsets preserved
_css_find_urls(text)  -> list[_CssRef]    # _CssRef = (kind, raw, target, start, end)
_css_find_imports(text) -> list[_CssRef]  # @import url(...) / @import "..." / media queries
_css_find_font_srcs(text) -> list[_CssRef]# src: url(..)[, local(..)] inside @font-face{…}
_css_declaration_span(text, index) -> (start, end)
_rewrite_css_refs(text, resolver) -> (new_text, report)
```

Rules (each is a testable decision):

1. **Comments** are blanked in place (`/* … */` → spaces), so every
   offset stays valid; an unterminated `/*` makes the remainder of the
   text opaque → all refs inside it are dropped.
2. **`url()`** is scanned linearly: `url(` case-insensitive, then either a
   quoted string or an unquoted run up to the matching `)`. An
   unterminated token ⇒ unsafe ⇒ declaration removed.
3. **Escaping is deliberately shallow**: `\` + char and `\XXXXXX` hex
   escapes inside a URL are decoded, and if a backslash or a control
   character survives decoding the reference is refused (declaration
   removed). No full CSS ident/string unescaping, no `@charset` decoding
   beyond a leading UTF-8 BOM.
4. **`@import`** is matched at any brace depth (valid top-level imports
   and the ones browsers ignore inside `@media` are both found and
   neutralized). Forms accepted: `@import url(x) [layer(l)]? [supports(…)]?
   <media>;` and `@import "x" <media>;`. Missing terminator ⇒ refused.
5. **`@font-face`** blocks are located by brace matching (no nested braces
   are assumed inside them); `src` is split on commas; `local(...)` makes
   the *whole* `src` declaration unusable in an offline book → removed.
6. **Nested at-rules** (`@media`, `@supports`, `@layer`, `@font-feature-values`)
   are not parsed as a tree — the scanner is linear, which is exactly why
   nested `@import` and nested `url()` are still found.
7. **All `url()` are handled uniformly** — there is no property-name table
   for `background`, `list-style`, `border-image`, `mask`, `cursor`,
   `content`, `src`. Anything the scanner finds is either rewritten or its
   declaration is removed. (Simpler and strictly safer than an allowlist
   of properties.)
8. **Fallback = remove the declaration**, never `none` (`none` is invalid
   in `content`/`src` contexts). `_css_declaration_span` scans back to the
   previous `;`/`{` and forward to the next `;`/`}`. If no span can be
   located (malformed CSS), the whole text is treated as unusable and the
   element carrying it is dropped.
9. **No reserialization, ever.** Rewrites are exact substring replacements
   at recorded offsets, so stylesheet order, media queries, comments,
   indentation and specificity-relevant whitespace are preserved by
   construction.

### Script-capable CSS must be filtered (new, because CSS is now kept)

`sanitize_xhtml` used to drop `<style>` wholesale; now that CSS reaches
the book, the sanitizer must remove declarations whose property name is
`behavior`, `-moz-binding`, `-ms-behavior`, or whose value contains
`expression(` / `-moz-binding` / `javascript:`. This is enforced for
inline `style`, embedded `<style>` and packaged CSS by one shared
`_css_is_script_capable(declaration) -> bool` helper, and the validator
asserts the result.

### Sanitize / rewrite policy per CSS carrier

| Carrier | Policy |
|---|---|
| `style="…"` | run `_rewrite_css_refs` with the resolver; script-capable declarations removed; unparseable attribute ⇒ attribute dropped |
| `<style>…</style>` in the fragment | kept, text rewritten; `@import`/`url()` resolved or declarations removed; script-capable declarations removed; unparseable text ⇒ the element is decomposed |
| `<link rel="stylesheet" href>` in the fragment | kept only when `href` resolves to a packaged resource; otherwise the element is removed. `rel` other than `stylesheet` ⇒ element removed |
| page-level stylesheets not in the fragment | attached as `<link rel="stylesheet" href="styles/<sha>.css">` in capture order, once per chapter, deduped book-wide |
| `media` attribute | passed through unchanged when the value is empty or matches `^(all\|screen\|print\|handheld\|speech\|aural\|projection\|tty\|tv\|braille\|embossed)(,\s*(all\|…))*$` (i.e. a plain media-query media list); anything containing a *media feature* expression (`(`, `@`, `;`) is dropped from the element |
| packaged CSS | every ref rewritten to a path relative to the containing CSS member (`_epub_relative_ref(source_member, target_member)`, `posixpath.relpath`); unresolved refs removed |

`@charset`, `@namespace`, `@keyframes`, `@page`, `@supports` bodies are
passed through untouched (only their `url()`s, if any, are processed).

---

## §4 Resource packaging

| Kind | ZIP member | Manifest media-type | Notes |
|---|---|---|---|
| stylesheet | `EPUB/styles/<sha256>.css` | `text/css` | `epub.EpubItem(uid="style_<n>", file_name=…, media_type="text/css", content=bytes)`; explicit `uid` so ebooklib never auto-numbers |
| font | `EPUB/fonts/<sha256>.<ext>` | sniffed (`font/woff2`, `font/woff`, `font/ttf`, `font/otf`, `application/vnd.ms-opentype`) | same `EpubItem`; `get_type()` may be `ITEM_UNKNOWN` — harmless because `media_type` is explicit and the writer copies the bytes + manifest row |
| image | `EPUB/images/<sha256>.<ext>` (existing) | existing | unchanged |
| poster | `EPUB/images/placeholder-missing.png` (existing `PLACEHOLDER_IMAGE_NAME`) | existing | reused |

Extension choice: `.css` for stylesheets; for fonts the magic bytes
(`wOFF`, `wOF2`, `\x00\x01\x00\x00`, `OTTO`) else the URL's extension if
it is in the font whitelist, else `.bin`-equivalent refusal (row `skipped`).

- **ncx/nav/spine**: unchanged. Stylesheet/font items are *not* spine
  items; only the manifest gains entries. `book.spine = ["nav"] + chapters`
  stays.
- **Dedup**: `resources.sha256` is the primary key and the store keeps one
  file per hash (mirrors `store_image_bytes`): an existing row's
  `relative_path` wins; a file whose bytes do not match the hash is
  atomically rewritten. The same stylesheet referenced by 200 posts is one
  file and one manifest entry.
- **Data URI bounds**: `data:` refs are accepted only when the *whole*
  URI is ≤ `MAX_CSS_DATA_URI_BYTES = 4096` **and** the media type is a
  supported image/font type and there is no whitespace/newline smuggling;
  otherwise the declaration is removed. `url()` with a `data:image/svg+xml`
  that is not base64 is refused (unbounded, script-capable).
- **`<video><source>` / `<audio>`**: element kept (its caption/text
  survives), `src`, `srcset`, `poster` and all `<source>`/`<track>`
  children removed; `poster` → placeholder only when a poster existed
  (never point a media element at a PNG).
- **`<source srcset>`**: unchanged existing behavior — `srcset` always
  stripped (M3 keeps that invariant), `src` kept only when it resolves to
  an embedded image, else the `<source>` is dropped.
- **SVG**: `<image href|xlink:href>` treated exactly like `<img src>`
  (packaged / placeholder / dropped). External SVG `<use href>` ⇒ the
  `<use>` element is dropped (explicit decision: packaging an external
  sprite sheet would require fetching a document we did not capture and
  EPUB forbids the reference anyway). Internal `#fragment` `<use>` is
  kept.
- **Hyperlinks `a href`**: `#fragment`, relative and `http(s)`/`mailto`
  are kept as-is (an offline book simply cannot follow them — stated as a
  limit, not a guarantee). `javascript:`, `data:`, `file:`, `ftp:` and
  every other scheme ⇒ the `href` attribute is removed, the element and
  its text stay.
- **Book-level bounds** (fail closed, log a warning, never crash):
  `MAX_RESOURCES_PER_POST = 24`, `MAX_CSS_PER_POST = 12`,
  `MAX_CSS_BYTES = 256 KiB`, `MAX_FONT_BYTES = 1 MiB`,
  `MAX_RESOURCE_BYTES_PER_POST = 4 MiB`, `MAX_CSS_PACKAGED_PER_BOOK = 64`,
  `MAX_CSS_PACKAGED_BYTES_PER_BOOK = 4 MiB`. Excess rows are recorded as
  `skipped` with the reason, so the book stays valid and the reason is
  visible in the DB.

---

## §5 Unified validator (`_validate_epub_book`)

`_classify_epub_image_ref(value, available_stems=None)` is **extended,
not replaced** (existing tests call it with two positional args): a third
optional parameter `member_paths=None` (set of ZIP member names) plus
`source_member=None` enables real member resolution
(`posixpath.normpath(posixpath.join(dirname(source_member), decoded))`)
with the legacy `images/<stem>` rule as a fallback. Vocabulary is
unchanged: `absent`, `internal`, `data`, `embedded`, `external`,
`unsupported`, `invalid`, `relative-unresolved`, and
`_EPUB_IMAGE_REF_SAFE_CLASSES` keeps `{absent, internal, embedded, data}`.

The validator now scans, in addition to today's img/source/image/poster:

1. every `.xhtml`/`.html` chapter: `img`, `source` (src+srcset),
   `image` (href + xlink:href), `video`/`audio` (`src`, `poster`), `use`
   (`href`), `a` (scheme safety), `style` attributes, `<style>` bodies,
   `<link rel=stylesheet>` hrefs;
2. every packaged `.css` member: `url()`, `@import`, `@font-face src`.

Accepted references: internal fragments, bounded valid inline `data:`,
and relative paths that resolve to an actual member of this ZIP
(`../` allowed **only** when the normalized result is still a member, e.g.
`styles/a.css` → `../fonts/b.woff2`). Everything else — external
http(s), protocol-relative `//host/`, `file:`, `ftp:`, other schemes,
unparseable, relative-but-missing — fails the book.

Exact messages (append to the returned reason; existing strings are kept
byte-identical so pinned tests keep passing):

```
"{name}: unsafe {attr} reference ({cls}): {value!r}"                  # existing shape, new attrs src/poster/use
"{name}: unsafe css url() in style attribute ({cls}): {value!r}"
"{name}: unsafe @import in <style> ({cls}): {value!r}"
"{name}: unsafe css url() in <style> ({cls}): {value!r}"
"{name}: unsafe css url() ({cls}): {value!r}"                        # packaged css member
"{name}: unsafe @import ({cls}): {value!r}"
"{name}: unsafe @font-face src ({cls})"
"{name}: unreadable css: {e}"
"{name}: unsupported href scheme in <a>: {value!r}"
"{name}: unresolved css reference (relative-unresolved): {value!r}"
```

No new exception class: `_validate_epub_book` keeps returning
`(ok, reason)` and `build_year_epub` keeps raising `ValueError(reason)`.

---

## §6 Download policy

Two acquisition paths, both already covered by existing infra:

**A. Playwright response capture (primary, no extra request).**
`_chromium_egress_blocked()` (line 513) already refuses `file:`, every
non-http(s) scheme, `localhost`/`*.localhost` names and any host whose
resolution yields a non-global IP, and `install_chromium_egress_policy`
fails closed. Capture-side policy in `_drain_page_resources`:

- permit scheme ∈ {`http`, `https`} and host is a syntactically valid,
  non-literal, non-local name checked by the new
  `_resource_url_policy(url) -> str` (reason string, `""` = allowed).
  It refuses `file:`, `ftp:`, `data:`, `blob:`, `about:`, every other
  scheme, **and** protocol-relative `//host/path` — a protocol-relative
  reference has no scheme and therefore no policy verdict, so it is
  refused rather than defaulted to `https:`;
- refuse `http://` **literal** IP hosts and hostnames that are IP
  literals (no DNS bypass), refuse userinfo (`user@host`) and ports
  outside `{80,443,8080,8443}` unless the scheme's default matches;
- only `response.status == 200` is accepted (no 3xx bodies: Playwright
  exposes the final response, and redirect hops were already policy-checked
  by the route handler);
- `Content-Length` > the per-kind cap ⇒ the body is never read (`skipped`)
  — the whole body is otherwise buffered by Chromium before any Python-side
  check, which is a documented residual (§9);
- the declared `Content-Type` must agree with the sniffed signature
  (`_validate_resource_content`, same `_validate_image_content` idiom);
- per-post counts/bytes caps of §4; rows beyond a cap are `skipped` with
  the reason.

**B. Pinned HTTP refetch (optional M6, recovery only).**
`_fetch_with_retry(src)` — the *existing* retry loop of `_fetch_image`
(lines 943–1007) extracted verbatim, with
`async def _fetch_image(src)` kept as a thin alias
(`return await _fetch_with_retry(src)`) so nothing changes for images.
Resources reuse:

- `_validate_image_url` per hop: scheme ∈ {http, https} (everything else
  raises `_ImageBlockedError("blocked image URL scheme: …")`), host must
  resolve, **all** resolved IPs must be globally routable
  (`is_private|is_reserved|is_loopback|is_link_local|is_multicast|
  is_unspecified|not is_global` ⇒ `_ImageBlockedError`);
- `MAX_IMAGE_REDIRECTS = 5`, each `Location` re-validated and re-pinned
  (`_http_get_image_pinned`), never falling back to hostname fetching;
- `MAX_IMAGE_BYTES` streaming cap enforced per received chunk;
- timeouts `connect=10, read=15` (`urllib3.Timeout`), `Retry-After`
  honored, `RETRYABLE_HTTP_STATUSES`/`>=500` retried ≤ `MAX_RETRIES`;
- content-type/signature check and the caps of §4;
- dedup by SHA-256 (one file per hash) — a refetch of unchanged bytes is
  a no-op write.

`file:`/`ftp:`/protocol-relative are refused in *three* independent
places so no single refactor can reopen them: `_resource_url_policy`
(capture), `_validate_image_url` (refetch), and
`_classify_epub_image_ref`/the CSS scanner (packaging + final ZIP test).

---

## §7 Generations, snapshot, concurrency

- `get_post(post_id)` attaches `post["resources"]` (a
  `post_resources ⋈ resources` query ordered by `ordinal`), exactly like
  `post["images"]`.
- `snapshot_posts()` reads the resource rows **inside the same
  `BEGIN … COMMIT`** read transaction, so the snapshot cannot tear.
- `upsert_post(entry, image_records, resource_records=None, …)`:
  `resource_records` is inserted as the **third positional** parameter,
  before `comment_count`; all four existing call sites (lines `3409`,
  `8363`, `8415`, `8475`) pass at most two positionals plus the
  `comments_status` kwarg, so they compile unchanged. `None` preserves
  rows, `[]` clears them, a list replaces them, all in the caller's
  transaction; the existing unconditional
  `_bump_source_generation(conn)` at the end of `upsert_post` already
  covers the change (**not modified here** — that conditional is #25's
  scope; flagged as a coordination point, see D5).
- New `record_resource_result(post_id, ordinal, sha256=None, status=None,
  …)` mirrors `record_image_result` and bumps **only** when the status or
  the resource hash actually changes (a still-failed retry leaves the
  book byte-identical and must not force a rebuild).
- `promote_pending_revision` swaps `post_resources` from
  `pending_post_resources` in the same transaction
  (`_swap_pending_resources`, H5 tri-state via
  `pending_resources_captured`), and the existing bump applies.
- `_verify_post_dict` additionally verifies downloaded resource rows
  (file present, SHA-256 matches); failed rows never invalidate the post,
  exactly like images.
- Publication is unchanged: per-year `_epub_publish_lock` +
  `BEGIN IMMEDIATE` + re-read `source_generation` + `os.replace` +
  `_set_published_generation` in one transaction; ≤3 restarts; a moved
  source discards the tmp book. Because resources are part of the same
  snapshot and the same counter, a resource mutation serialises through
  the same machinery with no new locking.
- `build_year_epub`'s report gains `resources_embedded` and
  `resources_unavailable` (existing keys unchanged).

Test scenarios (names in §8) cover: concurrent resource update behind
the publish transaction; stale snapshot rejection; failed
generation/validation preserving the previous book; crash before commit
forcing a rebuild.

---

## §8 Test plan — new file `tests/test_review12_epub_resources.py`

All offline; Playwright faked as in `test_review12_cross_format.py`; a
fake page exposing `on(event, handler)` and a fake response exposing
`status`, `url`, `headers`, `request.url`, `request.resource_type` and an
async `body()`.

A. CSS scanner (unit)
1. `test_css_url_matrix` — `url(a)`, `url("a")`, `url('a')`,
   `url( ../a )`, `URL(A)`, data URI, `#frag`; unterminated `url(`
   refused; comment-blanked refs found; `/* …` unterminated ⇒ opaque.
2. `test_css_escapes_are_shallow` — `\41`, `\a` decoded; a surviving
   backslash or control char refused.
3. `test_css_import_forms` — `@import url(x) screen;`,
   `@import "x";`, `@import url(x) layer(a) supports(x) print;`,
   nested inside `@media`, unterminated refused.
4. `test_css_font_src_local_and_format` — `src: url(a) format("woff2"),
   local(X)` ⇒ declaration removed; `src: url(a) format("woff2")` kept.
5. `test_css_offsets_preserve_order_and_whitespace` — rewriting a
   stylesheet with an `@media`, a comment and indentation changes only
   the target bytes.
6. `test_css_script_capable_declarations_removed` —
   `behavior:url(x.htc)`, `-moz-binding:url(x.xml)`,
   `width:expression(alert(1))` removed from `style`, `<style>` and
   packaged CSS.
7. `test_data_uri_bounds` — small valid data URI kept, oversized /
   `image/svg+xml` non-base64 refused.
8. `test_declaration_removal_is_the_fallback` — no `none` substitution;
   malformed span ⇒ element dropped.

B. Validator (unit, tiny hand-built ZIPs + packaged `.css` members)
9. `test_validate_rejects_external_css_url` and
   `test_validate_rejects_protocol_relative_and_file_css_url`
   (`URL(HTTPS://…)`, `url(//host/a)`, `url(file:///etc/passwd)`).
10. `test_validate_rejects_css_import_external`
11. `test_validate_rejects_external_font_face_src`
12. `test_validate_accepts_local_css_url_and_fonts` (`styles/a.css` →
    `../fonts/b.woff2` resolves to a real member).
13. `test_validate_rejects_external_style_attribute` (P4)
14. `test_validate_rejects_external_style_element`
15. `test_validate_rejects_video_audio_src` (P1, P2),
    `test_validate_rejects_external_use_href` (P3)
16. `test_validate_rejects_javascript_and_file_a_href`
17. `test_validate_rejects_dangling_css_link_href`

C. Builder integration (seeded `YearEpubStore` + `build_year_epub`)
18. `test_external_stylesheet_is_captured_rewritten_and_validated` —
    fake page returns a CSS body; chapter gets `styles/<sha>.css`, the
    manifest has the entry, `_validate_epub_book` passes.
19. `test_inline_style_background_image_is_localized` (data URI case)
20. `test_cross_origin_css_body_is_captured` — CSSOM would raise; the
    response body path does not (the fake response deliberately has no
    `evaluate` support).
21. `test_nested_import_and_relative_url_in_imported_css` — post CSS
    `@import url("sub/child.css")` where `child.css` is another captured
    resource; the packaged child is linked, the import rewritten.
22. `test_background_image_from_post_images_is_packaged` and
    `test_unavailable_css_image_falls_back_to_declaration_removal`.
23. `test_downloadable_font_face_is_packaged` /
    `test_missing_font_falls_back_without_src`.
24. `test_stylesheet_dedup_across_posts` — one file, one manifest entry.
25. `test_uppercase_protocol_relative_and_file_css_are_refused` —
    uppercase scheme, `//host`, `file:` in CSS and in HTML.
26. `test_video_poster_uses_placeholder_and_src_is_removed` (P5, P1)
27. `test_unsupported_media_and_external_svg_use_are_removed`
28. `test_valid_local_resources_are_kept_in_the_zip` — read the produced
    ZIP and assert chapter/CSS/font bytes and relative links.
29. `test_final_zip_has_no_external_references` — scan **every**
    `.xhtml`, `.css` and `.svg` member for `http://`, `https://`,
    `//host`, `file:`, `ftp:` (case-insensitive, attribute-free scan too).
30. `test_build_does_not_modify_stored_html` (existing assertion reused,
    now with stylesheets present).
31. `test_legacy_db_without_resource_rows_still_builds` — hand-built v2
    DB with `post_resources` absent.
32. `test_integration_epub_inspection` — the named "integration EPUB
    inspection" scenario: one post with inline style, embedded `<style>`,
    an external stylesheet, a `@font-face`, a video poster and an
    external `<use>`; assert chapter structure, manifest entries, nav
    unchanged, and that no external reference survives.

D. Store / generation / concurrency
33. `test_resource_rows_roundtrip_and_dedup`,
    `test_resource_bad_magic_bytes_are_refused`,
    `test_verify_post_detects_corrupt_resource_file`
34. `test_snapshot_posts_includes_resources_in_one_read_txn` (mutate
    from a writer thread while a snapshot is taken; assert no tear).
35. `test_record_resource_result_bumps_only_on_visible_change`
36. `test_promote_pending_revision_swaps_resources`
37. `test_concurrent_resource_update_behind_publish_txn` (mirrors
    `test_review11_epub_txn.py::test_writer_lands_during_transaction_is_serialised`
    but the writer mutates a resource row).
38. `test_resource_change_discards_stale_snapshot` (monkeypatched
    `epub.write_epub` mutates a resource on the first call ⇒ exactly 2
    writes, published == source, and the book contains the recovered CSS).
39. `test_resource_validation_failure_preserves_previous_book`
40. `test_crash_before_commit_forces_rebuild` (monkeypatched
    `_set_published_generation` raising after `os.replace`).
41. `test_schema_stays_v2_and_migration_is_idempotent` — open a v2 DB
    twice, assert `meta.schema_version == "2"` and zero resource rows.
42. `test_readonly_store_reads_missing_resource_tables` — a v1-shaped DB
    opened with `create=False` yields empty `post["resources"]`.

Existing suites that must keep passing unchanged:
`tests/test_review11_epub_images.py`, `tests/test_review11_epub_txn.py`,
`tests/test_review11_generation_meta.py`,
`tests/test_review12_generation_bump.py`,
`tests/test_review12_cross_format.py`, `tests/test_epub*.py`,
`tests/test_archive_post.py`.

---

## §9 Risks and limitations (explicit, no stronger claims)

- **CSS parser is not a CSS parser.** It is a conservative
  offset-preserving scanner. Any construct it cannot locate exactly
  (unterminated `url(`, unterminated comment, malformed declaration span,
  surviving backslash escapes) is *removed*, not interpreted. CSS with
  `@apply`, `@container`, custom-property `url()` values produced by
  script, or nested-CSS sugar may lose declarations. We do **not** claim
  rendering fidelity to the live page.
- **Buffered bodies.** `response.body()` has no streaming API, so a
  stylesheet that lies about (or omits) `Content-Length` is fully
  buffered by Chromium before the cap is applied. The caps bound what we
  *keep*, not what we *read*. Bounding the read would require a custom
  `context.route` interceptor for every request, which is out of scope.
- **Response bodies may be gone.** If Playwright discards a body before
  the drain point, the row is `skipped` and the CSS is dropped from the
  book. Not retried by default (M6 optional).
- **Capture window.** Only responses observed between `context.new_page()`
  and the drain point are visible; stylesheets loaded later (lazy CSS,
  fonts loaded after the image pipeline) are missed.
- **DNS rebinding** remains a documented residual for the browser path
  (`_chromium_egress_blocked` is hostname-only routing, Chromium
  re-resolves) and for the legacy `LJ_IMAGE_PROXY=system` refetch mode;
  pinned modes remain the default. This plan does not change either.
- **Fonts are best effort.** Only fonts the page actually fetched are
  packaged; a `@font-face` whose file was never requested falls back to
  the reader's default font (the `src` declaration is removed). We do
  **not** claim the book looks like the page; only that it stays
  self-contained and valid.
- **CSS-referenced images** are packaged only when the same URL is also
  an `<img>` of the post (a `post_images` row) — otherwise the
  declaration is removed. Backgrounds/sprites that appear only in CSS are
  lost.
- **External hyperlinks** remain in the text and cannot be followed
  offline.
- **`schema_version` is not advanced.** A future reader with an older
  binary still opens these DBs. Not a guarantee of forward compatibility.
- **No behavioural promise for `#25`.** This plan adds only
  visible-only bump sites; the unconditional `upsert_post` bump is left
  exactly as `a44717a` has it.
- **Not covered here**: ETag/Last-Modified revalidation (#7), the
  monolith split (#8), identity unification (#11), and the review12 §2
  items that belong to other files (PDF/A, WARC).

---

## Milestones (order)

| M | Title | Touches | Outcome |
|---|---|---|---|
| M1 | Validator unification + P1–P6 regression tests | `_classify_epub_image_ref`, `_validate_epub_book`, `build_year_epub` neutralizers | final ZIP provably free of external refs; video/audio/use/style/`a href` handled; P5 no longer fails the year |
| M2 | `_css_*` scanner/rewriter + parser unit tests | new module-level helpers (pure functions) | §3 rules pinned, zero production behavior change yet |
| M3 | Sanitizer + packaging for CSS/fonts | `sanitize_xhtml`, `_sanitize_*`, `build_year_epub`, `_verify_post_dict` | chapters carry sanitized CSS; missing resources degrade safely |
| M4 | Capture layer | `_PageResourceCollector`, `_drain_page_resources`, `_resource_url_policy`, `_validate_resource_content`, `archive_post` | resource records produced by a fake page (no network) |
| M5 | Store + schema | `_YEAR_SCHEMA` additions, `_SCHEMA_*`/`_migrate_schema_v2`, `upsert_post`, `upsert_pending_revision`, `_swap_pending_resources`, `promote_pending_revision`, `record_resource_result`, `get_post`, `snapshot_posts` | rows persisted, dedup on disk, snapshot-safe, generation-correct |
| M6 | Recovery + docs | optional `retry_pending_epub_resources`, `run()` counters, README/README.ru/CHANGELOG/.env.example | local repair + user-facing docs |
| M7 | Controller verification | — | full suite + pyflakes + diff review |

M1 first because it is the only milestone that fixes *wrong* current
behavior (P1–P5) and because every later milestone's tests depend on the
extended classifier. M2 before M3 (the sanitizer and the packager both
call the scanner). M4 before M5 (the store tests need real records).

---

## Controller decisions requested

| ID | Question | Recommendation |
|---|---|---|
| D1 | Advance `schema_version` to `"3"`? | **No** — purely additive, v2 precedent exists |
| D2 | Keep `media`/order out of the DB (DOM is authoritative)? | Yes — one less duplication |
| D3 | Env kill-switch (`LJ_EPUB_RESOURCES=0`) or constants only? | Constants only; M6 adds the switch only if asked |
| D4 | Build the optional M6 pinned refetch for CSS/font recovery? | Defer to a follow-up issue unless §7's "unavailable CSS falls back safely" must be *recovered*, not just dropped |
| D5 | Coordinate with #25: when the `upsert_post` bump becomes conditional, the condition must include `resource_records` | Yes — record it in this issue so #25 implements it |
| D6 | Are page-level site stylesheets (LJ's own CSS) welcome in the book, given they are the fidelity win but add ~100–300 KiB/year (deduped)? | Yes, with the §4 bounds |

## Self-review checklist for the implementer

- `tests/test_review12_cross_format.py::test_no_new_default_dependencies` still passes (no new imports outside the stdlib set).
- No existing test file edited except where a test pinned removed unsafe
  behavior (P1–P5); every such edit is listed in the commit message.
- `venv/bin/python -m pytest -q` and `venv/bin/python -m pyflakes lj_archiver.py`
  clean.
- `_validate_epub_book` message strings for img/source/image/poster are
  byte-identical to `a44717a`.
- Every new cap/constant has a test that exercises the bound.
- README/README.ru/CHANGELOG state the honest limits of §9, not fewer.
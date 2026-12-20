# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added (review14 R14-8 — AVIF recognition and EPUB-safe AVIF/BMP conversion)
- Recognises AVIF from the bounded ISO-BMFF `ftyp` avif/avis brand, validates `image/avif`, and stores raw bytes unchanged for Markdown. EPUB packaging converts AVIF/BMP via mandatory `Pillow>=11.3.0` (`_epub_safe_raster`): alpha AVIF and BMP become PNG, non-alpha AVIF becomes JPEG, animated input uses frame 0 only, and the 40 MP pixel cap/decode failure returns None so the image is counted unavailable and the chapter falls back to the placeholder. Post and CSS-only image member mapping uses the converted `images/<sha>.png|jpg` member; no AVIF/BMP survives in EPUB 3.3 target books. Added committed AVIF/BMP fixtures, lock entries (Pillow 11.3.0 on 3.9, 12.3.0 on 3.10, 13.0.0 on 3.11+), and conversion/failure tests.

### Added (review14 R14-7 — SVG image resources)
- SVG is recognised via its exact XML namespace root with a hardened `lxml` parser (DTD/entity/XInclude/network disabled), accepted as an image resource and sanitized at EPUB packaging with an allowlist (no script/event/foreignObject/SMIL/external refs; fragment paint and bounded raster data hrefs remain). Raw archive/Markdown SVG bytes are unchanged; CSS-only and post-image SVG paths share `_epub_book_image_member`; fail-closed unpackageable SVG uses the placeholder. Added `lxml>=5.0` directly, `MAX_SVG_BYTES=2 MiB`, `MAX_SVG_NODES=20,000`, `MAX_SVG_DEPTH=64`, and security/limit/build tests.

### Fixed (review14 R14-6 — inert CSS at-rule hygiene)
- `_safe_epub_css` normalises top-level `@charset` (dropped after decoding) and `@namespace url(...)` (rewritten to the equivalent string form while preserving the optional prefix and selectors). Namespace URIs remain non-resource identifiers; ordinary CSS without these at-rules keeps the byte-identical fast path.

### Added (review14 R14-5 — Linux-only Forgejo Actions CI)
- Added `.forgejo/workflows/ci.yml` for Forgejo `docker` runners: Python 3.9/3.12 lock install + `pip check`, no-browser `--collect-only`, full offline suite, a separate Chromium job with `LJ_REQUIRE_BROWSER=1` for the real localhost Playwright test, and a static checks job. No artifact upload; Windows/macOS are explicitly out of scope.

### Fixed (review14 R14-4 — claim wait on any held lock)
- `acquire_post_claim` and `acquire_post_claim_async` now poll while the kernel `flock` is held by any process, using the recorded PID only as diagnostic text. Empty, missing or dead-PID diagnostics no longer shortcut a bounded wait; `wait_seconds=0` keeps the immediate `busy` contract and waiting never records a checkpoint failure.

### Changed (review14 R14-1 — dependency-free PDF validation)
- Removed the optional `pypdf` integration, its test manifest, conftest hider, fake-parser tests and current documentation. `validate_pdf_bytes` is now a dependency-free structural check: `%PDF-`, `%%EOF` in the final 1024 bytes, visible `/Type /Page`, positive `/Count`, or `/ObjStm`/`/XRef` evidence for compressed pages. The optional `LJ_PDF_CHECK=auto` path uses host `pdfinfo` or `qpdf --check`; tests force `none`. A committed real object-stream one-page fixture covers the compressed-page path; structural-only page-count limits are documented.

### Changed (review13 #29 — tinycss2 CSS foundation)
- The in-repo CSS tokenizer/parser, span splicer, escape/serialization helpers and regex URL discovery are removed. `tinycss2==1.4.0` (Python >=3.8, so the Python 3.9 floor is unchanged) is the only production CSS syntax parser; `webencodings==0.6.1` is its declared runtime dependency. `requirements.txt` and `requirements.lock.txt` are updated.
- CSS references are discovered and rewritten through tinycss2's component-value tree (URLToken, `url()` function blocks, quoted/unquoted/escaped values, `@font-face src`, nested at-rules and `@import`) and serialized by tinycss2. A stylesheet with no findings is returned byte-identically; unsafe declarations/rules are dropped from the parsed tree, malformed tails are truncated or dropped, and bounded base64 data URLs/internal fragments remain allowed. The final validator uses the same parser/policy and fails closed on malformed or uninspectable CSS.

### Added (review13 #30 — styling blobs, associations, cascade and refresh)
- `resources` remains the SHA-256 content-addressed blob pool; `post_resources`/`pending_post_resources` gain additive per-usage metadata (`position`, `media`, `disabled`, `rel`, `alternate`, `base_url`, `source_stylesheet`, `import_position`, `source_type`, `captured_at`, `charset`). `posts` gains `styling_fingerprint`, `styling_checked_at` and `styling_error`. The schema version stays `"2"`; migration is transactional, idempotent, read-only-safe and preserves old rows.
- Capture now records `document.styleSheets` document order, owner-node source type, `media`, disabled/alternate state, final URLs and import relations, and the builder links sheets in that order (preserving `media`, skipping disabled/alternate) instead of using network completion order. Inline `<style>` bodies are stored as positioned stylesheet associations; `@import` keeps its URL position plus `layer()`/`supports()`/media conditions and is rewritten to a packaged local member.
- Styling state gets a deterministic fingerprint separate from the post HTML fingerprint. CSS-only changes invalidate the EPUB; failed/unrequested captures (`None`) preserve previous associations; a confirmed empty capture (`[]`) clears them; identical refreshes do not create duplicates or advance generation. Builds package per `(content hash, base URL)` transformed output, so identical CSS from different source URLs keeps independent relative dependencies.

### Added (review13 #31 — EPUB styling packaging and actual-ZIP validation)
- Captured/inline stylesheets are attached with EbookLib's chapter API (head links), never by appending raw `<link>` elements into `chapter.content`. All packaged CSS and imports are manifest items; relative image/font references resolve from `styles/`.
- The final validator inspects the actual ZIP: stylesheet links must be in `<head>`, resolve to packaged `.css` members present in the OPF manifest; local `url()`/`@import`/`@font-face`/image/font targets must exist in the ZIP and manifest; malformed CSS cannot bypass. Ordinary external article `<a>` links remain allowed.

### Changed (review13 #32 — operational fixes)
- The reclaim pass waits (default `LJ_CLAIM_WAIT_SECONDS=900`, poll 2–5 s) for a live neighbouring claim instead of recording a false failure; timeout/dead owner still fails honestly. Log filenames include PID plus a collision-safe suffix and log lines carry the PID. Tombstones are bounded by a deterministic newest-N trim and equal-second writes survive a tombstone tie. Ghostscript/veraPDF calls in async paths now run via `asyncio.to_thread`, keeping the event loop responsive.

### Added (EPUB static validator, issue #28)
- `_validate_epub_book` now enforces a static self-containment policy for every `.xhtml`, `.html` and `.svg` member: active elements by local name (including namespaced SVG, forms, frames, portals, `bgsound`, `param` and SVG script hosts), `on*` handlers, `srcdoc`, `xml:base`, `meta` refresh, active `link rel` values, DOCTYPE constructs outside the standard W3C DTD identifiers and `xml-stylesheet`/`xml-model` processing instructions whose href does not resolve to a packaged member. Every URL-bearing attribute (`src`, `srcset`, `href`, `xlink:href`, `poster`, `data`, `action`, `formaction`, `background`, legacy image loaders and the rest of the policy vocabulary) must be an internal fragment, a bounded base64 data URI or a real packaged member; ordinary `a`/`area` hyperlinks keep the documented http(s)/mailto/relative allowance. SVG paint and safe SMIL animation are checked with the shared #27 CSS policy; SMIL that retargets a URL, paint, style or `on*` attribute is refused, benign geometry animation is allowed. Nested `srcdoc` is scanned before refusal with depth 3 and 200,000-node limits
- Container, OPF manifest/spine/nav and manifest href/itemref references are validated structurally: rootfile and manifest paths resolve inside the ZIP (percent-decoding and traversal rejected), manifest ids are unique, media types/properties are allowlisted, nav is an XHTML member, spine idrefs resolve and a present NCX `toc` is the NCX media type. Builder chapters run the same attribute/SMIL neutralizer before serialization, so ordinary posts remain valid; a stricter validation failure still preserves the previous book
- Limits: hand-built manifest-less OPF fixtures remain accepted as a documented compatibility carve-out; ordinary external hyperlinks are still allowed; NCX link targets and OPF metadata/guide links are outside the scanned content policy; XHTML well-formedness is not enforced (malformed markup yields a verdict, not an exception)

### Added (EPUB CSS-only resources, review12 #26)
- Captured CSS — linked stylesheets, their captured `@import`s, inline `<style>` bodies and `style` attributes of the captured page fragment — is now scanned for image references at the single capture drain point. Image responses are recorded metadata-only during page load; only a referenced response's body is read at the drain point (30 s timeout), validated against the supported image signatures (PNG/JPEG/GIF/WebP/BMP) and declared MIME, deduplicated by resolved URL and content SHA-256, and stored under the new content-addressed `resources` role `image` as `epub-data/images/<sha>.<ext>`. CSS-only images never enter `post_images`, so chapter image ordinals/alt text and the Markdown image ledger are unchanged. Per-post bounds are 32 CSS-only image references, 8 MiB of unique bytes, 32 MiB per image and 5 redirects; an unobserved image is `skipped` and is not fetched, a dropped Playwright body is `retryable_failed` with backoff, and a captured `@import` chain is expanded locally only (depth 8, 64 sources, cycles stopped). Stored HTML is never modified and no new dependency is added
- `build_year_epub` now rewrites safe `url()` and `@font-face src` references in captured and inline CSS to packaged relative members (`../images/<sha>.<ext>`, `../fonts/<sha>.<ext>`, or `images/<sha>.<ext>` in a chapter style attribute) with the existing span-preserving #27 rewriter, then sanitizes with member context; unmapped external/unresolved declarations are still removed. Captured stylesheets are packaged under `styles/<sha256(packaged text)>.css` (the raw-SHA name is kept when the text is unchanged), inline `<style>` CSS keeps the 16-hex `styles/<sha>.css` name and is linked after captured stylesheets, and a safe `style` attribute without mapped references stays byte-identical. Each packaged hash is added once. CSS-only images and rewritten inline stylesheet members count in `resources_embedded`; post `<img>` media stays in `images_embedded`. Stored HTML/content hash remain byte-identical, and #27 policy is unchanged (`@import` still removed; `image-set()`, `image()`, `cross-fade()` and `src()` still banned)
- A new `retry_pending_epub_resources` pass runs before generation decisions in normal (non-read-only) runs and re-downloads due `retryable_failed` resource rows of all three stylesheet/font/image roles with the pinned `_fetch_image` downloader by default (validated IP connect with the original TLS hostname, per-hop redirect/SSRF checks, 32 MiB hard read cap). It excludes `skipped`, `permanent` and `blocked` rows, re-validates each body against the per-role cap and signature/MIME rules, writes bytes atomically before flipping the row, and stops after `MAX_RESOURCE_RETRIES_PER_RUN = 200` fetches per run; a still-failed retry leaves the generation untouched

### Changed (EPUB CSS-only resources, review12 #26)
- `_visible_signature` now includes `downloaded` styling resource rows with a valid content-addressed member by role, content SHA-256, local member path, MIME type and normalized source/final URL, including CSS-only `image` rows and URL-to-member mappings. `retryable_failed`/`skipped` rows are invisible; a recovered image or changed mapping bumps the generation, while an unsuccessful retry stays generation-neutral
- The #27 pure discovery/rewriting layer now feeds the #26 capture/build pipeline; README documents the new image role, member rewriting and retry behavior. No schema, layout or dependency change: schema stays `"2"`, the pool file remains `epub-data/images/<sha>.<ext>`, and no new import is added

### Limitations (EPUB CSS-only resources, review12 #26)
- Capture remains browser-observed only: a CSS image the browser never requested is recorded `skipped` and is not fetched during capture; images outside the supported PNG/JPEG/GIF/WebP/BMP signatures (for example SVG or AVIF) are skipped. `image-set()` and the other resource-loading functions that bypass `url()` remain rejected by #27, so their string targets are not packaged; only `url()` tokens are discoverable. `@import` is never fetched: only captured imported sheets are expanded/linked, and it is still removed from packaged CSS
- A Playwright-dropped body is repaired only by the bounded local retry pass (due transient/suspect rows, at most 200 fetches per run); `skipped`, `permanent` and `blocked` rows are never retried. A raw stylesheet SHA change that sanitizes to identical packaged bytes may conservatively trigger one rebuild; the signature pins current-builder inputs, not a future output contract

### Changed (EPUB CSS tokenizer/parser, review12 #27)
- EPUB CSS handling now uses one shared, bounded, dependency-free in-repo tokenizer/parser and policy layer instead of a regex/string scanner. `_safe_epub_css`, `_epub_sanitize_style_attribute`, `_epub_css_declaration_is_safe`, `_epub_css_reference_problem` and final-book validation all consume the same parsed rules/at-rules/declarations, so ordinary valid CSS (`@media`, `@supports`, `@font-face`, safe `@keyframes`, `calc()`, safe `var()`, `unicode-range`, quoted strings, ordinary comments/whitespace and nested rules) is preserved byte-for-byte in packaged stylesheets (only unsafe constructs are removed; safe style-attribute declarations survive as before). Rejection stays fail-closed for escapes outside strings, resource-loading functions that bypass `url()` (including `image-set()`, `-webkit-image-set()`, `image()`, `cross-fade()`, `src()`), script constructs, unsafe `var()`/custom-property chains, unsafe comments and external/protocol-relative/`file:`/`ftp:`/unresolved references. Parsing is bounded (nesting 64, 500,000 tokens); malformed input is truncated or dropped, the sanitizer drops all `@import`, the validator accepts only `@import`s that resolve to a real local book member, and comment-only CSS still becomes empty. Pure/local reference discovery and span-based rewriting feed the #26 capture/rewrite pipeline (no fetching), and no new dependency (such as `tinycss2`) is added
- XHTML `<style>` handling is fail-closed: at most one outer CDATA wrapper is unwrapped; any remaining XML markup or character reference is rejected instead of interpreted, and a local `@import` inside `<style>` is always removed (packaged `.css` may retain a local import)
- EPUB sanitization now removes forbidden tags by local name (so namespaced `svg:script`/`svg:style` cannot bypass the exact-name lists) and serializes CDATA as escaped text; final validation rejects active elements by local name and scans namespaced `style` elements. Packaged stylesheet detection is case-insensitive, and captured `.css` with a BOM or mixed CDATA/HTML markers is rejected
- `<base>`/`xml:base` are removed during sanitization and rejected by validation, legacy active tags (`frame`, `frameset`, `applet`) are sanitized instead of failing the book, stylesheet links must point to a packaged `.css` member, and captured CSS still accepts CDO/CDC and marker literals inside comments/strings while rejecting HTML/XML markup outside them (including BOM-prefixed HTML) and mixed CDATA

### Fixed (post-review audit regressions)
- Pending-revision promotion now reads the pending html/fingerprint/captured flags and available columns inside the same `BEGIN IMMEDIATE` transaction as the swap and generation check. Previously a peer could commit a newer pending revision between the pre-transaction read and the write, leaving the main post with stale html/fingerprint paired with the newer pending images or resources; the regression test injects that peer commit immediately before `BEGIN IMMEDIATE`.
- The conservative CSS scanner and final EPUB validator now reject CSS backslash escapes outside quoted strings and resource-loading functions that bypass `url()` (`image-set()`, `-webkit-image-set()`, `cross-fade()`, `image()`, `src()`). Previously escape-obfuscated `url()`/`@import`, script tokens and `image-set("https://...")` survived sanitization and passed validation; safe declarations beside an offending declaration are still kept, while escapes inside ordinary quoted strings and local `url()` references remain valid
- Retrying a font resource whose `resources` pool row is missing now recreates that row with the font row's own role instead of hardcoding `stylesheet`
- Opening a database with an unsupported future schema version now refuses it before setting WAL or running DDL, so the database file and its schema are left untouched
- The final EPUB validator now rejects external/unsupported candidates in `<img srcset>` as well as `<img src>`, matching its documented `src[set]` coverage (the builder already stripped `srcset`)

### Fixed (EPUB generation bumps only on book-visible changes, review12 §4 #25)
- `meta['source_generation']` — the yearly EPUB store's rebuild trigger — now advances only when the BOOK output changes, not on every write. `upsert_post` and `promote_pending_revision` run their whole mutation inside one `BEGIN IMMEDIATE` write transaction, take a deterministic book-visible signature of the post before and after it (post url/year/title/date/html and its content hash, plus every image row's ordinal/status/content SHA-256/local media path and every resource row the builder actually packages — a `downloaded` stylesheet/font row by role, content SHA-256, local media path and media type) and bump only when the signature moved. An identical re-upsert, a metadata-only re-upsert (`image_records=None` preserving the stored rows; only `captured_at`, `fingerprint`, `last_checked_at`, `source_status`, `comment_count`/`comments_status`, or the per-row attempt counters, error strings, retry backoff timestamps, failure kinds, alt texts and consumer lists changing) and a still-failed image/resource retry therefore leave the counter — and the rebuild decision derived from it — exactly where it was, while a changed title/date/html (comments included), a changed image set/order/status/media, a newly packaged stylesheet/font, and a promotion whose visible state differs still bump. The comparison and the bump happen on the store's single connection inside that same transaction, so a concurrent writer can neither commit between the comparison and the mutation nor be compared through a second connection, and a failed/unavailable stylesheet or font row (packaged as nothing) compares equal to no row at all. The signature pins the CURRENT builder's inputs only: a future reader that renders an excluded column needs its own signature field, and no forward output contract is claimed. The fail-closed `_bump_source_generation` (#21) is unchanged — a book-visible write from corrupt metadata still aborts and rolls the mutation back, and a write that changes nothing book-visible no longer reads the generation at all

### Added (EPUB stylesheet/font capture and packaging, review12 #24 M4-M6)
- While a post page loads, the `text/css` and font responses it actually requests are recorded and stored beside it in `epub/<year>/epub-data/styles/<sha>.css` and `epub/<year>/epub-data/fonts/<sha>.<ext>`, deduplicated by SHA-256 (the same stylesheet loaded by many posts is one file). Schema stays at version `2`: `resources`, `post_resources` and `pending_post_resources` are created with `CREATE TABLE IF NOT EXISTS` on every `create=True` open, plus one guarded `posts.pending_resources_captured` column, exactly the `pending_post_images`/H5 precedent; a legacy or read-only store without them reads zero rows and still builds. Capture accepts HTTP(S) 200 only, refuses `file:`/`ftp:`/`data:`/`blob:`/`about:`/protocol-relative URLs, IP-literal and local hosts, userinfo and exotic ports, enforces the declared-vs-sniffed media type check and the per-post count/byte caps, and reads each body exactly once at a single drain point
- `build_year_epub` now embeds the captured resources: a stylesheet is packaged as `styles/<sha>.css` and a font as `fonts/<sha>.<ext>` (one EPUB item per content hash, shared by every post that captured the same bytes) and linked from its chapters with local `<link rel="stylesheet" href="styles/<sha>.css">` entries; the build report counts them in `resources_embedded`/`resources_unavailable`. Nothing is fetched while building — the book is assembled from stored bytes only — and no new dependency is added (no `tinycss2`)

### Limitations (EPUB stylesheet/font capture and packaging, review12 #24)
- Every captured row is re-verified at build time (readable, within the per-role size cap, SHA-256 matches, content check passes); a row that fails is counted as unavailable and embedded as nothing — no reference to it is published — and a downloaded row whose file is missing or corrupt fails the year before the previous book is replaced. The stored HTML is never modified by capture, promotion or packaging
- A captured stylesheet is sanitized before packaging by the same conservative, offset-preserving in-repo scanner used for inline CSS: `@import` is always removed, a declaration whose `url()` is external/protocol-relative/`file:`/`ftp:`/another scheme or otherwise unresolvable offline is removed as a whole (never `none`), as is any script-capable declaration, and anything the scanner cannot locate exactly is dropped rather than interpreted. A stylesheet that sanitizes to nothing is dropped. Declaration-level fidelity to the live page is not claimed
- **Images referenced only from CSS are not captured** (superseded by the #26 entries above): a CSS `url()` naming an image survives only when the same URL was also an `<img>` of that post, so CSS-only backgrounds, sprites and gradients are lost. **Fonts are best effort**: only fonts the page actually requested are packaged, and a `@font-face` whose `src` cannot be resolved to a packaged member keeps its `font-family` but loses its `src` (reader default font). Capture sees only the responses observed between opening the post page and reading its content, HTTP 200 only, within the per-post caps; a body Playwright already dropped is recorded as `retryable_failed`
- **There is no local retry/recovery for captured resources** (superseded by the #26 retry pass above). Recovering a failed stylesheet or font would require a pinned re-download of the URL, which is deferred (plan D4): a fresh capture of the post is the only repair path, so no unpinned fetch was added. Captured bodies only; the book stays self-contained and valid, it is not claimed to render like the page

### Fixed (EPUB media/SVG/CSS reference neutralization, review12 #24 M1)
- `_validate_epub_book` proves the final ZIP free of unsafe references in more places: besides images (`img`/`source` `src[set]`, SVG `image` `href`/`xlink:href`, `poster`) it now also scans media `video`/`audio` `src`, SVG `<use href|xlink:href>`, `style` attributes, embedded `<style>` bodies, linked stylesheet `href`s and every packaged `.css` member (`url()`, `@import`, `@font-face src`), plus unsafe hyperlink schemes in `a href` (`javascript:`, `data:`, `file:`, `ftp:`). Accepted references are internal fragments, bounded base64 `data:` URIs and relative paths that resolve to a real ZIP member of this book (`../` allowed only when the normalized target stays inside); dangling local references and escaping paths are refused. Ordinary `http(s)`/`mailto`/relative hyperlinks are still kept (they cannot be followed offline) and `@import`/CSS handling is plain string scanning, not a CSS parser
- A relative reference now resolves against the actual ZIP member list (`<post-id>.xhtml` + `../images/x.png`), so a chapter in a sub-directory can use `../` while a typo or an escaping `../../etc/passwd` fails the book
- `build_year_epub` neutralizes these references instead of failing the year: an external/unsafe `video`/`audio` `src` is removed while the element and its fallback text survive, an external SVG `<use href|xlink:href>` is dropped (internal `#fragment` `<use>` is kept), an unsafe `poster` becomes the in-book placeholder image (shared with unavailable images), and the CSS declaration carrying an unsafe `url()` leaves a `style` attribute while safe declarations such as `color:red` stay. Previously one embedded remote video poster failed the whole year book and remote `video`/`audio`/`<use>`/inline-CSS references were published into the book. Stored HTML is not modified and stylesheet capture/packaging (review12 M3) is not part of this change yet

### Added (incremental archiving, content refresh and failure recovery)
- Month ledger (checkpoint schema v2): per-month `known_posts`/`last_success`/`last_attempt` in `checkpoint.json`; discovery is append-only (a post deleted on LiveJournal is never pruned from the local archive), the year range is a run parameter rather than checkpoint identity, a failed month keeps previous data and is retried next run, a successful month is saved immediately, and empty months are remembered. V1 checkpoints are migrated once with a one-time `checkpoint.json.v1.bak` backup; a newer-than-supported schema (> 2) is rejected with an error instead of being migrated
- Discovery controls: `--refresh-months N` (default 2, `LJ_REFRESH_MONTHS`) re-fetches months within the last N months; `--rescan all|YYYY` (`LJ_RESCAN`) forces re-fetch — backdated posts in old months are found only via rescan
- Content refresh (off by default): `--refresh-posts-days N` (`LJ_REFRESH_POSTS_DAYS`, default 0 = off) reopens posts published within the window, `--refresh-posts-all` (`LJ_REFRESH_POSTS_ALL`) checks all posts in range; selection is by publication date, so recently edited old posts require `--refresh-posts-all`. Fingerprint comparison: unchanged posts only update `last_checked_at` (no rewrites, no EPUB rebuild), changed posts regenerate every enabled format, and HTTP 404/410 keeps existing artifacts while marking the source `unavailable`
- Per-format failure ledger in the checkpoint (`post_failures`): kinds `transient`/`permanent`/`blocked`/`suspect` with attempts, last error, and `next_retry_at` exponential backoff (cap 3600 s); a `Pending failures:` summary section (per-kind counts with per-format counters) is printed when failures remain, and the legacy `failed` list is kept in sync
- Archive-wide failure-only recovery: `--retry-failed-only` (`LJ_RETRY_FAILED_ONLY`) ignores the year range, fetches zero calendar pages, never opens fully-archived posts, regenerates failed PDF/PDF-A locally from stored HTML, retries EPUB/Markdown images without reopening the post (without re-downloading successful images), and rebuilds only affected yearly books. `--retry-permanent` also attempts permanent failures; not-yet-due/blocked/permanent-without-the-flag failures are reported but do not by themselves force exit 1. `--strict` (`LJ_STRICT`) is fail-fast in recovery (and stops a normal run after the first failed refresh check)
- Comments/login hardening: comments are extracted from the comments container independently of the entry and included in Markdown and EPUB (with `comment_count`); expansion only clicks in-container expanders and never follows navigating links; `--storage-state PATH` (`LJ_STORAGE_STATE`) persists the browser session (loaded if present, saved after login with best-effort `chmod 600` — the file contains secrets and must never be committed or logged); login waits for an authenticated selector and classifies captcha/login walls as blocked
- Markdown/EPUB content safety: `.md` files get YAML front matter (`title`, `date`, `time`, `url`, `post_id`, `tags`, `security`, `comment_count`, omitted when empty, JSON-quoted values); EPUB chapter HTML is sanitized (scripts, `iframe`/`form`/etc., `on*` handlers, `srcdoc`, `javascript:` URLs stripped) while the original HTML stays unchanged in the yearly database
- Atomic validated artifacts and manifest: generated files are written to a temp file, validated, then `os.replace`d (previous valid file preserved on failure) and recorded in the checkpoint artifact manifest (`sha256`, `source_fingerprint`, `generated_at`, `valid`; a hash mismatch is treated as missing). PDF output is structurally validated; PDF/A uses a full Ghostscript config with `LJ_GS_TIMEOUT` (default 300 s) and veraPDF validation when available (without veraPDF only structural validation — full compliance is not guaranteed); WARC files are a valid WARC 1.0 container with block/payload digests holding an HTML snapshot, not a replayable full network capture. Image downloads validate content signatures against the declared MIME type and reject HTML payloads
- Headless rule: `--no-headless` combined with PDF or PDF/A enabled is rejected with exit code 1 before browser launch (Playwright `page.pdf()` requires headless)
- Multi-process archiving into one archive directory: any number of processes (any, even overlapping, year ranges; same username — the owner guard still applies) may now run concurrently against a single archive directory instead of requiring a separate output directory per process
- Checkpoint saves are lock-protected and merged (`checkpoint.json.lock`, fail-closed): under an exclusive file lock the on-disk checkpoint is re-read and merged with the saving process's state, so parallel updates are not lost when `checkpoint.json` is rewritten as a whole; if the lock cannot be taken the save fails and the run aborts instead of writing unlocked
- Per-post and per-month process claims are OS advisory locks (`flock`) on stable `.claims/<post-hash>.lock` files (permanent, never deleted; the holder keeps the fd): process death releases the lock automatically, a process that finds a post locked skips it on the first pass (`Skipped (claimed by another process): N`) and retries it in a reclaim pass at the end of the run, and a post still busy then counts as failed (exit 1); read-only mode creates no claims or lock files
- Yearly EPUB SQLite stores now use `busy_timeout` (30 s) and WAL, so concurrent writers wait instead of failing with "database is locked"; `-wal`/`-shm` sidecar files next to `index.sqlite3` during parallel runs are normal. EPUB build temp files are unique per process, books are built from snapshot generations and published under a per-year lock

### Fixed (multiprocess hardening review)
- PDF validation tests are deterministic with or without optional `pypdf`: the test suite hides the optional deep-parse module by default (so structural-only results do not change when `pypdf` is installed), while deep-parse cases (valid, zero pages, parser/page errors) are exercised with a controlled fake `pypdf`; production PDF validation behavior is unchanged
- EPUB image references are URL-classified in the produced book: embedded `images/<sha>` resources, inline `data:` URLs and internal fragments survive, while http/https, protocol-relative, `ftp:`/`file:`/other-scheme and unresolved local image/source/poster/SVG references are replaced with the in-book placeholder (or removed), and `_validate_epub_book` re-checks the final ZIP so no external or filesystem reference remains; stored HTML is never modified
- EPUB generation metadata reads are fail-closed: missing rows in legacy archives still read as `0`, but a corrupt/unparseable `source_generation`/`published_generation` value raises an explicit error, SQLite read errors propagate, and a read error fails the year build or the read-only consistency check instead of comparing equal to `0`
- EPUB generation increments are fail-closed on corrupt metadata: `_bump_source_generation` derives the new value from the same strict read instead of the previous SQL `CAST(value AS INTEGER)` (which silently coerced a corrupt `source_generation` back to `0` and faked an unchanged book), so a corrupt or SQLite-failing generation raises `ValueError`/`sqlite3.Error` inside the caller's transaction and the post/image mutations roll back with it — no post, image, counter or book survives a bump attempted from corrupt state, while retry-only image updates and unrelated metadata writes still do not bump the generation
- EPUB publication is serialised against concurrent SQLite writers: the source generation is re-read inside one `BEGIN IMMEDIATE` transaction on the writable yearly store and `published_generation` is written in the same transaction as `os.replace`, so no writer can commit between the check and the mark; a moved source discards the temp book and restarts from a fresh snapshot, and a rollback or fault after `os.replace` but before commit leaves `published_generation < source_generation`, never reports SUCCESS, and is recovered by the next build
- Forked children no longer inherit per-post claim ownership: where
  `os.register_at_fork` is available, the child closes inherited claim
  descriptors without `LOCK_UN` and starts with an empty registry that adopts
  the child PID; a defensive PID check discards inherited entries on platforms
  without the hook. A child's cleanup can no longer release or fake the
  parent's flock, and a parent exit is not held open by a living forked child;
  separate `spawn`/`subprocess` processes and single-process behavior are
  unchanged, and claims remain single-machine/local-FS only. New real-fork
  tests in `tests/test_review11_fork_claims.py` cover the child-busy case, child
  cleanup, parent exit with a living grandchild, child-owned claims and repeated
  fork/acquire/release cycles without fd leaks
- Claims now use `flock` on stable `.claims/<post-hash>.lock` files instead of the pid-file lease scheme: no staleness window and no handover race, process death (crash/kill included) releases the lock automatically, lock files are never deleted, and leftover legacy `.claim` files are cleaned up at startup
- The checkpoint lock is fail-closed: if `checkpoint.json.lock` cannot be locked, the save raises and the run aborts (exit 1) instead of proceeding to write without the lock
- EPUB yearly publishing is generation-consistent: the yearly DB meta tracks `source_generation`/`published_generation` (bumped in the same transactions as content changes), builds read one snapshot, and publication happens under a per-year publish lock only if the generation has not moved — after a crash between replace and mark, the next build re-validates the book and re-marks the generation
- Checkpoint merge tombstones (cleared failures, format failures and pending revisions, with timestamps) are persisted in `checkpoint.json`, so a stale peer saving later cannot resurrect a failure another process already cleared
- The archive owner is claimed atomically at startup under the checkpoint lock (re-read under the lock, persisted immediately): two fresh processes with different usernames racing one directory — the first init wins and the second is refused before downloading
- The yearly SQLite v1->v2 migration runs its column check and ALTERs inside one `BEGIN IMMEDIATE` transaction, so concurrent creators serialize on the write lock instead of racing duplicate-column errors
- Skipped-post reclaim pass: posts found claimed by a peer are retried once at the end of the run (and at the end of recovery); a post still busy then counts as failed with exit 1 instead of being silently skipped
- Added real multiprocess spawn tests (`tests/test_multiprocess_spawn.py`): genuine child interpreters race claims (exactly one winner, crash recovery), checkpoint saves (union on disk, fail-closed lock), concurrent SQLite writes, the v1->v2 migration, EPUB publishing and owner init behind a start gate, with joins/timeouts so children can never hang the suite

### Fixed (browser egress)
- Chromium egress policy now also intercepts WebSocket connections:
  `BrowserContext.route_web_socket("**/*", ...)` rejects every `ws://` and
  `wss://` connection with close code 1008 and never calls
  `connect_to_server`, so no page can open a WebSocket regardless of target
  (public, private, loopback, link-local or localhost). The HTTP handler's
  `ws://`/`wss://` scheme rejection is kept as defense in depth
- Egress policy installation is fail-closed: it requires both `route` and
  `route_web_socket`, registers both handlers, and reports success only when
  both registrations succeed. On failure `run()` closes the context/browser
  and returns exit code 1 before any page, navigation or login, while
  `_RecoveryBrowser.ensure_context()` discards the context and raises
  `RuntimeError` — an unprotected browser is never used
- Both Chromium contexts use `new_context(service_workers="block")` so Service
  Workers cannot bypass route interception; the policy is installed before
  any page is created
- `requirements.txt` minimum Playwright raised to `>=1.48.0` (was
  `>=1.40.0`) for `route_web_socket()`; `requirements.lock.txt` already pins
  1.60/1.66
- Docs state the WebSocket rejection, blocked Service Workers, unchanged HTTP
  scheme/IP restrictions and the remaining hostname-only DNS-rebinding TOCTOU
  limit (no IP pinning claim)

### Tested (optional real-pypdf integration)
- PDF validation can be tested against the real parser in a dedicated optional environment: `requirements-test-pdf.txt` pins `pypdf==6.21.4` (the last release still supporting the Python ≥ 3.9 floor — pypdf 7.x requires ≥ 3.10), and `tests/test_review12_pdf_real.py` re-reads `tests/fixtures/minimal_one_page.pdf` (a minimal but genuine one-page PDF 1.4 document with catalog, page tree, content stream, font, xref and trailer) and runs `validate_pdf_bytes()` on it: a real one-page file is accepted, malformed bytes that pass the superficial structural checks are rejected, a genuine zero-page PDF is rejected, and a parser exception is reported as invalid. That file un-hides the real module only for its own tests and restores the hidden placeholder afterwards; when the optional environment is absent every test in it is skipped with a reason naming `requirements-test-pdf.txt` (the availability probe inspects the interpreter's path, not the conftest placeholder, so an intentionally installed environment is never skipped silently). The default offline suite keeps `pypdf` hidden and remains deterministic, and production PDF validation behavior is unchanged

### Tested (cross-format regression)
- `tests/test_review12_cross_format.py` pins the already-implemented cross-format behavior with an offline, deterministic suite (no network, no Chromium, no LiveJournal; a controlled fake Playwright page, a frozen capture time where relevant, and faked Ghostscript/veraPDF lookup and subprocess calls, so results never depend on what the machine has installed). PDF: the committed artifact is the real minimal PDF 1.4 fixture bytes (`tests/fixtures/minimal_one_page.pdf`) the fake page produced, the manifest `sha256`/`source_fingerprint` match the final file, a failed `page.pdf` keeps the previous valid PDF and does not advance the manifest fingerprint, a corrupt existing PDF is detected by the local preflight and regenerated, and structurally invalid bytes are never published. PDF/A: every failure mode (Ghostscript missing, non-zero exit, timeout, invalid output, veraPDF rejection) publishes no invalid file and leaves the previously valid PDF/A and its manifest entry untouched, and the manifest records only `validated`/`unverified` (never `invalid`). Markdown: front matter edge cases (quoting, colons, Unicode, omission, `comment_count: 0` versus unavailable), body + comments rendering, image link paths, failed-image behavior (exactly one remote link, no local file, still recoverable), and a failed write preserving the previous Markdown. WARC: an independent parser checks record order, required headers, `Content-Length`, the HTTP wrapper, `urn:uuid:` record IDs and both digests recomputed independently, plus UTF-8 payload fidelity, corrupt files detected and regenerated, a failing/invalid writer preserving the previous WARC, and legacy-named files migrated rather than rewritten. Cross-format: one capture yields coherent PDF/MD/WARC outputs with matching title/date/comment counts, the captured HTML is not mutated per format (the WARC snapshot and the stored source keep their own forms), one format failing leaves the others intact, and the stored/refresh fingerprint is not advanced past a successful commit. Production behavior is unchanged and no new dependency is introduced (the suite also asserts the default import set)

### Changed
- `urllib3` lower bound widened to `>=2.0.0,<3.0.0` (was `>=2.8.0`): urllib3 2.8 requires Python >= 3.10, which made `requirements.txt` unsatisfiable on Python 3.9. Verified on CPython 3.9.25 (resolver picks urllib3 2.6.3): full test suite passes; the two real-Chromium tests skip in that environment (bundled browser driver mismatch)
- Docs accuracy: README network wording now states the tool connects to LiveJournal for pages/login/calendar and to image hosts for post images (with SSRF protections); permanent-failure wording notes normal runs skip permanently-gone posts as `Permanent gaps`; cron examples create `logs/` first (`mkdir -p logs`) so the shell redirection works on first run; removed the stale "without a public remote" clause
- Docs (#11): backward compatibility for pre-`877ce26` legacy URL-less
  EPUB entries is not supported (no identity-unification migration
  will be built); README recommends deleting the old archive data
  (`checkpoint.json`, `epub/` databases) and re-downloading
- Docs (#12): sequential image downloads are deliberate (one at a
  time, fresh connection per request, server politeness); bounded
  concurrency/connection pooling were considered and rejected, and
  download speed is explicitly not a goal
- Docs: README banner (EN/RU) now states prominently at the top that
  speed is not a goal and archiving a large year range may take days;
  several processes may run in parallel into the same archive directory
  (per-post claims, locked merged checkpoint saves — see Added above)
- Hygiene: `lj_archiver.py` is pyflakes-clean (unused locals `url`/`title`/`success_count` removed, no behavior change); `pyflakes` added to `requirements-dev.txt`
- Added `requirements.lock.txt`: universal uv lock targeting the Python 3.9 floor (urllib3 2.6.3 on <3.10, 2.8.0 on >=3.10) for reproducible installs; `requirements.txt` remains the minimum-version source of truth

### Fixed (external review pass)
- Pinned image responses are now explicitly closed (`resp.close()` before pool/manager teardown) on success, error-status, oversize, and stream-error paths; `urllib3` is bounded to `>=2.8.0,<3.0.0`; HTTPS proxies get an explicit default `proxy_ssl_context`. Real loopback TLS/CONNECT integration tests added (pinned direct + pinned-IP CONNECT proxy, wrong-hostname refusal)
- Yearly EPUB builds now include every valid stored post of the year (union of the checkpoint post list and the yearly DB), so previously archived posts survive a recollection that no longer lists them; an expected post that is missing/corrupt still fails that year's build
- Image dedup by SHA-256 is canonical by content: the stored filename extension comes from the bytes' magic numbers (or the existing images row), so the same bytes served as .jpg and .png resolve to one media file in every chapter; a same-size corrupt media file is now detected by hash and rewritten
- Image downloads are hardened: streaming with a 32MB cap, non-public (private/reserved/loopback/link-local/CGNAT and any non-global) resolved addresses refused, manual redirect following (<=5 hops, each hop validated), http/https only
- Image connections are pinned to validated IPs by default (`LJ_IMAGE_PROXY=auto`): direct mode connects TCP to the checked IP with TLS SNI/certificate verification and Host from the original hostname; when a proxy is configured, the proxy CONNECTs to the validated IP literal and TLS runs inside the tunnel (pinned-proxy, no silent bypass of `HTTP(S)_PROXY`, `NO_PROXY` honored). `LJ_IMAGE_PROXY=direct` explicitly consents to ignoring proxy env; `system` keeps the legacy hostname-based path with its documented DNS-rebinding TOCTOU residual. No fallback from pinned modes to unpinned hostname fetching
- Unavailable images now render as an in-book placeholder in EPUB chapters instead of external remote references (Markdown keeps the original reference)
- Read-only mode with a suitable collected checkpoint now verifies everything locally without launching a browser, logging in, or collecting; an unsuitable checkpoint (empty posts or meta mismatch) fails before any browser launch. Yearly book files are structurally validated (zip/mimetype/container/opf/nav/expected chapters), not merely checked for existence
- Preflight completeness for PDF/PDF-A now requires the `%PDF-` header; WARC files must parse as records with matching Content-Lengths (previously any non-empty file counted)
- Yearly DB schema version is now checked on open: a newer-than-supported schema is refused with an explanation instead of being silently misread
- Fixed double-counting of EPUB image counters when a year's SQLite counters errored during summary aggregation


### Fixed (no future months in collection)
- Post collection no longer visits future months: the effective end is clamped to the current month (inclusive) whatever end year is configured, instead of loading hundreds of not-yet-existing calendar pages from the default end year 2100 downwards (which also risked aborting the whole collection on an HTTP error from a future month). A range lying entirely in the future collects nothing without error

### Fixed (filename collisions)
- Per-post filenames now end with the numeric LiveJournal post ID from the post URL (`{date}_{time}.{title}.{post_id}.{ext}`), so posts sharing a date, minute-precision time and sanitized title can no longer overwrite each other's PDF/PDF-A/Markdown/WARC files. Posts whose URL carries no ID keep the plain name, getting a synthetic `.n1`/`.n2` suffix (letter-prefixed, never confusable with a real ID) only when another ID-less post would collide on the same legacy name; collision grouping is filesystem-safe (NFC + casefold)
- Existing archives are migrated automatically on the next normal run: legacy-named files are renamed to the ID-suffixed names (Markdown `images/` folders moved and links inside `.md` files fixed), without re-downloading when the checkpoint already marks posts done; read-only mode accepts legacy names and renames nothing. Files already overwritten by a past collision cannot be recovered by renaming (delete the suspect file and re-run to regenerate it)
- Running with a `--username` different from the owner recorded in the output directory's `checkpoint.json` now exits 1 with an explanation instead of switching the archive to the new user in place (one output directory per journal; a legacy checkpoint without a recorded owner adopts the current username). Username comparison is canonical (case and `_` vs `-` variants match)

### Fixed
- `sanitize_filename`: empty/untitled titles now fall back to `untitled`; leading/trailing dots trimmed, long titles truncated
- Calendar parsing: each post link now keeps its own time (previously `parts.index()` attributed a duplicate link's time to the wrong post); page navigation timeout is now 30s (`LJ_PAGE_TIMEOUT`) instead of 1500ms
- Checkpoint: atomic writes (temp file + `os.replace`); records username + year range and resets the cached post list if they change; deduplication via `add_unique`
- CLI flags are now toggleable (`--pdf`/`--no-pdf`, `--md`/`--no-md`, `--epub`/`--no-epub`, `--warc`/`--no-warc`, `--pdfa`/`--no-pdfa`, `--read-only`/`--no-read-only`, `--headless`/`--no-headless`, `--verbose`/`--no-verbose`); env vars still set the defaults
- PDF/A is marked done only when conversion succeeds; EPUB data is collected even without Markdown (no duplicate yearly-DB entries); a post is removed from `failed` only when every requested format succeeded
- Comments: single multi-pass `expand_comments` (duplicate definition removed) and `retry_async` wired into post navigation
- Images: downloads are async (`asyncio.to_thread`) instead of blocking the event loop; protocol-relative (`//host/...`) URLs are normalized to https
- EPUB: title/date are HTML-escaped, language auto-detected (`ru` if Cyrillic, else `en`), per-post image filenames no longer collide
- WARC: writes real WARC 1.0 records (`warcinfo` + `response`) instead of raw HTML; `WARC-Date` is now the capture time, not the post date
- Deferred minors: `sanitize_filename` also caps UTF-8 byte length (200B); directories are created lazily (epub-only runs no longer create `md/` image dirs); login/post navigation uses `LJ_PAGE_TIMEOUT` everywhere; checkpoint saves use a unique temp file with `fsync` (file + directory)
- URL/day normalization: relative and protocol-relative hrefs resolve against livejournal.com / https; invalid calendar days (e.g. Feb 31) fall back to day 01; `expand_comments` no longer re-clicks the same element across passes; `--help` lists all `LJ_*` env vars

### Fixed (final review pass)
- EPUB: chapter image `src`s are rewritten to the stored media paths inside the book — images were previously broken in every EPUB
- PDF/A: conversion is retried on later runs when the PDF already exists; `--pdfa` implies generating the source PDF
- Checkpoint: username/year-range change retains per-post done-lists (only the cached post list is refreshed; yearly EPUB books are built for the requested range); type-corrupt checkpoint JSON is normalized instead of crashing startup
- Partial format failures: a post with any unsatisfied requested format is reported as failed (non-zero exit) instead of success; EPUB creation failure also yields a non-zero exit code
- Markdown: image links now point to `./<base>/images/...`, resolving relative to the `.md` file
- Calendar: multiline titles are kept (DOTALL matching); untimed links get `00:00` instead of stealing the previous post's time
- Images are not re-downloaded on reruns where Markdown and EPUB data are already complete

### Fixed (second review pass)
- Calendar collection: month navigation is retried (`MAX_RETRIES`); if a month still fails, collection aborts with an error and exit code 1 instead of silently saving a partial post list as complete
- EPUB/checkpoint: changing the username discards un-migrated legacy EPUB refs from the checkpoint (done-lists are kept); EPUB books are built per requested year from the yearly stores
- `--read-only` now verifies the requested files exist on disk (missing → failure, exit 1); in normal mode a format counts as done only when listed in the checkpoint AND its file exists, so manually deleted files are regenerated
- Checkpoint save errors now propagate and fail the run (exit 1) instead of being swallowed while reporting success
- Output directory is created with `parents=True` (nested nonexistent paths work)
- Calendar titles: HTML entities are decoded (`&amp;` → `&`) in `parse_month_page`
- Documented intended behavior: posts with undownloadable images are archived partially and marked done; deleting the `.md` file forces a re-download on the next run

### Fixed (third review pass)
- Calendar collection: an HTTP error status (4xx/5xx) returned by `page.goto()` is treated as a failed month (retried, then collection fails) instead of being parsed as an empty month — Playwright does not raise on HTTP errors
- Read-only EPUB check now also requires the yearly book file (`epub/<year>/<username>.<year>.epub`) to exist and structurally validate, not only a yearly-DB entry
- EPUB: a requested year with no entries produces no book, and a failed year build preserves the previous valid book instead of replacing it
- Docs: known trade-offs (collection restart after a failed month, legacy EPUB ref reset on username change/legacy checkpoints, Markdown `images/` existence requirement, checkpoint save failures aborting the run) documented in README.md and README.ru.md

### Fixed (fourth review pass)
- EPUB: empty years produce no book file at all (there is no stale all-years book that could be mistaken for a current one)
- Calendar collection reuses `retry_async` (with a year/month label in retry logs) instead of a duplicated backoff loop; `collect_posts` docstring documents the `RuntimeError` on incomplete collection
- Style: long lines added by the review passes wrapped to the PEP 8 limit

### Fixed (review7 pass)
- Browser lifecycle: the Playwright browser/driver stays open across the whole post-processing stage in `run()` instead of being torn down between collection and processing
- Pending source revisions: when a content refresh captures a changed post but regeneration of the enabled formats only partially succeeds, the new revision is stored as pending (with its fingerprint) and promoted only once every enabled format is complete for it; failure-only recovery can complete and promote it locally from the stored HTML
- Month collection retry backoff, deduplication of known posts by identity, and rejection of an empty format selection (no formats enabled) instead of silently archiving nothing
- Comments completeness is persisted (`comments_status` in the yearly DB); read-only verification is truly local — no browser launch and no file creation, with an unsuitable checkpoint failing before any browser start — and yearly EPUB image counters in the read-only summary come from the yearly DB
- PDF/A validation level is now recorded in the artifact manifest (`validation`: `validated` when veraPDF passed, `unverified` when only structural validation ran because veraPDF is absent; legacy entries without a level count as unverified) and the final summary splits PDF/A into validated/unverified counts whenever any are unverified — unverified still counts as complete and does not by itself fail the run, but is not a compliance guarantee. PDF validation additionally deep-parses with the optional `pypdf` package when it is importable (`pypdf` is not a required dependency)

### Fixed (reviews 8.1/8.2 pass)
- Pending source revisions now carry their structured image records, so promotion never pairs new HTML with old images; EPUB-source store failures gate pending promotion instead of being silently logged
- Historical failed months become due again after their retry backoff; calendar posts carry `post_id` and post identity is canonical across key forms (merge/migration no longer split one post into two)
- Comment images go through the same embed/fingerprint/image-ledger pipeline as entry images, the page title is part of the capture fingerprint, and image retries are decoupled from a gone (`source_gone`) source
- PDF/WARC-only runs (EPUB and Markdown both disabled, so no yearly DB pending is available) now hold a partially failed refresh-changed capture as a checkpoint pending revision (`pending_revisions` in `checkpoint.json`, stored fingerprint falling back to the artifact manifest); `--retry-failed-only` completes it locally from the stored HTML with zero LiveJournal visits and promotes it once every enabled format matches the pending fingerprint
- New opt-in `--strict-comments` (`LJ_STRICT_COMMENTS`): posts with partial comments (`comments_status=partial`) then fail the exit code (formats still archived, preflight skipping unchanged); off by default
- PDF/A conversion passes a found `PDFA_def.ps` (via `LJ_GS_LIBDIR` or the default Ghostscript share dirs) to Ghostscript as an extra input before the PDF, best-effort; absent means conversion is unchanged, and `-dPDFACompatibilityPolicy=1` is kept
- Module-level numeric env vars (`LJ_START_YEAR`, `LJ_END_YEAR`, `LJ_RATE_LIMIT`, pauses/timeouts, retry counts) no longer crash import on invalid values: they fall back to the documented default with a warning

### Changed
- EPUB storage redesigned per year on SQLite: post HTML/metadata live in `epub/<year>/epub-data/index.sqlite3`, images are binary files under `epub/<year>/epub-data/images/` deduplicated by SHA-256, and books are built per year at `epub/<year>/<username>.<year>.epub` (monthly TOC, atomic replace, previous book preserved on failure). No root `epub-data/` JSON files and no single all-years EPUB are produced any more; legacy JSON/inline entries are migrated into the yearly stores on the first normal run (originals and the old global book left untouched; no downgrade compatibility)
- Local preflight before opening a browser page: fully archived posts are verified on disk (files plus, for EPUB, the yearly DB entry and media hashes) and reused with zero page creation; a PDF/A-only gap is converted locally from the existing PDF. Checkpoint listings alone never count as complete (zero-byte or structurally invalid artifacts count as missing)
- Per-format final statistics: total/complete/created/reused/failed per enabled format, EPUB source-entry and per-year book blocks reported separately, image counters (downloaded/unavailable/retryable); exit code is non-zero when any requested format is incomplete or any yearly book build fails. Disabled formats are not shown; a PDF generated only as a PDF/A dependency is not reported as a requested PDF
- Image downloads retry temporary failures (connection/timeout, HTTP 408/425/429/5xx, honoring `Retry-After`, bounded backoff); 404/410 are not retried within the same run. Temporarily failed images are persisted in the yearly DB and retried locally on later runs without revisiting the post; unavailable images are shown via an in-book placeholder in EPUB (original reference kept in Markdown) and counted separately
- Console logging goes through `tqdm.write` to stderr (log lines no longer corrupt progress bars); collecting/processing/EPUB-building stages use independent progress bars
- Checkpoint saves during the post loop are now periodic (every 10 posts) plus a final save, instead of a full serialization after every post; a crash between saves may redo up to 9 posts (EPUB sources are written to the yearly DBs immediately and are not lost)
- Docs: separate Linux/macOS and Windows PowerShell instructions (activation, test commands); cron/Task Scheduler examples now call the venv interpreter; dependencies described as minimum versions (`>=`), not pinned; examples no longer pass `--password` on the command line (use `LJ_PASSWORD`/`.env`)
- License changed from MIT to GNU AGPL-3.0-or-later (see LICENSE; SPDX identifier added to `lj_archiver.py` header)
- Minimum Python version documented as 3.9 (was 3.10): the code uses no 3.10-only features; the floor is set by `argparse.BooleanOptionalAction`

### Planned
- Archive compression options
- Archive statistics and analytics
- Duplicate detection

## [1.0.0] - 2025-01-04

### Added
- Initial release of LiveJournal Archiver
- PDF export with browser-based rendering
- Markdown export with embedded images
- EPUB book generation with proper metadata and structure
- Optional WARC archive format
- Optional PDF/A conversion via Ghostscript
- Automatic comment expansion
- Checkpoint system for resumable archiving
- Comprehensive logging to files with separate error tracking
- Progress bar visualization with tqdm
- Read-only mode for archive verification
- Rate limiting to respect server resources
- Retry logic with exponential backoff
- Command-line interface with extensive options
- Environment variable configuration for all options
- Headless browser mode (enabled by default)
- Archive organization by year
- Human-readable filenames
- Error tracking and reporting
- Detailed documentation in English and Russian

### Features
- Asynchronous architecture with Playwright
- Automatic image downloading for Markdown and EPUB
- Multiple CSS selector support for content detection
- Configurable delays and timeouts
- Verbose logging mode for debugging
- Cross-platform support (Windows, macOS, Linux)
- Automatic Chromium download via Playwright

### Documentation
- Comprehensive README with examples
- Russian translation of README
- MIT License
- Example environment configuration
- Troubleshooting guide
- Changelog

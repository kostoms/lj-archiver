# Styling Blobs, Associations, Cascade and Refresh Plan (#30)

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop treating a stylesheet SHA as a usage identity. Keep binary blobs
separate from per-post/per-stylesheet associations, capture real document
cascade order/media/import state, and make styling refresh state explicit and
independent from the post-HTML fingerprint.

**Architecture:** `resources` stays the SHA-256 blob pool. Additive association
columns on `post_resources`/`pending_post_resources` carry source/final/base
URLs, position, media/rel/alternate/disabled, source stylesheet/import position
and capture status; `posts` carries a separate `styling_fingerprint` plus
checked/error metadata. Capture reads `document.styleSheets` metadata and the
response bodies from the same browser session; build transforms each
`(sha, base_url)` usage into independently rewritten CSS and deduplicates only
identical serialized output. The schema version remains `"2"` (additive).

### Task 1: Blob/association schema and migration
- [ ] Add `position/media/disabled/rel/alternate/base_url/
      source_stylesheet/import_position/source_type/captured_at/charset` to
      both association tables and styling state columns to `posts`.
- [ ] Migrate with the guarded `ALTER TABLE` loop inside `BEGIN IMMEDIATE`;
      skip absent legacy tables, never write on read-only opens; keep old rows.
- [ ] Tests: legacy DB columns added idempotently, read-only non-mutation,
      old archives still readable.

### Task 2: Document-order capture
- [ ] `_capture_document_stylesheets(page)` evaluates `document.styleSheets`
      (owner nodes, dynamic sheets, media/disabled/rel/title/imports).
- [ ] `_apply_stylesheet_metadata` reorders records by document position, stores
      inline `<style>` bodies as positioned stylesheet associations, and links
      imported captured sheets to their parent.
- [ ] Keep response-body capture independent of CSSOM; unobserved sheets do not
      fabricate bytes.
- [ ] Tests: reverse network/DOM order, media screen/print, inline style media,
      import parent/position, disabled/alternate, dynamic sheet metadata.

### Task 3: Refresh lifecycle and fingerprint
- [ ] `_styling_fingerprint` covers content/order/media/import graph/status but
      excludes retries/timestamps; HTML fingerprint stays separate.
- [ ] Drain on refresh even when no format is missing; capture failures pass
      `None` (preserve), confirmed empty passes `[]` (clear).
- [ ] CSS-only change invalidates EPUB; identical capture is generation-neutral.
- [ ] Tests: changed CSS/same HTML, failed capture preserves, empty clears,
      identical no duplicate, legacy baseline, offline rebuild.

### Task 4: Per-usage CSS variants
- [ ] Package captured CSS per `(source hash, base URL)`; resolve imports and
      relative image/font URLs against the correct final URL.
- [ ] Deduplicate only identical serialized packaged bytes.
- [ ] Tests: same CSS from two URLs with different relative dependencies;
      same final bytes share one member; no dependency lost.

### Verification
- [ ] Full offline suite and static checks; docs/manifests updated.

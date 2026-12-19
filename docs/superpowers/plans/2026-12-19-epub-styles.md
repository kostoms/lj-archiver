# EPUB Styling Packaging and Actual-ZIP Validation Plan (#31)

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Put stylesheet links in the XHTML head through EbookLib, manifest
every packaged CSS/import/resource, and validate the actual generated ZIP
independent of builder internals while preserving the existing publication and
crash-recovery protocol.

**Architecture:** `chapter.add_link(...)` writes head links in captured order,
with `media`; `book.add_item` adds every emitted CSS/image/font once. The build
packages imports recursively and rewrites local references from `styles/`.
`_validate_epub_book` reads ZIP members, OPF manifests and packaged CSS with the
shared tinycss2 policy. Generation signatures include the new association
order/media/import fields; publication remains snapshot → temp validate →
per-year lock → `BEGIN IMMEDIATE` → generation recheck → `os.replace` → mark.

### Task 1: Head links and manifest
- [ ] Replace raw `<link>` strings in `chapter.content` with
      `chapter.add_link(href=..., rel="stylesheet", type="text/css", media=...)`.
- [ ] Package top-level/imported CSS once; keep relative `url()`/`@import`
      references resolvable from `styles/`; skip disabled/alternate sheets.
- [ ] Tests: links only in head, order/media preserved, imports manifested,
      shared CSS/images/fonts packaged once, body `<link>` rejected.

### Task 2: Actual-ZIP validation
- [ ] Scan every XHTML/HTML/SVG and `.css` member; require stylesheet links in
      `<head>`, local `.css`, existing ZIP member and OPF manifest entry.
- [ ] Require every local CSS/`url()`/`@import`/`@font-face`/image/font target to
      exist and be manifested; fail closed on malformed CSS.
- [ ] Keep ordinary external `<a>` links allowed.
- [ ] Tests: validator accepts normal books, rejects body links, external/
      unresolved/missing-manifest references, malformed CSS.

### Task 3: Generation and crash recovery
- [ ] Include position/media/disabled/rel/alternate/base URL/import structure
      and styling fingerprint in the book-visible signature.
- [ ] Keep association writes in the post/resource transaction.
- [ ] Tests: CSS-only change bumps; operational metadata does not; crash after
      `os.replace` before commit leaves published < source; old book survives
      failed rebuild.

### Task 4: Integration fixture
- [ ] Offline store/build fixture with two external sheets, identical CSS from
      two URLs, relative images/fonts, nested imports, media screen/print,
      inline style/style attribute; capture metadata, stop sources, build offline,
      inspect XHTML/CSS/binaries/manifest and validate.
- [ ] Dedicated Playwright integration only when the local browser/deps exist;
      otherwise report honestly as unverified.

### Verification
- [ ] Full offline suite, `pytest --durations=30`, `py_compile`, `pyflakes`,
      `git diff --check`, `--help`, <=88 columns.

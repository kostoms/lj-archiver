# Review14 Assessment and Implementation Index

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans for each linked plan. Steps use checkbox
> (`- [ ]`) syntax for tracking. This file is the index and assessment;
> implement only the linked plan assigned to you.

**Goal:** Turn the review14 findings into a verified, dependency-honest
next cycle: remove `pypdf`, fix the three operational defects, add Forgejo
CI, normalise inert CSS at-rules, and add EPUB-safe SVG plus AVIF/BMP
handling without weakening any review11/12/13 guarantee.

**Architecture:** Eight small, independently reviewable changes. The
pypdf work changes PDF validation semantics; the operational work fixes
test collection, the 3.9 lock and claim waiting; CI proves those fixes on
every push; the CSS, SVG and AVIF/BMP plans extend the existing capture /
catalog / packaging pipeline instead of adding a second one.

**Tech Stack:** Python >= 3.9, current `lj_archiver.py` monolith,
`tinycss2==1.4.0`, `lxml` (already transitive through EbookLib; direct use
is declared), `Pillow>=11.3.0` (new mandatory dependency), offline pytest,
Forgejo Actions.

**Spec:** `/home/kostos/tmp/20261213.Задание_по_ЖЖ-архиверу-review14.md`
(the review14 attachment), plus the existing review11/12/13 plans in this
directory. This index is the assessment; each linked plan is the
executable spec for one issue.

## Baseline (verified at `1e41712`)

- `venv/bin/python -m pytest -q` -> `1430 passed, 6 skipped`; the six
  skips are the optional real-pypdf module.
- `PLAYWRIGHT_BROWSERS_PATH=/nonexistent ... --collect-only
  tests/test_review13_playwright_integration.py` -> collection **ERROR**
  (`pytest.skip` outside a test); this is the review14 defect.
- `requirements.lock.txt` contains `webencodings==0.6.1` with no marker;
  PyPI metadata for 0.6.1 is `Requires-Python >=3.10` (0.5.1 has no
  minimum), so the lock cannot install on the project's 3.9 floor.
- `validate_pdf_bytes()` rejects a valid one-page object-stream PDF
  produced by `mutool clean -gggg -Z -z` even though `pdfinfo` reports one
  page. `pypdf` is absent from `requirements.txt`; it only exists in
  `requirements-test-pdf.txt`, two test modules, the conftest hider and
  documentation.
- The review14 CSS corpus result is a **positive** finding: tinycss2
  handled 40,076 mutated inputs without exceptions and no active output
  survived. The remaining `@namespace url(...)` / `@charset` are inert
  output hygiene, not a sanitizer bypass.

## Assessment of review14 findings and proposals

| # | Review14 item | Verdict | Severity | Already covered? | Plan / issue |
|---|---|---|---|---|---|
| 1 | Playwright module-level skip breaks collection without Chromium | **Confirmed**. `pytest.skip()` at module scope is a collection error; it also launches a browser during import, so `--collect-only` is not offline. | P1 | No; introduced by review13 #31 | `2026-12-20-review14-operational-fixes.md`, R14-2 |
| 2 | `requirements.lock.txt` not installable on 3.9 | **Confirmed**. `webencodings==0.6.1` needs >=3.10; 0.5.1 is the 3.9-compatible line. | P1 | No; introduced by tinycss2 #29 | operational plan, R14-3 |
| 3 | Claim wait only starts for a live recorded PID | **Confirmed**. A held `flock` with an empty/stale diagnostic returns `busy` immediately; the reviewer's 4-process `[0,0,1,1]` result is plausible. The lock itself cannot be stale: the kernel drops it on fd close. | P1 | Review13 #32 attempted the wait but keyed it to the diagnostic PID | operational plan, R14-4 |
| 4 | CSS: 40k attack corpus clean; only inert `@namespace url()` / `@charset` remain | **Partly a defect**. No security bypass. `@charset` can become wrong after decode/re-encode to UTF-8; `@namespace` is inert but makes naive scanners flag `url(`. | P3 | tinycss2 #29 already removed the parser attack surface | `2026-12-20-review14-css-inert-atrules.md`, R14-6 |
| 5 | `pypdf` is not a dependency; remove it entirely | **Confirmed**. Optional deep parse adds a test-only manifest, conftest hider, skipped tests and docs. The real page check is regex-based and rejects valid object-stream PDFs. | P1 | None; review11 #20 / review12 #22 built the optional path | `2026-12-20-review14-pypdf-removal.md`, R14-1 |
| 6 | Keep `%PDF-`/`%%EOF`, optional `qpdf --check`/`pdfinfo` for pages | **Mostly valid, but `%PDF-`/`%%EOF` alone is weaker** than the reviewer implies. Atomic replace prevents publishing a partial file but does not prove the generator produced a complete PDF. Keep a structural page fallback and add the optional external check. | P1 | No | pypdf plan, R14-1 |
| 7 | SVG support via secure XML parse and allowlist | **Valid proposal**, larger than the 58-line prototype. `lxml` is transitive but must be declared; sanitization belongs at EPUB packaging so the raw archive/Markdown stays untouched. | P2 | The final validator already scans `.svg` members; image capture rejects all leading `<` | `2026-12-20-review14-svg-images.md`, R14-7 |
| 8 | AVIF recognition, original storage, EPUB conversion; Pillow mandatory | **Valid, with a version nuance**. AVIF is not an EPUB 3.3 core media type; EPUB 3.4 (CR, Dec 2026) adds it, but the project should target broad 3.3/reader compatibility. Pillow 11.3 is the last 3.9 release and the first with AVIF wheels; 12/13 need newer Python. | P2 | No; SVG/AVIF are documented unsupported | `2026-12-20-review14-avif-bmp.md`, R14-8 |
| 9 | CI on Forgejo, matrix 3.9/3.12, browser job | **Valid**. No CI exists today. It would have caught items 1-3 if the jobs collected without a browser, installed the lock on 3.9 and ran the full suite. | P2 | No | `2026-12-20-review14-forgejo-ci.md`, R14-5 |
| 10 | PID logs, bounded tombstones, async validators are good | **Confirmed positive**; no action. | — | Review13 #32 | — |
| 11 | 1426 tests on 3.12/3.9 | **Consistent** with the current 1430 passed / 6 skipped (the six are pypdf-only). Passing while a required optional env is skipped is not proof of the default dependency set. | — | — | — |
| 12 | Chromium AVIF behaviour unverified by reviewer | **Unverified by us too**; keep the real-browser AVIF smoke test opt-in. | P3 | — | AVIF plan |

### Assessment notes

- The "530 cases with `url()` outside `@namespace`" are the reviewer's
  corpus investigation, not 530 production failures: tinycss2 deliberately
  does not treat a namespace URI as a resource reference. Only the output
  hygiene in item 4 is actionable.
- No other review13 regression was found while re-reading the current
  code: PID log names, tombstone pruning and `asyncio.to_thread` validators
  match the review13 #32 description. The remaining defects are the three
  in item 1-3.
- The review's positive CSS corpus result (40,076 inputs, no exceptions,
  no network `url()`/`@import`/`expression()` on output) is consistent
  with the current tinycss2-only implementation; it does not justify
  loosening the existing policy.
- `pypdf` is genuinely absent from the runtime dependency set, so its
  removal is a test/maintenance simplification plus a validation fix, not
  a runtime install-size change. The real runtime weakness is the page
  regex (item 5/6).

## Incorrect or overbroad assumptions to correct in implementation

1. **Do not fix the Playwright issue with only `allow_module_level=True`.**
   That still launches Chromium during import and makes `--collect-only`
   host-dependent. Move the probe into a module fixture; at module scope
   only `pytest.importorskip("playwright.async_api")` is allowed (and only
   if the interpreter lacks the package).
2. **Do not treat `%PDF-` + `%%EOF` as sufficient on its own.** Keep an
   object-stream-aware page sanity check (`/Type /Page` or `/Count >= 1`,
   skipped when `/ObjStm` or `/XRef` means pages are compressed) and make
   the external check explicitly optional, not silently authoritative.
3. **"`flock` busy means alive" is true for the kernel lock, but the
   public API must keep its immediate default.** Only the reclaim pass
   opts into waiting; a bounded wait must apply to any held lock,
   regardless of the PID diagnostic.
4. **`lxml` is transitively installed but not a declared dependency.**
   Add it to `requirements.txt`/lock before importing it directly. Reject
   DOCTYPE/ENTITY text *and* configure `resolve_entities=False`,
   `no_network=True`, `load_dtd=False`, `huge_tree=False`.
5. **AVIF is not "never core" forever.** It is foreign in EPUB 3.3; EPUB
   3.4 adds it. Convert for compatibility, and document the version
   nuance rather than claiming the spec forbids it absolutely.
6. **BMP is already a known EPUB 3.3 core-media gap.** Adding AVIF without
   converting the existing BMP path would leave a validator issue in place;
   convert both through the same build-time helper.
7. **Dropping `@namespace` can change selector semantics.** Prefer
   serialising its URI in string form (`@namespace "uri";`) over wholesale
   deletion; always drop `@charset` after decoding.
8. **CI "would catch all three" only with the right steps.** Add an
   explicit no-browser collection step, a 3.9 lock install and the
   multiprocess/claim tests; do not add `upload-artifact@v4` (not assumed
   to work on this Forgejo instance).

## Proposed issues, dependencies and recommended order

| Issue | Title | Scope | Depends on |
|---|---|---|---|
| R14-1 | `[P1] Remove pypdf and make PDF validation dependency-free` | Structural PDF checks, object-stream fixture, optional `pdfinfo`/`qpdf`, delete optional env/tests/docs | — |
| R14-2 | `[P1] Make Playwright integration collect without Chromium` | Module fixture probe, no browser at import, no-browser collection regression | — |
| R14-3 | `[P1] Fix the Python 3.9 lock (webencodings marker)` | `requirements.lock.txt`, lock-install check | — |
| R14-4 | `[P1] Wait on any held post claim, not only a live recorded PID` | `acquire_post_claim`/async, diagnostics-only PID, stale/empty diagnostic tests | — |
| R14-5 | `[P2] Add Forgejo Actions CI for 3.9/3.12, lock, static checks and Chromium` | `.forgejo/workflows/ci.yml`, collection/lock/browser/static jobs | R14-1, R14-2, R14-3, R14-4 |
| R14-6 | `[P3] Drop @charset and stringify @namespace in packaged CSS` | CSS sanitizer/packaging, tests, docs | R14-1 (shared suite cleanliness) |
| R14-7 | `[P2] Support SVG image resources through a strict sanitizer` | lxml dependency, sniff/validate, allowlist neutralizer, EPUB packaging, tests | R14-6 |
| R14-8 | `[P2] Add AVIF recognition and EPUB-safe AVIF/BMP conversion` | Pillow dependency/lock, sniff/validate, build conversion, member remapping, fixtures | R14-7 (shared image-pipeline seam) |

**Recommended execution order:** R14-1 -> R14-2 -> R14-3 -> R14-4 ->
R14-5 -> R14-6 -> R14-7 -> R14-8. R14-2/3/4 are independent and may be
parallelised after R14-1, but one commit per issue keeps review and
rollback simple. Do not start R14-8 before R14-7's image-pipeline helper
is merged: both touch `_EPUB_IMAGE_MEMBER_EXTS`, `_sniff_image_ext`,
`_validate_image_content` and the build catalog.

### Proposed issue acceptance (summary)

- **R14-1:** valid object-stream PDF accepted; malformed/truncated PDFs
  rejected; no pypdf in runtime/tests/conftest/current docs; optional
  `pdfinfo`/`qpdf` path deterministic and documented; atomic publication
  unchanged.
- **R14-2:** `pytest --collect-only` completes with
  `PLAYWRIGHT_BROWSERS_PATH=/nonexistent`; the browser module skips
  cleanly; the real-browser run still passes.
- **R14-3:** `pip install -r requirements.lock.txt` and `pip check` pass
  on Python 3.9 and 3.12; markers select webencodings 0.5.1/0.6.1.
- **R14-4:** a held claim with an empty/dead-PID diagnostic is waited on
  (bounded), default `wait_seconds=0` still returns `busy` immediately,
  and waiting never records a failure.
- **R14-5:** Forgejo matrix 3.9/3.12, no-browser collection, lock install,
  full suite, Chromium job and static checks all run; no artifact upload.
- **R14-6:** packaged CSS has no `@charset`/`@namespace url(...)`;
  namespace selectors still work; external URL policy unchanged.
- **R14-7:** safe SVG accepted and sanitised for EPUB; HTML/XXE/DTD/entity,
  active elements and external references rejected/neutralised; raw
  archive bytes unchanged; final validator passes.
- **R14-8:** AVIF sniff/validate, raw storage for MD, EPUB PNG/JPEG
  conversion, BMP->PNG, first-frame-only animation, pixel cap/decode
  failure fail closed; final ZIP has no AVIF/BMP member.

## Verification matrix

Run from `/home/kostos/Projects/lj-archiver` with `venv/bin/python` unless
noted. The exact expected counts will move as tests are added; the
pass/fail semantics are fixed.

| Check | Command | Expected |
|---|---|---|
| Full offline suite | `venv/bin/python -m pytest -q` | 0 failed, 0 errors; skips only for documented unavailable optional environments (with Chromium installed, no skips after R14-1) |
| No-browser collection | `PLAYWRIGHT_BROWSERS_PATH=/nonexistent venv/bin/python -m pytest -q --collect-only` | collection completes, 0 errors; browser tests are collected but not run |
| No-browser browser module | `PLAYWRIGHT_BROWSERS_PATH=/nonexistent venv/bin/python -m pytest -q tests/test_review13_playwright_integration.py` | exit 0, tests skipped with a Chromium reason |
| Real browser integration | `venv/bin/python -m pytest -q tests/test_review13_playwright_integration.py` | pass when Chromium is installed |
| Lock on 3.9 | `podman run --rm -v "$PWD:/w" -w /w python:3.9-slim sh -c 'pip install -r requirements.lock.txt -r requirements-dev.txt && python -m pip check'` | success; `webencodings` resolves to 0.5.1 |
| Lock on 3.12 | same with `python:3.12-slim` | success; markers select 0.6.1 |
| PDF object stream | `venv/bin/python -m pytest -q tests/test_review14_pdf.py` | valid object-stream fixture accepted; malformed/zero-page-without-object-stream rejected |
| pypdf gone | `grep -R "pypdf" lj_archiver.py tests requirements*.txt README.md README.ru.md CONTRIBUTING.md` | no output; historical `CHANGELOG.md` and old plan files may retain history and must be explicitly excluded from this grep |
| CSS inert at-rules | `venv/bin/python -m pytest -q tests/test_review14_css_inert.py` | `@charset` gone, `@namespace url()` gone, string form/selector behaviour preserved |
| SVG security matrix | `venv/bin/python -m pytest -q tests/test_review14_svg.py` | each attack rejected/neutralised; benign SVG preserved; raw stored bytes unchanged |
| AVIF/BMP | `venv/bin/python -m pytest -q tests/test_review14_avif_bmp.py` | AVIF sniff/validate, alpha->PNG, no-alpha->JPEG, first frame, BMP->PNG, decode failure unavailable |
| Static | `venv/bin/python -m pyflakes lj_archiver.py` | clean |
| Compile | `venv/bin/python -m py_compile lj_archiver.py` | exit 0 |
| CLI | `venv/bin/python lj_archiver.py --help >/dev/null` | exit 0 |
| Whitespace | `git diff --check` | clean |
| Line length | added/modified production lines <= 88; e.g. `git diff -U0 -- lj_archiver.py \| awk '/^\+[^+]/ { if (length($0)-1 > 88) print }'` | no output; existing 23 lines above 88 are pre-existing and out of scope |
| Dependency audit | `venv/bin/python -m pytest -q tests/test_review12_cross_format.py::test_no_new_default_dependencies` | pass with the updated allowed set (`PIL`, `lxml`) |
| No secrets / no archive reads | review the diff; tests use tmp paths only | no `.env`, `archive*/` or credential access |

## Risks and unverified assumptions

- **PDF external checker host variance:** `pdfinfo`/`qpdf` are optional;
  when absent, PDF page validation is structural only. This must be stated
  in README, not hidden. Tests disable the external path by default so
  results do not depend on the host.
- **SVG sanitizer completeness:** an allowlist can drop benign SVG
  features; a missed element/attribute is a security regression. The
  validator is a second line of defence, and every attack needs its own
  test. Real e-reader rendering is not claimed.
- **AVIF wheel availability:** Pillow 11.3 wheels include AVIF on common
  platforms but not Windows ARM64/iOS. Conversion failure must mark the
  EPUB image unavailable (MD keeps the original), not publish a foreign
  resource. Real Chromium AVIF capture remains unverified until the
  optional browser smoke test runs.
- **CI runner assumptions:** the `docker` label, `node:20-bookworm` base,
  `actions/checkout@v4` and `uv` download are reviewed but not executed in
  this planning session. Pin image versions/digests when implementing.
- **Historical references:** old plans and CHANGELOG entries legitimately
  mention pypdf; do not rewrite history. Current runtime, tests, current
  docs and requirements must be clean.

## Linked plans

- `2026-12-20-review14-pypdf-removal.md`
- `2026-12-20-review14-operational-fixes.md`
- `2026-12-20-review14-forgejo-ci.md`
- `2026-12-20-review14-css-inert-atrules.md`
- `2026-12-20-review14-svg-images.md`
- `2026-12-20-review14-avif-bmp.md`

# Review11 fixes: fork claims, Chromium egress, EPUB consistency, metadata, images, PDF tests

**Date:** 2026-12-14
**Source:** external review `20261213.Задание_по_ЖЖ-архиверу-review11.md`
**Base:** `29f9184` (796 tests passing)
**Issues:** #15 (fork claims), #16 (Chromium WS/fail-closed), #17 (EPUB
BEGIN IMMEDIATE), #18 (generation metadata), #19 (image URLs), #20 (PDF
test determinism)

All six review findings were re-verified against `29f9184`; none are stale.
Work is split into six sequential milestones. Each milestone is implemented
test-first by one subagent, committed locally, then controller-verified
(full pytest + pyflakes + diff review) and pushed. The subagent never pushes.

## Common rules

- Preserve architecture, user-facing behavior and all existing tests.
- Do not weaken validation to make tests pass; fail closed on new errors.
- Offline tests only: `venv/bin/python -m pytest -q`.
- Added lines at most 88 characters; `venv/bin/python -m pyflakes lj_archiver.py`
  stays clean.
- Docs mirrored in `README.md`, `README.ru.md`, `CHANGELOG.md` where behavior
  or requirements change. No stronger guarantees than implemented.
- One commit per milestone, conventional message referencing the issue.
- Ledger append after each push:
  `.superpowers/sdd/2026-12-12-lj-archiver-fixes-tests/progress.md`.

## M1 — #15 Fork-safe claim ownership (P1)

Problem: `_OWN_CLAIMS` is inherited across `fork`; a child sees the parent's
claims as its own and can `LOCK_UN`/close the shared open file description.

Implementation:
- Track the PID that owns the process-local registry.
- `os.register_at_fork(after_in_child=...)` where available: close inherited
  descriptors without `LOCK_UN`, clear the registry, adopt the child PID.
- Defensive PID check on acquire/release/release-all; inherited entries are
  never treated as ours.
- Keep non-blocking exclusive `flock`, stable lock files never unlinked, and
  existing spawn/independent-process semantics.

Tests (real `multiprocessing.get_context("fork")`, no mocks; skip if fork is
unavailable): child gets `busy` on the parent's claim; child cleanup cannot
free the parent's claim (third process still busy; after parent release a new
process acquires); parent exits while a forked child lives, then a third
process acquires after inherited descriptors are closed; child can acquire a
different claim; repeated fork cycles leak no fds; existing spawn tests pass.

## M2 — #16 Chromium WebSocket egress and fail-closed install (P1)

Problem: `context.route("**/*")` does not intercept WebSocket connections;
`install_chromium_egress_policy()` returns False but both callers ignore it.

Implementation:
- Register a dedicated `context.route_web_socket(...)` handler that rejects
  every connection (close code 1008; never `connect_to_server`).
- Installer requires callable `route` and `route_web_socket`, registers HTTP
  and WS handlers, and returns True only when both registrations succeed.
- Both `_RecoveryBrowser.ensure_context()` and `run()` check the result; on
  failure close/discard the context and fail before any page, navigation or
  login. No fail-open path.
- `service_workers="block"` in both `new_context` calls.
- Raise minimum Playwright to `>=1.48.0` in `requirements.txt`; docs state the
  WebSocket rejection and the unchanged DNS-rebinding (hostname-only) limit.

Tests: unit matrix for ws/wss loopback/private/public and scheme edge cases;
HTTP and WS registration failures abort startup; both init paths install both
handlers; no login/navigation after failure; `service_workers="block"`
asserted; real Chromium integration test (skipped when executable/library is
unavailable) proves a page WebSocket is intercepted. Update existing
FakeContext helpers with no-op async `route`/`route_web_socket`.

## M3 — #17 EPUB publication under BEGIN IMMEDIATE (P2)

Problem: the generation recheck and `published_generation` update are not
serialized against SQLite writers, so a writer may commit between them.

Implementation:
- Keep the per-year publication flock and build outside any write transaction.
- After acquiring the lock, open `BEGIN IMMEDIATE` on the writable store
  connection, re-read `source_generation` in that transaction, and:
  - changed → rollback, unlink tmp, restart from a fresh snapshot (limit 3);
  - unchanged → `os.replace`, update `published_generation` in the same
    transaction, commit.
- Any exception after replace but before commit: rollback best effort, return
  failure, leave published < source so the next run rebuilds. Never report
  SUCCESS without a committed metadata update.

Tests: concurrent writer is blocked behind the publication transaction and
the final published generation reflects the snapshot; generation changes
during build discard the stale tmp and restart; controlled fault after
`os.replace` before commit leaves metadata unchanged and the next build
recovers; competing builders cannot overwrite newer output; commit failure
reports failure and recovery succeeds.

## M4 — #18 Fail-closed generation reads (P2)

Problem: `_read_generation` maps every SQLite error and malformed value to 0.

Implementation:
- Missing row / `conn is None` → documented legacy 0.
- Malformed existing value → explicit `ValueError` (or equivalent typed error).
- `sqlite3.Error` propagates; `_generation_present` propagates too.
- Callers fail the year / rebuild / mark read-only state invalid; a read
  error can never be reported as a successful generation comparison.
- Preserve the missing-metadata rebuild gate (`_generation_present`).

Tests: legacy missing entry still 0/0; valid values; malformed raises; SQLite
errors propagate; publication blocked on read error; read-only check fails
safely; missing database distinguishable from missing metadata.

## M5 — #19 Normalize image URLs and validate final EPUB (P2)

Problem: `_remote()` is a case-sensitive prefix check; protocol-relative,
uppercase, `ftp:` and `file:` references survive.

Implementation:
- Classify image references with `urllib.parse.urlsplit`: embedded `data:`,
  valid relative reference resolving to an embedded `images/...` resource,
  external scheme/protocol-relative (replace with placeholder/remove),
  filesystem/unsupported scheme (placeholder/remove), invalid URL
  (placeholder/remove). Case-insensitive schemes; normalize `./`.
- Preserve dedup, canonical stored names, placeholder behavior, `srcset`
  removal and stored-HTML immutability.
- Extend final EPUB validation to scan XHTML in the produced ZIP for external
  or filesystem references in `img[src]`, `source[src|srcset]`, `poster`,
  `image[href|xlink:href]`; allow only `data:`/embedded relatives.

Tests: full URL matrix; real EbookLib EPUB inspected as a ZIP; missing images
use the placeholder; `srcset` leaks nothing; original SQLite HTML unchanged.

## M6 — #20 Deterministic PDF validation tests (P3)

Problem: optional `pypdf` changes synthetic-PDF test outcomes.

Implementation:
- Production `validate_pdf_bytes` unchanged.
- `tests/conftest.py` autouse fixture hides `pypdf` by default for
  determinism; tests that exercise deep validation explicitly install a
  controlled fake or real pypdf.
- Add a real minimal parseable PDF fixture for with-pypdf success tests.
- Test both branches deterministically: structural-only and deep validation.

Tests: without pypdf structural pass/fail; with pypdf valid passes, malformed
/ zero-page / parser exception fail; unrelated tests unaffected.

## Final verification

- `venv/bin/python -m py_compile lj_archiver.py`
- `venv/bin/python -m pyflakes lj_archiver.py`
- `venv/bin/python -m pytest -q` (full suite)
- Fork and spawn concurrency suites; EPUB concurrency/crash tests; Chromium
  integration where available; PDF tests with and without pypdf.
- Push each milestone to Forgejo, close its issue with a result comment, and
  append the ledger. Final report maps every review11 acceptance criterion to
  evidence and lists remaining limitations.

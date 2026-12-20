# Review14 Operational Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps
> use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the three review14 operational defects without changing
archive semantics: make the Playwright integration module collect and skip
correctly without Chromium, make the universal lock installable on Python
3.9, and make the reclaim-pass claim wait on any held `flock` instead of
only a live diagnostic PID.

**Architecture:** Three independent commits in one plan. Test collection
moves the browser probe into a module fixture. The lock gets an explicit
`webencodings` marker. Claim waiting keeps the immediate default for
existing callers and, only when `wait_seconds > 0`, polls while `flock` is
busy; the PID file is diagnostic only.

**Tech Stack:** Python >= 3.9, pytest, `fcntl`/`msvcrt` flock helpers,
`multiprocessing` for real claim races.

**Spec:** review14 attachment §"Сломано" items 1-3; Forgejo issues R14-2,
R14-3, R14-4. Base `1e41712`.

## Global Constraints

- No production behavior change outside the three fixes; atomic
  publication, recovery, stored HTML, schema and default claim semantics
  are untouched.
- Offline deterministic suite: no network, no Chromium required for the
  default run, no host-specific resolver or PDF/PDF-A tools.
- Added/modified production lines <= 88 characters; existing over-88
  lines are out of scope.
- Keep `LJ_CLAIM_WAIT_SECONDS` default 900 for the reclaim pass and
  `wait_seconds=0` default for every existing direct caller.
- Do not delete claim files; the kernel releases `flock` on fd close.
- No new dependency.

## Review Focus

1. **Collection without Chromium must not error.** `pytest --collect-only`
   must complete; a missing browser may skip tests but must never abort
   collection. [Task 1]
2. **The lock must not be silently downgraded.** Both 0.5.1 (3.9) and
   0.6.1 (>=3.10) are selected by markers; `pip install -r
   requirements.lock.txt` works on both. [Task 2]
3. **Waiting applies to an unknown/stale diagnostic.** An empty or
   dead-PID claim file held by a live process must still be waited on.
   [Task 3]
4. **The default immediate contract survives.** Normal archive callers
   still return `busy` immediately; only the reclaim pass opts in.
   [Task 3]
5. **No false failure while waiting.** Waiting alone must never record a
   `failed` checkpoint entry or log an ERROR. [Task 3]

---

## Task 1: Playwright integration collection

**Files:**
- Modify: `tests/test_review13_playwright_integration.py:28-39`
- Test: the same module via collection commands

**Interfaces:**
- Consumes: `playwright.async_api.async_playwright`.
- Produces: a module-scoped autouse fixture that probes Chromium once and
  `pytest.skip`s with a reason; no browser at import.

- [ ] **Step 1: Write the regression command (not a test body)**

This is inherently a collection check; record it in the plan and run it
before the fix to prove the defect:

```bash
PLAYWRIGHT_BROWSERS_PATH=/nonexistent \
  venv/bin/python -m pytest -q --collect-only \
  tests/test_review13_playwright_integration.py
```

Expected before: collection `ERROR` ("Using pytest.skip outside of a
test"). Expected after: collection succeeds with one collected test.

- [ ] **Step 2: Replace the import-time probe**

Remove the `_skip_without_chromium()` call at module scope. Convert the
probe into:

```python
@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    try:
        from playwright.async_api import async_playwright

        async def probe():
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                await browser.close()

        asyncio.run(probe())
    except Exception as exc:  # environment dependent
        pytest.skip(f"Chromium unavailable: {exc}")
```

Keep the module's actual test unchanged; it still launches its own browser
after the probe. If the `playwright` package itself is absent, add
`pytest.importorskip("playwright.async_api")` at module level (allowed; it
does not launch a browser). Do not use `pytest.skip` at module scope.

- [ ] **Step 3: Verify collection and skip behavior**

```bash
PLAYWRIGHT_BROWSERS_PATH=/nonexistent \
  venv/bin/python -m pytest -q --collect-only
PLAYWRIGHT_BROWSERS_PATH=/nonexistent \
  venv/bin/python -m pytest -q tests/test_review13_playwright_integration.py
venv/bin/python -m pytest -q tests/test_review13_playwright_integration.py
```

Expected: collection completes (0 errors); the targeted no-browser run is
skipped, exit 0; the normal run passes when Chromium is installed.

- [ ] **Step 4: Commit**

```bash
git add tests/test_review13_playwright_integration.py
git commit -m "test: collect Playwright integration without launching a browser (#R14-2)"
```

## Task 2: Python 3.9 lock marker

**Files:**
- Modify: `requirements.lock.txt` (`webencodings` block)
- Test: container installs in the CI plan and manually here

**Interfaces:**
- Consumes: `tinycss2==1.4.0` requires `webencodings`.
- Produces: marker-selected `webencodings==0.5.1` on Python < 3.10 and
  `0.6.1` on >= 3.10.

- [ ] **Step 1: Write the failing install check**

```bash
podman run --rm -v "$PWD:/w" -w /w python:3.9-slim \
  sh -c 'pip install -r requirements.lock.txt -r requirements-dev.txt'
```

Expected before: resolver error for `webencodings==0.6.1` (requires
Python >= 3.10). Expected after: success.

- [ ] **Step 2: Add the markers**

Replace the unmarked pin with:

```text
webencodings==0.5.1 ; python_full_version < '3.10'
    # via tinycss2
webencodings==0.6.1 ; python_full_version >= '3.10'
    # via tinycss2
```

Then regenerate the universal lock from the documented command rather
than hand-editing only:

```bash
uv pip compile requirements.txt --universal --python-version 3.9 \
  --output-file requirements.lock.txt
```

Inspect the diff: the two markers must be present; no unrelated upgrade
should be accepted without review. If `uv` normalises to
`python_version < '3.10'`, use whichever marker the generated lock uses
consistently.

- [ ] **Step 3: Verify both interpreters**

```bash
podman run --rm -v "$PWD:/w" -w /w python:3.9-slim \
  sh -c 'pip install -r requirements.lock.txt -r requirements-dev.txt && python -m pip check'
podman run --rm -v "$PWD:/w" -w /w python:3.12-slim \
  sh -c 'pip install -r requirements.lock.txt -r requirements-dev.txt && python -m pip check'
```

Expected: both succeed; 3.9 installs 0.5.1, 3.12 installs 0.6.1.

- [ ] **Step 4: Commit**

```bash
git add requirements.lock.txt
git commit -m "fix: make the lock installable on Python 3.9 (#R14-3)"
```

## Task 3: Claim wait on any held lock

**Files:**
- Modify: `lj_archiver.py:10344-10439`
  (`_claim_owner_pid`, `acquire_post_claim`,
  `acquire_post_claim_async`)
- Modify: `tests/test_review13_operational.py`
- Modify: `README.md:416-417`; `README.ru.md:417-418`;
  `.env.example` (claim variables)
- Test: `tests/test_review13_operational.py`

**Interfaces:**
- Consumes: `_acquire_post_claim_once` and `_claim_owner_pid`.
- Produces: unchanged signatures:
  - `acquire_post_claim(base_dir, identity, pid=None,
    wait_seconds=0, poll_seconds=None) -> "acquired" | "busy"`
  - `acquire_post_claim_async(...) -> "acquired" | "busy"`

- [ ] **Step 1: Write the failing tests**

Add real-process tests. The child acquires the claim, then deliberately
replaces the diagnostic with an empty file or a dead PID while still
holding the lock:

```python
def _hold_with_bad_diagnostic(base, identity, ready, diagnostic):
    la = lj_archiver
    assert la.acquire_post_claim(base, identity) == "acquired"
    la._claim_path(base, identity).write_text(
        diagnostic, encoding="utf-8")
    ready.set()
    time.sleep(1.2)
    la.release_post_claim(base, identity)


@pytest.mark.parametrize("diagnostic", ["", '{"pid": 999999}'])
def test_wait_ignores_a_missing_or_dead_diagnostic(
        tmp_path, diagnostic):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_with_bad_diagnostic,
        args=(str(tmp_path), "post:diag", ready, diagnostic))
    proc.start()
    assert ready.wait(10)
    started = time.monotonic()
    result = lj_archiver.acquire_post_claim(
        tmp_path, "post:diag", wait_seconds=5, poll_seconds=0.2)
    elapsed = time.monotonic() - started
    proc.join(10)
    assert proc.exitcode == 0
    assert result == "acquired"
    assert elapsed >= 1.0
    lj_archiver.release_post_claim(tmp_path, "post:diag")


def test_zero_wait_keeps_the_immediate_busy_contract(tmp_path):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_with_bad_diagnostic,
        args=(str(tmp_path), "post:immediate", ready, ""))
    proc.start()
    assert ready.wait(10)
    started = time.monotonic()
    result = lj_archiver.acquire_post_claim(
        tmp_path, "post:immediate", wait_seconds=0)
    elapsed = time.monotonic() - started
    proc.join(10)
    assert proc.exitcode == 0
    assert result == "busy"
    assert elapsed < 0.5
```

Add the async variant using `asyncio.run` and the same child, asserting
it acquires after release.

- [ ] **Step 2: Run to verify failure**

Run:
`venv/bin/python -m pytest -q tests/test_review13_operational.py -k diagnostic`
Expected: the empty/dead-PID cases return `busy` almost immediately.

- [ ] **Step 3: Implement the wait**

In both `acquire_post_claim` and `acquire_post_claim_async`, after a
`"busy"` result and a non-zero remaining deadline:

- **do not** return `"busy"` because `_claim_owner_pid` is `None`;
- use `_claim_owner_pid` only to choose the diagnostic text
  (`owner` vs `unknown/dead owner`);
- sleep/await `min(poll, remaining)` and loop;
- return `"busy"` only when the deadline expires.

Keep `wait_seconds=0` behavior exactly as today: one attempt, immediate
`busy`. `acquire_post_claim_async` must not call the sync function with a
non-zero wait (it already passes `wait_seconds=0` per attempt); otherwise
it would block the event loop.

Update the docstrings: "busy means the kernel lock is held; the PID file
is a diagnostic, never a liveness test."

- [ ] **Step 4: Verify concurrency and defaults**

```bash
venv/bin/python -m pytest -q tests/test_review13_operational.py \
  tests/test_multiprocess.py tests/test_review11_fork_claims.py
venv/bin/python -m pytest -q
```

Expected: wait tests pass; default immediate tests unchanged; full suite
passes.

- [ ] **Step 5: Update docs**

- README/README.ru: `LJ_CLAIM_WAIT_SECONDS` is "wait for any held
  neighbouring post claim (seconds; 0 disables)"; explain that an empty or
  stale PID diagnostic does not shorten the wait.
- `.env.example`: add commented `LJ_CLAIM_WAIT_SECONDS` and
  `LJ_CLAIM_POLL_SECONDS` with defaults.
- CHANGELOG `[Unreleased]`: note the corrected wait and no false failures.

- [ ] **Step 6: Commit**

```bash
git add lj_archiver.py tests/test_review13_operational.py \
  README.md README.ru.md .env.example CHANGELOG.md
git commit -m "fix: wait on any held post claim, not a diagnostic PID (#R14-4)"
```

## Acceptance

- Full suite collects without Chromium; the browser module skips cleanly;
  a real browser run still passes.
- `requirements.lock.txt` installs and `pip check` passes on 3.9 and 3.12.
- A claim held with an empty/dead-PID diagnostic is waited on (bounded);
  a default `wait_seconds=0` caller still returns `busy` immediately; no
  wait records a failure.
- README/README.ru and `.env.example` describe the new wait semantics; no
  schema, layout or recovery change. Rollback is a normal revert of these
  three commits.

# Forgejo Actions CI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps
> use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a Forgejo Actions workflow that proves the project on
Python 3.9 and 3.12, installs the universal lock on both, collects without
Chromium, runs the offline suite, runs the real Chromium integration, and
performs the static checks.

**Architecture:** One workflow at `.forgejo/workflows/ci.yml`. A
`test` matrix uses the Node 20 Debian image for a working
`actions/checkout`, then installs the requested Python with standalone
`uv`; this avoids custom Python images that lack Node. A separate
`browser` job installs Chromium with Playwright. A `static` job runs
pyflakes, compile, help and whitespace checks. No artifact upload is used.

**Tech Stack:** Forgejo Actions, `runs-on: docker`, `container: image:
node:20-bookworm`, `actions/checkout@v4`, `uv`, Python 3.9/3.12, pytest,
Playwright.

**Spec:** review14 attachment §"CI на Forgejo"; Forgejo issue R14-5.
Depends on R14-1..R14-4.

## Global Constraints

- Forgejo reads `.forgejo/workflows/`; the GitHub mirror does not execute
  these files. Do not add a duplicate `.github/workflows/`.
- Use the runner label `docker` and a custom `container:` image; pin the
  image tag (ideally digest) in the committed workflow.
- No `upload-artifact@v4`; this Forgejo instance's compatibility is not
  assumed.
- CI installs dependencies from the lock; installs may use the network,
  tests must not.
- Python 3.9 and 3.12 are the required matrix; Windows/macOS are not
  covered and must be documented as a known gap.
- No secrets in logs; use only the automatic `FORGEJO_TOKEN` through
  `actions/checkout` (do not echo it).

## Review Focus

1. **Collection without a browser.** A dedicated `--collect-only` step
   with `PLAYWRIGHT_BROWSERS_PATH=/nonexistent` catches the review14
   collection regression. [Task 1]
2. **Lock install on the floor.** The 3.9 matrix installs
   `requirements.lock.txt` before tests, so the `webencodings` marker
   cannot regress. [Task 1]
3. **The claim fix is exercised.** The full suite includes the
   multiprocess claim tests; do not narrow the test command. [Task 1]
4. **Real browser path still works.** A separate job installs Chromium and
   runs the integration module, not just the fakes. [Task 2]
5. **Static failures are visible.** pyflakes, compile, help and whitespace
   are separate steps with no `continue-on-error`. [Task 3]

---

## Task 1: Test matrix and no-browser collection

**Files:**
- Create: `.forgejo/workflows/ci.yml`
- Test: the workflow itself on a push to Forgejo

**Interfaces:**
- Consumes: `requirements.lock.txt`, `requirements-dev.txt`, `uv`.
- Produces: job `test` with matrix `python: ["3.9", "3.12"]`.

- [ ] **Step 1: Write the workflow skeleton**

```yaml
name: CI
on:
  push:
  pull_request:

jobs:
  test:
    runs-on: docker
    container:
      image: node:20-bookworm
    strategy:
      fail-fast: false
      matrix:
        python: ["3.9", "3.12"]
    steps:
      - name: Prepare container
        run: |
          apt-get update
          apt-get install -y --no-install-recommends \
            ca-certificates curl git
      - uses: actions/checkout@v4
      - name: Install Python and dependencies
        run: |
          curl -LsSf https://astral.sh/uv/install.sh | sh
          export PATH="$HOME/.local/bin:$PATH"
          uv python install "${{ matrix.python }}"
          uv venv --python "${{ matrix.python }}" --seed
          .venv/bin/python -m pip install --upgrade pip
          .venv/bin/pip install -r requirements.lock.txt \
            -r requirements-dev.txt
          .venv/bin/python -m pip check
      - name: Collect without Chromium
        env:
          PLAYWRIGHT_BROWSERS_PATH: /nonexistent
        run: .venv/bin/python -m pytest -q --collect-only
      - name: Offline suite
        run: .venv/bin/python -m pytest -q
```

- [ ] **Step 2: Validate the YAML locally**

```bash
python3 - <<'PY'
import yaml
with open('.forgejo/workflows/ci.yml', encoding='utf-8') as f:
    data = yaml.safe_load(f)
assert data['jobs']['test']['strategy']['matrix']['python'] == ['3.9', '3.12']
PY
```

Expected: no exception. If PyYAML is unavailable, use a YAML-aware editor
or `ruby -ryaml -e 'YAML.load_file(...)'`; do not commit an unparsed file.

- [ ] **Step 3: Prove the 3.9 lock locally**

The workflow installs the lock on 3.9; mirror it once:

```bash
podman run --rm -v "$PWD:/w" -w /w python:3.9-slim \
  sh -c 'pip install -r requirements.lock.txt -r requirements-dev.txt && python -m pip check'
```

Expected: success. This is the same failure R14-3 fixed; the CI step is
the regression guard.

- [ ] **Step 4: Push and inspect the first run**

Push to `origin` (after R14-1..R14-4 are merged). Expected: both matrix
jobs green; the no-browser collection step has 0 errors; no job uses an
artifact upload.

## Task 2: Chromium integration job

**Files:**
- Modify: `.forgejo/workflows/ci.yml` (add `browser` job)

**Interfaces:**
- Consumes: the Python 3.12 setup from Task 1; `playwright` from the
  lock; `tests/test_review13_playwright_integration.py`.
- Produces: job `browser`.

- [ ] **Step 1: Add the job**

```yaml
  browser:
    runs-on: docker
    container:
      image: node:20-bookworm
    steps:
      - name: Prepare container
        run: |
          apt-get update
          apt-get install -y --no-install-recommends \
            ca-certificates curl git
      - uses: actions/checkout@v4
      - name: Install Python, dependencies and Chromium
        run: |
          curl -LsSf https://astral.sh/uv/install.sh | sh
          export PATH="$HOME/.local/bin:$PATH"
          uv python install 3.12
          uv venv --python 3.12 --seed
          .venv/bin/pip install -r requirements.lock.txt \
            -r requirements-dev.txt
          .venv/bin/python -m playwright install --with-deps chromium
      - name: Real browser integration
        run: .venv/bin/python -m pytest -q \
          tests/test_review13_playwright_integration.py
```

- [ ] **Step 2: Verify locally**

```bash
venv/bin/python -m pytest -q tests/test_review13_playwright_integration.py
```

Expected: pass with Chromium installed. If Chromium is absent, the module
must skip, not error (R14-2).

- [ ] **Step 3: Commit**

```bash
git add .forgejo/workflows/ci.yml
git commit -m "ci: add Forgejo test matrix and Chromium job (#R14-5)"
```

## Task 3: Static job

**Files:**
- Modify: `.forgejo/workflows/ci.yml` (add `static` job)

**Interfaces:**
- Consumes: Python 3.12 environment from Task 1.
- Produces: job `static`.

- [ ] **Step 1: Add the job**

```yaml
  static:
    runs-on: docker
    container:
      image: node:20-bookworm
    steps:
      - name: Prepare container
        run: |
          apt-get update
          apt-get install -y --no-install-recommends \
            ca-certificates curl git
      - uses: actions/checkout@v4
      - name: Install Python and dependencies
        run: |
          curl -LsSf https://astral.sh/uv/install.sh | sh
          export PATH="$HOME/.local/bin:$PATH"
          uv python install 3.12
          uv venv --python 3.12 --seed
          .venv/bin/pip install -r requirements.lock.txt \
            -r requirements-dev.txt
      - name: Static checks
        run: |
          .venv/bin/python -m pyflakes lj_archiver.py
          .venv/bin/python -m py_compile lj_archiver.py
          .venv/bin/python lj_archiver.py --help >/dev/null
          git diff --check
```

Do **not** add a whole-file `<=88` check: the monolith has 23 pre-existing
long lines. The plan's local line-length check is scoped to the diff (see
the index verification matrix).

- [ ] **Step 2: Verify locally**

```bash
venv/bin/python -m pyflakes lj_archiver.py
venv/bin/python -m py_compile lj_archiver.py
venv/bin/python lj_archiver.py --help >/dev/null
git diff --check
```

Expected: all exit 0.

- [ ] **Step 3: Commit**

```bash
git add .forgejo/workflows/ci.yml
git commit -m "ci: enforce static checks on Forgejo (#R14-5)"
```

## Acceptance and limitations

- Pushing to Forgejo runs `test` on 3.9/3.12, `browser` on 3.12 and
  `static` on 3.12. The first run is green after R14-1..R14-4.
- The 3.9 job installs the lock; the no-browser collection step is an
  explicit regression guard; Chromium is exercised in its own job.
- GitHub mirror CI is intentionally absent; Windows/macOS and an
  Oracle Linux 9 production-image job are not covered by this workflow.
  Add the Oracle Linux job later only with a checkout strategy that does
  not assume Node, or document it as manual.
- Rollback is deleting/modifying the workflow file; no production code is
  touched.

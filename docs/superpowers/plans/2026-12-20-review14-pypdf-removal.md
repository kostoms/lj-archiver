# pypdf Removal and Dependency-Free PDF Validation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps
> use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove every production, test, conftest, requirements and
current-documentation reference to `pypdf`, replace the optional deep parse
with deterministic structural PDF validation that accepts valid
object-stream PDFs, and add an optional `pdfinfo`/`qpdf` structural check
without making host tools part of the default test result.

**Architecture:** `validate_pdf_bytes()` remains the pure byte-level
validator and uses only `%PDF-`, `%%EOF`, `startxref`-free structural
shape and an object-stream-aware page check. A new
`validate_pdf_file(path)` adds the optional external check; the existing
`_pdf_bytes_present(path)` helper delegates to it. The default test suite
sets `LJ_PDF_CHECK=none`, so no test depends on the host; tests that cover
the external path monkeypatch `shutil.which`/`subprocess.run`. No schema,
archive layout or publication path changes.

**Tech Stack:** Python >= 3.9, stdlib `re`/`shutil`/`subprocess`,
`pdfinfo` or `qpdf` only when installed, offline pytest.

**Spec:** review14 attachment §"Зачем pypdf"; Forgejo issue R14-1. Base
`1e41712`.

## Global Constraints

- `pypdf` must not appear in `lj_archiver.py`, `tests/`, `tests/conftest.py`,
  `requirements*.txt`, `README.md`, `README.ru.md` or `CONTRIBUTING.md`.
  Historical `CHANGELOG.md` entries and old `docs/superpowers/plans/*.md`
  may retain it as history; add a new changelog note rather than rewriting
  history.
- No new Python dependency. `pdfinfo`/`qpdf` are optional external tools,
  never required.
- Atomic publication and recovery are unchanged: a validator failure
  removes the tmp file and leaves any previous published PDF untouched.
- The default offline suite must not depend on `pdfinfo`, `qpdf`, Chromium,
  or the host clock. Test results must be identical with and without those
  tools.
- Added/modified production lines <= 88 characters. Existing over-88
  lines are out of scope.
- Stored HTML, the yearly DB schema and PDF/A manifest validation levels
  are unchanged.

## Review Focus

1. **A valid object-stream PDF must pass.** A one-page PDF whose page
   dictionary lives in a Flate-compressed object stream has no visible
   `/Type /Page` or `/Count`; the old regex rejects it. [Task 1]
2. **A truncated/empty/garbage artifact must still fail.** `%PDF-` alone,
   a missing `%%EOF`, a page count of zero without object streams, and a
   malformed tail must remain invalid. [Task 1]
3. **The external checker must never make tests host-dependent.** With
   `LJ_PDF_CHECK=none`, no subprocess is attempted; with `auto`, a fake
   `pdfinfo`/`qpdf` produces deterministic verdicts. [Task 2]
4. **A failed validation must not publish.** The existing tmp ->
   validate -> `os.replace` contract is preserved, including a previous
   valid file. [Task 1]
5. **The optional test environment really disappears.** No skipped
   pypdf module, no `requirements-test-pdf.txt`, no conftest hider, no
   README/CONTRIBUTING instructions. [Task 3]

---

## Task 1: Structural validator and object-stream fixture

**Files:**
- Modify: `lj_archiver.py:2228-2254` (`validate_pdf_bytes`, remove `io`)
- Create: `tests/fixtures/object_stream_one_page.pdf`
- Create: `tests/test_review14_pdf.py`
- Modify: `tests/test_artifact_integrity.py:80-110`
- Modify: `tests/test_review12_cross_format.py:50-60, 1260-1295`

**Interfaces:**
- Consumes: none.
- Produces:
  - `validate_pdf_bytes(data: bytes) -> bool`
  - `PDF_EOF_WINDOW = 1024` (optional module constant)
  - fixture `tests/fixtures/object_stream_one_page.pdf`: a real one-page
    PDF 1.5 file with `/ObjStm` and `/XRef` streams, generated once with
    `mutool clean -gggg -Z -z tests/fixtures/minimal_one_page.pdf
    tests/fixtures/object_stream_one_page.pdf` and verified with
    `pdfinfo` (`Pages: 1`). Do not generate it at test time.

- [ ] **Step 1: Create the fixture outside the test run**

```bash
mutool clean -gggg -Z -z tests/fixtures/minimal_one_page.pdf \
  tests/fixtures/object_stream_one_page.pdf
pdfinfo tests/fixtures/object_stream_one_page.pdf | grep '^Pages:'
```

Expected: `Pages:           1`. The file must contain `/ObjStm`, `/XRef`
and `startxref`, and must **not** contain ASCII `/Type /Page` or `/Count`
outside the compressed object stream.

- [ ] **Step 2: Write the failing tests**

```python
# tests/test_review14_pdf.py
from pathlib import Path

import lj_archiver

FIXTURE = Path(__file__).parent / "fixtures" / "object_stream_one_page.pdf"
OBJECT_STREAM = FIXTURE.read_bytes()


def test_object_stream_pdf_is_accepted():
    assert b"/ObjStm" in OBJECT_STREAM
    assert b"/Type /Page" not in OBJECT_STREAM
    assert lj_archiver.validate_pdf_bytes(OBJECT_STREAM) is True


def test_eof_must_be_near_the_end():
    assert lj_archiver.validate_pdf_bytes(
        OBJECT_STREAM + b"x" * 5000) is False


def test_page_count_zero_without_object_streams_is_rejected():
    assert lj_archiver.validate_pdf_bytes(
        b"%PDF-1.4\n<</Type /Pages /Count 0>>\n%%EOF") is False


def test_no_pages_without_object_streams_is_rejected():
    assert lj_archiver.validate_pdf_bytes(
        b"%PDF-1.4\nno pages here\n%%EOF") is False


def test_header_and_eof_are_required():
    assert lj_archiver.validate_pdf_bytes(b"") is False
    assert lj_archiver.validate_pdf_bytes(b"junk") is False
    assert lj_archiver.validate_pdf_bytes(b"%PDF-1.4\nno eof") is False
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest -q tests/test_review14_pdf.py`
Expected: `test_object_stream_pdf_is_accepted` fails because the old
page regex does not see `/Type /Page` or `/Count`; the other assertions
already pass.

- [ ] **Step 4: Implement the structural rule**

`validate_pdf_bytes` must:
1. reject empty data and data not starting with `b"%PDF-"`;
2. reject when `b"%%EOF"` is not in `data[-PDF_EOF_WINDOW:]`;
3. accept a visible `/Type\s*/Page[^s]`;
4. otherwise, if `b"/ObjStm"` or `b"/XRef"` is present, accept (pages are
   compressed);
5. otherwise require `/Count\s+(\d+)` with a value >= 1;
6. do no imports, no `io`, no parser and no external command.

Remove `import io` from `lj_archiver.py` (its only use is the deleted
`pypdf.PdfReader(io.BytesIO(data))` line). Update the docstring to say
"no optional parser".

- [ ] **Step 5: Run the targeted tests**

Run:
`venv/bin/python -m pytest -q tests/test_review14_pdf.py tests/test_artifact_integrity.py tests/test_review11_pdf_validation.py`
Expected: new tests pass; the old synthetic matrices still pass because
their page markers are visible. Adjust `VALID_PDF` fixtures only if a test
asserts a property the new rule intentionally changes.

- [ ] **Step 6: Commit**

```bash
git add lj_archiver.py tests/fixtures/object_stream_one_page.pdf \
  tests/test_review14_pdf.py tests/test_artifact_integrity.py
git commit -m "fix: accept object-stream PDFs in structural validation (#R14-1)"
```

## Task 2: Optional pdfinfo/qpdf file check

**Files:**
- Modify: `lj_archiver.py:1200-1235` (PDF/A helpers stay), `:2228-2260`
- Modify: `tests/conftest.py:30-70` (set `LJ_PDF_CHECK=none`)
- Add tests: `tests/test_review14_pdf.py`

**Interfaces:**
- Consumes: `validate_pdf_bytes(data: bytes) -> bool`.
- Produces:
  - `validate_pdf_file(path) -> bool` — bytes plus optional external check
  - `_pdf_external_check(path) -> bool | None` — `None` means no tool
  - `_pdf_bytes_present(path) -> bool` — delegates to `validate_pdf_file`
  - env `LJ_PDF_CHECK` with values `auto` (default) and `none`

- [ ] **Step 1: Write failing tests for the external path**

```python
def test_external_check_disabled_does_not_run_subprocess(
        tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "none")
    calls = []
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        lambda *a, **k: calls.append(a))
    assert lj_archiver.validate_pdf_file(path) is True
    assert calls == []


def test_pdfinfo_pages_zero_is_invalid(tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(lj_archiver.shutil, "which",
                        lambda name: "/fake/pdfinfo"
                        if name == "pdfinfo" else None)

    def fake_run(args, **kwargs):
        return lj_archiver.subprocess.CompletedProcess(
            args, 0, stdout="Pages:           0\n", stderr="")

    monkeypatch.setattr(lj_archiver.subprocess, "run", fake_run)
    assert lj_archiver.validate_pdf_file(path) is False


def test_pdfinfo_pages_one_is_valid(tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(lj_archiver.shutil, "which",
                        lambda name: "/fake/pdfinfo"
                        if name == "pdfinfo" else None)
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        lambda args, **kwargs: lj_archiver.subprocess.CompletedProcess(
            args, 0, stdout="Pages:           1\n", stderr=""))
    assert lj_archiver.validate_pdf_file(path) is True


def test_missing_external_tool_keeps_structural_verdict(
        tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(lj_archiver.shutil, "which", lambda name: None)
    assert lj_archiver.validate_pdf_file(path) is True
```

- [ ] **Step 2: Run to verify failure**

Run: `venv/bin/python -m pytest -q tests/test_review14_pdf.py -k external`
Expected: `validate_pdf_file` does not exist.

- [ ] **Step 3: Implement**

`_pdf_external_check`:
- returns `None` immediately when `LJ_PDF_CHECK` is `none`
  (case-insensitive; unknown values fall back to `auto`);
- if `shutil.which("pdfinfo")`: run `["pdfinfo", str(path)]` with
  `capture_output=True, text=True, timeout=30`; return `False` on
  `OSError`/`TimeoutExpired`/non-zero exit; parse `^Pages:\s*(\d+)` from
  stdout and return `int(pages) >= 1`;
- else if `shutil.which("qpdf")`: run `["qpdf", "--check", str(path)]`
  with the same timeout; return `returncode == 0`;
- else return `None`.

`validate_pdf_file(path)` reads the file, returns `False` on `OSError` or
when `validate_pdf_bytes` fails, then returns `True` when
`_pdf_external_check` is `None`, else its verdict. `_pdf_bytes_present`
calls `validate_pdf_file` (it already receives a path despite its name).
Leave `_pdf_file_present` for PDF/A as the light header check unless a
test shows the new rule is needed there; do not silently change PDF/A's
veraPDF/unverified contract.

- [ ] **Step 4: Make the suite deterministic**

Add `"LJ_PDF_CHECK": "none"` to the `LJ_*` defaults in
`tests/conftest.py` before importing `lj_archiver`. Tests for the external
path set `LJ_PDF_CHECK=auto` themselves.

- [ ] **Step 5: Run the PDF and cross-format suites**

Run:
`venv/bin/python -m pytest -q tests/test_review14_pdf.py tests/test_artifact_integrity.py tests/test_review12_cross_format.py -k 'pdf or PDF'`
Expected: all pass; no test invokes a real `pdfinfo`/`qpdf`.

- [ ] **Step 6: Commit**

```bash
git add lj_archiver.py tests/conftest.py tests/test_review14_pdf.py
git commit -m "feat: add optional pdfinfo/qpdf PDF file check (#R14-1)"
```

## Task 3: Delete the pypdf surface

**Files:**
- Delete: `requirements-test-pdf.txt`
- Delete: `tests/test_review12_pdf_real.py`
- Delete or rewrite: `tests/test_review11_pdf_validation.py` (keep only
  structural cases; no fake pypdf)
- Modify: `tests/conftest.py:84-94` (remove `pypdf_hidden`)
- Modify: `tests/test_review7_g5.py` (remove pypdf imports/helpers/tests)
- Modify: `tests/test_review12_cross_format.py` (dependency sets,
  docstrings, pypdf tests, fixture comments)
- Modify: `README.md:388, 626-628`; `README.ru.md:389, 631-633`;
  `CONTRIBUTING.md:75-83`; `.env.example` (comment `LJ_PDF_CHECK=auto`)
- Modify: `CHANGELOG.md` (`[Unreleased]` entry only)
- Test: `tests/test_review14_pdf.py`, whole suite

**Interfaces:**
- Consumes: the Task 1/2 validator.
- Produces: no pypdf import, requirement, fixture or skipped test.

- [ ] **Step 1: Record the failing surface audit**

Run:

```bash
grep -R "pypdf" lj_archiver.py tests requirements*.txt README.md \
  README.ru.md CONTRIBUTING.md
```

Expected before: the production optional import, the conftest hider, the
two PDF test modules, `tests/test_review7_g5.py`,
`tests/test_review12_cross_format.py`, `requirements-test-pdf.txt` and the
current docs. Save the list; every hit must be resolved in Step 2.

- [ ] **Step 2: Delete/rewrite the pypdf surface**

- Delete `requirements-test-pdf.txt` and
  `tests/test_review12_pdf_real.py`.
- In `tests/test_review11_pdf_validation.py`, delete the fake module
  helpers and deep-parse tests; keep the structural matrix, renamed
  docstring "structural PDF validation" if the file remains.
- In `tests/test_review7_g5.py`, remove `sys`, `types`, `_no_pypdf`,
  `_no_pypdf()` calls, `_fake_pypdf` and all pypdf tests; keep the
  PDF/A-level tests and use the shared real fixture if needed.
- In `tests/conftest.py`, delete the autouse `pypdf_hidden` fixture.
- In `tests/test_review12_cross_format.py`, remove `"pypdf"` from the
  optional dependency set and delete
  `test_optional_pypdf_is_not_required_in_the_default_suite`; update the
  fixture docstring that names the optional real-pypdf environment.
- Keep `tests/fixtures/minimal_one_page.pdf` and the cross-format
  `REAL_PDF_BYTES`; it is still a real one-page fixture.

- [ ] **Step 3: Audit the remaining surface**

Run:

```bash
grep -R "pypdf" lj_archiver.py tests requirements*.txt README.md \
  README.ru.md CONTRIBUTING.md
```

Expected: no output. (Historical `CHANGELOG.md`, `docs/superpowers/plans/`
and `.superpowers/` are excluded intentionally.)

- [ ] **Step 4: Update current documentation**

- README/README.ru PDF paragraph: structural checks (`%PDF-`, `%%EOF`,
  page sanity; object streams accepted), optional `LJ_PDF_CHECK=auto`
  using `pdfinfo` or `qpdf`, `none` for structural-only; no pypdf. Add the
  variable to the env table (default `auto`).
- Replace the "optional dependencies must not change test results"
  paragraph with the new deterministic statement (no pypdf; external
  PDF tools disabled in tests).
- CONTRIBUTING: remove the optional real-parser environment instructions;
  state that PDF validation needs no optional Python package.
- CHANGELOG `[Unreleased]`: add "Removed pypdf; PDF validation is
  structural and object-stream aware; optional pdfinfo/qpdf check."

- [ ] **Step 5: Run full verification**

Run:
`venv/bin/python -m pytest -q`
`venv/bin/python -m pyflakes lj_archiver.py`
`venv/bin/python -m py_compile lj_archiver.py`
Expected: all pass, no pypdf skips, pyflakes/compile clean.

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "refactor: remove pypdf and optional PDF test environment (#R14-1)"
```

## Acceptance and migration

- A valid object-stream PDF is accepted; invalid/truncated artifacts are
  rejected; atomic replacement and previous-file preservation are
  unchanged.
- `pypdf` is absent from runtime, tests, conftest and current docs; the
  optional test manifest/file is gone; no test is skipped because of it.
- `LJ_PDF_CHECK=none` is deterministic and used by tests; `auto` is
  documented as host-dependent and never required. If `pdfinfo` is
  installed and rejects a file, validation fails closed; if neither tool
  is present, the structural verdict is used and the limitation is
  documented.
- Structural-only mode treats `/ObjStm`/`/XRef` as evidence that the page
  dictionary may be compressed; it therefore cannot prove a page count
  for every object-stream PDF. That residual is explicit in README and is
  the reason the optional external page check exists; it is not a silent
  guarantee.
- No schema, archive-layout or stored-HTML migration. Existing PDFs are
  revalidated on the next preflight/build; a previously accepted file
  that the stricter rule rejects is treated as missing and regenerated
  (or left alone in read-only mode). Rollback is a normal revert; no data
  migration is needed.

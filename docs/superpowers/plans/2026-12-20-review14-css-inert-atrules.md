# CSS Inert At-Rule Hygiene Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps
> use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove encoding-only `@charset` at-rules from packaged CSS and
stop emitting invisible `url(...)` tokens for `@namespace` URIs, without
changing selector semantics and without altering the #27 tinycss2 policy.

**Architecture:** Keep `_safe_epub_css` as the single packaging filter.
Before the existing fast path, a small normalisation pass drops top-level
`@charset` and rewrites an `@namespace url(uri)` prelude to the equivalent
CSS string form (`@namespace "uri";`), preserving an optional prefix.
`_css_collect_references` and the policy scanner stay unchanged: namespace
URIs are still not resource references.

**Tech Stack:** Python >= 3.9, `tinycss2==1.4.0` AST/serializer, offline
pytest.

**Spec:** review14 attachment §"CSS на tinycss2" (the remaining inert
`@namespace url(...)`/`@charset`); Forgejo issue R14-6. Depends on R14-1
only for a clean baseline; no code dependency.

## Global Constraints

- No change to the #27 policy: external/protocol-relative/`file:`/`ftp:`
  URLs, banned functions, var taint, escapes and malformed CSS remain
  rejected exactly as today.
- `_css_collect_references` continues to ignore namespace URIs (they are
  identifiers, not loaded resources).
- A stylesheet with no `@charset`/`@namespace url()` is still returned
  byte-identically by `_safe_epub_css` when it has no findings.
- `@namespace "uri";` already in string form is preserved byte-for-byte.
- Packaged CSS is still UTF-8; `@charset` is dropped *after* tinycss2 has
  decoded the bytes, never before decoding.
- Added/modified production lines <= 88 characters.
- Stored HTML, CSS capture bytes, schema and generation semantics are
  unchanged.

## Review Focus

1. **Encoding correctness.** A captured `@charset "windows-1251"` must not
   survive into a UTF-8 packaged stylesheet and mislabel it. [Task 1]
2. **Namespace semantics.** `@namespace svg url(...)` with a selector such
   as `svg|rect` must keep working after normalisation; do not leave a
   selector referring to a deleted namespace. [Task 1]
3. **No new resource discovery.** The normalised namespace URI must not
   become an external reference finding or a network fetch. [Task 1]
4. **Fast path preserved.** Ordinary CSS without these at-rules remains
   byte-identical; the sanitizer must not reserialize everything. [Task 1]
5. **Validator compatibility.** The final ZIP validator must accept the
   normalised CSS with the unchanged member policy. [Task 2]

---

## Task 1: Normalise `@charset` and `@namespace`

**Files:**
- Modify: `lj_archiver.py:6410-6465` (`_safe_epub_css`)
- Create: `tests/test_review14_css_inert.py`
- Modify: `tests/test_review13_css_tinycss2.py:74-80`
- Modify: `tests/test_review12_epub_css_packaging.py:90-110`
- Test: the same files

**Interfaces:**
- Consumes: tinycss2 AST nodes already imported in `lj_archiver.py`
  (`AtRule`, `StringToken`, `URLToken`, `FunctionBlock`).
- Produces:
  - `_css_normalize_inert_at_rules(nodes) -> tuple` (new private helper;
    returns nodes with top-level `charset` removed and namespace URL
    preludes replaced by string tokens)
  - unchanged `_safe_epub_css(...) -> str`

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_review14_css_inert.py
import lj_archiver


def test_charset_is_removed_after_decoding():
    css = '@charset "windows-1251"; .a{color:red}'
    out = lj_archiver._safe_epub_css(css)
    assert "@charset" not in out
    assert ".a{color:red}" in out


def test_namespace_url_becomes_a_string():
    css = ('@namespace svg url("http://www.w3.org/2000/svg"); '
           'svg|rect{fill:red}')
    out = lj_archiver._safe_epub_css(css)
    assert "url(" not in out
    assert '@namespace svg "http://www.w3.org/2000/svg";' in out
    assert "svg|rect" in out


def test_namespace_string_is_unchanged():
    css = '@namespace "http://www.w3.org/1999/xhtml"; .a{color:red}'
    assert lj_archiver._safe_epub_css(css) == css


def test_ordinary_css_fast_path_is_byte_identical():
    css = '.a{background:url(#frag);color:red}'
    assert lj_archiver._safe_epub_css(css) == css


def test_namespace_uri_is_not_discovered_as_a_reference():
    css = '@namespace url("http://www.w3.org/1999/xhtml"); .a{color:red}'
    assert lj_archiver._css_discover_references(css) == []
```

- [ ] **Step 2: Run to verify failure**

Run: `venv/bin/python -m pytest -q tests/test_review14_css_inert.py`
Expected: `@charset` remains; namespace output still contains
`url(`; the string-form test passes already.

- [ ] **Step 3: Implement the normaliser**

`_css_normalize_inert_at_rules(nodes)`:
- iterate only top-level nodes;
- drop `AtRule` with `lower_at_keyword == "charset"`;
- for `AtRule` with `lower_at_keyword == "namespace"`:
  - find the first URLToken or `url()` FunctionBlock in the prelude;
  - replace that node with a `StringToken` carrying the same value and a
    quoted representation (escape `"` and `\` consistently with
    `tinycss2.serializer.serialize_string_value`);
  - leave prefix tokens/whitespace untouched; leave string-form preludes
    untouched;
- return a tuple.

Call it at the start of `_safe_epub_css` after parsing, and make the fast
path compare the normalised node tuple with the original parsed tuple:
only return the source byte-identically when no normalisation happened.
When a change happened, serialize the normalised tuple through the
existing sanitizer path (`_css_policy_analyze`/`_css_filter_tree` or a
direct serialization if there are no findings). Do not pass normalised
CSS back through a regex.

- [ ] **Step 4: Update the old expectations**

- `tests/test_review13_css_tinycss2.py`:
  `test_namespace_uri_is_not_a_resource_reference` should assert the URI
  is still not a reference and that the output uses string form, not
  exactly the input.
- `tests/test_review12_epub_css_packaging.py` around line 107: replace
  "`@charset` ... stays" with "`@charset` is removed" and update the
  expected output.
- If any test expects `@namespace url(...)` in packaged CSS, update it to
  the string form; do not re-add `url(`.

- [ ] **Step 5: Run targeted and relevant suites**

```bash
venv/bin/python -m pytest -q tests/test_review14_css_inert.py \
  tests/test_review13_css_tinycss2.py \
  tests/test_review12_epub_css_packaging.py \
  tests/test_review12_css_corpus.py \
  tests/test_review12_epub_resource_final_validation.py
```

Expected: all pass; external references still rejected; namespace
selectors preserved.

- [ ] **Step 6: Commit**

```bash
git add lj_archiver.py tests/test_review14_css_inert.py \
  tests/test_review13_css_tinycss2.py \
  tests/test_review12_epub_css_packaging.py
git commit -m "fix: drop @charset and stringify @namespace in packaged CSS (#R14-6)"
```

## Task 2: Packaging/validator integration and docs

**Files:**
- Modify: `tests/test_review13_styling_state.py` or a packaging test only
  if it asserts raw `@charset`
- Modify: `README.md:369-382`; `README.ru.md:369-383`;
  `CHANGELOG.md` `[Unreleased]`
- Test: a real `build_year_epub` ZIP with an inline/captured stylesheet

**Interfaces:**
- Consumes: Task 1 normaliser.
- Produces: packaged `.css` members with no `@charset` and no
  `@namespace url(...)`.

- [ ] **Step 1: Add the integration assertion**

In an existing EPUB packaging test (or a new test in
`tests/test_review14_css_inert.py` using the helpers from
`tests/test_review12_epub_resource_packaging.py`), seed a stylesheet with:

```css
@charset "windows-1251";
@namespace svg url("http://www.w3.org/2000/svg");
svg|rect { fill: red }
.a { background: url(https://evil.example/x.png); color: blue }
```

Build the year book, read every `.css` member and assert:
- no `@charset`;
- no `@namespace ... url(`;
- the external `url()` is gone while `color: blue`/`svg|rect` survive;
- `_validate_epub_book(...)` returns `(True, "ok")`.

- [ ] **Step 2: Run to verify failure**

Expected before Task 1: `@charset`/namespace `url(` present. After Task 1:
assertions pass; if the validator rejects the string-form namespace,
fix the policy test expectation only if the finding is genuinely not a
resource reference.

- [ ] **Step 3: Update docs**

- README/README.ru: state that captured CSS is decoded once and packaged
  as UTF-8; `@charset` is dropped, and `@namespace` keeps its semantics
  via the CSS string form.
- CHANGELOG `[Unreleased]`: note the normalisation and that it is output
  hygiene, not a change to URL policy.

- [ ] **Step 4: Run the full suite and commit**

```bash
venv/bin/python -m pytest -q
git add lj_archiver.py tests/test_review14_css_inert.py \
  tests/test_review13_css_tinycss2.py \
  tests/test_review12_epub_css_packaging.py README.md README.ru.md \
  CHANGELOG.md
git commit -m "docs: describe packaged CSS at-rule normalisation (#R14-6)"
```

## Acceptance and rollback

- Packaged CSS contains no `@charset`; namespace URIs are strings and
  selectors that use the namespace still work; external URLs are still
  rejected; ordinary CSS remains byte-identical.
- No schema/archive change. Existing books rebuild only when their source
  generation/signature moves; a manual rebuild produces normalised CSS.
- Rollback is a normal revert; the validator remains compatible with both
  forms, so no data migration is needed.

# EPUB CSS Tokenizer and Valid-CSS Preservation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the regex/string CSS scanner with a small, dependency-free, in-repo CSS tokenizer/parser and one shared policy layer used by EPUB sanitization, style-attribute sanitization, final validation and resource discovery, so ordinary valid CSS is preserved faithfully while every external/script/resource-smuggling construct stays rejected fail-closed.

**Architecture:** Keep the monolith (`lj_archiver.py`). Add a bounded linear tokenizer, an iterative span-preserving parser producing a small rule/at-rule/declaration tree, a pure reference extractor that returns exact source spans and the declaring stylesheet base URL, and a shared policy analyzer that classifies references and emits deterministic findings/removal spans. `_safe_epub_css`, `_epub_sanitize_style_attribute`, `_epub_css_declaration_is_safe`, `_epub_css_reference_problem` and `_validate_epub_book` consume that layer. Discovery/rewrite are pure and local for the future issue #26 capture/rewrite pipeline (no fetching); findings and parser nodes are stable for issue #28 validation reuse. Accepted CSS is copied from exact source slices (never reserialized); only rejected declarations/at-rules/comments and malformed tails are removed or blanked.

**Tech Stack:** Python >=3.9, existing `lj_archiver.py` dependencies only. No new module import: use existing `typing` (`NamedTuple`, `Optional`), `urllib.parse.urljoin`/`urlsplit`, and `re` where a small marker check is needed. Offline pytest suite (`venv/bin/python -m pytest -q`), `pyflakes`, `py_compile`.

**Spec:** Forgejo issue `#27` — «[P2] EPUB CSS scanner: in-repo tokenizer and valid-CSS preservation». Base: `fc18ba3` on `master`. This plan file; no separate spec document. Related follow-ups: issue #26 (CSS resource capture/rewrite) consumes the discovery/rewrite interfaces from Task 2; issue #28 (validation reuse) consumes the shared analyzer/findings from Task 3.

## Global Constraints

- **No new dependency and no new import module.** `tests/test_review12_cross_format.py::test_no_new_default_dependencies` pins the allowed import set; do not add `dataclasses`, `collections`, `tinycss2`, or a local module. `from typing import NamedTuple, Optional` is allowed because `typing` is already imported.
- **Monolith stays.** All new pure helpers live in `lj_archiver.py` in the CSS section around lines 4422–4964. No new source file is needed; tests go in the existing `tests/` package.
- **Python >=3.9 syntax only** (use `from __future__ import annotations` already present; avoid 3.10-only runtime features).
- **Offline only.** No network, no filesystem access, no fetching in tokenizer/parser/discovery/rewrite/policy. Tests must not read `archive*/` or `.env`.
- **Fail-closed, never crash/hang.** Malformed input never raises or loops; tokenizer/parser stop at the first malformed construct, record `malformed_at`/reason, and the sanitizer truncates/drops the smallest enclosing construct. Validator returns `(False, reason)`; sanitizer returns a string; discovery returns no refs from malformed constructs.
- **No reserialization of accepted CSS.** Safe rules, at-rules, declarations, comments, whitespace, quoting, escapes inside strings, and ordering are emitted from exact original source slices. Only unsafe constructs are removed; URL rewriting replaces exact recorded spans.
- **Preserve existing public/private contracts and test expectations.** `_safe_epub_css`, `_epub_style_css_text`, `_epub_css_reference_problem`, `_epub_sanitize_style_attribute`, `_epub_css_declaration_is_safe`, `_epub_css_ref_class`, `_epub_css_member_name`, `_epub_style_css_text`, builder wiring and validator reason shapes keep their signatures/behavior where pinned by existing tests. Existing tests must stay green without weakening assertions.
- **Comment-only/all-unsafe CSS still sanitizes to empty.** Existing `test_captured_css_that_sanitizes_to_nothing_is_dropped` requires `@import ...; /* nothing else */` to package nothing; comments are preserved only when meaningful accepted CSS remains.
- **Added production lines <=88 characters.** Use the verification command in Task 6; keep new tests readable too.
- **Docs mirrored:** update `README.md`, `README.ru.md` and `CHANGELOG.md`. Do not touch stored HTML, DB schema, archive layout, or resource-capture behavior in this issue.

## Design Decisions (made here, not left to the implementer)

1. **Tokenizer model.** A single left-to-right scanner over `str` emits complete tokens with exact offsets: whitespace, comments (`/*...*/`), CDO/CDC delimiter tokens (`<!--` and `-->`, which are not comments and never cover the interior), quoted strings (CSS escapes decoded), identifiers/at-keywords/functions (escapes decoded and flagged), `url(` tokens (ASCII case-insensitive function name, quoted/unquoted value + quote kind), and single-character symbols. It is O(n), consumes at least one character per step, never backtracks, and stops on the first malformed token with `malformed_at` at the token start. It has a token cap `_CSS_MAX_TOKENS = 500_000` (existing max captured CSS is 256 KiB, so valid captured CSS is far below it) and never recurses.
2. **Parser model.** An iterative stack parser turns tokens into `rule`, `at-rule`, and `declaration` nodes with full source spans, prelude spans, value spans and child lists. It supports nested rules (`& .child {}`), at-rule blocks (`@media`, `@supports`, `@font-face`, `@keyframes` keyframe blocks, `@page`, `@layer`, unknown at-rules), declaration lists and nested parentheses/brackets/braces. At stylesheet root, CDO/CDC tokens are ignored as inert delimiters and the CSS between them is parsed normally; elsewhere they are ordinary symbols. Nesting depth is capped at `_CSS_MAX_NESTING = 64`; exceeding it or an unclosed/mismatched construct marks the smallest enclosing construct malformed, anchors its malformed node at that construct's start, records `malformed_at`/reason, and stops parsing. No recursion is used while parsing.
3. **Shared policy context.** One analyzer takes `mode` (`"stylesheet"` or `"declarations"`), optional member context (`member_paths`, `source_member`), optional legacy image stems (`available_stems`), and two context booleans: `allow_local_members` (accept a local relative reference only when it classifies `embedded`) and `allow_import` (only then may an `@import` target that classifies `embedded` survive; sanitizer always passes `False`). Default safe classes are `absent`, `internal`, `data`; `embedded` is safe only with `allow_local_members=True`. Sanitizer packaged CSS uses no member context and drops all `@import`; validator uses member context + `allow_local_members=True`, with `allow_import=True` only for packaged CSS (`where is None`), never for `<style>` text or style attributes; style attributes use `allow_local_members=True` (with `available_stems` and/or member paths); declaration checks use `mode="declarations"`.
4. **Token-aware rejections, not substring scans.** Backslash escapes outside strings are detected from token `escaped` flags (inside strings they are decoded and allowed; a URL string that decodes to an external scheme is then classified and rejected). Script constructs are detected as banned property names (`behavior`, `-moz-binding`, `-ms-behavior`, `binding`) and banned function names (`expression`, plus the resource-loading bypass list `image-set`, `-webkit-image-set`, `-moz-image-set`, `image`, `cross-fade`, `-webkit-cross-fade`, `src`). `javascript:`/`vbscript:` URLs are rejected by reference classification; a bare `javascript:` token sequence outside strings is rejected as a script construct. Ordinary strings/comments are not falsely rejected by substring matching.
5. **CSS variables.** `var()` and custom properties (`--name`) are preserved when safe, including `calc()` and fallback values. Any custom-property declaration with an unsafe reference/escape/script/banned function/invalid `var()` is unsafe; taint propagates with a linear worklist over a custom-property dependency graph (each declaration/node visited once; no repeated fixed-point rescans), and any declaration referencing a tainted custom property (or a `var()` with a non-`--` first argument) is also dropped/rejected. Custom-property names (`--Foo`) are case-sensitive and preserved exactly; only standard property/at-rule/function names are lowercased for policy matching. A `var()` fallback containing an unsafe URL/function is caught by normal token policy; `url(var(--x))` is malformed/unsafe because a `url()` target must be a literal string/unquoted URL. Safe `var(--unknown)` remains valid (CSS cascade/initial-value semantics make an undefined variable harmless and it is needed for cross-stylesheet valid CSS).
6. **Comments and CDO/CDC.** Ordinary `/*...*/` comments are tokenized, ignored for resource semantics, and preserved verbatim in accepted CSS. A comment whose raw text contains a rejected marker (`url(`, `@import`, `image-set(`, `src(`, `javascript:`, `expression(`, `behavior:`, `binding:`, `://`, or protocol-relative `//host` pattern) is an `unsafe-comment` finding: validator rejects it, sanitizer blanks it with same-length spaces. CDO/CDC (`<!--` / `-->`) are not comments: at top-level stylesheet parse they are inert delimiters and the interior is parsed, sanitized and validated normally; sanitizer preserves those delimiters only as gaps around accepted meaningful CSS (dropping them when no meaningful construct survives). If no meaningful rule/at-rule/declaration survives (comments/whitespace-only output), sanitizer returns `""`.
7. **Malformed handling.** Tokenizer stops at first malformed lexical token; parser stops at first malformed syntactic construct and anchors the malformed node at the start of the smallest construct being parsed (rule selector/at-rule prelude, declaration, or block), including unbalanced `]`/`)`/`}` during prelude/statement/value scans; `document.malformed_at` is that construct start. Sanitizer emits only complete accepted constructs before the malformed construct, drops the malformed construct (and its enclosing rule/at-rule when needed to keep braces balanced), and never emits the unchecked raw prefix from the malformed construct start onward; output is idempotent and validator-clean. Validator reports a structural `malformed` finding. Discovery extracts refs only from complete non-malformed nodes; rewrite leaves malformed tails byte-identical.
8. **Discovery and rewrite (issue #26 contract).** Discovery is a pure function of `(css_text, base_url)`; it returns one record per reference occurrence in source order with decoded value, raw slice, construct/value spans, quote kind, the declaring stylesheet `base_url`, and `resolved_url = urljoin(base_url, value)` for fetchable relative/absolute URLs (None for fragments/data/empty/base missing). It never fetches or reads files. `@import` discovery follows the grammar: the first non-whitespace/comment prelude token must be a string or `url()` target and becomes the sole `import` record; additional nested `url()` tokens in `supports()`/`layer()`/media prelude are separate `url` records and never replace the target, and a missing target is malformed/rejected. Rewriting reuses discovery spans: `_css_rewrite_references(css_text, resolver, base_url=None)` calls `resolver(ref)` once per ref in source order and replaces only exact spans, preserving all other bytes. `_css_apply_replacements` is the pure span-splice primitive.
9. **Validator messages.** `_epub_css_reference_problem` keeps the existing reason shapes so existing tests/substrings stay stable: structural/escape/script/banned-function/var/malformed/unsafe-comment findings → `"{name}: unsafe css construct{suffix}: {detail}"`; unsafe reference/forbidden import → `"{name}: unsafe css url(){suffix} ({cls}): {value!r}"` (where `suffix = f" in {where}" if where else ""`). Existing validator caller names (`style attribute`, `<style>`, packaged CSS member) and local resolution stay unchanged.
10. **Compatibility wrappers.** Keep `_epub_css_ref_class` as a thin wrapper over the shared classifier and keep `_epub_css_structural_problem`/`_css_url_candidates` as compatibility helpers over the new analyzer/discovery. Delete the old regex constants/helpers (`_EPUB_CSS_URL_RE`, `_EPUB_CSS_IMPORT_RE`, `_EPUB_CSS_FONT_SRC_RE`, `_EPUB_CSS_DANGEROUS_TOKENS`, `_epub_css_blank_comments`, `_epub_css_cut`, `_epub_css_chunk_is_safe`, `_epub_css_rewrite`) so there is no second scanner path.
11. **Data URI classification.** `_css_reference_class` normalizes the decoded scheme (leading/trailing whitespace strip, ASCII case-fold, tokenizer-decoded CSS escapes) and checks the actual scheme before any other class. A malformed scheme, or raw whitespace/control characters inside the scheme prefix before `:`, is `unsupported`; it never falls through to `internal`/`embedded`. Every value whose normalized scheme is `data` must pass `_epub_data_uri_is_safe`, otherwise it is `unsupported`. `_epub_data_uri_is_safe` requires a non-empty MIME type, rejects the SVG family (`image/svg`, including `image/svg+xml` and base64 SVG payloads), requires bounded non-empty base64 payload and rejects non-base64/oversized/empty payloads. Raw tabs/newlines or escaped scheme characters in a quoted `url("...")` therefore cannot bypass the data check.
12. **`<style>` CDATA and XML transparency.** XHTML `<style>` text may carry one matching `<![CDATA[` ... `]]>` wrapper. `_epub_unwrap_style_cdata(text)` strips exactly that outer wrapper only in `<style>` sanitizer/validator context (`_safe_epub_style_css` used by `_epub_style_css_text`, and `_epub_css_reference_problem(..., where="<style>")`) before analysis; safe inner CSS is preserved and the wrapper is not packaged. After unwrapping, any remaining `<` or `&` is rejected fail-closed: XML comments, nested CDATA fragments, processing instructions and character references cannot split `url`/`@import` tokens into unparsed markup. `_safe_epub_css` itself never unwraps; raw CDATA in a captured/packaged `.css` member is never unwrapped and remains rejected by policy/validator, including whitespace/BOM-leading or mixed CDATA/markup content in `_validate_resource_content`. Local `@import` is accepted only in packaged `.css`, never in `<style>` or a style attribute. Captured CSS validation rejects tag-like HTML/XML markup (including markup inside unquoted `url()` values and BOM-prefixed HTML) outside strings/comments and mixed CDATA markers, while top-level CDO/CDC, `<!--`/`-->` inside comments/strings and Media Queries/container range comparisons such as `(400px<width)` are accepted.
13. **XHTML sanitization and active elements.** `sanitize_xhtml` removes forbidden tags by local name (`rsplit(':', 1)[-1]`), so namespaced forms such as `svg:script`/`svg:style` cannot bypass exact-name matching. CDATA string nodes are converted to ordinary text and serialized escaped (`body.decode_contents()`), so CData cannot inject raw `<script>`/`<style>`. The final validator rejects active elements (`script`, `iframe`, `object`, `embed`, `form`, frame/applet family), `base`/`xml:base`, by local name and scans namespaced `style` elements; packaged `.css` member detection is case-insensitive, and stylesheet links must resolve to packaged `.css` members after surrounding whitespace is stripped from the href. The sanitizer removes the same legacy active tags and `base`, and strips `xml:base`.

## Review Focus

Each focus maps to named tests; all existing review12 CSS/validator/packaging/audit tests must also stay green.

1. **Bounded tokenizer/parser coverage and malformed safety** — comments, CDO/CDC delimiters (not comments), strings/escapes, functions, `url()`, at-rules, declarations, nested blocks all tokenize/parse with exact spans; malformed strings/comments/urls/blocks/trailing escapes/excess nesting never hang or raise, and malformed nodes anchor at the smallest construct start so truncation never leaks a raw prefix. [Tests: Task 1 `test_tokenizer_spans_and_decoded_values`, `test_tokenizer_escaped_identifiers_and_string_escapes`, `test_tokenizer_cdo_cdc_are_tokens_not_comments`, `test_tokenizer_malformed_input_returns_prefix_without_raising`, `test_parser_builds_nested_rules_at_rules_and_declarations`, `test_parser_rejects_excessive_nesting_and_never_raises`, `test_parser_anchors_malformed_constructs_and_truncates_cleanly`]
2. **One shared parser/policy path** — sanitizer, style-attribute sanitizer, validator and discovery call the same tokenizer/parser/analyzer rather than regex/string scans. [Tests: Task 5 `test_all_css_entry_points_share_parser_and_policy`; Task 4/5 integration tests]
3. **Valid CSS preservation** — `@media`, `@supports`, `@font-face`, safe `@keyframes`, `calc()`, safe `var()`, `unicode-range`, quoted strings with escapes/semicolons/braces, ordinary comments, whitespace, nested rules and `@charset` survive verbatim when safe. [Tests: Task 4 `test_safe_epub_css_preserves_valid_css_verbatim`; Task 6 `test_css_corpus_preserves_valid_modern_css`]
4. **Fail-closed unsafe rejection** — external/protocol-relative/`file:`/`ftp:`/other schemes, script constructs, escapes outside strings, resource-loading functions bypassing `url()`, and `var()`/custom-property smuggling are rejected across sanitizer, style attributes, validator and corpus. [Tests: Task 3 `test_policy_rejects_*`, `test_policy_var_smuggling_taints_custom_property_chains`; Task 4 `test_safe_epub_css_rejects_*`; Task 5 `test_validator_rejects_unsafe_css_in_all_carriers`; Task 6 corpus tests]
5. **Comments and comment-only CSS** — ordinary comments are preserved; comments containing unsafe markers are scrubbed/rejected; a stylesheet/attribute with only comments/whitespace sanitizes to `""` so existing packaging behavior is unchanged. [Tests: Task 4 `test_safe_epub_css_comment_only_or_all_unsafe_returns_empty`; Task 6 `test_css_corpus_comments_preserved_and_unsafe_comments_scrubbed`]
6. **Pure/local discovery and rewrite for #26** — discovery uses declaring stylesheet `base_url`, returns source-order records with exact spans/decoded values, does not fetch/read files; `@import` uses only its first non-ws/comment string/`url()` target and reports additional prelude `url()` tokens separately; rewrite via callback/mapping replaces only recorded spans and preserves all other bytes. [Tests: Task 2 `test_discover_references_*`, `test_discover_import_target_grammar_and_nested_urls`, `test_rewrite_references_*`; Task 6 `test_css_corpus_discovery_base_urls_and_rewrite_roundtrip`]
7. **Validator reuse and local resolution** — validator resolves relative refs against the declaring member, accepts local members + bounded data + fragments, allows local resolved `@import` in packaged CSS only, rejects unresolved/external/malformed, and keeps reason strings compatible. [Tests: Task 5 `test_epub_css_reference_problem_formats_shared_findings`, `test_validator_accepts_local_css_imports_members_and_safe_css`, `test_validator_rejects_*`, `test_validator_style_cdata_and_raw_css_cdata_contexts`]
8. **Bounded data URIs and local-vs-packaged context** — base64 image/font data URIs within the 4096-char bound and safe MIME prefixes are accepted; the actual scheme is normalized and every `data:` path requires `_epub_data_uri_is_safe`; raw tabs/newlines/CSS escapes in the scheme cannot bypass it; non-base64, SVG-family (including base64 SVG), empty-MIME, empty-payload, and oversized data URIs are rejected; sanitizer keeps only internal/data in packaged CSS (local refs dropped unless resolved by member context); style attributes keep resolvable local images. [Tests: Task 2 `test_css_reference_class_vocabulary_and_data_uri_bounds`; Task 3 `test_policy_accepts_local_member_fragments_and_bounded_data_by_context`, `test_policy_data_uri_scheme_normalization_and_svg_rejection`; Task 6 `test_css_corpus_bounded_data_uri_limits_and_mime`]
9. **No new dependency, monolith, line length, docs** — no new import module; added production lines <=88 chars; README/README.ru/CHANGELOG describe tokenizer/parser limits and no new dependency. [Tests: full suite including `test_no_new_default_dependencies`; Task 6 verification]
10. **Existing regression surface unchanged** — existing `_safe_epub_css`, style-attribute, validator, builder/packaging and audit-regression tests pass unchanged; comment-only captured CSS still drops. [Tests: existing `tests/test_review12_epub_css_packaging.py`, `tests/test_review12_audit_regressions.py`, `tests/test_review12_epub_resource_final_validation.py`, `tests/test_review12_epub_resource_packaging.py`; Task 6 full suite]
11. **CSS variable case and linear taint** — custom-property names are case-sensitive and preserved exactly (`--Foo` != `--foo`), standard property/at-rule/function names are lowercased only for matching; taint propagates once per dependency via a worklist, not repeated fixed-point rescans, with findings computed from one policy pass. [Tests: Task 3 `test_policy_custom_property_names_are_case_sensitive_and_linear_taint`; Task 6 `test_css_corpus_var_smuggling_and_safe_custom_properties`]
12. **CDO/CDC and `<style>` CDATA context** — CDO/CDC are inert top-level delimiters, not comments; content between them is parsed and checked; XHTML `<style>` CDATA is unwrapped only for sanitizer/validator style contexts (`_safe_epub_style_css` and `_epub_css_reference_problem` with `where="<style>"`) and the wrapper is not packaged; raw CDATA in packaged `.css` remains rejected, including whitespace-leading captured CSS. [Tests: Task 1 `test_tokenizer_cdo_cdc_are_tokens_not_comments`; Task 4 `test_cdo_cdc_delimiters_do_not_hide_unsafe_css`, `test_style_cdata_wrapper_unwrapped_only_for_style_context`; Task 5 `test_validator_style_cdata_and_raw_css_cdata_contexts`; Task 6 corpus]

---

### Task 1: Bounded CSS tokenizer and span-preserving parser

**Files:**
- Modify: `lj_archiver.py` (insert the new tokenizer/parser/constants after `_epub_resolved_member`, around line 4497; keep the existing CSS section below it until Task 2–4 replace the old scanner helpers; keep added lines <=88 chars)
- Create: `tests/test_review12_css_tokenizer.py`

**Interfaces:**
```python
_CSS_MAX_TOKENS = 500_000
_CSS_MAX_NESTING = 64

class _CssToken(NamedTuple):
    kind: str          # ws|comment|cdo|cdc|string|ident|at|function|url|symbol
    start: int         # inclusive source offset
    end: int           # exclusive source offset
    value: str         # decoded ident/at/function/string/url value; raw slice for ws/comment/symbol
    value_start: int   # inner content start for string/url; == start otherwise
    value_end: int     # inner content end for string/url; == end otherwise
    quote: str         # "'" or '"' for quoted string/url; "" otherwise
    escaped: bool      # True iff a backslash escape occurred outside a string

class _CssTokenStream(NamedTuple):
    tokens: tuple      # complete tokens covering text[:malformed_at]
    malformed_at: Optional[int]  # start offset of first malformed construct, or None
    malformed_reason: str        # "" when malformed_at is None

class _CssNode:
    __slots__ = ("kind", "name", "start", "end", "prelude_start",
                 "prelude_end", "value_start", "value_end",
                 "body_start", "body_end", "children", "malformed")
    # kind: "rule" | "at-rule" | "declaration"
    # name: lower-case at-rule name or declaration property; "" for a rule
    # start/end: exact full source span (includes ';' or '{...}' where present)
    # prelude_start/prelude_end: selector/at-rule prelude or property span
    # value_start/value_end: raw declaration value between ':' and terminator, else None
    # body_start/body_end: inner block offsets just after '{' / at '}', else None
    # children: tuple[_CssNode, ...] for rule/at-rule blocks; () for declarations
    # malformed: True when parsing of this node hit a malformed construct

class _CssDocument(NamedTuple):
    source: str
    tokens: tuple
    children: tuple    # complete top-level nodes; a malformed node may be last
    malformed_at: Optional[int]
    malformed_reason: str

def _css_tokenize(text) -> _CssTokenStream:
    """Linear tokenizer; coerces str(text or ""), never raises/hangs.
    Stops at first malformed token: tokens cover the valid prefix and
    malformed_at is that token's start offset (reason non-empty)."""

def _css_parse(text, *, declarations_only: bool = False) -> _CssDocument:
    """Iterative parser over _css_tokenize(text). Never raises/hangs.
    declarations_only=True parses a style-attribute declaration list;
    at-rules/rules there are malformed. Depth > _CSS_MAX_NESTING or
    unbalanced/mismatched constructs mark the enclosing node malformed
    and stop parsing. Complete nodes before the malformed construct
    remain in document.children; tokens cover the valid prefix."""
```

- [ ] **Step 1: Write failing tests**

Create `tests/test_review12_css_tokenizer.py` (top imports: `import pytest`
and `import lj_archiver`) with these exact tests:

```python
def test_tokenizer_spans_and_decoded_values():
    css = ('/* note */ @media screen { .a { color: red; '
           'content: "a;b\\2014"; width: calc(100% - var(--gap)); '
           'background: url(../images/x.png) } }')
    stream = lj_archiver._css_tokenize(css)
    assert stream.malformed_at is None
    assert "".join(css[t.start:t.end] for t in stream.tokens) == css
    kinds = [t.kind for t in stream.tokens]
    assert "comment" in kinds and "at" in kinds and "function" in kinds
    assert "string" in kinds and "url" in kinds
    strings = [t for t in stream.tokens if t.kind == "string"]
    assert strings[0].value == "a;b\u2014"
    assert strings[0].quote == '"'
    assert strings[0].value_start == css.index('a;b')  # inner content
    urls = [t for t in stream.tokens if t.kind == "url"]
    assert urls[0].value == "../images/x.png"
    assert urls[0].quote == ""
    assert urls[0].escaped is False

def test_tokenizer_escaped_identifiers_and_string_escapes():
    css = (r'@\69 mport "https://e/x.css"; '
           r'.x{background-image:\75\72\6c(https://e/a.png); '
           r'content:"\2014"}')
    stream = lj_archiver._css_tokenize(css)
    assert stream.malformed_at is None
    at = [t for t in stream.tokens if t.kind == "at"][0]
    assert at.value == "import" and at.escaped is True
    fn = [t for t in stream.tokens if t.kind == "function"][0]
    assert fn.value.lower() == "url" and fn.escaped is True
    strings = [t for t in stream.tokens if t.kind == "string"]
    assert strings[-1].value == "\u2014" and strings[-1].escaped is False

@pytest.mark.parametrize("malformed", [
    "/*", '"abc', "'abc", "url(https://e/x", "url(a b)", "url(a",
    "a\\", 'a{"b\nc"}', 'url(a"b)',
])
def test_tokenizer_malformed_input_returns_prefix_without_raising(malformed):
    stream = lj_archiver._css_tokenize(malformed)
    assert stream.malformed_at is not None
    assert stream.malformed_reason
    assert all(0 <= t.start <= t.end <= stream.malformed_at
               for t in stream.tokens)

def test_parser_builds_nested_rules_at_rules_and_declarations():
    css = ('@media screen { .a { color: red; '
           '& .b { margin: 0 auto } } } '
           '@font-face { font-family: X; src: url(data:font/woff2;base64,d09GMg==) } '
           '@keyframes fade { from { opacity: 0 } 50% { opacity: .5 } }')
    doc = lj_archiver._css_parse(css)
    assert doc.malformed_at is None
    assert [n.kind for n in doc.children] == ["at-rule", "at-rule", "at-rule"]
    media = doc.children[0]
    assert media.name == "media"
    rule = media.children[0]
    assert rule.kind == "rule" and rule.children[0].kind == "declaration"
    assert rule.children[0].name == "color"
    assert css[rule.children[0].value_start:rule.children[0].value_end].strip() == "red"
    nested = rule.children[1]
    assert nested.kind == "rule" and nested.children[0].name == "margin"
    face = doc.children[1]
    assert face.name == "font-face"
    assert [d.name for d in face.children] == ["font-family", "src"]
    keyframes = doc.children[2]
    assert keyframes.name == "keyframes"
    assert all(c.kind == "rule" for c in keyframes.children)

def test_parser_rejects_excessive_nesting_and_never_raises():
    css = ".a{" * 100 + "color:red" + "}" * 100
    doc = lj_archiver._css_parse(css)
    assert doc.malformed_at is not None
    assert "nesting" in doc.malformed_reason.lower()
    for bad in ("", "{", "}", "a{b", "a{color:red", "@media{",
                'a{content:"unterminated}', "url(a b)", "a{color:red}}"):
        result = lj_archiver._css_parse(bad)
        assert isinstance(result, lj_archiver._CssDocument)

def test_parser_preserves_valid_modern_css_spans():
    css = ('@charset "utf-8";\n'
           '@supports (display: grid) { .g { display: grid; '
           'gap: calc(1rem + var(--gap, 2px)) } }\n'
           '@font-face { font-family: X; '
           'unicode-range: U+0000-00FF; src: url(#frag) }\n'
           '/* keep */ .outer { color: red; & > .inner { color: blue } }')
    doc = lj_archiver._css_parse(css)
    assert doc.malformed_at is None
    assert all(doc.source[n.start:n.end] for n in doc.children)
    assert any(n.name == "charset" for n in doc.children)
    supports = [n for n in doc.children if n.name == "supports"][0]
    assert supports.children[0].children[1].name == "gap"
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: FAIL (`AttributeError`/`ImportError` for `_css_tokenize`, `_css_parse`, token/node classes).

- [ ] **Step 3: Implement tokenizer/parser**

Implement the constants, token/stream/node/document types and `_css_tokenize`/`_css_parse` exactly per Interfaces. Requirements:
- Tokenizer handles `/*...*/` comments (unterminated → malformed at `/*`), CDO/CDC delimiter tokens (`<!--` / `-->`, not comments), whitespace, strings (decoded CSS escapes; unescaped newline/EOF → malformed at quote), identifiers/at-keywords/functions with decoded escapes and `escaped=True` when a backslash occurred outside strings, `url(` tokens (ASCII case-insensitive name, quoted or unquoted, trimmed value, quote kind, inner value span; missing `)`/bad unquoted char/control → malformed at `url` start; unquoted escapes decoded and `escaped=True`), and single-character symbols. Consume at least one char per loop iteration; stop if token count reaches `_CSS_MAX_TOKENS` with reason `"token limit"`.
- Treat a `url` identifier followed only by whitespace/comments and then `(` as a conservative bad-url/malformed construct when not tokenized as a `url`/function token (so old `url (https://...)` forms cannot slip through).
- Parser builds nodes iteratively with an explicit stack. In stylesheet mode root accepts rules/at-rules (top-level stray `;`/whitespace is skipped); in a block accept declarations and nested rules/at-rules (a `{` before top-level `;`/`}` starts a nested rule; otherwise a top-level `:` makes a declaration). Declaration property must be a non-empty ident/custom property (`--...`); value spans track balanced parentheses/brackets/braces. At-rule prelude ends at top-level `;` or `{`; `@import` etc are generic nodes. Keyframe selectors (`from`, `50%`) become nested rules. Missing terminators/unbalanced brackets/unclosed blocks/depth > `_CSS_MAX_NESTING` mark the enclosing node malformed, set `malformed_at`/reason, append the malformed node and stop parsing.
- Do not add any imports.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: PASS. Existing suite still green (new helpers are not wired yet).

---

### Task 2: Pure/local reference discovery and span-based rewrite API

**Files:**
- Modify: `lj_archiver.py` (after the Task 1 parser, before the policy section; keep `_epub_css_ref_class`/`_classify_epub_image_ref` compatibility wrappers)
- Test: `tests/test_review12_css_tokenizer.py`

**Interfaces:**
```python
class _CssReference(NamedTuple):
    kind: str          # "url" | "import" | "src-string"
    value: str         # decoded target (CSS string escapes decoded; unquoted url trimmed)
    raw: str           # css_text[value_start:value_end]
    start: int         # whole reference construct: url(...) token, import string, or src string
    end: int
    value_start: int   # replaceable target content span (inside quotes for quoted forms)
    value_end: int
    quote: str         # "'" or '"' for quoted forms; "" for unquoted url()
    base_url: Optional[str]       # declaring stylesheet base URL passed by caller
    resolved_url: Optional[str]   # urljoin(base_url, value) for fetchable refs, else None

def _css_discover_references(css_text, base_url=None) -> list[_CssReference]:
    """Pure, local, deterministic extraction from complete parsed nodes.
    One record per occurrence in source order (no dedupe); no network,
    filesystem, or global state. Malformed tails contribute no refs.
    resolved_url is None for empty/fragment/data values, missing
    base_url, or urljoin ValueError; otherwise urljoin(base_url, value).
    Kinds: url() -> "url"; @import target (url() or string) -> "import";
    bare string directly in a `src` declaration -> "src-string"."""

def _css_apply_replacements(css_text, replacements) -> str:
    """Splice (start, end, replacement_text) spans right-to-left after
    validating bounds/non-overlap; invalid input raises ValueError.
    No-op returns css_text unchanged."""

def _css_rewrite_references(css_text, resolver, *, base_url=None) -> str:
    """Call resolver(ref) once per discovered ref in source order;
    None leaves it unchanged; a str is a decoded replacement target
    value. Reuses discovery spans; never reserializes the rest.
    Quoted contexts keep their quote and escape backslash/quote/
    control chars; unquoted url() stays unquoted only when the
    replacement contains none of whitespace, quotes, '()', backslash,
    control chars, ';', ',' or '=', otherwise the whole url(...) is
    replaced by a quoted form. Non-str/None return raises TypeError.
    Malformed tail untouched."""
```

- [ ] **Step 1: Write failing tests** (append to `tests/test_review12_css_tokenizer.py`)

```python
def test_discover_references_kinds_values_and_spans():
    css = ('@import "css/base.css" screen; '
           '@import url(../x.css); '
           '.a{background:url("../img/a.png"); color:red} '
           '@font-face{src:url(../fonts/f.woff2) format("woff2"), '
           'url(data:font/woff2;base64,d09GMg==)} '
           '.b{src:"../fonts/g.woff2"}')
    refs = lj_archiver._css_discover_references(css)
    assert [r.kind for r in refs] == [
        "import", "import", "url", "url", "url", "src-string"]
    assert [r.value for r in refs] == [
        "css/base.css", "../x.css", "../img/a.png", "../fonts/f.woff2",
        "data:font/woff2;base64,d09GMg==", "../fonts/g.woff2"]
    assert refs[0].quote == '"' and refs[1].quote == ""
    assert refs[2].quote == '"'
    for r in refs:
        assert css[r.start:r.end].startswith(("url(", '"', "'"))
        assert css[r.value_start:r.value_end] == r.raw
    assert lj_archiver._css_discover_references(css) == refs

def test_discover_references_uses_declaring_stylesheet_base_url():
    base = "https://example.test/static/css/main.css"
    css = ('.a{background:url(../img/a.png)} '
           '.b{background:url(//cdn.test/x.png)} '
           '.c{background:url(data:image/png;base64,iVBORw0KGgo=)} '
           '.d{background:url(#frag)}')
    refs = lj_archiver._css_discover_references(css, base_url=base)
    assert all(r.base_url == base for r in refs)
    assert refs[0].resolved_url == "https://example.test/static/img/a.png"
    assert refs[1].resolved_url == "https://cdn.test/x.png"
    assert refs[2].resolved_url is None and refs[3].resolved_url is None
    assert all(r.resolved_url is None for r in
               lj_archiver._css_discover_references(css))

def test_discover_references_ignores_inert_strings_and_comments():
    css = ('/* url(https://e/x.png) */ .a{content:"url(https://e/x)"; '
           'width:calc(100% - var(--gap)); unicode-range:U+0000-00FF}')
    assert lj_archiver._css_discover_references(css) == []

def test_discover_references_decodes_string_escapes_and_drops_malformed_tail():
    css = r'.a{background:url("https\3a //evil.example/a")} .b{'
    refs = lj_archiver._css_discover_references(css)
    assert len(refs) == 1
    assert refs[0].value == "https://evil.example/a"
    assert refs[0].resolved_url is None
    assert lj_archiver._css_discover_references(
        ".a{background:url(https://evil.example/a") == []

def test_rewrite_references_preserves_untouched_source_bytes():
    css = ('/* keep */ @media screen { .a { color: red; '
           'background: url("../img/a.png"); width: calc(100% - var(--gap)) '
           '} .b { background: url(https://e/x.png) } }')
    calls = []
    def resolver(ref):
        calls.append((ref.kind, ref.value, ref.resolved_url))
        if ref.value == "../img/a.png":
            return "../assets/a.png"
        return None
    out = lj_archiver._css_rewrite_references(
        css, resolver, base_url="https://e.test/css/main.css")
    assert calls[0] == ("url", "../img/a.png",
                        "https://e.test/img/a.png")
    assert '"../assets/a.png"' in out
    assert out.replace('"../assets/a.png"', '"../img/a.png"') == css
    assert lj_archiver._css_rewrite_references(css, lambda r: None) == css

def test_rewrite_references_quotes_or_escapes_replacements():
    css = '.a{background:url(../a.png)} .b{background:url(../b.png)}'
    out = lj_archiver._css_rewrite_references(
        css, lambda r: 'data:image/png;base64,QQ==' if r.value == "../a.png"
        else 'has space)')
    assert 'url("data:image/png;base64,QQ==")' in out
    assert 'url("has space)")' in out
    # unquoted safe replacement stays unquoted
    out2 = lj_archiver._css_rewrite_references(
        css, lambda r: "../x.png")
    assert "url(../x.png)" in out2

def test_apply_replacements_rejects_overlap_and_bad_bounds():
    assert lj_archiver._css_apply_replacements(
        "abcdef", [(1, 3, "X"), (4, 5, "Y")]) == "aXdeYf"
    for edits in ([(1, 4, "X"), (2, 3, "Y")], [(-1, 1, "X")],
                  [(0, 99, "X")]):
        with pytest.raises(ValueError):
            lj_archiver._css_apply_replacements("abcdef", edits)
```

Also add `test_css_reference_class_vocabulary_and_data_uri_bounds`:
- `_epub_css_ref_class` (or `_css_reference_class`) returns `absent` for `None`/blank, `internal` for `#frag`, `external` for `https://...`/`//host/...`, `unsupported` for `file:`, `ftp:`, `javascript:`, `blob:`, unsafe/oversized data, `data` for bounded base64 image/font data, `embedded` for `../images/x.png` with `member_paths`/`source_member` and for `images/x.png` with `available_stems`, `relative-unresolved` for missing local member/escaping `../`.

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: FAIL (new discovery/rewrite/classifier symbols missing).

- [ ] **Step 3: Implement discovery/rewrite/classifier**

- Implement `_css_discover_references` by parsing with `_css_parse`, walking complete non-malformed nodes in source order, and extracting:
  - `url` tokens anywhere in complete nodes: kind `"url"`, except the target of an `@import`;
  - for an `@import` prelude, the first non-whitespace/comment token when it is a string or `url()` token: kind `"import"` (never replaced by nested `url()` tokens in `supports()`/`layer()`/media prelude, which remain separate `url` records);
  - string tokens that are direct children of a declaration value (not inside any function call such as `format()`) whose property name is `src`: kind `"src-string"`.
  - Decode values already done by tokenizer; set spans from token `start/end` and `value_start/value_end`, `raw`, `quote`, `base_url`, `resolved_url` per Interfaces. Skip malformed nodes/tails. Never dedupe occurrences.
- Implement `_css_apply_replacements` with sorted bounds validation and right-to-left splicing.
- Implement `_css_rewrite_references` using discovery + callback + CSS escaping for quoted contexts and quoted fallback for unsafe unquoted values.
- Add `_css_reference_class(value, available_stems=None, member_paths=None, source_member=None)` with the existing `_epub_css_ref_class` logic (data bounds via `_epub_data_uri_is_safe`, URL classification via `_classify_epub_image_ref`), and make `_epub_css_ref_class` delegate to it. Keep `_epub_resolved_member` behavior unchanged.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: PASS.

---

### Task 3: Shared CSS policy analyzer (escapes, references, banned functions, vars, comments)

**Files:**
- Modify: `lj_archiver.py` (insert policy analyzer after discovery/classifier; replace `_EPUB_CSS_*` regex/token constants with token sets as needed)
- Test: `tests/test_review12_css_tokenizer.py`

**Interfaces:**
```python
_CSS_POLICY_SAFE_REF_CLASSES = {"absent", "internal", "data"}
_CSS_BANNED_FUNCTIONS = frozenset({
    "image-set", "-webkit-image-set", "-moz-image-set",
    "image", "cross-fade", "-webkit-cross-fade", "src",
})
_CSS_SCRIPT_FUNCTIONS = frozenset({"expression"})
_CSS_SCRIPT_PROPERTIES = frozenset({
    "behavior", "-moz-binding", "-ms-behavior", "binding",
})

class _CssFinding(NamedTuple):
    code: str      # malformed|unsafe-comment|escape|script|banned-function|
                   # var-smuggle|unsafe-reference|forbidden-import
    detail: str
    start: int     # removal/finding span: declaration, rule/at-rule, or comment
    end: int
    value: Optional[str] = None
    ref_class: Optional[str] = None

class _CssAnalysis(NamedTuple):
    document: _CssDocument
    references: tuple      # _CssReference occurrences, source order
    findings: tuple        # _CssFinding, sorted by (start, end, code, detail)
    tainted_vars: frozenset  # custom property names tainted by unsafe chains

def _css_policy_analyze(css_text, *, mode="stylesheet",
                        available_stems=None, member_paths=None,
                        source_member=None, allow_local_members=False,
                        allow_import=False) -> _CssAnalysis:
    """Single shared policy pass over _css_parse(css_text, ...). Never
    raises/hangs. A finding's start/end is the construct to remove or
    reject: declaration span for declaration-level issues, rule/at-rule
    span for prelude/import issues, comment span for unsafe comments.
    Safe ref classes are _CSS_POLICY_SAFE_REF_CLASSES plus "embedded"
    iff allow_local_members. @import requires allow_import=True and a
    target classified "embedded"; otherwise finding forbidden-import
    (or unsafe-reference for a bad target)."""

def _css_policy_problem(css_text, **kwargs) -> Optional[_CssFinding]:
    """First finding of _css_policy_analyze, or None."""
```

Policy behavior to implement exactly:
- **Malformed:** any `document.malformed_at`/malformed node → `malformed` finding covering the malformed node (or from `malformed_at` to end when no node); detail is `malformed_reason`. Parser/analyzer never raises.
- **Escapes:** any token with `escaped=True` outside strings (ident/at/function/unquoted url) → `escape` finding (`"css escape outside string"`) on the enclosing declaration/rule/at-rule. Inside-string escapes are allowed; decoded string URLs are still classified (so `url("https\3a //evil")` becomes an external reference finding).
- **Script/banned:** declaration property lower in `_CSS_SCRIPT_PROPERTIES` or function name lower in `_CSS_SCRIPT_FUNCTIONS` → `script`; a bare unquoted `javascript:`/`vbscript:` token sequence outside strings → `script`; function name lower in `_CSS_BANNED_FUNCTIONS` → `banned-function` (`unsupported css function 'image-set('` etc). Ignore these names inside strings/comments except URL value classification.
- **References:** every discovered reference (including inside custom-property values and `var()` fallbacks) is classified with `_css_reference_class(ref.value, available_stems, member_paths, source_member)`. A class not in safe classes (or not `embedded` for `@import`) → `unsafe-reference` finding with `value=ref.value`, `ref_class=cls`, detail `f"unsafe reference ({cls}): {ref.value!r}"`; if an `@import` has `allow_import=False`, emit `forbidden-import` on the at-rule instead (detail `"@import is not allowed"`, value target). An unquoted `url()` target that contains `var()`/nested tokens is rejected as malformed by the policy layer (the tokenizer consumes balanced parens only to recover the rest of the sheet). `@import` target must be a string/url token; otherwise malformed/unsafe.
- **Variables:** collect custom-property declarations (`--name`, preserving exact case); validate every `var(` function has a first argument ident starting with `--` and length > 2, optional comma fallback, and balanced tokens; invalid → `var-smuggle` (`"invalid var()"`). Initial tainted names are custom properties whose declaration has any finding; propagate taint once per dependency through a linear worklist over the dependency graph (each declaration/node visited once; no repeated fixed-point rescans) and preserve case when matching `--name`. Every declaration (including custom props) referencing a tainted name gets a `var-smuggle` finding on its span (`f"unsafe css variable {name}"`); a `var()` fallback containing an unsafe URL/function is already caught by reference/function findings. Safe `var()`/custom properties/`calc()`/undefined safe variables pass.
- **Comments:** inspect comment tokens; if lowercased raw comment contains any of `url(`, `@import`, `image-set(`, `src(`, `javascript:`, `expression(`, `behavior:`, `binding:`, `://`, or a protocol-relative `//` followed by an alphanumeric host char, emit `unsafe-comment` (`"comment contains unsafe reference"`) with the comment span. Ordinary comments produce no finding.
- **Ordering:** findings sorted deterministically by `(start, end, code, detail)`; `_css_policy_problem` returns the first.

- [ ] **Step 1: Write failing tests** (append to `tests/test_review12_css_tokenizer.py`)

```python
def test_policy_rejects_escapes_outside_strings_and_allows_string_escapes():
    for css in (
        r".x{background-image:\75\72\6c(https://evil.example/a.png)}",
        r'@\69 mport "https://evil.example/x.css"; .x{color:red}',
        r'.x{background:url("https\3a //evil.example/a")}',
    ):
        analysis = lj_archiver._css_policy_analyze(css)
        assert analysis.findings, css
        assert any(f.code in ("escape", "unsafe-reference")
                   for f in analysis.findings)
    safe = r'.x{content:"\2014"; color:red}'
    assert lj_archiver._css_policy_problem(safe) is None
    assert lj_archiver._css_policy_problem(
        r'.x{background-image:\75\72\6c(https://e/a)}') is not None

def test_policy_rejects_external_protocol_relative_file_ftp_and_unresolved():
    bad = ("https://e/a.png", "HTTPS://e/a.png", "//e/a.png",
           "file:///tmp/a.png", "ftp://e/a.png", "blob:e/a",
           "about:blank", "images/missing.png")
    for value in bad:
        css = f".x{{background:url({value})}}"
        finding = lj_archiver._css_policy_problem(css)
        assert finding is not None and finding.code == "unsafe-reference", value
        assert finding.ref_class in ("external", "unsupported",
                                     "relative-unresolved")
    assert lj_archiver._css_policy_problem(
        ".x{background:url(https://e/a)}") is not None
    assert lj_archiver._css_policy_problem(
        ".x{background:url(#frag)}") is None
    assert lj_archiver._css_policy_problem(
        ".x{background:url(data:image/png;base64,iVBORw0KGgo=)}") is None

def test_policy_rejects_banned_functions_and_script_constructs():
    for css in (
        '.x{background-image:image-set("https://e/a.png" 1x)}',
        '.x{background-image:-webkit-image-set("https://e/a.png" 1x)}',
        '.x{background-image:image("https://e/a.png")}',
        '.x{background-image:cross-fade(url(#a), url(#b), 50%)}',
        '.x{background-image:src("https://e/a.png")}',
        ".x{width:expression(alert(1))}",
        ".x{behavior:url(x.htc)}",
        ".x{-moz-binding:url(x.xml)}",
        ".x{background:javascript:alert(1)}",
    ):
        assert lj_archiver._css_policy_problem(css) is not None, css
    assert lj_archiver._css_policy_problem(
        ".x{content:'image-set(not a function)'; width:calc(1px + 2px)}"
    ) is None

def test_policy_accepts_local_member_fragments_and_bounded_data_by_context():
    css = (".a{background:url(../images/x.png)} "
           ".b{background:url(#frag)} "
           ".c{background:url(data:image/png;base64,iVBORw0KGgo=)}")
    assert lj_archiver._css_policy_problem(css) is not None
    assert lj_archiver._css_policy_problem(
        css, member_paths={"EPUB/images/x.png"},
        source_member="EPUB/styles/a.css", allow_local_members=True) is None
    assert lj_archiver._css_policy_problem(
        ".a{background:url(../images/missing.png)}",
        member_paths={"EPUB/images/x.png"},
        source_member="EPUB/styles/a.css", allow_local_members=True) is not None
    assert lj_archiver._css_policy_problem(
        '@import url("child.css");',
        member_paths={"EPUB/styles/child.css"},
        source_member="EPUB/styles/a.css", allow_local_members=True,
        allow_import=False) is not None
    assert lj_archiver._css_policy_problem(
        '@import url("child.css");',
        member_paths={"EPUB/styles/child.css"},
        source_member="EPUB/styles/a.css", allow_local_members=True,
        allow_import=True) is None

def test_policy_var_smuggling_taints_custom_property_chains():
    bad = (":root{--bg:url(https://evil.example/a.png)} "
           ".a{background:var(--bg)}")
    analysis = lj_archiver._css_policy_analyze(bad)
    assert "--bg" in analysis.tainted_vars
    assert any(f.code in ("unsafe-reference", "var-smuggle")
               for f in analysis.findings)
    chain = (":root{--a:var(--bad);--bad:url(https://evil.example/a)} "
             ".x{background:var(--a); color:red}")
    a2 = lj_archiver._css_policy_analyze(chain)
    assert {"--bad", "--a"} <= set(a2.tainted_vars)
    for css in (
        ".x{background:var(--x, url(https://evil.example/a))}",
        ".x{background:url(var(--x))}",
        ".x{background:var(not-a-custom-prop)}",
    ):
        assert lj_archiver._css_policy_problem(css) is not None, css
    safe = (":root{--gap:4px;--color:red} "
            ".x{width:calc(100% - var(--gap)); color:var(--color, red)}")
    assert lj_archiver._css_policy_problem(safe) is None
    assert lj_archiver._css_policy_problem(
        ".x{color:var(--unknown-from-elsewhere)}") is None

def test_policy_scrubs_or_rejects_unsafe_comments_only():
    assert lj_archiver._css_policy_problem(
        "/* ordinary note */ .x{color:red}") is None
    bad = lj_archiver._css_policy_problem(
        "/* url(https://evil.example/x) */ .x{color:red}")
    assert bad is not None and bad.code == "unsafe-comment"
    assert lj_archiver._css_policy_problem(
        "/* see https://evil.example/x */") is not None
    assert lj_archiver._css_policy_problem(
        "/* see //cdn.evil.example/x */") is not None

def test_policy_preserves_safe_modern_css_and_at_rules():
    css = ('@charset "utf-8"; @media screen { .a { color: red } } '
           '@supports (display: grid) { .g { display: grid } } '
           '@font-face { font-family: X; unicode-range: U+0000-00FF; '
           'src: url(data:font/woff2;base64,d09GMg==) } '
           '@keyframes fade { from { opacity: 0 } 50% { opacity: .5 } } '
           '.outer { width: calc(100% - var(--gap)); '
           '& > .inner { content: "a;b\\2014" } }')
    assert lj_archiver._css_policy_problem(css) is None
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: FAIL (policy symbols missing).

- [ ] **Step 3: Implement `_css_policy_analyze` / `_css_policy_problem`**

Implement all findings/context/variable/comment rules exactly per Interfaces and behavior bullets. Use parser nodes/tokens and discovery extraction; do not regex-scan CSS. Keep `_epub_css_ref_class` delegating to `_css_reference_class`. Define `_EPUB_CSS_BANNED_FUNCTIONS` if legacy code references it as a tuple/frozenset derived from `_CSS_BANNED_FUNCTIONS`; remove substring dangerous-token scanning.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: PASS.

---

### Task 4: Sanitizer and style-attribute integration via shared analyzer

**Files:**
- Modify: `lj_archiver.py` (replace `_epub_css_declaration_is_safe`, `_epub_sanitize_style_attribute`, `_safe_epub_css` and old regex/string scanner helpers in lines ~4570–4964; keep public wrapper names/signatures)
- Test: `tests/test_review12_css_tokenizer.py`

**Interfaces:**
```python
def _safe_epub_css(css_text) -> str:
    """Sanitized stylesheet from exact accepted source slices.
    - parses/analyzes with mode="stylesheet", allow_local_members=False,
      allow_import=False (no member context);
    - preserves safe rules/at-rules/declarations/comments/whitespace/
      nested rules/@media/@supports/@font-face/safe @keyframes/calc()/
      var()/unicode-range/quoted strings verbatim;
    - drops unsafe declarations only, drops @import at any depth, drops
      rules/at-rules whose prelude/body is invalid or whose body becomes
      empty, blanks unsafe comments with same-length spaces;
    - malformed input drops the smallest enclosing construct and
      truncates at the malformed point; never raises;
    - returns "" when no accepted rule/at-rule/declaration remains
      (comments/whitespace-only output is discarded)."""

def _epub_sanitize_style_attribute(value, available_stems=None,
                                   member_paths=None,
                                   source_member=None) -> str:
    """Declaration-list sanitizer using _css_policy_analyze(
    mode="declarations", available_stems=..., member_paths=...,
    source_member=..., allow_local_members=True). Drops unsafe and
    malformed declarations, preserves safe declaration source slices
    trimmed, rejoins with "; " (existing contract), blanks unsafe
    comments, returns "" when none survive. Never raises."""

def _epub_css_declaration_is_safe(declaration, available_stems=None,
                                  member_paths=None,
                                  source_member=None) -> bool:
    """True iff the declaration list text has no findings and is not
    malformed under mode="declarations" with allow_local_members=True."""

def _epub_css_structural_problem(text) -> Optional[str]:
    """Compatibility wrapper: detail of first finding from
    _css_policy_problem(str(text or ""), mode="stylesheet"), else None."""

def _css_url_candidates(text) -> list[str]:
    """Compatibility wrapper: unique decoded values from
    _css_discover_references(str(text or "")), preserving first order."""
```

- [ ] **Step 1: Write failing tests** (append to `tests/test_review12_css_tokenizer.py`)

```python
def test_safe_epub_css_preserves_valid_css_verbatim():
    css = (
        '@charset "utf-8";\n'
        '/* keep this comment */\n'
        '@media screen { .a { color: red; margin: 0 auto } }\n'
        '@supports (display: grid) { .g { display: grid; '
        'gap: calc(1rem + var(--gap, 2px)) } }\n'
        '@font-face { font-family: X; unicode-range: U+0000-00FF; '
        'src: url(data:font/woff2;base64,d09GMg==) }\n'
        '@keyframes fade { from { opacity: 0 } 50% { opacity: .5 } }\n'
        '.outer { color: var(--color, red); content: "a;b\\2014"; '
        '& > .inner { background: url(#frag) } }\n')
    assert lj_archiver._safe_epub_css(css) == css

def test_safe_epub_css_drops_only_unsafe_declarations_and_imports():
    css = (".a{color:red;background:url(https://evil.example/a);"
           "font-size:12pt} "
           "@media print{@import url(https://evil.example/x.css);"
           ".b{background:url(https://evil.example/b);color:blue}} "
           ".c{background:url(https://evil.example/c)}")
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out and "font-size:12pt" in out
    assert "color:blue" in out
    assert "evil.example" not in out and "@import" not in out
    assert ".c" not in out and "background" not in out

def test_safe_epub_css_rejects_escapes_banned_functions_and_var_smuggling():
    css = (
        r'.a{background-image:\75\72\6c(https://evil.example/a); color:red} '
        '.b{background-image:image-set("https://evil.example/b" 1x); '
        'color:blue} '
        ':root{--u:url(https://evil.example/u);--v:var(--u)} '
        '.c{background:var(--v); color:green} '
        '.d{background:var(--ok, url(https://evil.example/d)); color:black} '
        '.e{width:calc(100% - var(--gap)); color:white}')
    out = lj_archiver._safe_epub_css(css)
    assert "evil.example" not in out
    assert "image-set" not in out and "var(--v)" not in out
    assert "color:red" in out and "color:blue" in out
    assert "color:green" in out and "color:black" in out
    assert "color:white" in out and "calc(100% - var(--gap))" in out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None

def test_safe_epub_css_malformed_input_truncates_and_is_idempotent():
    for css in (
        ".a{color:red}.b{background:url(https://evil.example/x",
        '.a{color:red}.b{content:"unterminated https://evil.example/x}',
        ".a{color:red}.b{background:url(https://evil.example/x)}/* open",
        ".a{color:red} @media screen { .b { color: blue }",
    ):
        out = lj_archiver._safe_epub_css(css)
        assert "evil.example" not in out
        assert lj_archiver._safe_epub_css(out) == out
        assert lj_archiver._epub_css_reference_problem("x.css", out) is None
    assert lj_archiver._safe_epub_css(".chapter{background:url(unterminated") == ""

def test_safe_epub_css_comment_only_or_all_unsafe_returns_empty():
    assert lj_archiver._safe_epub_css("/* nothing else */") == ""
    assert lj_archiver._safe_epub_css(
        '@import url("https://c/x.css");\n/* nothing else */') == ""
    assert lj_archiver._safe_epub_css(
        "/* url(https://evil.example/x) */ .a{color:red}") == (
            " " * len("/* url(https://evil.example/x) */") + " .a{color:red}")

def test_style_attribute_preserves_safe_declarations_and_drops_unsafe():
    sanitize = lj_archiver._epub_sanitize_style_attribute
    assert sanitize(
        r"background-image:\75\72\6c(https://evil.example/a.png); "
        "color: red") == "color: red"
    assert sanitize(
        'background-image: image-set("https://evil.example/a.png" 1x); '
        "color: red") == "color: red"
    assert sanitize("width: expression(alert(1)); color: red") == (
        "color: red")
    assert sanitize(
        "color: red; --u: url(https://evil.example/u); "
        "background: var(--u); margin: 0") == "color: red; margin: 0"
    assert sanitize(
        "background: url(images/x.png); color: red",
        available_stems={"abc"}) == "color: red"
    assert sanitize(
        "background: url(images/abc.png); color: red",
        available_stems={"abc"}) == (
            "background: url(images/abc.png); color: red")
    assert sanitize("color:red; background:url(https://evil.example/a") == (
        "color:red")
    assert lj_archiver._epub_css_declaration_is_safe("color: red") is True
    assert lj_archiver._epub_css_declaration_is_safe(
        "color: red; background: url(https://evil.example/a)") is False
```

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: FAIL (old sanitizer still regex-based; new expectations fail).

- [ ] **Step 3: Implement sanitizer/declaration helpers and remove old scanner**

- Render `_safe_epub_css` from parsed nodes/source spans:
  - collect finding spans from `_css_policy_analyze(..., mode="stylesheet", allow_local_members=False, allow_import=False)` plus malformed node; drop any node whose span equals/contains a finding, and drop a rule/at-rule whose child list is empty after filtering (or whose body only had whitespace/comments? Keep comments inside accepted block only if block has accepted meaningful child; a block with only comments/whitespace has no meaningful content and is dropped).
  - Preserve exact source gaps for accepted top-level nodes/blocks (including comments/whitespace); drop malformed construct and all source from its start onward (conservative truncation). For dropped declarations inside accepted block, remove their spans; preserve surrounding gaps; if no declarations/nested rules remain, drop whole block.
  - Blank unsafe comments with same-length spaces (use token spans on emitted source or before emission); preserve ordinary comments. Track `accepted_meaningful` (any accepted rule/at-rule/declaration); return `""` if false.
  - Preserve existing outputs: `.chapter{color:red}` unchanged; `@charset "utf-8";` preserved; `@import` dropped at any depth; `@font-face` keeps `font-family` while unsafe `src` drops; rule whose declarations all drop disappears; comment-only/all-unsafe returns `""`.
- Implement `_epub_sanitize_style_attribute` with `_css_policy_analyze(value, mode="declarations", available_stems=..., member_paths=..., source_member=..., allow_local_members=True)`, dropping declarations with findings and malformed tail; keep safe declaration raw slices trimmed and join `"; "` exactly as current tests expect; unsafe comments blanked; return `""` if none.
- Implement `_epub_css_declaration_is_safe` via analyzer as specified. Update comments/docstrings in `lj_archiver.py` (CSS section) to describe tokenizer/parser and limits. Delete old regex scanner helpers/constants; keep compatibility wrappers.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py tests/test_review12_epub_css_packaging.py tests/test_review12_audit_regressions.py tests/test_review12_epub_resource_packaging.py -q`
Expected: PASS (including existing pinned CSS/packaging/audit tests).

---

### Task 5: Validator and builder wiring through the shared policy

**Files:**
- Modify: `lj_archiver.py` (`_epub_css_reference_problem`, `_validate_epub_book` CSS scanning, builder `_style_tags` condition/comment around line 5982; remove any remaining regex path)
- Test: `tests/test_review12_css_tokenizer.py` plus existing validator/audit tests unchanged

**Interfaces:**
```python
def _epub_css_reference_problem(name, css_text, member_paths=None,
                                source_member=None, where=None):
    """First unsafe CSS finding formatted for the final validator.
    Runs _css_policy_analyze(css_text,
    mode="declarations" if where == "style attribute" else "stylesheet",
    member_paths=member_paths, source_member=source_member,
    allow_local_members=member_paths is not None,
    allow_import=member_paths is not None and where != "style attribute").
    Never raises.
    - structural codes (malformed, escape, script, banned-function,
      var-smuggle, unsafe-comment) ->
        f"{name}: unsafe css construct{suffix}: {detail}"
    - unsafe-reference / forbidden-import ->
        f"{name}: unsafe css url(){suffix} ({cls}): {value!r}"
      (for forbidden-import, cls="forbidden-import" and value is the
       import target when available).
    suffix = f" in {where}" if where else "". Returns None when clean."""

# Existing signatures preserved:
# _epub_style_css_text(html_str) -> str
# _epub_css_ref_class(value, available_stems=None, member_paths=None,
#                     source_member=None) -> str
# _validate_epub_book(path, expected_post_ids=()) -> tuple[bool, str]
# _epub_sanitize_style_attribute(...), _safe_epub_css(...) unchanged.
```

- [ ] **Step 1: Write failing tests** (append to `tests/test_review12_css_tokenizer.py`)

```python
def test_epub_css_reference_problem_formats_shared_findings():
    assert lj_archiver._epub_css_reference_problem(
        "x.css", ".a{color:red}") is None
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", '.a{background:url(https://evil.example/a)}')
    assert problem is not None and "x.css" in problem
    assert "unsafe css url()" in problem and "external" in problem
    assert "evil.example" in problem
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", r".a{background-image:\75\72\6c(https://e/a)}")
    assert "unsafe css construct" in problem
    problem = lj_archiver._epub_css_reference_problem(
        "x.css", '.a{background:url(https://e/a)}', where="style attribute")
    assert "style attribute" in problem

def test_validator_accepts_local_css_imports_members_and_safe_css():
    members = {"EPUB/styles/a.css", "EPUB/styles/child.css",
               "EPUB/images/x.png", "EPUB/fonts/b.woff2"}
    css = (
        b'.a{background-image:url(../images/x.png)}\n'
        b'@import url("child.css");\n'
        b'@import url("./child.css") screen;\n'
        b'@font-face{font-family:X;src:url(../fonts/b.woff2) format("woff2")}\n'
        b'.b{background:url(data:image/png;base64,iVBORw0KGgo=)}\n'
        b'@media screen{.c{color:red;width:calc(100% - var(--gap))}}\n')
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", css.decode(), members,
        "EPUB/styles/a.css") is None

def test_validator_rejects_malformed_css_conservatively(tmp_path):
    for css in ("/* open", '.a{content:"unterminated}',
                ".a{background:url(https://e/a", ".a{color:red",
                r".a{background:\75\72\6c(https://e/a)}"):
        assert lj_archiver._epub_css_reference_problem(
            "x.css", css) is not None, css
    # Existing _validate_epub_book carrier checks remain covered by the
    # review12 validator tests; add a style attribute with an unsafe
    # comment and assert (False, reason) with "css" in reason.lower().
```

Also implement these integration assertions in this task (add `import
zipfile` and local `_wrap`/`_tiny_book` helpers mirroring the existing
`tests/test_review12_epub_resource_final_validation.py` fixtures, or
import `lj_archiver` and use `tmp_path`):
- `test_validator_rejects_unsafe_css_in_all_carriers`: build minimal ZIP with `<div style=...>`, `<style>...</style>` and packaged `styles/a.css` carrying escaped `url`, `image-set`, var-smuggling, unsafe comment; assert `_validate_epub_book` returns `(False, reason)` with `"css"` in `reason.lower()` and `"styles/a.css"` for packaged member.
- `test_validator_style_text_includes_comments_and_multiple_nodes`: `<style>/* note */ .a{color:red}</style>` accepted; `<style>/* url(https://evil.example/x) */ .a{color:red}</style>` rejected (validator reads full style text via `tag.get_text()`, not only `tag.string`).
- `test_build_year_epub_uses_shared_policy_and_preserves_safe_css(tmp_path)`: seed a year with inline `<style>` containing safe `@media`/`@supports`/`@keyframes`/`calc`/`var`/`unicode-range`/comments plus unsafe escaped/image-set/var-smuggling declarations; build; assert `report["status"] == "SUCCESS"`, safe constructs appear in packaged CSS, evil absent, validator passes, stored HTML unchanged.
- `test_all_css_entry_points_share_parser_and_policy(monkeypatch)`: wrap `lj_archiver._css_parse` and `lj_archiver._css_policy_analyze` counters; call `_safe_epub_css`, `_epub_sanitize_style_attribute`, `_epub_css_reference_problem`, `_css_discover_references`; assert both counters >0 and discovery used `_css_parse` (sanitizer/validator/style used `_css_policy_analyze`). No direct regex scanner remains.

- [ ] **Step 2: Run tests to verify RED**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py -q`
Expected: FAIL until `_epub_css_reference_problem`/validator switch to the shared analyzer.

- [ ] **Step 3: Implement validator/builder wiring**

- Replace `_epub_css_reference_problem` internals with `_css_policy_analyze` and exact formatting above. Keep `_epub_css_ref_class` wrapper and classifier behavior.
- In `_validate_epub_book`:
  - For `<style>` tags use `tag.get_text()` (or concatenated string contents) so comments/multiple nodes are scanned; skip only truly empty text.
  - Keep style-attribute and packaged `.css` calls to `_epub_css_reference_problem` with the same `member_paths`/`source_member`/`where` arguments; all CSS scanning now goes through shared policy. No regex CSS scanning remains.
- In `build_year_epub`, keep `_safe_epub_css` / `_epub_style_css_text` / `_epub_css_member_name` calls unchanged; `_epub_css_declaration_is_safe` now checks all declarations of the attribute and returns False on any unsafe one so the existing builder branch sanitizes the attribute with `_epub_sanitize_style_attribute` (preserving safe siblings). Update nearby comments to mention shared analyzer.
- Ensure validator messages retain existing substrings: `"relative-unresolved"`, `"style attribute"`, `"<style>"`, packaged member name, `"css"`, `"unsafe css url()"` / `"unsafe css construct"`.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `venv/bin/python -m pytest tests/test_review12_css_tokenizer.py tests/test_review12_epub_resource_final_validation.py tests/test_review12_audit_regressions.py tests/test_review12_epub_css_packaging.py -q`
Expected: PASS.

---

### Task 6: Focused CSS corpus tests, docs, and final verification

**Files:**
- Create: `tests/test_review12_css_corpus.py`
- Modify: `README.md` (CSS honest-limits section around lines 367–371), `README.ru.md` (mirror around lines 368–371), `CHANGELOG.md` (`[Unreleased]`)
- No production code changes expected beyond fixes revealed by the corpus; keep any fix within the shared layer and <=88 chars/line.

**Interfaces:**
- Consumes all Task 1–5 interfaces unchanged. No new production API is added here.
- Corpus test file uses only `pytest` and `lj_archiver`; all cases are offline strings/minimal ZIPs (reuse the existing `_tiny_book` style helper locally if needed).

- [ ] **Step 1: Write failing/regression corpus tests**

Create `tests/test_review12_css_corpus.py` with exact tests and assertions:
1. `test_css_corpus_escaped_identifiers_and_string_escapes` — cases from Task 3/4: escaped `url`/`@import` rejected by sanitizer/validator; `content:"\2014"` preserved; `url("https\3a //evil.example/a")` rejected as external; discovery decodes its value.
2. `test_css_corpus_comments_preserved_and_unsafe_comments_scrubbed` — ordinary comments byte-preserved in `_safe_epub_css`; `/* url(https://evil.example/x) */` blanked to same length and rejected by validator; comment-only returns `""`; no `https://`/`//host/` remains in sanitized output.
3. `test_css_corpus_nested_functions_calc_var_and_quoted_strings` — `calc(100% - var(--gap))`, nested `var(--c, rgb(1, 2, 3))`, quoted strings with `;{}` and escaped quotes preserved verbatim; no refs/findings; validator accepts with member context.
4. `test_css_corpus_import_forms_and_media_queries` — `@import "https://..."`, `@import url(//...)`, `@import url(data:text/css;base64,...)`, nested `@media{@import ...}` dropped by sanitizer; validator rejects external/protocol/data/unresolved and accepts local resolved `child.css` only when member exists; discovery reports values and resolved URLs.
5. `test_css_corpus_image_set_and_other_bypass_functions` — `image-set`, `-webkit-image-set`, `image()`, `cross-fade()`, `src()` declarations dropped while safe siblings survive; validator rejects; policy emits `banned-function`; strings containing function-looking text survive.
6. `test_css_corpus_var_smuggling_and_safe_custom_properties` — direct unsafe custom property, chained taint, fallback URL, `url(var(--x))`, invalid `var()` rejected/dropped; safe `:root{--gap:4px;--color:red}` + `calc`/`var` preserved; undefined safe `var(--other)` preserved.
7. `test_css_corpus_malformed_strings_comments_urls_and_blocks` — unterminated string/comment/url/block, stray `}`, trailing backslash, bad unquoted URL chars: tokenizer/parser never raise, sanitizer truncates conservatively and is idempotent, validator returns `(False, reason)` with `"css"`, discovery returns no refs from malformed tail.
8. `test_css_corpus_bounded_data_uri_limits_and_mime` — `data:image/png;base64,...` and `data:font/woff2;base64,...` accepted in `url()` and `@font-face`; length exactly `4096` accepted when valid base64, `4097` rejected; non-base64 `data:image/svg+xml,...`, `data:text/css,...`, malformed base64 rejected; discovery `resolved_url is None`; sanitizer/validator agree.
9. `test_css_corpus_discovery_base_urls_and_rewrite_roundtrip` — stylesheet base `https://example.test/static/css/main.css`; refs `../img/a.png`, `//cdn.test/x.png`, `data:...`, `#frag`, `@import "child.css"`; assert source order, values/spans, resolved URLs, `base_url` on every record; rewrite callback maps refs to local/relative targets and preserves every other byte; callback called once per ref; repeated calls identical; no network/filesystem (pure function).
10. `test_css_corpus_preserves_valid_modern_css` — full valid fixture with `@charset`, `@media`, `@supports`, `@font-face` bounded data font, safe `@keyframes`, nested rules, `calc()`, safe `var()`, `unicode-range`, quoted strings/comments/whitespace, `@page`, `@layer`; `_safe_epub_css(css) == css`, `_css_policy_problem(css) is None`, `_epub_css_reference_problem` clean with matching member context, and discovery returns only the data ref.

- [ ] **Step 2: Run corpus tests (RED/GREEN check)**

Run: `venv/bin/python -m pytest tests/test_review12_css_corpus.py -q`
Expected: PASS after Tasks 1–5; any failure is a shared-layer bug fixed without adding a second scanner.

- [ ] **Step 3: Update docs**

- `README.md` CSS section (around lines 367–371): replace “deliberately conservative in-repo string scanner, not a CSS parser” with a short description of the in-repo bounded tokenizer/parser (no new dependency such as `tinycss2`), preserving valid CSS (`@media`, `@supports`, `@font-face`, safe `@keyframes`, `calc()`, safe `var()`, `unicode-range`, quoted strings, ordinary comments/whitespace/nested rules); state fail-closed rejection of escapes outside strings, resource-loading functions bypassing `url()`, script constructs, unsafe variables and external/protocol-relative/`file:`/`ftp:`/unresolved references; state conservative limits (nesting 64, token cap 500k, malformed input truncated/dropped, sanitizer drops all `@import`, validator allows only resolved local `@import`, comment-only CSS becomes empty, no fetching). Keep existing paragraphs about no fetch/build bytes/local re-verification intact.
- `README.ru.md`: mirror the same updates in the corresponding «Честные пределы» bullets (fixing the existing duplicated phrase while there).
- `CHANGELOG.md` under `[Unreleased]`: add a bullet describing the shared in-repo CSS tokenizer/parser/policy, preserved valid CSS, rejected escapes/bypass functions/var smuggling, pure discovery/rewrite API for #26, and no new dependency.

- [ ] **Step 4: Full verification**

Run:
```bash
venv/bin/python -m pytest -q
venv/bin/python -m pyflakes lj_archiver.py tests/test_review12_css_tokenizer.py tests/test_review12_css_corpus.py
venv/bin/python -m py_compile lj_archiver.py
git diff --check
git diff -U0 -- lj_archiver.py | grep '^+' | grep -v '^+++' | awk 'length($0) > 89 { print; bad=1 } END { exit bad }'
venv/bin/python lj_archiver.py --help
```
Expected: full offline suite PASS (including `tests/test_review12_cross_format.py::test_no_new_default_dependencies` and all existing review12 tests); pyflakes/py_compile clean; `git diff --check` clean; no added production line over 88 chars; `--help` exits 0.

## Self-Review

- **Spec coverage:** F1 tokenizer/parser covers comments, strings, escapes, functions, `url()`, at-rules, declarations, nested blocks, malformed truncation and bounded linear behavior (Task 1). F2 shared policy used by `_safe_epub_css`, `_epub_css_reference_problem`, inline style sanitization and validator scanning; safe local members/data/fragments; rejects external/protocol/file/ftp/script/escapes/banned functions/var smuggling; preserves listed valid CSS (Tasks 3–5). F3 pure/local discovery with declaring stylesheet base URL and exact spans + callback/mapping rewrite for issue #26 (Task 2). F4 focused corpus and docs/no-new-dependency limits (Task 6). Acceptance includes full suite/checks/line length/docs.
- **Placeholder scan:** no TBD/TODO; every interface has exact signature/return shape/behavior; every task has named tests and assertions; commands are concrete.
- **Type consistency:** `_CssToken`, `_CssTokenStream`, `_CssNode`, `_CssDocument`, `_CssReference`, `_CssFinding`, `_CssAnalysis` field names match across Tasks 1–5; `_css_reference_class`/`_epub_css_ref_class` signatures match existing call sites; `_epub_css_reference_problem`/`_epub_sanitize_style_attribute`/`_safe_epub_css` keep existing signatures.
- **Risk checks:** no new import module (dependency test safe); comment-only CSS returns `""` (existing resource-packaging test safe); validator messages keep existing substrings; existing local `@import` validator acceptance preserved while sanitizer still drops all imports; malformed input never raises; no network/filesystem in discovery/rewrite; added lines constrained to <=88 chars.

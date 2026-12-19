# Static-Only EPUB Validation for Every XHTML/SVG Member (Issue #28) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the hand-picked EPUB reference checks with an allowlist-based static policy that covers every XHTML and SVG member, every URL-bearing attribute, nested `srcdoc` documents, and the structural container/OPF/nav chain, without changing normal builder output or weakening any existing check.

**Architecture:** One shared URL/attribute policy layer feeds both the final validator and the builder neutralizer. `_validate_epub_book` keeps its current ZIP/mimetype/chapter-presence checks, then (a) validates `META-INF/container.xml`, the OPF manifest/spine/nav and (b) scans every `.xhtml`, `.html` and `.svg` member through the same active-content, URL-attribute and CSS scanners. The builder applies the same attribute policy to its chapter DOM after the existing image/media/style fixes, so ordinary posts are corrected before validation rather than failing the year. The existing `#27` CSS tokenizer/parser remains the only CSS scanner and is reused for `style`, `<style>`, CSS members and SVG presentation attributes.

**Tech Stack:** Python 3.9+, `zipfile`, `BeautifulSoup(..., "html.parser")` (already a default dependency), the in-repo CSS tokenizer/parser from `#27`, `pytest`, EbookLib only in existing builder paths. No new dependencies, no `xml.etree`, no network.

**Spec:** Issue #28 (`lj-archiver`): allowlist-based static EPUB policy for every XHTML/SVG member; reject active elements (`script`, `iframe`, `object`, `embed`, forms with external actions, and equivalents); scan all URL-bearing attributes (`src`, `srcset`, `href`, `xlink:href`, `poster`, `data`, `action`, `formaction`, `background`, and the rest of the vocabulary below); recurse `srcdoc`/nested documents with depth and node limits; validate OPF manifest/item references and the container/nav chain; reuse the `#27` CSS scanner for all CSS and style contexts; cover `object`/`embed`/`iframe`/`script`/forms/namespaced SVG/mixed case/whitespace/entities/OPF/`srcdoc`/malformed inputs; keep normal builder books valid; a failed build never replaces a prior book. The issue builds on `#27` (`2250039`) and `#26` (`4caa40c`); this plan applies on top of both.

## Global Constraints

- Python 3.9+ only. No new third-party dependency, no new import-time requirement, no network access in production or tests.
- Only source module: `lj_archiver.py`. Only new test files under `tests/`. Docs may change in Task 5.
- Do not add `xml.etree`, `posixpath`, `html5lib`, `lxml` or any other import. `unquote` may be added to the existing `from urllib.parse import ...` line; `urllib` is already allowed by `tests/test_review12_cross_format.py::test_no_new_default_dependencies`.
- Every added production line must be at most 88 characters. Tests may be wider.
- Preserve every existing reason fragment relied on by tests: `active element`, `unsafe <attr> reference (<class>)`, `relative-unresolved`, `unsafe stylesheet reference`, `unresolved stylesheet reference`, `style attribute`, `unsafe css`, `unsupported href scheme in <a>`, `not a .css member`, `missing chapter`, `xml:base`.
- Do not change the pinned `sanitize_xhtml` behaviour. In particular `tests/test_comments_extract.py::test_sanitize_xhtml_strips_dangerous_keeps_text_img` requires an external `img src` to survive sanitization; external resources are removed by the builder DOM pass and refused by the validator, not by the sanitizer.
- Keep `_validate_epub_book` total: malformed members/package documents return `(False, reason)`, never raise to callers.
- Keep the offline suite deterministic. New tests must use hand-built ZIPs or `tmp_path` stores, never the network.
- Do not modify `archive*/` or `.env`, and do not run mutating git commands other than the listed `git add`/`git commit` steps.
- Bound all recursion and iteration: `srcdoc` depth at most `_EPUB_MAX_SRCDOC_DEPTH`, nodes per scan at most `_EPUB_MAX_SCAN_NODES`.
- A build that fails final validation must keep the previous published book and report `FAILED`; the existing temp-write/validate/`os.replace` flow is retained.

## Review Focus

These are the input classes issue #28 names. Each line identifies the task and test that pins it.

1. **Active elements are refused by local name, including namespaced and mixed-case forms.** `script`/`iframe`/`object`/`embed`/`applet`/`frame(s)`/`form`/`base` plus `portal`, `fencedframe`, `bgsound`, `param`; `<svg:script>`, `<SVG:SCRIPT>` and `<svg><script>` all fail. [Tests: Task 2 `test_active_elements_are_rejected`; Task 4 end-to-end.]
2. **Every URL-bearing attribute is scanned on every element.** `action`, `archive`, `background`, `cite`, `classid`, `codebase`, `data`, `formaction`, `href`, `icon`, `longdesc`, `manifest`, `ping`, `poster`, `profile`, `src`, `srcset`, `usemap`, `xlink:href`, with per-attribute policy for hyperlinks, maps, always-active attributes and resource references. [Tests: Task 1 `test_attribute_policy_*`; Task 2 `test_url_bearing_attributes_are_rejected`.]
3. **Mixed case, entities, whitespace and control characters cannot hide a scheme or reference.** Attribute values are entity-decoded by BeautifulSoup, then normalized (`TAB`/`LF`/`CR` removed, outer C0/space stripped) and rejected if any control remains. `java&#x09;script:`, `java\tscript:`, `HTTPS://...`, `//host/...`, `file:`, `data:text/html` and `ftp:` are exercised. [Tests: Task 1 `test_url_text_*`, `test_href_is_safe_rejects_obfuscation`; Task 2 `test_obfuscated_references_are_rejected`.]
4. **SVG is covered as markup, not trusted as an image.** Standalone `.svg` members are scanned; `image`/`use` `href`/`xlink:href` use the resource policy; SVG presentation attributes (`fill`, `filter`, `mask`, `clip-path`, `stroke`, `marker-*`, `cursor`, `color-profile`) are checked through the `#27` CSS declarations policy. [Tests: Task 2 `test_svg_members_and_presentation_attributes`; Task 4 `test_builder_rewrites_svg_image_and_drops_unsafe_paint`.]
5. **Nested documents are bounded and rejected.** Every `srcdoc` attribute is active content, but the nested document is scanned first (so nested hazards are reported) and recursion is capped by depth and a shared node budget. [Tests: Task 2 `test_srcdoc_is_active_and_recurses_with_depth_limit`, `test_scan_node_budget_is_enforced`.]
6. **Container/OPF/nav structure is real, not just filename presence.** The rootfile media type, package root/version, manifest item `id`/`href`/`media-type`, unique ids, prohibited properties, href resolution, spine `itemref` resolution and a nav document are validated. Percent-encoded and traversal hrefs are resolved safely. [Tests: Task 3 `test_opf_*`, `test_container_*`.]
7. **Malformed input yields a verdict, never an exception.** Broken container/OPF markup and malformed chapter/SVG bytes are handled deterministically. [Tests: Task 2 `test_malformed_member_returns_verdict`; Task 3 `test_malformed_container_and_opf_do_not_raise`.]
8. **Normal builder books still pass, and stricter failures preserve the prior book.** The builder neutralizes/handles the new attribute classes, safe hyperlinks survive, and a validator failure after a real EbookLib write leaves the old bytes untouched. [Tests: Task 4 `test_builder_neutralizes_*`, `test_stricter_validation_failure_preserves_previous_book`; all existing builder tests.]
9. **No new dependency and offline execution.** `test_no_new_default_dependencies` must pass unchanged; the full suite runs with the conftest hiding optional parsers. [Tests: Task 5 full suite; existing `tests/test_review12_cross_format.py`.]
10. **Existing behavior is not weakened.** The manifest-less compatibility fixtures of `tests/test_review12_epub_resource_final_validation.py` continue to pass, and all existing reason assertions keep matching. [Tests: Task 5 `tests/test_review12_epub_resource_final_validation.py` and the full suite.]

---

## Stable Data Model and Semantics (decided here)

### URL-bearing attribute vocabulary

```python
_EPUB_URL_ATTRIBUTES = frozenset({
    "action", "archive", "background", "cite", "classid", "codebase",
    "data", "formaction", "href", "icon", "longdesc", "manifest",
    "ping", "poster", "profile", "src", "srcset", "usemap",
    "xlink:href",
})
_EPUB_ALWAYS_ACTIVE_URL_ATTRIBUTES = frozenset({
    "action", "formaction", "manifest", "ping",
})
_EPUB_SVG_PRESENTATION_ATTRIBUTES = frozenset({
    "clip-path", "color-profile", "cursor", "fill", "filter",
    "marker-end", "marker-mid", "marker-start", "mask", "stroke",
})
_EPUB_ACTIVE_LINK_RELS = frozenset({
    "preload", "prefetch", "preconnect", "dns-prefetch",
    "modulepreload", "prerender", "import",
})
_EPUB_MAX_SRCDOC_DEPTH = 3
_EPUB_MAX_SCAN_NODES = 200_000
```

`_epub_local_name(name)` lowercases and takes the part after the last `:`. It is used for both tag and attribute names, so `svg:script`, `XLINK:HREF` and `xlink:href` are one policy path.

`_epub_url_text(value)` joins list values with a space, removes every `TAB`, `LF` and `CR` from the value, then strips leading/trailing ASCII space and C0/DEL characters. `_epub_url_has_control(value)` is true when the raw value still contains any character with `ord(ch) < 0x20` or `ord(ch) == 0x7f` after entity decoding. Control characters in a URL attribute are always a failure.

Resource references use `_classify_epub_image_ref` unchanged. Safe classes remain exactly `_EPUB_IMAGE_REF_SAFE_CLASSES = {"absent", "internal", "embedded", "data"}`. Hyperlinks (`a`/`area` `href`) use the hardened `_epub_href_is_safe`: empty, fragment, relative, protocol-relative and `http`/`https`/`mailto` stay accepted; every other scheme is refused. External ordinary hyperlinks remain a documented limit, not a resource failure.

### Per-attribute policy

- `action`, `formaction`, `manifest`, `ping`: always refused as active attributes, even when the target looks local.
- `usemap`: must be a non-empty same-document fragment beginning `#`; anything else is refused.
- `href` on `a`/`area`: hyperlink policy (`_epub_href_is_safe`), preserving the exact existing message `unsupported href scheme in <a>`.
- `href`/`xlink:href` on `image`/`use` and every non-hyperlink element: resource policy.
- `src`, `poster`, `data`, `background`, `icon`, `longdesc`, `cite`, `profile`, `archive`, `classid`, `codebase`: resource policy.
- `srcset`: each `_epub_srcset_values` candidate is classified independently; the first unsafe candidate is reported with `srcset` in the message.
- `xml:base`: refused as today.
- Any other attribute not in the vocabulary is not treated as a URL.

### Active content policy

`_EPUB_ACTIVE_TAGS` is extended to:

```python
_EPUB_ACTIVE_TAGS = frozenset({
    "script", "iframe", "object", "embed", "form", "frame",
    "frameset", "applet", "base", "portal", "fencedframe",
    "bgsound", "param",
})
```

Additional active constructs:

- `meta http-equiv="refresh"` (case-insensitive, optional whitespace) is refused.
- `link rel` tokens in `_EPUB_ACTIVE_LINK_RELS` are refused.
- Every `srcdoc` attribute is active content. The nested value is parsed and scanned first, then the carrying member is rejected. Nesting deeper than `_EPUB_MAX_SRCDOC_DEPTH` returns a depth-limit reason.
- `link rel` containing `stylesheet` keeps the existing stylesheet checks and messages, including the `.css` member requirement.
- `<style>` and `style` attributes keep using `_epub_css_reference_problem` exactly as today.

### Nested document and budget semantics

`_epub_scan_member(name, text, member_paths, embedded_stems, *, depth=0, budget=None)` owns the scan. `budget` is a one-item mutable list initialised from `_EPUB_MAX_SCAN_NODES`; every parsed tag decrements it. Exhaustion returns `"<name>: document scan budget exceeded"`. `_epub_scan_nested_document` calls `_epub_scan_member` with `depth + 1` and the same budget list and a synthetic report name `"<name> (srcdoc)"`. The validator creates a fresh budget per member.

### Structural package policy

`_EPUB_CONTAINER_PATH = "META-INF/container.xml"`, `_EPUB_PACKAGE_MEDIA_TYPE = "application/oebps-package+xml"`, and `_EPUB_PROHIBITED_MANIFEST_PROPERTIES = frozenset({"remote-resources", "scripted"})`.

Container rules:

- The exact `META-INF/container.xml` member must exist and parse as a `container` document.
- At least one `rootfile` must exist. `full-path` is required and must resolve from the ZIP root to a real member ending `.opf`.
- A present `media-type` must equal `application/oebps-package+xml`. A missing `media-type` is accepted for the legacy hand-built fixtures (documented compatibility carve-out).

Package rules (when the OPF has a manifest):

- Root local name is `package`; a present `version` must be `2.0` or `3.0`.
- The manifest is non-empty. Every item has a non-empty `id`, `href` and `media-type`; ids are unique; `href` resolves relative to the OPF member through the safe path resolver; `media-type` is in the static allowlist; `properties` does not contain `remote-resources` or `scripted`.
- A nav item (property token `nav`, or a conventional `nav.xhtml`/`nav.html` item for compatibility) must resolve and have `application/xhtml+xml`. EPUB 2 books may use the spine `toc` NCX instead.
- A spine must exist with at least one `itemref`; every `idref` resolves to a manifest item whose media type is `application/xhtml+xml`. A present `toc` resolves to a manifest item with `application/x-dtbncx+xml`.
- **Compatibility carve-out:** a package document with no `manifest` element is accepted after root/version checks. It is not a general weakening: any manifest that exists is fully validated, and this is the only shape the existing `_tiny_book` fixtures use.

Manifest media allowlist:

```python
_EPUB_MANIFEST_MEDIA_TYPES = frozenset({
    "application/xhtml+xml", "text/css",
    "application/x-dtbncx+xml", "application/smil+xml",
    "application/oebps-package+xml", "application/vnd.ms-opentype",
    "application/vnd.ms-fontobject",
})
_EPUB_MANIFEST_MEDIA_PREFIXES = (
    "image/", "audio/", "video/", "font/", "application/font-",
    "application/x-font-", "application/opentype",
)
```

`_epub_zip_member_for_path(value, member_paths, base_member=None)` strips query/fragment, rejects scheme/netloc/absolute/backslash/control, percent-decodes with `unquote`, normalizes `.`/`..` with a manual segment loop (no `posixpath` import), refuses escape above the base, and returns the normalized name only when it is a real member. Container paths use no base; OPF hrefs use the OPF member as base.

### Builder neutralization semantics

After the existing `_fix_imgs`, `_fix_sources`, `_fix_media`, `_drop_use`, `_fix_posters` and style rewrite, a single additive DOM pass `_epub_neutralize_url_attributes` applies the same policy:

- `srcdoc` and `xml:base` attributes are removed.
- Always-active URL attributes are removed.
- Non-fragment `usemap` is removed.
- `a`/`area` `href` is kept only when `_epub_href_is_safe`; otherwise the attribute is removed (the element text survives).
- Resource attributes: safe classes stay; `relative-unresolved` is retried against `available_by_stem` (`images/<stem>.<any ext>` -> `images/<canonical-stored-name>`) for loadable resource attributes; otherwise the attribute is removed. Existing `<img>`/media/poster/use handling is unchanged and still runs first.
- SVG presentation attributes are rewritten with `_epub_rewrite_css_refs(..., declarations_only=True)` and then rechecked; unsafe values are removed, safe values stay.
- The chapter DOM is serialized when the pass changes anything.

`sanitize_xhtml` itself is untouched.

### Reason message shapes

Preserved exactly where they exist:

- `"<member>: active element <tag> is not allowed"`
- `"<member>: unsafe <attr> reference (<class>): <value!r>"`
- `"<member>: unsafe stylesheet reference (<class>): <href!r>"`
- `"<member>: unresolved stylesheet reference (<class>): <href!r>"`
- `"<member>: stylesheet reference is not a .css member: <href!r>"`
- `"<member>: unsupported href scheme in <a>: <href!r>"`
- `"<member>: xml:base is not allowed"`
- CSS messages from `_epub_css_reference_problem`

New messages:

- `"<member>: active <attr> attribute is not allowed"`
- `"<member>: unsafe <attr> attribute (control characters): <value!r>"`
- `"<member>: unsupported usemap value: <value!r>"`
- `"<member>: active link rel '<rel>' is not allowed"`
- `"<member>: meta refresh is not allowed"`
- `"<member>: active srcdoc attribute is not allowed"`
- `"<member>: nested document depth limit exceeded"`
- `"<member>: document scan budget exceeded"`
- `"<member>: unsupported SVG <attr> value: <value!r>"`
- container/OPF reasons containing `container.xml`, `rootfile`, `manifest`, `itemref`, `spine`, `nav`, `media-type`, `properties`, `unresolved`, or `duplicate`.

---

### Task 1: Shared URL and attribute policy primitives

**Files:**
- Modify: `lj_archiver.py` (import line ~69; helpers near `_epub_href_is_safe` ~7593; constants near `_EPUB_ACTIVE_TAGS` ~7786)
- Test: Create `tests/test_review28_url_policy.py`

**Interfaces:**
```python
_EPUB_URL_ATTRIBUTES = frozenset({...})
_EPUB_ALWAYS_ACTIVE_URL_ATTRIBUTES = frozenset({...})
_EPUB_SVG_PRESENTATION_ATTRIBUTES = frozenset({...})

def _epub_local_name(name) -> str: ...
def _epub_url_text(value) -> str: ...
def _epub_url_has_control(value) -> bool: ...
def _epub_href_is_safe(value) -> bool: ...
def _epub_attribute_policy_problem(
    name, element, attr, value, *, available_stems=None,
    member_paths=None, source_member=None,
) -> str | None: ...
def _epub_css_value_problem(
    name, element, attr, value, member_paths=None,
    source_member=None,
) -> str | None: ...
```

- [x] **Step 1: Write failing tests**

Create `tests/test_review28_url_policy.py`:

```python
"""Issue #28: shared URL/attribute policy primitives."""

import pytest
from bs4 import BeautifulSoup

import lj_archiver


def _element(markup):
    return BeautifulSoup(markup, "html.parser").find(True)


def _reason(element, attr=None, **kwargs):
    attr = attr or next(iter(element.attrs))
    return lj_archiver._epub_attribute_policy_problem(
        "EPUB/chap.xhtml", element, attr, element.get(attr), **kwargs)


@pytest.mark.parametrize("value, expected", [
    (" \tjava\nscript:alert(1)\r ", "javascript:alert(1)"),
    (" images/x.png ", "images/x.png"),
    ("a b", "a b"),
])
def test_url_text_normalizes_outer_space_and_internal_breaks(value, expected):
    assert lj_archiver._epub_url_text(value) == expected


def test_url_text_joins_list_values():
    assert lj_archiver._epub_url_text(["a", "b"]) == "a b"


@pytest.mark.parametrize("value, expected", [
    ("java\tscript:alert(1)", True),
    ("java\nscript:alert(1)", True),
    ("a\x00b", True),
    ("a b", False),
    ("https://e/x", False),
])
def test_url_has_control(value, expected):
    assert lj_archiver._epub_url_has_control(value) is expected


@pytest.mark.parametrize("value", [
    "java\tscript:alert(1)",
    "java\nscript:alert(1)",
    "file:///etc/passwd",
    "data:text/html,<script>alert(1)</script>",
    "ftp://e/x",
    "C:\\Windows\\x",
])
def test_href_is_safe_rejects_obfuscation(value):
    assert lj_archiver._epub_href_is_safe(value) is False


@pytest.mark.parametrize("value", [
    "", "#frag", "https://e/x", "mailto:a@b", "//e/x", "chapter.xhtml",
])
def test_href_is_safe_keeps_supported_links(value):
    assert lj_archiver._epub_href_is_safe(value) is True


@pytest.mark.parametrize("markup, attr", [
    ('<input formaction="https://e/go">', "formaction"),
    ('<div action="images/x.png">', "action"),
    ('<div manifest="chapter.xhtml">', "manifest"),
    ('<a ping="https://e/p">x</a>', "ping"),
])
def test_always_active_attributes_are_refused(markup, attr):
    assert "active" in _reason(_element(markup), attr)


def test_usemap_must_be_a_fragment():
    assert _reason(_element('<map usemap="#m">')) is None
    assert "usemap" in _reason(_element('<map usemap="m">'))


def test_resource_attributes_use_the_shared_classifier():
    members = {"EPUB/chap.xhtml", "EPUB/images/x.png"}
    kwargs = {
        "member_paths": members,
        "source_member": "EPUB/chap.xhtml",
    }
    assert _reason(
        _element('<img src="images/x.png">'), "src", **kwargs) is None
    external = _reason(
        _element('<img src="https://e/x.png">'), "src", **kwargs)
    assert "unsafe src reference" in external
    assert "external" in external
    control = _reason(
        _element('<img src="java\tscript:alert(1)">'), "src", **kwargs)
    assert "control characters" in control


def test_hyperlinks_and_area_use_hyperlink_policy():
    assert _reason(_element('<a href="https://e/x">x</a>')) is None
    bad = _reason(_element('<area href="javascript:alert(1)">'))
    assert "unsupported href scheme in <area>" in bad


def test_srcset_candidates_are_each_checked():
    members = {"EPUB/chap.xhtml", "EPUB/images/x.png"}
    safe = _element('<img srcset="images/x.png 1x">')
    assert _reason(
        safe, "srcset", member_paths=members,
        source_member="EPUB/chap.xhtml") is None
    bad = _element(
        '<img srcset="images/x.png 1x, https://e/x.png 2x">')
    reason = _reason(
        bad, "srcset", member_paths=members,
        source_member="EPUB/chap.xhtml")
    assert "srcset" in reason and "external" in reason


def test_svg_presentation_values_use_the_css_policy():
    members = {"EPUB/chap.xhtml"}
    rect = BeautifulSoup(
        '<svg><rect fill="url(https://e/p.svg#x)"></svg>',
        "html.parser").find("rect")
    reason = lj_archiver._epub_css_value_problem(
        "EPUB/chap.xhtml", rect, "fill", rect.get("fill"), members,
        "EPUB/chap.xhtml")
    assert "css" in reason.lower()
    safe = BeautifulSoup(
        '<svg><rect fill="url(#grad)" stroke="red"></svg>',
        "html.parser").find("rect")
    assert lj_archiver._epub_css_value_problem(
        "EPUB/chap.xhtml", safe, "fill", safe.get("fill"), members,
        "EPUB/chap.xhtml") is None
```

- [x] **Step 2: Run tests to verify RED**

```bash
venv/bin/python -m pytest tests/test_review28_url_policy.py -q
```

Expected: collection fails because the constants/functions do not exist.

- [x] **Step 3: Implement the primitives**

- Add `unquote` to the existing `from urllib.parse import ...` line.
- Add the constants from “Stable Data Model and Semantics”.
- Implement `_epub_local_name`, `_epub_url_text`, `_epub_url_has_control` before `_epub_href_is_safe`.
- Harden `_epub_href_is_safe` to use the normalized text and refuse values with control characters; keep the existing accepted scheme set and the `#`/empty early return.
- Implement `_epub_attribute_policy_problem` with the per-attribute order described above. It returns a complete reason string beginning with `name` or `None`. It must not mutate the element.
- Implement `_epub_css_value_problem` by calling
  `_css_policy_problem("x:" + text, mode="declarations",
  member_paths=member_paths, source_member=source_member,
  allow_local_members=member_paths is not None, allow_import=False)`
  and formatting a reason. A URL finding becomes
  `"<name>: unsafe css SVG <attr> value (<class>): <value!r>"`; any
  other finding becomes
  `"<name>: unsafe css SVG <attr> value: <detail>"`.
- Keep every added line at most 88 characters.

- [x] **Step 4: Run tests to verify GREEN**

```bash
venv/bin/python -m pytest tests/test_review28_url_policy.py \
  tests/test_review12_epub_resource_final_validation.py -q
```

- [x] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review28_url_policy.py
git commit -m "feat: add shared EPUB URL attribute policy (#28)"
```

---

### Task 2: Scan every XHTML/SVG member for active content and URL attributes

**Files:**
- Modify: `lj_archiver.py` (`_EPUB_ACTIVE_TAGS` ~7786; replace the inner `_scan_references` and the member loop in `_validate_epub_book` ~7663-7773)
- Test: Create `tests/test_review28_member_policy.py`

**Interfaces:**
```python
_EPUB_ACTIVE_TAGS = frozenset({...})
_EPUB_ACTIVE_LINK_RELS = frozenset({...})
_EPUB_MAX_SRCDOC_DEPTH = 3
_EPUB_MAX_SCAN_NODES = 200_000

def _epub_scan_member(
    name, text, member_paths, embedded_stems, *, depth=0, budget=None,
) -> str | None: ...

def _epub_scan_nested_document(
    name, text, member_paths, embedded_stems, depth, budget,
) -> str | None: ...
```

- [x] **Step 1: Write failing tests**

Create `tests/test_review28_member_policy.py`. Reuse the `_tiny_book`/`_wrap` shape from `tests/test_review12_epub_resource_final_validation.py`; add a local `_validate` helper that returns the reason.

```python
"""Issue #28: every XHTML/SVG member is scanned."""

import zipfile

import pytest

import lj_archiver


def _wrap(body):
    return f"<html><body>{body}</body></html>"


def _tiny_book(path, body, extra_members=(), chapter="EPUB/chap.xhtml"):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container xmlns="urn:oasis:names:tc:opendocument:'
            'xmlns:container"><rootfiles><rootfile '
            'full-path="EPUB/content.opf"/></rootfiles></container>')
        zf.writestr(
            "EPUB/content.opf",
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" '
            'version="3.0"/>')
        zf.writestr("EPUB/nav.xhtml",
                    '<?xml version="1.0"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml"/>')
        for name, data in extra_members:
            zf.writestr(name, data)
        zf.writestr(chapter, body)


@pytest.mark.parametrize("markup", [
    "<script>alert(1)</script>",
    "<SCRIPT>alert(1)</SCRIPT>",
    "<svg><script>alert(1)</script></svg>",
    "<svg:script>alert(1)</svg:script>",
    '<iframe src="chapter.xhtml"></iframe>',
    '<object data="images/x.png"></object>',
    '<embed src="images/x.png">',
    '<form action="https://e/go"></form>',
    '<portal src="chapter.xhtml"></portal>',
    '<bgsound src="chapter.xhtml">',
    '<param name="movie" value="chapter.xhtml">',
])
def test_active_elements_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "active element" in reason


@pytest.mark.parametrize("markup", [
    '<meta http-equiv="refresh" content="0;url=chapter.xhtml">',
    '<link rel="preload" href="chapter.xhtml">',
    '<link rel="prefetch" href="chapter.xhtml">',
])
def test_active_meta_and_link_rels_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    assert "active" in reason.lower()


@pytest.mark.parametrize("markup", [
    '<body background="https://e/b.png">',
    '<table background="//e/b.png"><tr><td>x</td></tr></table>',
    '<blockquote cite="https://e/source">q</blockquote>',
    '<img longdesc="https://e/desc">',
    '<div href="images/missing.png">x</div>',
    '<div profile="https://e/profile">x</div>',
    '<button formaction="https://e/go">go</button>',
    '<map><area href="javascript:alert(1)" alt="a"></map>',
    '<img srcset="images/x.png 1x, https://e/x.png 2x">',
    '<svg><image xlink:href="https://e/x.svg#i"></image></svg>',
])
def test_url_bearing_attributes_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    low = reason.lower()
    assert "unsafe" in low or "active" in low or "unsupported" in low


@pytest.mark.parametrize("markup", [
    '<a href=" jav&#x09;ascript:alert(1)">x</a>',
    '<img src="java&#9;script:alert(1)">',
    '<img src="HTTPS://e/x.png">',
    '<img src="//e/x.png">',
    '<img src="file:///etc/passwd">',
    '<img src="data:text/html,&lt;script&gt;alert(1)&lt;/script&gt;">',
    '<a href="ftp://e/x">x</a>',
])
def test_obfuscated_references_are_rejected(tmp_path, markup):
    book = tmp_path / "book.epub"
    _tiny_book(book, _wrap(markup))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok
    low = reason.lower()
    assert "scheme" in low or "reference" in low or "unsafe" in low


def test_safe_references_and_namespaced_svg_are_accepted(tmp_path):
    book = tmp_path / "book.epub"
    members = (("EPUB/images/x.png", b"PNG"),)
    body = _wrap(
        '<img src=" images/x.png " srcset="images/x.png 1x">'
        '<a href="#frag">f</a><a href="https://e/">e</a>'
        '<a href="mailto:a@b">m</a>'
        '<svg xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<use href="#icon"></use>'
        '<image href="images/x.png"></image></svg>'
        '<map name="m"><area href="#frag" alt="a"></map>')
    _tiny_book(book, body, members)
    ok, reason = lj_archiver._validate_epub_book(book)
    assert ok, reason


def test_standalone_svg_member_is_scanned(tmp_path):
    bad = tmp_path / "bad.epub"
    _tiny_book(
        bad, _wrap("<p>ok</p>"),
        (("EPUB/art.svg",
          '<svg xmlns="http://www.w3.org/2000/svg">'
          '<script>alert(1)</script></svg>'),))
    ok, reason = lj_archiver._validate_epub_book(bad)
    assert not ok and "active element" in reason

    good = tmp_path / "good.epub"
    _tiny_book(
        good, _wrap("<p>ok</p>"),
        (("EPUB/art.svg",
          '<svg xmlns="http://www.w3.org/2000/svg">'
          '<rect fill="url(#g)" stroke="red"/></svg>'),))
    ok, reason = lj_archiver._validate_epub_book(good)
    assert ok, reason


def test_svg_presentation_attributes_reject_external_paint(tmp_path):
    book = tmp_path / "book.epub"
    _tiny_book(
        book, _wrap(
            '<svg><rect fill="url(https://e/p.svg#x)"/></svg>'))
    ok, reason = lj_archiver._validate_epub_book(book)
    assert not ok and "css" in reason.lower()


def test_srcdoc_is_active_and_recurses_with_depth_limit(tmp_path):
    simple = tmp_path / "simple.epub"
    _tiny_book(
        simple,
        _wrap('<div srcdoc="&lt;script&gt;alert(1)&lt;/script&gt;">x</div>'))
    ok, reason = lj_archiver._validate_epub_book(simple)
    assert not ok
    assert "script" in reason or "srcdoc" in reason

    nested = "<div srcdoc=\"&lt;p&gt;ok&lt;/p&gt;\"></div>"
    for _ in range(lj_archiver._EPUB_MAX_SRCDOC_DEPTH + 2):
        nested = (
            '<div srcdoc="'
            + nested.replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;")
            + '"></div>')
    deep = tmp_path / "deep.epub"
    _tiny_book(deep, _wrap(nested))
    ok, reason = lj_archiver._validate_epub_book(deep)
    assert not ok
    assert "depth" in reason.lower()


def test_scan_node_budget_is_enforced():
    text = "<html><body>" + ("<p>x</p>" * 5) + "</body></html>"
    budget = [3]
    problem = lj_archiver._epub_scan_member(
        "EPUB/chap.xhtml", text, {"EPUB/chap.xhtml"}, set(),
        budget=budget)
    assert "budget" in problem.lower()


def test_malformed_member_returns_verdict(tmp_path):
    book = tmp_path / "book.epub"
    _tiny_book(book, b"<html><body><p><<script")
    ok, reason = lj_archiver._validate_epub_book(book)
    assert isinstance(ok, bool)
    assert isinstance(reason, str)
```

- [x] **Step 2: Run tests to verify RED**

```bash
venv/bin/python -m pytest tests/test_review28_member_policy.py -q
```

Expected: `_epub_scan_member` is missing and the URL-attribute cases are accepted by the old validator.

- [x] **Step 3: Implement member scanning**

- Extend `_EPUB_ACTIVE_TAGS` with `portal`, `fencedframe`, `bgsound`, `param`; keep the existing members.
- Add `_epub_scan_member` implementing the scan order:
  1. if `depth > _EPUB_MAX_SRCDOC_DEPTH`, return a depth-limit reason;
  2. parse with `BeautifulSoup(text, "html.parser")` inside `try`; on exception return `"<name>: malformed markup"`;
  3. count tags against the budget before processing;
  4. per tag: `srcdoc` recursion/rejection, active local tag, `xml:base`, `meta http-equiv=refresh`;
  5. `link` rel tokens: active rels then the existing stylesheet checks (same messages);
  6. `a`/`area` `href` through `_epub_href_is_safe` with the existing exact `<a>` message shape;
  7. every remaining attribute whose local name is in `_EPUB_URL_ATTRIBUTES` through `_epub_attribute_policy_problem`, skipping the `link` stylesheet and hyperlink cases already handled;
  8. style attributes and `<style>` bodies through `_epub_css_reference_problem` exactly as today;
  9. SVG presentation attributes through `_epub_css_value_problem`.
- Do not use `tag.name.lower()` comparisons that lose namespaces; use `_epub_local_name`.
- Preserve the existing `srcset` handling by letting `_epub_attribute_policy_problem` iterate `_epub_srcset_values`.
- `_epub_scan_nested_document` calls `_epub_scan_member` with the synthetic name `"<name> (srcdoc)"`, `depth + 1`, and the same budget.
- Replace the inner `_scan_references` and the `.xhtml`/`.html` branch in `_validate_epub_book` with `_epub_scan_member`; add `.svg` to the scanned suffixes. Keep `decode("utf-8", "ignore")` and the existing unreadable-member reasons for `.css`/scan reads.
- Keep CSS member scanning unchanged.

- [x] **Step 4: Run tests to verify GREEN**

```bash
venv/bin/python -m pytest tests/test_review28_member_policy.py \
  tests/test_review12_epub_resource_final_validation.py \
  tests/test_review12_css_tokenizer.py \
  tests/test_review12_css_corpus.py -q
```

- [x] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review28_member_policy.py
git commit -m "feat: scan all EPUB XHTML and SVG references (#28)"
```

---

### Task 3: Validate container, OPF manifest/spine and nav structure

**Files:**
- Modify: `lj_archiver.py` (new constants/helpers before `_validate_epub_book`; structural calls inside `_validate_epub_book`)
- Test: Create `tests/test_review28_opf_policy.py`

**Interfaces:**
```python
_EPUB_CONTAINER_PATH = "META-INF/container.xml"
_EPUB_PACKAGE_MEDIA_TYPE = "application/oebps-package+xml"
_EPUB_PROHIBITED_MANIFEST_PROPERTIES = frozenset({
    "remote-resources", "scripted",
})
_EPUB_MANIFEST_MEDIA_TYPES = frozenset({...})
_EPUB_MANIFEST_MEDIA_PREFIXES = (...)


def _epub_normalize_member_path(path) -> str | None: ...
def _epub_zip_member_for_path(
    value, member_paths, base_member=None,
) -> str | None: ...
def _epub_validate_container(
    zf, member_paths,
) -> tuple[str | None, str | None]: ...
def _epub_validate_package(
    zf, opf_name, member_paths,
) -> str | None: ...
```

- [x] **Step 1: Write failing tests**

Create `tests/test_review28_opf_policy.py` with a flexible book builder:

```python
"""Issue #28: container, OPF manifest/spine and nav validation."""

import zipfile

import pytest

import lj_archiver

CONTAINER = (
    '<?xml version="1.0"?>'
    '<container xmlns="urn:oasis:names:tc:opendocument:'
    'xmlns:container"><rootfiles><rootfile '
    'full-path="EPUB/content.opf" '
    'media-type="application/oebps-package+xml"/>'
    '</rootfiles></container>')

OPF = (
    '<?xml version="1.0"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
    '<manifest>'
    '<item id="nav" href="nav.xhtml" '
    'media-type="application/xhtml+xml" properties="nav"/>'
    '<item id="chap" href="chap.xhtml" '
    'media-type="application/xhtml+xml"/>'
    '<item id="img" href="images/x.png" media-type="image/png"/>'
    '</manifest>'
    '<spine><itemref idref="chap"/></spine>'
    '</package>')

NAV_ITEM = (
    '<item id="nav" href="nav.xhtml" '
    'media-type="application/xhtml+xml" properties="nav"/>')


def _book(path, *, container=CONTAINER, opf=OPF, extras=()):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("EPUB/content.opf", opf)
        zf.writestr("EPUB/chap.xhtml", "<html><body><p>ok</p></body></html>")
        zf.writestr("EPUB/nav.xhtml",
                    '<html xmlns="http://www.w3.org/1999/xhtml">'
                    '<body><nav><a href="chap.xhtml">c</a></nav></body>'
                    '</html>')
        zf.writestr("EPUB/images/x.png", b"PNG")
        for name, data in extras:
            zf.writestr(name, data)


def _validate(tmp_path, **kwargs):
    book = tmp_path / "book.epub"
    _book(book, **kwargs)
    return lj_archiver._validate_epub_book(book)


def test_valid_manifest_and_legacy_manifestless_are_accepted(tmp_path):
    ok, reason = _validate(tmp_path)
    assert ok, reason
    legacy = (
        '<?xml version="1.0"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"/>')
    ok, reason = _validate(tmp_path, opf=legacy)
    assert ok, reason


def test_legacy_container_without_media_type_is_accepted(tmp_path):
    container = CONTAINER.replace(
        ' media-type="application/oebps-package+xml"', "")
    ok, reason = _validate(tmp_path, container=container)
    assert ok, reason


@pytest.mark.parametrize("container, needle", [
    ("", "container"),
    (CONTAINER.replace("EPUB/content.opf", "https://e/content.opf"),
     "rootfile"),
    (CONTAINER.replace("EPUB/content.opf", "EPUB/missing.opf"),
     "rootfile"),
    (CONTAINER.replace("application/oebps-package+xml",
                       "text/html"), "media-type"),
    ('<?xml version="1.0"?><notcontainer/>', "container"),
])
def test_bad_container_is_rejected(tmp_path, container, needle):
    ok, reason = _validate(tmp_path, container=container)
    assert not ok
    assert needle in reason.lower()


@pytest.mark.parametrize("opf, needle", [
    ('<?xml version="1.0"?><notpackage/>', "package"),
    (OPF.replace('<manifest>', '<manifest></manifest><manifest>'),
     "manifest"),
    (OPF.replace('href="images/x.png"', 'href="https://e/x.png"'),
     "unresolved"),
    (OPF.replace('href="images/x.png"', 'href="images/missing.png"'),
     "unresolved"),
    (OPF.replace('href="images/x.png"', 'href="%2e%2e/%2e%2e/etc"'),
     "unresolved"),
    (OPF.replace('id="img" ', ""), "manifest"),
    (OPF.replace('href="images/x.png" ', ""), "manifest"),
    (OPF.replace('media-type="image/png" ', ""), "media-type"),
    (OPF.replace('media-type="image/png"',
                 'media-type="application/javascript"'), "media-type"),
    (OPF.replace('id="img"', 'id="chap"'), "duplicate"),
    (OPF.replace('properties="nav"',
                 'properties="nav remote-resources"'), "properties"),
    (OPF.replace('properties="nav"', 'properties="nav scripted"'),
     "properties"),
    (OPF.replace("<spine>", "<spine></spine><spine>"), "spine"),
    (OPF.replace('<itemref idref="chap"/>', '<itemref idref="missing"/>'),
     "itemref"),
    (OPF.replace('<itemref idref="chap"/>', ""), "spine"),
    (OPF.replace(NAV_ITEM, ""), "nav"),
    (OPF.replace(NAV_ITEM,
                 '<item id="nav" href="nav.xhtml" '
                 'media-type="image/svg+xml" properties="nav"/>'),
     "nav"),
    (OPF.replace('href="nav.xhtml"', 'href="missing.xhtml"'), "unresolved"),
    ('<package><manifest><item', "manifest"),
])
def test_bad_manifest_or_spine_is_rejected(tmp_path, opf, needle):
    ok, reason = _validate(tmp_path, opf=opf)
    assert not ok
    assert needle in reason.lower()


def test_nav_fallback_without_property_is_accepted(tmp_path):
    opf = OPF.replace(' properties="nav"', "")
    ok, reason = _validate(tmp_path, opf=opf)
    assert ok, reason


def test_percent_encoded_and_query_hrefs_resolve(tmp_path):
    opf = OPF.replace('href="images/x.png"',
                      'href="images/x%2Epng?v=1"')
    ok, reason = _validate(tmp_path, opf=opf)
    assert ok, reason


def test_malformed_container_and_opf_do_not_raise(tmp_path):
    ok, reason = _validate(
        tmp_path, container="<container><rootfiles>")
    assert not ok and isinstance(reason, str)
    ok, reason = _validate(tmp_path, opf="<package><manifest>")
    assert isinstance(ok, bool) and isinstance(reason, str)
```

- [x] **Step 2: Run tests to verify RED**

```bash
venv/bin/python -m pytest tests/test_review28_opf_policy.py -q
```

Expected: the current validator only checks filename presence and accepts these broken packages; structural helpers do not exist.

- [x] **Step 3: Implement structural validation**

- Add `unquote` support through the helper in Task 1; do not import `posixpath`.
- Implement `_epub_normalize_member_path` with a segment loop: skip empty and `.`; pop on `..` and fail when the stack is empty; reject NUL/control segments; return `None` for an empty result or an absolute path.
- Implement `_epub_zip_member_for_path`: normalize the URL text, reject control, `urlsplit`, reject scheme/netloc, reject leading `/` or any backslash, `unquote` the path, reject control after decoding, join the base directory when `base_member` is given, normalize, and return only an exact member name.
- Implement `_epub_validate_container` exactly as in “Structural package policy”. Keep the existing early presence checks in `_validate_epub_book`; the structural check runs after them and before member scanning. The returned OPF name is the first valid rootfile target.
- Implement `_epub_validate_package` with BeautifulSoup and local-name lookups. It must tolerate self-closing XML item tags (html.parser leaves them as elements) and never raise. Validate in this order: package root/version, manifest presence (if absent return `None` for the compatibility carve-out), items, media types, properties, hrefs, nav, spine, spine `toc`.
- Add the media allowlist helpers. A manifest `href` with a fragment or query resolves after those parts are stripped.
- Call `_epub_validate_container` and `_epub_validate_package` from `_validate_epub_book`; on a problem return `(False, problem)` before scanning members.
- Keep the existing `any(n.endswith("nav.xhtml"))` presence check and the expected chapter-presence loop unchanged.

- [x] **Step 4: Run tests to verify GREEN**

```bash
venv/bin/python -m pytest tests/test_review28_opf_policy.py \
  tests/test_review12_epub_resource_final_validation.py \
  tests/test_review12_epub_resource_packaging.py -q
```

- [x] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review28_opf_policy.py
git commit -m "feat: validate EPUB container, OPF manifest and nav (#28)"
```

---

### Task 4: Keep normal builder books valid and preserve prior books on stricter failures

**Files:**
- Modify: `lj_archiver.py` (`build_year_epub` DOM section ~8180-8300; add `_epub_neutralize_url_attributes` near the builder helpers)
- Test: Create `tests/test_review28_builder_validity.py`

**Interfaces:**
```python
def _epub_canonical_image_url(value, available_by_stem) -> str | None: ...

def _epub_neutralize_url_attributes(
    dom, *, available_by_stem, member_paths, source_member,
    base_url, url_members,
) -> bool: ...
```

- [x] **Step 1: Write failing tests**

Create `tests/test_review28_builder_validity.py`:

```python
"""Issue #28: the builder neutralizes what the validator refuses."""

import hashlib
import zipfile

import lj_archiver

PNG_BYTES = b"LOCAL-PNG-FIXTURE-BYTES"


def _img(ordinal, data=PNG_BYTES, name="x.png",
         url="https://example.com/x.png"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": "downloaded", "data": data, "error": "",
            "attempts": 1}


def _seed_year(tmp_path, year, posts):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    try:
        return [store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images) for url, title, date, html, images in posts]
    finally:
        store.close()


def _members(path):
    with zipfile.ZipFile(path) as zf:
        return [(name, zf.read(name)) for name in zf.namelist()]


def _chapters_text(path):
    return "\n".join(
        data.decode("utf-8", "ignore") for name, data in _members(path)
        if name.endswith((".xhtml", ".html")))


def _build(tmp_path, html, images=None):
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", html,
         images or [])])
    return ids, lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, ids)


def test_builder_neutralizes_url_attributes_and_keeps_hyperlinks(tmp_path):
    html = (
        '<p>attrs</p>'
        '<table background="https://evil/bg.png">'
        '<tr><td background="ftp://evil/t.png">c</td></tr></table>'
        '<blockquote cite="https://evil/source">q</blockquote>'
        '<div href="https://evil/x" longdesc="https://evil/y">d</div>'
        '<button formaction="https://evil/go">go</button>'
        '<a href="https://example.com/ok">ok</a>'
        '<a href="mailto:a@b">mail</a>'
        '<a href="ftp://evil/bad">bad</a>'
        '<map name="m"><area href="javascript:alert(1)" alt="a"></map>'
        '<img src="images/x.png" longdesc="https://evil/desc">')
    ids, report = _build(tmp_path, html, [_img(1)])
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapters_text(report["path"])
    for token in ("evil", "formaction", "longdesc", "background=",
                  "cite=", "ftp://"):
        assert token not in chapter, token
    assert 'href="https://example.com/ok"' in chapter
    assert "mailto:a@b" in chapter


def test_builder_rewrites_svg_image_and_drops_unsafe_paint(tmp_path):
    sha = hashlib.sha256(PNG_BYTES).hexdigest()
    alias = f"images/{sha}.jpg"
    html = (
        '<p>svg</p>'
        '<svg xmlns:xlink="http://www.w3.org/1999/xlink">'
        f'<image href="{alias}" width="8" height="8"></image>'
        f'<image xlink:href="{alias}" width="8" height="8"></image>'
        '<image href="https://evil/x.png"></image>'
        '<rect fill="url(https://evil/p.svg#x)" stroke="red"></rect>'
        '</svg>')
    ids, report = _build(tmp_path, html, [_img(1)])
    assert report["status"] == "SUCCESS", report["error"]
    ok, reason = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok, reason
    chapter = _chapters_text(report["path"])
    canonical = f"images/{sha}.png"
    assert chapter.count(canonical) >= 2
    assert "evil" not in chapter
    assert 'stroke="red"' in chapter
    assert "fill=" not in chapter


def test_stricter_validation_failure_preserves_previous_book(
        tmp_path, monkeypatch):
    first = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00",
         "<p>first</p>", [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, first)
    assert report["status"] == "SUCCESS", report["error"]
    target = report["path"]
    before = target.read_bytes()

    second = _seed_year(tmp_path, 2024, [
        ("https://x/b.html", "Beta", "2024-02-02 11:00",
         "<p>second</p>", [])])
    ids = first + second
    real_write = lj_archiver.epub.write_epub

    def corrupt_manifest(path, book, *args, **kwargs):
        real_write(path, book, *args, **kwargs)
        with zipfile.ZipFile(path) as zf:
            members = [(name, zf.read(name)) for name in zf.namelist()]
        opf = next(name for name, _ in members if name.endswith(".opf"))
        rewritten = []
        for name, data in members:
            if name == opf:
                text = data.decode("utf-8")
                text = text.replace(
                    "<manifest>",
                    '<manifest><item id="evil" href="https://evil/x.js" '
                    'media-type="application/javascript"/>')
                data = text.encode("utf-8")
            rewritten.append((name, data))
        with zipfile.ZipFile(path, "w") as zf:
            for name, data in rewritten:
                zf.writestr(name, data)

    monkeypatch.setattr(lj_archiver.epub, "write_epub",
                        corrupt_manifest)
    failed = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert failed["status"] == "FAILED"
    assert target.read_bytes() == before
```

The injected OPF item is both external and an unsafe media type, so Task 3 rejects the book after EbookLib has written the temp file. The builder's existing exception path unlinks the temp file and returns `FAILED`; `target` is never replaced.

- [x] **Step 2: Run tests to verify RED**

```bash
venv/bin/python -m pytest tests/test_review28_builder_validity.py -q
```

Expected: the new attribute classes survive into the chapter and the stricter validator rejects the book, or the monkeypatched writer exposes that the current builder has no neutralizer.

- [x] **Step 3: Implement the builder pass**

- Add `_epub_canonical_image_url`: take `_epub_url_text`, `urlsplit`, require an `images/<basename>` path, take the basename stem, and return `images/<available_by_stem[stem]>` when present, else `None`.
- Add `_epub_neutralize_url_attributes` and call it on `dom` after the existing `_fix_*` blocks and immediately before the final `post_html = str(dom)` decision. Return whether anything changed; serialize when changed.
- Iterate `dom.find_all(True)` and `list(element.attrs)`; use `_epub_local_name` for tags and attributes.
- Remove `srcdoc` and `xml:base`.
- For each URL attribute: if it is a stylesheet `link` or a hyperlink already handled, leave it; if always-active, remove; if `usemap`, keep only `#...`; if `a`/`area` `href`, keep only `_epub_href_is_safe`; otherwise classify.
- For `relative-unresolved` resource attributes, try `_epub_canonical_image_url` and replace only when non-`None`; otherwise remove.
- For external/unsupported/invalid resource attributes, remove. Do not remove the element text; existing `_drop_use` already handles external `<use>`.
- For SVG presentation attributes: rewrite with
  `_epub_rewrite_css_refs("x:" + value, base_url=base_url,
  source_member=source_member, url_members=url_members,
  declarations_only=True)`, strip the `x:` prefix, recheck with
  `_epub_css_value_problem`; remove unsafe values, keep safe values,
  and store the rewritten value when it changed.
- Pass `base_url=post.get("url") or ""`, `source_member=f"EPUB/{post['id']}.xhtml"`, `member_paths=catalog["member_paths"]`, `url_members=catalog["url_members"]` from `build_year_epub`.
- Do not change `sanitize_xhtml`, the existing `_fix_*` predicates, the placeholder logic, or the temp-write/validate/`os.replace` flow. The existing failure path is what preserves the old book.

- [x] **Step 4: Run tests to verify GREEN**

```bash
venv/bin/python -m pytest tests/test_review28_builder_validity.py \
  tests/test_review12_epub_resource_final_validation.py \
  tests/test_review12_epub_resource_packaging.py \
  tests/test_review12_epub_css_packaging.py \
  tests/test_epub_yearly.py -q
```

- [x] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_review28_builder_validity.py
git commit -m "fix: neutralize active EPUB attributes in builder (#28)"
```

---

### Task 5: Document the policy and run the final verification gate

**Files:**
- Modify: `README.md` (EPUB section), `README.ru.md` (EPUB section), `CHANGELOG.md` (`[Unreleased]`)
- Test: no new code; run the existing and new suites

- [x] **Step 1: Update documentation**

Add a concise policy paragraph in the English and Russian EPUB sections:

> Every XHTML and SVG member is checked against a static allowlist. Active elements, active link relations, meta refresh, `srcdoc` and active URL attributes are refused; all resource attributes must resolve to a packaged member, an internal fragment or a bounded base64 data URI; ordinary `http(s)`/`mailto` hyperlinks remain allowed. Styles and SVG paint values use the same in-repo CSS policy. The container, OPF manifest/spine and nav document are validated structurally. Nested `srcdoc` scanning is limited to depth 3 and 200,000 nodes per member.

Add a `CHANGELOG.md` `[Unreleased]` entry:

```markdown
- EPUB: validate every XHTML/SVG member, all URL-bearing attributes,
  container/OPF/nav structure and bounded `srcdoc` content; add SVG
  paint and active-link-rel coverage without weakening existing checks.
```

- [x] **Step 2: Run the focused suites**

```bash
venv/bin/python -m pytest \
  tests/test_review28_url_policy.py \
  tests/test_review28_member_policy.py \
  tests/test_review28_opf_policy.py \
  tests/test_review28_builder_validity.py \
  tests/test_review12_epub_resource_final_validation.py \
  tests/test_review12_css_tokenizer.py \
  tests/test_review12_css_corpus.py -q
```

- [x] **Step 3: Run the full offline suite and static checks**

```bash
venv/bin/python -m pytest -q
venv/bin/python -m pyflakes lj_archiver.py tests/test_review28_*.py
venv/bin/python -m py_compile lj_archiver.py
venv/bin/python lj_archiver.py --help
git diff --check
git diff -U0 -- lj_archiver.py | grep '^+' | grep -v '^+++' \
  | awk 'length($0) > 89 { print; bad=1 } END { exit bad }'
```

- [x] **Step 4: Commit**

```bash
git add README.md README.ru.md CHANGELOG.md
git commit -m "docs: document the EPUB static-only validator (#28)"
```

---

## Existing tests that must keep passing unchanged

Run these after every task, not only at the end:

- `tests/test_review12_epub_resource_final_validation.py` — the canonical validator contract: local resources, relative `../` member paths, bounded data URIs, external refusals, stylesheet messages, style-attribute smuggling, packaged CSS.
- `tests/test_review12_css_tokenizer.py`, `tests/test_review12_css_corpus.py`, `tests/test_review12_css_review_regressions.py`, `tests/test_review12_css_review2_regressions.py`, `tests/test_review12_css_review3_regressions.py`, `tests/test_review12_css_review4_regressions.py` — `#27` scanner behavior reused by the new SVG/style paths.
- `tests/test_review12_epub_resource_packaging.py`, `tests/test_review12_epub_css_packaging.py` — builder packaging, external-reference sweep, stored HTML unchanged.
- `tests/test_review12_audit_regressions.py`, `tests/test_review12_visible_bumps.py`, `tests/test_review12_generation_bump.py` — validation and publication interactions.
- `tests/test_epub_yearly.py` — including `test_corrupt_entry_fails_and_preserves_previous_book`.
- `tests/test_run.py` — including `test_run_failed_year_build_preserves_previous_book`.
- `tests/test_comments_extract.py` — pinned `sanitize_xhtml` behavior.
- `tests/test_fix_h5.py`, `tests/test_fixpass2.py`, `tests/test_recovery.py` — reference-fixing and recovery paths.
- `tests/test_review12_cross_format.py::test_no_new_default_dependencies` — no new import top-level module.

## Self-Review

### Spec coverage

| Requirement | Implementation / test |
|---|---|
| Allowlist policy for every XHTML/SVG member | Tasks 2 and 3; `.svg` added to the member loop; standalone SVG test |
| Reject active elements and external form actions | Task 2 active-tag set, `meta refresh`, active `link rel`, always-active URL attributes |
| Scan all URL-bearing attributes | Task 1 vocabulary and `_epub_attribute_policy_problem`; Task 2 generic scan; Task 4 neutralizer |
| Recurse `srcdoc`/nested documents with limits | Task 2 depth and node-budget tests |
| Validate OPF manifest/item refs, container/nav | Task 3 structural validator and tests |
| Reuse `#27` CSS scanner | `_epub_css_reference_problem` retained; `_epub_css_value_problem` uses `_css_policy_problem` in declarations mode |
| Object/embed/iframe/script/forms | Task 2 active-element table |
| Namespaced SVG, mixed case, whitespace, entities | Task 1 normalization; Task 2 `_epub_local_name`, obfuscation tests |
| OPF/srcdoc/malformed tests | Tasks 2 and 3 |
| Normal builder books stay valid | Task 4 neutralizer plus full existing builder suite |
| Failures never replace a prior book | Task 4 `test_stricter_validation_failure_preserves_previous_book`; existing retain tests |
| No weakening | Existing reason strings and manifest-less fixture compatibility preserved; `sanitize_xhtml` untouched |

### Residuals and deliberate limits

- **Manifest-less OPF compatibility carve-out.** Existing `_tiny_book` fixtures use `<package .../>` with no manifest. Task 3 accepts that shape after root/version checks while fully validating every manifest that exists. This is a test-compatibility carve-out, not a general weakening; a future cleanup can migrate those fixtures and remove it.
- **External ordinary hyperlinks remain allowed.** `http(s)`, `mailto` and protocol-relative `a`/`area` links are documented as an offline-book limit; resource references to the same URLs are refused.
- **XHTML well-formedness is not enforced.** `html.parser` accepts fragments and malformed markup, matching the existing validator; malformed input is guaranteed not to raise, not guaranteed to be rejected unless it contains a policy violation.
- **`srcdoc` is always refused even when the nested document is safe.** Recursion exists to report nested hazards and enforce depth/budget. The validator does not attempt to rewrite or allow safe nested documents.
- **NCX link targets are not URL-scanned.** The NCX is validated as a manifest/spine `toc` reference and its XML structure is left to the existing member policy; only `.xhtml`/`.html`/`.svg` and CSS are content-scanned. This is a deliberate scope boundary.
- **No `xml.etree` and no `posixpath`.** Container/OPF parsing uses BeautifulSoup, and path normalization is a local segment loop, keeping `test_no_new_default_dependencies` unchanged and avoiding platform path semantics.
- **Bounds are constants.** Depth 3 and 200,000 nodes are policy values; a future issue may make them configurable, but this plan keeps them fixed and documented.

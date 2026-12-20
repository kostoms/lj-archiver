# SVG Image Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps
> use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Accept structurally valid SVG images as downloaded/captured image
resources, keep the raw bytes for the archive and Markdown, and package a
strictly neutralised SVG variant in EPUB so the existing self-containment
validator still passes.

**Architecture:** SVG is recognised by parsing the XML root, not by a
leading `<`. `lxml` is used with entities disabled, DTD loading disabled and
no network. A deterministic allowlist sanitizer serialises the safe subset;
the builder uses it for post images and CSS-only image resources. A failed
sanitizer result makes that image unavailable for EPUB (placeholder/count),
while the stored raw bytes and Markdown copy remain untouched.

**Tech Stack:** Python >= 3.9, `lxml` (now declared directly; already a
transitive dependency of EbookLib), tinycss2 for `<style>`/`style`
attributes, offline pytest.

**Spec:** review14 attachment §"SVG"; Forgejo issue R14-7. Depends on
R14-6 (CSS at-rule normalisation).

## Global Constraints

- No change to stored HTML, `posts.html`, image SHA-256 values or the DB
  schema; the raw SVG file stays the archived bytes.
- The final `_validate_epub_book` self-containment policy remains the
  authority; the sanitizer is defence in depth, not a replacement.
- No network, DTD, entity expansion or XInclude. DOCTYPE/ENTITY input is
  refused, not resolved.
- Limits are exact: `MAX_SVG_BYTES = 2 * 1024 * 1024`,
  `MAX_SVG_NODES = 20_000`, `MAX_SVG_DEPTH = 64`.
- An unsafe/oversize/unparseable SVG is not published into EPUB; it is
  counted unavailable and replaced by the in-book placeholder where a
  chapter references it. Markdown keeps the original.
- `lxml` is added to `requirements.txt`/lock; no other new dependency.
- Added/modified production lines <= 88 characters.

## Review Focus

1. **HTML error pages must still be rejected.** A leading `<html>` or a
   malformed XML payload is not an SVG; only the exact SVG namespace root
   is accepted. [Task 1]
2. **XML attacks must not reach the parser as active content.** XXE,
   billion laughs, external DTD, DOCTYPE, processing instructions and
   `xml:base` are refused/removed; the parser never resolves entities or
   fetches a DTD. [Task 1]
3. **SVG paint/URL surface.** `href`/`xlink:href` may be `#fragment` or a
   bounded raster data URI; external/`javascript:` refs are removed.
   `style`/`<style>` reuses tinycss2; `@import`/external `url()` is
   dropped. [Task 1]
4. **The EPUB member is safe and self-contained.** The chapter SVG item
   contains no script/event/foreignObject/external URL; the final ZIP
   validator accepts it. [Task 2]
5. **Raw archive fidelity.** The DB/Markdown raw SVG is byte-identical to
   the captured bytes even when the EPUB variant was neutralised. [Task 2]

---

## Task 1: Secure parse, sniff and sanitizer

**Files:**
- Modify: `lj_archiver.py:1742-1805` (image tables/validation),
  `:2021-2037` (`_sniff_image_ext`), add SVG helpers near the image
  helpers
- Modify: `requirements.txt`; regenerate `requirements.lock.txt`
- Modify: `tests/test_artifact_integrity.py` image matrix
- Create: `tests/test_review14_svg.py`

**Interfaces:**
- Consumes: `lxml.etree`, existing `_safe_epub_css`,
  `_epub_sanitize_style_attribute`, `_IMAGE_MIME_BY_EXT`,
  `_IMAGE_EXTS_BY_MIME`.
- Produces:
  - `MAX_SVG_BYTES`, `MAX_SVG_NODES`, `MAX_SVG_DEPTH`
  - `_svg_root_kind(data: bytes) -> str | None` (returns `".svg"` only for
    the exact `{http://www.w3.org/2000/svg}svg` root)
  - `sanitize_svg_bytes(data: bytes) -> bytes | None` (safe serialized
    bytes, or `None` for non-SVG/unsafe/limit failure)
  - `_epub_book_image_member(sha, relative_path, data, mime) -> tuple[str, bytes, str] | None`
    returning `(images/<sha>.<ext>, book_bytes, book_mime)`; for SVG it
    returns the sanitized bytes under the original `.svg` member, for
    non-SVG it returns the original member/bytes/mime, and `None` means
    this image is unavailable for EPUB
  - `_svg_css_text(text, declarations_only=False) -> str` — tinycss2 pass
    that removes every non-fragment `url()`/`@import`
  - `.svg` entries in both image extension/mime tables

- [ ] **Step 1: Add the dependency**

Add `lxml>=5.0` to `requirements.txt` and regenerate:

```bash
uv pip compile requirements.txt --universal --python-version 3.9 \
  --output-file requirements.lock.txt
```

Inspect the lock: `lxml` already appears transitively; it must remain one
entry with a 3.9-compatible pin. Add `lxml` to the allowed dependency set
in `tests/test_review12_cross_format.py` (it will be imported directly).

- [ ] **Step 2: Write failing recognition tests**

```python
# tests/test_review14_svg.py
import lj_archiver

SAFE = (b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8">'
        b'<rect width="8" height="8" fill="red"/></svg>')
HTML = b"<html><body>error</body></html>"


def test_svg_is_recognised_by_its_namespace_root():
    ok, mime, error = lj_archiver._validate_image_content(
        SAFE, "image/svg+xml")
    assert (ok, mime, error) == (True, "image/svg+xml", "")


def test_html_is_not_an_svg():
    ok, mime, error = lj_archiver._validate_image_content(HTML, None)
    assert ok is False and mime is None


def test_svg_declared_as_html_is_rejected():
    ok, _, _ = lj_archiver._validate_image_content(
        SAFE, "text/html")
    assert ok is False
```

- [ ] **Step 3: Implement recognition**

Use one secure parser factory:

```python
def _svg_parser():
    from lxml import etree
    return etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False,
        huge_tree=False, recover=False)
```

`_svg_root_kind`:
- reject `b"<!DOCTYPE"` / `b"<!ENTITY"` case-insensitively before parsing;
- parse `data` with `etree.fromstring`;
- require the root tag exactly
  `{http://www.w3.org/2000/svg}svg`;
- return `".svg"`; on any exception return `None`.

Extend `_sniff_image_ext`: keep the magic checks first; if none match and
the stripped data starts with `<`, call `_svg_root_kind`; return `".svg"`
when it is SVG. Add `".svg": "image/svg+xml"` and the reverse mapping.
Remove the unconditional leading-`<` HTML rejection in
`_validate_image_content`; reject with "HTML/XML payload, not a supported
image" only when the signature is still unknown. Declared MIME validation
already compares the sniffed family, so `text/html` against SVG fails.

- [ ] **Step 4: Write failing sanitizer tests (one case per attack)**

```python
import pytest

ATTACKS = [
    b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://e/x.png"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><use href="https://e/x.svg#a"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="background:url(https://e/x)"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(data:image/png;base64,AAAA)"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import "https://e/x.css";</style></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><image href="javascript:alert(1)"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><animate attributeName="href" to="https://e/x"/></svg>',
    b'<svg xmlns="http://www.w3.org/2000/svg"><set attributeName="onclick" to="alert(1)"/></svg>',
    b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x "boom">]><svg xmlns="http://www.w3.org/2000/svg">&x;</svg>',
    b'<!DOCTYPE svg SYSTEM "https://e/x.dtd"><svg xmlns="http://www.w3.org/2000/svg"/>',
    b'<svg xmlns="http://www.w3.org/2000/svg" xml:base="https://e/"><rect/></svg>',
]

@pytest.mark.parametrize("data", ATTACKS)
def test_attack_is_neutralised_or_rejected(data):
    out = lj_archiver.sanitize_svg_bytes(data)
    assert out is None or (
        b"script" not in out.lower()
        and b"onload" not in out.lower()
        and b"foreignobject" not in out.lower()
        and b"https://" not in out.lower()
        and b"javascript:" not in out.lower()
        and b"data:image" not in out.lower()
        and b"@import" not in out.lower()
        and b"<!doctype" not in out.lower()
        and b"<!entity" not in out.lower()
    )


def test_safe_svg_survives_and_keeps_fragment_paint():
    data = (b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<defs><linearGradient id="g"/></defs>'
            b'<rect fill="url(#g)" width="8" height="8"/></svg>')
    out = lj_archiver.sanitize_svg_bytes(data)
    assert out is not None
    assert b'url(#g)' in out
```

Add explicit tests for the 2 MiB cap, 20,001 nodes and depth 65 (expect
`None`), and a benign SVG with `xmlns:xlink`, `use href="#icon"` and an
`image href="data:image/png;base64,..."` (expect accepted).

- [ ] **Step 5: Implement the sanitizer**

Walk the tree iteratively with a `(node, depth)` stack:
- count every element/comment/PI; reject above 20,000 nodes or depth 64;
- drop comments/PIs; drop `script`, `foreignObject`, `handler`,
  `listener`, `prefetch`, `animate`, `animateMotion`,
  `animateTransform`, `set`, `discard`;
- allow only the SVG drawing subset (root `svg`, `g`, `defs`, `symbol`,
  `use`, `image`, shapes, text/tspan/textPath, gradients/stops, pattern,
  clipPath, mask, filter primitives, marker/view, `style`, `title`,
  `desc`); drop any other element and its subtree;
- drop `on*`, `xml:base`, `xmlns:ev` and unknown attributes; keep
  geometry/presentation/`id`/`class`/`role`/`aria-*`/`xmlns`/`xmlns:xlink`;
- for `href`/`xlink:href`: keep `#fragment` and bounded
  `data:image/(png|jpeg|gif|webp);base64,...`; remove anything else;
- for SVG paint attributes (`fill`, `stroke`, `clip-path`, `mask`,
  `filter`, `marker-start/mid/end`): keep plain paint/`none`/`url(#frag)`;
  remove the attribute when its `url(...)` target is external;
- for `style` attributes: run a dedicated SVG CSS pass (tinycss2) that
  keeps only `url(#fragment)` targets, then
  `_epub_sanitize_style_attribute(value, member_paths=frozenset())`;
  remove the attribute if empty;
- for `<style>` elements: run the same fragment-only SVG CSS pass, then
  `_safe_epub_css(text, member_paths=frozenset())`; remove the element if
  empty. Data/external `url()` is stricter here than the general EPUB CSS
  policy: only fragments survive in SVG styling.
- serialize with `etree.tostring(root, encoding="utf-8",
  xml_declaration=False)`. Return the original bytes when nothing changed
  (avoid gratuitous rewrites); return `None` on parse/limit failure.

The allowlist sets live next to the helper as
`_SVG_ALLOWED_ELEMENTS`/`_SVG_ALLOWED_ATTRIBUTES` frozensets so tests can
assert the policy, not a regex.

- [ ] **Step 6: Run the recognition/sanitizer tests**

```bash
venv/bin/python -m pytest -q tests/test_review14_svg.py \
  tests/test_artifact_integrity.py -k 'image or svg'
```

Expected: all attack cases neutralised/rejected; safe SVG accepted;
`<html>` rejected; no hang on billion laughs.

- [ ] **Step 7: Commit**

```bash
git add requirements.txt requirements.lock.txt lj_archiver.py \
  tests/test_review14_svg.py tests/test_artifact_integrity.py \
  tests/test_review12_cross_format.py
git commit -m "feat: recognise and sanitize SVG image resources (#R14-7)"
```

## Task 2: EPUB packaging and validator integration

**Files:**
- Modify: `lj_archiver.py:6688` (`_EPUB_IMAGE_MEMBER_EXTS`),
  `:6786-6898` (`_epub_resource_catalog`), `:8936-9460`
  (`build_year_epub` image add path)
- Test: `tests/test_review14_svg.py`, existing EPUB packaging tests

**Interfaces:**
- Consumes: `sanitize_svg_bytes(data)`.
- Produces: `images/<sha>.svg` members whose bytes are the sanitized
  variant; raw files under `epub-data/images/<sha>.svg` unchanged.

- [ ] **Step 1: Add packaging tests**

```python
# tests/test_review14_svg.py
from test_review26_review_regressions import _entry, _img, _res, _seed

URL = "https://alice.livejournal.com/2024/01/01/1.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
SVG_URL = "https://alice.livejournal.com/img/a.svg"
ATTACK = (b'<svg xmlns="http://www.w3.org/2000/svg">'
          b'<script>alert(1)</script><rect width="8" height="8"/></svg>')
SAFE = (b'<svg xmlns="http://www.w3.org/2000/svg">'
        b'<rect width="8" height="8" fill="red"/></svg>')


def test_post_svg_is_sanitized_in_the_epub_but_raw_file_is_untouched(
        tmp_path):
    import hashlib
    import zipfile
    import lj_archiver

    pid = _seed(tmp_path, [_img(1, url=SVG_URL, data=ATTACK)], [],
                html='<p><img src="' + SVG_URL + '"></p>')
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    sha = hashlib.sha256(ATTACK).hexdigest()
    raw = (tmp_path / "epub" / "2024" / "epub-data" / "images"
           / f"{sha}.svg")
    assert raw.read_bytes() == ATTACK
    with zipfile.ZipFile(report["path"]) as zf:
        member = zf.read(f"EPUB/images/{sha}.svg")
        chapter = zf.read(f"EPUB/{pid}.xhtml").decode()
    assert b"<script" not in member.lower()
    assert b"alert(1)" not in member
    assert f'src="images/{sha}.svg"' in chapter
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_css_only_svg_is_packaged_without_external_refs(tmp_path):
    import hashlib
    import zipfile
    import lj_archiver

    css = b".bg{background:url(" + SVG_URL.encode() + b")}"
    pid = _seed(
        tmp_path, [],
        [_res(1, css, "stylesheet", CSS_URL),
         _res(2, SAFE, "image", SVG_URL)],
        html='<div style="background:url(' + SVG_URL + ')">x</div>')
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    sha = hashlib.sha256(SAFE).hexdigest()
    with zipfile.ZipFile(report["path"]) as zf:
        css_members = b"\n".join(
            zf.read(name) for name in zf.namelist()
            if name.endswith(".css"))
        member = zf.read(f"EPUB/images/{sha}.svg")
    assert b"https://alice.livejournal.com" not in css_members
    assert f"../images/{sha}.svg".encode() in css_members
    assert b"https://" not in member
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]
```


- [ ] **Step 2: Implement build-time sanitization**

- Add `"svg"` to `_EPUB_IMAGE_MEMBER_EXTS`.
- Implement `_epub_book_image_member` in the image helpers: normalize
  `relative_path` to its `images/<sha>.<ext>` member. For an SVG `mime`
  call `sanitize_svg_bytes(data)`; return `None` when it fails, otherwise
  `(member, sanitized, mime)`. For other image types return
  `(member, data, mime)` unchanged.
- In `_epub_resource_catalog`, for a downloaded image row call
  `_epub_book_image_member`; if `None`, set `packageable=False` with a
  reason and count it unavailable; otherwise replace
  `info["data"]`/`info["mime_type"]` with the returned book payload.
  The stored member name stays `images/<sha>.svg`; the raw file is not
  rewritten.
- In `build_year_epub`'s post-image loop, call the same helper for every
  downloaded image and use the returned bytes for
  `epub.EpubImage.content`. If `None`, count `unavailable` and add the
  source URL to `failed_refs` so the chapter uses the placeholder.
  `available_by_stem` must still map the stem to the same
  `images/<sha>.svg` name.
- CSS-only SVG rows arrive through the catalog already sanitized; they
  keep their `images/<sha>.svg` member name.
- Do not add SVG data URIs to `_epub_data_uri_is_safe`; inline
  `data:image/svg+xml` remains refused.

- [ ] **Step 3: Verify the final ZIP**

```bash
venv/bin/python -m pytest -q tests/test_review14_svg.py \
  tests/test_review12_epub_resource_packaging.py \
  tests/test_review12_epub_resource_final_validation.py \
  tests/test_review28_member_policy.py
```

Expected: build succeeds; `_validate_epub_book` returns `(True, "ok")`;
sanitized SVG has no active/external content; existing XHTML/SVG member
tests unchanged.

- [ ] **Step 4: Update docs and commit**

- README/README.ru: SVG is now supported as an image with the exact
  limits, sanitised for EPUB; raw SVG is stored for MD; external refs are
  removed; no pixel-perfect claim.
- CHANGELOG `[Unreleased]`: add SVG support and the sanitizer limits.
- Add `lxml` to Acknowledgements/dependency notes if the README lists
  libraries.

```bash
git add lj_archiver.py tests/test_review14_svg.py README.md README.ru.md \
  CHANGELOG.md
git commit -m "feat: package sanitized SVG images in EPUBs (#R14-7)"
```

## Acceptance and rollback

- Safe SVG post images and CSS-only SVG resources are stored, referenced
  and packaged; EPUB copies are neutralised and pass the final validator.
- HTML/XML error payloads, XXE/DTD/entity inputs, active elements,
  external `href`/paint, `@import` and limit violations are rejected or
  neutralised; raw archive/Markdown bytes are unchanged.
- No schema/layout migration. Existing archives have no SVG rows and are
  unaffected; a rebuilt book picks up sanitised SVG. Rollback is a code
  revert; raw files remain valid.

# AVIF and EPUB-Safe BMP Conversion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use
> superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps
> use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Recognise AVIF images from their ISO-BMFF `ftyp` brand, store the
original bytes for the archive/Markdown, and package AVIF and BMP as
EPUB 3.3-safe PNG/JPEG members. Make Pillow a mandatory dependency so this
does not repeat the optional-pypdf history.

**Architecture:** `Pillow>=11.3.0` is declared in `requirements.txt`.
`_sniff_image_ext` recognises `avif`/`avis`; `_validate_image_content`
accepts `image/avif`. A build-time `_epub_safe_raster` decodes the first
frame, checks the pixel cap, and re-encodes: alpha -> PNG, no alpha -> JPEG,
BMP -> PNG. The shared image-member helper introduced by the SVG plan maps
the original content-addressed file to the converted EPUB member; raw files
and the DB rows never change.

**Tech Stack:** Python >= 3.9, `Pillow>=11.3.0` (11.3 is the last 3.9
release and the first with AVIF wheels; 12 needs >=3.10, 13 needs >=3.11),
tinycss2/image pipeline, offline pytest.

**Spec:** review14 attachment §"AVIF"; Forgejo issue R14-8. Depends on
R14-7 for the shared image-pipeline helper.

## Global Constraints

- Pillow is mandatory; no optional AVIF branch and no `requirements-test-*`
  equivalent for images. On platforms whose wheel lacks AVIF, conversion
  fails closed (EPUB image unavailable) rather than publishing a foreign
  resource; Markdown keeps the original.
- AVIF/BMP are never packaged as AVIF/BMP in EPUB 3.3 target books. EPUB
  3.4 adds AVIF, but broad reader/validator compatibility is the project
  target; document the version nuance.
- `image/avif` is the only new MIME; no AVIF sequence survives as an
  animation (first frame only).
- Pixel cap: `MAX_EPUB_IMAGE_PIXELS = 40_000_000`; check before `load()`
  and catch `DecompressionBombError`.
- Raw bytes, SHA-256, `posts.html`, schema and the `resources`/`images`
  layout are unchanged.
- Added/modified production lines <= 88 characters.

## Review Focus

1. **Signature and MIME.** `ftyp` + `avif`/`avis` is recognised; a declared
   `image/avif` agrees; a declared wrong type is refused. [Task 1]
2. **Alpha branch.** RGBA/LA AVIF becomes PNG; RGB AVIF becomes JPEG;
   BMP becomes lossless PNG. [Task 2]
3. **Animated `avis`.** Only the first frame is decoded/saved; no
   `save_all`; the output is a single static image. [Task 2]
4. **Decompression bomb.** Size is checked before `load()`; an oversize or
   undecodable image returns `None` and is counted unavailable, not a
   crash or a foreign member. [Task 2]
5. **Member remapping.** A chapter that referenced `images/<sha>.avif`
   must reference the converted `images/<sha>.png|jpg`; a CSS-only AVIF
   must be mapped before CSS rewriting, and the old AVIF must not appear
   in the final ZIP. [Task 2]

---

## Task 1: Pillow dependency, AVIF sniff and validation

**Files:**
- Modify: `requirements.txt`; regenerate `requirements.lock.txt`
- Modify: `lj_archiver.py:1742-1805`, `:2021-2037`
- Modify: `tests/test_review12_cross_format.py` dependency sets
- Create: `tests/fixtures/tiny_rgba.avif`,
  `tests/fixtures/tiny_rgb.avif`, `tests/fixtures/tiny_anim.avif`,
  `tests/fixtures/tiny_24bit.bmp`
- Create: `tests/test_review14_avif_bmp.py`

**Interfaces:**
- Consumes: `_IMAGE_MIME_BY_EXT`, `_IMAGE_EXTS_BY_MIME`,
  `_sniff_image_ext`, `_validate_image_content`.
- Produces:
  - `"avif"` entries in both tables
  - AVIF branch in `_sniff_image_ext`
  - fixtures for decode/conversion tests
  - `Pillow` in the default-dependency allowlist

- [ ] **Step 1: Add Pillow and generate fixtures**

```bash
# requirements.txt
Pillow>=11.3.0

uv pip compile requirements.txt --universal --python-version 3.9 \
  --output-file requirements.lock.txt
```

The lock must select 11.3.0 on 3.9, 12.x on 3.10 and 13.x on
3.11+ (or the nearest uv-universal equivalents). Verify with `pip check`
on 3.9 and 3.12. Add `PIL` to the allowed set in
`tests/test_review12_cross_format.py`.

Generate the fixtures once (Pillow 11.3+):

```python
from PIL import Image

Image.new("RGBA", (2, 2), (255, 0, 0, 128)).save(
    "tests/fixtures/tiny_rgba.avif", "AVIF")
Image.new("RGB", (2, 2), (0, 128, 255)).save(
    "tests/fixtures/tiny_rgb.avif", "AVIF")
frames = [Image.new("RGB", (2, 2), color)
          for color in ((255, 0, 0), (0, 255, 0))]
frames[0].save("tests/fixtures/tiny_anim.avif", "AVIF",
               save_all=True, append_images=frames[1:], duration=100)
Image.new("RGBA", (2, 2), (0, 255, 0, 255)).save(
    "tests/fixtures/tiny_24bit.bmp", "BMP")
```

Do not generate fixtures at test time; commit the four small files. If a
platform cannot write AVIF (rare), generate them in a supported Linux
environment and keep the fixture tests skip-free on CI.

- [ ] **Step 2: Write failing recognition tests**

```python
# tests/test_review14_avif_bmp.py
from pathlib import Path
import lj_archiver

FIXTURES = Path(__file__).parent / "fixtures"
RGBA = (FIXTURES / "tiny_rgba.avif").read_bytes()
RGB = (FIXTURES / "tiny_rgb.avif").read_bytes()
BMP = (FIXTURES / "tiny_24bit.bmp").read_bytes()


def test_avif_signature_and_mime():
    assert lj_archiver._sniff_image_ext(RGBA) == ".avif"
    ok, mime, error = lj_archiver._validate_image_content(
        RGBA, "image/avif")
    assert (ok, mime, error) == (True, "image/avif", "")


def test_avif_declared_as_png_is_rejected():
    ok, _, _ = lj_archiver._validate_image_content(
        RGBA, "image/png")
    assert ok is False


def test_avis_brand_is_recognised():
    # tiny_anim.avif has major brand avis or a compatible avis brand.
    anim = (FIXTURES / "tiny_anim.avif").read_bytes()
    assert lj_archiver._sniff_image_ext(anim) == ".avif"
```

- [ ] **Step 3: Run to verify failure**

Run: `venv/bin/python -m pytest -q tests/test_review14_avif_bmp.py -k avif`
Expected: `.avif` is `None` / validation false.

- [ ] **Step 4: Implement AVIF sniff/validation**

In `_sniff_image_ext`, after the BMP check:

```python
if data[4:8] == b"ftyp" and (
        data[8:12] in (b"avif", b"avis")
        or b"avif" in data[16:64]
        or b"avis" in data[16:64]):
    return ".avif"
```

Bound the compatible-brand search to the `ftyp` box (read its 4-byte
big-endian size; do not scan arbitrary bytes). Add
`".avif": "image/avif"` and `"image/avif": {".avif"}`. `_validate_image_content`
needs no Pillow import: it recognises the signature and compares the
declared MIME family exactly like the other formats.

- [ ] **Step 5: Run recognition tests**

Run: `venv/bin/python -m pytest -q tests/test_review14_avif_bmp.py -k 'avif or mime'`
Expected: all pass, no decode yet.

- [ ] **Step 6: Commit**

```bash
git add requirements.txt requirements.lock.txt lj_archiver.py \
  tests/fixtures/tiny_*.avif tests/fixtures/tiny_24bit.bmp \
  tests/test_review14_avif_bmp.py tests/test_review12_cross_format.py
git commit -m "feat: recognise AVIF images and make Pillow mandatory (#R14-8)"
```

## Task 2: EPUB-safe conversion and member remapping

**Files:**
- Modify: `lj_archiver.py` image helpers, `_EPUB_IMAGE_MEMBER_EXTS`
  (`:6688`), `_epub_resource_catalog` (`:6786-6898`), post-image loop in
  `build_year_epub` (`:8936-9460`)
- Modify: `tests/test_review14_avif_bmp.py`
- Modify: `tests/test_review26_review_regressions.py` (BMP expectations)
- Test: `tests/test_review14_avif_bmp.py`, EPUB packaging tests

**Interfaces:**
- Consumes: `Pillow`, the shared image member helper from R14-7.
- Produces:
  - `MAX_EPUB_IMAGE_PIXELS = 40_000_000`
  - `_epub_safe_raster(data: bytes, mime: str) -> tuple[bytes, str, str] | None`
    returning `(bytes, mime, ext_without_dot)` where ext is `png` or `jpg`
  - `_epub_book_image_member(sha, relative_path, data, mime) -> tuple[str, bytes, str] | None`
    returning `(images/<sha>.<ext>, bytes, mime)`; for AVIF/BMP it is the
    converted PNG/JPEG member; for other images it is the R14-7 identity
    (and SVG sanitizer); `None` means unavailable for EPUB

- [ ] **Step 1: Write failing conversion tests**

```python
def test_avif_with_alpha_becomes_png():
    out = lj_archiver._epub_safe_raster(RGBA, "image/avif")
    assert out is not None
    data, mime, ext = out
    assert (mime, ext) == ("image/png", "png")
    from PIL import Image
    from io import BytesIO
    assert Image.open(BytesIO(data)).mode in ("RGBA", "LA")


def test_avif_without_alpha_becomes_jpeg():
    out = lj_archiver._epub_safe_raster(RGB, "image/avif")
    assert out is not None
    data, mime, ext = out
    assert (mime, ext) == ("image/jpeg", "jpg")


def test_animated_avif_uses_the_first_frame():
    anim = (FIXTURES / "tiny_anim.avif").read_bytes()
    out = lj_archiver._epub_safe_raster(anim, "image/avif")
    assert out is not None
    from PIL import Image
    from io import BytesIO
    image = Image.open(BytesIO(out[0]))
    assert image.n_frames == 1
    assert image.getpixel((0, 0))[:3] == (255, 0, 0)


def test_bmp_becomes_png_losslessly():
    out = lj_archiver._epub_safe_raster(BMP, "image/bmp")
    assert out is not None
    assert out[1:] == ("image/png", "png")


def test_decode_failure_returns_none():
    assert lj_archiver._epub_safe_raster(
        b"\x00\x00\x00\x18ftypavifgarbage", "image/avif") is None


def test_pixel_cap_is_checked_before_load(monkeypatch):
    monkeypatch.setattr(lj_archiver, "MAX_EPUB_IMAGE_PIXELS", 0)
    assert lj_archiver._epub_safe_raster(RGBA, "image/avif") is None
```

- [ ] **Step 2: Implement `_epub_safe_raster`**

Add `import io` back (the pypdf plan removed it) and `from PIL import
Image` at the top level. Then:

- `Image.open(io.BytesIO(data))`, `im.seek(0)`;
- check `im.width * im.height > MAX_EPUB_IMAGE_PIXELS` before `load()`;
- `im.load()`, catch `UnidentifiedImageError`, `DecompressionBombError`,
  `OSError`, `ValueError` -> `None`;
- alpha if `"A" in im.getbands()` or (`im.mode == "P"` and
  `"transparency" in im.info`) or `im.mode in ("RGBA", "LA")`;
- alpha -> `im.convert("RGBA").save(buf, "PNG", optimize=True)`;
- no alpha -> `im.convert("RGB").save(buf, "JPEG", quality=85,
  optimize=True)`;
- BMP always goes through the PNG branch, regardless of alpha;
- return `(bytes, "image/png"|"image/jpeg", "png"|"jpg")`.

No `save_all` and no `append_images`: only the first frame is written.

- [ ] **Step 3: Integrate member remapping**

- Add `"avif"` to `_EPUB_IMAGE_MEMBER_EXTS` (the raw row must validate;
  the final book will not contain it).
- In the R14-7 `_epub_book_image_member` helper, for `image/avif` and
  `image/bmp` call `_epub_safe_raster`; on `None` return `None` (the
  caller marks the image unavailable). The member is
  `images/<sha>.<ext>`, never the original AVIF/BMP name.
- In `_epub_resource_catalog`, use the helper for image rows before
  populating `url_members`/`member_paths` so CSS rewriting points at the
  converted member.
- In the post-image loop, use the helper for every downloaded image; set
  `available_by_stem[stem] = Path(member).name` and add the converted
  bytes as the `EpubImage` content. If `None`, increment `unavailable`,
  append the source URL to `failed_refs`, and let the placeholder path
  handle the chapter.
- Keep `added_images`/`added_resources` keyed by the converted member to
  retain dedup.
- The final ZIP must contain no `.avif` or `.bmp` member for a converted
  image; assert this in the build tests.

- [ ] **Step 4: Add build-level tests**

```python
def test_post_avif_is_converted_and_raw_file_kept(tmp_path):
    import hashlib, zipfile, lj_archiver
    from test_review26_review_regressions import _img, _seed
    url = "https://alice.livejournal.com/img/a.avif"
    pid = _seed(tmp_path, [_img(1, url=url, data=RGBA)], [],
                html=f'<p><img src="{url}"></p>')
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    sha = hashlib.sha256(RGBA).hexdigest()
    raw = tmp_path / "epub/2024/epub-data/images" / f"{sha}.avif"
    assert raw.read_bytes() == RGBA
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        chapter = zf.read(f"EPUB/{pid}.xhtml").decode()
        opf = zf.read("EPUB/content.opf").decode()
    assert f"EPUB/images/{sha}.png" in names
    assert f"EPUB/images/{sha}.avif" not in names
    assert f'src="images/{sha}.png"' in chapter
    assert 'media-type="image/png"' in opf
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_css_only_bmp_is_converted_to_png(tmp_path):
    import hashlib, zipfile, lj_archiver
    from test_review26_review_regressions import _res, _seed

    css_url = "https://alice.livejournal.com/css/main.css"
    bmp_url = "https://alice.livejournal.com/img/bg.bmp"
    css = b".bg{background:url(" + bmp_url.encode() + b")}"
    pid = _seed(
        tmp_path, [],
        [_res(1, css, "stylesheet", css_url),
         _res(2, BMP, "image", bmp_url)],
        html=f'<div style="background:url({bmp_url})">x</div>')
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    sha = hashlib.sha256(BMP).hexdigest()
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        css_members = b"\n".join(
            zf.read(name) for name in names if name.endswith(".css"))
        opf = zf.read("EPUB/content.opf").decode()
    assert f"EPUB/images/{sha}.png" in names
    assert f"EPUB/images/{sha}.bmp" not in names
    assert f"../images/{sha}.png".encode() in css_members
    assert 'media-type="image/png"' in opf
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]
```

Update
`tests/test_review26_review_regressions.py` BMP tests: replace the
signature-only `BMP = b"BM" + ...` fixture with the real
`tests/fixtures/tiny_24bit.bmp` bytes, and assert an accepted BMP now
becomes `images/<sha>.png` with `media-type="image/png"`; the raw
`.bmp` remains in `epub-data/images/`.

- [ ] **Step 5: Run conversion and packaging tests**

```bash
venv/bin/python -m pytest -q tests/test_review14_avif_bmp.py \
  tests/test_review14_svg.py tests/test_review26_review_regressions.py \
  tests/test_review12_epub_resource_packaging.py \
  tests/test_review12_epub_resource_final_validation.py
```

Expected: alpha/no-alpha/animated/BMP/decode/cap cases pass; EPUB has only
PNG/JPEG; raw files unchanged; validator passes.

- [ ] **Step 6: Commit**

```bash
git add lj_archiver.py tests/test_review14_avif_bmp.py \
  tests/test_review26_review_regressions.py
git commit -m "feat: convert AVIF and BMP to EPUB-safe images (#R14-8)"
```

## Task 3: Docs, feature check and final verification

**Files:**
- Modify: `README.md:377`; `README.ru.md:378`; `CHANGELOG.md`
  `[Unreleased]`
- Test: optional `PIL.features.check("avif")` assertion/skip

**Interfaces:**
- Consumes: Tasks 1-2.
- Produces: documented limits, original-vs-EPUB behaviour, and a platform
  residual.

- [ ] **Step 1: Add the feature check**

In `tests/test_review14_avif_bmp.py`:

```python
import pytest
from PIL import features


@pytest.mark.skipif(
    not features.check("avif"),
    reason="Pillow wheel has no AVIF codec on this platform")
def test_pillow_has_avif_in_this_environment():
    assert features.check("avif")
```

Add a decode test using the committed fixtures; if the codec is absent,
the conversion tests skip with that reason while the signature/validation
tests still run. Production conversion failure is handled fail-closed.

- [ ] **Step 2: Update docs**

- README/README.ru: remove "SVG/AVIF unsupported"; document AVIF
  recognition, original storage for MD, EPUB conversion (alpha PNG, else
  JPEG; BMP PNG), first frame only, 40 MP cap, Pillow requirement, and
  the EPUB 3.3/3.4 nuance.
- CHANGELOG: add the AVIF/BMP change and the mandatory Pillow dependency
  with 3.9 lock markers.

- [ ] **Step 3: Full verification**

```bash
venv/bin/python -m pytest -q
venv/bin/python -m pyflakes lj_archiver.py
venv/bin/python -m py_compile lj_archiver.py
```

Expected: all pass; pyflakes/compile clean; the only skips are the
documented platform-feature and no-browser cases.

- [ ] **Step 4: Commit**

```bash
git add README.md README.ru.md CHANGELOG.md \
  tests/test_review14_avif_bmp.py
git commit -m "docs: document AVIF and EPUB-safe BMP conversion (#R14-8)"
```

## Acceptance and rollback

- AVIF is recognised by `ftyp` brand; `image/avif` agrees; raw bytes are
  stored for MD; EPUB contains only PNG/JPEG and passes the final
  validator. BMP is converted to PNG. Animated AVIF uses frame 0. Decode
  failure/pixel cap marks the EPUB image unavailable without crashing.
- No schema/layout change; raw files and existing archives are unchanged;
  old BMP books rebuild only when their generation moves. Rollback is a
  revert; AVIF/BMP raw files remain readable.
- Residual: Pillow wheels without AVIF (Windows ARM64/iOS) cannot convert
  AVIF; the EPUB image is unavailable. Real Chromium AVIF capture remains
  an optional browser smoke test, not a default-suite guarantee.

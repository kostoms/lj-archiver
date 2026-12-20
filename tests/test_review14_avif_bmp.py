"""Review14 #40: AVIF recognition and EPUB-safe AVIF/BMP conversion."""

import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from PIL import Image, features

import lj_archiver

FIXTURES = Path(__file__).parent / "fixtures"
RGBA = (FIXTURES / "tiny_rgba.avif").read_bytes()
RGB = (FIXTURES / "tiny_rgb.avif").read_bytes()
ANIM = (FIXTURES / "tiny_anim.avif").read_bytes()
BMP = (FIXTURES / "tiny_24bit.bmp").read_bytes()


def test_avif_signature_and_mime():
    assert lj_archiver._sniff_image_ext(RGBA) == ".avif"
    ok, mime, error = lj_archiver._validate_image_content(
        RGBA, "image/avif")
    assert (ok, mime, error) == (True, "image/avif", "")


def test_avif_declared_as_png_is_rejected():
    ok, _, _ = lj_archiver._validate_image_content(RGBA, "image/png")
    assert ok is False


def test_avis_brand_is_recognised():
    assert lj_archiver._sniff_image_ext(ANIM) == ".avif"


@pytest.mark.skipif(
    not features.check("avif"),
    reason="Pillow wheel has no AVIF codec on this platform")
def test_pillow_avif_feature_and_conversions():
    out = lj_archiver._epub_safe_raster(RGBA, "image/avif")
    assert out is not None
    data, mime, ext = out
    assert (mime, ext) == ("image/png", "png")
    image = Image.open(io.BytesIO(data))
    assert image.mode in ("RGBA", "LA")

    out = lj_archiver._epub_safe_raster(RGB, "image/avif")
    assert out is not None
    assert out[1:] == ("image/jpeg", "jpg")

    out = lj_archiver._epub_safe_raster(ANIM, "image/avif")
    assert out is not None
    image = Image.open(io.BytesIO(out[0]))
    assert getattr(image, "n_frames", 1) == 1
    red, green, blue = image.getpixel((0, 0))[:3]
    assert red > 240 and green < 40 and blue < 40


def test_bmp_becomes_png_losslessly():
    out = lj_archiver._epub_safe_raster(BMP, "image/bmp")
    assert out is not None
    data, mime, ext = out
    assert (mime, ext) == ("image/png", "png")
    image = Image.open(io.BytesIO(data))
    assert image.getpixel((0, 0))[:3] == (0, 255, 0)


def test_decode_failure_returns_none():
    assert lj_archiver._epub_safe_raster(
        b"\x00\x00\x00\x18ftypavifgarbage", "image/avif") is None
    assert lj_archiver._epub_safe_raster(b"BMnot-a-bitmap", "image/bmp") is None


def test_pixel_cap_is_checked_before_load(monkeypatch):
    monkeypatch.setattr(lj_archiver, "MAX_EPUB_IMAGE_PIXELS", 0)
    assert lj_archiver._epub_safe_raster(RGBA, "image/avif") is None
    assert lj_archiver._epub_safe_raster(BMP, "image/bmp") is None


@pytest.mark.skipif(
    not features.check("avif"),
    reason="Pillow wheel has no AVIF codec on this platform")
def test_post_avif_is_converted_and_raw_file_kept(tmp_path):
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


def test_conversion_failure_fails_closed_for_epub(tmp_path, monkeypatch):
    from test_review26_review_regressions import _res, _seed

    monkeypatch.setattr(
        lj_archiver, "_epub_safe_raster", lambda data, mime: None)
    bmp_url = "https://alice.livejournal.com/img/bg.bmp"
    css = b".bg{background:url(" + bmp_url.encode() + b")}"
    pid = _seed(
        tmp_path, [],
        [_res(1, css, "stylesheet",
              "https://alice.livejournal.com/css/main.css"),
         _res(2, BMP, "image", bmp_url)],
        html=f'<div style="background:url({bmp_url})">x</div>')
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    assert report["resources_unavailable"] >= 1
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        assert not any(n.endswith((".avif", ".bmp")) for n in names)
        chapter = "\n".join(zf.read(n).decode("utf-8", "ignore")
                            for n in names if n.endswith(".xhtml"))
        assert bmp_url not in chapter
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]


def test_post_avif_conversion_failure_uses_placeholder(tmp_path, monkeypatch):
    from test_review26_review_regressions import _img, _seed

    monkeypatch.setattr(
        lj_archiver, "_epub_safe_raster", lambda data, mime: None)
    url = "https://alice.livejournal.com/img/a.avif"
    pid = _seed(tmp_path, [_img(1, url=url, data=RGBA)], [],
                html=f'<p><img src="{url}"></p>')
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    assert report["images_unavailable"] >= 1
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        assert not any(n.endswith(".avif") for n in names)
        assert "EPUB/images/placeholder-missing.png" in names
        chapter = zf.read(f"EPUB/{pid}.xhtml").decode()
    assert "placeholder-missing.png" in chapter
    assert url not in chapter
    assert lj_archiver._validate_epub_book(report["path"], [pid])[0]

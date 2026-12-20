"""Independent-review regressions for the #26 CSS resource work.

These pin the findings of the read-only review of the uncommitted
#26 implementation:

- a CSS-only image whose bytes are also a post image must become one
  ZIP member and one OPF manifest item;
- an accepted BMP is declared as ``image/bmp`` (ebooklib cannot guess
  ``.bmp`` on its own);
- a downloaded post image's normalized ``source_url`` is part of the
  book-visible signature because it feeds CSS ``url()`` rewriting.
"""

import hashlib
import zipfile
from pathlib import Path

import lj_archiver

URL = "https://alice.livejournal.com/2024/01/01/1.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
IMG_URL = "https://alice.livejournal.com/img/bg.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"shared-review-fixture"
BMP = (Path(__file__).parent / "fixtures" / "tiny_24bit.bmp").read_bytes()


def _entry(html="<p>hi</p>"):
    return {"url": URL, "title": "First", "date": "2024-01-01 10:00",
            "html": html}


def _img(ordinal, url=IMG_URL, data=PNG):
    return {"ordinal": ordinal, "source_url": url,
            "local_name": "bg.png", "status": "downloaded", "data": data,
            "error": "", "attempts": 1}


def _res(ordinal, body, role, url):
    return {"ordinal": ordinal, "source_url": url, "final_url": url,
            "role": role, "status": "downloaded", "data": body,
            "error": "", "attempts": 0, "kind": None,
            "next_retry_at": None, "consumers": "epub"}


def _seed(tmp_path, images, resources, html="<p>hi</p>"):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        return store.upsert_post(_entry(html), images, resources)


def test_css_image_sharing_a_post_image_member_is_packaged_once(tmp_path):
    css = b".bg{background:url(https://alice.livejournal.com/img/bg.png)}"
    pid = _seed(
        tmp_path,
        [_img(1)],
        [_res(2, css, "stylesheet", CSS_URL),
         _res(3, PNG, "image", IMG_URL)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    sha = hashlib.sha256(PNG).hexdigest()
    member = f"EPUB/images/{sha}.png"
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        opf = zf.read("EPUB/content.opf").decode()
    assert names.count(member) == 1
    assert opf.count(f'href="images/{sha}.png"') == 1
    assert report["images_embedded"] == 1
    # The stylesheet and the CSS-only image resource are both
    # counted, while the image bytes contribute one member only.
    assert report["resources_embedded"] == 2
    assert lj_archiver._validate_epub_book(
        report["path"], [pid])[0]


def test_bmp_resource_image_is_converted_to_png_in_the_manifest(
        tmp_path):
    css = b".bg{background:url(https://alice.livejournal.com/img/bg.bmp)}"
    bmp_url = "https://alice.livejournal.com/img/bg.bmp"
    pid = _seed(tmp_path, [],
                [_res(1, css, "stylesheet", CSS_URL),
                 _res(2, BMP, "image", bmp_url)])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    sha = hashlib.sha256(BMP).hexdigest()
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        opf = zf.read("EPUB/content.opf").decode()
    assert f"EPUB/images/{sha}.png" in names
    assert f"EPUB/images/{sha}.bmp" not in names
    assert f'href="images/{sha}.png"' in opf
    assert 'media-type="image/png"' in opf
    raw = (tmp_path / "epub/2024/epub-data/images" / f"{sha}.bmp")
    assert raw.read_bytes() == BMP


def test_post_image_bmp_is_converted_to_png_in_the_manifest(tmp_path):
    bmp_url = "https://alice.livejournal.com/img/post.bmp"
    pid = _seed(tmp_path, [_img(1, url=bmp_url, data=BMP)], [])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report["error"]
    sha = hashlib.sha256(BMP).hexdigest()
    with zipfile.ZipFile(report["path"]) as zf:
        names = zf.namelist()
        opf = zf.read("EPUB/content.opf").decode()
    assert f"EPUB/images/{sha}.png" in names
    assert 'media-type="image/png"' in opf
    assert 'media-type="image/bmp"' not in opf


def test_downloaded_post_image_url_change_bumps_generation(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [_img(1)], [])
        gen = store.source_generation()
        store.upsert_post(
            _entry(), [_img(1, url="https://alice.livejournal.com/b.png")],
            [])
        assert store.source_generation() == gen + 1

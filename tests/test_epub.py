import hashlib
import re
import zipfile

import lj_archiver


def _zip_text(zf, suffix):
    names = [n for n in zf.namelist() if n.endswith(suffix)]
    assert names, f"no entry ending with {suffix!r} in {zf.namelist()}"
    return zf.read(names[0]).decode("utf-8")


def _opf_text(zf):
    return _zip_text(zf, ".opf")


def _img(ordinal, name, data, url="https://example.com/x.jpg"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": "downloaded", "data": data, "error": "",
            "attempts": 1}


def _seed(tmp_path, posts):
    """posts: list of (url, title, date, html, [image records])"""
    store = lj_archiver.YearEpubStore(tmp_path, 2020)
    ids = []
    for url, title, date, html, images in posts:
        ids.append(store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images))
    store.close()
    return ids


def test_year_book_escapes_title_ru_and_unique_images(tmp_path):
    sha1 = hashlib.sha256(b"IMG1").hexdigest()
    ids = _seed(tmp_path, [
        ("https://x/1.html", "<script>alert(1)</script>",
         "2020-01-01 10:00",
         '<p>hello <img src="./images/2020-01-01-1.jpg"></p>',
         [_img(1, "2020-01-01-1.jpg", b"IMG1")]),
        ("https://x/2.html", "Мой пост", "2020-01-02 10:00",
         "<p>текст</p>",
         [_img(1, "2020-01-01-1.jpg", b"IMG2",
               url="https://example.com/y.jpg")]),
    ])
    out = lj_archiver.epub_book_path(tmp_path, "someuser", 2020)
    report = lj_archiver.build_year_epub(tmp_path, "someuser", 2020, ids)
    assert report["status"] == "SUCCESS"
    assert report["chapters"] == 2
    assert report["path"] == out
    assert zipfile.is_zipfile(out)

    with zipfile.ZipFile(out) as zf:
        assert any(n.endswith(f"{ids[0]}.xhtml") for n in zf.namelist())
        chapter1 = _zip_text(zf, f"{ids[0]}.xhtml")
        assert "&lt;script&gt;" in chapter1
        assert "<script>alert" not in chapter1
        opf = _opf_text(zf)
        assert ">ru<" in opf
        image_hrefs = re.findall(r'href="(images/[^"]+)"', opf)
        assert len(image_hrefs) == 2
        assert len(set(image_hrefs)) == 2
        assert any(sha1 in h for h in image_hrefs)


def test_year_book_chapter_img_srcs_resolve_to_manifest(tmp_path):
    ids = _seed(tmp_path, [
        ("https://x/1.html", "Pics", "2020-01-01 10:00",
         '<p><img src="./images/2020-01-01-1.jpg"> '
         '<img src="./images/2020-01-01-2.jpg"></p>',
         [_img(1, "2020-01-01-1.jpg", b"IMG-A"),
          _img(2, "2020-01-01-2.jpg", b"IMG-B",
               url="https://example.com/b.jpg")]),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "someuser", 2020, ids)
    assert report["status"] == "SUCCESS"
    assert report["images_embedded"] == 2
    with zipfile.ZipFile(report["path"]) as zf:
        manifest_hrefs = set(re.findall(r'href="([^"]+)"', _opf_text(zf)))
        chapter = _zip_text(zf, f"{ids[0]}.xhtml")
        srcs = re.findall(r'src="([^"]+)"', chapter)
        assert srcs, "expected img srcs in chapter"
        for src in srcs:
            assert src in manifest_hrefs, (
                f"{src!r} not in manifest {manifest_hrefs}")


def test_year_book_english_only_language_en(tmp_path):
    ids = _seed(tmp_path, [
        ("https://x/1.html", "Hello world", "2020-01-01 10:00",
         "<p>hello</p>", []),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "someuser", 2020, ids)
    assert report["status"] == "SUCCESS"
    with zipfile.ZipFile(report["path"]) as zf:
        assert ">en<" in _opf_text(zf)

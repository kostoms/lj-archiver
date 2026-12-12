import base64
import re
import zipfile

from lj_archiver import create_epub


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _zip_text(zf: zipfile.ZipFile, suffix: str) -> str:
    names = [n for n in zf.namelist() if n.endswith(suffix)]
    assert names, f"no entry ending with {suffix!r} in {zf.namelist()}"
    return zf.read(names[0]).decode("utf-8")


def _opf_text(zf: zipfile.ZipFile) -> str:
    names = [n for n in zf.namelist() if n.endswith(".opf")]
    assert names, f"no .opf in {zf.namelist()}"
    return zf.read(names[0]).decode("utf-8")


POSTS = [
    dict(
        title="<script>alert(1)</script>",
        date="2020-01-01",
        html="<p>hello</p>",
        images=[("2020-01-01-1.jpg", _b64(b"IMG1"))],
    ),
    dict(
        title="Мой пост",
        date="2020-01-02",
        html="<p>текст</p>",
        images=[("2020-01-01-1.jpg", _b64(b"IMG2"))],
    ),
]


def test_epub_escapes_title_and_detects_ru_and_unique_images(tmp_path):
    out = tmp_path / "book.epub"
    assert create_epub(POSTS, "someuser", out) is True
    assert zipfile.is_zipfile(out)

    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert any(n.endswith(".opf") for n in names)
        assert any(n.endswith("post_0000.xhtml") for n in names)
        assert any(n.endswith("post_0001.xhtml") for n in names)

        chapter1 = _zip_text(zf, "post_0000.xhtml")
        assert "&lt;script&gt;" in chapter1
        assert "<script>alert" not in chapter1

        opf = _opf_text(zf)
        assert ">ru<" in opf

        image_hrefs = re.findall(r'href="(images/[^"]+)"', opf)
        assert len(image_hrefs) == 2
        assert len(set(image_hrefs)) == 2


def test_epub_chapter_img_srcs_resolve_to_manifest(tmp_path):
    posts = [
        dict(
            title="Pics",
            date="2020-01-01",
            html='<p><img src="./images/a.jpg"> <img src=\'images/b.jpg\'></p>',
            images=[("a.jpg", _b64(b"IMG-A")), ("b.jpg", _b64(b"IMG-B"))],
        )
    ]
    out = tmp_path / "book_imgs.epub"
    assert create_epub(posts, "someuser", out) is True
    with zipfile.ZipFile(out) as zf:
        opf = _opf_text(zf)
        manifest_hrefs = set(re.findall(r'href="([^"]+)"', opf))
        chapter = _zip_text(zf, "post_0000.xhtml")
        srcs = re.findall(r'src="([^"]+)"', chapter)
        assert srcs, "expected img srcs in chapter"
        for src in srcs:
            assert src in manifest_hrefs, f"{src!r} not in manifest {manifest_hrefs}"


def test_epub_english_only_language_en(tmp_path):
    posts = [
        dict(
            title="Hello world",
            date="2020-01-01",
            html="<p>hello</p>",
            images=[("2020-01-01-1.jpg", _b64(b"IMG1"))],
        )
    ]
    out = tmp_path / "book_en.epub"
    assert create_epub(posts, "someuser", out) is True
    assert zipfile.is_zipfile(out)

    with zipfile.ZipFile(out) as zf:
        opf = _opf_text(zf)
        assert ">en<" in opf

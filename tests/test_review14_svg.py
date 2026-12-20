"""Review14 #39: SVG image support with strict EPUB sanitization."""

import hashlib
import zipfile

import pytest

import lj_archiver

SAFE = (b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8">'
        b'<rect width="8" height="8" fill="red"/></svg>')
HTML = b"<html><body>error</body></html>"
ATTACK = (b'<svg xmlns="http://www.w3.org/2000/svg">'
          b'<script>alert(1)</script><rect width="8" height="8"/></svg>')
URL = "https://alice.livejournal.com/2024/01/01/1.html"
CSS_URL = "https://alice.livejournal.com/css/main.css"
SVG_URL = "https://alice.livejournal.com/img/a.svg"


def test_svg_is_recognised_by_its_namespace_root():
    ok, mime, error = lj_archiver._validate_image_content(
        SAFE, "image/svg+xml")
    assert (ok, mime, error) == (True, "image/svg+xml", "")


def test_html_is_not_an_svg():
    ok, mime, error = lj_archiver._validate_image_content(HTML, None)
    assert ok is False and mime is None


def test_svg_declared_as_html_is_rejected():
    ok, _, _ = lj_archiver._validate_image_content(SAFE, "text/html")
    assert ok is False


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


def test_benign_svg_with_xlink_use_and_raster_data_image():
    data = (b'<svg xmlns="http://www.w3.org/2000/svg" '
            b'xmlns:xlink="http://www.w3.org/1999/xlink">'
            b'<defs><g id="icon"><rect width="1" height="1"/></g></defs>'
            b'<use xlink:href="#icon"/>'
            b'<image href="data:image/png;base64,iVBORw0KGgo="/>'
            b'</svg>')
    out = lj_archiver.sanitize_svg_bytes(data)
    assert out is not None
    assert b"#icon" in out
    assert b"data:image/png;base64,iVBORw0KGgo=" in out


def test_svg_limits_reject_oversize_nodes_and_depth(monkeypatch):
    assert lj_archiver.sanitize_svg_bytes(
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'
        + b" " * (lj_archiver.MAX_SVG_BYTES + 1)) is None
    monkeypatch.setattr(lj_archiver, "MAX_SVG_NODES", 2)
    many = (b'<svg xmlns="http://www.w3.org/2000/svg">'
            + b"<rect/>" * 5 + b"</svg>")
    assert lj_archiver.sanitize_svg_bytes(many) is None
    monkeypatch.setattr(lj_archiver, "MAX_SVG_NODES", 20_000)
    monkeypatch.setattr(lj_archiver, "MAX_SVG_DEPTH", 2)
    deep = (b'<svg xmlns="http://www.w3.org/2000/svg">'
            b"<g><g><rect/></g></g></svg>")
    assert lj_archiver.sanitize_svg_bytes(deep) is None


def test_post_svg_is_sanitized_in_the_epub_but_raw_file_is_untouched(
        tmp_path):
    from test_review26_review_regressions import _img, _seed

    pid = _seed(
        tmp_path, [_img(1, url=SVG_URL, data=ATTACK)], [],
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
    from test_review26_review_regressions import _res, _seed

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

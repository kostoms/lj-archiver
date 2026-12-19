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
    (OPF.replace('media-type="image/png"', ""), "media-type"),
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

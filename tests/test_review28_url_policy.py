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

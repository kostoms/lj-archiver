"""Second-review regression specs for issue #27 CSS handling.

Every case is a literal string or a tiny in-memory EPUB ZIP.  The suite
is offline and never reads ``archive*/`` or ``.env``.
"""

import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

import lj_archiver


def _tiny_book(path, body_xhtml, extra_members=()):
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
        zf.writestr(
            "EPUB/nav.xhtml",
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"/>')
        for name, data in extra_members:
            zf.writestr(name, data)
        zf.writestr("EPUB/chap.xhtml", body_xhtml)


@pytest.mark.parametrize("broken", [
    ".b{width:calc(1}",
    ".b{color:var(--x}",
    ".b{width:1[}",
])
def test_malformed_salvage_keeps_safe_prefix_and_rejects_tail(broken):
    css = ".a{color:red} " + broken
    out = lj_archiver._safe_epub_css(css)
    assert "color:red" in out and ".a" in out and ".b" not in out
    assert "var(--x" not in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None

    alone = lj_archiver._safe_epub_css(broken)
    assert alone.strip() == ""
    assert lj_archiver._safe_epub_css(alone) == alone
    assert lj_archiver._epub_css_reference_problem("x.css", alone) is None


_LARGE_MALFORMED_SCRIPT = """
import json
import time
import lj_archiver
css = ".x{" + "color:red;" * 15000 + "color:var(--x}"
started = time.monotonic()
out = lj_archiver._safe_epub_css(css)
elapsed = time.monotonic() - started
again = lj_archiver._safe_epub_css(out)
print(json.dumps({
    "elapsed": elapsed,
    "empty": not out.strip(),
    "color_red": "color:red" in out,
    "bad_var": "var(--x" in out,
    "idempotent": out == again,
    "problem": lj_archiver._epub_css_reference_problem("x.css", out),
}))
"""


def test_large_malformed_input_salvages_quickly_and_is_idempotent():
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _LARGE_MALFORMED_SCRIPT],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, timeout=8.0)
    except subprocess.TimeoutExpired:
        pytest.fail("large malformed CSS sanitizer exceeded 8s")
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["elapsed"] < 5.0
    assert result["empty"] is False
    assert result["color_red"] is True
    assert result["bad_var"] is False
    assert result["idempotent"] is True
    assert result["problem"] is None


def test_var_checks_are_linear_for_nested_fallbacks():
    count = 6000
    css = (".a{color:" + "var(--x," * count + "red"
           + ")" * count + "}")
    started = time.monotonic()
    finding = lj_archiver._css_policy_problem(css)
    elapsed = time.monotonic() - started
    assert finding is None
    assert elapsed < 4.0

    duplicate = (
        ".a{color:var(--x); background:var(--x); "
        "border-color:var(--x, red)}")
    assert lj_archiver._css_policy_problem(duplicate) is None
    assert lj_archiver._safe_epub_css(duplicate) == duplicate
    assert lj_archiver._epub_css_declaration_is_safe(
        "color:var(--x); background:var(--x)") is True


def test_declarations_only_style_attribute_rejects_unbalanced_values():
    problem = lj_archiver._epub_css_reference_problem(
        "x", "color:red; background:rgb(1", None, None,
        "style attribute")
    assert problem is not None and "style attribute" in problem
    assert lj_archiver._epub_css_declaration_is_safe(
        "color:red; width:1[2") is False
    assert lj_archiver._epub_sanitize_style_attribute(
        "color:red; background:rgb(1") == "color:red"

    safe = "color:red; margin:0"
    assert lj_archiver._epub_css_declaration_is_safe(safe) is True
    assert lj_archiver._epub_css_reference_problem(
        "x", safe, None, None, "style attribute") is None
    assert lj_archiver._epub_sanitize_style_attribute(safe) == safe


def test_cdata_is_unwrapped_only_in_style_context():
    wrapped = "\n<![CDATA[ .a{color:red} ]]>\n"
    out = lj_archiver._safe_epub_css(wrapped)
    assert out == ""
    assert "color:red" not in out
    assert lj_archiver._safe_epub_css(out) == out
    problem = lj_archiver._epub_css_reference_problem("x.css", wrapped)
    assert problem is not None and "unsafe css construct" in problem
    assert lj_archiver._epub_css_reference_problem(
        "EPUB/styles/a.css", wrapped, {"EPUB/styles/a.css"},
        "EPUB/styles/a.css") is not None

    role = lj_archiver._RESOURCE_ROLE_STYLESHEET
    for leading in ("", " ", "\n"):
        data = (leading + "<![CDATA[ .a{color:red} ]]>").encode()
        ok, mime, error = lj_archiver._validate_resource_content(data, role)
        assert ok is False
        assert mime is None
        assert error
    ok, mime, error = lj_archiver._validate_resource_content(
        b".a{color:red}", role)
    assert ok is True and mime == "text/css" and error == ""

    members = {"EPUB/chap.xhtml"}
    assert lj_archiver._epub_css_reference_problem(
        "chap.xhtml", wrapped, members, "EPUB/chap.xhtml",
        "<style>") is None
    unsafe = (
        "<![CDATA[ .a{background:url("
        "https://evil.example/x.png)} ]]>")
    assert lj_archiver._epub_css_reference_problem(
        "chap.xhtml", unsafe, members, "EPUB/chap.xhtml",
        "<style>") is not None
    style_css = lj_archiver._epub_style_css_text(
        "<style>" + wrapped + "</style>")
    assert "color:red" in style_css and "<![CDATA[" not in style_css
    unsafe_css = lj_archiver._epub_style_css_text(
        "<style>" + unsafe + "</style>")
    assert "evil.example" not in unsafe_css and "url(" not in unsafe_css


def test_crafted_member_names_do_not_allow_nested_unquoted_urls(tmp_path):
    base = "EPUB/styles/a.css"
    members = {
        base, "EPUB/images/x.png", "EPUB/styles/var(--x)",
        "EPUB/styles/expression(alert(1))",
    }
    crafted = (
        ("var(--x)", "EPUB/styles/var(--x)"),
        ("expression(alert(1))", "EPUB/styles/expression(alert(1))"),
    )
    for value, member in crafted:
        css = f".a{{background:url({value})}}"
        assert lj_archiver._css_policy_problem(
            css, member_paths=members, source_member=base,
            allow_local_members=True) is not None
        problem = lj_archiver._epub_css_reference_problem(
            base, css, members, base)
        assert problem is not None
        out = lj_archiver._safe_epub_css(css)
        assert out.strip() == ""
        assert lj_archiver._safe_epub_css(out) == out
        assert lj_archiver._epub_css_reference_problem(
            base, out, members, base) is None

        book = tmp_path / (member.rsplit("/", 1)[-1] + ".epub")
        _tiny_book(
            book, "<html><body><p>ok</p></body></html>",
            (("EPUB/styles/a.css", css), (member, b"x")))
        ok, reason = lj_archiver._validate_epub_book(book)
        assert not ok
        assert "css" in reason.lower()

    for css in (
        '.a{background:url("../images/x.png")}',
        ".a{background:url(../images/x.png)}",
    ):
        assert lj_archiver._css_policy_problem(
            css, member_paths=members, source_member=base,
            allow_local_members=True) is None
        assert lj_archiver._epub_css_reference_problem(
            base, css, members, base) is None

    javascript = (
        ".a{background:url(javascript:alert(1))} .e{color:blue}")
    out = lj_archiver._safe_epub_css(javascript)
    assert "color:blue" in out and ".e" in out
    assert "javascript" not in out and "url(" not in out
    assert lj_archiver._safe_epub_css(out) == out


@pytest.mark.parametrize("bad_var", [
    "var(--x y)",
    "var(--x,,)",
])
def test_malformed_var_grammar_is_rejected_and_safe_sibling_survives(bad_var):
    css = f".a{{color:{bad_var}; margin:0}}"
    finding = lj_archiver._css_policy_problem(css)
    assert finding is not None and finding.code == "var-smuggle"
    out = lj_archiver._safe_epub_css(css)
    assert "var(" not in out and "margin:0" in out
    assert lj_archiver._safe_epub_css(out) == out
    assert lj_archiver._epub_css_reference_problem("x.css", out) is None
    assert lj_archiver._epub_css_declaration_is_safe(
        f"color:{bad_var}; margin:0") is False


def test_valid_var_fallback_and_custom_property_grammar():
    css = ".a{color:var(--x, red, blue); margin:0}"
    assert lj_archiver._css_policy_problem(css) is None
    assert lj_archiver._safe_epub_css(css) == css
    assert lj_archiver._epub_css_declaration_is_safe(
        "color:var(--x, red, blue)") is True

    safe_custom = ".a{--x:red; color:blue}"
    assert lj_archiver._css_policy_problem(safe_custom) is None
    assert lj_archiver._safe_epub_css(safe_custom) == safe_custom
    assert lj_archiver._epub_css_declaration_is_safe("--x:red") is True

    bad_custom = ".a{--:red; color:blue}"
    assert lj_archiver._css_policy_problem(bad_custom) is not None
    out = lj_archiver._safe_epub_css(bad_custom)
    assert "--:red" not in out
    assert lj_archiver._epub_css_declaration_is_safe("--:red") is False
    assert "--:" not in lj_archiver._epub_sanitize_style_attribute(
        "--: red; color: blue")


_FINDINGS_SCRIPT = """
import json
import lj_archiver
css = '@import "https://a.example/a.css" url(https://b.example/b.css);'
findings = lj_archiver._css_policy_analyze(css).findings
print(json.dumps([[finding.code, finding.detail, finding.value, finding.ref_class] for finding in findings]))
"""


def _findings_for_hash_seed(seed):
    env = os.environ.copy()
    env["PYTHONHASHSEED"] = seed
    completed = subprocess.run(
        [sys.executable, "-c", _FINDINGS_SCRIPT],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env, capture_output=True, text=True, timeout=30.0)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_tied_findings_order_is_deterministic_across_hash_seeds():
    runs = [_findings_for_hash_seed(seed) for seed in ("0", "2", "5")]
    assert runs[0] == runs[1] == runs[2]
    findings = runs[0]
    assert [finding[0] for finding in findings] == [
        "forbidden-import", "forbidden-import"]
    assert {finding[2] for finding in findings} == {
        "https://a.example/a.css", "https://b.example/b.css"}
    assert len({(finding[1], finding[3]) for finding in findings}) == 1

"""Real-pypdf integration for validate_pdf_bytes (review12 §5).

The default offline suite is deterministic with or without the optional
pypdf deep-parse dependency: ``tests/conftest.py``'s autouse
``pypdf_hidden`` fixture hides the module (``sys.modules["pypdf"]`` is
``None``) and the deep-parse paths are exercised with a controlled fake
(``tests/test_review11_pdf_validation.py``). This module is the
deliberate exception: it runs the production code against the real parser
and only in an environment where that parser is installed
(``requirements-test-pdf.txt``, a separate optional environment).

Skipping is explicit and never silent. ``_real_pypdf_available()`` looks
for a real pypdf distribution on the interpreter's path *independently*
of the conftest placeholder, so an intentionally installed optional
environment is never mistaken for an absent one: when the import could
succeed, every test here runs instead of skipping (see
``test_opt_in_environment_is_not_skipped_silently``). Without that
environment each test is skipped with a reason naming the dependency.
"""

import importlib
import importlib.util
import io
import re
import sys
from pathlib import Path

import pytest

import lj_archiver

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
# tests/fixtures/minimal_one_page.pdf: a genuine PDF 1.4 document (585
# bytes) with catalog, page tree, one 200x200 page, a content stream and
# a Helvetica font object, plus a correct xref table and trailer. Real
# pypdf reads it as exactly one page.
ONE_PAGE_PDF = FIXTURE_DIR / "minimal_one_page.pdf"

# Looks like a PDF to the superficial structural checks (header,
# /Type /Page marker, trailing %%EOF) but has no object, xref or trailer.
MALFORMED_PDF = b"%PDF-1.4\nnot a pdf\n<</Type /Page>>\n%%EOF"

_SKIP_REASON = (
    "real-pypdf integration environment is not installed "
    "(install requirements-test-pdf.txt into a separate optional "
    "environment and run pytest with that interpreter); the default "
    "suite hides pypdf and uses tests/test_review11_pdf_validation.py")

_NOT_INSTALLED = object()


def _real_pypdf_available() -> bool:
    """True when a real pypdf distribution is importable here.

    Deliberately independent of the conftest placeholder: a hidden
    ``sys.modules["pypdf"]`` entry must not be reported as an absent
    install, and a real install must not be reported as absent either.
    """
    placeholder = sys.modules.pop("pypdf", _NOT_INSTALLED)
    try:
        spec = importlib.util.find_spec("pypdf")
    finally:
        if placeholder is not _NOT_INSTALLED:
            sys.modules["pypdf"] = placeholder
    return spec is not None


pytestmark = pytest.mark.skipif(
    not _real_pypdf_available(), reason=_SKIP_REASON)


@pytest.fixture
def real_pypdf():
    """Un-hide the real pypdf module for one test, then restore it.

    The autouse ``pypdf_hidden`` placeholder is put back on teardown, so
    running this file never leaks the real module into the rest of the
    suite (see the last test in this module).
    """
    placeholder = sys.modules.pop("pypdf", _NOT_INSTALLED)
    try:
        module = importlib.import_module("pypdf")
        # pypdf's exception classes live in the pypdf.errors submodule
        # (not re-exported at package level). Bind it explicitly: a
        # cached submodule is not re-bound to a freshly imported package
        # module, which would hide it from the second test onwards.
        module.errors = importlib.import_module("pypdf.errors")
    except ImportError as exc:
        # find_spec() found the distribution but the import failed: that
        # is a broken optional environment and must fail loudly, not
        # turn into a skip (hence pytest.fail, not pytest.skip).
        if placeholder is not _NOT_INSTALLED:
            sys.modules["pypdf"] = placeholder
        pytest.fail(f"pypdf is installed but not importable: {exc}")
    sys.modules["pypdf"] = module
    try:
        yield module
    finally:
        if placeholder is _NOT_INSTALLED:
            sys.modules.pop("pypdf", None)
        else:
            sys.modules["pypdf"] = placeholder


def _fixture_bytes() -> bytes:
    """Re-read the real one-page fixture from disk."""
    return ONE_PAGE_PDF.read_bytes()


def _truncated_fixture() -> bytes:
    """The real fixture cut at its xref table, with a fake %%EOF.

    Header and page object survive, the xref table and trailer do not,
    so the superficial structural checks still pass.
    """
    data = _fixture_bytes()
    return data[: data.index(b"xref\n")] + b"%%EOF"


def _pdf_with_objects(objects) -> bytes:
    """Serialize objects 1..n with a correct xref table and trailer."""
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode()
        out += body + b"\nendobj\n"
    xref_offset = len(out)
    out += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n"
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += ("%010d 00000 n \n" % offset).encode()
    out += b"trailer\n<< /Size " + str(len(objects) + 1).encode()
    out += b" /Root 1 0 R >>\nstartxref\n"
    out += str(xref_offset).encode() + b"\n%%EOF\n"
    return bytes(out)


def _zero_page_pdf() -> bytes:
    """A genuine PDF that contains no page at all.

    Its page tree declares ``/Count 0`` and no ``/Kids``, while an
    orphan ``/Type /Page`` object keeps the superficial structural checks
    satisfied, so only the real parser can see there is no page.
    """
    return _pdf_with_objects([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [] /Count 0 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [ 0 0 200 200 ] >>",
    ])


def _real_pages(module, data: bytes):
    """Real parser verdict: page count, or 0 when it refuses the bytes."""
    try:
        return len(module.PdfReader(io.BytesIO(data), strict=False).pages)
    except Exception:
        return 0


def test_real_one_page_fixture_is_accepted(real_pypdf):
    data = _fixture_bytes()
    assert _real_pages(real_pypdf, data) == 1
    assert lj_archiver.validate_pdf_bytes(data) is True


def test_malformed_but_structurally_valid_is_rejected(real_pypdf):
    # The bytes pass every superficial structural check (below), yet the
    # real parser has no page for them, so validation must fail closed.
    data = MALFORMED_PDF
    assert data.startswith(b"%PDF-")
    assert b"%%EOF" in data[-1024:]
    assert re.search(rb"/Type\s*/Page[^s]", data)
    assert _real_pages(real_pypdf, data) == 0
    assert lj_archiver.validate_pdf_bytes(data) is False


def test_real_zero_page_pdf_is_rejected(real_pypdf):
    data = _zero_page_pdf()
    assert _real_pages(real_pypdf, data) == 0
    assert lj_archiver.validate_pdf_bytes(data) is False


def test_real_parser_exception_is_reported_as_invalid(real_pypdf):
    # A truncated real document makes the real parser raise; the
    # production deep-parse path must turn that into False.
    data = _truncated_fixture()
    with pytest.raises(real_pypdf.errors.PdfReadError):
        real_pypdf.PdfReader(io.BytesIO(data), strict=False)
    assert lj_archiver.validate_pdf_bytes(data) is False


def test_opt_in_environment_is_not_skipped_silently(real_pypdf):
    # A successful pypdf import here means this module ran instead of
    # skipping: an intentionally installed optional environment can
    # never be reported as "pypdf absent".
    assert real_pypdf.PdfReader is not None
    assert lj_archiver.validate_pdf_bytes(_fixture_bytes()) is True


def test_pypdf_placeholder_is_restored_after_real_run():
    # This test does not un-hide pypdf, so it must still see the
    # conftest placeholder: the real run above leaked nothing into the
    # default suite, and production behavior for the remaining tests is
    # unchanged (structural checks only).
    with pytest.raises(ImportError):
        importlib.import_module("pypdf")  # placeholder: None in sys.modules
    assert lj_archiver.validate_pdf_bytes(_fixture_bytes()) is True
    assert lj_archiver.validate_pdf_bytes(b"junk") is False
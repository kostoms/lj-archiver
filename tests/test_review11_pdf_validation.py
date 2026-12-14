"""Deterministic PDF validation tests with optional pypdf (review11 §7).

The conftest ``pypdf_hidden`` fixture hides the optional pypdf deep-parse
path by default, so a machine with pypdf installed gets the same
structural-only results as one without it. Deep-parse behaviour is
exercised explicitly with a controlled fake pypdf module rather than
depending on the optional dependency.
"""

import sys
import types

import pytest

import lj_archiver


VALID_PDF = b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
VALID_PAGES_PDF = b"%PDF-1.4\n<</Type /Pages /Count 3>>\n%%EOF"
NO_EOF_PDF = b"%PDF-1.4\n<</Type /Page>>"
NO_PAGES_PDF = b"%PDF-1.4\nno pages here\n%%EOF"
ZERO_PAGES_PDF = b"%PDF-1.4\n<</Type /Pages /Count 0>>\n%%EOF"


@pytest.mark.parametrize("data,expected", [
    (VALID_PDF, True),
    (VALID_PAGES_PDF, True),
    (NO_EOF_PDF, False),           # no %%EOF near the end
    (NO_PAGES_PDF, False),         # no page / count
    (ZERO_PAGES_PDF, False),       # count 0
    (b"junk", False),
    (b"", False),
])
def test_structural_validation_without_pypdf(data, expected):
    assert lj_archiver.validate_pdf_bytes(data) is expected


def test_structural_invalid_never_reaches_pypdf(monkeypatch):
    # Even with a fake pypdf that would accept anything, structural
    # checks still reject the bytes (production behavior unchanged).
    _install_fake_pypdf(monkeypatch, "one")
    assert lj_archiver.validate_pdf_bytes(b"junk") is False


def test_deep_parse_valid_pdf_passes(monkeypatch):
    _install_fake_pypdf(monkeypatch, "one")
    assert lj_archiver.validate_pdf_bytes(VALID_PDF) is True


def test_deep_parse_zero_pages_fails(monkeypatch):
    _install_fake_pypdf(monkeypatch, "zero")
    assert lj_archiver.validate_pdf_bytes(VALID_PDF) is False


def test_deep_parse_constructor_exception_fails(monkeypatch):
    _install_fake_pypdf(monkeypatch, "raise")
    assert lj_archiver.validate_pdf_bytes(VALID_PDF) is False


def test_deep_parse_page_access_exception_fails(monkeypatch):
    _install_fake_pypdf(monkeypatch, "len-raises")
    assert lj_archiver.validate_pdf_bytes(VALID_PAGES_PDF) is False


def _install_fake_pypdf(monkeypatch, mode):
    """Install a controlled fake pypdf: mode one/zero/raise/len-raises."""

    class PdfReader:
        def __init__(self, stream, strict=False):
            if mode == "raise":
                raise ValueError("pypdf parse failed")
            if mode == "zero":
                self.pages = []
            elif mode == "len-raises":

                class _Pages:
                    def __len__(self):
                        raise RuntimeError("page count failed")

                self.pages = _Pages()
            else:
                self.pages = [object()]

    module = types.ModuleType("pypdf")
    module.PdfReader = PdfReader
    monkeypatch.setitem(sys.modules, "pypdf", module)
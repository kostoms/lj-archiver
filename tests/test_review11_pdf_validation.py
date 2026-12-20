"""Deterministic, dependency-free structural PDF validation (review11 §7)."""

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
    (NO_EOF_PDF, False),
    (NO_PAGES_PDF, False),
    (ZERO_PAGES_PDF, False),
    (b"junk", False),
    (b"", False),
])
def test_structural_validation(data, expected):
    assert lj_archiver.validate_pdf_bytes(data) is expected


def test_object_stream_evidence_is_accepted():
    data = (b"%PDF-1.5\n"
            b"1 0 obj <</Type /XRef /Length 0>>stream\n\nendstream\n"
            b"2 0 obj <</Type /ObjStm>>stream\n\nendstream\n"
            b"startxref\n0\n%%EOF")
    assert lj_archiver.validate_pdf_bytes(data) is True

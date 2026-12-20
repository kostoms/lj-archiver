"""Review14 #33: dependency-free PDF validation.

The committed object-stream fixture is a real one-page PDF 1.5 whose
page dictionary lives in a Flate-compressed object stream, so structural
validation must accept it without any optional Python parser.
"""

from pathlib import Path

import lj_archiver

FIXTURES = Path(__file__).parent / "fixtures"
OBJECT_STREAM = (
    FIXTURES / "object_stream_one_page.pdf").read_bytes()


def test_object_stream_pdf_is_accepted_but_has_no_visible_page():
    assert b"/ObjStm" in OBJECT_STREAM
    assert b"/XRef" in OBJECT_STREAM
    assert b"/Type /Page" not in OBJECT_STREAM
    assert b"/Count" not in OBJECT_STREAM
    assert lj_archiver.validate_pdf_bytes(OBJECT_STREAM) is True


def test_minimal_fixture_is_still_accepted():
    data = (FIXTURES / "minimal_one_page.pdf").read_bytes()
    assert lj_archiver.validate_pdf_bytes(data) is True


def test_eof_must_be_near_the_end():
    assert lj_archiver.validate_pdf_bytes(
        OBJECT_STREAM + b"x" * 5000) is False


def test_page_count_zero_without_object_streams_is_rejected():
    assert lj_archiver.validate_pdf_bytes(
        b"%PDF-1.4\n<</Type /Pages /Count 0>>\n%%EOF") is False


def test_no_pages_without_object_streams_is_rejected():
    assert lj_archiver.validate_pdf_bytes(
        b"%PDF-1.4\nno pages here\n%%EOF") is False


def test_header_and_eof_are_required():
    assert lj_archiver.validate_pdf_bytes(b"") is False
    assert lj_archiver.validate_pdf_bytes(b"junk") is False
    assert lj_archiver.validate_pdf_bytes(b"%PDF-1.4\nno eof") is False


def test_external_check_disabled_does_not_run_subprocess(
        tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "none")
    calls = []
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        lambda *args, **kwargs: calls.append(args))
    assert lj_archiver.validate_pdf_file(path) is True
    assert calls == []


def test_pdfinfo_pages_zero_is_invalid(tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/pdfinfo" if name == "pdfinfo" else None)

    def fake_run(args, **kwargs):
        return lj_archiver.subprocess.CompletedProcess(
            args, 0, stdout="Pages:           0\n", stderr="")

    monkeypatch.setattr(lj_archiver.subprocess, "run", fake_run)
    assert lj_archiver.validate_pdf_file(path) is False


def test_pdfinfo_pages_one_is_valid(tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/pdfinfo" if name == "pdfinfo" else None)
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        lambda args, **kwargs: lj_archiver.subprocess.CompletedProcess(
            args, 0, stdout="Pages:           1\n", stderr=""))
    assert lj_archiver.validate_pdf_file(path) is True


def test_qpdf_failure_is_invalid(tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/qpdf" if name == "qpdf" else None)
    monkeypatch.setattr(
        lj_archiver.subprocess, "run",
        lambda args, **kwargs: lj_archiver.subprocess.CompletedProcess(
            args, 2, stdout="", stderr="damaged"))
    assert lj_archiver.validate_pdf_file(path) is False


def test_missing_external_tool_keeps_structural_verdict(
        tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(lj_archiver.shutil, "which", lambda name: None)
    assert lj_archiver.validate_pdf_file(path) is True


def test_external_timeout_is_fail_closed(tmp_path, monkeypatch):
    path = tmp_path / "a.pdf"
    path.write_bytes(OBJECT_STREAM)
    monkeypatch.setenv("LJ_PDF_CHECK", "auto")
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/pdfinfo" if name == "pdfinfo" else None)

    def timeout(*args, **kwargs):
        raise lj_archiver.subprocess.TimeoutExpired("pdfinfo", 30)

    monkeypatch.setattr(lj_archiver.subprocess, "run", timeout)
    assert lj_archiver.validate_pdf_file(path) is False


def test_missing_file_is_invalid(tmp_path):
    assert lj_archiver.validate_pdf_file(tmp_path / "missing.pdf") is False

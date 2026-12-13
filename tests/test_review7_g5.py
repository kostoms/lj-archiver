"""G5 (review7 P2-5 partial ruling + §9.3): PDF/A validated vs
unverified split in the manifest/statistics, and optional pypdf
deep validation in validate_pdf_bytes.
"""
import argparse
import asyncio
import subprocess
import sys
import types
from pathlib import Path

import pytest

import lj_archiver
from test_archive_post import FakeContext, POST_INFO, _embed_stub, run_archive
from test_run import _make_args, _post, _setup_with_posts

VALID_PDF = b"%PDF-1.4\n<</Type /Page>>\n%%EOF"


def _no_pypdf(monkeypatch):
    # sys.modules['pypdf'] = None makes `import pypdf` raise ImportError.
    monkeypatch.setitem(sys.modules, "pypdf", None)


def _patch_tools(monkeypatch, vera=False):
    def fake_which(name):
        if name in ("gs", "gswin64c"):
            return "/fake/gs"
        if name == "verapdf":
            return "/fake/verapdf" if vera else None
        return None

    monkeypatch.setattr(lj_archiver.shutil, "which", fake_which)


def _fake_run(payload=VALID_PDF, vera_code=0):
    def fake_run(args, **kwargs):
        if args and args[0] == "verapdf":
            return subprocess.CompletedProcess(args, vera_code)
        out = None
        for arg in args:
            if isinstance(arg, str) and arg.startswith("-sOutputFile="):
                out = Path(arg.split("=", 1)[1])
        if out is not None and payload is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(payload)
        return subprocess.CompletedProcess(args, 0)

    return fake_run


def _seed_pdf(tmp_path, cp):
    paths = lj_archiver._post_paths(tmp_path, POST_INFO, cp)
    paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_pdf_path"].write_bytes(VALID_PDF)
    return paths


def _stats_args():
    return argparse.Namespace(pdf=False, md=False, epub=False,
                              warc=False, pdfa=True)


def _pdfa_stats(created=1, reused=0, total=1):
    stats = lj_archiver.FormatStats()
    stats.posts_total = total
    stats.set_total("pdfa", total)
    for _ in range(created):
        stats.record("pdfa", "created")
    for _ in range(reused):
        stats.record("pdfa", "reused")
    return stats


# ------------------------------------------------------- validate level

def test_validate_pdfa_level_unverified_without_verapdf(
        tmp_path, monkeypatch):
    _no_pypdf(monkeypatch)
    _patch_tools(monkeypatch, vera=False)
    path = tmp_path / "a.pdf"
    path.write_bytes(VALID_PDF)
    assert lj_archiver.validate_pdfa_level(path) == "unverified"
    assert lj_archiver.validate_pdfa_file(path) is True


def test_validate_pdfa_level_validated_with_verapdf_pass(
        tmp_path, monkeypatch):
    _no_pypdf(monkeypatch)
    _patch_tools(monkeypatch, vera=True)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _fake_run(vera_code=0))
    path = tmp_path / "a.pdf"
    path.write_bytes(VALID_PDF)
    assert lj_archiver.validate_pdfa_level(path) == "validated"
    assert lj_archiver.validate_pdfa_file(path) is True


def test_validate_pdfa_level_none_on_verapdf_fail_and_junk(
        tmp_path, monkeypatch):
    _no_pypdf(monkeypatch)
    _patch_tools(monkeypatch, vera=True)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _fake_run(vera_code=1))
    path = tmp_path / "a.pdf"
    path.write_bytes(VALID_PDF)
    assert lj_archiver.validate_pdfa_level(path) is None
    assert lj_archiver.validate_pdfa_file(path) is False
    path.write_bytes(b"junk")
    assert lj_archiver.validate_pdfa_level(path) is None
    assert lj_archiver.validate_pdfa_file(path) is False
    assert lj_archiver.validate_pdfa_level(tmp_path / "missing.pdf") is None


# ------------------------------------------------------------- manifest

def test_record_artifact_validation_kwarg_only_when_given():
    cp = lj_archiver._empty_checkpoint()
    lj_archiver.record_artifact(cp, "pid1", "pdfa", "abc", "fp",
                                "2020-01-01T00:00:00Z",
                                validation="unverified")
    assert cp["artifacts"]["pid1"]["pdfa"]["validation"] == "unverified"
    lj_archiver.record_artifact(cp, "pid1", "pdf", "def", "fp",
                                "2020-01-01T00:00:00Z")
    assert "validation" not in cp["artifacts"]["pid1"]["pdf"]


def test_archive_post_pdfa_unverified_manifest_and_summary_split(
        tmp_path, monkeypatch):
    _no_pypdf(monkeypatch)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    _patch_tools(monkeypatch, vera=False)
    monkeypatch.setattr(lj_archiver.subprocess, "run", _fake_run())
    cp = lj_archiver._empty_checkpoint()
    _seed_pdf(tmp_path, cp)
    ctx = FakeContext()
    result = run_archive(ctx, cp, tmp_path, pdf=True, pdfa=True)
    assert lj_archiver._post_fully_archived(result)
    assert ctx.pages == []  # local PDF/A-only conversion, no page
    pid = lj_archiver.post_identity_key(POST_INFO)
    assert cp["artifacts"][pid]["pdfa"]["validation"] == "unverified"

    stats = _pdfa_stats(created=1)
    # Unverified (structural-only) does not fail the run.
    assert stats.exit_ok() is True
    lines = lj_archiver.format_summary(
        stats, [], str(tmp_path), _stats_args(), checkpoint=cp)
    text = "\n".join(lines)
    assert "0 validated" in text
    assert "1 unverified" in text
    assert "no veraPDF" in text


def test_archive_post_pdfa_validated_manifest_keeps_summary_line(
        tmp_path, monkeypatch):
    _no_pypdf(monkeypatch)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    _patch_tools(monkeypatch, vera=True)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _fake_run(vera_code=0))
    cp = lj_archiver._empty_checkpoint()
    _seed_pdf(tmp_path, cp)
    result = run_archive(FakeContext(), cp, tmp_path,
                         pdf=True, pdfa=True)
    assert lj_archiver._post_fully_archived(result)
    pid = lj_archiver.post_identity_key(POST_INFO)
    assert cp["artifacts"][pid]["pdfa"]["validation"] == "validated"

    stats = _pdfa_stats(created=1)
    lines = lj_archiver.format_summary(
        stats, [], str(tmp_path), _stats_args(), checkpoint=cp)
    text = "\n".join(lines)
    # unverified == 0: current line format unchanged.
    assert "PDF/A: 1/1 complete (1 created, 0 reused, 0 failed)" in text
    assert "unverified" not in text
    assert "validated" not in text


def test_archive_post_pdfa_invalid_output_no_manifest_entry(
        tmp_path, monkeypatch):
    _no_pypdf(monkeypatch)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    _patch_tools(monkeypatch, vera=False)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _fake_run(payload=b"junk-not-pdf"))
    cp = lj_archiver._empty_checkpoint()
    paths = _seed_pdf(tmp_path, cp)
    result = run_archive(FakeContext(), cp, tmp_path,
                         pdf=True, pdfa=True)
    assert lj_archiver._post_fully_archived(result) is False
    pid = lj_archiver.post_identity_key(POST_INFO)
    assert "pdfa" not in (cp.get("artifacts") or {}).get(pid, {})
    assert not paths["pdfa_path"].exists()
    assert cp["pdfa_done"] == []


def test_attempt_local_pdfa_records_validation(tmp_path, monkeypatch):
    _no_pypdf(monkeypatch)
    _patch_tools(monkeypatch, vera=False)
    monkeypatch.setattr(lj_archiver.subprocess, "run", _fake_run())
    cp = lj_archiver._empty_checkpoint()
    paths = _seed_pdf(tmp_path, cp)
    assert paths["pdfa_dir"] is not None

    ok = asyncio.run(lj_archiver._attempt_local_pdf(
        _fake_local_browser(), tmp_path, cp, dict(POST_INFO),
        {"html": "<p>x</p>", "fingerprint": "fp1"}, "pdfa"))
    assert ok is True
    pid = lj_archiver.post_identity_key(POST_INFO)
    assert cp["artifacts"][pid]["pdfa"]["validation"] == "unverified"


def _fake_local_browser():
    class FakePage:
        async def close(self):
            pass

        async def set_content(self, html):
            pass

        async def pdf(self, path=None, **kwargs):
            Path(path).write_bytes(VALID_PDF)

    class FakeCtx:
        async def new_page(self):
            return FakePage()

    class FakeBrowser:
        async def ensure_context(self):
            return FakeCtx()

    return FakeBrowser()


def test_attempt_local_generated_pdfa_records_validation(
        tmp_path, monkeypatch):
    # fmt='pdfa' without an existing PDF: generate, then convert.
    _no_pypdf(monkeypatch)
    _patch_tools(monkeypatch, vera=True)
    monkeypatch.setattr(lj_archiver.subprocess, "run",
                        _fake_run(vera_code=0))
    cp = lj_archiver._empty_checkpoint()
    ok = asyncio.run(lj_archiver._attempt_local_pdf(
        _fake_local_browser(), tmp_path, cp, dict(POST_INFO),
        {"html": "<p>x</p>", "fingerprint": "fp1"}, "pdfa"))
    assert ok is True
    pid = lj_archiver.post_identity_key(POST_INFO)
    assert cp["artifacts"][pid]["pdfa"]["validation"] == "validated"
    assert "validation" not in cp["artifacts"][pid]["pdf"]


# -------------------------------------------------------------- summary

def test_format_summary_legacy_manifest_counts_unverified():
    stats = _pdfa_stats(created=1, reused=1, total=2)
    cp = lj_archiver._empty_checkpoint()
    cp["artifacts"] = {
        "pid-validated": {"pdfa": {"sha256": "a", "validation": "validated"}},
        # Legacy entry without 'validation': conservative unverified.
        "pid-legacy": {"pdfa": {"sha256": "b"}},
    }
    lines = lj_archiver.format_summary(
        stats, [], "/tmp/arch", _stats_args(), checkpoint=cp)
    text = "\n".join(lines)
    assert "1 validated" in text
    assert "1 unverified" in text


def test_format_summary_counters_split_without_checkpoint():
    stats = _pdfa_stats(created=2, total=2)
    stats.note_pdfa_validation("validated")
    stats.note_pdfa_validation(None)  # missing/legacy -> unverified
    lines = lj_archiver.format_summary(
        stats, [], "/tmp/arch", _stats_args())
    text = "\n".join(lines)
    assert "1 validated" in text
    assert "1 unverified" in text
    assert stats.exit_ok() is True


def test_run_summary_splits_pdfa_and_unverified_exit_ok(
        tmp_path, monkeypatch):
    import json

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    post = _post(url)
    _setup_with_posts(tmp_path, monkeypatch, [post],
                      {url: {"pdfa": "created"}})
    # Out-of-range validated entry already in the manifest: it must
    # not inflate this run's split (complete == 1 for the run).
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    saved = json.loads(cp_path.read_text(encoding="utf-8"))
    saved["artifacts"] = {
        "outside-range": {"pdfa": {"sha256": "x",
                                   "validation": "validated"}},
    }
    cp_path.write_text(json.dumps(saved), encoding="utf-8")

    async def fake_archive_post(context, post_info, base_dir,
                                checkpoint, **kwargs):
        lj_archiver.record_artifact(
            checkpoint, lj_archiver.post_identity_key(post_info),
            "pdfa", "deadbeef", validation="unverified")
        return {"pdfa": "created"}

    monkeypatch.setattr(lj_archiver, "archive_post", fake_archive_post)
    infos = []

    class FakeLogger:
        def __getattr__(self, name):
            def _log(*args, **kwargs):
                if name == "info" and args:
                    infos.append(str(args[0]))
            return _log

    # run() reassigns the module logger via setup_logging().
    monkeypatch.setattr(lj_archiver, "setup_logging",
                        lambda *a, **k: FakeLogger())
    args = _make_args(tmp_path)
    args.pdf = False
    args.epub = False
    args.pdfa = True
    assert asyncio.run(lj_archiver.run(args)) == 0
    text = "\n".join(infos)
    assert "0 validated" in text
    assert "1 unverified" in text


# ---------------------------------------------------------------- pypdf

def _fake_pypdf(monkeypatch, pages=1, raises=False, captured=None):
    module = types.ModuleType("pypdf")

    class FakeReader:
        def __init__(self, stream, strict=False):
            if captured is not None:
                captured["stream"] = stream
                captured["strict"] = strict
                try:
                    captured["data"] = stream.read()
                except Exception:
                    captured["data"] = None
            if raises:
                raise ValueError("not a pdf")
            self.pages = [object()] * pages

    module.PdfReader = FakeReader
    monkeypatch.setitem(sys.modules, "pypdf", module)
    return module


def test_validate_pdf_bytes_with_pypdf_valid(monkeypatch):
    captured = {}
    _fake_pypdf(monkeypatch, pages=2, captured=captured)
    assert lj_archiver.validate_pdf_bytes(VALID_PDF) is True
    assert captured["strict"] is False
    assert captured["data"] == VALID_PDF


def test_validate_pdf_bytes_with_pypdf_raising_is_false(monkeypatch):
    _fake_pypdf(monkeypatch, raises=True)
    # Structural checks pass, but the pypdf parse fails -> invalid.
    assert lj_archiver.validate_pdf_bytes(VALID_PDF) is False


def test_validate_pdf_bytes_with_pypdf_zero_pages_is_false(monkeypatch):
    _fake_pypdf(monkeypatch, pages=0)
    assert lj_archiver.validate_pdf_bytes(VALID_PDF) is False


def test_validate_pdf_bytes_without_pypdf_structural_only(monkeypatch):
    _no_pypdf(monkeypatch)
    with pytest.raises(ImportError):
        import pypdf  # noqa: F401  (None in sys.modules -> ImportError)
    assert lj_archiver.validate_pdf_bytes(VALID_PDF) is True
    assert lj_archiver.validate_pdf_bytes(b"junk") is False
    assert lj_archiver.validate_pdf_bytes(
        b"%PDF-1.4\nno pages here\n%%EOF") is False

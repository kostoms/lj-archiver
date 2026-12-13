import argparse

import lj_archiver


def _stats():
    s = lj_archiver.FormatStats()
    s.posts_total = 3
    for fmt in ("pdf", "md"):
        s.set_total(fmt, 3)
    return s


def test_record_and_invariants():
    s = _stats()
    s.record("pdf", "created")
    s.record("pdf", "reused")
    s.record("pdf", "failed")
    s.record("md", "created")
    s.record("md", "created")
    s.record("md", "created")
    s.assert_invariants()
    assert s.rows["pdf"] == {"total": 3, "complete": 2, "created": 1,
                             "reused": 1, "failed": 1}
    assert s.exit_ok() is False


def test_record_result_dict_and_bool():
    s = _stats()
    s.record_result({"pdf": "created", "md": "failed"}, ["pdf", "md"])
    s.record_result(True, ["pdf", "md"])
    s.record_result(False, ["pdf", "md"])
    s.assert_invariants()
    assert s.rows["pdf"]["reused"] == 1
    assert s.rows["md"]["failed"] == 2


def test_record_result_missing_key_counts_failed():
    s = _stats()
    s.record_result({"pdf": "created"}, ["pdf", "md"])
    assert s.rows["md"]["failed"] == 1


def test_format_summary_omits_disabled_formats():
    s = _stats()
    s.fully_archived = 2
    s.partially_archived = 1
    args = argparse.Namespace(pdf=True, md=True, epub=False,
                              warc=False, pdfa=False)
    lines = lj_archiver.format_summary(s, [], "/tmp/arch", args)
    text = "\n".join(lines)
    assert "Posts discovered: 3" in text
    assert "Fully archived: 2" in text
    assert "Partially archived: 1" in text
    assert "PDF:" in text
    assert "Markdown:" in text
    assert "WARC" not in text
    assert "PDF/A" not in text
    assert "EPUB" not in text
    assert "Archive location: /tmp/arch" in text


def test_format_summary_epub_blocks():
    s = lj_archiver.FormatStats()
    s.posts_total = 2
    s.set_total("epub", 2)
    s.record("epub", "created")
    s.record("epub", "reused")
    s.epub_image_stats = {"downloaded": 5, "unavailable": 1,
                          "retryable_failed": 2}
    reports = [
        {"year": 2024, "status": "SUCCESS", "chapters": 2,
         "images_embedded": 5, "images_unavailable": 1,
         "path": "epub/2024/alice.2024.epub", "error": None},
        {"year": 2025, "status": "FAILED", "chapters": 0,
         "images_embedded": 0, "images_unavailable": 0,
         "path": None, "error": "missing entry xyz"},
    ]
    args = argparse.Namespace(pdf=False, md=False, epub=True,
                              warc=False, pdfa=False)
    text = "\n".join(lj_archiver.format_summary(s, reports, "/x", args))
    assert "EPUB source entries: 2/2 complete" in text
    assert "5 downloaded, 1 unavailable, 2 retryable failures" in text
    assert "2024: SUCCESS" in text
    assert "alice.2024.epub" in text
    assert "2025: FAILED" in text
    assert "missing entry xyz" in text


def test_exit_ok_requires_all_enabled_clean():
    s = _stats()
    assert s.exit_ok() is True  # nothing recorded yet
    s.record("md", "failed")
    assert s.exit_ok() is False

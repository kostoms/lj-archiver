"""Legacy epub-data JSON reader (kept for migration) + checkpoint IO."""
import json

import lj_archiver

ENTRY = {
    "url": "https://x/1.html",
    "title": "T",
    "date": "2020-01-01 10:00",
    "html": "<p>hi</p>",
    "images": [["2020-01-01-1.jpg", "QUJD"]],
}


def _write_legacy(tmp_path, entry):
    entry_id = lj_archiver.epub_entry_id(
        entry.get("url", ""), entry.get("title", ""), entry.get("date", ""))
    path = tmp_path / lj_archiver.EPUB_DATA_DIRNAME / f"{entry_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entry), encoding="utf-8")
    return {"id": entry_id, "url": entry.get("url", ""),
            "title": entry.get("title", ""), "date": entry.get("date", "")}


def test_load_epub_entry_roundtrip(tmp_path):
    ref = _write_legacy(tmp_path, dict(ENTRY))
    assert lj_archiver.load_epub_entry(tmp_path, ref) == ENTRY


def test_load_epub_entry_missing_returns_none(tmp_path):
    ref = {"id": lj_archiver.epub_entry_id("https://x/1.html"),
           "url": "https://x/1.html", "title": "T",
           "date": "2020-01-01 10:00"}
    assert lj_archiver.load_epub_entry(tmp_path, ref) is None


def test_load_epub_entry_corrupt_returns_none(tmp_path):
    ref = _write_legacy(tmp_path, dict(ENTRY))
    path = lj_archiver._epub_entry_path(tmp_path, ref["id"])
    path.write_text("not json", encoding="utf-8")
    assert lj_archiver.load_epub_entry(tmp_path, ref) is None


def test_load_checkpoint_is_pure_no_migration(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ENTRY)]  # inline legacy entry with html
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    loaded = lj_archiver.load_checkpoint(tmp_path)
    # Inline entry stays inline at load; migration is run()'s job.
    assert loaded["epub_data"] == [ENTRY]
    assert not (tmp_path / "epub").exists()


def test_save_checkpoint_strips_private_keys(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["_filename_bases"] = {"https://x/1.html": "base"}
    lj_archiver.save_checkpoint(tmp_path, cp)
    raw = (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
        encoding="utf-8")
    assert "_filename_bases" not in raw
    assert json.loads(raw)["posts"] == []

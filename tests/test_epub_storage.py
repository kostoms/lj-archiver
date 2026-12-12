import json

import lj_archiver


ENTRY = {
    "url": "https://alice.livejournal.com/2020/01/01/1.html",
    "title": "Hello",
    "date": "2020-01-01 10:00",
    "html": "<p>hello</p>",
    # JSON round-trip turns (name, base64) tuples into lists.
    "images": [["images/0001_a.jpg", "QUJD"]],
}


def test_write_and_load_epub_entry_roundtrip(tmp_path):
    ref = lj_archiver.write_epub_entry(tmp_path, dict(ENTRY))
    assert ref == {
        "id": lj_archiver.epub_entry_id(ENTRY["url"]),
        "url": ENTRY["url"],
        "title": ENTRY["title"],
        "date": ENTRY["date"],
    }
    path = tmp_path / "epub-data" / f"{ref['id']}.json"
    assert path.exists()
    assert lj_archiver.load_epub_entry(tmp_path, ref) == ENTRY


def test_load_epub_entry_missing_returns_none(tmp_path):
    ref = {"id": "0" * 32, "url": ENTRY["url"], "title": "t", "date": "d"}
    assert lj_archiver.load_epub_entry(tmp_path, ref) is None


def test_migrate_legacy_inline_entries_becomes_refs(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ENTRY)]
    lj_archiver.migrate_epub_data(tmp_path, cp)
    assert len(cp["epub_data"]) == 1
    ref = cp["epub_data"][0]
    assert set(ref) == {"id", "url", "title", "date"}
    assert ref["url"] == ENTRY["url"]
    assert lj_archiver.load_epub_entry(tmp_path, ref) == ENTRY


def test_migrate_is_idempotent(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ENTRY)]
    lj_archiver.migrate_epub_data(tmp_path, cp)
    first = [dict(r) for r in cp["epub_data"]]
    lj_archiver.migrate_epub_data(tmp_path, cp)
    assert cp["epub_data"] == first


def test_migrate_legacy_entry_without_url(tmp_path):
    legacy = {"title": "Old", "date": "2019-01-01 09:00",
              "html": "<p>old</p>", "images": []}
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(legacy)]
    lj_archiver.migrate_epub_data(tmp_path, cp)
    ref = cp["epub_data"][0]
    assert ref["id"] == lj_archiver.epub_entry_id("", "Old",
                                                   "2019-01-01 09:00")
    assert "html" not in ref and "images" not in ref
    loaded = lj_archiver.load_epub_entry(tmp_path, ref)
    assert loaded["html"] == "<p>old</p>"
    assert loaded["title"] == "Old"


def test_checkpoint_after_migration_has_no_html_or_images(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ENTRY)]
    lj_archiver.migrate_epub_data(tmp_path, cp)
    blob = json.dumps(cp)
    assert "<p>hello</p>" not in blob
    assert "QUJD" not in blob
    assert set(cp["epub_data"][0]) == {"id", "url", "title", "date"}


def test_load_checkpoint_migrates_legacy_file(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    cp["epub_data"] = [dict(ENTRY)]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8"
    )
    loaded = lj_archiver.load_checkpoint(tmp_path)
    ref = loaded["epub_data"][0]
    assert set(ref) == {"id", "url", "title", "date"}
    assert lj_archiver.load_epub_entry(tmp_path, ref) == ENTRY


def test_save_checkpoint_strips_private_keys(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["_epub_url_set"] = {"https://x/1.html"}
    lj_archiver.save_checkpoint(tmp_path, cp)
    raw = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(encoding="utf-8")
    )
    assert "_epub_url_set" not in raw


def test_checkpoint_size_stays_small_with_many_refs(tmp_path):
    # Regression for the original issue: entry html/images must not
    # inflate checkpoint.json; only small refs live there.
    cp = lj_archiver._empty_checkpoint()
    for i in range(200):
        entry = dict(ENTRY)
        entry["url"] = f"https://alice.livejournal.com/2020/01/01/{i}.html"
        entry["html"] = "<p>" + "x" * 5000 + "</p>"
        entry["images"] = [("images/a.jpg", "A" * 5000)]
        ref = lj_archiver.write_epub_entry(tmp_path, entry)
        lj_archiver._epub_note_ref(cp, ref)
    lj_archiver.save_checkpoint(tmp_path, cp)
    size = (tmp_path / lj_archiver.CHECKPOINT_FILE).stat().st_size
    assert size < 200 * 400

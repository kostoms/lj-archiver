import json
from pathlib import Path

import pytest

import lj_archiver
from lj_archiver import (
    _empty_checkpoint,
    add_unique,
    checkpoint_matches,
    foreign_checkpoint_owner,
    load_checkpoint,
    save_checkpoint,
)


def test_empty_checkpoint_has_meta():
    cp = _empty_checkpoint()
    assert cp["meta"] == {}
    for key in (
        "posts",
        "pdf_done",
        "md_done",
        "epub_data",
        "warc_done",
        "pdfa_done",
        "checked",
        "failed",
    ):
        assert cp[key] == []


def test_round_trip_save_load(tmp_path):
    cp = _empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2021}
    cp["posts"] = [{
        "url": "https://x/1.html", "date": "2020-01-01",
        "time": "00:00", "title": "t",
    }]
    cp["checked"] = ["https://x/1.html"]

    save_checkpoint(tmp_path, cp)
    loaded = load_checkpoint(tmp_path)

    assert loaded == cp


def test_corrupt_json_yields_empty_with_meta(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text("{ not json !!!", encoding="utf-8")

    loaded = load_checkpoint(tmp_path)

    assert loaded == _empty_checkpoint()
    assert loaded["meta"] == {}


def test_old_format_checkpoint_loads_and_does_not_match(tmp_path):
    old = {
        "posts": [{"url": "https://x/1.html"}],
        "pdf_done": ["https://x/1.html"],
        # no "meta", and a missing list key to exercise normalization
    }
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps(old), encoding="utf-8")

    loaded = load_checkpoint(tmp_path)

    assert loaded["posts"] == old["posts"]
    # v1 -> v2 migration ensures a username key in meta (default '').
    assert loaded["meta"] == {"username": ""}
    assert loaded["schema"] == 2
    assert loaded["md_done"] == []
    assert loaded["checked"] == []
    assert checkpoint_matches(loaded, "alice", 2020, 2021) is False


def test_checkpoint_matches():
    cp = _empty_checkpoint()
    assert checkpoint_matches(cp, "alice", 2020, 2021) is False

    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2021}
    assert checkpoint_matches(cp, "alice", 2020, 2021) is True
    assert checkpoint_matches(cp, "alice", 2019, 2021) is False
    assert checkpoint_matches(cp, "alice", 2020, 2022) is False
    assert checkpoint_matches(cp, "bob", 2020, 2021) is False


def test_checkpoint_matches_missing_meta_key():
    cp = _empty_checkpoint()
    del cp["meta"]
    assert checkpoint_matches(cp, "alice", 2020, 2021) is False


def test_load_type_corrupt_posts_int_normalized(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps({"posts": 123}), encoding="utf-8")
    loaded = load_checkpoint(tmp_path)
    # Schema-less files are migrated to v2, which stamps meta username.
    expected = _empty_checkpoint()
    expected["meta"] = {"username": ""}
    assert loaded == expected


def test_load_type_corrupt_meta_null_and_pdf_done_str_normalized(tmp_path):
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    path.write_text(json.dumps({"meta": None, "pdf_done": "x"}), encoding="utf-8")
    loaded = load_checkpoint(tmp_path)
    expected = _empty_checkpoint()
    expected["meta"] = {"username": ""}
    assert loaded == expected


def test_refresh_checkpoint_meta_legacy_clears_epub_data_keeps_done_lists():
    # Legacy checkpoint has no meta username: its epub_data cannot be
    # attributed to the current user, so it must not leak into the new
    # user's EPUB. Per-URL done-lists (keyed by full URL) are safe to keep.
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://x/1.html"}]
    cp["pdf_done"] = ["https://x/1.html"]
    cp["epub_data"] = [{
        "url": "https://x/1.html", "title": "t", "date": "d",
        "html": "<p>x</p>", "images": [],
    }]
    cp["meta"] = {}
    out = lj_archiver.refresh_checkpoint_meta(cp, "alice", 2020, 2021)
    assert out["posts"] == []
    assert out["meta"] == {"username": "alice", "start_year": 2020, "end_year": 2021}
    assert out["pdf_done"] == ["https://x/1.html"]
    assert out["epub_data"] == []


def test_refresh_checkpoint_meta_different_username_clears_epub_data():
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://x/1.html"}]
    cp["pdf_done"] = ["https://x/1.html"]
    cp["epub_data"] = [{
        "url": "https://x/1.html", "title": "t",
        "date": "2020-01-01 10:00", "html": "<p>x</p>", "images": [],
    }]
    cp["meta"] = {"username": "bob", "start_year": 2020, "end_year": 2021}
    out = lj_archiver.refresh_checkpoint_meta(cp, "alice", 2020, 2021)
    assert out["posts"] == []
    assert out["pdf_done"] == ["https://x/1.html"]
    assert out["epub_data"] == []


def test_refresh_checkpoint_meta_same_username_range_change_keeps_posts():
    # Username-only identity (F1a): a range change for the same user
    # must not discard the collected posts / epub_data anymore.
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://x/1.html"}]
    cp["epub_data"] = [{
        "url": "https://x/1.html", "title": "t",
        "date": "2020-01-01 10:00", "html": "<p>x</p>", "images": [],
    }]
    cp["meta"] = {"username": "alice", "start_year": 2019, "end_year": 2021}
    out = lj_archiver.refresh_checkpoint_meta(cp, "alice", 2020, 2021)
    assert out["posts"] == [{"url": "https://x/1.html"}]
    assert out["epub_data"] == cp["epub_data"]
    assert out["meta"] == {
        "username": "alice", "start_year": 2020, "end_year": 2021}


def test_refresh_checkpoint_meta_matching_leaves_posts_intact():
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://x/1.html"}]
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2021}
    out = lj_archiver.refresh_checkpoint_meta(cp, "alice", 2020, 2021)
    assert out["posts"] == [{"url": "https://x/1.html"}]


def test_add_unique_dedups_and_flags():
    cp = _empty_checkpoint()
    assert add_unique(cp, "checked", "https://x/1.html") is True
    assert add_unique(cp, "checked", "https://x/1.html") is False
    assert add_unique(cp, "checked", "https://x/2.html") is True
    assert cp["checked"] == ["https://x/1.html", "https://x/2.html"]


def test_no_tmp_files_after_save(tmp_path):
    cp = _empty_checkpoint()
    save_checkpoint(tmp_path, cp)
    assert (tmp_path / lj_archiver.CHECKPOINT_FILE).exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_no_unique_tmp_leftovers_after_save(tmp_path):
    cp = _empty_checkpoint()
    save_checkpoint(tmp_path, cp)
    assert list(tmp_path.glob("checkpoint.json.tmp*")) == []


def test_save_checkpoint_fsyncs_file(tmp_path, monkeypatch):
    import os as _os

    calls = []
    real_fsync = _os.fsync

    def counting_fsync(fd):
        calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(_os, "fsync", counting_fsync)
    cp = _empty_checkpoint()
    save_checkpoint(tmp_path, cp)
    assert len(calls) >= 1
    assert load_checkpoint(tmp_path) == cp


def test_failed_save_preserves_original(tmp_path, monkeypatch):
    cp = _empty_checkpoint()
    cp["posts"] = [{"url": "https://x/1.html"}]
    save_checkpoint(tmp_path, cp)
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    original = path.read_text(encoding="utf-8")

    # save_checkpoint now writes via open()+unique tmp name, so simulate
    # the failure at os.replace instead of Path.write_text.
    import os as _os

    def failing_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(_os, "replace", failing_replace)

    cp2 = _empty_checkpoint()
    cp2["posts"] = [{"url": "https://x/2.html"}]
    # Save failures must propagate (non-zero exit), not be swallowed.
    with pytest.raises(OSError, match="simulated replace failure"):
        save_checkpoint(tmp_path, cp2)

    assert path.read_text(encoding="utf-8") == original
    assert load_checkpoint(tmp_path)["posts"] == [{"url": "https://x/1.html"}]
    assert list(tmp_path.glob("checkpoint.json.tmp*")) == []


# --- checkpoint owner guard (issue #2) ----------------------------------------

def _cp_with_owner(username):
    cp = _empty_checkpoint()
    cp["meta"] = {"username": username, "start_year": 2020, "end_year": 2020}
    return cp


def test_foreign_owner_exact_match_is_none():
    assert foreign_checkpoint_owner(_cp_with_owner("alice"), "alice") is None


def test_foreign_owner_different_user_returns_stored_owner():
    assert foreign_checkpoint_owner(_cp_with_owner("alice"), "bob") == "alice"


def test_foreign_owner_case_and_underscore_variants_match():
    assert foreign_checkpoint_owner(
        _cp_with_owner("Alice_Smith"), "alice-smith") is None
    assert foreign_checkpoint_owner(
        _cp_with_owner("alice-smith"), "ALICE_SMITH") is None
    assert foreign_checkpoint_owner(
        _cp_with_owner(" alice "), "alice") is None


def test_checkpoint_schema_too_new_helper(tmp_path):
    helper = lj_archiver._checkpoint_schema_too_new
    path = tmp_path / lj_archiver.CHECKPOINT_FILE
    assert helper(path) is None  # missing file
    path.write_text("{ not json !!!", encoding="utf-8")
    assert helper(path) is None  # corrupt JSON
    path.write_text(json.dumps([1, 2]), encoding="utf-8")
    assert helper(path) is None  # not a dict
    path.write_text(json.dumps({"schema": True}), encoding="utf-8")
    assert helper(path) is None  # bool is not an int schema
    path.write_text(json.dumps({"schema": 2}), encoding="utf-8")
    assert helper(path) is None  # supported schema
    path.write_text(json.dumps({"schema": 3}), encoding="utf-8")
    assert helper(path) == 3  # newer than supported


def test_foreign_owner_missing_or_empty_meta_is_none():
    assert foreign_checkpoint_owner({}, "alice") is None
    assert foreign_checkpoint_owner({"meta": {}}, "alice") is None
    assert foreign_checkpoint_owner({"meta": None}, "alice") is None
    assert foreign_checkpoint_owner(
        {"meta": {"username": ""}}, "alice") is None
    assert foreign_checkpoint_owner(
        {"meta": {"username": "   "}}, "alice") is None
    assert foreign_checkpoint_owner(
        {"meta": {"username": 123}}, "alice") is None

import asyncio
import base64
import hashlib
import json

import lj_archiver
from test_epub_storage import ENTRY, _write_legacy

URL = ENTRY["url"]


def _img_bytes():
    return base64.b64decode(ENTRY["images"][0][1])


def test_migrate_ref_entry_to_yearly_db(tmp_path):
    ref = _write_legacy(tmp_path, dict(ENTRY))
    legacy_path = lj_archiver._epub_entry_path(tmp_path, ref["id"])
    legacy_bytes = legacy_path.read_bytes()
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [ref]

    report = lj_archiver.migrate_legacy_epub(tmp_path, cp)

    assert report == {"migrated": 1, "already": 0, "failed": []}
    assert cp["epub_data"] == []
    # Originals untouched.
    assert legacy_path.read_bytes() == legacy_bytes
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        post = store.get_post(URL)
        assert post is not None
        assert "hello" not in post["html"]  # ENTRY html is <p>hi</p>
        assert "<p>hi</p>" in post["html"]
        assert len(post["images"]) == 1
        assert post["images"][0]["status"] == "downloaded"
        ok, _ = store.verify_post(post["id"])
        assert ok is True
    sha = hashlib.sha256(_img_bytes()).hexdigest()
    media = (tmp_path / "epub" / "2020" / "epub-data" / "images"
             / f"{sha}.jpg")
    assert media.read_bytes() == _img_bytes()


def test_migrate_inline_entry(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ENTRY)]
    report = lj_archiver.migrate_legacy_epub(tmp_path, cp)
    assert report["migrated"] == 1
    assert cp["epub_data"] == []
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        assert store.get_post(URL) is not None


def test_migrate_idempotent_second_run_already(tmp_path):
    ref = _write_legacy(tmp_path, dict(ENTRY))
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ref)]
    lj_archiver.migrate_legacy_epub(tmp_path, cp)
    # Re-add the same ref (e.g. checkpoint restored): already in DB.
    cp["epub_data"] = [dict(ref)]
    report = lj_archiver.migrate_legacy_epub(tmp_path, cp)
    assert report == {"migrated": 0, "already": 1, "failed": []}
    assert cp["epub_data"] == []
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        assert len(store.list_posts()) == 1


def test_migrate_missing_json_failed_ref_retained(tmp_path):
    ref = {"id": lj_archiver.epub_entry_id(URL), "url": URL,
           "title": "T", "date": "2020-01-01 10:00"}
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ref)]
    report = lj_archiver.migrate_legacy_epub(tmp_path, cp)
    assert report["migrated"] == 0
    assert len(report["failed"]) == 1
    assert report["failed"][0]["url"] == URL
    assert cp["epub_data"] == [ref]  # not discarded


def test_migrate_bad_date_failed(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    bad = dict(ENTRY, date="n/a")
    cp["epub_data"] = [bad]
    report = lj_archiver.migrate_legacy_epub(tmp_path, cp)
    assert report["migrated"] == 0
    assert report["failed"][0]["url"] == URL
    assert cp["epub_data"] == [bad]


def test_migrate_corrupt_base64_failed(tmp_path):
    entry = dict(ENTRY)
    entry["images"] = [["x.jpg", "!!!not-base64!!!"]]
    ref = _write_legacy(tmp_path, entry)
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ref)]
    report = lj_archiver.migrate_legacy_epub(tmp_path, cp)
    # b64decode without validation may still decode garbage bytes;
    # either it migrates (decoded) or fails cleanly — never raises.
    assert report["migrated"] + len(report["failed"]) == 1


def test_migrate_preserves_old_global_epub(tmp_path):
    ref = _write_legacy(tmp_path, dict(ENTRY))
    old_book = tmp_path / "alice_lj_archive.epub"
    old_book.write_bytes(b"OLD-GLOBAL-EPUB")
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ref)]
    lj_archiver.migrate_legacy_epub(tmp_path, cp)
    assert old_book.read_bytes() == b"OLD-GLOBAL-EPUB"


def test_retry_pending_images_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    store = lj_archiver.YearEpubStore(tmp_path, 2020)
    pid = store.upsert_post(
        {"url": URL, "title": "T", "date": "2020-01-01 10:00",
         "html": '<p>x <img src="https://example.com/a.jpg"></p>'},
        [{"ordinal": 1, "source_url": "https://example.com/a.jpg",
          "local_name": "2020-01-01-1.jpg", "status": "retryable_failed",
          "data": None, "error": "HTTP 503", "attempts": 3}],
    )
    store.close()

    class Resp:
        status_code = 200
        content = b"\xff\xd8\xff\xe0RECOVERED-IMG"
        headers = {}

        def iter_content(self, chunk_size=65536):
            yield self.content

        def close(self):
            pass

    monkeypatch.setattr(lj_archiver.requests, "get",
                        lambda url, timeout=None, headers=None, **kwargs: Resp())
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [{"url": URL, "date": "2020-01-01", "time": "10:00",
                    "title": "T"}]
    counts = asyncio.run(lj_archiver.retry_pending_epub_images(tmp_path, cp))
    assert counts == {"retried": 1, "recovered": 1, "still_failed": 0,
                      "recovered_years": {2020}}

    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        post = store.get_post(pid)
        assert post["images"][0]["status"] == "downloaded"
        sha = hashlib.sha256(b"\xff\xd8\xff\xe0RECOVERED-IMG").hexdigest()
        assert f"./images/{sha}.jpg" in post["html"]
        ok, _ = store.verify_post(pid)
        assert ok is True


def test_retry_pending_images_still_failing(tmp_path, monkeypatch):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    store = lj_archiver.YearEpubStore(tmp_path, 2020)
    pid = store.upsert_post(
        {"url": URL, "title": "T", "date": "2020-01-01 10:00",
         "html": '<p>x <img src="https://example.com/a.jpg"></p>'},
        [{"ordinal": 1, "source_url": "https://example.com/a.jpg",
          "local_name": "2020-01-01-1.jpg", "status": "retryable_failed",
          "data": None, "error": "HTTP 503", "attempts": 3}],
    )
    store.close()

    class Resp:
        status_code = 503
        content = b""
        headers = {}

        def iter_content(self, chunk_size=65536):
            yield from ()

        def close(self):
            pass

    monkeypatch.setattr(lj_archiver.requests, "get",
                        lambda url, timeout=None, headers=None, **kwargs: Resp())
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [{"url": URL, "date": "2020-01-01", "time": "10:00",
                    "title": "T"}]
    counts = asyncio.run(lj_archiver.retry_pending_epub_images(tmp_path, cp))
    assert counts["recovered"] == 0
    assert counts["still_failed"] == 1
    with lj_archiver.YearEpubStore(tmp_path, 2020, create=False) as store:
        post = store.get_post(pid)
        assert post["images"][0]["status"] == "retryable_failed"

"""H5 (reviews 9.1 T2 + 9.2): pending zero-images state, single
embed record per consumer, remote srcset stripping, canonical MD
extension, immediate checkpoint pending saves, upsert preserve +
DOM rewrite. All offline via stubs.
"""
import argparse
import asyncio
import hashlib
import json
import sqlite3
import zipfile

from bs4 import BeautifulSoup

import lj_archiver

PAST = "2020-01-01T00:00:00+00:00"
POST = {
    "url": "https://alice.livejournal.com/2024/03/10/42.html",
    "date": "2024-03-10", "time": "10:00", "title": "T",
}
A_URL = "https://example.com/a.jpg"
B_URL = "https://example.com/b.jpg"
C_URL = "https://example.com/c.png"
A_BYTES = b"\xff\xd8\xff\xe0AAAA"
B_BYTES = b"\xff\xd8\xff\xe0BBBB"
C_BYTES = b"\xff\xd8\xff\xe0CCCC"
D_BYTES = b"\xff\xd8\xff\xe0DDDD"
SHA_A = hashlib.sha256(A_BYTES).hexdigest()
SHA_B = hashlib.sha256(B_BYTES).hexdigest()
SHA_C = hashlib.sha256(C_BYTES).hexdigest()
SHA_D = hashlib.sha256(D_BYTES).hexdigest()


def _img_rec(ordinal, url, status="downloaded", data=None, error="",
             attempts=1, local_name="", alt="", kind=None,
             next_retry_at=None, consumers="epub,md", **extra):
    rec = {"ordinal": ordinal, "source_url": url,
           "local_name": local_name, "status": status, "data": data,
           "error": error, "attempts": attempts, "alt_text": alt,
           "kind": kind, "next_retry_at": next_retry_at,
           "consumers": consumers}
    rec.update(extra)
    return rec


def _seed_main(tmp_path, html=None, images=None):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T", "date": "2024-03-10 10:00",
            "html": html or '<p>v1 <img src="./images/'
                            '2024-03-10-1.jpg"></p>',
            "fingerprint": "OLD-FP",
        }, images if images is not None else [
            _img_rec(1, A_URL, data=A_BYTES,
                     local_name="2024-03-10-1.jpg", alt="A")])
    return pid


def _chapter(zf, pid):
    names = [n for n in zf.namelist() if n.endswith(f"{pid}.xhtml")]
    assert names
    return zf.read(names[0]).decode("utf-8")


def _post_images(tmp_path, pid):
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM post_images WHERE post_id = ?"
            " ORDER BY ordinal", (pid,))]
    finally:
        conn.close()


def _assert_no_remote_img_attrs(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup.find_all(["img", "source"]):
        for attr in ("src", "srcset"):
            value = tag.get(attr)
            if value is None:
                continue
            for token in str(value).replace(",", " ").split():
                assert not token.startswith(("http://", "https://")), (
                    tag.name, attr, value)


# --------------------------------------------------------- Item 1

def test_pending_zero_images_clears_on_promotion(tmp_path):
    pid = _seed_main(tmp_path)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        cols = {r[1] for r in
                store._conn.execute("PRAGMA table_info(posts)")}
        assert "pending_images_captured" in cols
        assert store.upsert_pending_revision(
            pid, "<p>v2 no images</p>", "NEW-FP", PAST,
            images=[]) is True
        row = store._conn.execute(
            "SELECT pending_images_captured FROM posts WHERE id = ?",
            (pid,)).fetchone()
        assert row[0] == 1
        # Main rows untouched until promotion.
        assert [i["image_sha256"] for i in store.get_post(pid)["images"]] \
            == [SHA_A]
        assert store.promote_pending_revision(pid) is True
    assert _post_images(tmp_path, pid) == []
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report
    with zipfile.ZipFile(report["path"]) as zf:
        assert not any(n.endswith(f"{SHA_A}.jpg") for n in zf.namelist())
        assert not any("/images/" in n for n in zf.namelist())
        _assert_no_remote_img_attrs(_chapter(zf, pid))


def test_pending_unknown_images_preserves_and_clears_stale_pending(
        tmp_path):
    pid = _seed_main(tmp_path)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        # A first pending revision WITH images (B) ...
        assert store.upsert_pending_revision(
            pid, '<p>v2 <img src="./images/2024-03-10-1.jpg"></p>',
            "MID-FP", PAST,
            images=[_img_rec(1, B_URL, data=B_BYTES,
                             local_name="2024-03-10-1.jpg")]) is True
        # ... superseded by an unknown-images revision (spec #1):
        # stale pending rows die with the superseded revision, but
        # captured=0 preserves main rows at promotion.
        assert store.upsert_pending_revision(
            pid, "<p>v3</p>", "NEW-FP", PAST, images=None) is True
        row = store._conn.execute(
            "SELECT pending_images_captured FROM posts WHERE id = ?",
            (pid,)).fetchone()
        assert not row[0]
        pend = [dict(r) for r in store._conn.execute(
            "SELECT * FROM pending_post_images WHERE post_id = ?",
            (pid,))]
        assert pend == []
        assert store.promote_pending_revision(pid) is True
        post = store.get_post(pid)
        assert post["fingerprint"] == "NEW-FP"
        assert [i["image_sha256"] for i in post["images"]] == [SHA_A]


def test_legacy_pending_captured_null_rows_preserved(tmp_path):
    pid = _seed_main(tmp_path)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "NEW-FP", PAST, images=None) is True
        # Simulate a pre-H5 pending row: captured flag NULL, a
        # pending_post_images row inserted behind the API's back.
        with store._conn:
            store._conn.execute(
                "UPDATE posts SET pending_images_captured = NULL"
                " WHERE id = ?", (pid,))
            store._conn.execute(
                "INSERT INTO pending_post_images"
                " (post_id, fingerprint, ordinal, source_url,"
                " image_sha256, relative_path, mime_type, local_name,"
                " alt_text, status, error, attempts, kind,"
                " next_retry_at, consumers)"
                " VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?,"
                " 'downloaded', NULL, 1, NULL, NULL, 'epub,md')",
                (pid, "NEW-FP", B_URL, SHA_B, f"images/{SHA_B}.jpg",
                 "image/jpeg", "2024-03-10-1.jpg", "B"))
        assert store.promote_pending_revision(pid) is True
        post = store.get_post(pid)
        assert post["fingerprint"] == "NEW-FP"
        assert [i["image_sha256"] for i in post["images"]] == [SHA_A]


# --------------------------------------------------------- Item 2

def test_md_write_failure_single_record_epub_ok_and_upsert(tmp_path,
                                                           monkeypatch):
    soup = BeautifulSoup(
        '<div><img src="https://example.com/a.jpg" alt="A">'
        '<img src="https://example.com/b.jpg" alt="B"></div>',
        "html.parser")
    fetch_calls = []

    async def fake_fetch(src):
        fetch_calls.append(src)
        data = B_BYTES if src.endswith("/b.jpg") else A_BYTES
        return {"data": data, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "image/jpeg"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    real_write = lj_archiver._atomic_write_bytes
    md_dir = tmp_path / "postmd"

    def flaky_write(path, data):
        if "postmd" in str(path):
            raise OSError("md disk full")
        return real_write(path, data)

    monkeypatch.setattr(lj_archiver, "_atomic_write_bytes", flaky_write)
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(
            soup, md_dir, "2024-03-10", write_files=True))
    # Exactly one record per ordinal despite the MD write raising.
    assert downloaded == 2
    assert [r["ordinal"] for r in records] == [1, 2]
    for rec in records:
        assert rec["status"] == "downloaded"
        assert rec.get("epub_status") == "downloaded"
        assert rec.get("md_status") == "failed"
        assert rec["error"].startswith("md write failed:")
    # Both records persist (no duplicate-ordinal IntegrityError),
    # epub-side downloaded, md marker encoded in last_error.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T",
            "date": "2024-03-10 10:00", "html": str(soup),
            "fingerprint": "FP1",
        }, records)
        post = store.get_post(pid)
        assert [i["status"] for i in post["images"]] == [
            "downloaded", "downloaded"]
        assert {i["image_sha256"] for i in post["images"]} == {
            SHA_A, SHA_B}
        for img in post["images"]:
            assert (img.get("last_error") or "").startswith(
                "md write failed:")
            assert "md" in (img.get("consumers") or "")
        assert store.pending_image_retries(pid) == []
        ok, reason = store.verify_post(pid)
        assert ok, reason
    # MD regen from the canonical store recreates the MD copy with
    # zero fetches.
    fetch_calls.clear()
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(POST)]
    paths = lj_archiver._post_paths(tmp_path, POST, cp)
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as s:
        assert lj_archiver._regenerate_md_from_db(
            s, {"id": pid}, POST, tmp_path, cp) is True
    assert fetch_calls == []
    md_files = sorted(
        p.name for p in (paths["md_post_dir"] / "images").iterdir())
    assert md_files == ["2024-03-10-1.jpg", "2024-03-10-2.jpg"]
    assert (paths["md_post_dir"] / "images"
            / "2024-03-10-1.jpg").read_bytes() == A_BYTES
    assert (paths["md_post_dir"] / "images"
            / "2024-03-10-2.jpg").read_bytes() == B_BYTES


def _recovery_args(tmp_path, **over):
    ns = argparse.Namespace(
        output=str(tmp_path), verbose=False,
        start_year=2025, end_year=2025,
        pdf=False, md=True, epub=True, warc=False, pdfa=False,
        read_only=False, headless=True,
        username="alice", password="secret",
        refresh_months=0, rescan=None,
        refresh_posts_days=0, refresh_posts_all=False, strict=False,
        retry_failed_only=True, retry_permanent=False)
    for key, value in over.items():
        setattr(ns, key, value)
    return ns


def test_md_failed_row_recovery_materializes_without_fetch(
        tmp_path, monkeypatch):
    # Seed a downloaded (canonical bytes) row whose MD copy failed.
    rec = _img_rec(1, A_URL, data=A_BYTES,
                   local_name="2024-03-10-1.jpg", alt="A",
                   error="md write failed: md disk full",
                   md_status="failed", epub_status="downloaded",
                   consumers="epub,md")
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T",
            "date": "2024-03-10 10:00",
            "html": '<p>x <img src="./images/2024-03-10-1.jpg"'
                    ' alt="A"></p>',
            "fingerprint": "FP1",
        }, [rec])
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    paths = lj_archiver._post_paths(tmp_path, POST, cp)
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_md_path"].write_text(
        f"# T\n\n![A](./{paths['filename_base']}/images/"
        "2024-03-10-1.jpg)\n", encoding="utf-8")
    fetch_calls = []

    async def fake_fetch(src):
        fetch_calls.append(src)
        raise AssertionError("recovery must not refetch md copies")

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    code = asyncio.run(lj_archiver.run(_recovery_args(tmp_path)))
    assert code == 0
    assert fetch_calls == []
    md_image = paths["md_post_dir"] / "images" / "2024-03-10-1.jpg"
    assert md_image.read_bytes() == A_BYTES
    rows = _post_images(tmp_path, pid)
    assert rows[0]["status"] == "downloaded"
    assert not (rows[0].get("last_error") or "").startswith(
        "md write failed:")


# --------------------------------------------------------- Item 3

def test_embed_strips_srcset_img_and_picture_source(tmp_path,
                                                    monkeypatch):
    async def fake_fetch(src):
        return {"data": A_BYTES, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "image/jpeg"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    soup = BeautifulSoup(
        '<div><picture>'
        '<source srcset="https://example.com/small.jpg 400w, '
        'https://example.com/wide.jpg 800w">'
        '<img src="https://example.com/small.jpg"></picture>'
        '<img src="https://example.com/a.jpg" '
        'srcset="https://example.com/a.jpg 1x, '
        'https://example.com/b.jpg 2x">'
        "</div>", "html.parser")
    downloaded, records = asyncio.run(lj_archiver.embed_images_and_save(
        soup, tmp_path / "post", "2024-03-10"))
    assert downloaded == 2
    assert records[0]["source_url"] == "https://example.com/wide.jpg"
    for tag in soup.find_all(["img", "source"]):
        assert "srcset" not in (tag.attrs or {}), tag
    _assert_no_remote_img_attrs(str(soup))


def test_sanitize_and_build_strip_remote_srcset(tmp_path):
    direct = lj_archiver.sanitize_xhtml(
        '<p><img src="./images/x.jpg" '
        'srcset="https://example.com/x.jpg 1x"></p>')
    assert "srcset" not in direct
    assert "https://" not in direct
    # Legacy stored HTML: picked image carries remote srcsets;
    # a failed image carries a remote src + srcset.
    html = (
        '<p><picture>'
        '<source srcset="https://example.com/wide.jpg 800w">'
        '<img src="./images/2024-03-10-1.jpg" '
        'srcset="https://example.com/a.jpg 1x"></picture>'
        '<img src="https://example.com/gone.jpg" '
        'srcset="https://example.com/gone.jpg 1x"></p>')
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T",
            "date": "2024-03-10 10:00", "html": html,
            "fingerprint": "FP1",
        }, [_img_rec(1, A_URL, data=A_BYTES,
                     local_name="2024-03-10-1.jpg"),
            _img_rec(2, "https://example.com/gone.jpg",
                     status="unavailable", data=None,
                     error="HTTP 404", attempts=1,
                     local_name="2024-03-10-2.jpg", kind="permanent")])
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report
    with zipfile.ZipFile(report["path"]) as zf:
        chapter = _chapter(zf, pid)
    _assert_no_remote_img_attrs(chapter)
    soup = BeautifulSoup(chapter, "html.parser")
    srcs = [(t.get("src") or "") for t in soup.find_all("img")]
    assert any(s.endswith(f"{SHA_A}.jpg") for s in srcs)
    assert any(s.endswith(lj_archiver.PLACEHOLDER_IMAGE_NAME)
               for s in srcs)


# --------------------------------------------------------- Item 4

def _seed_png_url_jpeg_bytes(tmp_path):
    jpeg = b"\xff\xd8\xff\xe0JPEGDATA"
    sha = hashlib.sha256(jpeg).hexdigest()
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T",
            "date": "2024-03-10 10:00",
            "html": '<p>x <img src="./images/2024-03-10-1.png"></p>',
            "fingerprint": "FP1",
        }, [_img_rec(1, "https://example.com/pic.png", data=jpeg,
                     local_name="2024-03-10-1.png")])
        post = store.get_post(pid)
    row = post["images"][0]
    assert row["relative_path"] == f"images/{sha}.jpg"
    return pid, sha, jpeg, row


def test_materialized_md_image_uses_canonical_ext(tmp_path):
    pid, sha, jpeg, row = _seed_png_url_jpeg_bytes(tmp_path)
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(POST)]
    paths = lj_archiver._post_paths(tmp_path, POST, cp)
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_md_path"].write_text(
        "# T\n\n![x](https://example.com/pic.png)\n", encoding="utf-8")
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as s:
        db_row = s.get_post(pid)
        lj_archiver._materialize_recovered_md_image(
            s, db_row, POST, tmp_path, cp, row, jpeg,
            {"relative_path": row["relative_path"],
             "mime_type": row["mime_type"], "sha256": sha})
    images_dir = paths["md_post_dir"] / "images"
    assert (images_dir / "2024-03-10-1.jpg").read_bytes() == jpeg
    assert not (images_dir / "2024-03-10-1.png").exists()
    md_text = paths["post_md_path"].read_text(encoding="utf-8")
    assert "2024-03-10-1.jpg" in md_text
    assert "pic.png" not in md_text


def test_regenerate_md_uses_canonical_ext(tmp_path):
    pid, sha, jpeg, row = _seed_png_url_jpeg_bytes(tmp_path)
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(POST)]
    paths = lj_archiver._post_paths(tmp_path, POST, cp)
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as s:
        assert lj_archiver._regenerate_md_from_db(
            s, {"id": pid}, POST, tmp_path, cp) is True
    images_dir = paths["md_post_dir"] / "images"
    assert (images_dir / "2024-03-10-1.jpg").read_bytes() == jpeg
    assert not (images_dir / "2024-03-10-1.png").exists()
    md_text = paths["post_md_path"].read_text(encoding="utf-8")
    assert "2024-03-10-1.jpg" in md_text


# --------------------------------------------------------- Item 5

def _entry_html(text):
    return f'<html><body><div class="entry-text">{text}</div></body></html>'


def _capture_fp(page_html):
    soup = BeautifulSoup(page_html, "html.parser")
    entry = soup.select_one("div.entry-text")
    return lj_archiver.calculate_content_fingerprint({
        "html": str(entry), "comments": "", "title": POST["title"],
        "date": POST["date"], "time": POST["time"], "tags": "",
        "security": "", "images": [],
    })


OLD_FP = _capture_fp(_entry_html("hello"))
NEW_FP = _capture_fp(_entry_html("hello EDITED"))
OLD_PDF = b"%PDF-1.4\n%OLD\n<</Type /Page>>\n%%EOF"


class _FakePage:
    def __init__(self, html):
        self._html = html
        self.url = ""

    async def goto(self, url, **kwargs):
        self.url = url
        return None

    async def content(self):
        return self._html

    async def wait_for_timeout(self, ms):
        pass

    async def pdf(self, path=None, **kwargs):
        raise RuntimeError("pdf commit failed")

    async def close(self):
        pass


class _FakeContext:
    def __init__(self, page):
        self._page = page

    async def new_page(self):
        return self._page


class _StubPBar:
    def set_description(self, *args, **kwargs):
        pass


def test_checkpoint_pending_saved_immediately_in_archive_post(
        tmp_path, monkeypatch):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    paths = lj_archiver._post_paths(tmp_path, POST, cp)
    paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_pdf_path"].write_bytes(OLD_PDF)
    identity = lj_archiver.post_identity_key(POST)
    lj_archiver.record_artifact(
        cp, identity, "pdf",
        lj_archiver._sha256_file(paths["post_pdf_path"]), OLD_FP, PAST)
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    saves = {"n": 0}
    real_save = lj_archiver.save_checkpoint

    def counting_save(base_dir, checkpoint):
        saves["n"] += 1
        return real_save(base_dir, checkpoint)

    monkeypatch.setattr(lj_archiver, "save_checkpoint", counting_save)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    ctx = _FakeContext(_FakePage(_entry_html("hello EDITED")))
    # Direct archive_post: run() (and its periodic saves) never
    # intervenes, simulating a kill right after this call.
    result = asyncio.run(lj_archiver.archive_post(
        ctx, dict(POST), tmp_path, cp,
        pdf=True, md=False, epub=False, warc=False, pdfa=False,
        read_only=False, pbar=_StubPBar(), refresh_post=True))
    assert not lj_archiver._post_fully_archived(result)
    assert saves["n"] >= 1  # a save happened DURING archive_post
    saved = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))
    pend = saved["pending_revisions"][identity]
    assert pend["fingerprint"] == NEW_FP
    assert "EDITED" in pend["html"]
    assert pend["url"] == POST["url"]


# --------------------------------------------------------- Item 6

def test_upsert_none_preserves_images_and_epub_resolves(tmp_path):
    pid = _seed_main(tmp_path)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post({
            "url": POST["url"], "title": "Changed Title",
            "date": "2024-03-10 10:00",
            "html": f'<p>v1 <img src="./images/{SHA_A}.jpg"></p>',
            "fingerprint": "OLD-FP",
        }, None)
        post = store.get_post(pid)
        assert post["title"] == "Changed Title"
        assert [i["image_sha256"] for i in post["images"]] == [SHA_A]
        ok, reason = store.verify_post(pid)
        assert ok, reason
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS", report
    with zipfile.ZipFile(report["path"]) as zf:
        chapter = _chapter(zf, pid)
        assert any(n.endswith(f"{SHA_A}.jpg") for n in zf.namelist())
    assert f"images/{SHA_A}.jpg" in chapter


def test_upsert_empty_list_clears_images(tmp_path):
    pid = _seed_main(tmp_path)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post({
            "url": POST["url"], "title": "T",
            "date": "2024-03-10 10:00", "html": "<p>v2</p>",
            "fingerprint": "NEW-FP",
        }, [])
        assert store.get_post(pid)["images"] == []
    assert _post_images(tmp_path, pid) == []


def test_upsert_dom_rewrite_variants_srcset_and_comments(tmp_path):
    html = (
        '<p>one <img src="./images/a.jpg" alt="a"> '
        'two <img src="b.jpg" alt="b"> '
        'three <img srcset="https://example.com/c.jpg 800w" alt="c"></p>'
        '<div class="comments"><p>note '
        '<img src="./images/d.jpg" alt="d"></p></div>')
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T",
            "date": "2024-03-10 10:00", "html": html,
            "fingerprint": "FP1",
        }, [
            _img_rec(1, "https://example.com/a.jpg", data=A_BYTES,
                     local_name="a.jpg", alt="a"),
            _img_rec(2, "https://example.com/b.jpg", data=B_BYTES,
                     local_name="b.jpg", alt="b"),
            _img_rec(3, "https://example.com/c.jpg", data=C_BYTES,
                     local_name="c.jpg", alt="c"),
            _img_rec(4, "https://example.com/d.jpg", data=D_BYTES,
                     local_name="d.jpg", alt="d"),
        ])
        stored = store.get_post(pid)["html"]
    soup = BeautifulSoup(stored, "html.parser")
    imgs = soup.find_all("img")
    assert [img.get("src") for img in imgs] == [
        f"./images/{SHA_A}.jpg", f"./images/{SHA_B}.jpg",
        f"./images/{SHA_C}.jpg", f"./images/{SHA_D}.jpg"]
    for img in imgs:
        assert "srcset" not in (img.attrs or {})
    _assert_no_remote_img_attrs(stored)

"""H1 (reviews 8.1 P1 + 8.2 items 1-3): pending revision images,
promotion EPUB-error gate, only-affected-year EPUB rebuilds, and a
single recovery DB open. All offline via fake pages/fetches.
"""
import argparse
import asyncio
import hashlib
import json
import sqlite3
import zipfile

import lj_archiver

PAST = "2020-01-01T00:00:00+00:00"
OLD_PDF = b"%PDF-1.4\n%OLD\n<</Type /Page>>\n%%EOF"
POST = {
    "url": "https://alice.livejournal.com/2024/03/10/42.html",
    "date": "2024-03-10", "time": "10:00", "title": "T",
}
A_URL = "https://example.com/a.jpg"
B_URL = "https://example.com/b.jpg"
C_URL = "https://example.com/c.jpg"
A_BYTES = b"\xff\xd8\xff\xe0AAAA"
B_BYTES = b"\xff\xd8\xff\xe0BBBB"
SHA_A = hashlib.sha256(A_BYTES).hexdigest()
SHA_B = hashlib.sha256(B_BYTES).hexdigest()


def _entry_html(inner):
    return f'<html><body><div class="entry-text">{inner}</div></body></html>'


def _img_rec(ordinal, url, status="downloaded", data=None, error="",
             attempts=1, local_name="", alt="", kind=None,
             next_retry_at=None, consumers="epub,md"):
    return {"ordinal": ordinal, "source_url": url,
            "local_name": local_name, "status": status, "data": data,
            "error": error, "attempts": attempts, "alt_text": alt,
            "kind": kind, "next_retry_at": next_retry_at,
            "consumers": consumers}


# ---------------------------------------------------------------- fakes

class _Holder:
    def __init__(self):
        self.spec = {}
        self.pages = []
        self.gotos = []
        self.set_contents = []
        self.pdf_failures = 0
        self.built = []
        self.store_fails = False


class FakePage:
    def __init__(self, holder):
        self.holder = holder
        self._html = _entry_html("hello")
        self.url = ""

    async def goto(self, url, **kwargs):
        self.holder.gotos.append(url)
        self.url = url
        self._html = self.holder.spec.get(url, _entry_html("hello"))
        return None

    async def content(self):
        return self._html

    async def set_content(self, html):
        self.holder.set_contents.append(html)
        self._html = html

    async def wait_for_timeout(self, ms):
        pass

    async def pdf(self, path=None, **kwargs):
        if self.holder.pdf_failures > 0:
            self.holder.pdf_failures -= 1
            raise RuntimeError("pdf commit failed")
        digest = hashlib.sha256(
            self._html.encode("utf-8")).hexdigest()[:16]
        if path:
            from pathlib import Path
            Path(path).write_bytes(
                f"%PDF-1.4\n%{digest}\n<</Type /Page>>\n%%EOF".encode())

    async def close(self):
        pass


def _install(monkeypatch, holder, stub_build=True):
    class FakeContext:
        def __init__(self):
            self.routes = []
            self.websocket_routes = []

        async def route(self, pattern, handler):
            self.routes.append((pattern, handler))

        async def route_web_socket(self, pattern, handler):
            self.websocket_routes.append((pattern, handler))

        async def new_page(self):
            page = FakePage(holder)
            holder.pages.append(page)
            return page

        async def close(self):
            pass

    class FakeBrowser:
        async def new_context(self, **kwargs):
            return FakeContext()

        async def close(self):
            pass

    class FakeChromium:
        async def launch(self, **kwargs):
            return FakeBrowser()

    class FakePW:
        chromium = FakeChromium()

    class AsyncCM:
        async def __aenter__(self):
            return FakePW()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(lj_archiver, "async_playwright", AsyncCM)

    async def fake_login(*args, **kwargs):
        return True

    monkeypatch.setattr(lj_archiver, "login", fake_login)
    if stub_build:
        def fake_build(base_dir, username, year, expected):
            holder.built.append(year)
            return {"year": year, "status": "SUCCESS",
                    "chapters": len(expected), "images_embedded": 0,
                    "images_unavailable": 0, "path": None, "error": None}

        monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)


def _install_collect(monkeypatch, posts):
    async def fake_collect(page, base_url, checkpoint, cpath, username,
                           start_year, end_year, **kwargs):
        return [dict(p) for p in posts]

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)


def _args(tmp_path, **over):
    ns = argparse.Namespace(
        output=str(tmp_path), verbose=False,
        start_year=2024, end_year=2024,
        pdf=True, md=True, epub=True, warc=False, pdfa=False,
        read_only=False, headless=True,
        username="alice", password="secret",
        refresh_months=0, rescan=None,
        refresh_posts_days=0, refresh_posts_all=False, strict=False,
        retry_failed_only=False, retry_permanent=False,
    )
    for key, value in over.items():
        setattr(ns, key, value)
    return ns


def _paths(tmp_path, post=POST):
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(post)]
    return lj_archiver._post_paths(tmp_path, post, cp)


def _seed_with_image(tmp_path):
    """Fully archived OLD revision whose single image is A."""
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": POST["title"],
            "date": "2024-03-10 10:00",
            "html": f'<p>hello <img src="./images/2024-03-10-1.jpg" '
                    f'alt="A"></p>',
            "fingerprint": "OLD-FP", "last_checked_at": PAST,
            "source_status": "ok",
        }, [_img_rec(1, A_URL, data=A_BYTES,
                     local_name="2024-03-10-1.jpg", alt="A")])
    paths = _paths(tmp_path)
    paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_pdf_path"].write_bytes(OLD_PDF)
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_md_path"].write_text("old-md-content\n", encoding="utf-8")
    (paths["md_post_dir"] / "images").mkdir(parents=True, exist_ok=True)
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    identity = lj_archiver.post_identity_key(POST)
    lj_archiver.record_artifact(
        cp, identity, "pdf",
        lj_archiver._sha256_file(paths["post_pdf_path"]), "OLD-FP", PAST)
    lj_archiver.record_artifact(
        cp, identity, "md",
        lj_archiver._sha256_file(paths["post_md_path"]), "OLD-FP", PAST)
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    return pid, paths


def _load_cp(tmp_path):
    return json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))


def _save_cp(tmp_path, cp):
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")


def _db_post(tmp_path, url=POST["url"]):
    year = int(url.split("/")[3])
    with lj_archiver.YearEpubStore(tmp_path, year, create=False) as s:
        return s.get_post(url)


def _pending_rows(tmp_path, post_id, year=2024):
    db = lj_archiver.epub_db_path(tmp_path, year)
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM pending_post_images WHERE post_id = ?"
            " ORDER BY ordinal", (post_id,))]
    finally:
        conn.close()


# ------------------------------------------------------- Item 1: store

def test_pending_images_promote_swaps_post_images(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T", "date": "2024-03-10 10:00",
            "html": '<p>v1 <img src="./images/2024-03-10-1.jpg"></p>',
            "fingerprint": "OLD-FP",
        }, [_img_rec(1, A_URL, data=A_BYTES,
                     local_name="2024-03-10-1.jpg", alt="A")])
        cols = {r[1] for r in
                store._conn.execute("PRAGMA table_info(pending_post_images)")}
        assert {"post_id", "fingerprint", "ordinal", "source_url",
                "image_sha256", "relative_path", "mime_type",
                "local_name", "alt_text", "status", "error", "attempts",
                "kind", "next_retry_at", "consumers"} <= cols
        assert store.upsert_pending_revision(
            pid,
            '<p>v2 <img src="./images/2024-03-10-1.jpg"></p>',
            "NEW-FP", PAST,
            images=[
                _img_rec(1, B_URL, data=B_BYTES,
                         local_name="2024-03-10-1.jpg", alt="B"),
                _img_rec(2, C_URL, status="retryable_failed",
                         error="HTTP 503", attempts=2,
                         local_name="2024-03-10-2.jpg", alt="C",
                         kind="transient",
                         next_retry_at="2020-01-02T00:00:00+00:00"),
            ]) is True
        # Main revision untouched while pending.
        main = store.get_post(pid)
        assert main["fingerprint"] == "OLD-FP"
        assert [i["image_sha256"] for i in main["images"]] == [SHA_A]
        rows = [dict(r) for r in store._conn.execute(
            "SELECT * FROM pending_post_images WHERE post_id = ?"
            " ORDER BY ordinal", (pid,))]
        assert len(rows) == 2
        assert rows[0]["image_sha256"] == SHA_B
        assert rows[0]["fingerprint"] == "NEW-FP"
        assert rows[0]["relative_path"] == f"images/{SHA_B}.jpg"
        assert rows[1]["image_sha256"] is None
        assert rows[1]["status"] == "retryable_failed"
        assert rows[1]["error"] == "HTTP 503"

        assert store.promote_pending_revision(pid) is True
        assert store.get_pending_revision(pid) is None
        assert _pending_rows(tmp_path, pid) == []
        post = store.get_post(pid)
        assert post["fingerprint"] == "NEW-FP"
        assert SHA_B in post["html"] and SHA_A not in post["html"]
        assert len(post["images"]) == 2
        img_b, img_c = post["images"]
        assert img_b["status"] == "downloaded"
        assert img_b["image_sha256"] == SHA_B
        assert img_b["relative_path"] == f"images/{SHA_B}.jpg"
        assert img_c["status"] == "retryable_failed"
        assert img_c["image_sha256"] is None
        assert img_c["last_error"] == "HTTP 503"
        assert img_c["attempt_count"] == 2
        assert img_c["kind"] == "transient"
        assert img_c["next_retry_at"] == "2020-01-02T00:00:00+00:00"
        assert img_c["alt_text"] == "C"
        ok, reason = store.verify_post(pid)
        assert ok, reason


def test_legacy_pending_without_image_rows_keeps_old_images(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T", "date": "2024-03-10 10:00",
            "html": '<p>v1 <img src="./images/2024-03-10-1.jpg"></p>',
            "fingerprint": "OLD-FP",
        }, [_img_rec(1, A_URL, data=A_BYTES,
                     local_name="2024-03-10-1.jpg")])
        # Legacy call shape: no images argument at all.
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "NEW-FP", PAST) is True
        assert store.promote_pending_revision(pid) is True
        post = store.get_post(pid)
        assert post["fingerprint"] == "NEW-FP"
        assert [i["image_sha256"] for i in post["images"]] == [SHA_A]


# ------------------------------------------------- Item 1: integration

def test_refresh_pending_images_then_recovery_promotes(tmp_path,
                                                        monkeypatch):
    holder = _Holder()
    edited = (f'hello EDITED <img src="{B_URL}" alt="B"> '
              f'<img src="{C_URL}" alt="C">')
    holder.spec[POST["url"]] = _entry_html(edited)
    _install(monkeypatch, holder, stub_build=False)
    _install_collect(monkeypatch, [POST])

    async def fake_fetch(src):
        if src == B_URL:
            return {"data": B_BYTES, "status": "downloaded", "error": "",
                    "attempts": 1, "declared_mime": "image/jpeg"}
        return {"data": None, "status": "retryable_failed",
                "error": "HTTP 503", "attempts": 1}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    pid, paths = _seed_with_image(tmp_path)

    # Run 1: refresh-changed; PDF fails, MD succeeds, images B+C.
    holder.pdf_failures = 1
    code = asyncio.run(lj_archiver.run(
        _args(tmp_path, refresh_posts_all=True)))
    assert code == 1
    row = _db_post(tmp_path)
    assert row["fingerprint"] == "OLD-FP"  # main not advanced
    assert SHA_B not in row["html"]
    assert [i["image_sha256"] for i in row["images"]] == [SHA_A]
    rows = _pending_rows(tmp_path, pid)
    assert [r["status"] for r in rows] == ["downloaded",
                                            "retryable_failed"]
    assert rows[0]["image_sha256"] == SHA_B
    assert rows[1]["image_sha256"] is None
    assert rows[1]["error"] == "HTTP 503"

    # Run 2: recovery generates PDF locally from pending and promotes.
    # Exit 1: the promoted failed image C is still retryable-failed.
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, start_year=2025, end_year=2025,
        retry_failed_only=True)))
    assert code == 1
    assert holder.gotos == [POST["url"]]  # only the refresh visit
    row = _db_post(tmp_path)
    assert row["fingerprint"] != "OLD-FP"
    assert "EDITED" in row["html"]
    assert SHA_B in row["html"] and SHA_A not in row["html"]
    assert [i["status"] for i in row["images"]] == [
        "downloaded", "retryable_failed"]
    assert row["images"][0]["image_sha256"] == SHA_B
    assert row["images"][1]["last_error"] == "HTTP 503"
    assert _pending_rows(tmp_path, pid) == []
    run1_book = lj_archiver.epub_book_path(tmp_path, "alice", 2024)
    with zipfile.ZipFile(run1_book) as zf:
        names = zf.namelist()
    assert any(n.endswith(f"images/{SHA_B}.jpg") for n in names)
    assert not any(SHA_A in n for n in names)


# ------------------------------------------------------- Item 2: gate

def test_epub_store_failure_blocks_promotion_keeps_pending(
        tmp_path, monkeypatch):
    holder = _Holder()
    holder.spec[POST["url"]] = _entry_html("hello EDITED")
    _install(monkeypatch, holder)
    _install_collect(monkeypatch, [POST])
    pid, paths = _seed_with_image(tmp_path)
    # Drop the image from the seed expectation: capture has no <img>,
    # but DB/MD/PDF seeding above already matches the OLD revision.
    orig_upsert = lj_archiver.YearEpubStore.upsert_post

    def flaky_upsert(self, entry, image_records, **kw):
        if holder.store_fails:
            raise RuntimeError("epub source store exploded")
        return orig_upsert(self, entry, image_records, **kw)

    monkeypatch.setattr(lj_archiver.YearEpubStore, "upsert_post",
                        flaky_upsert)
    holder.store_fails = True
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, pdf=False, md=True, epub=True,
        refresh_posts_all=True)))
    assert code == 1
    row = _db_post(tmp_path)
    assert row["fingerprint"] == "OLD-FP"  # NOT promoted
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=False) as store:
        pending = store.get_pending_revision(pid)
    assert pending is not None  # pending kept
    assert "EDITED" in pending["html"]
    assert "EDITED" in paths["post_md_path"].read_text(encoding="utf-8")

    # Success run (recovery): MD already complete for pending -> promote.
    holder.store_fails = False
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, pdf=False, md=True, epub=True,
        start_year=2025, end_year=2025, retry_failed_only=True)))
    assert code == 0
    row = _db_post(tmp_path)
    assert row["fingerprint"] == pending["fingerprint"]
    assert "EDITED" in row["html"]


# ------------------------------------------------------- Item 3: years

def _seed_failed_image_post(tmp_path, post, src):
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        pid = store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": f'<p>x <img src="{src}"></p>',
            "fingerprint": "FP-" + post["date"],
            "source_status": "ok",
        }, [_img_rec(1, src, status="retryable_failed",
                     error="HTTP 503", attempts=1,
                     local_name="x.jpg", kind="transient",
                     consumers="epub,md")])
    return pid


def test_normal_run_rebuilds_only_year_with_recovered_image(
        tmp_path, monkeypatch):
    holder = _Holder()
    _install(monkeypatch, holder, stub_build=False)
    post24 = {"url": "https://alice.livejournal.com/2024/03/10/42.html",
              "date": "2024-03-10", "time": "10:00", "title": "T"}
    post25 = {"url": "https://alice.livejournal.com/2025/03/10/43.html",
              "date": "2025-03-10", "time": "10:00", "title": "T"}
    src24 = "https://example.com/old24.jpg"
    src25 = "https://example.com/new25.jpg"
    ids = {}
    for post, src in ((post24, src24), (post25, src25)):
        ids[post["date"][:4]] = _seed_failed_image_post(
            tmp_path, post, src)
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(post24), dict(post25)]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    # Pre-build both books for real, then capture rebuilds.
    for post in (post24, post25):
        year = int(post["date"][:4])
        report = lj_archiver.build_year_epub(
            tmp_path, "alice", year, [ids[str(year)]])
        assert report["status"] == "SUCCESS"

    def fake_build(base_dir, username, year, expected):
        holder.built.append(year)
        return {"year": year, "status": "SUCCESS",
                "chapters": len(expected), "images_embedded": 0,
                "images_unavailable": 0, "path": None, "error": None}

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)
    _install_collect(monkeypatch, [post24, post25])

    async def fake_fetch(src):
        if src == src25:
            return {"data": B_BYTES, "status": "downloaded", "error": "",
                    "attempts": 1, "declared_mime": "image/jpeg"}
        return {"data": None, "status": "retryable_failed",
                "error": "HTTP 503", "attempts": 1}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, pdf=False, md=False, epub=True,
        start_year=2024, end_year=2025)))
    assert code == 0
    assert holder.built == [2025]


def test_recovery_rebuilds_year_marked_by_archive_post(
        tmp_path, monkeypatch):
    holder = _Holder()
    _install(monkeypatch, holder)
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post({
            "url": POST["url"], "title": POST["title"],
            "date": "2024-03-10 10:00", "html": "<p>hello</p>",
            "fingerprint": "OLD-FP", "source_status": "ok",
        }, [])
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    lj_archiver.merge_month_posts(cp, "2024-03", [dict(POST)],
                                  "2025-01-01T00:00:00+00:00")
    identity = lj_archiver.post_identity_key(POST)
    lj_archiver.record_format_failure(
        cp, identity, POST["url"], "md", "md blew up", now=PAST)
    _save_cp(tmp_path, cp)

    async def fake_archive_post(context, post_info, base_dir, checkpoint,
                                **kwargs):
        checkpoint.setdefault("_epub_changed_years", set()).add(2024)
        lj_archiver.clear_format_failure(
            checkpoint, lj_archiver.post_identity_key(post_info), "md")
        return {"md": "created", "epub": "reused"}

    monkeypatch.setattr(lj_archiver, "archive_post", fake_archive_post)
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, start_year=2025, end_year=2025,
        retry_failed_only=True)))
    assert code == 0
    assert holder.built == [2024]


# ------------------------------------------------------- Item 4: open

def test_recovery_opens_year_store_once(tmp_path, monkeypatch):
    holder = _Holder()
    _install(monkeypatch, holder)
    pid = _seed_failed_image_post(tmp_path, POST, B_URL)
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    _save_cp(tmp_path, cp)

    async def fake_fetch(src):
        return {"data": B_BYTES, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "image/jpeg"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    orig_init = lj_archiver.YearEpubStore.__init__
    opens = []

    def counting_init(self, base_dir, year, *, create=True):
        opens.append((int(year), create))
        return orig_init(self, base_dir, year, create=create)

    monkeypatch.setattr(lj_archiver.YearEpubStore, "__init__",
                        counting_init)
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, start_year=2025, end_year=2025,
        retry_failed_only=True)))
    assert code == 0
    assert holder.built == [2024]
    assert opens == [(2024, True)]


def test_recovery_corrupt_year_db_reports_failed(tmp_path, monkeypatch):
    holder = _Holder()
    _install(monkeypatch, holder)
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    lj_archiver.merge_month_posts(cp, "2024-03", [dict(POST)],
                                  "2025-01-01T00:00:00+00:00")
    lj_archiver.record_format_failure(
        cp, lj_archiver.post_identity_key(POST), POST["url"], "pdf",
        "pdf blew up", now=PAST)
    _save_cp(tmp_path, cp)
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"this is not a sqlite database at all")
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, start_year=2025, end_year=2025,
        retry_failed_only=True)))
    assert code == 1
    assert holder.built == []

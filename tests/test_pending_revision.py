"""G2: pending source revisions on partial refresh failure.

A refresh-changed capture whose generation partially fails is stored
as a PENDING revision (main html/fingerprint untouched); formats are
regenerated from it locally by --retry-failed-only and the pending
revision promotes only when every enabled format is complete for the
pending fingerprint. All offline via fake browser pages.
"""
import argparse
import asyncio
import hashlib
import json
import sqlite3

from bs4 import BeautifulSoup

import lj_archiver

SENTINEL = "2000-01-01T00:00:00+00:00"
PAST = "2020-01-01T00:00:00+00:00"
OLD_PDF = b"%PDF-1.4\n%OLD\n<</Type /Page>>\n%%EOF"
POST = {
    "url": "https://alice.livejournal.com/2024/03/10/42.html",
    "date": "2024-03-10", "time": "10:00", "title": "T",
}


def _entry_html(text):
    return f'<html><body><div class="entry-text">{text}</div></body></html>'


def _capture_fp(post, page_html):
    soup = BeautifulSoup(page_html, "html.parser")
    entry = soup.select_one("div.entry-text")
    return lj_archiver.calculate_content_fingerprint({
        "html": str(entry), "comments": "", "title": post["title"],
        "date": post["date"], "time": post["time"], "tags": "",
        "security": "", "images": [],
    })


OLD_FP = _capture_fp(POST, _entry_html("hello"))
NEW_FP = _capture_fp(POST, _entry_html("hello EDITED"))
NEW_HTML = '<div class="entry-text">hello EDITED</div>'


# ------------------------------------------------------------------ fakes

class _Holder:
    def __init__(self):
        self.spec = {}
        self.pages = []
        self.gotos = []
        self.set_contents = []
        self.pdf_calls = 0
        self.pdf_failures = 0
        self.built = []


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
        self.holder.pdf_calls += 1
        if self.holder.pdf_failures > 0:
            self.holder.pdf_failures -= 1
            raise RuntimeError("pdf commit failed")
        digest = hashlib.sha256(
            self._html.encode("utf-8")).hexdigest()[:16]
        Path_bytes = (
            f"%PDF-1.4\n%{digest}\n<</Type /Page>>\n%%EOF".encode())
        if path:
            from pathlib import Path
            Path(path).write_bytes(Path_bytes)

    async def close(self):
        pass


def _install(monkeypatch, holder):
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

    def fake_build(base_dir, username, year, expected):
        holder.built.append(year)
        return {"year": year, "status": "SUCCESS",
                "chapters": len(expected), "images_embedded": 0,
                "images_unavailable": 0, "path": None, "error": None}

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)


def _install_collect(monkeypatch):
    async def fake_collect(page, base_url, checkpoint, cpath, username,
                           start_year, end_year, **kwargs):
        return [dict(POST)]

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)


def _reset(holder):
    holder.gotos.clear()
    holder.set_contents.clear()
    holder.pages.clear()
    holder.built.clear()
    holder.pdf_calls = 0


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


def _paths(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(POST)]
    return lj_archiver._post_paths(tmp_path, POST, cp)


def _seed(tmp_path):
    """Fully archived OLD revision: DB row + PDF/MD + OLD manifest."""
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post({
            "url": POST["url"], "title": POST["title"],
            "date": "2024-03-10 10:00",
            "html": '<div class="entry-text">hello</div>',
            "fingerprint": OLD_FP, "last_checked_at": SENTINEL,
            "source_status": "ok",
        }, [])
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
        lj_archiver._sha256_file(paths["post_pdf_path"]), OLD_FP, PAST)
    lj_archiver.record_artifact(
        cp, identity, "md",
        lj_archiver._sha256_file(paths["post_md_path"]), OLD_FP, PAST)
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    return paths


def _load_cp(tmp_path):
    return json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))


def _save_cp(tmp_path, cp):
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")


def _db_row(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as store:
        return store.get_post(POST["url"])


def _pending(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as store:
        pid = lj_archiver.epub_entry_id(
            POST["url"], POST["title"], "2024-03-10 10:00")
        return store.get_pending_revision(pid)


def _log_text(tmp_path):
    log_dir = tmp_path / "logs"
    if not log_dir.is_dir():
        return ""
    return "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in sorted(log_dir.glob("*.log")))


# --------------------------------------------------------------- store units

def test_pending_store_roundtrip(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T", "date": "2024-03-10 10:00",
            "html": "<p>main</p>", "fingerprint": OLD_FP,
        }, [])
        assert store.get_pending_revision(pid) is None
        assert store.upsert_pending_revision(
            pid, "<p>pending</p>", NEW_FP, PAST) is True
        got = store.get_pending_revision(pid)
        # G4: the pending dict now also carries comments_status
        # (None when the caller stored no status).
        assert got == {"html": "<p>pending</p>", "fingerprint": NEW_FP,
                       "captured_at": PAST, "comments_status": None}
        listed = store.pending_revision_posts()
        assert listed == [{"id": pid, "url": POST["url"], "year": 2024,
                           "title": "T", "date": "2024-03-10 10:00"}]
        assert store.promote_pending_revision(
            pid, checked_at="2024-04-01T00:00:00+00:00") is True
        assert store.get_pending_revision(pid) is None
        assert store.pending_revision_posts() == []
        row = store.get_post(pid)
        assert row["html"] == "<p>pending</p>"
        assert row["fingerprint"] == NEW_FP
        assert row["pending_html"] is None
        assert row["pending_fingerprint"] is None
        assert row["last_checked_at"] == "2024-04-01T00:00:00+00:00"
        ok, reason = store.verify_post(pid)
        assert ok, reason
        # clear path + missing-row behaviour
        store.upsert_pending_revision(pid, "<p>p2</p>", OLD_FP, PAST)
        assert store.clear_pending_revision(pid) is True
        assert store.get_pending_revision(pid) is None
        assert store.upsert_pending_revision(
            "no-such-id", "<p>x</p>", NEW_FP, PAST) is False
        assert store.get_pending_revision("no-such-id") is None


_V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE posts (
    id TEXT PRIMARY KEY, url TEXT, year INTEGER NOT NULL,
    title TEXT NOT NULL, date TEXT NOT NULL, html TEXT NOT NULL,
    content_sha256 TEXT NOT NULL, captured_at TEXT NOT NULL);
CREATE TABLE images (
    sha256 TEXT PRIMARY KEY, relative_path TEXT NOT NULL,
    mime_type TEXT NOT NULL, size_bytes INTEGER NOT NULL);
CREATE TABLE post_images (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, source_url TEXT NOT NULL,
    image_sha256 TEXT REFERENCES images(sha256), status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
    PRIMARY KEY (post_id, ordinal));
"""


def test_pending_columns_added_by_v1_migration(tmp_path):
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(_V1_SCHEMA)
    conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    conn.execute(
        "INSERT INTO posts VALUES ('abc', ?, 2024, 'T',"
        " '2024-03-10 10:00', '<p>hi</p>', ?, '2024-03-11T00:00:00Z')",
        (POST["url"],
         hashlib.sha256(b"<p>hi</p>").hexdigest()))
    conn.commit()
    conn.close()

    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(posts)")}
    assert {"pending_html", "pending_fingerprint",
            "pending_captured_at"} <= cols
    ver = store._conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()[0]
    assert ver == "2"  # same precedent as comment_count
    assert store.get_pending_revision("abc") is None
    assert store.pending_revision_posts() == []
    store.close()


# ------------------------------------------------------------- assess units

def test_assess_with_pending_fingerprint(tmp_path):
    paths = _seed(tmp_path)
    identity = lj_archiver.post_identity_key(POST)
    new_sha = lj_archiver._sha256_file(paths["post_md_path"])
    manifest = {
        "pdf": {"sha256": lj_archiver._sha256_file(paths["post_pdf_path"]),
                "source_fingerprint": OLD_FP},  # stale for pending
        "md": {"sha256": new_sha, "source_fingerprint": NEW_FP},
    }
    cp = _load_cp(tmp_path)
    assessed = lj_archiver.assess_post_outputs(
        tmp_path, POST, cp, pdf=True, md=True, epub=False, warc=False,
        pdfa=False, manifest=manifest, pending_fingerprint=NEW_FP)
    assert assessed == {"pdf": False, "md": True}
    # Without pending: both count complete (hashes match their entries).
    plain = lj_archiver.assess_post_outputs(
        tmp_path, POST, cp, pdf=True, md=True, epub=False, warc=False,
        pdfa=False, manifest=manifest)
    assert plain == {"pdf": True, "md": True}
    # A format with NO manifest entry is missing while pending exists.
    no_entry = lj_archiver.assess_post_outputs(
        tmp_path, POST, cp, pdf=True, md=False, epub=False, warc=False,
        pdfa=False, manifest={}, pending_fingerprint=NEW_FP)
    assert no_entry == {"pdf": False}
    assert identity  # identity used for manifest seeding above


def test_epub_build_excludes_pending_html(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post({
            "url": POST["url"], "title": "T", "date": "2024-03-10 10:00",
            "html": "<p>MAINONLY</p>", "fingerprint": OLD_FP,
        }, [])
        store.upsert_pending_revision(
            pid, "<p>PENDINGONLY</p>", NEW_FP, PAST)
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS"
    import zipfile
    book = lj_archiver.epub_book_path(tmp_path, "alice", 2024)
    with zipfile.ZipFile(book) as zf:
        text = "\n".join(
            zf.read(name).decode("utf-8", errors="ignore")
            for name in zf.namelist())
    assert "MAINONLY" in text
    assert "PENDINGONLY" not in text


# ------------------------------------------------------- Test B acceptace

def test_refresh_partial_failure_then_local_recovery_promotes(
        tmp_path, monkeypatch):
    holder = _Holder()
    holder.spec[POST["url"]] = _entry_html("hello EDITED")
    _install(monkeypatch, holder)
    _install_collect(monkeypatch)
    paths = _seed(tmp_path)

    # Run 1: refresh-changed; PDF commit fails once, MD succeeds.
    holder.pdf_failures = 1
    code = asyncio.run(lj_archiver.run(
        _args(tmp_path, refresh_posts_all=True)))
    assert code == 1
    row = _db_row(tmp_path)
    assert row["fingerprint"] == OLD_FP  # main not advanced
    assert "EDITED" not in row["html"]
    pending = _pending(tmp_path)
    assert pending is not None
    assert pending["fingerprint"] == NEW_FP
    assert "EDITED" in pending["html"]
    assert "EDITED" in paths["post_md_path"].read_text(encoding="utf-8")
    assert paths["post_pdf_path"].read_bytes() == OLD_PDF  # preserved
    saved = _load_cp(tmp_path)
    identity = lj_archiver.post_identity_key(POST)
    assert "pdf" in saved["post_failures"][identity]["formats"]

    # Run 2: recovery; year range excludes 2024, still promotes locally.
    _reset(holder)

    def explode(*a, **k):
        raise AssertionError("calendar must not run in recovery")

    monkeypatch.setattr(lj_archiver, "collect_due_months", explode)
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, start_year=2025, end_year=2025,
        retry_failed_only=True)))
    assert code == 0
    assert holder.gotos == []  # zero LJ navigation
    assert POST["url"] not in holder.gotos
    assert any("EDITED" in c for c in holder.set_contents)
    assert paths["post_pdf_path"].read_bytes() != OLD_PDF
    assert paths["post_pdf_path"].read_bytes().startswith(b"%PDF-")
    row = _db_row(tmp_path)
    assert row["fingerprint"] == NEW_FP  # promoted
    assert "EDITED" in row["html"]
    assert _pending(tmp_path) is None
    saved = _load_cp(tmp_path)
    assert saved.get("post_failures") in (None, {})
    assert "Pending revisions promoted: 1" in _log_text(tmp_path)
    assert 2024 in holder.built

    # Run 3: normal run including 2024 never reopens the post.
    _reset(holder)
    _install_collect(monkeypatch)
    code = asyncio.run(lj_archiver.run(_args(tmp_path)))
    assert code == 0
    assert holder.gotos == []


def test_refresh_success_clears_existing_pending(tmp_path, monkeypatch):
    holder = _Holder()
    holder.spec[POST["url"]] = _entry_html("hello EDITED")
    _install(monkeypatch, holder)
    _install_collect(monkeypatch)
    _seed(tmp_path)
    pid = lj_archiver.epub_entry_id(
        POST["url"], POST["title"], "2024-03-10 10:00")
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_pending_revision(pid, NEW_HTML, NEW_FP, PAST)

    code = asyncio.run(lj_archiver.run(
        _args(tmp_path, refresh_posts_all=True)))
    assert code == 0
    row = _db_row(tmp_path)
    assert row["fingerprint"] == NEW_FP
    assert _pending(tmp_path) is None


def test_recovery_pending_regenerates_md_and_warc_locally(
        tmp_path, monkeypatch):
    holder = _Holder()
    _install(monkeypatch, holder)
    paths = _seed(tmp_path)
    pid = lj_archiver.epub_entry_id(
        POST["url"], POST["title"], "2024-03-10 10:00")
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_pending_revision(pid, NEW_HTML, NEW_FP, PAST)
    cp = _load_cp(tmp_path)
    identity = lj_archiver.post_identity_key(POST)
    # PDF already complete for the pending fingerprint; MD/WARC not.
    cp["artifacts"][identity]["pdf"]["source_fingerprint"] = NEW_FP
    lj_archiver.record_format_failure(
        cp, identity, POST["url"], "md", "md blew up", now=PAST)
    lj_archiver.record_format_failure(
        cp, identity, POST["url"], "warc", "warc blew up", now=PAST)
    _save_cp(tmp_path, cp)

    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, warc=True, retry_failed_only=True,
        start_year=2025, end_year=2025)))
    assert code == 0
    assert holder.gotos == []
    assert "EDITED" in paths["post_md_path"].read_text(encoding="utf-8")
    assert paths["post_pdf_path"].read_bytes() == OLD_PDF  # untouched
    warc_text = paths["warc_path"].read_bytes().decode(
        "utf-8", errors="ignore")
    assert "EDITED" in warc_text
    row = _db_row(tmp_path)
    assert row["fingerprint"] == NEW_FP
    assert _pending(tmp_path) is None
    assert _load_cp(tmp_path).get("post_failures") in (None, {})
    assert "Pending revisions promoted: 1" in _log_text(tmp_path)

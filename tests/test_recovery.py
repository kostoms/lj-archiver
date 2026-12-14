"""F3: archive-wide failure recovery (--retry-failed-only) + image ledger.

All offline: browser/pages/images are fakes, calendar collection is
monkeypatched to explode where it must never run.
"""
import argparse
import asyncio
import hashlib
import json
import sqlite3

import lj_archiver

PAST = "2020-01-01T00:00:00+00:00"


# ---------------------------------------------------------------- fakes

class FakePage:
    def __init__(self, html=None, pdf_raises=False):
        self._html = html or (
            '<html><body><div class="entry-text">hello</div></body></html>')
        self._pdf_raises = pdf_raises
        self.goto_calls = []
        self.set_content_calls = []
        self.pdf_calls = []
        self.closed = False
        self.url = ""

    async def goto(self, url, **kwargs):
        self.goto_calls.append(url)
        self.url = url
        return None

    async def content(self):
        return self._html

    async def set_content(self, html):
        self.set_content_calls.append(html)

    async def wait_for_timeout(self, ms):
        pass

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        if self._pdf_raises:
            raise RuntimeError("pdf failed")
        if path:
            from pathlib import Path
            Path(path).write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    async def close(self):
        self.closed = True


class _Holder:
    def __init__(self, page_factory=None):
        self.pages = []
        self.launches = 0
        self.logins = 0
        self._factory = page_factory or FakePage

    def all_gotos(self):
        out = []
        for page in self.pages:
            out.extend(page.goto_calls)
        return out

    def all_pdf_calls(self):
        out = []
        for page in self.pages:
            out.extend(page.pdf_calls)
        return out


def _install_browser(monkeypatch, holder):
    class FakeContext:
        def __init__(self):
            self.routes = []
            self.websocket_routes = []

        async def route(self, pattern, handler):
            self.routes.append((pattern, handler))

        async def route_web_socket(self, pattern, handler):
            self.websocket_routes.append((pattern, handler))

        async def new_page(self):
            page = holder._factory()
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
            holder.launches += 1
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
        holder.logins += 1
        return True

    monkeypatch.setattr(lj_archiver, "login", fake_login)
    return holder


def _run_log_text(tmp_path):
    """run() reconfigures logging; its file handler lands in logs/."""
    parts = []
    for path in sorted((tmp_path / "logs").glob("archiver_*.log")):
        parts.append(path.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


def _make_args(tmp_path, **over):
    args = argparse.Namespace(
        output=str(tmp_path),
        verbose=False,
        start_year=2025,
        end_year=2025,
        pdf=True,
        md=True,
        epub=True,
        warc=True,
        pdfa=False,
        read_only=False,
        headless=True,
        username="alice",
        password="secret",
        refresh_months=2,
        rescan=None,
        retry_failed_only=True,
        retry_permanent=False,
        strict=False,
    )
    for key, value in over.items():
        setattr(args, key, value)
    return args


def _post(url, date, time="10:00", title="T"):
    return {"url": url, "date": date, "time": time, "title": title}


def _seed_checkpoint(tmp_path, posts, failures=()):
    """failures: (post_info, fmt, error, kind) tuples, recorded due."""
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(p) for p in posts]
    for post in posts:
        lj_archiver.merge_month_posts(
            cp, str(post["date"])[:7], [dict(post)],
            "2025-01-01T00:00:00+00:00")
    for post_info, fmt, error, kind in failures:
        lj_archiver.record_format_failure(
            cp, lj_archiver.post_identity_key(post_info),
            post_info["url"], fmt, error, kind=kind, now=PAST)
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    return cp


def _saved_checkpoint(tmp_path):
    return json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))


def _img_rec(ordinal, url, status="downloaded", data=b"IMG",
             local_name="", alt="", kind=None, next_retry_at=None,
             consumers=None, error="", attempts=1):
    rec = {"ordinal": ordinal, "source_url": url, "local_name": local_name,
           "status": status, "data": data, "error": error,
           "attempts": attempts, "alt_text": alt, "kind": kind,
           "next_retry_at": next_retry_at}
    if consumers is not None:
        rec["consumers"] = consumers
    return rec


def _seed_db(tmp_path, year, post_info, html, images=(),
             source_status=None):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    pid = store.upsert_post(
        {"url": post_info["url"], "title": post_info["title"],
         "date": f"{post_info['date']} {post_info['time']}",
         "html": html},
        list(images))
    if source_status:
        store.set_source_status(pid, source_status)
    store.close()
    return pid


def _fetch_stub(monkeypatch, calls, data=b"\xff\xd8\xff\xe0RECOVERED"):
    async def fake_fetch(src):
        calls.append(src)
        return {"data": data, "status": "downloaded", "error": "",
                "attempts": 1}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)


def _build_stub(monkeypatch, built):
    def fake_build(base_dir, username, year, expected):
        built.append(year)
        return {"year": year, "status": "SUCCESS",
                "chapters": len(expected), "images_embedded": 0,
                "images_unavailable": 0, "path": None, "error": None}

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)


def _explode_collect(*args, **kwargs):
    raise AssertionError("calendar collection must not run in recovery")


# ---------------------------------------------------------------- schema

_V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE posts (
    id TEXT PRIMARY KEY, url TEXT, year INTEGER NOT NULL,
    title TEXT NOT NULL, date TEXT NOT NULL, html TEXT NOT NULL,
    content_sha256 TEXT NOT NULL, captured_at TEXT NOT NULL
);
CREATE TABLE images (
    sha256 TEXT PRIMARY KEY, relative_path TEXT NOT NULL,
    mime_type TEXT NOT NULL, size_bytes INTEGER NOT NULL
);
CREATE TABLE post_images (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, source_url TEXT NOT NULL,
    image_sha256 TEXT REFERENCES images(sha256), status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
    PRIMARY KEY (post_id, ordinal)
);
"""


def test_schema_v1_migration_adds_columns_and_version2(tmp_path):
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(_V1_SCHEMA)
    conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    html_text = "<p>hi</p>"
    digest = hashlib.sha256(html_text.encode()).hexdigest()
    conn.execute(
        "INSERT INTO posts VALUES ('abc', ?, 2024, 'T',"
        " '2024-01-01 10:00', ?, ?, '2024-01-02T00:00:00Z')",
        ("https://alice.livejournal.com/2024/01/01/1.html",
         html_text, digest))
    conn.execute(
        "INSERT INTO post_images VALUES ('abc', 1,"
        " 'https://example.com/a.jpg', NULL, 'retryable_failed', 3,"
        " 'HTTP 503')")
    conn.commit()
    conn.close()

    assert lj_archiver.EPUB_SUPPORTED_SCHEMA_VERSIONS == {"1", "2"}
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
    posts_cols = {r[1] for r in
                  store._conn.execute("PRAGMA table_info(posts)")}
    assert {"fingerprint", "last_checked_at", "source_status",
            "comment_count"} <= posts_cols
    imgs_cols = {r[1] for r in
                 store._conn.execute("PRAGMA table_info(post_images)")}
    assert {"alt_text", "consumers", "next_retry_at",
            "kind"} <= imgs_cols
    ver = store._conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()[0]
    assert ver == "2"
    post = store.get_post("abc")
    assert post["title"] == "T"
    assert post["images"][0]["status"] == "retryable_failed"
    # Legacy retryable row (kind NULL) is due for retry.
    pending = store.pending_image_retries()
    assert [p["ordinal"] for p in pending] == [1]
    store.close()

    # v2 DB reads fine with create=False.
    store = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    assert store.missing is False
    assert store.get_post("abc")["title"] == "T"
    store.close()


def test_md_only_archive_post_records_image_ledger(tmp_path, monkeypatch):
    _fetch_stub(monkeypatch, [], data=b"\xff\xd8\xff\xe0IMG-BYTES")

    class Ctx:
        def __init__(self):
            self.pages = []

        async def new_page(self):
            page = FakePage(
                html='<html><body><div class="entry-text">hi '
                     '<img src="https://example.com/a.jpg" '
                     'alt="My Alt"></div></body></html>')
            self.pages.append(page)
            return page

    class Bar:
        def set_description(self, *a, **k):
            pass

    cp = lj_archiver._empty_checkpoint()
    info = _post("https://alice.livejournal.com/2024/03/02/7.html",
                 "2024-03-02")
    cp["posts"] = [dict(info)]
    result = asyncio.run(lj_archiver.archive_post(
        Ctx(), dict(info), tmp_path, cp, pdf=False, md=True, epub=False,
        warc=False, pdfa=False, read_only=False, pbar=Bar()))
    assert lj_archiver._post_fully_archived(result)
    db = lj_archiver.epub_db_path(tmp_path, 2024)
    assert db.exists()  # MD-only runs still create the yearly ledger DB
    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as store:
        loaded = store.get_post(info["url"])
    assert loaded["images"][0]["status"] == "downloaded"
    assert loaded["images"][0]["consumers"] == "md"
    assert loaded["images"][0]["alt_text"] == "My Alt"


# ------------------------------------------------------------- T16 / T17

def test_recovery_across_years_ignores_range(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    posts, failures = [], []
    # Distinct numeric IDs per year: LJ IDs are unique per journal, so
    # the second year's post must not reuse ID 1.
    for idx, year in enumerate((2024, 2025)):
        info = _post(
            f"https://alice.livejournal.com/{year}/06/01/{idx + 1}.html",
            f"{year}-06-01")
        posts.append(info)
        failures.append((info, "pdf", "pdf blew up", "transient"))
        _seed_db(tmp_path, year, info, "<p>stored html</p>")
    _seed_checkpoint(tmp_path, posts, failures)
    fetch_calls = []
    _fetch_stub(monkeypatch, fetch_calls)
    built = []
    _build_stub(monkeypatch, built)
    args = _make_args(tmp_path, start_year=2025, end_year=2025)
    code = asyncio.run(lj_archiver.run(args))
    assert code == 0
    assert built == []
    assert fetch_calls == []
    for year in (2024, 2025):
        pdfs = list((tmp_path / "pdf" / str(year)).glob("*.pdf"))
        assert len(pdfs) == 1
        assert pdfs[0].read_bytes().startswith(b"%PDF-")
    saved = _saved_checkpoint(tmp_path)
    assert saved["post_failures"] == {}
    text = _run_log_text(tmp_path)
    assert "Posts pending: 2" in text
    assert "Posts recovered: 2" in text
    assert "Calendar pages fetched: 0" in text


def test_recovery_pdf_from_html_no_lj_navigation(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/01/01/9.html",
                 "2024-01-01")
    _seed_db(tmp_path, 2024, info, "<div>unique stored html</div>")
    _seed_checkpoint(tmp_path, [info],
                     [(info, "pdf", "boom", "transient")])
    _build_stub(monkeypatch, [])
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert holder.launches >= 1
    assert info["url"] not in holder.all_gotos()
    assert holder.all_gotos() == []
    contents = [c for page in holder.pages
                for c in page.set_content_calls]
    assert any("unique stored html" in c for c in contents)
    pdfs = list((tmp_path / "pdf" / "2024").glob("*.pdf"))
    assert len(pdfs) == 1
    assert pdfs[0].read_bytes().startswith(b"%PDF-")
    assert _saved_checkpoint(tmp_path)["post_failures"] == {}


# ------------------------------------------------------------------- T18

def test_recovery_permanent_image_gated_by_flag(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/02/02/3.html",
                 "2024-02-02")
    pid = _seed_db(
        tmp_path, 2024, info,
        '<p>hi <img src="https://example.com/gone.jpg"></p>',
        images=[_img_rec(1, "https://example.com/gone.jpg",
                         status="unavailable", data=None,
                         error="HTTP 404", attempts=1, kind="permanent",
                         consumers="epub")])
    _seed_checkpoint(tmp_path, [info])
    calls = []
    _fetch_stub(monkeypatch, calls)
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0  # permanent excluded from the exit-code rule
    assert calls == []
    run_logs = _run_log_text(tmp_path)
    assert info["url"] in run_logs
    assert "still failed" in run_logs

    calls.clear()
    built.clear()
    code = asyncio.run(lj_archiver.run(
        _make_args(tmp_path, retry_permanent=True)))
    assert code == 0
    assert calls == ["https://example.com/gone.jpg"]
    assert built == [2024]
    with lj_archiver.YearEpubStore(
            tmp_path, 2024, create=False) as store:
        row = store.get_post(pid)["images"][0]
    assert row["status"] == "downloaded"


# ------------------------------------------------------------------- T19

def test_recovery_zero_calendar_requests(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/04/04/4.html",
                 "2024-04-04")
    _seed_db(
        tmp_path, 2024, info,
        '<p>x <img src="https://example.com/a.jpg"></p>',
        images=[_img_rec(1, "https://example.com/a.jpg",
                         status="retryable_failed", data=None,
                         error="HTTP 503", attempts=3, kind="transient",
                         consumers="epub")])
    _seed_checkpoint(tmp_path, [info])
    monkeypatch.setattr(lj_archiver, "collect_due_months",
                        _explode_collect)
    calls = []
    _fetch_stub(monkeypatch, calls)
    _build_stub(monkeypatch, [])
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert holder.launches == 0  # image-only recovery needs no browser
    assert holder.all_gotos() == []
    assert calls == ["https://example.com/a.jpg"]


# ------------------------------------------------------------------- T20

def test_recovery_md_image_rewrites_markdown(tmp_path, monkeypatch):
    _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/03/02/7.html",
                 "2024-03-02")
    src = "https://example.com/a.jpg"
    pid = _seed_db(
        tmp_path, 2024, info,
        f'<p>hi <img src="{src}" alt="My Alt"></p>',
        images=[_img_rec(1, src, status="retryable_failed", data=None,
                         local_name="2024-03-02-1.jpg", alt="My Alt",
                         error="HTTP 503", attempts=3, kind="transient",
                         consumers="md")])
    _seed_checkpoint(tmp_path, [info])
    base = lj_archiver.post_filename_base(
        info["url"], info["date"], info["time"], info["title"])
    md_path = tmp_path / "md" / "2024" / f"{base}.md"
    md_path.parent.mkdir(parents=True)
    (tmp_path / "md" / "2024" / base / "images").mkdir(parents=True)
    md_path.write_text(
        f"Hi there.\n\n![My Alt]({src})\n\nTail text.\n",
        encoding="utf-8")
    calls = []
    _fetch_stub(monkeypatch, calls, data=b"\x89PNG\r\n\x1a\nRECOVERED")
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert calls == [src]
    assert built == []  # md-only image: no EPUB rebuild
    content = md_path.read_text(encoding="utf-8")
    # H5/9.2 #4: fetched bytes are PNG (magic), so the MD copy
    # uses the canonical stored extension .png, not the .jpg URL.
    assert f"![My Alt](./{base}/images/2024-03-02-1.png)" in content
    assert src not in content
    assert "Hi there." in content and "Tail text." in content
    img = tmp_path / "md" / "2024" / base / "images" / "2024-03-02-1.png"
    assert img.read_bytes() == b"\x89PNG\r\n\x1a\nRECOVERED"
    with lj_archiver.YearEpubStore(
            tmp_path, 2024, create=False) as store:
        row = store.get_post(pid)["images"][0]
    assert row["status"] == "downloaded"


# ------------------------------------------------------------------- T21

def test_recovery_epub_rebuild_only_affected_year(tmp_path, monkeypatch):
    _install_browser(monkeypatch, _Holder())
    info24 = _post("https://alice.livejournal.com/2024/01/01/1.html",
                   "2024-01-01")
    info25 = _post("https://alice.livejournal.com/2025/01/01/2.html",
                   "2025-01-01")
    _seed_db(tmp_path, 2024, info24, "<p>old</p>")
    _seed_db(
        tmp_path, 2025, info25,
        '<p>new <img src="https://example.com/b.jpg"></p>',
        images=[_img_rec(1, "https://example.com/b.jpg",
                         status="retryable_failed", data=None,
                         error="HTTP 503", attempts=3, kind="transient",
                         consumers="epub")])
    _seed_checkpoint(tmp_path, [info24, info25])
    _fetch_stub(monkeypatch, [])
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert built == [2025]


# ------------------------------------------------------------------- T22

def test_recovery_successful_media_not_refetched(tmp_path, monkeypatch):
    _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/05/05/5.html",
                 "2024-05-05")
    _seed_db(
        tmp_path, 2024, info,
        '<p><img src="./images/2024-05-05-1.jpg">'
        '<img src="https://example.com/bad.jpg"></p>',
        images=[
            _img_rec(1, "https://example.com/good.jpg",
                     local_name="2024-05-05-1.jpg", consumers="epub"),
            _img_rec(2, "https://example.com/bad.jpg",
                     status="retryable_failed", data=None,
                     error="HTTP 503", attempts=3, kind="transient",
                     consumers="epub"),
        ])
    _seed_checkpoint(tmp_path, [info])
    calls = []
    _fetch_stub(monkeypatch, calls)
    _build_stub(monkeypatch, [])
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert calls == ["https://example.com/bad.jpg"]


# -------------------------------------------------------------------- T15

def test_recovery_deleted_archived_post_not_reopened(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/07/07/7.html",
                 "2024-07-07")
    pid = _seed_db(tmp_path, 2024, info, "<p>complete</p>",
                   source_status="unavailable")
    base = lj_archiver.post_filename_base(
        info["url"], info["date"], info["time"], info["title"])
    pdf = tmp_path / "pdf" / "2024" / f"{base}.pdf"
    pdfa = tmp_path / "pdfa" / "2024" / f"{base}.pdf"
    for path in (pdf, pdfa):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    md_path = tmp_path / "md" / "2024" / f"{base}.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text("complete md\n", encoding="utf-8")
    (tmp_path / "md" / "2024" / base / "images").mkdir(parents=True)
    lj_archiver.write_warc(
        tmp_path / "warc" / "2024" / f"{base}.warc", info["url"],
        "<html><body>x</body></html>", "2024-07-07T10:00:00Z")
    _seed_checkpoint(tmp_path, [info],
                     [(info, "md", "HTTP 404", "permanent")])
    calls = []
    _fetch_stub(monkeypatch, calls)
    _build_stub(monkeypatch, [])
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert holder.all_gotos() == []
    assert calls == []
    assert pdf.read_bytes() == b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
    assert md_path.read_text(encoding="utf-8") == "complete md\n"
    with lj_archiver.YearEpubStore(
            tmp_path, 2024, create=False) as store:
        assert store.get_post(pid)["source_status"] == "unavailable"
    assert _saved_checkpoint(tmp_path)["post_failures"] == {}


# ------------------------------------------------------- source / strict

def test_recovery_md_format_failure_opens_post_once(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/08/08/8.html",
                 "2024-08-08")
    _seed_db(tmp_path, 2024, info, "<p>stored</p>")
    _seed_checkpoint(tmp_path, [info],
                     [(info, "md", "md blew up", "transient")])
    _build_stub(monkeypatch, [])
    args = _make_args(tmp_path, pdf=False, md=True, epub=False,
                      warc=False)
    code = asyncio.run(lj_archiver.run(args))
    assert code == 0
    assert holder.all_gotos() == [info["url"]]
    assert holder.logins == 1
    md_files = list((tmp_path / "md" / "2024").glob("*.md"))
    assert len(md_files) == 1
    assert _saved_checkpoint(tmp_path)["post_failures"] == {}


def test_recovery_strict_stops_at_first_failure(tmp_path, monkeypatch):
    holder = _install_browser(
        monkeypatch, _Holder(page_factory=lambda: FakePage(pdf_raises=True)))
    infos = [
        _post("https://alice.livejournal.com/2024/09/01/1.html",
              "2024-09-01"),
        _post("https://alice.livejournal.com/2024/09/02/2.html",
              "2024-09-02"),
    ]
    failures = [(info, "pdf", "boom", "transient") for info in infos]
    for info in infos:
        _seed_db(tmp_path, 2024, info, "<p>stored</p>")
    _seed_checkpoint(tmp_path, infos, failures)
    _build_stub(monkeypatch, [])
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path, strict=True)))
    assert code == 1
    assert len(holder.all_pdf_calls()) == 1  # second post never attempted


# -------------------------------------------------------------------- CLI

def test_recovery_cli_flags_defaults_env_and_help(monkeypatch):
    for var in ("LJ_RETRY_FAILED_ONLY", "LJ_RETRY_PERMANENT", "LJ_STRICT"):
        monkeypatch.delenv(var, raising=False)
    creds = ["--username", "u", "--password", "p"]
    args = lj_archiver.build_parser().parse_args(creds)
    assert args.retry_failed_only is False
    assert args.retry_permanent is False
    assert args.strict is False
    monkeypatch.setenv("LJ_RETRY_FAILED_ONLY", "1")
    monkeypatch.setenv("LJ_RETRY_PERMANENT", "1")
    monkeypatch.setenv("LJ_STRICT", "1")
    args = lj_archiver.build_parser().parse_args(creds)
    assert args.retry_failed_only is True
    assert args.retry_permanent is True
    assert args.strict is True
    args = lj_archiver.build_parser().parse_args(
        [*creds, "--no-strict", "--retry-failed-only"])
    assert args.strict is False
    assert args.retry_failed_only is True
    help_text = lj_archiver.build_parser().format_help()
    for name in ("LJ_RETRY_FAILED_ONLY", "LJ_RETRY_PERMANENT", "LJ_STRICT"):
        assert name in help_text


# ------------------------------------------------- blocked failures (M1)

def test_recovery_blocked_pdf_gated_by_retry_permanent(
        tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/10/01/1.html",
                 "2024-10-01")
    _seed_db(tmp_path, 2024, info, "<p>stored html</p>")
    _seed_checkpoint(tmp_path, [info],
                     [(info, "pdf", "HTTP 403 Forbidden", "blocked")])
    _build_stub(monkeypatch, [])

    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert list((tmp_path / "pdf" / "2024").glob("*.pdf")) == []
    assert holder.all_gotos() == []
    text = _run_log_text(tmp_path)
    assert "Posts still failed: 1" in text
    assert "kind=blocked" in text
    assert _saved_checkpoint(tmp_path)["post_failures"] != {}

    code = asyncio.run(lj_archiver.run(
        _make_args(tmp_path, retry_permanent=True)))
    assert code == 0
    pdfs = list((tmp_path / "pdf" / "2024").glob("*.pdf"))
    assert len(pdfs) == 1
    assert pdfs[0].read_bytes().startswith(b"%PDF-")
    assert _saved_checkpoint(tmp_path)["post_failures"] == {}


def test_recovery_blocked_image_gated_by_retry_permanent(
        tmp_path, monkeypatch):
    _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/11/01/1.html",
                 "2024-11-01")
    src = "https://example.com/blocked.jpg"
    pid = _seed_db(
        tmp_path, 2024, info,
        f'<p>hi <img src="{src}"></p>',
        images=[_img_rec(1, src, status="unavailable", data=None,
                         error="HTTP 403 Forbidden", attempts=1,
                         kind="blocked", consumers="epub")])
    _seed_checkpoint(tmp_path, [info])
    with lj_archiver.YearEpubStore(
            tmp_path, 2024, create=False) as store:
        assert store.pending_image_retries() == []
        pending = store.pending_image_retries(include_permanent=True)
    assert [r["ordinal"] for r in pending] == [1]

    calls = []
    _fetch_stub(monkeypatch, calls)
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert calls == []
    text = _run_log_text(tmp_path)
    assert "Posts still failed: 1" in text
    assert "EPUB images still failed: 1" in text
    assert "kind=blocked" in text

    code = asyncio.run(lj_archiver.run(
        _make_args(tmp_path, retry_permanent=True)))
    assert code == 0
    assert calls == [src]
    assert built == [2024]
    with lj_archiver.YearEpubStore(
            tmp_path, 2024, create=False) as store:
        row = store.get_post(pid)["images"][0]
    assert row["status"] == "downloaded"


def test_recovery_summary_says_successful_outputs_untouched(
        tmp_path, monkeypatch):
    _install_browser(monkeypatch, _Holder())
    info = _post("https://alice.livejournal.com/2024/12/01/1.html",
                 "2024-12-01")
    _seed_db(
        tmp_path, 2024, info,
        '<p>x <img src="https://example.com/a.jpg"></p>',
        images=[_img_rec(1, "https://example.com/a.jpg",
                         status="retryable_failed", data=None,
                         error="HTTP 503", attempts=3, kind="transient",
                         consumers="epub")])
    _seed_checkpoint(tmp_path, [info])
    _fetch_stub(monkeypatch, [])
    _build_stub(monkeypatch, [])
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    text = _run_log_text(tmp_path)
    assert "Calendar pages fetched: 0" in text
    assert "Successful outputs untouched: yes" in text

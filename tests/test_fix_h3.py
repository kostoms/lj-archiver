"""H3 (review 8.1): comment images through the embed pipeline,
page-extracted titles in the fingerprint, and image/PDF recovery
decoupled from source_gone. All offline with fake pages/fetches.
"""
import argparse
import asyncio
import json
import sqlite3
import zipfile
from pathlib import Path

from bs4 import BeautifulSoup

import lj_archiver

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-payload"
ENTRY_IMG = "https://example.com/entry.jpg"
COMMENT_IMG = "https://example.com/comment.jpg"
PAST = "2020-01-01T00:00:00+00:00"
POST_INFO = {
    "url": "https://alice.livejournal.com/2024/03/02/7.html",
    "date": "2024-03-02", "time": "10:00", "title": "Old Title",
}
TITLE_POST = dict(POST_INFO, title="Old Title")


def _page_html(entry_text="Entry body", comment_img=COMMENT_IMG,
               title=None, comment_attr="data-src"):
    title_html = (f'<h1 class="entry-title">{title}</h1>'
                  if title is not None else "")
    return (
        "<html><body>" + title_html
        + f'<div class="entry-text"><p>{entry_text}</p>'
          f'<img src="{ENTRY_IMG}" alt="Entry Alt"></div>'
        '<div class="comments-wrapper" id="comments"><div class="b-tree">'
        '<div class="b-comment" id="ljc_101"><div class="b-comment-text">'
        f'First comment <img {comment_attr}="{comment_img}"'
        ' alt="Comment Alt">'
        "</div></div></div></div></body></html>")


class _Resp:
    def __init__(self, status):
        self.status = status


class FakePage:
    def __init__(self, html=None, pdf_raises=False):
        self._html = html if html is not None else _page_html()
        self._pdf_raises = pdf_raises
        self.goto_calls = 0
        self.pdf_calls = []
        self.set_content_calls = []
        self.closed = False
        self.url = "about:blank"

    async def goto(self, url, **kwargs):
        self.goto_calls += 1
        self.url = url
        return None

    async def content(self):
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def evaluate(self, script):
        return 1000

    async def query_selector_all(self, selector):
        return []

    async def set_content(self, html):
        self.set_content_calls.append(html)
        self._html = html

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        if self._pdf_raises:
            raise RuntimeError("pdf failed")
        if path:
            Path(path).write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page_factory=None):
        self._page_factory = page_factory or FakePage
        self.pages = []

    async def new_page(self):
        page = self._page_factory()
        self.pages.append(page)
        return page


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


def _fetch_ok(calls):
    async def fake_fetch(src):
        calls.append(src)
        return {"data": JPEG, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": None}
    return fake_fetch


def _run_archive(ctx, cp, base_dir, post_info=None, **flags):
    kwargs = {"pdf": False, "md": False, "epub": False, "warc": False,
              "pdfa": False, "read_only": False}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        ctx, dict(post_info or POST_INFO), base_dir, cp,
        pbar=StubPBar(), **kwargs))


def _db_post(tmp_path, year=2024):
    with lj_archiver.YearEpubStore(tmp_path, year,
                                   create=False) as store:
        posts = store.list_posts()
        assert len(posts) == 1
        return store.get_post(posts[0]["id"])


def _md_path(tmp_path, cp, post_info=None):
    paths = lj_archiver._post_paths(tmp_path, post_info or POST_INFO, cp)
    return paths["post_md_path"], paths["filename_base"]


def _title_from_md(md_text):
    line = next(x for x in md_text.splitlines()
                if x.startswith("title: "))
    return json.loads(line[len("title: "):])


# ------------------------------------------------------------ item 1

def test_comment_image_embedded_ledger_md_epub(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(lj_archiver, "_fetch_image", _fetch_ok(calls))
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext()
    result = _run_archive(ctx, cp, tmp_path, md=True, epub=True)
    assert lj_archiver._post_fully_archived(result)

    # Both fetched once, in combined document order.
    assert calls == [ENTRY_IMG, COMMENT_IMG]

    loaded = _db_post(tmp_path)
    assert [r["ordinal"] for r in loaded["images"]] == [1, 2]
    assert loaded["images"][0]["source_url"] == ENTRY_IMG
    assert loaded["images"][1]["source_url"] == COMMENT_IMG
    assert loaded["images"][1]["alt_text"] == "Comment Alt"
    assert all(r["status"] == "downloaded" for r in loaded["images"])

    md_path, base = _md_path(tmp_path, cp)
    md_text = md_path.read_text(encoding="utf-8")
    assert f"./{base}/images/2024-03-02-1.jpg" in md_text
    assert f"./{base}/images/2024-03-02-2.jpg" in md_text
    assert COMMENT_IMG not in md_text
    assert ENTRY_IMG not in md_text

    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [loaded["id"]])
    assert report["status"] == "SUCCESS"
    with zipfile.ZipFile(report["path"]) as zf:
        names = set(zf.namelist())
        chapter_name = next(n for n in zf.namelist()
                            if n.endswith(f"{loaded['id']}.xhtml"))
        chapter = zf.read(chapter_name).decode("utf-8")
    srcs = [img.get("src") for img in
            BeautifulSoup(chapter, "html.parser").find_all("img")]
    assert len(srcs) == 2
    for src in srcs:
        # Chapter is under EPUB/, so srcs resolve as EPUB/<src>.
        assert src in names or f"EPUB/{src}" in names


def test_fingerprint_images_include_comment_candidates(
        tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(lj_archiver, "_fetch_image", _fetch_ok(calls))
    cp = lj_archiver._empty_checkpoint()
    html = _page_html()
    ctx = FakeContext(lambda: FakePage(html=html))
    _run_archive(ctx, cp, tmp_path, md=True, epub=True)

    soup = BeautifulSoup(html, "html.parser")
    entry = soup.select_one("div.entry-text")
    comments_html = lj_archiver.extract_comments_structured(
        soup)["comments_html"]
    comments_soup = BeautifulSoup(comments_html, "html.parser")
    meta = lj_archiver.extract_post_meta(soup)
    base = {"html": str(entry), "comments": comments_html,
            "title": POST_INFO["title"], "date": POST_INFO["date"],
            "time": POST_INFO["time"], "tags": meta["tags"],
            "security": meta["security"]}
    combined = lj_archiver.calculate_content_fingerprint({
        **base,
        "images": (lj_archiver._image_candidate_urls(entry, POST_INFO["url"])
                   + lj_archiver._image_candidate_urls(
                       comments_soup, POST_INFO["url"]))})
    entry_only = lj_archiver.calculate_content_fingerprint({
        **base,
        "images": lj_archiver._image_candidate_urls(
            entry, POST_INFO["url"])})
    db_fp = _db_post(tmp_path)["fingerprint"]
    assert db_fp == combined
    assert db_fp != entry_only


def test_extract_post_meta_title_selectors():
    def title_of(html):
        return lj_archiver.extract_post_meta(
            BeautifulSoup(html, "html.parser"))["title"]

    assert title_of('<h1 class="entry-title">  Page   Title </h1>') == (
        "Page Title")
    assert title_of(
        '<div class="entry-text"><h1>Inside Entry</h1>x</div>') == (
        "Inside Entry")
    assert title_of('<div class="x-entry-title-y">Wrap</div>') == "Wrap"
    assert title_of('<p>x</p><h1>Doc H1</h1>') == "Doc H1"
    assert title_of('<p>x</p>') == ""
    assert lj_archiver.extract_post_meta(None)["title"] == ""


def test_pending_revision_images_include_comment_image(
        tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(lj_archiver, "_fetch_image", _fetch_ok(calls))
    cp = lj_archiver._empty_checkpoint()
    result = _run_archive(FakeContext(), cp, tmp_path,
                          md=True, epub=True)
    assert lj_archiver._post_fully_archived(result)
    loaded = _db_post(tmp_path)
    pid = loaded["id"]

    changed = _page_html(entry_text="Entry body EDITED")
    bad_ctx = FakeContext(lambda: FakePage(html=changed, pdf_raises=True))
    _run_archive(bad_ctx, cp, tmp_path, pdf=True, md=True, epub=True,
                 refresh_post=True)

    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=False) as store:
        assert store.get_pending_revision(pid) is not None
    conn = sqlite3.connect(lj_archiver.epub_db_path(tmp_path, 2024))
    try:
        rows = conn.execute(
            "SELECT ordinal, source_url, alt_text"
            " FROM pending_post_images ORDER BY ordinal").fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == [1, 2]
    assert rows[1][1] == COMMENT_IMG
    assert rows[1][2] == "Comment Alt"


# ------------------------------------------------------------ recovery fakes

class _Holder:
    def __init__(self, page_factory=None):
        self.pages = []
        self.launches = 0
        self.logins = 0
        self._factory = page_factory or FakePage

    def all_gotos(self):
        out = []
        for page in self.pages:
            out.extend([page.url] * page.goto_calls
                       if isinstance(page.goto_calls, int)
                       else list(page.goto_calls))
        return out


def _install_browser(monkeypatch, holder):
    class FakeBrowserContext:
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
            return FakeBrowserContext()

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


def _make_args(tmp_path, **over):
    args = argparse.Namespace(
        output=str(tmp_path), verbose=False, start_year=2024,
        end_year=2024, pdf=True, md=True, epub=True, warc=True,
        pdfa=False, read_only=False, headless=True, username="alice",
        password="secret", refresh_months=2, rescan=None,
        retry_failed_only=True, retry_permanent=False, strict=False)
    for key, value in over.items():
        setattr(args, key, value)
    return args


def _seed_checkpoint(tmp_path, posts, failures=()):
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
    lj_archiver.save_checkpoint(tmp_path, cp)
    return cp


def _img_rec(ordinal, url, status="downloaded", data=b"IMG",
             local_name="", alt="", kind=None, next_retry_at=None,
             consumers=None, error="", attempts=1):
    rec = {"ordinal": ordinal, "source_url": url,
           "local_name": local_name, "status": status, "data": data,
           "error": error, "attempts": attempts, "alt_text": alt,
           "kind": kind, "next_retry_at": next_retry_at}
    if consumers is not None:
        rec["consumers"] = consumers
    return rec


def _seed_db(tmp_path, post_info, html, images=(), source_status=None):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(
        {"url": post_info["url"], "title": post_info["title"],
         "date": f"{post_info['date']} {post_info['time']}",
         "html": html}, list(images))
    if source_status:
        store.set_source_status(pid, source_status)
    store.close()
    return pid


def _build_stub(monkeypatch, built):
    def fake_build(base_dir, username, year, expected):
        built.append(year)
        return {"year": year, "status": "SUCCESS",
                "chapters": len(expected), "images_embedded": 0,
                "images_unavailable": 0, "path": None, "error": None}
    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)


def test_failed_comment_image_recovery_without_goto(
        tmp_path, monkeypatch):
    async def flaky_fetch(src):
        if src == COMMENT_IMG:
            return {"data": None, "status": "retryable_failed",
                    "error": "HTTP 503", "attempts": 1,
                    "declared_mime": None}
        return {"data": JPEG, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": None}

    monkeypatch.setattr(lj_archiver, "_fetch_image", flaky_fetch)
    cp = lj_archiver._empty_checkpoint()
    # src-based comment img: a failed download keeps its remote src
    # in MD until recovery rewrites it (the existing entry rule).
    html = _page_html(comment_attr="src")
    ctx = FakeContext(lambda: FakePage(html=html))
    _run_archive(ctx, cp, tmp_path, md=True, epub=True)
    loaded = _db_post(tmp_path)
    pid = loaded["id"]
    assert loaded["images"][1]["status"] != "downloaded"
    md_path, base = _md_path(tmp_path, cp)
    assert COMMENT_IMG in md_path.read_text(encoding="utf-8")
    # Make the ledger row due and persist a recovery-ready checkpoint.
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.record_image_result(
            pid, 2, None, None, None, None, next_retry_at=None)
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST_INFO)]
    lj_archiver.merge_month_posts(
        cp, "2024-03", [dict(POST_INFO)], "2025-01-01T00:00:00+00:00")
    lj_archiver.save_checkpoint(tmp_path, cp)

    holder = _install_browser(monkeypatch, _Holder())
    calls = []
    monkeypatch.setattr(lj_archiver, "_fetch_image", _fetch_ok(calls))
    code = asyncio.run(lj_archiver.run(
        _make_args(tmp_path, pdf=False, warc=False)))
    assert code == 0
    assert calls == [COMMENT_IMG]
    assert holder.all_gotos() == []

    loaded = _db_post(tmp_path)
    assert loaded["images"][1]["status"] == "downloaded"
    md_text = md_path.read_text(encoding="utf-8")
    assert f"./{base}/images/2024-03-02-2.jpg" in md_text
    assert COMMENT_IMG not in md_text
    book = lj_archiver.epub_book_path(tmp_path, "alice", 2024)
    assert book.is_file()
    with zipfile.ZipFile(book) as zf:
        chapter_name = next(n for n in zf.namelist()
                            if n.endswith(f"{pid}.xhtml"))
        chapter = zf.read(chapter_name).decode("utf-8")
        names = set(zf.namelist())
    srcs = [img.get("src") for img in
            BeautifulSoup(chapter, "html.parser").find_all("img")]
    assert srcs and all(
        src in names or f"EPUB/{src}" in names for src in srcs)


# ------------------------------------------------------------ item 2

def test_page_title_used_fingerprint_db_and_front_matter(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "_fetch_image",
                        _fetch_ok([]))
    cp = lj_archiver._empty_checkpoint()
    html = _page_html(title="New Title")
    ctx = FakeContext(lambda: FakePage(html=html))
    result = _run_archive(ctx, cp, tmp_path, post_info=TITLE_POST,
                          md=True, epub=True)
    assert lj_archiver._post_fully_archived(result)

    loaded = _db_post(tmp_path)
    assert loaded["title"] == "New Title"
    md_path, _base = _md_path(tmp_path, cp, TITLE_POST)
    assert _title_from_md(md_path.read_text(encoding="utf-8")) == (
        "New Title")

    soup = BeautifulSoup(html, "html.parser")
    entry = soup.select_one("div.entry-text")
    comments_html = lj_archiver.extract_comments_structured(
        soup)["comments_html"]
    csoup = BeautifulSoup(comments_html, "html.parser")
    images = (lj_archiver._image_candidate_urls(entry, TITLE_POST["url"])
              + lj_archiver._image_candidate_urls(
                  csoup, TITLE_POST["url"]))
    meta = lj_archiver.extract_post_meta(soup)
    common = {"html": str(entry), "comments": comments_html,
              "date": TITLE_POST["date"], "time": TITLE_POST["time"],
              "tags": meta["tags"], "security": meta["security"],
              "images": images}
    fp_new = lj_archiver.calculate_content_fingerprint(
        {**common, "title": "New Title"})
    fp_old = lj_archiver.calculate_content_fingerprint(
        {**common, "title": "Old Title"})
    assert loaded["fingerprint"] == fp_new
    assert loaded["fingerprint"] != fp_old


def test_title_only_edit_detected_on_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "_fetch_image", _fetch_ok([]))
    cp = lj_archiver._empty_checkpoint()
    html_old = _page_html(title="Old Title")
    ctx = FakeContext(lambda: FakePage(html=html_old))
    assert lj_archiver._post_fully_archived(_run_archive(
        ctx, cp, tmp_path, post_info=TITLE_POST, md=True, epub=True))
    assert _db_post(tmp_path)["title"] == "Old Title"

    html_new = _page_html(title="New Title")
    ctx2 = FakeContext(lambda: FakePage(html=html_new))
    result = _run_archive(ctx2, cp, tmp_path, post_info=TITLE_POST,
                          md=True, epub=True, refresh_post=True)
    assert result.get("_refresh") == "changed"
    assert lj_archiver._post_fully_archived(result)
    assert _db_post(tmp_path)["title"] == "New Title"
    md_path, _base = _md_path(tmp_path, cp, TITLE_POST)
    assert _title_from_md(md_path.read_text(encoding="utf-8")) == (
        "New Title")


def test_no_page_title_falls_back_to_stored_title(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "_fetch_image", _fetch_ok([]))
    cp = lj_archiver._empty_checkpoint()
    _run_archive(FakeContext(), cp, tmp_path, md=True, epub=True)
    loaded = _db_post(tmp_path)
    assert loaded["title"] == POST_INFO["title"]


# ------------------------------------------------------------ item 3

def test_recovery_image_retry_unavailable_source(
        tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = dict(POST_INFO)
    src = COMMENT_IMG
    pid = _seed_db(
        tmp_path, info,
        f'<p>hi <img src="{src}"></p>',
        images=[_img_rec(1, src, status="retryable_failed", data=None,
                         local_name="2024-03-02-1.jpg", alt="Comment Alt",
                         error="HTTP 503", attempts=3, kind="transient",
                         consumers="epub,md")],
        source_status="unavailable")
    _seed_checkpoint(tmp_path, [info])
    base = lj_archiver.post_filename_base(
        info["url"], info["date"], info["time"], info["title"])
    md_path = tmp_path / "md" / "2024" / f"{base}.md"
    (tmp_path / "md" / "2024" / base / "images").mkdir(parents=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(f"Hi\n\n![Comment Alt]({src})\n", encoding="utf-8")

    calls = []
    monkeypatch.setattr(lj_archiver, "_fetch_image", _fetch_ok(calls))
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert calls == [src]
    assert holder.all_gotos() == []
    assert built == [2024]
    with lj_archiver.YearEpubStore(tmp_path, 2024,
                                   create=False) as store:
        row = store.get_post(pid)["images"][0]
    assert row["status"] == "downloaded"
    assert f"./{base}/images/2024-03-02-1.jpg" in md_path.read_text(
        encoding="utf-8")


def test_recovery_local_pdf_unavailable_source(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = dict(POST_INFO)
    _seed_db(tmp_path, info, "<p>unique stored html</p>",
             source_status="unavailable")
    _seed_checkpoint(tmp_path, [info],
                     [(info, "pdf", "HTTP 503", "transient")])
    _build_stub(monkeypatch, [])
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert holder.all_gotos() == []
    contents = [c for page in holder.pages
                for c in page.set_content_calls]
    assert any("unique stored html" in c for c in contents)
    pdfs = list((tmp_path / "pdf" / "2024").glob("*.pdf"))
    assert len(pdfs) == 1
    assert pdfs[0].read_bytes().startswith(b"%PDF-")


def test_recovery_local_pdfa_unavailable_source(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = dict(POST_INFO)
    _seed_db(tmp_path, info, "<p>stored html</p>",
             source_status="unavailable")
    _seed_checkpoint(tmp_path, [info],
                     [(info, "pdfa", "HTTP 503", "transient")])

    def good_converter(pdf_path, pdfa_dir):
        pdfa_dir.mkdir(parents=True, exist_ok=True)
        out = pdfa_dir / pdf_path.name
        out.write_bytes(b"%PDF-1.7\n<</Type /Page>>\n%%EOF")
        return out

    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa",
                        good_converter)
    _build_stub(monkeypatch, [])
    base = lj_archiver.post_filename_base(
        info["url"], info["date"], info["time"], info["title"])
    pdf_path = tmp_path / "pdf" / "2024" / f"{base}.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 0
    assert holder.all_gotos() == []
    pdfas = list((tmp_path / "pdfa" / "2024").glob("*.pdf"))
    assert len(pdfas) == 1

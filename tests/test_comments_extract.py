import asyncio
import json
import stat
import zipfile
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

import lj_archiver

FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://alice.livejournal.com/2020/01/01/1.html"
POST_INFO = {"url": URL, "date": "2020-01-01", "time": "10:00",
             "title": "T"}


def _load(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _soup(name):
    return BeautifulSoup(_load(name), "html.parser")


# ---------------- extraction (pure soup) ----------------

def test_extract_ordinary_counts_and_excludes_entry():
    info = lj_archiver.extract_comments_structured(
        _soup("comments_ordinary.html"))
    assert info["count"] == 2
    assert "First comment" in info["comments_html"]
    assert "Second comment" in info["comments_html"]
    assert "Entry body ordinary" not in info["comments_html"]
    assert info["expanders_found"] == 0
    assert info["expanders_failed"] == 0
    assert info["complete"] is True


def test_extract_none_fixture_zero_count():
    info = lj_archiver.extract_comments_structured(
        _soup("comments_none.html"))
    assert info["count"] == 0
    assert info["comments_html"] == ""
    assert info["complete"] is True


def test_extract_nested_order_and_count():
    info = lj_archiver.extract_comments_structured(
        _soup("comments_nested.html"))
    assert info["count"] == 3
    html = info["comments_html"]
    assert html.index("Parent comment") < html.index("Child comment")
    assert html.index("Child comment") < html.index("Sibling comment")
    assert "Entry body nested" not in html


def test_extract_collapsed_lazy_incomplete():
    info = lj_archiver.extract_comments_structured(
        _soup("comments_collapsed.html"))
    assert info["count"] == 1
    assert info["expanders_found"] == 1
    assert info["complete"] is False  # lazy marker remains


def test_extract_no_container_zero():
    soup = BeautifulSoup(
        '<div class="entry-text">hello</div>', "html.parser")
    info = lj_archiver.extract_comments_structured(soup)
    assert info["count"] == 0
    assert info["comments_html"] == ""


# ---------------- unfamiliar markup (T2 / issue #9 item 2) ----------------

def test_extract_unknown_markup_counts_top_level_only():
    info = lj_archiver.extract_comments_structured(
        _soup("comments_unknown_markup.html"))
    # Two top-level comment-item nodes; the nested comment-reply and
    # the author/text sub-elements inside them must not double-count,
    # and chrome (comments-count, comment-link, comment-toggle
    # button, comment-form/make-comment controls) must not count.
    assert info["count"] == 2
    assert "First unknown comment" in info["comments_html"]
    assert "Nested reply comment" in info["comments_html"]
    assert "Second unknown comment" in info["comments_html"]
    assert "Entry body unknown markup" not in info["comments_html"]
    assert info["expanders_found"] == 1
    assert info["complete"] is True
    assert info.get("unrecognized") is not True
    assert lj_archiver.derive_comments_status(info) == "complete"


def test_extract_unknown_markup_archive_post_includes_comments(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    html = _load("comments_unknown_markup.html")
    ctx = FakeContextPost(lambda: FakePagePost(html=html))
    result = _run_archive(ctx, cp, tmp_path, md=True, epub=True)
    assert lj_archiver._post_fully_archived(result)

    md_text = list(tmp_path.rglob("*.md"))[0].read_text(
        encoding="utf-8")
    assert "First unknown comment" in md_text
    assert "Second unknown comment" in md_text
    assert "comment_count: 2" in md_text

    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        loaded = store.get_post(URL)
    assert loaded["comment_count"] == 2
    assert loaded["comments_status"] == "complete"
    assert "First unknown comment" in loaded["html"]


def test_extract_opaque_markup_unrecognized_partial():
    info = lj_archiver.extract_comments_structured(
        _soup("comments_opaque_markup.html"))
    assert info["count"] == 0
    assert info["comments_html"] == ""
    assert info["complete"] is False
    assert info.get("unrecognized") is True
    assert lj_archiver.derive_comments_status(info) == "partial"


def test_extract_empty_container_legitimately_none():
    soup = BeautifulSoup(
        '<div class="comments-wrapper">  \n </div>', "html.parser")
    info = lj_archiver.extract_comments_structured(soup)
    assert info["count"] == 0
    assert info["complete"] is True
    assert info.get("unrecognized") is not True
    assert lj_archiver.derive_comments_status(info) == "none"


def test_extract_none_fixture_not_unrecognized():
    # The no-comments marker is a legitimate empty state, not an
    # unrecognized container, even though it carries text.
    info = lj_archiver.extract_comments_structured(
        _soup("comments_none.html"))
    assert info["count"] == 0
    assert info["complete"] is True
    assert info.get("unrecognized") is not True
    assert lj_archiver.derive_comments_status(info) == "none"


def test_derive_comments_status_unrecognized_is_partial():
    base = {"count": 0, "comments_html": "", "complete": True,
            "expanders_failed": 0}
    assert lj_archiver.derive_comments_status(
        {**base, "unrecognized": True}) == "partial"
    assert lj_archiver.derive_comments_status(
        {**base, "unrecognized": False}) == "none"


def _seed_opaque_partial_readonly(tmp_path, monkeypatch):
    # G4 strict-comments scaffolding, with the stored status derived
    # from the opaque fixture instead of hard-coded.
    from test_run import _make_args, _post, _setup_with_posts

    info = lj_archiver.extract_comments_structured(
        _soup("comments_opaque_markup.html"))
    assert lj_archiver.derive_comments_status(info) == "partial"
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    real_build = lj_archiver.build_year_epub
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        pid = store.upsert_post(
            {"url": url, "title": "t", "date": "2020-01-01 10:00",
             "html": "<p>hi</p>"}, [],
            comments_status=lj_archiver.derive_comments_status(info))
    assert real_build(tmp_path, "alice", 2020, [pid])["status"] == "SUCCESS"
    args = _make_args(tmp_path)
    args.read_only = True
    return args


def test_opaque_partial_strict_comments_exit1(tmp_path, monkeypatch):
    args = _seed_opaque_partial_readonly(tmp_path, monkeypatch)
    args.strict_comments = True
    assert asyncio.run(lj_archiver.run(args)) == 1


def test_opaque_partial_default_exit0(tmp_path, monkeypatch):
    args = _seed_opaque_partial_readonly(tmp_path, monkeypatch)
    args.strict_comments = False
    assert asyncio.run(lj_archiver.run(args)) == 0


# ---------------- sanitize_xhtml ----------------

def test_sanitize_xhtml_strips_dangerous_keeps_text_img():
    raw = (
        '<div onclick="x()">'
        "<script>alert(1)</script>"
        '<p onmouseover="y()">Keep me</p>'
        '<a href="javascript:alert(1)">bad link</a>'
        '<img src="https://e/ok.png" onerror="x()">'
        '<iframe src="https://e/x" srcdoc="evil"></iframe>'
        '<form action="https://e/submit"><input></form>'
        "<style>.x{color:red}</style>"
        '<object data="https://e/o"></object>'
        "<p>plain text</p>"
        "</div>"
    )
    out = lj_archiver.sanitize_xhtml(raw)
    lowered = out.lower()
    assert "Keep me" in out
    assert "<img" in out and "https://e/ok.png" in out
    assert "alert(1)" not in out
    assert "<script" not in lowered
    assert "<iframe" not in lowered
    assert "<form" not in lowered
    assert "<style" not in lowered
    assert "<object" not in lowered
    assert "onclick" not in lowered
    assert "onmouseover" not in lowered
    assert "onerror" not in lowered
    assert "javascript:" not in lowered
    assert "srcdoc" not in lowered


def test_sanitize_xhtml_exported_epub_chapter(tmp_path):
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(
        {"url": "https://x/1.html", "title": "T",
         "date": "2024-01-01 10:00",
         "html": '<p onclick="x()">safe text</p>'
                 "<script>alert(1)</script>"}, [])
    store.close()
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS"
    with zipfile.ZipFile(report["path"]) as zf:
        names = [n for n in zf.namelist() if n.endswith(f"{pid}.xhtml")]
        chapter = zf.read(names[0]).decode("utf-8")
    assert "safe text" in chapter
    assert "<script" not in chapter.lower()
    assert "onclick" not in chapter.lower()
    # Stored original unchanged.
    with lj_archiver.YearEpubStore(
            tmp_path, 2024, create=False) as store2:
        assert "<script" in store2.get_post(pid)["html"].lower()


# ---------------- MD front matter ----------------

def test_front_matter_json_quoting_roundtrip():
    title = 'He said "hi": yes\nsecond line'
    fm = lj_archiver.build_markdown_front_matter(
        title=title, date="2020-01-01", time="10:00", url=URL,
        post_id="1", tags="", security="", comment_count=2)
    assert fm.startswith("---\n")
    assert fm.rstrip().endswith("---")
    lines = fm.splitlines()
    title_line = next(x for x in lines if x.startswith("title: "))
    token = title_line[len("title: "):]
    assert json.loads(token) == title
    assert 'comment_count: 2' in lines
    assert not any(x.startswith("tags:") for x in lines)
    assert not any(x.startswith("security:") for x in lines)
    assert next(x for x in lines if x.startswith("url: "))


def test_front_matter_omits_empty_and_includes_zero_count():
    fm = lj_archiver.build_markdown_front_matter(
        title="T", date="", time="", url="", post_id=None,
        tags="one", security="public", comment_count=0)
    lines = fm.splitlines()
    assert not any(x.startswith("date:") for x in lines)
    assert 'comment_count: 0' in lines
    assert json.loads(
        next(x for x in lines if x.startswith("tags: "))[6:]) == "one"


# ---------------- expand_comments fakes ----------------

class FakeElement:
    def __init__(self, page, text, *, tag="BUTTON", href=None,
                 class_name="b-expander", in_comments=True,
                 on_click=None, persist=False):
        self._page = page
        self._text = text
        self.tag_name = tag
        self.href = href
        self.class_name = class_name
        self.in_comments = in_comments
        self._on_click = on_click
        self._persist = persist
        self.click_count = 0
        self.dataset = {}

    async def inner_text(self):
        return self._text

    async def get_attribute(self, name):
        if name == "href":
            return self.href
        if name == "class":
            return self.class_name
        return None

    async def evaluate(self, script):
        if "ljArchiverInfo" in script:
            return {"tag": self.tag_name.lower(), "href": self.href,
                    "cls": self.class_name,
                    "inComments": self.in_comments}
        if self.dataset.get("ljArchiverClicked"):
            return True
        self.dataset["ljArchiverClicked"] = "1"
        return False

    async def click(self):
        self.click_count += 1
        self._page.click_count += 1
        if not self._persist:
            self._text = ""
        if self._on_click is not None:
            self._on_click()


class FakePageExpand:
    def __init__(self, elements=None):
        self.elements = list(elements or [])
        self.click_count = 0
        self.query_calls = 0
        self.query_selectors = []
        self.go_back_calls = 0
        self.url = "https://alice.livejournal.com/2020/01/01/1.html"

    async def evaluate(self, script):
        return 1000

    async def wait_for_timeout(self, timeout):
        return None

    async def query_selector_all(self, selector):
        self.query_calls += 1
        self.query_selectors.append(selector)
        return list(self.elements)

    async def go_back(self):
        self.go_back_calls += 1
        self.url = "https://alice.livejournal.com/2020/01/01/1.html"


def test_expand_skips_add_comment_anchor_and_permalinks():
    page = FakePageExpand()
    anchor = FakeElement(
        page, "Add comment", tag="A", class_name="b-expander",
        href="https://alice.livejournal.com/2020/01/01/1.html/reply")
    permalink = FakeElement(
        page, "Show comments", tag="A", class_name="b-expander",
        href="#c101")
    outside = FakeElement(page, "Show comments", in_comments=False)
    good = FakeElement(page, "Show replies")
    page.elements = [anchor, permalink, outside, good]

    stats = asyncio.run(lj_archiver.expand_comments(page))

    assert anchor.click_count == 0
    assert permalink.click_count == 0
    assert outside.click_count == 0
    assert good.click_count == 1
    assert page.url == (
        "https://alice.livejournal.com/2020/01/01/1.html")
    assert stats["clicked"] == 1
    assert stats["failed"] == 0
    assert stats["found"] == 3  # anchor + permalink + good (inside)
    # Container-scoped query only.
    assert page.query_selectors
    assert all("b-tree" in s or "comment" in s
               for s in page.query_selectors)


def test_expand_url_change_go_back_and_stop():
    page = FakePageExpand()
    original = page.url

    def navigate():
        page.url = "https://example.com/other"

    bad = FakeElement(page, "Show comments", on_click=navigate)
    later = FakeElement(page, "Show replies")
    page.elements = [bad, later]

    stats = asyncio.run(lj_archiver.expand_comments(page))

    assert page.go_back_calls == 1
    assert stats["failed"] == 1
    assert stats["clicked"] == 0
    assert later.click_count == 0  # stopped expanding further
    assert page.url == original  # fake go_back restored it


# ---------------- archive_post fakes ----------------

class _Resp:
    def __init__(self, status):
        self.status = status


class FakePagePost:
    def __init__(self, html=None, status=None):
        self._html = html if html is not None else _load(
            "comments_ordinary.html")
        self._status = status
        self.goto_calls = 0
        self.pdf_calls = []
        self.closed = False
        self.url = "about:blank"
        self.elements = []

    async def goto(self, url, **kwargs):
        self.goto_calls += 1
        self.url = url
        if self._status is not None:
            return _Resp(self._status)
        return None

    async def content(self):
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def evaluate(self, script):
        return 1000

    async def query_selector_all(self, selector):
        return list(self.elements)

    async def go_back(self):
        pass

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        Path(path).write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    async def close(self):
        self.closed = True


class FakeContextPost:
    def __init__(self, page_factory=None):
        self._page_factory = page_factory or FakePagePost
        self.pages = []

    async def new_page(self):
        page = self._page_factory()
        self.pages.append(page)
        return page


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


async def _embed_stub(soup, md_post_dir, date_str, write_files=True, post_url=""):
    if write_files:
        (Path(md_post_dir) / "images").mkdir(
            parents=True, exist_ok=True)
    return (0, [])


def _run_archive(ctx, cp, base_dir, **flags):
    kwargs = {"pdf": False, "md": False, "epub": False, "warc": False,
              "pdfa": False, "read_only": False}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        ctx, dict(POST_INFO), base_dir, cp, pbar=StubPBar(), **kwargs))


def _pid():
    return lj_archiver.post_identity_key(POST_INFO)


def test_archive_post_comments_in_md_epub_and_db(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContextPost()
    result = _run_archive(ctx, cp, tmp_path, md=True, epub=True)
    assert lj_archiver._post_fully_archived(result)

    md_files = list(tmp_path.rglob("*.md"))
    assert len(md_files) == 1
    md_text = md_files[0].read_text(encoding="utf-8")
    assert "Entry body ordinary" in md_text
    assert "## Comments" in md_text
    assert "First comment" in md_text
    assert "Second comment" in md_text
    # Front matter prepended with JSON-quoted url.
    assert md_text.startswith("---\n")
    url_line = next(x for x in md_text.splitlines()
                    if x.startswith("url: "))
    assert json.loads(url_line[len("url: "):]) == URL
    assert "comment_count: 2" in md_text

    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        loaded = store.get_post(URL)
        pid = loaded["id"]
    assert loaded["comment_count"] == 2
    assert "First comment" in loaded["html"]

    report = lj_archiver.build_year_epub(tmp_path, "alice", 2020, [pid])
    assert report["status"] == "SUCCESS"
    with zipfile.ZipFile(report["path"]) as zf:
        names = [n for n in zf.namelist() if n.endswith(f"{pid}.xhtml")]
        chapter = zf.read(names[0]).decode("utf-8")
    assert "Entry body ordinary" in chapter
    assert "First comment" in chapter


def test_upsert_post_comment_count_kwarg(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(
            {"url": "https://x/9.html", "title": "T",
             "date": "2024-01-01 10:00", "html": "<p>x</p>"},
            [], comment_count=5)
        loaded = store.get_post("https://x/9.html")
    assert loaded["comment_count"] == 5


def test_archive_post_403_blocked_no_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContextPost(lambda: FakePagePost(status=403))
    result = _run_archive(ctx, cp, tmp_path, md=True, pdf=True)
    assert not lj_archiver._post_fully_archived(result)
    assert list(tmp_path.rglob("*.md")) == []
    assert list(tmp_path.rglob("*.pdf")) == []
    assert ctx.pages[0].pdf_calls == []
    rec = cp["post_failures"][_pid()]
    assert rec["formats"]["md"]["kind"] == "blocked"
    assert rec["formats"]["pdf"]["kind"] == "blocked"


def test_archive_post_captcha_page_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    html = ("<html><body><div class=\"captcha-wall\">"
            "Please complete the captcha to continue</div>"
            "</body></html>")
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContextPost(lambda: FakePagePost(html=html))
    result = _run_archive(ctx, cp, tmp_path, md=True)
    assert not lj_archiver._post_fully_archived(result)
    assert list(tmp_path.rglob("*.md")) == []
    rec = cp["post_failures"][_pid()]
    assert rec["formats"]["md"]["kind"] == "blocked"


def test_archive_post_404_unarchived_permanent(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContextPost(lambda: FakePagePost(status=404))
    result = _run_archive(ctx, cp, tmp_path, md=True)
    assert not lj_archiver._post_fully_archived(result)
    assert list(tmp_path.rglob("*.md")) == []
    rec = cp["post_failures"][_pid()]
    assert rec["formats"]["md"]["kind"] == "permanent"


def test_archive_post_404_complete_stays_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    paths = lj_archiver._post_paths(tmp_path, POST_INFO, cp)
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_md_path"].write_text("old-md\n", encoding="utf-8")
    (paths["md_post_dir"] / "images").mkdir(parents=True, exist_ok=True)
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post(
            {"url": URL, "title": "T", "date": "2020-01-01 10:00",
             "html": "<p>x</p>", "source_status": "ok"}, [])

    ctx = FakeContextPost(lambda: FakePagePost(status=404))
    result = _run_archive(ctx, cp, tmp_path, md=True, epub=True,
                          refresh_post=True)
    assert lj_archiver._post_fully_archived(result)
    assert result.get("_refresh") == "unavailable"
    assert paths["post_md_path"].read_text(
        encoding="utf-8") == "old-md\n"
    with lj_archiver.YearEpubStore(
            tmp_path, 2020, create=False) as store:
        assert store.get_post(URL)["source_status"] == "unavailable"


def test_archive_post_429_transient_after_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContextPost(lambda: FakePagePost(status=429))
    result = _run_archive(ctx, cp, tmp_path, md=True)
    assert not lj_archiver._post_fully_archived(result)
    assert ctx.pages[0].goto_calls == lj_archiver.MAX_RETRIES
    assert list(tmp_path.rglob("*.md")) == []
    rec = cp["post_failures"][_pid()]
    assert rec["formats"]["md"]["kind"] == "transient"


def test_archive_post_missing_entry_suspect_no_artifacts(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    html = "<html><body><p>error page</p></body></html>"
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContextPost(lambda: FakePagePost(html=html))
    result = _run_archive(ctx, cp, tmp_path, md=True, pdf=True)
    assert not lj_archiver._post_fully_archived(result)
    assert list(tmp_path.rglob("*.md")) == []
    assert list(tmp_path.rglob("*.pdf")) == []
    assert ctx.pages[0].pdf_calls == []
    rec = cp["post_failures"][_pid()]
    assert rec["formats"]["md"]["kind"] == "suspect"


def test_archive_post_weird_title_front_matter(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save",
                        _embed_stub)
    title = 'Odd: "quoted"\nnewline'
    info = dict(POST_INFO, title=title)
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContextPost(
        lambda: FakePagePost(
            html='<html><body><div class="entry-text">hi</div>'
                 "</body></html>"))
    result = asyncio.run(lj_archiver.archive_post(
        ctx, info, tmp_path, cp, pdf=False, md=True, epub=False,
        warc=False, pdfa=False, read_only=False, pbar=StubPBar()))
    assert lj_archiver._post_fully_archived(result)
    md_text = list(tmp_path.rglob("*.md"))[0].read_text(
        encoding="utf-8")
    title_line = next(x for x in md_text.splitlines()
                      if x.startswith("title: "))
    assert json.loads(title_line[len("title: "):]) == title


# ---------------- login ----------------

class LoginElement:
    async def inner_text(self):
        return ""


class FakeLoginPage:
    def __init__(self, html="", goto_url=None, wait_raises=False):
        self._html = html
        self._goto_url = goto_url
        self._wait_raises = wait_raises
        self.goto_calls = []
        self.fill_calls = []
        self.press_calls = []
        self.wait_calls = []
        self.url = "about:blank"

    async def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        self.url = self._goto_url if self._goto_url else url

    async def content(self):
        return self._html

    async def fill(self, selector, value):
        self.fill_calls.append((selector, value))

    async def press(self, selector, key):
        self.press_calls.append((selector, key))

    async def wait_for_timeout(self, timeout):
        return None

    async def wait_for_selector(self, selector, timeout=None):
        self.wait_calls.append((selector, timeout))
        if self._wait_raises:
            raise RuntimeError("selector not found")
        return LoginElement()


class FakeLoginContext:
    def __init__(self):
        self.storage_calls = []

    async def storage_state(self, path=None):
        self.storage_calls.append(path)
        Path(path).write_text("{}", encoding="utf-8")


def test_login_waits_for_authenticated_selector(monkeypatch):
    monkeypatch.setattr(lj_archiver, "DEFAULT_PAGE_TIMEOUT", 7.5)
    page = FakeLoginPage(
        goto_url="https://www.livejournal.com/login.bml")
    ctx = FakeLoginContext()
    ok = asyncio.run(lj_archiver.login(ctx, page, "alice", "pw"))
    assert ok is True
    assert page.wait_calls
    selector, timeout = page.wait_calls[0]
    assert "alice.livejournal.com" in selector
    assert timeout == 7500


def test_login_captcha_raises_blocked():
    html = ("<html><body>Please complete the captcha</body></html>")
    page = FakeLoginPage(
        html=html,
        goto_url="https://www.livejournal.com/login.bml",
        wait_raises=True)
    with pytest.raises(lj_archiver.LoginBlockedError) as ei:
        asyncio.run(lj_archiver.login(
            FakeLoginContext(), page, "alice", "pw"))
    assert ei.value.kind == "blocked"


def test_login_bad_credentials_raises_blocked():
    html = ("<html><body>Invalid username or password</body></html>")
    page = FakeLoginPage(
        html=html,
        goto_url="https://www.livejournal.com/login.bml",
        wait_raises=True)
    with pytest.raises(lj_archiver.LoginBlockedError):
        asyncio.run(lj_archiver.login(page, "alice", "pw"))


def test_login_saves_storage_state_chmod_600(tmp_path):
    page = FakeLoginPage(
        goto_url="https://www.livejournal.com/login.bml")
    ctx = FakeLoginContext()
    state_path = tmp_path / "state.json"
    ok = asyncio.run(lj_archiver.login(
        ctx, page, "alice", "pw",
        storage_state_path=str(state_path)))
    assert ok is True
    assert ctx.storage_calls == [str(state_path)]
    mode = stat.S_IMODE(state_path.stat().st_mode)
    assert mode == 0o600


def test_login_storage_failure_best_effort(tmp_path):
    class BoomContext(FakeLoginContext):
        async def storage_state(self, path=None):
            raise RuntimeError("cannot save")

    page = FakeLoginPage()
    ok = asyncio.run(lj_archiver.login(
        BoomContext(), page, "alice", "pw",
        storage_state_path=str(tmp_path / "s.json")))
    assert ok is True


# ---------------- CLI storage-state ----------------

def test_cli_storage_state_flag_and_env(monkeypatch):
    monkeypatch.delenv("LJ_STORAGE_STATE", raising=False)
    args = lj_archiver.build_parser().parse_args(
        ["--storage-state", "state.json"])
    assert args.storage_state == "state.json"
    monkeypatch.setenv("LJ_STORAGE_STATE", "env-state.json")
    args = lj_archiver.build_parser().parse_args([])
    assert args.storage_state == "env-state.json"

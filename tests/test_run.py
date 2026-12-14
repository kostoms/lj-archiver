import argparse
import asyncio
import json

import lj_archiver


class FakePage:
    def __init__(self):
        self._current_url = ""

    async def goto(self, url, **kwargs):
        self._current_url = url

    async def content(self):
        return "<html><body></body></html>"

    async def wait_for_timeout(self, ms):
        pass

    async def close(self):
        pass


class FakeContext:
    def __init__(self):
        self.routes = []
        self.websocket_routes = []
        self.closed = False

    async def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    async def route_web_socket(self, pattern, handler):
        self.websocket_routes.append((pattern, handler))

    async def new_page(self):
        return FakePage()

    async def close(self):
        self.closed = True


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


class _AsyncCM:
    async def __aenter__(self):
        return FakePW()

    async def __aexit__(self, *a):
        return False


def _fake_async_playwright():
    return _AsyncCM()


async def _fake_login(*args, **kwargs):
    return True


def _make_args(tmp_path):
    return argparse.Namespace(
        output=str(tmp_path),
        verbose=False,
        start_year=2020,
        end_year=2020,
        pdf=False,
        md=False,
        epub=True,
        warc=False,
        pdfa=False,
        read_only=False,
        headless=True,
        username="alice",
        password="secret",
        refresh_months=2,
        rescan=None,
    )


def _setup(tmp_path, monkeypatch, create_epub_result):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    cp["posts"] = []
    cp["epub_data"] = [
        {"url": "https://x/1.html", "title": "t", "date": "2020-01-01 10:00",
         "html": "<p>hi</p>", "images": []}
    ]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8"
    )
    monkeypatch.setattr(lj_archiver, "async_playwright", _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(
        lj_archiver, "build_year_epub",
        lambda base_dir, username, year, expected: {
            "year": year,
            "status": "SUCCESS" if create_epub_result else "FAILED",
            "chapters": len(expected), "images_embedded": 0,
            "images_unavailable": 0, "path": None,
            "error": None if create_epub_result else "stub failure",
        },
    )
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)


def _year_report(year, status="SUCCESS", error=None):
    return {"year": year, "status": status, "chapters": 1,
            "images_embedded": 0, "images_unavailable": 0,
            "path": None, "error": error}


def test_run_epub_build_failure_returns_1(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    monkeypatch.setattr(
        lj_archiver, "build_year_epub",
        lambda *a, **k: _year_report(2020, "FAILED", "boom"))
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1


def test_run_epub_build_success_returns_0(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "created"}})
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0


def _post(url):
    return {"url": url, "date": "2020-01-01", "time": "10:00", "title": "t"}


def _setup_with_posts(tmp_path, monkeypatch, posts, results):
    """Checkpoint with posts already collected (meta matches, month
    ledger seeded with a last success for every 2020 month, so run()
    discovery finds nothing due) and a fake archive_post returning
    per-URL results. epub_data stays empty so the EPUB step is
    skipped and the exit code reflects only post processing."""
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    cp["posts"] = posts
    by_month = {}
    for post in posts:
        date_str = str(post.get("date") or "")
        if len(date_str) >= 7:
            by_month.setdefault(date_str[:7], []).append(post)
    for key, month_posts in by_month.items():
        lj_archiver.merge_month_posts(
            cp, key, month_posts, "2020-02-01T00:00:00+00:00")
    for month in range(1, 13):
        key = f"2020-{month:02d}"
        if key not in cp["months"]:
            lj_archiver.merge_month_posts(
                cp, key, [], "2020-02-01T00:00:00+00:00")
    cp["epub_data"] = []
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8"
    )
    monkeypatch.setattr(lj_archiver, "async_playwright", _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(
        lj_archiver, "build_year_epub",
        lambda base_dir, username, year, expected: {
            "year": year, "status": "SUCCESS", "chapters": len(expected),
            "images_embedded": 0, "images_unavailable": 0,
            "path": None, "error": None,
        },
    )
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    calls = []

    async def fake_archive_post(context, post_info, base_dir, checkpoint, **kwargs):
        calls.append(post_info["url"])
        return results[post_info["url"]]

    monkeypatch.setattr(lj_archiver, "archive_post", fake_archive_post)
    return calls


def test_run_post_failure_returns_1(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    calls = _setup_with_posts(tmp_path, monkeypatch, [_post(url)], {url: False})
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert calls == [url]


def test_run_partial_post_failure_returns_1(tmp_path, monkeypatch):
    url_ok = "https://alice.livejournal.com/2020/01/01/1.html"
    url_bad = "https://alice.livejournal.com/2020/01/02/2.html"
    calls = _setup_with_posts(
        tmp_path, monkeypatch, [_post(url_ok), _post(url_bad)],
        {url_ok: True, url_bad: False},
    )
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert calls == [url_ok, url_bad]


def test_run_all_posts_succeed_returns_0(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    calls = _setup_with_posts(tmp_path, monkeypatch, [_post(url)], {url: True})
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert calls == [url]


def test_run_dict_result_partial_failure_returns_1(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(
        tmp_path, monkeypatch, [_post(url)],
        {url: {"pdf": "created", "md": "failed"}},
    )
    args = _make_args(tmp_path)
    args.pdf = True
    args.md = True
    args.epub = False
    assert asyncio.run(lj_archiver.run(args)) == 1


def test_run_dict_result_all_created_returns_0(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(
        tmp_path, monkeypatch, [_post(url)],
        {url: {"pdf": "created", "md": "reused"}},
    )
    args = _make_args(tmp_path)
    args.pdf = True
    args.md = True
    args.epub = False
    assert asyncio.run(lj_archiver.run(args)) == 0


def test_run_creates_nested_output_dir(tmp_path, monkeypatch):
    nested = tmp_path / "deep" / "nested" / "archive"
    args = _make_args(tmp_path)
    args.output = str(nested)
    args.epub = False
    args.md = True  # one format must stay enabled (empty selection rejected)
    monkeypatch.setattr(lj_archiver, "async_playwright", _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    # No checkpoint file: collect runs against the empty FakePage.
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert nested.is_dir()


def test_run_epub_builds_only_requested_years(tmp_path, monkeypatch):
    url20 = "https://alice.livejournal.com/2020/01/01/1.html"
    post19 = {"url": "https://alice.livejournal.com/2019/05/01/9.html",
              "date": "2019-05-01", "time": "10:00", "title": "old"}
    _setup_with_posts(
        tmp_path, monkeypatch, [_post(url20), post19],
        {url20: {"epub": "reused"}, post19["url"]: {"epub": "reused"}},
    )
    built = []

    def fake_build(base_dir, username, year, expected):
        built.append(year)
        return _year_report(year)

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert built == [2020]  # 2019 post is outside the requested range


def test_run_failed_year_build_preserves_previous_book(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    book = lj_archiver.epub_book_path(tmp_path, "alice", 2020)
    book.parent.mkdir(parents=True, exist_ok=True)
    book.write_bytes(b"PREVIOUS-GOOD-BOOK")
    monkeypatch.setattr(
        lj_archiver, "build_year_epub",
        lambda *a, **k: _year_report(2020, "FAILED", "boom"))
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert book.read_bytes() == b"PREVIOUS-GOOD-BOOK"


def test_run_no_posts_no_epub_build_no_bar(tmp_path, monkeypatch):
    _setup_with_posts(tmp_path, monkeypatch, [], {})
    called = []
    monkeypatch.setattr(
        lj_archiver, "build_year_epub",
        lambda *a, **k: called.append(a) or _year_report(2020))
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert called == []


def test_run_missing_db_entry_fails_year_build_returns_1(tmp_path, monkeypatch):
    # archive_post claims epub reused, but no DB entry exists: the
    # real build_year_epub must fail (never silently skip).
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    # Undo the helper's SUCCESS stub: restore the real builder.
    monkeypatch.setattr(lj_archiver, "build_year_epub",
                        _ORIGINAL_BUILD_YEAR_EPUB)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1


_ORIGINAL_BUILD_YEAR_EPUB = lj_archiver.build_year_epub



def test_run_saves_checkpoint_periodically(tmp_path, monkeypatch):
    posts = [
        _post(f"https://alice.livejournal.com/2020/01/{i:02d}/{i}.html")
        for i in range(1, 26)
    ]
    results = {p["url"]: True for p in posts}
    _setup_with_posts(tmp_path, monkeypatch, posts, results)
    saves = {"n": 0}
    real_save = lj_archiver.save_checkpoint

    def counting_save(base_dir, checkpoint):
        saves["n"] += 1
        return real_save(base_dir, checkpoint)

    monkeypatch.setattr(lj_archiver, "save_checkpoint", counting_save)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    # Ledger seeded with last successes (nothing due -> no collect
    # saves) and load/migration never saves: posts 10 and 20 plus
    # the final save.
    assert saves["n"] == 3


def test_run_collection_failure_returns_1(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, True)

    async def failing_collect(page, base_url, checkpoint, checkpoint_path,
                              username, start_year, end_year, **kwargs):
        raise RuntimeError("collection incomplete: 2020/12")

    monkeypatch.setattr(lj_archiver, "collect_due_months", failing_collect)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    saved = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"
        )
    )
    assert saved["posts"] == []


# --- checkpoint owner guard (issue #2) -----------------------------------------

def test_run_refuses_foreign_username_without_browser(tmp_path, monkeypatch):
    posts = [_post("https://alice.livejournal.com/2020/01/01/1.html")]
    _setup_with_posts(tmp_path, monkeypatch, posts, {posts[0]["url"]: True})
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    before = cp_path.read_text(encoding="utf-8")

    def exploding_playwright():
        raise AssertionError("browser must not launch for a foreign owner")

    monkeypatch.setattr(lj_archiver, "async_playwright", exploding_playwright)
    args = _make_args(tmp_path)
    args.username = "bob"
    assert asyncio.run(lj_archiver.run(args)) == 1
    assert cp_path.read_text(encoding="utf-8") == before


def test_run_refuses_foreign_username_in_read_only(tmp_path, monkeypatch):
    posts = [_post("https://alice.livejournal.com/2020/01/01/1.html")]
    _setup_with_posts(tmp_path, monkeypatch, posts, {posts[0]["url"]: True})

    def exploding_playwright():
        raise AssertionError("browser must not launch for a foreign owner")

    monkeypatch.setattr(lj_archiver, "async_playwright", exploding_playwright)
    args = _make_args(tmp_path)
    args.username = "bob"
    args.read_only = True
    assert asyncio.run(lj_archiver.run(args)) == 1


def test_run_allows_username_format_variant(tmp_path, monkeypatch):
    post = _post("https://alice.livejournal.com/2020/01/01/1.html")
    calls = _setup_with_posts(tmp_path, monkeypatch, [post], {post["url"]: True})
    # Stored owner uses the hyphen form; the user types the underscore
    # form. The guard must let this through (canonical comparison).
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    saved = json.loads(cp_path.read_text(encoding="utf-8"))
    saved["meta"]["username"] = "alice-smith"
    cp_path.write_text(json.dumps(saved), encoding="utf-8")

    async def fake_collect(page, base_url, checkpoint, checkpoint_path,
                           username, start_year, end_year, **kwargs):
        return [post]

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)
    args = _make_args(tmp_path)
    args.username = "alice_smith"
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert calls == [post["url"]]


class _RecordingBar:
    instances = []

    def __init__(self, total=None, desc=None, **kwargs):
        self.total = total
        self.desc = desc
        self.closed = False
        self.updates = 0
        self.description = desc
        _RecordingBar.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def set_description(self, desc, refresh=True):
        self.description = desc

    def update(self, n=1):
        self.updates += n

    def reset(self, total=None):
        self.total = total

    def close(self):
        self.closed = True

    def set_postfix_str(self, *a, **k):
        pass

    @staticmethod
    def write(msg, file=None, **kwargs):
        pass


def test_run_processing_bar_closed_before_epub(tmp_path, monkeypatch):
    _RecordingBar.instances = []
    monkeypatch.setattr(lj_archiver, "tqdm", _RecordingBar)
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    closed_at_epub = {}

    def fake_build(base_dir, username, year, expected):
        closed_at_epub["all_closed"] = all(
            b.closed for b in _RecordingBar.instances
        )
        return _year_report(year)

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert closed_at_epub["all_closed"] is True
    processing = [b for b in _RecordingBar.instances
                  if b.desc == "Archiving posts"]
    assert len(processing) == 1


def test_run_collect_bar_is_separate_and_closed(tmp_path, monkeypatch):
    _RecordingBar.instances = []
    monkeypatch.setattr(lj_archiver, "tqdm", _RecordingBar)
    monkeypatch.setattr(lj_archiver, "async_playwright",
                        _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    # No checkpoint file: the real collect_due_months runs against
    # the empty FakePage and owns its "Collecting months" bar.
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    collect_bars = [b for b in _RecordingBar.instances
                    if b.desc == "Collecting months"]
    assert len(collect_bars) == 1
    assert collect_bars[0].closed is True
    assert collect_bars[0].updates == collect_bars[0].total
    processing = [b for b in _RecordingBar.instances
                  if b.desc == "Archiving posts"]
    assert processing and processing[0] is not collect_bars[0]


def _seed_epub_book(tmp_path, post, year=2020):
    pid = lj_archiver.epub_entry_id(
        post["url"], post["title"], f"{post['date']} {post['time']}")
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": "<p>hi</p>", "fingerprint": "fp1",
        }, [])
    report = _ORIGINAL_BUILD_YEAR_EPUB(tmp_path, "alice", year, [pid])
    assert report["status"] == "SUCCESS"
    return pid, lj_archiver.epub_book_path(tmp_path, "alice", year)


def test_run_epub_skipped_when_book_unchanged_and_valid(
        tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    post = _post(url)
    _setup_with_posts(tmp_path, monkeypatch, [post],
                      {url: {"epub": "reused"}})
    _seed_epub_book(tmp_path, post)
    built = []

    def counting_build(base_dir, username, year, expected):
        built.append(year)
        return _year_report(year)

    monkeypatch.setattr(lj_archiver, "build_year_epub", counting_build)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert built == []


def test_run_epub_rebuilt_when_source_changed(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    post = _post(url)
    _setup_with_posts(tmp_path, monkeypatch, [post],
                      {url: {"epub": "created"}})
    _seed_epub_book(tmp_path, post)

    async def fake_changed(context, post_info, base_dir, checkpoint,
                           **kwargs):
        # M2: a real source change bumps source_generation in the
        # yearly DB; the session-only hint alone is not the basis.
        checkpoint.setdefault("_epub_changed_years", set()).add(2020)
        with lj_archiver.YearEpubStore(base_dir, 2020) as store:
            store.upsert_post({
                "url": url, "title": "t", "date": "2020-01-01 10:00",
                "html": "<p>changed</p>", "fingerprint": "fp2",
            }, [])
        return {"epub": "created"}

    monkeypatch.setattr(lj_archiver, "archive_post", fake_changed)
    built = []

    def counting_build(base_dir, username, year, expected):
        built.append(year)
        return _year_report(year)

    monkeypatch.setattr(lj_archiver, "build_year_epub", counting_build)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert built == [2020]


def test_run_epub_skipped_when_hint_only_but_generations_equal(
        tmp_path, monkeypatch):
    # M2: _epub_changed_years is only a hint. With generations equal
    # and a valid book, another process already published the change,
    # so skipping is correct even if this session marked the year.
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    post = _post(url)
    _setup_with_posts(tmp_path, monkeypatch, [post],
                      {url: {"epub": "reused"}})
    _seed_epub_book(tmp_path, post)

    async def fake_hint_only(context, post_info, base_dir, checkpoint,
                             **kwargs):
        checkpoint.setdefault("_epub_changed_years", set()).add(2020)
        return {"epub": "created"}

    monkeypatch.setattr(lj_archiver, "archive_post", fake_hint_only)
    built = []

    def counting_build(base_dir, username, year, expected):
        built.append(year)
        return _year_report(year)

    monkeypatch.setattr(lj_archiver, "build_year_epub", counting_build)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert built == []


def test_run_epub_rebuilt_when_published_behind_source(
        tmp_path, monkeypatch):
    # Crash-after-replace simulation: a valid book is on disk but
    # published_generation was never advanced past the source, so
    # the next run must rebuild even with no session change hint.
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    post = _post(url)
    _setup_with_posts(tmp_path, monkeypatch, [post],
                      {url: {"epub": "reused"}})
    _seed_epub_book(tmp_path, post)
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        assert store.source_generation() == 1
        store.mark_published(0)
    built = []

    def counting_build(base_dir, username, year, expected):
        built.append(year)
        return _year_report(year)

    monkeypatch.setattr(lj_archiver, "build_year_epub", counting_build)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert built == [2020]


def test_run_epub_rebuilt_when_book_corrupt(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    post = _post(url)
    _setup_with_posts(tmp_path, monkeypatch, [post],
                      {url: {"epub": "reused"}})
    _pid, book = _seed_epub_book(tmp_path, post)
    book.write_bytes(b"not a zip at all")
    built = []

    def counting_build(base_dir, username, year, expected):
        built.append(year)
        return _year_report(year)

    monkeypatch.setattr(lj_archiver, "build_year_epub", counting_build)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert built == [2020]


def test_run_strict_stops_after_first_post_failure(tmp_path, monkeypatch):
    urls = [f"https://alice.livejournal.com/2020/01/{i:02d}/{i}.html"
            for i in (1, 2, 3)]
    posts = [_post(u) for u in urls]
    results = {urls[0]: False, urls[1]: True, urls[2]: True}
    calls = _setup_with_posts(tmp_path, monkeypatch, posts, results)
    args = _make_args(tmp_path)
    args.strict = True
    assert asyncio.run(lj_archiver.run(args)) == 1
    assert calls == [urls[0]]


def test_run_refuses_schema_too_new_checkpoint_without_browser(
        tmp_path, monkeypatch):
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    cp_path.write_text(json.dumps({"schema": 3, "posts": []}),
                       encoding="utf-8")
    before = cp_path.read_bytes()

    def exploding_playwright():
        raise AssertionError("browser must not launch for schema > 2")

    monkeypatch.setattr(lj_archiver, "async_playwright",
                        exploding_playwright)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert cp_path.read_bytes() == before


def test_run_refuses_schema_too_new_checkpoint_in_read_only(
        tmp_path, monkeypatch):
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    cp_path.write_text(json.dumps({"schema": 3, "posts": []}),
                       encoding="utf-8")
    before = cp_path.read_bytes()

    def exploding_playwright():
        raise AssertionError("browser must not launch for schema > 2")

    monkeypatch.setattr(lj_archiver, "async_playwright",
                        exploding_playwright)
    args = _make_args(tmp_path)
    args.read_only = True
    assert asyncio.run(lj_archiver.run(args)) == 1
    assert cp_path.read_bytes() == before


def test_run_legacy_checkpoint_without_meta_adopts_username(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "async_playwright", _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    cp_path.write_text(json.dumps({"posts": [], "epub_data": []}),
                       encoding="utf-8")

    async def fake_collect(page, base_url, checkpoint, checkpoint_path,
                           username, start_year, end_year, **kwargs):
        return []

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    saved = json.loads(cp_path.read_text(encoding="utf-8"))
    assert saved["meta"]["username"] == "alice"

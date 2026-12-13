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
    async def new_page(self):
        return FakePage()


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


async def _fake_login(page, username, password):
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
        lj_archiver, "create_epub", lambda data, user, path: create_epub_result
    )
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)


def test_run_epub_creation_failure_returns_1(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, False)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1


def test_run_epub_creation_success_returns_0(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, True)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0


def _post(url):
    return {"url": url, "date": "2020-01-01", "time": "10:00", "title": "t"}


def _setup_with_posts(tmp_path, monkeypatch, posts, results):
    """Checkpoint with posts already collected (meta matches, so run()
    skips collect_posts) and a fake archive_post returning per-URL
    results. epub_data stays empty so the EPUB step is skipped and the
    exit code reflects only post processing."""
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    cp["posts"] = posts
    cp["epub_data"] = []
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8"
    )
    monkeypatch.setattr(lj_archiver, "async_playwright", _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(lj_archiver, "create_epub", lambda data, user, path: True)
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
    monkeypatch.setattr(lj_archiver, "async_playwright", _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    # No checkpoint file: collect runs against the empty FakePage.
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert nested.is_dir()


def test_run_epub_data_filtered_to_requested_year_range(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)], {url: True})
    entry_2019 = {
        "url": "https://x/old.html", "title": "old",
        "date": "2019-05-01 10:00",
        "html": "<p>old</p>", "images": [],
    }
    entry_2020 = {
        "url": "https://x/new.html", "title": "new",
        "date": "2020-05-01 10:00",
        "html": "<p>new</p>", "images": [],
    }
    entry_bad_date = {"url": "https://x/bad.html", "title": "bad", "date": "n/a",
                      "html": "<p>bad</p>", "images": []}
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    cp["posts"] = [_post(url)]
    cp["epub_data"] = [entry_2019, entry_2020, entry_bad_date]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8"
    )
    captured = {}

    def fake_create_epub(data, user, path):
        captured["data"] = data
        return True

    monkeypatch.setattr(lj_archiver, "create_epub", fake_create_epub)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert captured["data"] == [entry_2020]


def test_run_epub_filter_empty_removes_stale_book_and_returns_1(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)], {url: True})
    entry_2019 = {
        "url": "https://x/old.html", "title": "old",
        "date": "2019-05-01 10:00",
        "html": "<p>old</p>", "images": [],
    }
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    cp["posts"] = [_post(url)]
    cp["epub_data"] = [entry_2019]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8"
    )
    epub_path = tmp_path / "alice_lj_archive.epub"
    epub_path.write_bytes(b"STALE-EPUB")
    called = {}

    def fake_create_epub(data, user, path):
        called["data"] = data
        return True

    monkeypatch.setattr(lj_archiver, "create_epub", fake_create_epub)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert "data" not in called
    assert not epub_path.exists()


def test_run_empty_epub_data_removes_stale_book_and_returns_1(
    tmp_path, monkeypatch
):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)], {url: True})
    epub_path = tmp_path / "alice_lj_archive.epub"
    epub_path.write_bytes(b"STALE-EPUB")
    called = {}

    def fake_create_epub(data, user, path):
        called["data"] = data
        return True

    monkeypatch.setattr(lj_archiver, "create_epub", fake_create_epub)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert "data" not in called
    assert not epub_path.exists()


def test_run_missing_epub_entry_file_returns_1_and_builds_rest(
    tmp_path, monkeypatch
):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)], {url: True})
    good_entry = {
        "url": "https://x/good.html", "title": "good",
        "date": "2020-06-01 10:00", "html": "<p>good</p>", "images": [],
    }
    good_ref = lj_archiver.write_epub_entry(tmp_path, good_entry)
    missing_ref = {
        "id": lj_archiver.epub_entry_id("https://x/gone.html"),
        "url": "https://x/gone.html", "title": "gone",
        "date": "2020-07-01 10:00",
    }
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020, "end_year": 2020}
    cp["posts"] = [_post(url)]
    cp["epub_data"] = [missing_ref, good_ref]
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8"
    )
    captured = {}

    def fake_create_epub(data, user, path):
        captured["data"] = data
        return True

    monkeypatch.setattr(lj_archiver, "create_epub", fake_create_epub)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert captured["data"] == [good_entry]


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
    # Meta matches (no collect save) and load/migration never saves:
    # posts 10 and 20 plus the final save.
    assert saves["n"] == 3


def test_run_collection_failure_returns_1(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, True)

    async def failing_collect(page, username, start_year, end_year, pbar):
        raise RuntimeError("collection incomplete: 2020/12")

    monkeypatch.setattr(lj_archiver, "collect_posts", failing_collect)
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

    async def fake_collect(page, username, start_year, end_year, pbar):
        return [post]

    monkeypatch.setattr(lj_archiver, "collect_posts", fake_collect)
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
    _setup(tmp_path, monkeypatch, True)
    closed_at_epub = {}

    def fake_create(data, user, path):
        closed_at_epub["all_closed"] = all(
            b.closed for b in _RecordingBar.instances
        )
        return True

    monkeypatch.setattr(lj_archiver, "create_epub", fake_create)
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
    monkeypatch.setattr(lj_archiver, "create_epub",
                        lambda data, user, path: True)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    seen = {}

    async def fake_collect(page, username, start_year, end_year, pbar):
        seen["collect_pbar"] = pbar
        seen["collect_closed_during"] = pbar.closed
        return []

    monkeypatch.setattr(lj_archiver, "collect_posts", fake_collect)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert seen["collect_closed_during"] is False
    assert seen["collect_pbar"].closed is True
    processing = [b for b in _RecordingBar.instances
                  if b.desc == "Archiving posts"]
    assert processing and processing[0] is not seen["collect_pbar"]


def test_run_legacy_checkpoint_without_meta_adopts_username(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "async_playwright", _fake_async_playwright)
    monkeypatch.setattr(lj_archiver, "login", _fake_login)
    monkeypatch.setattr(lj_archiver, "create_epub", lambda data, user, path: True)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    cp_path.write_text(json.dumps({"posts": [], "epub_data": []}),
                       encoding="utf-8")

    async def fake_collect(page, username, start_year, end_year, pbar):
        return []

    monkeypatch.setattr(lj_archiver, "collect_posts", fake_collect)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    saved = json.loads(cp_path.read_text(encoding="utf-8"))
    assert saved["meta"]["username"] == "alice"

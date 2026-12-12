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

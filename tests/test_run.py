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

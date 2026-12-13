import asyncio

import pytest
import requests
from bs4 import BeautifulSoup

import lj_archiver

import pytest as _pytest


@_pytest.fixture(autouse=True)
def _system_image_fetch(monkeypatch):
    # These tests stub requests.get: exercise the legacy system
    # fetch path (pinned modes are covered in test_review_fixes).
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")


DATE = "2020-01-01"


class FakeResponse:
    def __init__(self, status_code=200, content=b"\xff\xd8\xff\xe0IMG", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def iter_content(self, chunk_size=65536):
        if self.content:
            yield self.content

    def close(self):
        pass


def _soup(html):
    return BeautifulSoup(html, "html.parser")


def _run(soup, md_post_dir):
    return asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_post_dir, DATE)
    )


def test_downloads_http_and_protocol_relative_and_skips_others(tmp_path, monkeypatch):
    calls = []

    def fake_get(url, timeout=None, headers=None, **kwargs):
        calls.append(url)
        return FakeResponse(200, b"\xff\xd8\xff\xe0IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)

    soup = _soup(
        """
        <div>
          <img src="https://example.com/a.jpg">
          <img src="//cdn.example.com/b.png">
          <img src="data:image/png;base64,xxx">
          <img>
          <img src="https://example.com/c.jpg">
        </div>
        """
    )
    md_post_dir = tmp_path / "post"

    downloaded, records = _run(soup, md_post_dir)

    assert downloaded == 3
    # //cdn normalized to https:// before download; data:/missing not called.
    assert calls == [
        "https://example.com/a.jpg",
        "https://cdn.example.com/b.png",
        "https://example.com/c.jpg",
    ]

    images_dir = md_post_dir / "images"
    assert (images_dir / f"{DATE}-1.jpg").read_bytes() == b"\xff\xd8\xff\xe0IMG"
    assert (images_dir / f"{DATE}-2.png").read_bytes() == b"\xff\xd8\xff\xe0IMG"
    assert (images_dir / f"{DATE}-5.jpg").read_bytes() == b"\xff\xd8\xff\xe0IMG"

    imgs = soup.find_all("img")
    assert imgs[0]["src"] == f"./images/{DATE}-1.jpg"
    assert imgs[1]["src"] == f"./images/{DATE}-2.png"
    assert imgs[2]["src"] == "data:image/png;base64,xxx"
    assert "src" not in imgs[3].attrs
    assert imgs[4]["src"] == f"./images/{DATE}-5.jpg"

    assert [r["ordinal"] for r in records] == [1, 2, 5]
    assert [r["status"] for r in records] == ["downloaded"] * 3
    assert [r["data"] for r in records] == [b"\xff\xd8\xff\xe0IMG"] * 3
    assert [r["local_name"] for r in records] == [
        f"{DATE}-1.jpg", f"{DATE}-2.png", f"{DATE}-5.jpg"]
    assert records[1]["source_url"] == "https://cdn.example.com/b.png"


def test_http_500_retried_then_retryable_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    bad_calls = []

    def fake_get(url, timeout=None, headers=None, **kwargs):
        if "bad" in url:
            bad_calls.append(url)
            return FakeResponse(500, b"nope")
        return FakeResponse(200, b"\xff\xd8\xff\xe0IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)

    soup = _soup(
        """
        <div>
          <img src="https://example.com/bad.jpg">
          <img src="https://example.com/good.jpg">
        </div>
        """
    )
    md_post_dir = tmp_path / "post"

    downloaded, records = _run(soup, md_post_dir)

    assert downloaded == 1
    assert len(bad_calls) == lj_archiver.MAX_RETRIES
    images_dir = md_post_dir / "images"
    assert not (images_dir / f"{DATE}-1.jpg").exists()
    assert (images_dir / f"{DATE}-2.jpg").read_bytes() == b"\xff\xd8\xff\xe0IMG"
    imgs = soup.find_all("img")
    # Failed image keeps its original src (gap stays visible).
    assert imgs[0]["src"] == "https://example.com/bad.jpg"
    assert imgs[1]["src"] == f"./images/{DATE}-2.jpg"
    assert records[0]["status"] == "retryable_failed"
    assert records[0]["attempts"] == lj_archiver.MAX_RETRIES
    assert records[0]["data"] is None
    assert "500" in records[0]["error"]
    assert records[1]["status"] == "downloaded"


def test_http_404_single_attempt_unavailable(tmp_path, monkeypatch):
    calls = []

    def fake_get(url, timeout=None, headers=None, **kwargs):
        calls.append(url)
        return FakeResponse(404, b"")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    soup = _soup('<div><img src="https://example.com/gone.jpg"></div>')

    downloaded, records = _run(soup, tmp_path / "post")

    assert downloaded == 0
    assert len(calls) == 1
    assert records[0]["status"] == "unavailable"
    assert records[0]["attempts"] == 1
    assert soup.find("img")["src"] == "https://example.com/gone.jpg"


def test_http_503_then_200_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    attempts = {"n": 0}

    def fake_get(url, timeout=None, headers=None, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return FakeResponse(503, b"busy")
        return FakeResponse(200, b"\xff\xd8\xff\xe0IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    soup = _soup('<div><img src="https://example.com/a.jpg"></div>')

    downloaded, records = _run(soup, tmp_path / "post")

    assert downloaded == 1
    assert attempts["n"] == 2
    assert records[0]["status"] == "downloaded"
    assert records[0]["attempts"] == 2


def test_retry_after_header_honored(tmp_path, monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(lj_archiver.asyncio, "sleep", fake_sleep)
    attempts = {"n": 0}

    def fake_get(url, timeout=None, headers=None, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return FakeResponse(429, b"", headers={"Retry-After": "7"})
        return FakeResponse(200, b"\xff\xd8\xff\xe0IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    soup = _soup('<div><img src="https://example.com/a.jpg"></div>')

    downloaded, records = _run(soup, tmp_path / "post")

    assert downloaded == 1
    assert delays == [7.0]


def test_parse_retry_after_cap_and_date():
    assert lj_archiver._parse_retry_after("600") == 120.0
    assert lj_archiver._parse_retry_after("3") == 3.0
    assert lj_archiver._parse_retry_after(None) is None
    assert lj_archiver._parse_retry_after("not-a-date") is None
    # HTTP-date in the past clamps to 0.
    assert lj_archiver._parse_retry_after(
        "Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


def test_persistent_request_exception_skips_without_propagating(tmp_path, monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(lj_archiver.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 1)

    def fake_get(url, timeout=None, headers=None, **kwargs):
        if "bad" in url:
            raise requests.RequestException("boom")
        return FakeResponse(200, b"\xff\xd8\xff\xe0IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)

    soup = _soup(
        """
        <div>
          <img src="https://example.com/bad.jpg">
          <img src="https://example.com/good.jpg">
        </div>
        """
    )
    md_post_dir = tmp_path / "post"

    downloaded, records = _run(soup, md_post_dir)

    assert downloaded == 1
    assert [r["status"] for r in records] == [
        "retryable_failed", "downloaded"]
    assert "boom" in records[0]["error"]
    # 3 attempts: sleeps after attempts 0 and 1 only (1s * 2**attempt).
    assert delays == [1.0, 2.0]


def test_retry_succeeds_after_two_failures(tmp_path, monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(lj_archiver.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 1)

    attempts = {"n": 0}

    def fake_get(url, timeout=None, headers=None, **kwargs):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise requests.RequestException("flaky")
        return FakeResponse(200, b"\xff\xd8\xff\xe0IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)

    soup = _soup('<div><img src="https://example.com/a.jpg"></div>')
    md_post_dir = tmp_path / "post"

    downloaded, records = _run(soup, md_post_dir)

    assert downloaded == 1
    assert attempts["n"] == 3
    assert delays == [1.0, 2.0]
    assert (md_post_dir / "images" / f"{DATE}-1.jpg").read_bytes() == b"\xff\xd8\xff\xe0IMG"
    assert soup.find("img")["src"] == f"./images/{DATE}-1.jpg"
    assert records[0]["status"] == "downloaded"
    assert records[0]["data"] == b"\xff\xd8\xff\xe0IMG"


def test_write_files_false_collects_records_without_writing(tmp_path, monkeypatch):
    def fake_get(url, timeout=None, headers=None, **kwargs):
        return FakeResponse(200, b"\xff\xd8\xff\xe0IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    soup = _soup('<div><img src="https://example.com/a.jpg"></div>')
    md_post_dir = tmp_path / "post"

    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(
            soup, md_post_dir, DATE, write_files=False)
    )

    assert downloaded == 1
    assert records[0]["data"] == b"\xff\xd8\xff\xe0IMG"
    assert not (md_post_dir / "images" / f"{DATE}-1.jpg").exists()


@pytest.mark.parametrize("src", ["ftp://example.com/a.jpg", "/relative/a.jpg", ""])
def test_non_http_srcs_skipped(tmp_path, monkeypatch, src):
    def fake_get(url, timeout=None, headers=None, **kwargs):
        raise AssertionError("requests.get should not be called")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)

    soup = _soup(f'<div><img src="{src}"></div>')
    md_post_dir = tmp_path / "post"

    downloaded, records = _run(soup, md_post_dir)

    assert downloaded == 0
    assert records == []

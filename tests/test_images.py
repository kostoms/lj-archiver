import asyncio
import base64

import pytest
import requests
from bs4 import BeautifulSoup

import lj_archiver

DATE = "2020-01-01"
IMG_B64 = base64.b64encode(b"IMG").decode("utf-8")


class FakeResponse:
    def __init__(self, status_code=200, content=b"IMG"):
        self.status_code = status_code
        self.content = content


def _soup(html):
    return BeautifulSoup(html, "html.parser")


def test_downloads_http_and_protocol_relative_and_skips_others(tmp_path, monkeypatch):
    calls = []

    def fake_get(url, timeout=None, headers=None):
        calls.append(url)
        return FakeResponse(200, b"IMG")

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

    downloaded, epub_images = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_post_dir, DATE)
    )

    assert downloaded == 3
    # //cdn normalized to https:// before download; data:/missing not called.
    assert calls == [
        "https://example.com/a.jpg",
        "https://cdn.example.com/b.png",
        "https://example.com/c.jpg",
    ]

    images_dir = md_post_dir / "images"
    assert (images_dir / f"{DATE}-1.jpg").read_bytes() == b"IMG"
    assert (images_dir / f"{DATE}-2.png").read_bytes() == b"IMG"
    assert (images_dir / f"{DATE}-5.jpg").read_bytes() == b"IMG"

    imgs = soup.find_all("img")
    assert imgs[0]["src"] == f"./images/{DATE}-1.jpg"
    assert imgs[1]["src"] == f"./images/{DATE}-2.png"
    assert imgs[2]["src"] == "data:image/png;base64,xxx"
    assert "src" not in imgs[3].attrs
    assert imgs[4]["src"] == f"./images/{DATE}-5.jpg"

    assert epub_images == [
        (f"{DATE}-1.jpg", IMG_B64),
        (f"{DATE}-2.png", IMG_B64),
        (f"{DATE}-5.jpg", IMG_B64),
    ]


def test_http_500_skips_image_others_processed(tmp_path, monkeypatch):
    def fake_get(url, timeout=None, headers=None):
        if "bad" in url:
            return FakeResponse(500, b"nope")
        return FakeResponse(200, b"IMG")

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

    downloaded, epub_images = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_post_dir, DATE)
    )

    assert downloaded == 1
    images_dir = md_post_dir / "images"
    assert not (images_dir / f"{DATE}-1.jpg").exists()
    assert (images_dir / f"{DATE}-2.jpg").read_bytes() == b"IMG"
    imgs = soup.find_all("img")
    assert imgs[0]["src"] == "https://example.com/bad.jpg"
    assert imgs[1]["src"] == f"./images/{DATE}-2.jpg"
    assert epub_images == [(f"{DATE}-2.jpg", IMG_B64)]


def test_persistent_request_exception_skips_without_propagating(tmp_path, monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(lj_archiver.asyncio, "sleep", fake_sleep)

    def fake_get(url, timeout=None, headers=None):
        if "bad" in url:
            raise requests.RequestException("boom")
        return FakeResponse(200, b"IMG")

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

    downloaded, epub_images = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_post_dir, DATE)
    )

    assert downloaded == 1
    assert epub_images == [(f"{DATE}-2.jpg", IMG_B64)]
    # 3 attempts: sleeps after attempts 0 and 1 only.
    assert delays == [1, 2]


def test_retry_succeeds_after_two_failures(tmp_path, monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(lj_archiver.asyncio, "sleep", fake_sleep)

    attempts = {"n": 0}

    def fake_get(url, timeout=None, headers=None):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise requests.RequestException("flaky")
        return FakeResponse(200, b"IMG")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)

    soup = _soup('<div><img src="https://example.com/a.jpg"></div>')
    md_post_dir = tmp_path / "post"

    downloaded, epub_images = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_post_dir, DATE)
    )

    assert downloaded == 1
    assert attempts["n"] == 3
    assert delays == [1, 2]
    assert (md_post_dir / "images" / f"{DATE}-1.jpg").read_bytes() == b"IMG"
    assert soup.find("img")["src"] == f"./images/{DATE}-1.jpg"
    assert epub_images == [(f"{DATE}-1.jpg", IMG_B64)]


@pytest.mark.parametrize("src", ["ftp://example.com/a.jpg", "/relative/a.jpg", ""])
def test_non_http_srcs_skipped(tmp_path, monkeypatch, src):
    def fake_get(url, timeout=None, headers=None):
        raise AssertionError("requests.get should not be called")

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)

    soup = _soup(f'<div><img src="{src}"></div>')
    md_post_dir = tmp_path / "post"

    downloaded, epub_images = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_post_dir, DATE)
    )

    assert downloaded == 0
    assert epub_images == []

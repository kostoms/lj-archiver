"""Fix pass for the external review (issue #5), group A tests."""
import asyncio
import hashlib
import re
import sqlite3
import zipfile

import lj_archiver


def _img(ordinal, name, data, url="https://example.com/x.jpg",
         status="downloaded"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": status, "data": data,
            "error": "" if status == "downloaded" else "HTTP 503",
            "attempts": 1}


def _seed(tmp_path, year, posts):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    ids = []
    for url, title, date, html, images in posts:
        ids.append(store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images))
    store.close()
    return ids


JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-payload-bytes"


def test_same_bytes_different_extensions_one_canonical_file(tmp_path):
    # 1.2: same bytes via .jpg and via .png URLs -> one media file,
    # both posts' html point at the canonical (sniffed) name, and
    # the built book resolves both chapter srcs to the manifest.
    sha = hashlib.sha256(JPEG).hexdigest()
    ids = _seed(tmp_path, 2024, [
        ("https://x/1.html", "One", "2024-01-01 10:00",
         '<p><img src="./images/a.jpg"></p>',
         [_img(1, "a.jpg", JPEG, url="https://e/a.jpg")]),
        ("https://x/2.html", "Two", "2024-01-02 10:00",
         '<p><img src="./images/b.png"></p>',
         [_img(1, "b.png", JPEG, url="https://e/b.png")]),
    ])
    media = list((tmp_path / "epub" / "2024" / "epub-data"
                  / "images").iterdir())
    assert len(media) == 1
    assert media[0].name == f"{sha}.jpg"  # sniffed JPEG wins over .png

    with lj_archiver.YearEpubStore(tmp_path, 2024, create=False) as store:
        for pid in ids:
            post = store.get_post(pid)
            assert f"./images/{sha}.jpg" in post["html"]
            assert f"./images/{sha}.png" not in post["html"]
            ok, _ = store.verify_post(pid)
            assert ok is True

    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    with zipfile.ZipFile(report["path"]) as zf:
        opf = [n for n in zf.namelist() if n.endswith(".opf")][0]
        manifest = set(re.findall(r'href="([^"]+)"',
                                  zf.read(opf).decode("utf-8")))
        for pid in ids:
            name = [n for n in zf.namelist() if n.endswith(f"{pid}.xhtml")][0]
            chapter = zf.read(name).decode("utf-8")
            for src in re.findall(r'src="([^"]+)"', chapter):
                assert src in manifest, src


def test_same_size_corrupt_media_is_rewritten(tmp_path):
    # 1.3: tampered same-length file must be repaired on re-store.
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    info = store.store_image_bytes(b"ABCD", "a.jpg", "https://e/a.jpg")
    target = store.media_dir / f"{info['sha256']}.bin"
    # ext may be .bin for unknown magic; locate actual file
    files = list(store.media_dir.iterdir())
    assert len(files) == 1
    files[0].write_bytes(b"WXYZ")  # same size, wrong content
    info2 = store.store_image_bytes(b"ABCD", "a.jpg", "https://e/a.jpg")
    assert files[0].read_bytes() == b"ABCD"
    assert info2["sha256"] == info["sha256"]
    store.close()


def test_build_unions_stored_posts_beyond_expected(tmp_path):
    # 1.1: a stored post not in expected ids still lands in the book.
    ids = _seed(tmp_path, 2024, [
        ("https://x/old.html", "OldPost", "2024-01-01 10:00",
         "<p>old</p>", []),
        ("https://x/new.html", "NewPost", "2024-02-01 10:00",
         "<p>new</p>", []),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [ids[1]])
    assert report["status"] == "SUCCESS"
    assert report["chapters"] == 2
    with zipfile.ZipFile(report["path"]) as zf:
        assert any(n.endswith(f"{ids[0]}.xhtml") for n in zf.namelist())


def test_build_expected_missing_still_fails(tmp_path):
    ids = _seed(tmp_path, 2024, [
        ("https://x/a.html", "A", "2024-01-01 10:00", "<p>a</p>", [])])
    report = lj_archiver.build_year_epub(
        tmp_path, "alice", 2024, [ids[0], "0" * 32])
    assert report["status"] == "FAILED"
    assert not lj_archiver.epub_book_path(tmp_path, "alice", 2024).exists()


def test_build_corrupt_extra_skipped_not_fatal(tmp_path):
    ids = _seed(tmp_path, 2024, [
        ("https://x/bad.html", "Bad", "2024-01-01 10:00", "<p>b</p>", []),
        ("https://x/ok.html", "Ok", "2024-02-01 10:00", "<p>o</p>", []),
    ])
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    with store._conn:
        store._conn.execute(
            "UPDATE posts SET html='<p>x</p>' WHERE id=?", (ids[0],))
    store.close()
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [ids[1]])
    assert report["status"] == "SUCCESS"
    assert report["chapters"] == 1


def test_validate_epub_book_helper(tmp_path):
    ids = _seed(tmp_path, 2024, [
        ("https://x/a.html", "A", "2024-01-01 10:00", "<p>a</p>", [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    ok, _ = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok is True
    ok, reason = lj_archiver._validate_epub_book(report["path"], ["f" * 32])
    assert ok is False and "missing chapter" in reason
    # truncated book fails validation
    data = report["path"].read_bytes()
    report["path"].write_bytes(data[: max(10, len(data) // 3)])
    ok, _ = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok is False
    # empty file fails
    report["path"].write_bytes(b"")
    ok, _ = lj_archiver._validate_epub_book(report["path"], ids)
    assert ok is False


def test_newer_schema_version_refused(tmp_path):
    # 2.6: create=True raises, create=False treats as missing.
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    with store._conn:
        store._conn.execute(
            "UPDATE meta SET value='99' WHERE key='schema_version'")
    store.close()
    try:
        lj_archiver.YearEpubStore(tmp_path, 2024, create=True)
        raised = False
    except RuntimeError as e:
        raised = True
        assert "99" in str(e)
    assert raised is True
    ro = lj_archiver.YearEpubStore(tmp_path, 2024, create=False)
    assert ro.missing is True
    ro.close()


# --- Group B: image HTTP hardening (1.4) + placeholder (2.4) ----------------

import socket as _socket

import requests as _requests
from bs4 import BeautifulSoup


class _Resp:
    def __init__(self, status_code=200, content=b"\xff\xd8\xff\xe0IMG", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def iter_content(self, chunk_size=65536):
        if self.content:
            yield self.content

    def close(self):
        pass


def _embed_one(tmp_path):
    soup = BeautifulSoup(
        '<div><img src="https://example.com/a.jpg"></div>', "html.parser")
    return soup, tmp_path / "post"


def test_private_ip_blocked_without_request(tmp_path, monkeypatch):
    monkeypatch.setattr(
        lj_archiver.socket, "getaddrinfo",
        lambda *a, **k: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "",
                          ("127.0.0.1", 443))])
    calls = []
    monkeypatch.setattr(
        lj_archiver.requests, "get",
        lambda url, **kw: calls.append(url) or _Resp())
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_dir, "2024-01-01"))
    assert downloaded == 0
    assert calls == []
    assert records[0]["status"] == "unavailable"
    assert "blocked" in records[0]["error"]


def test_redirect_to_link_local_blocked(tmp_path, monkeypatch):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    def fake_dns(host, port, *a, **k):
        ip = "169.254.169.254" if "169" in str(host) or host == "metadata" else "93.184.216.34"
        return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", (ip, port or 443))]

    # host-based: metadata host resolves link-local, example public
    def dns2(host, port, *a, **k):
        ip = "169.254.169.254" if host == "metadata.internal" else "93.184.216.34"
        return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", (ip, port or 443))]

    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", dns2)
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if "metadata" in url:
            return _Resp(200, b"SECRET")
        return _Resp(302, b"", {"Location": "http://metadata.internal/latest"})

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_dir, "2024-01-01"))
    assert downloaded == 0
    assert len(calls) == 1  # redirect target never requested
    assert records[0]["status"] == "unavailable"
    assert "blocked" in records[0]["error"]


def test_public_redirect_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if "final" in url:
            return _Resp(200, b"\xff\xd8\xff\xe0IMG")
        return _Resp(302, b"", {"Location": "https://example.com/final.jpg"})

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_dir, "2024-01-01"))
    assert downloaded == 1
    assert records[0]["data"] == b"\xff\xd8\xff\xe0IMG"
    assert len(calls) == 2


def test_too_many_redirects_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        return _Resp(302, b"", {"Location": "https://example.com/loop.jpg"})

    monkeypatch.setattr(lj_archiver.requests, "get", fake_get)
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_dir, "2024-01-01"))
    assert downloaded == 0
    assert records[0]["status"] == "unavailable"
    assert len(calls) == lj_archiver.MAX_IMAGE_REDIRECTS + 1


def test_oversize_image_blocked(tmp_path, monkeypatch):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    monkeypatch.setattr(lj_archiver, "MAX_IMAGE_BYTES", 10)
    monkeypatch.setattr(lj_archiver.requests, "get",
                        lambda url, **kw: _Resp(200, b"0123456789ABCDEF"))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_dir, "2024-01-01"))
    assert downloaded == 0
    assert records[0]["status"] == "unavailable"
    assert "too large" in records[0]["error"]


def test_placeholder_png_is_valid_png():
    import base64 as _b64
    data = _b64.b64decode(lj_archiver._PLACEHOLDER_PNG_B64)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert lj_archiver._sniff_image_ext(data) == ".png"


# --- Group C: structural checks (2.5) + local read-only (2.3/2.2) -----------

def test_assess_rejects_junk_pdf_and_truncated_warc(tmp_path):
    info = {"url": "https://x/1.html", "date": "2024-01-01",
            "time": "10:00", "title": "T"}
    cp = lj_archiver._empty_checkpoint()
    paths = lj_archiver._post_paths(tmp_path, info, cp)
    pdf = paths["post_pdf_path"]
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"junk-not-a-pdf")
    warc = paths["warc_path"]
    warc.parent.mkdir(parents=True)
    data_ok = tmp_path / "w.warc"
    lj_archiver.write_warc(data_ok, "https://x/1.html", "<html>x</html>",
                           "2024-01-01T10:00:00Z")
    warc.write_bytes(data_ok.read_bytes()[:40])  # truncated
    assessment = lj_archiver.assess_post_outputs(
        tmp_path, info, cp, pdf=False, md=False, epub=False, warc=True,
        pdfa=False)
    assert assessment["warc"] is False
    # valid warc passes
    warc.write_bytes(data_ok.read_bytes())
    assessment = lj_archiver.assess_post_outputs(
        tmp_path, info, cp, pdf=False, md=False, epub=False, warc=True,
        pdfa=False)
    assert assessment["warc"] is True
    # pdf junk rejected, real header accepted (via _pdf_file_present)
    assert lj_archiver._pdf_file_present(pdf) is False
    pdf.write_bytes(b"%PDF-1.4 rest")
    assert lj_archiver._pdf_file_present(pdf) is True


def test_run_readonly_suitable_checkpoint_never_launches_browser(
        tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    real_build = lj_archiver.build_year_epub
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post(
            {"url": url, "title": "t", "date": "2020-01-01 10:00",
             "html": "<p>hi</p>"}, [])
    pid = lj_archiver.epub_entry_id(url, "t", "2020-01-01 10:00")
    assert real_build(
        tmp_path, "alice", 2020, [pid])["status"] == "SUCCESS"

    def exploding():
        raise AssertionError("browser must not launch in local read-only")

    monkeypatch.setattr(lj_archiver, "async_playwright", exploding)
    args = _make_args(tmp_path)
    args.read_only = True
    assert asyncio.run(lj_archiver.run(args)) == 0


def test_run_readonly_suitable_but_corrupt_book_returns_1(
        tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post(
            {"url": url, "title": "t", "date": "2020-01-01 10:00",
             "html": "<p>hi</p>"}, [])
    book = lj_archiver.epub_book_path(tmp_path, "alice", 2020)
    book.parent.mkdir(parents=True, exist_ok=True)
    book.write_bytes(b"not-a-zip-book")
    args = _make_args(tmp_path)
    args.read_only = True
    assert asyncio.run(lj_archiver.run(args)) == 1


def test_run_readonly_unsuitable_returns_1_without_browser(
        tmp_path, monkeypatch):
    # G4/P2-6 (changed expectation): no known posts in range makes
    # read-only truly local — it fails with exit 1 before any
    # browser launch or discovery, and writes nothing. (Previously
    # it fell through to browser collection with save=False.)
    from test_run import _make_args, _setup_with_posts

    _setup_with_posts(tmp_path, monkeypatch, [], {})

    def exploding_playwright():
        raise AssertionError("browser must not launch in read-only")

    monkeypatch.setattr(lj_archiver, "async_playwright",
                        exploding_playwright)

    async def exploding_collect(*args, **kwargs):
        raise AssertionError("read-only must not collect")

    monkeypatch.setattr(lj_archiver, "collect_due_months",
                        exploding_collect)
    cp_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    before = cp_path.read_text(encoding="utf-8")
    args = _make_args(tmp_path)
    args.read_only = True
    assert asyncio.run(lj_archiver.run(args)) == 1
    assert cp_path.read_text(encoding="utf-8") == before
    assert not (tmp_path / "logs").exists()


def test_image_counters_error_not_double_counted(tmp_path, monkeypatch, capsys):
    # 2.1: sqlite error for one year must not alias the totals dict.
    from test_run import _make_args, _post, _setup_with_posts

    post20 = _post("https://alice.livejournal.com/2020/01/01/1.html")
    post21 = {"url": "https://alice.livejournal.com/2021/01/01/2.html",
              "date": "2021-01-01", "time": "10:00", "title": "t"}
    # 2021 post date must sit inside the run range below.
    _setup_with_posts(
        tmp_path, monkeypatch, [post20, post21],
        {post20["url"]: {"epub": "reused"},
         post21["url"]: {"epub": "reused"}},
    )
    # Seed a real downloaded image counter for 2020 only.
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post(
            {"url": post20["url"], "title": "t",
             "date": "2020-01-01 10:00", "html": "<p>x</p>"},
            [_img(1, "a.jpg", b"\xff\xd8\xff\xe0IMG", url="https://e/a.jpg")])

    real_counters = lj_archiver.YearEpubStore.image_counters

    def flaky_counters(self, post_id=None):
        if self.year == 2021:
            raise sqlite3.Error("boom")
        return real_counters(self, post_id)

    monkeypatch.setattr(lj_archiver.YearEpubStore, "image_counters",
                        flaky_counters)
    args = _make_args(tmp_path)
    args.start_year = 2020
    args.end_year = 2021
    # meta in fixture checkpoint covers 2020..2020: adjust by using
    # the fake archive results and accepting a recollect via the
    # fixture's fake page is avoided by patching collect_due_months.
    async def fake_collect(page, base_url, checkpoint, checkpoint_path,
                           username, start_year, end_year, **kwargs):
        return [post20, post21]

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)
    code = asyncio.run(lj_archiver.run(args))
    err = capsys.readouterr().err
    assert "1 downloaded" in err
    assert "2 downloaded" not in err


# --- Group E: pinned-IP fetch (direct + pinned-proxy CONNECT) ---------------

class _FakePinnedResp:
    def __init__(self, status=200, headers=None, chunks=(b"\xff\xd8\xff\xe0IMG",)):
        self.status = status
        self.headers = headers or {}
        self._chunks = list(chunks)
        self.closed = False

    def stream(self, amt=65536, decode_content=None):
        yield from self._chunks

    def read(self, amt=-1, **kw):
        data = b"".join(self._chunks)
        self._chunks = []
        return data

    def close(self):
        self.closed = True


class _FakePoolBase:
    instances = []
    handler = None

    def __init__(self, *a, **kw):
        self.args = a
        self.kwargs = kw
        self.closed = False
        type(self).instances.append(self)

    def urlopen(self, method, url, **kw):
        self.last_method = method
        self.last_url = url
        self.last_kw = kw
        return type(self).handler(method, url, kw.get("headers"))

    def close(self):
        self.closed = True


class _FakeHTTPSPool(_FakePoolBase):
    instances = []


class _FakeHTTPPool(_FakePoolBase):
    instances = []


class _FakeProxyManager(_FakePoolBase):
    instances = []

    def clear(self):
        self.closed = True


def _install_fake_pools(monkeypatch, handler):
    for cls in (_FakeHTTPSPool, _FakeHTTPPool, _FakeProxyManager):
        cls.instances = []
        cls.handler = handler
    monkeypatch.setattr(lj_archiver.urllib3, "HTTPSConnectionPool",
                        _FakeHTTPSPool)
    monkeypatch.setattr(lj_archiver.urllib3, "HTTPConnectionPool",
                        _FakeHTTPPool)
    monkeypatch.setattr(lj_archiver.urllib3, "ProxyManager",
                        _FakeProxyManager)


def _embed(soup, md_dir):
    return asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_dir, "2024-01-01"))


def test_pinned_direct_https_kwargs_and_ip_url(tmp_path, monkeypatch):
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",)))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 1
    assert records[0]["data"] == b"\xff\xd8\xff\xe0IMG"
    assert _FakeProxyManager.instances == []
    (pool,) = _FakeHTTPSPool.instances
    assert pool.kwargs["host"] == "93.184.216.34"  # conftest fake DNS
    assert pool.kwargs["server_hostname"] == "example.com"
    assert pool.kwargs["assert_hostname"] == "example.com"
    assert pool.kwargs["cert_reqs"] == "CERT_REQUIRED"
    assert pool.last_url == "https://93.184.216.34:443/a.jpg"
    assert pool.last_kw["headers"]["Host"] == "example.com"


def test_pinned_dns_rebinding_second_resolution_ignored(tmp_path, monkeypatch):
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",)))
    calls = {"n": 0}

    def flaky_dns(host, port, *a, **k):
        calls["n"] += 1
        ip = "93.184.216.34" if calls["n"] == 1 else "127.0.0.1"
        return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", (ip, port or 443))]

    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", flaky_dns)
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 1
    assert calls["n"] == 1  # resolved once, pinned to the checked IP
    assert _FakeHTTPSPool.instances[0].kwargs["host"] == "93.184.216.34"


def test_pinned_proxy_connect_uses_ip_literal(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",)))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 1
    assert _FakeHTTPSPool.instances == []
    (manager,) = _FakeProxyManager.instances
    assert manager.args[0] == "http://127.0.0.1:8888"
    assert manager.kwargs["server_hostname"] == "example.com"
    assert manager.kwargs["assert_hostname"] == "example.com"
    assert manager.kwargs["cert_reqs"] == "CERT_REQUIRED"
    assert manager.last_url == "https://93.184.216.34:443/a.jpg"
    assert manager.last_kw["headers"]["Host"] == "example.com"


def test_pinned_direct_mode_ignores_proxy_env(tmp_path, monkeypatch):
    # Explicit LJ_IMAGE_PROXY=direct is the consent to bypass.
    monkeypatch.setenv("LJ_IMAGE_PROXY", "direct")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",)))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, _records = _embed(soup, md_dir)
    assert downloaded == 1
    assert _FakeProxyManager.instances == []
    assert len(_FakeHTTPSPool.instances) == 1


def test_pinned_no_proxy_bypasses_proxy_to_direct(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", "example.com")
    monkeypatch.delenv("no_proxy", raising=False)
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",)))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, _records = _embed(soup, md_dir)
    assert downloaded == 1
    assert _FakeProxyManager.instances == []
    assert len(_FakeHTTPSPool.instances) == 1


def test_pinned_redirect_to_private_blocked(tmp_path, monkeypatch):
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(
            302, {"Location": "http://127.0.0.1:5000/secret"}, ()))

    def dns(host, port, *a, **k):
        ip = "127.0.0.1" if host == "127.0.0.1" else "93.184.216.34"
        return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", (ip, port or 443))]

    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", dns)
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 0
    assert records[0]["status"] == "unavailable"
    assert "blocked" in records[0]["error"]
    assert len(_FakeHTTPSPool.instances) == 1  # second hop never fetched


def test_pinned_oversize_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "MAX_IMAGE_BYTES", 10)
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"0123456789ABCDEF",)))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 0
    assert records[0]["status"] == "unavailable"
    assert "too large" in records[0]["error"]


def test_pinned_ipv6_literal_url(tmp_path, monkeypatch):
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",)))
    v6 = "2606:2800:220:1:248:1893:25c8:1946"
    monkeypatch.setattr(
        lj_archiver.socket, "getaddrinfo",
        lambda *a, **k: [(_socket.AF_INET6, _socket.SOCK_STREAM, 6, "",
                          (v6, 443))])
    soup, md_dir = _embed_one(tmp_path)
    downloaded, _records = _embed(soup, md_dir)
    assert downloaded == 1
    (pool,) = _FakeHTTPSPool.instances
    assert pool.kwargs["host"] == v6
    assert pool.last_url == f"https://[{v6}]:443/a.jpg"


# --- Group D: review3 pass (CGNAT, placeholder DOM, DB-only years) ---------

def test_cgnat_ip_blocked_without_request(tmp_path, monkeypatch):
    # 100.64.0.0/10 is neither is_private nor is_reserved nor
    # is_global in Python's ipaddress — must be refused via the
    # is_global check.
    monkeypatch.setattr(
        lj_archiver.socket, "getaddrinfo",
        lambda *a, **k: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "",
                          ("100.64.0.1", 443))])
    calls = []
    monkeypatch.setattr(
        lj_archiver.requests, "get",
        lambda url, **kw: calls.append(url) or _Resp())
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = asyncio.run(
        lj_archiver.embed_images_and_save(soup, md_dir, "2024-01-01"))
    assert downloaded == 0
    assert calls == []
    assert records[0]["status"] == "unavailable"
    assert "blocked" in records[0]["error"]


def test_placeholder_replaces_url_with_query_ampersand(tmp_path):
    # BS4 serializes & in attribute values as &amp;; a plain
    # str.replace of the raw URL must not be the mechanism.
    import zipfile as _zipfile
    failed_url = "https://example.com/image.jpg?size=large&width=800"
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    pid = store.upsert_post(
        {"url": "https://x/1.html", "title": "T",
         "date": "2024-01-01 10:00",
         "html": '<p>x <img src="https://example.com/image.jpg?'
                 'size=large&amp;width=800"></p>'},
        [{"ordinal": 1, "source_url": failed_url,
          "local_name": "2024-01-01-1.jpg", "status": "unavailable",
          "data": None, "error": "HTTP 404", "attempts": 1}],
    )
    store.close()
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [pid])
    assert report["status"] == "SUCCESS"
    with _zipfile.ZipFile(report["path"]) as zf:
        names = [n for n in zf.namelist() if n.endswith(f"{pid}.xhtml")]
        chapter = zf.read(names[0]).decode("utf-8")
        opf_name = [n for n in zf.namelist() if n.endswith(".opf")][0]
        opf = zf.read(opf_name).decode("utf-8")
    assert f"images/{lj_archiver.PLACEHOLDER_IMAGE_NAME}" in chapter
    assert "placeholder-missing.png" in opf
    assert "example.com/image.jpg" not in chapter
    assert "size=large" not in chapter


def test_run_builds_db_only_year(tmp_path, monkeypatch, capsys):
    # A year present only in epub/<year>/ DBs (all its posts gone
    # from the recollected checkpoint list) must still be rebuilt.
    from test_run import _make_args, _post, _setup_with_posts

    post25 = {"url": "https://alice.livejournal.com/2025/01/01/1.html",
              "date": "2025-01-01", "time": "10:00", "title": "t"}
    _setup_with_posts(tmp_path, monkeypatch, [post25],
                      {post25["url"]: {"epub": "reused"}})
    # Seed a 2024-only DB entry (report range forced below via args).
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(
            {"url": "https://alice.livejournal.com/2024/06/01/9.html",
             "title": "old", "date": "2024-06-01 10:00",
             "html": "<p>old</p>"}, [])
    built = []

    def fake_build(base_dir, username, year, expected):
        built.append(year)
        return {"year": year, "status": "SUCCESS",
                "chapters": len(expected), "images_embedded": 0,
                "images_unavailable": 0, "path": None, "error": None}

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)

    async def fake_collect(page, base_url, checkpoint, checkpoint_path,
                           username, start_year, end_year, **kwargs):
        return [post25]

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)
    args = _make_args(tmp_path)
    args.start_year = 2024
    args.end_year = 2025
    code = asyncio.run(lj_archiver.run(args))
    assert code == 0
    assert built == [2024, 2025]


# --- Group F: review5 pass (resp.close, proxy_ssl_context) ------------------

def test_pinned_resp_closed_on_success_error_and_oversize(tmp_path, monkeypatch):
    made = []

    def handler_maker(resp):
        def handler(m, u, h):
            made.append(resp)
            return resp
        return handler

    # success path
    _install_fake_pools(monkeypatch, handler_maker(
        _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",))))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, _r = _embed(soup, md_dir)
    assert downloaded == 1
    assert made[-1].closed is True

    # non-200: body never read, resp still closed
    _install_fake_pools(monkeypatch, handler_maker(
        _FakePinnedResp(404, {}, (b"nope",))))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 0
    assert made[-1].closed is True

    # oversize: exception mid-stream, resp still closed
    monkeypatch.setattr(lj_archiver, "MAX_IMAGE_BYTES", 10)
    _install_fake_pools(monkeypatch, handler_maker(
        _FakePinnedResp(200, {}, (b"0123456789ABCDEF",))))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, records = _embed(soup, md_dir)
    assert downloaded == 0
    assert "too large" in records[0]["error"]
    assert made[-1].closed is True


def test_pinned_https_proxy_passes_proxy_ssl_context(tmp_path, monkeypatch):
    import ssl as _ssl
    monkeypatch.setenv("HTTPS_PROXY", "https://127.0.0.1:8888")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    _install_fake_pools(
        monkeypatch,
        lambda m, u, h: _FakePinnedResp(200, {}, (b"\xff\xd8\xff\xe0IMG",)))
    soup, md_dir = _embed_one(tmp_path)
    downloaded, _r = _embed(soup, md_dir)
    assert downloaded == 1
    (manager,) = _FakeProxyManager.instances
    assert manager.args[0] == "https://127.0.0.1:8888"
    ctx = manager.kwargs.get("proxy_ssl_context")
    assert isinstance(ctx, _ssl.SSLContext)

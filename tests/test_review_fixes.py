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
            [_img(1, "a.jpg", b"IMG", url="https://e/a.jpg")])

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
    # fixture's fake page is avoided by patching collect_posts.
    async def fake_collect(page, username, start_year, end_year, pbar):
        return [post20, post21]

    monkeypatch.setattr(lj_archiver, "collect_posts", fake_collect)
    code = asyncio.run(lj_archiver.run(args))
    err = capsys.readouterr().err
    assert "1 downloaded" in err
    assert "2 downloaded" not in err

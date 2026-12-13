import hashlib
import re
import zipfile

import lj_archiver


def _img(ordinal, name, data, url="https://example.com/x.jpg",
         status="downloaded"):
    return {"ordinal": ordinal, "source_url": url, "local_name": name,
            "status": status, "data": data,
            "error": "" if status == "downloaded" else "HTTP 404",
            "attempts": 1}


def _seed_year(tmp_path, year, posts):
    store = lj_archiver.YearEpubStore(tmp_path, year)
    ids = []
    for url, title, date, html, images in posts:
        ids.append(store.upsert_post(
            {"url": url, "title": title, "date": date, "html": html},
            images))
    store.close()
    return ids


def _chapter(zf, pid):
    names = [n for n in zf.namelist() if n.endswith(f"{pid}.xhtml")]
    assert names
    return zf.read(names[0]).decode("utf-8")


def _nav_text(zf):
    names = [n for n in zf.namelist()
             if n.endswith("nav.xhtml") or n.endswith(".ncx")]
    return "\n".join(zf.read(n).decode("utf-8") for n in names)


def test_two_years_independent_books_chronological(tmp_path):
    ids24 = _seed_year(tmp_path, 2024, [
        ("https://x/b.html", "Beta", "2024-06-01 10:00", "<p>b</p>", []),
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", "<p>a</p>", []),
    ])
    ids25 = _seed_year(tmp_path, 2025, [
        ("https://x/c.html", "Gamma", "2025-03-01 10:00", "<p>c</p>", []),
    ])
    r24 = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids24)
    r25 = lj_archiver.build_year_epub(tmp_path, "alice", 2025, ids25)
    assert r24["status"] == r25["status"] == "SUCCESS"
    assert r24["path"] == tmp_path / "epub" / "2024" / "alice.2024.epub"
    assert r25["path"] == tmp_path / "epub" / "2025" / "alice.2025.epub"

    with zipfile.ZipFile(r24["path"]) as zf:
        book = "\n".join(zf.read(n).decode("utf-8", "ignore")
                         for n in zf.namelist() if n.endswith(".xhtml"))
        assert "Alpha" in book and "Beta" in book
        assert "Gamma" not in book
        # chronological spine: Alpha (Jan) before Beta (Jun)
        nav = _nav_text(zf)
        assert nav.index("Alpha") < nav.index("Beta")
        # monthly TOC sections present
        assert "2024-01" in nav and "2024-06" in nav
        assert "January" in nav and "June" in nav
    with zipfile.ZipFile(r25["path"]) as zf:
        book = "\n".join(zf.read(n).decode("utf-8", "ignore")
                         for n in zf.namelist() if n.endswith(".xhtml"))
        assert "Gamma" in book and "Alpha" not in book


def test_shared_identical_image_embedded_once(tmp_path):
    data = b"SHARED-IMG"
    sha = hashlib.sha256(data).hexdigest()
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/1.html", "One", "2024-01-01 10:00",
         '<p><img src="./images/p1.jpg"></p>',
         [_img(1, "p1.jpg", data, url="https://e/1.jpg")]),
        ("https://x/2.html", "Two", "2024-01-02 10:00",
         '<p><img src="./images/p2.jpg"></p>',
         [_img(1, "p2.jpg", data, url="https://e/2.jpg")]),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    assert report["images_embedded"] == 1
    with zipfile.ZipFile(report["path"]) as zf:
        assert _chapter(zf, ids[0]).count(f"images/{sha}.jpg") == 1
        assert _chapter(zf, ids[1]).count(f"images/{sha}.jpg") == 1
        names = [n for n in zf.namelist() if n.endswith(f"{sha}.jpg")]
        assert len(names) == 1


def test_rebuild_one_year_leaves_other_book_untouched(tmp_path):
    ids24 = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", "<p>a</p>", [])])
    ids25 = _seed_year(tmp_path, 2025, [
        ("https://x/c.html", "Gamma", "2025-03-01 10:00", "<p>c</p>", [])])
    r24 = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids24)
    before = r24["path"].read_bytes()
    r25 = lj_archiver.build_year_epub(tmp_path, "alice", 2025, ids25)
    assert r25["status"] == "SUCCESS"
    # rebuild 2025 again: 2024 bytes unchanged
    lj_archiver.build_year_epub(tmp_path, "alice", 2025, ids25)
    assert r24["path"].read_bytes() == before


def test_corrupt_entry_fails_and_preserves_previous_book(tmp_path):
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", "<p>a</p>", [])])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    book = report["path"]
    before = book.read_bytes()
    # Corrupt the stored html so content hash no longer matches.
    store = lj_archiver.YearEpubStore(tmp_path, 2024)
    with store._conn:
        store._conn.execute(
            "UPDATE posts SET html = '<p>tampered</p>' WHERE id = ?",
            (ids[0],))
    store.close()
    report2 = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report2["status"] == "FAILED"
    assert ids[0] in report2["error"]
    assert book.read_bytes() == before


def test_missing_db_fails_no_book_created(tmp_path):
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2030, ["nope"])
    assert report["status"] == "FAILED"
    assert not lj_archiver.epub_book_path(tmp_path, "alice", 2030).exists()


def test_empty_expected_no_book(tmp_path):
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, [])
    assert report["status"] == "FAILED"
    assert not lj_archiver.epub_book_path(tmp_path, "alice", 2024).exists()


def test_unavailable_images_counted_book_still_builds(tmp_path):
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00",
         '<p>a <img src="https://e/gone.jpg"></p>',
         [_img(1, "gone.jpg", None, url="https://e/gone.jpg",
               status="unavailable")]),
    ])
    report = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    assert report["status"] == "SUCCESS"
    assert report["images_embedded"] == 0
    assert report["images_unavailable"] == 1
    with zipfile.ZipFile(report["path"]) as zf:
        chapter = _chapter(zf, ids[0])
        # unavailable image -> in-book placeholder, no external src
        assert f"images/{lj_archiver.PLACEHOLDER_IMAGE_NAME}" in chapter
        assert "https://e/gone.jpg" not in chapter
        names = [n for n in zf.namelist()
                 if n.endswith(lj_archiver.PLACEHOLDER_IMAGE_NAME)]
        assert len(names) == 1


def test_stable_chapter_filenames_and_deterministic_identifier(tmp_path):
    ids = _seed_year(tmp_path, 2024, [
        ("https://x/a.html", "Alpha", "2024-01-01 10:00", "<p>a</p>", [])])
    r1 = lj_archiver.build_year_epub(tmp_path, "alice", 2024, ids)
    with zipfile.ZipFile(r1["path"]) as zf:
        assert any(n.endswith(f"{ids[0]}.xhtml") for n in zf.namelist())
        opf = [n for n in zf.namelist() if n.endswith(".opf")][0]
        opf_text = zf.read(opf).decode("utf-8")
        assert "lj-archive-alice-2024" in opf_text
        assert "alice.2024" not in opf_text.split("lj-archive-alice-2024")[0][-20:]

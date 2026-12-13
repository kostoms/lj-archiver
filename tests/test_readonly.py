"""Task 9: read-only understands the yearly SQLite layout, modifies nothing."""
import asyncio
import hashlib
import json

import lj_archiver
from test_archive_post import URL, FakeContext
from test_epub_storage import ENTRY, _write_legacy


def _snapshot(root, exclude_logs=True):
    snap = {}
    for p in sorted(root.rglob("*")):
        if p.is_dir():
            continue
        rel = str(p.relative_to(root))
        if exclude_logs and rel.startswith("logs/"):
            continue
        snap[rel] = p.read_bytes()
    return snap


def _seed_db(tmp_path, tamper=False):
    data = b"IMG-BYTES"
    store = lj_archiver.YearEpubStore(tmp_path, 2020)
    pid = store.upsert_post(
        {"url": URL, "title": "T", "date": "2020-01-01 10:00",
         "html": '<p>x <img src="./images/2020-01-01-1.jpg"></p>'},
        [{"ordinal": 1, "source_url": "https://example.com/a.jpg",
          "local_name": "2020-01-01-1.jpg", "status": "downloaded",
          "data": data, "error": "", "attempts": 1}],
    )
    store.close()
    if tamper:
        sha = hashlib.sha256(data).hexdigest()
        media = (tmp_path / "epub" / "2020" / "epub-data" / "images"
                 / f"{sha}.jpg")
        media.write_bytes(b"tampered")
    return pid


def _run_archive(ctx, cp, tmp_path, **flags):
    kwargs = {"pdf": False, "md": False, "epub": False, "warc": False,
              "pdfa": False, "read_only": True}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        ctx,
        {"url": URL, "date": "2020-01-01", "time": "10:00", "title": "T"},
        tmp_path, cp, pbar=_StubPBar(), **kwargs))


class _StubPBar:
    def set_description(self, *a, **k):
        pass


def test_readonly_complete_db_entry_true_tree_unchanged(tmp_path):
    _seed_db(tmp_path)
    cp = lj_archiver._empty_checkpoint()
    before = _snapshot(tmp_path)
    ctx = FakeContext()
    result = _run_archive(ctx, cp, tmp_path, epub=True)
    assert lj_archiver._post_fully_archived(result) is True
    assert result == {"epub": "reused"}
    assert ctx.pages == []
    assert _snapshot(tmp_path) == before


def test_readonly_missing_db_creates_nothing(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    result = _run_archive(FakeContext(), cp, tmp_path, epub=True)
    assert lj_archiver._post_fully_archived(result) is False
    assert result == {"epub": "failed"}
    assert not (tmp_path / "epub").exists()
    assert _snapshot(tmp_path) == {}


def test_readonly_corrupt_media_returns_false(tmp_path):
    _seed_db(tmp_path, tamper=True)
    cp = lj_archiver._empty_checkpoint()
    result = _run_archive(FakeContext(), cp, tmp_path, epub=True)
    assert lj_archiver._post_fully_archived(result) is False


def test_readonly_legacy_only_unmigrated_and_untouched(tmp_path):
    ref = _write_legacy(tmp_path, dict(ENTRY))
    legacy_path = lj_archiver._epub_entry_path(tmp_path, ref["id"])
    legacy_bytes = legacy_path.read_bytes()
    cp = lj_archiver._empty_checkpoint()
    cp["epub_data"] = [dict(ref)]
    before = _snapshot(tmp_path)
    # ENTRY url differs from URL; use its own post info via direct call
    result = asyncio.run(lj_archiver.archive_post(
        FakeContext(),
        {"url": ENTRY["url"], "date": "2020-01-01", "time": "10:00",
         "title": "T"},
        tmp_path, cp, pdf=False, md=False, epub=True, warc=False,
        pdfa=False, read_only=True, pbar=_StubPBar()))
    assert lj_archiver._post_fully_archived(result) is False
    assert not (tmp_path / "epub").exists()  # no migration, no DB created
    assert legacy_path.read_bytes() == legacy_bytes
    assert cp["epub_data"] == [ref]  # checkpoint untouched
    assert _snapshot(tmp_path) == before


def _run_level_setup(tmp_path, monkeypatch, with_book):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    real_build = lj_archiver.build_year_epub
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        store.upsert_post(
            {"url": url, "title": "t", "date": "2020-01-01 10:00",
             "html": "<p>hi</p>"}, [])
    if with_book:
        pid = lj_archiver.epub_entry_id(url, "t", "2020-01-01 10:00")
        report = real_build(tmp_path, "alice", 2020, [pid])
        assert report["status"] == "SUCCESS"
    args = _make_args(tmp_path)
    args.read_only = True
    return args, url


def test_run_readonly_complete_returns_0_checkpoint_unchanged(tmp_path, monkeypatch):
    args, _url = _run_level_setup(tmp_path, monkeypatch, with_book=True)
    # Persist checkpoint exactly as fixtures wrote it, then snapshot.
    before = _snapshot(tmp_path)
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert _snapshot(tmp_path) == before


def test_run_readonly_missing_book_returns_1_nothing_modified(tmp_path, monkeypatch):
    args, _url = _run_level_setup(tmp_path, monkeypatch, with_book=False)
    before = _snapshot(tmp_path)
    assert asyncio.run(lj_archiver.run(args)) == 1
    assert _snapshot(tmp_path) == before


def test_run_readonly_stale_generation_returns_1(tmp_path, monkeypatch):
    # Valid book on disk, but published_generation < source_generation:
    # the book is stale, so read-only must honestly report FAILED.
    args, _url = _run_level_setup(tmp_path, monkeypatch, with_book=True)
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        assert store.source_generation() == 1
        assert store.published_generation() == 1
        store.mark_published(0)
    before = _snapshot(tmp_path)
    assert asyncio.run(lj_archiver.run(args)) == 1
    assert _snapshot(tmp_path) == before


def test_run_readonly_creates_no_logs_dir(tmp_path, monkeypatch):
    args, _url = _run_level_setup(tmp_path, monkeypatch, with_book=True)
    assert args.read_only is True
    assert not (tmp_path / "logs").exists()
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert not (tmp_path / "logs").exists()


def test_run_readonly_never_saves_checkpoint_periodically(tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    posts = [_post(f"https://alice.livejournal.com/2020/01/{i:02d}/{i}.html")
             for i in range(1, 26)]
    _setup_with_posts(tmp_path, monkeypatch, posts,
                      {p["url"]: {"md": "reused"} for p in posts})
    saves = {"n": 0}
    real_save = lj_archiver.save_checkpoint

    def counting_save(base_dir, checkpoint):
        saves["n"] += 1
        return real_save(base_dir, checkpoint)

    monkeypatch.setattr(lj_archiver, "save_checkpoint", counting_save)
    args = _make_args(tmp_path)
    args.read_only = True
    args.epub = False
    args.md = True  # one format must stay enabled (empty selection rejected)
    assert asyncio.run(lj_archiver.run(args)) == 0
    assert saves["n"] == 0
    # checkpoint file still parses and matches the fixture posts
    saved = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text("utf-8"))
    assert saved["posts"] == posts

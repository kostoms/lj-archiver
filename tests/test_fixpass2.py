"""Fix pass 2: refresh masking (C2), PDF/A atomicity (I1), image
validation on retry paths (I2), classify digits (I3), no-DB recovery
years (I4), --retry-failed-only+--read-only (M6), strict rebuild (M8).
"""
import argparse
import asyncio
import hashlib
import subprocess
from pathlib import Path

import lj_archiver
from test_recovery import (
    _Holder, _build_stub, _img_rec, _install_browser, _make_args,
    _seed_checkpoint, _seed_db, _saved_checkpoint,
)

VALID_PDF = b"%PDF-1.4\n<</Type /Page>>\n%%EOF"
VALID_PDF2 = b"%PDF-1.7\n<</Type /Page /Count 1>>\nother\n%%EOF"
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-payload"
HTML_BYTES = b"<html><body>error page</body></html>"
SENTINEL = "2000-01-01T00:00:00+00:00"


def _entry_html(text):
    return f'<html><body><div class="entry-text">{text}</div></body></html>'


def _capture_fp(post, page_html):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(page_html, "html.parser")
    entry = soup.select_one("div.entry-text")
    return lj_archiver.calculate_content_fingerprint({
        "html": str(entry), "comments": "", "title": post["title"],
        "date": post["date"], "time": post["time"], "tags": "",
        "security": "", "images": [],
    })


class _Page:
    def __init__(self, html=None, pdf_raises=False):
        self._html = html or _entry_html("hello EDITED")
        self._pdf_raises = pdf_raises

    async def goto(self, url, **kwargs):
        return None

    async def content(self):
        return self._html

    async def wait_for_timeout(self, ms):
        pass

    async def pdf(self, path=None, **kwargs):
        if self._pdf_raises:
            raise RuntimeError("pdf boom")
        Path(path).write_bytes(VALID_PDF2)

    async def close(self):
        pass


class _Ctx:
    def __init__(self, page):
        self._page = page

    async def new_page(self):
        return self._page


class _Bar:
    def set_description(self, *a, **k):
        pass


async def _embed_stub(soup, md_post_dir, date_str, write_files=True,
                      post_url=""):
    if write_files:
        (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
    return (0, [])


def _post():
    return {"url": "https://alice.livejournal.com/2024/01/15/42.html",
            "date": "2024-01-15", "time": "10:00", "title": "T"}


def _seed_old(tmp_path, post, with_pdfa=False):
    """Complete old archive: DB row + pdf/md files + manifest, old fp."""
    old_fp = _capture_fp(post, _entry_html("hello"))
    year = int(post["date"][:4])
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(post)]
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        store.upsert_post({
            "url": post["url"], "title": post["title"],
            "date": f"{post['date']} {post['time']}",
            "html": "<p>seed</p>", "fingerprint": old_fp,
            "last_checked_at": SENTINEL, "source_status": "ok",
        }, [])
    paths = lj_archiver._post_paths(tmp_path, post, cp)
    paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_pdf_path"].write_bytes(VALID_PDF)
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_md_path"].write_text("old-md-content\n", encoding="utf-8")
    (paths["md_post_dir"] / "images").mkdir(parents=True, exist_ok=True)
    pid = lj_archiver.post_identity_key(post)
    lj_archiver.record_artifact(
        cp, pid, "pdf", hashlib.sha256(VALID_PDF).hexdigest(), old_fp,
        SENTINEL)
    lj_archiver.record_artifact(
        cp, pid, "md",
        hashlib.sha256(b"old-md-content\n").hexdigest(), old_fp, SENTINEL)
    if with_pdfa:
        paths["pdfa_path"].parent.mkdir(parents=True, exist_ok=True)
        paths["pdfa_path"].write_bytes(VALID_PDF)
        lj_archiver.record_artifact(
            cp, pid, "pdfa", hashlib.sha256(VALID_PDF).hexdigest(),
            old_fp, SENTINEL)
    return cp, paths, old_fp


def _db_fp(tmp_path, post):
    year = int(post["date"][:4])
    with lj_archiver.YearEpubStore(
            tmp_path, year, create=False) as store:
        return store.get_post_fingerprint(
            lj_archiver.epub_entry_id(
                post["url"], post["title"],
                f"{post['date']} {post['time']}"))


def _archive(ctx, post, cp, tmp_path, **flags):
    kwargs = {"pdf": False, "md": False, "epub": False, "warc": False,
              "pdfa": False, "read_only": False, "refresh_post": True}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        ctx, dict(post), tmp_path, cp, pbar=_Bar(), **kwargs))


# ---------------------------------------------------------------- C2

def test_c2_refresh_changed_pdf_failure_not_masked(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post()
    cp, paths, old_fp = _seed_old(tmp_path, post)
    ctx = _Ctx(_Page(pdf_raises=True))

    result = _archive(ctx, post, cp, tmp_path, pdf=True, md=True,
                      epub=True)

    assert lj_archiver._post_fully_archived(result) is False
    assert result["pdf"] == "failed"
    pid = lj_archiver.post_identity_key(post)
    assert "pdf" in cp["post_failures"][pid]["formats"]
    assert _db_fp(tmp_path, post) == old_fp
    assert paths["post_pdf_path"].read_bytes() == VALID_PDF


def test_c2_refresh_changed_md_only_write_failure_keeps_fp(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post()
    cp, paths, old_fp = _seed_old(tmp_path, post)
    real_commit = lj_archiver.commit_artifact

    def flaky(path, write_fn, validator=None):
        if str(path).endswith(".md"):
            raise RuntimeError("md write boom")
        return real_commit(path, write_fn, validator)

    monkeypatch.setattr(lj_archiver, "commit_artifact", flaky)
    result = _archive(_Ctx(_Page()), post, cp, tmp_path, md=True)

    assert lj_archiver._post_fully_archived(result) is False
    assert result["md"] == "failed"
    pid = lj_archiver.post_identity_key(post)
    assert "md" in cp["post_failures"][pid]["formats"]
    assert _db_fp(tmp_path, post) == old_fp
    assert paths["post_md_path"].read_text(
        encoding="utf-8") == "old-md-content\n"


def test_c2_refresh_changed_pdfa_from_stale_pdf_not_stamped_new(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    post = _post()
    cp, paths, old_fp = _seed_old(tmp_path, post, with_pdfa=True)

    def convert_stub(pdf_path, pdfa_dir):
        out = Path(pdfa_dir) / Path(pdf_path).name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(VALID_PDF2)
        return out

    monkeypatch.setattr(lj_archiver, "convert_pdf_to_pdfa", convert_stub)
    ctx = _Ctx(_Page(pdf_raises=True))
    result = _archive(ctx, post, cp, tmp_path, pdfa=True)

    assert result["pdfa"] == "failed"
    pid = lj_archiver.post_identity_key(post)
    entry = cp["artifacts"][pid]["pdfa"]
    assert entry["source_fingerprint"] == old_fp
    assert entry["source_fingerprint"] != _capture_fp(
        post, _entry_html("hello EDITED"))
    assert _db_fp(tmp_path, post) == old_fp


# ---------------------------------------------------------------- I1

def _patch_gs(monkeypatch, fake_run):
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/gs" if name == "gs" else None)
    monkeypatch.setattr(lj_archiver.subprocess, "run", fake_run)


def _gs_factory(payload, returncode=0):
    def fake_run(args, **kwargs):
        out = None
        for arg in args:
            if isinstance(arg, str) and arg.startswith("-sOutputFile="):
                out = Path(arg.split("=", 1)[1])
        if out is not None and payload is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(payload)
        return subprocess.CompletedProcess(args, returncode)
    return fake_run


def _seed_pdfa(tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    out_dir = tmp_path / "pdfa"
    out_dir.mkdir(parents=True)
    final = out_dir / "a.pdf"
    final.write_bytes(VALID_PDF)
    return src, out_dir, final


def test_i1_pdfa_gs_failure_preserves_existing(tmp_path, monkeypatch):
    src, out_dir, final = _seed_pdfa(tmp_path)
    _patch_gs(monkeypatch, _gs_factory(b"partial junk", returncode=1))
    assert lj_archiver.convert_pdf_to_pdfa(src, out_dir) is None
    assert final.read_bytes() == VALID_PDF
    assert [p.name for p in out_dir.iterdir()] == ["a.pdf"]


def test_i1_pdfa_gs_timeout_preserves_existing(tmp_path, monkeypatch):
    src, out_dir, final = _seed_pdfa(tmp_path)

    def fake_run(args, **kwargs):
        out = Path([a for a in args if a.startswith(
            "-sOutputFile=")][0].split("=", 1)[1])
        out.write_bytes(b"partial")
        raise subprocess.TimeoutExpired(
            cmd="gs", timeout=kwargs.get("timeout"))

    _patch_gs(monkeypatch, fake_run)
    assert lj_archiver.convert_pdf_to_pdfa(src, out_dir) is None
    assert final.read_bytes() == VALID_PDF
    assert [p.name for p in out_dir.iterdir()] == ["a.pdf"]


def test_i1_pdfa_invalid_output_preserves_existing(tmp_path, monkeypatch):
    src, out_dir, final = _seed_pdfa(tmp_path)
    _patch_gs(monkeypatch, _gs_factory(b"junk-not-pdf"))
    assert lj_archiver.convert_pdf_to_pdfa(src, out_dir) is None
    assert final.read_bytes() == VALID_PDF
    assert [p.name for p in out_dir.iterdir()] == ["a.pdf"]


def test_i1_pdfa_success_replaces_existing(tmp_path, monkeypatch):
    src, out_dir, final = _seed_pdfa(tmp_path)
    _patch_gs(monkeypatch, _gs_factory(VALID_PDF2))
    out = lj_archiver.convert_pdf_to_pdfa(src, out_dir)
    assert Path(out) == final
    assert final.read_bytes() == VALID_PDF2
    assert [p.name for p in out_dir.iterdir()] == ["a.pdf"]


# ---------------------------------------------------------------- I2

def test_i2_retry_pending_rejects_html_bytes(tmp_path, monkeypatch):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    src_url = "https://example.com/a.jpg"
    store = lj_archiver.YearEpubStore(tmp_path, 2020)
    pid = store.upsert_post(
        {"url": url, "title": "T", "date": "2020-01-01 10:00",
         "html": f'<p>x <img src="{src_url}"></p>'},
        [{"ordinal": 1, "source_url": src_url,
          "local_name": "2020-01-01-1.jpg", "status": "retryable_failed",
          "data": None, "error": "HTTP 503", "attempts": 3}])
    media_dir = store.media_dir
    store.close()

    async def fake_fetch(src):
        return {"data": HTML_BYTES, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/html"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [{"url": url, "date": "2020-01-01", "time": "10:00",
                    "title": "T"}]
    counts = asyncio.run(lj_archiver.retry_pending_epub_images(
        tmp_path, cp))
    assert counts == {"retried": 1, "recovered": 0, "still_failed": 1,
                      "recovered_years": set()}
    with lj_archiver.YearEpubStore(
            tmp_path, 2020, create=False) as store:
        row = store.get_post(pid)["images"][0]
    assert row["status"] == "retryable_failed"
    assert "invalid" in (row.get("last_error") or "")
    assert not row.get("image_sha256")
    media_files = [p for p in media_dir.rglob("*") if p.is_file()] \
        if media_dir.exists() else []
    assert media_files == []


def test_i2_recovery_rejects_html_bytes(tmp_path, monkeypatch):
    _install_browser(monkeypatch, _Holder())
    info = {"url": "https://alice.livejournal.com/2024/02/02/3.html",
            "date": "2024-02-02", "time": "10:00", "title": "T"}
    src_url = "https://example.com/a.jpg"
    pid = _seed_db(
        tmp_path, 2024, info, f'<p>x <img src="{src_url}"></p>',
        images=[_img_rec(1, src_url, status="retryable_failed",
                         data=None, error="HTTP 503", attempts=3,
                         kind="transient", consumers="epub")])
    _seed_checkpoint(tmp_path, [info])

    async def fake_fetch(src):
        return {"data": HTML_BYTES, "status": "downloaded", "error": "",
                "attempts": 1, "declared_mime": "text/html"}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_make_args(tmp_path)))
    assert code == 1
    assert built == []
    with lj_archiver.YearEpubStore(
            tmp_path, 2024, create=False) as store:
        row = store.get_post(pid)["images"][0]
    assert row["status"] == "retryable_failed"
    assert "invalid" in (row.get("last_error") or "")
    assert not row.get("image_sha256")


# ---------------------------------------------------------------- I3

def test_i3_classify_timeout_url_with_post_id_is_transient():
    text = ("Timeout 30000ms exceeded navigating to "
            "https://www.livejournal.com/users/x/140404.html")
    assert lj_archiver.classify_failure("pdf", message=text) == "transient"
    assert lj_archiver.classify_failure(
        "pdf", exception=RuntimeError(text)) == "transient"


def test_i3_classify_http_404_text_is_permanent():
    assert lj_archiver.classify_failure(
        "pdf", message="HTTP 404 Not Found") == "permanent"
    assert lj_archiver.classify_failure(
        "pdf", message="request failed: status 410") == "permanent"
    assert lj_archiver.classify_failure(
        "pdf", message="HTTP 403 Forbidden") == "blocked"


# ---------------------------------------------------------------- I4

def _no_db_args(tmp_path, **over):
    return _make_args(tmp_path, **over)


def test_i4_recovery_no_db_year_attempts_post(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info = {"url": "https://alice.livejournal.com/2024/01/15/3.html",
            "date": "2024-01-15", "time": "10:00", "title": "T"}
    _seed_checkpoint(tmp_path, [info],
                     [(info, "pdf", "boom", "transient")])
    assert not lj_archiver.epub_db_path(tmp_path, 2024).exists()
    calls = []

    async def fake_post(context, post_info, base_dir, checkpoint, **kw):
        calls.append(dict(post_info))
        pid = lj_archiver.post_identity_key(post_info)
        lj_archiver.clear_format_failure(checkpoint, pid, "pdf")
        return {"pdf": "created"}

    monkeypatch.setattr(lj_archiver, "archive_post", fake_post)
    monkeypatch.setattr(
        lj_archiver, "collect_due_months",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("calendar must not run")))
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_no_db_args(tmp_path)))
    assert code == 0
    assert [c["url"] for c in calls] == [info["url"]]
    assert built == []
    assert holder.all_gotos() == []
    assert _saved_checkpoint(tmp_path)["post_failures"] == {}


def test_i4_recovery_no_db_year_failure_exit1(tmp_path, monkeypatch):
    _install_browser(monkeypatch, _Holder())
    info = {"url": "https://alice.livejournal.com/2024/01/15/3.html",
            "date": "2024-01-15", "time": "10:00", "title": "T"}
    _seed_checkpoint(tmp_path, [info],
                     [(info, "pdf", "boom", "transient")])
    calls = []

    async def fake_post(context, post_info, base_dir, checkpoint, **kw):
        calls.append(dict(post_info))
        pid = lj_archiver.post_identity_key(post_info)
        lj_archiver.record_format_failure(
            checkpoint, pid, post_info["url"], "pdf", "still boom",
            kind="transient")
        return {"pdf": "failed"}

    monkeypatch.setattr(lj_archiver, "archive_post", fake_post)
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(_no_db_args(tmp_path)))
    assert code == 1
    assert [c["url"] for c in calls] == [info["url"]]
    assert built == []


# ---------------------------------------------------------------- M6

def test_m6_retry_failed_only_read_only_rejected(tmp_path, monkeypatch):
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    checkpoint_path = tmp_path / lj_archiver.CHECKPOINT_FILE
    import json
    checkpoint_path.write_text(json.dumps(cp), encoding="utf-8")
    before = checkpoint_path.read_bytes()

    def explode():
        raise AssertionError("playwright must never start")

    monkeypatch.setattr(lj_archiver, "async_playwright", explode)
    args = argparse.Namespace(
        output=str(tmp_path), retry_failed_only=True, read_only=True)
    code = asyncio.run(lj_archiver.run(args))
    assert code == 1
    assert checkpoint_path.read_bytes() == before
    written = [str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")
               if p.is_file() and not str(p.relative_to(tmp_path))
               .startswith("logs/")]
    assert written == [lj_archiver.CHECKPOINT_FILE]


# ---------------------------------------------------------------- M8

def test_m8_strict_rebuilds_current_year_before_stop(tmp_path, monkeypatch):
    holder = _install_browser(monkeypatch, _Holder())
    info24 = {"url": "https://alice.livejournal.com/2024/01/01/1.html",
              "date": "2024-01-01", "time": "10:00", "title": "T"}
    info25 = {"url": "https://alice.livejournal.com/2025/01/01/2.html",
              "date": "2025-01-01", "time": "10:00", "title": "T"}
    good = "https://example.com/good.jpg"
    bad = "https://example.com/bad.jpg"
    later = "https://example.com/later.jpg"
    _seed_db(tmp_path, 2024, info24, "<p>x</p>", images=[
        _img_rec(1, good, status="retryable_failed", data=None,
                 error="HTTP 503", attempts=3, kind="transient",
                 consumers="epub"),
        _img_rec(2, bad, status="retryable_failed", data=None,
                 error="HTTP 503", attempts=3, kind="transient",
                 consumers="epub"),
    ])
    _seed_db(tmp_path, 2025, info25, "<p>y</p>", images=[
        _img_rec(1, later, status="retryable_failed", data=None,
                 error="HTTP 503", attempts=3, kind="transient",
                 consumers="epub"),
    ])
    _seed_checkpoint(tmp_path, [info24, info25])
    calls = []

    async def fake_fetch(src):
        calls.append(src)
        if src == bad:
            return {"data": None, "status": "retryable_failed",
                    "error": "HTTP 503", "attempts": 1}
        return {"data": JPEG, "status": "downloaded", "error": "",
                "attempts": 1}

    monkeypatch.setattr(lj_archiver, "_fetch_image", fake_fetch)
    built = []
    _build_stub(monkeypatch, built)
    code = asyncio.run(lj_archiver.run(
        _make_args(tmp_path, strict=True)))
    assert code == 1
    assert built == [2024]
    assert calls == [good, bad]

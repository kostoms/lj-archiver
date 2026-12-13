import asyncio
from pathlib import Path

import pytest

import lj_archiver


URL = "https://u.livejournal.com/2020/01/01/1.html"
POST_INFO = {
    "url": URL,
    "date": "2020-01-01",
    "time": "10:00",
    "title": "T",
}
NOW = "2026-01-01T00:00:00+00:00"


class _TimeoutBoom(Exception):
    pass


@pytest.mark.parametrize("kwargs,expected", [
    ({"status": 404}, "permanent"),
    ({"status": 410}, "permanent"),
    ({"message": "HTTP 404 Not Found"}, "permanent"),
    ({"message": "gone: 410"}, "permanent"),
    ({"status": 500}, "transient"),
    ({"status": 503}, "transient"),
    ({"status": 429}, "transient"),
    ({"status": 408}, "transient"),
    ({"status": 425}, "transient"),
    ({"message": "please solve the captcha"}, "blocked"),
    ({"message": "login required"}, "blocked"),
    ({"message": "401 unauthorized"}, "blocked"),
    ({"message": "403 Forbidden"}, "blocked"),
    ({"status": 403}, "blocked"),
    ({"status": 401}, "blocked"),
    ({"message": "adult content confirmation"}, "blocked"),
    ({"message": "Access Denied"}, "blocked"),
    ({"message": "bad credentials"}, "blocked"),
    ({"message": "entry selector missing"}, "suspect"),
    ({"message": "unexpected layout"}, "suspect"),
    ({"exception": OSError("disk full")}, "transient"),
    ({"exception": TimeoutError("timed out")}, "transient"),
    ({"exception": _TimeoutBoom("slow")}, "transient"),
    ({"exception": RuntimeError("boom")}, "transient"),
    ({"message": "boom"}, "transient"),
    # Ordering: permanent and blocked win over suspect; a transient
    # status wins over suspect markers too.
    ({"status": 404, "message": "entry selector missing"}, "permanent"),
    ({"message": "login entry selector"}, "blocked"),
    ({"status": 500, "message": "unexpected layout"}, "transient"),
])
def test_classify_failure_matrix(kwargs, expected):
    assert lj_archiver.classify_failure("pdf", **kwargs) == expected


def test_failure_kinds_set():
    assert lj_archiver.FAILURE_KINDS == {
        "transient", "permanent", "blocked", "suspect"}


def test_failure_backoff_seconds(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 60)
    assert lj_archiver.failure_backoff_seconds(1) == 60
    assert lj_archiver.failure_backoff_seconds(2) == 120
    assert lj_archiver.failure_backoff_seconds(3) == 240
    assert lj_archiver.failure_backoff_seconds(100) == 3600


def test_record_format_failure_attempts_and_retry(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 60)
    cp = lj_archiver._empty_checkpoint()
    pid = lj_archiver.post_identity_key(POST_INFO)

    lj_archiver.record_format_failure(
        cp, pid, URL, "pdf", "boom", now=NOW)
    rec = cp["post_failures"][pid]
    assert rec["url"] == URL
    assert rec["first_failed"] == NOW
    fmt_rec = rec["formats"]["pdf"]
    assert fmt_rec["kind"] == "transient"
    assert fmt_rec["attempts"] == 1
    assert fmt_rec["last_error"] == "boom"
    assert fmt_rec["last_try"] == NOW
    assert fmt_rec["next_retry_at"] == "2026-01-01T00:01:00+00:00"
    assert URL in cp["failed"]

    lj_archiver.record_format_failure(
        cp, pid, URL, "pdf", "boom again", now=NOW)
    fmt_rec = cp["post_failures"][pid]["formats"]["pdf"]
    assert fmt_rec["attempts"] == 2
    assert fmt_rec["last_error"] == "boom again"
    assert fmt_rec["next_retry_at"] == "2026-01-01T00:02:00+00:00"
    # first_failed is preserved; legacy list is not duplicated.
    assert cp["post_failures"][pid]["first_failed"] == NOW
    assert cp["failed"] == [URL]


def test_record_format_failure_permanent_and_blocked_no_retry(
    monkeypatch
):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 60)
    cp = lj_archiver._empty_checkpoint()
    pid = lj_archiver.post_identity_key(POST_INFO)

    lj_archiver.record_format_failure(
        cp, pid, URL, "pdf", "not found", status=404, now=NOW)
    fmt_rec = cp["post_failures"][pid]["formats"]["pdf"]
    assert fmt_rec["kind"] == "permanent"
    assert fmt_rec["next_retry_at"] is None

    lj_archiver.record_format_failure(
        cp, pid, URL, "md", "captcha wall", now=NOW)
    fmt_rec = cp["post_failures"][pid]["formats"]["md"]
    assert fmt_rec["kind"] == "blocked"
    assert fmt_rec["next_retry_at"] is None


def test_record_format_failure_derives_post_id(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 60)
    cp = lj_archiver._empty_checkpoint()
    lj_archiver.record_format_failure(
        cp, None, URL, "warc", "boom", now=NOW)
    pid = lj_archiver.post_identity_key({"url": URL})
    assert pid in cp["post_failures"]
    assert cp["post_failures"][pid]["formats"]["warc"]["attempts"] == 1


def test_clear_format_failure_only_corresponding(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 60)
    cp = lj_archiver._empty_checkpoint()
    pid = lj_archiver.post_identity_key(POST_INFO)
    lj_archiver.record_format_failure(cp, pid, URL, "pdf", "x", now=NOW)
    lj_archiver.record_format_failure(cp, pid, URL, "md", "y", now=NOW)

    lj_archiver.clear_format_failure(cp, pid, "pdf")
    assert "pdf" not in cp["post_failures"][pid]["formats"]
    assert "md" in cp["post_failures"][pid]["formats"]
    assert URL in cp["failed"]

    lj_archiver.clear_format_failure(cp, pid, "md")
    assert pid not in cp["post_failures"]
    assert URL not in cp["failed"]


def test_clear_format_failure_removes_legacy_dict_entry():
    cp = lj_archiver._empty_checkpoint()
    pid = lj_archiver.post_identity_key(POST_INFO)
    cp["post_failures"][pid] = {
        "url": URL, "first_failed": NOW,
        "formats": {"pdf": {"kind": "transient", "attempts": 1,
                            "last_error": "x", "last_try": NOW,
                            "next_retry_at": None}},
    }
    cp["failed"] = [{"url": URL, "reason": "old"}]
    lj_archiver.clear_format_failure(cp, pid, "pdf")
    assert pid not in cp["post_failures"]
    assert cp["failed"] == []


@pytest.mark.parametrize("fmt_rec,now,expected", [
    ({"kind": "transient",
      "next_retry_at": "2026-01-02T00:00:00+00:00"}, NOW, False),
    ({"kind": "transient",
      "next_retry_at": "2025-12-31T00:00:00+00:00"}, NOW, True),
    ({"kind": "suspect",
      "next_retry_at": "2025-12-31T00:00:00+00:00"}, NOW, True),
    ({"kind": "permanent", "next_retry_at": None}, NOW, False),
    ({"kind": "blocked", "next_retry_at": None}, NOW, False),
    ({"kind": "transient", "next_retry_at": None}, NOW, True),
    ({"kind": "suspect", "next_retry_at": None}, NOW, True),
])
def test_failure_retry_due(fmt_rec, now, expected):
    assert lj_archiver.failure_retry_due(fmt_rec, now=now) is expected


def test_pending_failures_summary_lines():
    import argparse

    cp = lj_archiver._empty_checkpoint()
    pid1 = lj_archiver.post_identity_key(POST_INFO)
    url2 = "https://u.livejournal.com/2020/01/02/2.html"
    pid2 = lj_archiver.post_identity_key({"url": url2})
    lj_archiver.record_format_failure(
        cp, pid1, URL, "pdf", "x", kind="transient", now=NOW)
    lj_archiver.record_format_failure(
        cp, pid1, URL, "md", "x", kind="transient", now=NOW)
    lj_archiver.record_format_failure(
        cp, pid2, url2, "pdf", "x", kind="transient", now=NOW)
    lj_archiver.record_format_failure(
        cp, pid2, url2, "md", "gone", kind="permanent", now=NOW)

    stats = lj_archiver.FormatStats()
    args = argparse.Namespace(pdf=True, md=True, epub=False,
                              warc=False, pdfa=False)
    lines = lj_archiver.format_summary(
        stats, [], "/tmp/arch", args, checkpoint=cp)
    text = "\n".join(lines)
    assert "Pending failures:" in text
    assert "transient: 2 posts (pdf: 2, md: 1)" in text
    assert "permanent: 1 posts (md: 1)" in text

    lines = lj_archiver.format_summary(
        stats, [], "/tmp/arch", args,
        checkpoint=lj_archiver._empty_checkpoint())
    assert "Pending failures:" not in "\n".join(lines)


# --- archive_post integration (T14) -------------------------------------------

POST_HTML = '<html><body><div class="entry-text">hello</div></body></html>'


class FakePage:
    def __init__(self, html=POST_HTML, pdf_raises=False):
        self._html = html
        self._pdf_raises = pdf_raises
        self.url = ""
        self.pdf_calls = []

    async def goto(self, url, **kwargs):
        self.url = url

    async def content(self):
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def pdf(self, path=None, **kwargs):
        self.pdf_calls.append(path)
        if self._pdf_raises:
            raise RuntimeError("pdf failed")
        Path(path).write_bytes(b"%PDF-1.4\n<</Type /Page>>\n%%EOF")

    async def close(self):
        pass


class FakeContext:
    def __init__(self, page_factory=None):
        self._page_factory = page_factory or FakePage
        self.pages = []

    async def new_page(self):
        page = self._page_factory()
        self.pages.append(page)
        return page


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


async def _embed_stub(soup, md_post_dir, date_str, write_files=True, post_url=""):
    if write_files:
        (Path(md_post_dir) / "images").mkdir(parents=True, exist_ok=True)
    return (0, [])


def _run_archive(context, checkpoint, base_dir, **flags):
    kwargs = {"pdf": False, "md": False, "epub": False, "warc": False,
              "pdfa": False, "read_only": False}
    kwargs.update(flags)
    return asyncio.run(lj_archiver.archive_post(
        context, dict(POST_INFO), base_dir, checkpoint,
        pbar=StubPBar(), **kwargs))


def test_archive_post_pdf_failure_records_only_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    cp = lj_archiver._empty_checkpoint()
    ctx = FakeContext(lambda: FakePage(pdf_raises=True))

    result = _run_archive(ctx, cp, tmp_path, pdf=True, md=True, warc=True)

    assert lj_archiver._post_fully_archived(result) is False
    assert result == {"pdf": "failed", "md": "created", "warc": "created"}
    pid = lj_archiver.post_identity_key(POST_INFO)
    formats = cp["post_failures"][pid]["formats"]
    assert set(formats) == {"pdf"}
    assert formats["pdf"]["attempts"] == 1
    assert formats["pdf"]["kind"] == "transient"
    assert URL in cp["failed"]


def test_archive_post_success_clears_preseeded_pdf_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(lj_archiver, "embed_images_and_save", _embed_stub)
    monkeypatch.setenv("LJ_IMAGE_PROXY", "system")
    cp = lj_archiver._empty_checkpoint()
    pid = lj_archiver.post_identity_key(POST_INFO)
    lj_archiver.record_format_failure(cp, pid, URL, "pdf", "old", now=NOW)
    assert pid in cp["post_failures"]

    result = _run_archive(FakeContext(), cp, tmp_path, pdf=True)

    assert lj_archiver._post_fully_archived(result) is True
    assert pid not in cp["post_failures"]
    assert URL not in cp["failed"]

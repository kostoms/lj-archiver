"""H4 (reviews 8.1/8.2 leftovers): checkpoint pending for
PDF/WARC-only configs, --strict-comments, best-effort PDFA_def.ps,
module-level env numeric guards. Offline via fake browser pages.
"""
import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import lj_archiver
from test_run import _make_args, _post, _setup_with_posts

SENTINEL = "2020-01-01T00:00:00+00:00"
PAST = "2020-01-01T00:00:00+00:00"
OLD_PDF = b"%PDF-1.4\n%OLD\n<</Type /Page>>\n%%EOF"
POST = {
    "url": "https://alice.livejournal.com/2024/03/10/42.html",
    "date": "2024-03-10", "time": "10:00", "title": "T",
}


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


OLD_FP = _capture_fp(POST, _entry_html("hello"))
NEW_FP = _capture_fp(POST, _entry_html("hello EDITED"))


class _Holder:
    def __init__(self):
        self.spec = {}
        self.pages = []
        self.gotos = []
        self.set_contents = []
        self.pdf_calls = 0
        self.pdf_failures = 0
        self.warc_fail = False
        self.built = []


class FakePage:
    def __init__(self, holder):
        self.holder = holder
        self._html = _entry_html("hello")
        self.url = ""

    async def goto(self, url, **kwargs):
        self.holder.gotos.append(url)
        self.url = url
        self._html = self.holder.spec.get(url, _entry_html("hello"))
        return None

    async def content(self):
        return self._html

    async def set_content(self, html):
        self.holder.set_contents.append(html)
        self._html = html

    async def wait_for_timeout(self, ms):
        pass

    async def pdf(self, path=None, **kwargs):
        self.holder.pdf_calls += 1
        if self.holder.pdf_failures > 0:
            self.holder.pdf_failures -= 1
            raise RuntimeError("pdf commit failed")
        digest = hashlib.sha256(
            self._html.encode("utf-8")).hexdigest()[:16]
        data = f"%PDF-1.4\n%{digest}\n<</Type /Page>>\n%%EOF".encode()
        if path:
            Path(path).write_bytes(data)

    async def close(self):
        pass


def _install(monkeypatch, holder):
    class FakeContext:
        def __init__(self):
            self.routes = []
            self.websocket_routes = []

        async def route(self, pattern, handler):
            self.routes.append((pattern, handler))

        async def route_web_socket(self, pattern, handler):
            self.websocket_routes.append((pattern, handler))

        async def new_page(self):
            page = FakePage(holder)
            holder.pages.append(page)
            return page

        async def close(self):
            pass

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

    class AsyncCM:
        async def __aenter__(self):
            return FakePW()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(lj_archiver, "async_playwright", AsyncCM)

    async def fake_login(*args, **kwargs):
        return True

    monkeypatch.setattr(lj_archiver, "login", fake_login)

    def fake_build(base_dir, username, year, expected):
        holder.built.append(year)
        return {"year": year, "status": "SUCCESS",
                "chapters": len(expected), "images_embedded": 0,
                "images_unavailable": 0, "path": None, "error": None}

    monkeypatch.setattr(lj_archiver, "build_year_epub", fake_build)
    monkeypatch.setattr(lj_archiver, "DEFAULT_RATE_LIMIT", 0)
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)

    real_warc = lj_archiver.write_warc

    def flaky_warc(path, url, html, date_iso):
        if holder.warc_fail:
            raise RuntimeError("warc write failed")
        return real_warc(path, url, html, date_iso)

    monkeypatch.setattr(lj_archiver, "write_warc", flaky_warc)


def _install_collect(monkeypatch):
    async def fake_collect(page, base_url, checkpoint, cpath, username,
                           start_year, end_year, **kwargs):
        return [dict(POST)]

    monkeypatch.setattr(lj_archiver, "collect_due_months", fake_collect)


def _reset(holder):
    holder.gotos.clear()
    holder.set_contents.clear()
    holder.pages.clear()
    holder.built.clear()
    holder.pdf_calls = 0


def _args(tmp_path, **over):
    ns = argparse.Namespace(
        output=str(tmp_path), verbose=False,
        start_year=2024, end_year=2024,
        pdf=True, md=False, epub=False, warc=False, pdfa=False,
        read_only=False, headless=True,
        username="alice", password="secret",
        refresh_months=0, rescan=None,
        refresh_posts_days=0, refresh_posts_all=False, strict=False,
        retry_failed_only=False, retry_permanent=False,
    )
    for key, value in over.items():
        setattr(ns, key, value)
    return ns


def _paths(tmp_path):
    cp = lj_archiver._empty_checkpoint()
    cp["posts"] = [dict(POST)]
    return lj_archiver._post_paths(tmp_path, POST, cp)


def _seed_pdf_only(tmp_path):
    """Old PDF + manifest OLD_FP, deliberately NO yearly DB."""
    paths = _paths(tmp_path)
    paths["post_pdf_path"].parent.mkdir(parents=True, exist_ok=True)
    paths["post_pdf_path"].write_bytes(OLD_PDF)
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    identity = lj_archiver.post_identity_key(POST)
    lj_archiver.record_artifact(
        cp, identity, "pdf",
        lj_archiver._sha256_file(paths["post_pdf_path"]), OLD_FP, PAST)
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    return paths


def _seed_warc_only(tmp_path):
    paths = _paths(tmp_path)
    paths["warc_path"].parent.mkdir(parents=True, exist_ok=True)
    lj_archiver.write_warc(
        paths["warc_path"], POST["url"], _entry_html("hello"),
        "2024-03-10T10:00:00Z")
    cp = lj_archiver._empty_checkpoint()
    cp["meta"] = {"username": "alice"}
    cp["posts"] = [dict(POST)]
    identity = lj_archiver.post_identity_key(POST)
    lj_archiver.record_artifact(
        cp, identity, "warc",
        lj_archiver._sha256_file(paths["warc_path"]), OLD_FP, PAST)
    (tmp_path / lj_archiver.CHECKPOINT_FILE).write_text(
        json.dumps(cp), encoding="utf-8")
    return paths


def _load_cp(tmp_path):
    return json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))


def _log_text(tmp_path):
    log_dir = tmp_path / "logs"
    if not log_dir.is_dir():
        return ""
    return "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in sorted(log_dir.glob("*.log")))


# --------------------------------------------------------- Item 1: pending

def test_stored_fingerprint_fallback_manifest():
    cp = lj_archiver._empty_checkpoint()
    pid = lj_archiver.post_identity_key(POST)
    cp["artifacts"][pid] = {
        "pdf": {"source_fingerprint": OLD_FP},
        "warc": {"source_fingerprint": NEW_FP},
    }
    # Prefer pdf over warc when the DB store is unavailable.
    assert lj_archiver._stored_fingerprint_for(cp, pid, None) == OLD_FP
    cp["artifacts"][pid] = {"warc": {"source_fingerprint": NEW_FP}}
    assert lj_archiver._stored_fingerprint_for(cp, pid, None) == NEW_FP
    assert lj_archiver._stored_fingerprint_for(cp, "nope", None) is None


def test_pdf_only_partial_failure_checkpoint_pending_then_recovery(
        tmp_path, monkeypatch):
    holder = _Holder()
    holder.spec[POST["url"]] = _entry_html("hello EDITED")
    _install(monkeypatch, holder)
    _install_collect(monkeypatch)
    paths = _seed_pdf_only(tmp_path)
    identity = lj_archiver.post_identity_key(POST)

    holder.pdf_failures = 1
    code = asyncio.run(lj_archiver.run(
        _args(tmp_path, refresh_posts_all=True)))
    assert code == 1
    assert paths["post_pdf_path"].read_bytes() == OLD_PDF  # preserved
    saved = _load_cp(tmp_path)
    pend = saved["pending_revisions"][identity]
    assert pend["fingerprint"] == NEW_FP
    assert "EDITED" in pend["html"]
    assert pend["url"] == POST["url"]
    assert pend["captured_at"]
    assert "pdf" in saved["post_failures"][identity]["formats"]
    assert not lj_archiver.epub_db_path(tmp_path, 2024).exists()

    # Recovery (pdf-only): regenerates locally, zero LJ visits.
    _reset(holder)

    def explode(*a, **k):
        raise AssertionError("calendar must not run in recovery")

    monkeypatch.setattr(lj_archiver, "collect_due_months", explode)
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, start_year=2025, end_year=2025,
        retry_failed_only=True)))
    assert code == 0
    assert holder.gotos == []
    assert any("EDITED" in c for c in holder.set_contents)
    assert paths["post_pdf_path"].read_bytes() != OLD_PDF
    saved = _load_cp(tmp_path)
    assert not saved.get("pending_revisions")
    assert saved["artifacts"][identity]["pdf"][
        "source_fingerprint"] == NEW_FP
    assert "Pending revisions promoted: 1" in _log_text(tmp_path)

    # Subsequent normal run: preflight complete, post never reopened.
    _reset(holder)
    _install_collect(monkeypatch)
    code = asyncio.run(lj_archiver.run(_args(tmp_path)))
    assert code == 0
    assert holder.gotos == []


def test_warc_only_partial_failure_checkpoint_pending_then_recovery(
        tmp_path, monkeypatch):
    holder = _Holder()
    holder.spec[POST["url"]] = _entry_html("hello EDITED")
    _install(monkeypatch, holder)
    _install_collect(monkeypatch)
    paths = _seed_warc_only(tmp_path)
    identity = lj_archiver.post_identity_key(POST)
    old_warc = paths["warc_path"].read_bytes()

    holder.warc_fail = True
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, pdf=False, warc=True, refresh_posts_all=True)))
    assert code == 1
    assert paths["warc_path"].read_bytes() == old_warc  # preserved
    saved = _load_cp(tmp_path)
    pend = saved["pending_revisions"][identity]
    assert pend["fingerprint"] == NEW_FP
    assert "EDITED" in pend["html"]

    _reset(holder)
    holder.warc_fail = False
    code = asyncio.run(lj_archiver.run(_args(
        tmp_path, pdf=False, warc=True, start_year=2025, end_year=2025,
        retry_failed_only=True)))
    assert code == 0
    assert holder.gotos == []
    warc_text = paths["warc_path"].read_bytes().decode(
        "utf-8", errors="ignore")
    assert "EDITED" in warc_text
    saved = _load_cp(tmp_path)
    assert not saved.get("pending_revisions")
    assert saved["artifacts"][identity]["warc"][
        "source_fingerprint"] == NEW_FP
    assert "Pending revisions promoted: 1" in _log_text(tmp_path)


# ------------------------------------------------- Item 2: strict comments

def _strict_args(tmp_path, monkeypatch, strict_comments):
    url = "https://alice.livejournal.com/2020/01/01/1.html"
    real_build = lj_archiver.build_year_epub
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    with lj_archiver.YearEpubStore(tmp_path, 2020) as store:
        pid = store.upsert_post(
            {"url": url, "title": "t", "date": "2020-01-01 10:00",
             "html": "<p>hi</p>"}, [], comments_status="partial")
    assert real_build(tmp_path, "alice", 2020, [pid])["status"] == "SUCCESS"
    args = _make_args(tmp_path)
    args.read_only = True
    if strict_comments is not None:
        args.strict_comments = strict_comments
    return args


def test_strict_comments_partial_readonly_exit1(tmp_path, monkeypatch):
    args = _strict_args(tmp_path, monkeypatch, True)
    assert asyncio.run(lj_archiver.run(args)) == 1


def test_strict_comments_off_partial_readonly_exit0(
        tmp_path, monkeypatch):
    args = _strict_args(tmp_path, monkeypatch, False)
    assert asyncio.run(lj_archiver.run(args)) == 0


def test_strict_comments_missing_attr_defaults_off(tmp_path, monkeypatch):
    # _make_args has no strict_comments attribute (programmatic
    # Namespace): getattr default must keep exit 0.
    args = _strict_args(tmp_path, monkeypatch, None)
    assert not hasattr(args, "strict_comments")
    assert asyncio.run(lj_archiver.run(args)) == 0


def test_strict_comments_cli_parse(monkeypatch):
    for var in ("LJ_STRICT_COMMENTS", "LJ_USERNAME", "LJ_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    parser = lj_archiver.build_parser
    creds = ["--username", "u", "--password", "p"]
    assert parser().parse_args(creds).strict_comments is False
    assert parser().parse_args(
        [*creds, "--strict-comments"]).strict_comments is True
    assert parser().parse_args(
        [*creds, "--no-strict-comments"]).strict_comments is False
    monkeypatch.setenv("LJ_STRICT_COMMENTS", "1")
    assert parser().parse_args(creds).strict_comments is True
    assert "LJ_STRICT_COMMENTS" in parser().format_help()


# ------------------------------------------------------ Item 3: PDFA_def.ps

VALID_PDF = b"%PDF-1.4\n<</Type /Page>>\n%%EOF"


def _patch_gs(fake_run, monkeypatch):
    monkeypatch.setattr(
        lj_archiver.shutil, "which",
        lambda name: "/fake/gs" if name == "gs" else None)
    monkeypatch.setattr(lj_archiver.subprocess, "run", fake_run)


def _gs_factory(captured):
    def fake_run(args, **kwargs):
        captured["args"] = list(args)
        out = None
        for arg in args:
            if isinstance(arg, str) and arg.startswith("-sOutputFile="):
                out = Path(arg.split("=", 1)[1])
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(VALID_PDF)
        return subprocess.CompletedProcess(args, 0)
    return fake_run


def test_pdfa_def_found_prepended_before_pdf(tmp_path, monkeypatch):
    gsd = tmp_path / "gslib" / "10.05.1" / "lib" / "PDFA_def.ps"
    gsd.parent.mkdir(parents=True)
    gsd.write_text("%!PS\n", encoding="utf-8")
    monkeypatch.setenv("LJ_GS_LIBDIR", str(tmp_path / "gslib"))
    captured = {}
    _patch_gs(_gs_factory(captured), monkeypatch)
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    out = lj_archiver.convert_pdf_to_pdfa(src, tmp_path / "pdfa")
    assert out is not None
    args = captured["args"]
    assert str(gsd) in args
    assert args.index(str(gsd)) < args.index(str(src))
    assert "-dPDFACompatibilityPolicy=1" in args  # not tightened


def test_pdfa_def_absent_argv_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("LJ_GS_LIBDIR", str(tmp_path / "no-such-gs-lib"))
    captured = {}
    _patch_gs(_gs_factory(captured), monkeypatch)
    src = tmp_path / "a.pdf"
    src.write_bytes(VALID_PDF)
    out = lj_archiver.convert_pdf_to_pdfa(src, tmp_path / "pdfa")
    assert out is not None
    args = captured["args"]
    assert not any("PDFA_def.ps" in a for a in args)
    assert args[-1] == str(src)
    assert len(args) == 10
    assert "-dPDFACompatibilityPolicy=1" in args


# ------------------------------------------------------- Item 4: env guards

def test_module_env_numeric_guards_subprocess():
    env = dict(os.environ)
    env.update({
        "LJ_START_YEAR": "abc", "LJ_END_YEAR": "zz",
        "LJ_RATE_LIMIT": "x.y", "LJ_PAGE_PAUSE": "bad",
    })
    repo = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-c",
         "import lj_archiver; print(lj_archiver.DEFAULT_START_YEAR, "
         "lj_archiver.DEFAULT_END_YEAR, "
         "lj_archiver.DEFAULT_RATE_LIMIT)"],
        cwd=str(repo), env=env, capture_output=True, text=True,
        timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == "2000 2100 2.0"

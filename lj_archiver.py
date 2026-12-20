#!/usr/bin/env python3
# Copyright (c) 2025 LiveJournal Archiver Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public
# License along with this program.  If not, see
# <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
LiveJournal Archiver (Async, browser-based)

Features:
- PDF + optional PDF/A via Ghostscript
- Markdown with images saved locally (unique names)
- EPUB books with proper metadata
- Optional WARC
- Resumable checkpoint
- Read-only recovery mode
- Structured archive by year (entries like `date_time.post.ext`)
- Comprehensive logging
- Rate limiting
- Retry logic with exponential backoff
- Progress bar visualization
"""

from __future__ import annotations
from dotenv import load_dotenv
import argparse
import asyncio
import base64
import calendar
import copy
import datetime
import errno
import hashlib
import html
from html import unescape as html_unescape
import inspect
import io
import ipaddress
import json
import logging
import mimetypes
import os
import re
import shutil
import socket
import ssl
import sqlite3
import subprocess
import sys
import time
import unicodedata
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple, Optional
from urllib.parse import unquote, urljoin, urlparse, urlsplit, urlunsplit

import requests
import urllib3
import tinycss2
from lxml import etree
from PIL import Image
from tinycss2.ast import (
    AtRule, Comment, Declaration, FunctionBlock, ParseError,
    QualifiedRule, StringToken, URLToken, WhitespaceToken,
)
from tinycss2.serializer import (
    serialize_string_value, serialize_url,
)
from playwright.async_api import async_playwright, Page, BrowserContext
from bs4 import BeautifulSoup
from bs4.element import CData
from markdownify import markdownify
from tqdm import tqdm

try:
    from ebooklib import epub
    EPUB_AVAILABLE = True
except ImportError:
    EPUB_AVAILABLE = False

load_dotenv()

# -------------------- Logging Setup --------------------
class TqdmLoggingHandler(logging.Handler):
    """Console handler that writes via tqdm.write to stderr.

    tqdm bars own stderr; routing log lines through tqdm.write keeps
    complete log lines from splitting/corrupting the active bar,
    interacts correctly with redirected output, and keeps all console
    output on one stream (stderr).
    """

    def __init__(self, stream=None):
        super().__init__()
        self.stream = stream or sys.stderr

    def emit(self, record):
        try:
            tqdm.write(self.format(record), file=self.stream)
        except Exception:
            self.handleError(record)


class _LazyFileHandler(logging.FileHandler):
    """FileHandler that creates its parent dir/file only on first emit.

    delay=True keeps the stream unopened at setup, so configuring
    logging alone never touches the filesystem (read-only runs must
    not create logs/); _open() runs on the first emitted record.
    """

    def __init__(self, filename, encoding=None):
        super().__init__(filename, encoding=encoding, delay=True)

    def _open(self):
        Path(self.baseFilename).parent.mkdir(
            parents=True, exist_ok=True)
        return super()._open()


def setup_logging(base_dir: Path, verbose: bool = False,
                  read_only: bool = False) -> logging.Logger:
    """Configure structured logging to file and console.

    File handlers are lazy (logs/ appears only on first emit) and are
    skipped entirely in read-only mode, which must not modify the
    archive; the console handler is always installed.
    """
    log_dir = base_dir / "logs"

    logger = logging.getLogger("lj_archiver")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()

    if not read_only:
        # Per-process, collision-safe log name: the PID separates
        # concurrent processes and the UUID separates handlers started
        # within the same second (review13 #32). File handlers stay
        # lazy, so read-only/lazy guarantees are unchanged.
        stamp = time.strftime('%Y%m%d_%H%M%S')
        log_name = (f"archiver_{stamp}_{os.getpid()}_"
                    f"{uuid.uuid4().hex[:8]}.log")
        fh = _LazyFileHandler(log_dir / log_name, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            '%(asctime)s - %(process)d - %(name)s - '
            '%(levelname)s - %(message)s'
        ))

        # Error file handler
        eh = _LazyFileHandler(log_dir / "errors.log", encoding="utf-8")
        eh.setLevel(logging.ERROR)
        eh.setFormatter(logging.Formatter(
            '%(asctime)s - %(process)d - %(levelname)s - %(message)s\n'
            '%(pathname)s:%(lineno)d\n'
        ))

        logger.addHandler(fh)
        logger.addHandler(eh)

    # Console handler (tqdm-safe, stderr)
    ch = TqdmLoggingHandler()
    ch.setLevel(logging.INFO if not verbose else logging.DEBUG)
    ch.setFormatter(logging.Formatter(
        '%(levelname)s [%(process)d]: %(message)s'))

    logger.addHandler(ch)

    return logger

# -------------------- Defaults --------------------
def _env_int(name, default):
    """Module-level int env var: invalid value -> default + warning."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning(
            f"Invalid {name}={raw!r}; using default {default}")
        return default


def _env_float(name, default):
    """Module-level float env var: invalid value -> default + warning."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning(
            f"Invalid {name}={raw!r}; using default {default}")
        return default


DEFAULT_BASE_DIR = Path(os.getenv("LJ_ARCHIVE_DIR", "archive"))
DEFAULT_START_YEAR = _env_int("LJ_START_YEAR", 2000)
DEFAULT_END_YEAR = _env_int("LJ_END_YEAR", 2100)

# review13 #32: the reclaim pass waits for a neighbouring live owner
# instead of recording a false failure. The first pass stays
# non-blocking (parallel workers keep their own posts), and a direct
# acquire_post_claim() call keeps its historical immediate "busy"
# return; only callers that opt into wait_seconds (or the async
# helper) poll. Polls are clamped to the required 2-5 second range.
LJ_CLAIM_WAIT_SECONDS = max(
    0, _env_int("LJ_CLAIM_WAIT_SECONDS", 900))
LJ_CLAIM_POLL_SECONDS = min(
    5.0, max(2.0, _env_float("LJ_CLAIM_POLL_SECONDS", 3.0)))
LJ_TOMBSTONE_MAX_PER_SECTION = max(
    1, _env_int("LJ_TOMBSTONE_MAX_PER_SECTION", 2000))

DEFAULT_PAGE_TIMEOUT = _env_float("LJ_PAGE_TIMEOUT", 30)
DEFAULT_PAGE_PAUSE = _env_float("LJ_PAGE_PAUSE", 1.5)
DEFAULT_SCROLL_PAUSE = _env_float("LJ_SCROLL_PAUSE", 0.8)
DEFAULT_RENDER_PAUSE = _env_float("LJ_RENDER_PAUSE", 2.0)
DEFAULT_RATE_LIMIT = _env_float("LJ_RATE_LIMIT", 2.0)

DEFAULT_ENABLE_PDF = os.getenv("LJ_ENABLE_PDF", "1") == "1"
DEFAULT_ENABLE_MD = os.getenv("LJ_ENABLE_MD", "1") == "1"
DEFAULT_ENABLE_EPUB = os.getenv("LJ_ENABLE_EPUB", "0") == "1"
DEFAULT_ENABLE_WARC = os.getenv("LJ_ENABLE_WARC", "0") == "1"
DEFAULT_ENABLE_PDF_A = os.getenv("LJ_ENABLE_PDF_A", "0") == "1"
DEFAULT_READ_ONLY = os.getenv("LJ_READ_ONLY", "0") == "1"
DEFAULT_HEADLESS = os.getenv("LJ_HEADLESS", "1") == "1"
DEFAULT_VERBOSE = os.getenv("LJ_VERBOSE", "0") == "1"

MAX_RETRIES = _env_int("LJ_MAX_RETRIES", 3)
RETRY_DELAY = _env_float("LJ_RETRY_DELAY", 5.0)

CHECKPOINT_FILE = "checkpoint.json"
BASE_URL = "https://livejournal.com"
EPUB_DATA_DIRNAME = "epub-data"
CHECKPOINT_SAVE_EVERY = 10

CONTENT_SELECTORS = (
    "div.entry-content", 
    "div.entry-text", 
    "article", 
    "div.post",
    "div.asset-body",
    "div.entry"
)

COMMENT_KEYWORDS = ("show", "показать", "комментар", "comment", "replies")

# F5: expander clicks are scoped to the comments container only.
EXPANDER_SELECTOR = (
    ".b-tree [class*='expand'], .comments-wrapper [class*='expand'], "
    ".comments-content [class*='expand'], "
    "[id*='comment'] [class*='expand'], ul.b-leaf-inner [class*='expand'], "
    ".b-tree button, .comments-wrapper button, .comments-content button"
)

# Global logger. Initialised (not None) so helpers are safe to
# call before run()/setup_logging() in a fresh interpreter;
# setup_logging reconfigures this same named logger.
logger: logging.Logger = logging.getLogger("lj_archiver")

# -------------------- Utilities --------------------
# Full filename adds ~17B ``{date}_{time}.`` prefix + <=5B extension;
# 200 + 22 < 255B filesystem limit.
SANITIZE_MAX_BYTES = 200


def sanitize_filename(s: str) -> str:
    """Sanitize string for use in filenames."""
    s = s.strip().strip(".").strip()
    s = re.sub(r"[\\/*?<>|:\"]", "_", s)
    s = re.sub(r"\s+", "_", s)
    s = s.strip(".")
    if not s:
        return "untitled"
    s = s[:100]
    while s and len(s.encode("utf-8")) > SANITIZE_MAX_BYTES:
        s = s[:-1]
    return s.rstrip(".") or "untitled"

def normalize_url(url: str) -> str:
    """Normalize URL to canonical form."""
    if url.startswith("//"):
        url = "https:" + url
    p = urlparse(url)
    if not p.netloc:
        url = urljoin("https://livejournal.com/", url)
        p = urlparse(url)
    return f"https://{p.netloc}{p.path}".rstrip("/")

def _is_livejournal_host(host) -> bool:
    """True for livejournal.com itself and any of its subdomains."""
    if not host:
        return False
    host = str(host).lower().rstrip(".")
    return host == "livejournal.com" or host.endswith(".livejournal.com")

def extract_post_id(url: str) -> Optional[str]:
    """Extract the numeric LJ post ID from a post URL, if present.

    The ID is the trailing ``/<digits>.html`` path segment of the
    canonical URL; the URL is the post's identity and the ID is
    unique within a journal.
    """
    path = urlparse(normalize_url(str(url or ""))).path
    match = re.search(r"/(\d+)\.html$", path)
    return match.group(1) if match else None

def legacy_filename_base(date_str: str, time_str: str, title: str) -> str:
    """Pre-ID filename base (kept byte-identical for legacy migration)."""
    safe_title = sanitize_filename(title or "")
    return f"{date_str}_{time_str.replace(':', '-')}.{safe_title}"

def build_filename_bases(posts) -> dict:
    """Map each post URL to a unique filename base for a whole post list.

    Posts with an LJ ID get ``legacy_base.{post_id}``. ID-less posts
    keep the legacy base unless several of them collide on it (grouped
    by a filesystem-safe key: NFC + casefold, so case-only and
    Unicode-normalization differences also count as collisions);
    colliding ID-less posts get sequential ``.n1``, ``.n2``, ... in
    sorted-URL order — the letter prefix can never be mistaken for a
    real post ID.
    """
    entries = []  # (url, legacy_base, post_id|None)
    for post in posts or []:
        if not isinstance(post, dict) or not post.get("url"):
            continue
        url = str(post["url"])
        legacy = legacy_filename_base(
            str(post.get("date") or ""),
            str(post.get("time") or "00:00"),
            str(post.get("title") or ""),
        )
        entries.append((url, legacy, extract_post_id(url)))

    id_less_by_key: dict[str, list[str]] = {}
    for url, legacy, post_id in entries:
        if post_id is None:
            key = unicodedata.normalize("NFC", legacy).casefold()
            id_less_by_key.setdefault(key, []).append(url)

    synthetic: dict[str, int] = {}
    for urls in id_less_by_key.values():
        if len(set(urls)) > 1:
            for index, url in enumerate(sorted(set(urls)), 1):
                synthetic[url] = index

    bases = {}
    for url, legacy, post_id in entries:
        if post_id is not None:
            bases[url] = f"{legacy}.{post_id}"
        elif url in synthetic:
            bases[url] = f"{legacy}.n{synthetic[url]}"
        else:
            bases[url] = legacy
    return bases

def post_filename_base(url, date_str, time_str, title, posts=()) -> str:
    """Filename base for one post, peer-aware when `posts` is given.

    Agrees with `build_filename_bases(posts)[url]` for posts in the
    list; without peers (or if `url` is not among them) the post is
    judged on its own.
    """
    pool = [p for p in (posts or []) if isinstance(p, dict)]
    if not any(str(p.get("url") or "") == str(url) for p in pool):
        pool = pool + [{
            "url": url, "date": date_str, "time": time_str, "title": title,
        }]
    return build_filename_bases(pool).get(
        str(url), legacy_filename_base(date_str, time_str, title))

def _filename_bases_for(checkpoint: dict, post_info: dict) -> dict:
    """Cached url → filename-base map for this run (never persisted).

    Built once from the checkpoint's post list so per-post filename
    resolution is O(1) during the loop; a post missing from the map
    (direct calls without a post list) is resolved on its own.
    """
    cached = checkpoint.get("_filename_bases")
    if not isinstance(cached, dict):
        cached = build_filename_bases(
            checkpoint.get("posts") or [post_info])
        checkpoint["_filename_bases"] = cached
    url = str(post_info.get("url") or "")
    if url and url not in cached:
        cached[url] = post_filename_base(
            url,
            str(post_info.get("date") or ""),
            str(post_info.get("time") or "00:00"),
            str(post_info.get("title") or ""),
        )
    return cached

def _rename_legacy_file(legacy: Path, new: Path) -> None:
    """Rename a legacy-named file to its new name, if needed possible.

    No-op when the new file already exists (new wins, legacy left
    untouched) or the legacy file is absent. Failures are logged and
    swallowed: the caller's existence checks then regenerate the
    format at the new path.
    """
    try:
        if legacy.exists() and not new.exists():
            new.parent.mkdir(parents=True, exist_ok=True)
            legacy.rename(new)
            if logger is not None:
                logger.info(f"Migrated legacy file: {legacy.name} -> {new.name}")
    except OSError as e:
        if logger is not None:
            logger.warning(f"Legacy rename {legacy} -> {new} failed: {e}")

def _migrate_legacy_markdown(legacy_base, new_base, legacy_md, new_md,
                             legacy_dir, new_dir) -> None:
    """Move a legacy Markdown file + images dir to the new base name.

    The Markdown text's ``./{legacy}/images/`` links are rewritten to
    the new base so they keep resolving after the dir rename.
    Failures are logged and swallowed (regeneration is the fallback).
    """
    try:
        if legacy_dir.exists() and not new_dir.exists():
            new_dir.parent.mkdir(parents=True, exist_ok=True)
            legacy_dir.rename(new_dir)
        if legacy_md.exists() and not new_md.exists():
            text = legacy_md.read_text(encoding="utf-8")
            text = text.replace(
                f"./{legacy_base}/images/", f"./{new_base}/images/")
            new_md.parent.mkdir(parents=True, exist_ok=True)
            new_md.write_text(text, encoding="utf-8")
            legacy_md.unlink()
            if logger is not None:
                logger.info(
                    f"Migrated legacy Markdown: "
                    f"{legacy_md.name} -> {new_md.name}")
    except (OSError, UnicodeDecodeError) as e:
        if logger is not None:
            logger.warning(
                f"Legacy Markdown migration {legacy_md} -> {new_md} "
                f"failed: {e}")

async def retry_async(
    func, *args, max_retries: int = MAX_RETRIES, label=None, **kwargs
):
    """Retry async function with exponential backoff.

    Args:
        func: Async callable to run.
        max_retries: Maximum number of attempts.
        label: Optional description (e.g. URL or year/month) included
            in the retry warning log.
    """
    for attempt in range(max_retries):
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            if attempt == max_retries - 1:
                raise
            delay = RETRY_DELAY * (2 ** attempt)
            what = f" loading {label}" if label else ""
            logger.warning(
                f"Attempt {attempt + 1} failed{what}: {e}. "
                f"Retrying in {delay}s..."
            )
            await asyncio.sleep(delay)

RETRYABLE_HTTP_STATUSES = frozenset({408, 425, 429})
RETRY_AFTER_CAP_SECONDS = 120.0
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_REDIRECTS = 5
_IMAGE_USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36')


class _ImageBlockedError(ValueError):
    """Image URL refused by policy (scheme/host/IP/size/redirects)."""


def _validate_image_url(url: str) -> list[str]:
    """Refuse non-http(s) URLs and hosts resolving to non-public IPs.

    Returns the validated IPs (deduplicated, in resolver order) so
    pinned modes can connect to exactly a checked address without
    resolving again. SSRF hardening for a local single-user tool:
    every hop (including each redirect target) is validated.
    In pinned modes (default) the connection destination is one of
    these IPs — no re-resolution, no rebinding window. The legacy
    "system" mode connects by hostname and keeps the documented
    DNS-rebinding TOCTOU residual.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise _ImageBlockedError(
            f"blocked image URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise _ImageBlockedError(f"blocked image URL without host: {url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise requests.ConnectionError(str(e)) from e
    validated: list[str] = []
    for info in infos:
        ip_text = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_text)
        except ValueError:
            raise _ImageBlockedError(
                f"unparseable resolved address {ip_text!r} for {host}")
        # is_global is False for every special-purpose range Python
        # classifies separately (private, loopback, link-local,
        # reserved, multicast) AND for CGNAT 100.64.0.0/10, which
        # is none of the flags above. Require globally routable.
        if (ip.is_private or ip.is_reserved or ip.is_loopback
                or ip.is_link_local or ip.is_multicast
                or ip.is_unspecified or not ip.is_global):
            raise _ImageBlockedError(
                f"blocked non-public address {ip} for host {host}")
        if ip_text not in validated:
            validated.append(ip_text)
    return validated


_CHROMIUM_LOCAL_SCHEMES = frozenset({"data", "about", "blob"})


def _chromium_egress_blocked(url: str) -> bool:
    """True when a Chromium request to ``url`` must be aborted.

    Local schemes (data/about/blob) and http(s) URLs whose host
    resolves only to globally routable IPs are allowed; file: and
    every other scheme are refused, as is any http(s) URL whose
    resolution fails or yields ANY non-global address (private,
    loopback, link-local, reserved, multicast, unspecified or
    CGNAT — ``is_global`` is False for all of them).

    Honest limit: this is hostname-only routing. Chromium
    re-resolves the hostname itself when connecting, so a DNS
    rebinding TOCTOU window remains — exactly like the pinned
    image downloader's legacy "system" mode, and unlike its
    pinned modes which connect to a checked IP. This policy
    stops a page from making Chromium fetch obviously internal
    targets; it is not a pinning / re-resolution defense.
    """
    try:
        parsed = urlparse(str(url or ""))
        scheme = (parsed.scheme or "").lower()
        if scheme in _CHROMIUM_LOCAL_SCHEMES:
            return False
        if scheme not in ("http", "https"):
            return True
        host = parsed.hostname
        if not host:
            return True
        host = host.lower().rstrip(".")
        if host == "localhost" or host.endswith(".localhost"):
            return True
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            return not literal.is_global
        port = parsed.port or (443 if scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        if not infos:
            return True
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return True
        return False
    except Exception:
        return True


async def _chromium_egress_route_handler(route, request) -> None:
    """Playwright route handler enforcing _chromium_egress_blocked.

    Never raises: any error aborts the request (best effort — if
    even abort fails there is nothing left to do).
    """
    try:
        if _chromium_egress_blocked(getattr(request, "url", "")):
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        try:
            await route.abort()
        except Exception:
            pass


async def _chromium_egress_websocket_handler(ws) -> None:
    """Reject one WebSocket connection under the egress policy.

    Every ws:// and wss:// connection is refused — public,
    private, loopback, link-local and localhost alike. There is
    no ``connect_to_server`` call, so the socket can never reach
    a server; closing with code 1008 makes the page observe an
    immediate policy close instead of a pending handshake.
    """
    try:
        await ws.close(
            code=1008, reason="WebSocket blocked by egress policy")
    except Exception as e:
        if logger is not None:
            logger.warning(
                f"Failed to close blocked Chromium WebSocket: {e}")
        try:
            await ws.close()
        except Exception:
            pass


async def install_chromium_egress_policy(context) -> bool:
    """Register HTTP and WebSocket egress handlers on a context.

    Fail closed: the context must expose callable ``route`` and
    ``route_web_socket`` (Playwright >= 1.48). Both handlers are
    registered — HTTP via ``route``, WebSockets via
    ``route_web_socket`` — and True is returned only when both
    registrations succeed. A missing API, an exception, or a
    failed await returns False (with a warning); callers must
    discard the context and abort before opening any page.

    Register this BEFORE any other route handler (before login
    in run()): Playwright invokes handlers in reverse
    registration order, so a handler registered later still wins
    for the requests it fulfills, while everything it passes
    over falls through to this policy. The DNS-rebinding TOCTOU
    limit documented on _chromium_egress_blocked applies too.
    """
    route = getattr(context, "route", None)
    route_ws = getattr(context, "route_web_socket", None)
    missing = [name for name, fn in (
        ("route", route), ("route_web_socket", route_ws))
        if not callable(fn)]
    if missing:
        if logger is not None:
            logger.warning(
                "Chromium egress policy not installed: context is "
                f"missing {', '.join(missing)} (Playwright >= 1.48 "
                "is required)")
        return False
    try:
        result = route("**/*", _chromium_egress_route_handler)
        if inspect.isawaitable(result):
            await result
        result = route_ws(
            "**/*", _chromium_egress_websocket_handler)
        if inspect.isawaitable(result):
            await result
    except Exception as e:
        if logger is not None:
            logger.warning(f"Chromium egress policy not installed: {e}")
        return False
    return True


async def _close_quietly(obj) -> None:
    """Best-effort sync-or-async ``close()``; never raises."""
    close = getattr(obj, "close", None)
    if not callable(close):
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:
        pass


def _close_response(resp) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _http_get_image_system(src: str):
    """Legacy "system" fetch: requests by hostname (LJ_IMAGE_PROXY=system).

    Validates resolved IPs first, but requests re-resolves at
    connect time, so a DNS-rebinding TOCTOU window remains in this
    mode only. Not the default; pinned modes are preferred.
    """
    url = src
    for hop in range(MAX_IMAGE_REDIRECTS + 1):
        _validate_image_url(url)
        r = requests.get(url, timeout=15, headers={
            'User-Agent': _IMAGE_USER_AGENT,
        }, stream=True, allow_redirects=False)
        status = r.status_code
        resp_headers = getattr(r, "headers", None) or {}
        if status in (301, 302, 303, 307, 308):
            location = (resp_headers.get("Location")
                        if hasattr(resp_headers, "get") else None)
            _close_response(r)
            if not location or hop == MAX_IMAGE_REDIRECTS:
                return status, resp_headers, None
            url = urljoin(url, location)
            continue
        if status != 200:
            _close_response(r)
            return status, resp_headers, None
        chunks: list[bytes] = []
        total = 0
        try:
            iter_content = getattr(r, "iter_content", None)
            if callable(iter_content):
                parts = iter_content(65536)
            else:
                parts = [getattr(r, "content", b"") or b""]
            for chunk in parts:
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise _ImageBlockedError(
                        f"image too large (> {MAX_IMAGE_BYTES} bytes): {src}")
                chunks.append(chunk)
        finally:
            _close_response(r)
        return status, resp_headers, b"".join(chunks)
    return 508, {}, None


def _image_proxy_mode() -> str:
    mode = (os.getenv("LJ_IMAGE_PROXY") or "auto").strip().lower()
    if mode not in ("auto", "direct", "pinned", "system"):
        logger.warning(
            f"Unknown LJ_IMAGE_PROXY={mode!r}; using 'auto'")
        return "auto"
    return mode


def _proxy_for_url(url: str):
    """Configured proxy for url, or None for a direct connection.

    Explicit LJ_IMAGE_PROXY=direct is the user's consent to bypass
    proxy env vars; auto/pinned honor env proxies (incl. NO_PROXY
    semantics via requests' public helper) by CONNECTing to the
    validated IP literal, so the proxy never resolves the origin
    hostname itself. No silent fallback to unpinned fetching.
    """
    if _image_proxy_mode() == "direct":
        return None
    proxies = requests.utils.get_environ_proxies(url)
    scheme = urlparse(url).scheme
    return proxies.get(scheme) or proxies.get("all")


def _host_header_value(parsed, port) -> str:
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 443 if parsed.scheme == "https" else 80
    if port and port != default_port:
        return f"{host}:{port}"
    return host


def _pinned_fetch_once(url: str, ips: list[str], proxy_url):
    """One pinned hop: TCP to a validated IP, TLS identity = hostname.

    Returns (status, headers, data|None). Raises _ImageBlockedError
    for policy/size refusals, requests.ConnectionError when every
    validated IP fails at transport level.
    """
    parsed = urlparse(url)
    scheme = parsed.scheme
    hostname = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    headers = {
        "Host": _host_header_value(parsed, port),
        "User-Agent": _IMAGE_USER_AGENT,
    }
    timeout = urllib3.Timeout(connect=10, read=15)
    retries = urllib3.Retry(total=0, redirect=0)
    last_exc = None
    for ip in ips:
        netloc_ip = f"[{ip}]" if ":" in ip else ip
        ip_url = urlunsplit((scheme, f"{netloc_ip}:{port}", path, "", ""))
        pool = None
        manager = None
        resp = None
        try:
            if proxy_url:
                manager_kwargs = {"timeout": timeout, "retries": retries}
                if urlparse(proxy_url).scheme == "https":
                    # HTTPS proxy itself: verify it with a default
                    # CA context (not the origin's hostname checks).
                    manager_kwargs["proxy_ssl_context"] = (
                        ssl.create_default_context())
                if scheme == "https":
                    manager_kwargs.update({
                        "server_hostname": hostname,
                        "assert_hostname": hostname,
                        "cert_reqs": "CERT_REQUIRED",
                    })
                manager = urllib3.ProxyManager(proxy_url, **manager_kwargs)
                resp = manager.urlopen(
                    "GET", ip_url, headers=headers, redirect=False,
                    preload_content=False, retries=retries)
            elif scheme == "https":
                pool = urllib3.HTTPSConnectionPool(
                    host=ip, port=port, server_hostname=hostname,
                    assert_hostname=hostname, cert_reqs="CERT_REQUIRED",
                    timeout=timeout, retries=retries, maxsize=1)
                resp = pool.urlopen(
                    "GET", ip_url, headers=headers, redirect=False,
                    preload_content=False, retries=retries)
            else:
                pool = urllib3.HTTPConnectionPool(
                    host=ip, port=port, timeout=timeout,
                    retries=retries, maxsize=1)
                resp = pool.urlopen(
                    "GET", ip_url, headers=headers, redirect=False,
                    preload_content=False, retries=retries)
            status = getattr(resp, "status", None)
            if status is None:
                status = getattr(resp, "status_code")
            resp_headers = getattr(resp, "headers", None) or {}
            if status != 200:
                return status, resp_headers, None
            chunks: list[bytes] = []
            total = 0
            stream = getattr(resp, "stream", None)
            parts = (stream(65536) if callable(stream)
                     else [resp.read() or b""])
            for chunk in parts:
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise _ImageBlockedError(
                        f"image too large (> {MAX_IMAGE_BYTES} bytes): {url}")
                chunks.append(chunk)
            return status, resp_headers, b"".join(chunks)
        except _ImageBlockedError:
            raise
        except urllib3.exceptions.HTTPError as e:
            last_exc = e
            continue
        finally:
            # With preload_content=False the response owns the
            # connection until closed/released; close it first,
            # then the pool/manager (connections are not reused).
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            if pool is not None:
                try:
                    pool.close()
                except Exception:
                    pass
            if manager is not None:
                try:
                    manager.clear()
                except Exception:
                    pass
    raise requests.ConnectionError(
        f"pinned connection failed for {url}: {last_exc}") from last_exc


def _http_get_image_pinned(src: str):
    """Pinned fetch (default): validated IP + original TLS identity.

    Direct mode connects TCP to a validated IP with SNI/Host from
    the original hostname. When a proxy is configured (env), the
    proxy CONNECTs to the IP literal and TLS runs inside the tunnel
    with the original hostname — the proxy never resolves the
    origin hostname. Redirects are re-validated and re-pinned
    per hop; failures never fall back to hostname-based fetching.
    """
    url = src
    for hop in range(MAX_IMAGE_REDIRECTS + 1):
        ips = _validate_image_url(url)
        status, resp_headers, data = _pinned_fetch_once(
            url, ips, _proxy_for_url(url))
        if status in (301, 302, 303, 307, 308):
            location = (resp_headers.get("Location")
                        if hasattr(resp_headers, "get") else None)
            if not location or hop == MAX_IMAGE_REDIRECTS:
                return status, resp_headers, None
            url = urljoin(url, location)
            continue
        return status, resp_headers, data
    return 508, {}, None


def _http_get_image(src: str):
    """One HTTP fetch (all redirects) -> (status, headers, data|None).

    Dispatches on LJ_IMAGE_PROXY: "system" uses the legacy
    hostname-based requests path (documented TOCTOU); every other
    mode uses pinned-IP fetching (direct or pinned-proxy).
    """
    if _image_proxy_mode() == "system":
        return _http_get_image_system(src)
    return _http_get_image_pinned(src)


def _parse_retry_after(value) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date), capped."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return min(max(float(int(text)), 0.0), RETRY_AFTER_CAP_SECONDS)
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    delta = (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return min(max(delta, 0.0), RETRY_AFTER_CAP_SECONDS)


def _declared_content_type(headers):
    """Content-Type response header (any casing), or None."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        for name in ("Content-Type", "content-type", "CONTENT-TYPE"):
            try:
                value = getter(name)
            except Exception:
                value = None
            if value:
                return value
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "content-type" and value:
                return value
    return None


async def _fetch_image(src: str) -> dict:
    """Download one image applying the retry policy (assignment §9).

    Retryable: request exceptions (connection/timeout) and HTTP
    408/425/429/5xx (honoring Retry-After, else exponential backoff
    RETRY_DELAY * 2**attempt). Other non-200 statuses (404/410/...)
    are "unavailable" after a single attempt in this run. Every
    failed attempt is logged with URL and attempt number.
    """
    for attempt in range(MAX_RETRIES):
        try:
            status, resp_headers, data = await asyncio.to_thread(
                _http_get_image, src)
        except _ImageBlockedError as e:
            logger.warning(f"Image blocked for {src}: {e}")
            return {"data": None, "status": "unavailable",
                    "error": str(e), "attempts": attempt + 1}
        except requests.RequestException as e:
            if attempt < MAX_RETRIES - 1:
                delay = RETRY_DELAY * (2 ** attempt)
                logger.warning(
                    f"Image download attempt {attempt + 1}/{MAX_RETRIES} "
                    f"failed for {src}: {e}. Retrying in {delay}s..."
                )
                await asyncio.sleep(delay)
                continue
            logger.error(
                f"Image download failed for {src} after "
                f"{attempt + 1} attempts: {e}"
            )
            return {"data": None, "status": "retryable_failed",
                    "error": str(e), "attempts": attempt + 1}
        if status == 200:
            return {"data": data, "status": "downloaded",
                    "error": "", "attempts": attempt + 1,
                    "declared_mime": _declared_content_type(resp_headers)}
        retryable = status in RETRYABLE_HTTP_STATUSES or status >= 500
        if retryable and attempt < MAX_RETRIES - 1:
            retry_after = _parse_retry_after(
                resp_headers.get("Retry-After")
                if hasattr(resp_headers, "get") else None
            )
            delay = (retry_after if retry_after is not None
                     else RETRY_DELAY * (2 ** attempt))
            logger.warning(
                f"Image download attempt {attempt + 1}/{MAX_RETRIES} "
                f"failed for {src}: HTTP {status}. "
                f"Retrying in {delay}s..."
            )
            await asyncio.sleep(delay)
            continue
        if retryable:
            logger.error(
                f"Image download failed for {src} after "
                f"{attempt + 1} attempts: HTTP {status}"
            )
            return {"data": None, "status": "retryable_failed",
                    "error": f"HTTP {status}", "attempts": attempt + 1}
        logger.warning(
            f"Image unavailable for {src}: HTTP {status} "
            f"(not retried this run)"
        )
        return {"data": None, "status": "unavailable",
                "error": f"HTTP {status}", "attempts": attempt + 1}
    return {"data": None, "status": "retryable_failed",
            "error": "retries exhausted", "attempts": MAX_RETRIES}


async def embed_images_and_save(soup: BeautifulSoup, md_post_dir: Path,
                              date_str: str, write_files: bool = True,
                              post_url: str = "",
                              comments_soup=None,
                              epub_enabled=None,
                              md_enabled=None) -> tuple[int, list[dict]]:
    """Download images for a post and rewrite img srcs locally.

    Source candidate per <img> (see _image_candidate_url): srcset
    (picture <source> first, then img srcset; widest width descriptor,
    else largest density, else first) takes priority over src, then
    data-src, then data-original. Relative candidates are resolved
    against post_url. Downloaded bytes must pass content validation
    (_validate_image_content) before they are written or returned as
    a downloaded record for storage.

    Returns:
        (downloaded_count, records) where each record is
        {"ordinal", "source_url", "local_name",
         "status": "downloaded"|"retryable_failed"|"unavailable",
         "data": bytes|None, "error": str, "attempts": int,
         "md_status": "downloaded"|"failed"|None,
         "epub_status": "downloaded"|"failed"|None}.

    H5: exactly ONE record is built per ordinal and appended once,
    however the attempt ends. Per-consumer status is carried
    separately: ``epub_status`` says whether validated bytes exist
    for the canonical EPUB store, ``md_status`` whether the MD-dir
    copy was written (None when that consumer is not enabled for
    this capture; defaults derive from ``write_files`` for MD and
    enabled for EPUB). An MD copy write failure does not poison
    the record: status stays "downloaded", md_status="failed" and
    error="md write failed: ..." (the DB encoding consumed by
    recovery, which recreates the MD copy from the store).

    Only downloaded images get their <img src> rewritten to
    ./images/<local_name>; failed images keep the original src so
    the gap stays visible. Retryable failures are persisted by the
    EPUB store and retried on later runs (assignment §9); a post
    with a permanently unavailable image is still archived (the
    image gap is reported in statistics, not hidden).

    ``comments_soup`` (H3): an optional parsed comments fragment
    processed through the same pipeline after ``soup``; ordinals
    continue across both (entry imgs first, then comment imgs, in
    stored combined-html order) and its tags are rewritten in
    place like the entry's. The return shape is unchanged.
    """
    images_dir = md_post_dir / "images"
    if write_files:
        images_dir.mkdir(exist_ok=True, parents=True)

    downloaded = 0
    records: list[dict] = []

    candidates = _image_candidates(soup, post_url)
    if comments_soup is not None:
        try:
            offset = len(soup.find_all("img")) if soup is not None else 0
        except Exception:
            offset = 0
        candidates += _image_candidates(
            comments_soup, post_url, start=offset + 1)

    # Consumer enablement for per-consumer status (H5): MD follows
    # write_files unless stated; EPUB defaults to enabled (this
    # pipeline only runs when some image consumer needs bytes).
    md_on = bool(write_files) if md_enabled is None else bool(
        md_enabled and write_files)
    epub_on = True if epub_enabled is None else bool(epub_enabled)

    for idx, img_tag, src in candidates:
        ext = Path(urlparse(src).path).suffix or ".jpg"
        local_name = f"{date_str}-{idx}{ext}"
        record = {
            "ordinal": idx, "source_url": src, "local_name": local_name,
            "status": "retryable_failed", "data": None,
            "error": "", "attempts": 0,
            "alt_text": img_tag.get("alt") or "",
            "kind": None, "next_retry_at": None,
            "md_status": None, "epub_status": None,
        }
        try:
            outcome = await _fetch_image(src)
            record.update(outcome)
            # A fetch outcome never carries per-consumer fields;
            # restore them if a stub outcome happened to.
            record.setdefault("md_status", None)
            record.setdefault("epub_status", None)
            if record.get("status") == "downloaded":
                declared = (outcome.get("declared_mime")
                            or outcome.get("mime_type"))
                ok, mime, verdict = _validate_image_content(
                    outcome.get("data"), declared)
                if not ok:
                    logger.warning(
                        f"Invalid image content from {src}: {verdict}")
                    record["status"] = "retryable_failed"
                    record["data"] = None
                    record["error"] = "invalid image content"
                else:
                    record["mime_type"] = mime
            if record.get("status") == "downloaded" \
                    and record.get("data") is not None:
                # Validated bytes exist for the canonical store.
                record["epub_status"] = "downloaded" if epub_on \
                    else None
                record["status"] = "downloaded"
                record["error"] = ""
                if md_on:
                    try:
                        _atomic_write_bytes(
                            images_dir / local_name, record["data"])
                        record["md_status"] = "downloaded"
                    except Exception as md_exc:
                        # Bytes are safe in the canonical store;
                        # only the MD-dir copy failed. Record it
                        # per-consumer and continue (no duplicate
                        # record, no poisoned overall status).
                        record["md_status"] = "failed"
                        record["error"] = (
                            f"md write failed: {md_exc}")
                        logger.error(
                            f"MD image write failed for {src}: "
                            f"{md_exc}", exc_info=True)
                img_tag['src'] = f"./images/{local_name}"
                downloaded += 1
                logger.debug(f"Downloaded image: {local_name}")
            else:
                record["epub_status"] = "failed" if epub_on else None
                record["md_status"] = "failed" if md_on else None
            # No remote srcset survives (H5/9.2 #3): the picked
            # candidate is in img[src] (or, on failure, src stays
            # remote as the visible gap, but srcset still goes).
            _strip_img_srcset(img_tag, local_name)
        except Exception as e:
            logger.error(f"Error processing image {src}: {e}",
                         exc_info=True)
            record["error"] = str(e)
            record["data"] = None
            record["epub_status"] = "failed" if epub_on else None
            record["md_status"] = "failed" if md_on else None
            try:
                _strip_img_srcset(img_tag, local_name)
            except Exception:
                pass
        kind, nxt = _image_kind_and_retry(
            record["status"], record["error"], record["attempts"])
        record["kind"] = kind
        record["next_retry_at"] = nxt
        # Overall status: downloaded whenever validated bytes exist
        # (epub_status, or the MD consumer's bytes); the detailed
        # retryable/unavailable otherwise. MD-write failure alone
        # never downgrades it (see md_status/error above).
        if record.get("epub_status") == "downloaded" \
                or record.get("md_status") == "downloaded":
            record["status"] = "downloaded"
        records.append(record)

    return downloaded, records

def validate_pdfa_level(path):
    """PDF/A validation level: 'validated' (veraPDF on PATH and it
    passed), 'unverified' (structural check only, veraPDF absent),
    or None (invalid)."""
    path = Path(path)
    if not _pdf_file_present(path):
        return None
    if shutil.which("verapdf") is None:
        return "unverified"
    try:
        result = subprocess.run(
            ["verapdf", "--format", "text", str(path)],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.error(f"veraPDF validation failed for {path}: {e}")
        return None
    return "validated" if getattr(result, "returncode", None) == 0 \
        else None


def validate_pdfa_file(path) -> bool:
    """PDF/A completeness (Ruling 6): structural PDF shape, plus a
    veraPDF pass when veraPDF is on PATH (absent -> structural only;
    full compliance is then not guaranteed)."""
    return validate_pdfa_level(path) is not None


async def validate_pdfa_level_async(path):
    """Awaitable :func:`validate_pdfa_level` off the event loop.

    Ghostscript/veraPDF can take minutes; running them inline freezes
    every concurrent Playwright task (review13 #32). The synchronous
    function stays the single implementation and keeps its timeout and
    error mapping; ``to_thread`` only moves the wait to a worker.
    """
    return await asyncio.to_thread(validate_pdfa_level, path)


def _find_pdfa_def_ps() -> Optional[Path]:
    """Best-effort PDFA_def.ps (Ghostscript OutputIntent definition).

    Search roots: colon-separated ``LJ_GS_LIBDIR``, else the default
    Ghostscript share dirs. Within each root, ``<root>/*/lib/`` is
    tried before ``<root>/*/`` (sorted, first hit wins). Absent ->
    None (conversion proceeds exactly as before).
    """
    env_roots = [r for r in os.getenv("LJ_GS_LIBDIR", "").split(":") if r]
    roots = env_roots or ["/usr/share/ghostscript",
                          "/usr/local/share/ghostscript"]
    for root in roots:
        for pattern in ("*/lib/PDFA_def.ps", "*/PDFA_def.ps"):
            hits = sorted(Path(root).glob(pattern))
            if hits:
                return hits[0]
    return None


def convert_pdf_to_pdfa(pdf_path: Path, pdfa_dir: Path) -> Optional[Path]:
    """Convert PDF to PDF/A format using Ghostscript.

    Returns the PDF/A path only when Ghostscript exits 0 within the
    LJ_GS_TIMEOUT budget (default 300s) AND the output passes
    validate_pdfa_file; gs missing / failure / invalid output -> None.
    Ghostscript writes to a same-directory tmp path; only a validated
    tmp file is os.replace()d onto the final path, so a failure never
    destroys a previously valid PDF/A file (only the tmp is removed).
    """
    pdfa_dir.mkdir(parents=True, exist_ok=True)
    pdfa_path = pdfa_dir / pdf_path.name
    gs_executable = "gs" if os.name != "nt" else "gswin64c"
    if shutil.which(gs_executable) is None:
        logger.error("Ghostscript not found. PDF/A conversion "
                     "skipped. Install from "
                     "https://www.ghostscript.com/")
        return None
    try:
        timeout = int(os.environ.get("LJ_GS_TIMEOUT", "300"))
    except (TypeError, ValueError):
        timeout = 300
    tmp_path = _tmp_artifact_path(pdfa_path)
    gs_argv = [
        gs_executable,
        "-dPDFA=2",
        "-dBATCH",
        "-dNOPAUSE",
        "-dQUIET",
        "-sColorConversionStrategy=RGB",
        "-dPDFACompatibilityPolicy=1",
        "-sDEVICE=pdfwrite",
        f"-sOutputFile={tmp_path}",
    ]
    # PDFA_def.ps (when found) is an extra PostScript INPUT defining
    # the OutputIntent; it must precede the PDF input. Policy stays
    # the permissive =1 (documented choice, not tightened to 2).
    pdfa_def = _find_pdfa_def_ps()
    if pdfa_def is not None:
        gs_argv.append(str(pdfa_def))
    gs_argv.append(str(pdf_path))
    try:
        result = subprocess.run(
            gs_argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        logger.error("Ghostscript not found. PDF/A conversion "
                     "skipped. Install from "
                     "https://www.ghostscript.com/")
        tmp_path.unlink(missing_ok=True)
        return None
    except subprocess.TimeoutExpired as e:
        logger.error(f"PDF/A conversion timed out after {timeout}s: {e}")
        tmp_path.unlink(missing_ok=True)
        return None
    if getattr(result, "returncode", 1) != 0:
        logger.error(
            f"PDF/A conversion failed: "
            f"{getattr(result, 'stderr', '') or ''}")
        tmp_path.unlink(missing_ok=True)
        return None
    if not validate_pdfa_file(tmp_path):
        logger.error(
            f"PDF/A output failed validation: {pdfa_path.name}")
        tmp_path.unlink(missing_ok=True)
        return None
    try:
        os.replace(tmp_path, pdfa_path)
    except OSError as e:
        logger.error(f"PDF/A conversion could not be stored: {e}")
        tmp_path.unlink(missing_ok=True)
        return None
    logger.info(f"Converted to PDF/A: {pdfa_path.name}")
    return pdfa_path


async def convert_pdf_to_pdfa_async(pdf_path, pdfa_dir):
    """Awaitable :func:`convert_pdf_to_pdfa` off the event loop.

    The synchronous converter owns Ghostscript argv, timeout and
    atomic replacement; this wrapper only prevents the 300 s default
    conversion (and its embedded veraPDF pass) from blocking Playwright
    tasks in the same process (review13 #32).
    """
    return await asyncio.to_thread(
        convert_pdf_to_pdfa, pdf_path, pdfa_dir)


def _utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 `...Z` string (WARC-Date capture time).

    Extracted so tests can freeze it via monkeypatching instead of
    racing the real clock (e.g. around UTC midnight).
    """
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def _warc_digest_value(block: bytes) -> str:
    """WARC digest header value: sha1:<base32(sha1(block))>."""
    digest = hashlib.sha1(block).digest()
    return "sha1:" + base64.b32encode(digest).decode("ascii")


def write_warc(path: Path, url: str, html: str, date_iso: str) -> None:
    """Write a minimal valid WARC 1.0 file: a warcinfo record plus a response
    record wrapping the HTML in a minimal HTTP/1.1 response. All
    Content-Length values are byte lengths of the UTF-8 encoded bodies.
    Each record carries a WARC-Block-Digest over its block bytes; the
    response record also carries a WARC-Payload-Digest over the HTTP
    body (the HTML bytes)."""
    warcinfo_body = b"software: lj-archiver\r\n"
    warcinfo_header = (
        "WARC/1.0\r\n"
        "WARC-Type: warcinfo\r\n"
        f"WARC-Date: {date_iso}\r\n"
        f"WARC-Record-ID: <urn:uuid:{uuid.uuid4()}>\r\n"
        "Content-Type: application/warc-fields\r\n"
        f"WARC-Block-Digest: {_warc_digest_value(warcinfo_body)}\r\n"
        f"Content-Length: {len(warcinfo_body)}\r\n"
        "\r\n"
    ).encode("utf-8")
    warcinfo_record = warcinfo_header + warcinfo_body + b"\r\n\r\n"

    html_bytes = html.encode("utf-8")
    http_header = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(html_bytes)}\r\n"
        "\r\n"
    ).encode("utf-8")
    http_block = http_header + html_bytes
    response_header = (
        "WARC/1.0\r\n"
        "WARC-Type: response\r\n"
        f"WARC-Target-URI: {url}\r\n"
        f"WARC-Date: {date_iso}\r\n"
        f"WARC-Record-ID: <urn:uuid:{uuid.uuid4()}>\r\n"
        "Content-Type: application/http;msgtype=response\r\n"
        f"WARC-Block-Digest: {_warc_digest_value(http_block)}\r\n"
        f"WARC-Payload-Digest: {_warc_digest_value(html_bytes)}\r\n"
        f"Content-Length: {len(http_block)}\r\n"
        "\r\n"
    ).encode("utf-8")
    response_record = response_header + http_block + b"\r\n\r\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(warcinfo_record + response_record)


# -------------------- Yearly EPUB SQLite Store --------------------
# Layout (assignment §7), per calendar year of post publication:
#   epub/<year>/epub-data/index.sqlite3      posts + image metadata
#   epub/<year>/epub-data/images/<sha256>.<ext>  binary media, SHA-256 deduped
#   epub/<year>/<UserName>.<year>.epub       built book (Task 8)
EPUB_YEAR_DIRNAME = "epub"
EPUB_DB_FILENAME = "index.sqlite3"
EPUB_SCHEMA_VERSION = "2"
EPUB_SUPPORTED_SCHEMA_VERSIONS = frozenset({"1", "2"})

# Pending-revision image rows (H1): a pending capture carries its
# own image records beside pending_html so promotion swaps
# post_images atomically with the html instead of pairing new html
# with the old revision's images. Created by _YEAR_SCHEMA on every
# create=True open (new and existing DBs alike); schema_version
# stays '2'. Column names mirror the spec (error/attempts); actual
# post_images uses last_error/attempt_count, mapped at promotion.
_PENDING_POST_IMAGES_DDL = """
CREATE TABLE IF NOT EXISTS pending_post_images (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    fingerprint TEXT,
    ordinal INTEGER NOT NULL,
    source_url TEXT NOT NULL,
    image_sha256 TEXT,
    relative_path TEXT,
    mime_type TEXT,
    local_name TEXT,
    alt_text TEXT,
    status TEXT NOT NULL,
    error TEXT,
    attempts INTEGER DEFAULT 0,
    kind TEXT,
    next_retry_at TEXT,
    consumers TEXT,
    PRIMARY KEY (post_id, ordinal)
);
"""

# review12 #24 §1: capture-layer resource rows (M4/M5). Purely
# additive: schema_version stays "2" and every statement below is
# CREATE ... IF NOT EXISTS, run on each create=True open exactly like
# pending_post_images above, so a legacy DB opens with zero resource
# rows and behaves as it did before. resources is the content
# addressed pool for non-post media (stylesheet/font and, since #26,
# CSS-only image) under epub-data/styles/, epub-data/fonts/ and the
# existing epub-data/images/; post_resources is the per-post
# association (ordinal = capture load order, diagnostic only);
# pending_post_resources mirrors the H1/H5 pending-image design so
# promotion never pairs new html with the old revision's stylesheets.
# post_images stays chapter-image-only: a CSS background image is not
# a chapter image slot and never perturbs chapter ordinals or alt text.
_RESOURCE_ROLE_STYLESHEET = "stylesheet"
_RESOURCE_ROLE_FONT = "font"
_RESOURCE_ROLE_IMAGE = "image"
_RESOURCE_ROLES = frozenset(
    {_RESOURCE_ROLE_STYLESHEET, _RESOURCE_ROLE_FONT,
     _RESOURCE_ROLE_IMAGE})


def _normalize_resource_role(role, default=_RESOURCE_ROLE_STYLESHEET) -> str:
    """Role when it is in _RESOURCE_ROLES, else default."""
    return role if role in _RESOURCE_ROLES else default


def _resource_association_fields(rec) -> dict:
    """Per-usage ordering/media/import metadata for a resource row.

    Operational capture timestamps are stored for diagnostics but are
    deliberately excluded from the book-visible signature/fingerprint.
    """
    ordinal = int(rec.get("ordinal") or 0)
    try:
        position = int(rec.get("position"))
    except (TypeError, ValueError):
        position = ordinal
    import_position = rec.get("import_position")
    try:
        import_position = int(import_position) \
            if import_position is not None else None
    except (TypeError, ValueError):
        import_position = None
    return {
        "position": position,
        "media": str(rec.get("media") or ""),
        "disabled": 1 if rec.get("disabled") else 0,
        "rel": str(rec.get("rel") or ""),
        "alternate": 1 if rec.get("alternate") else 0,
        "base_url": str(rec.get("base_url") or ""),
        "source_stylesheet": str(
            rec.get("source_stylesheet") or ""),
        "import_position": import_position,
        "source_type": str(rec.get("source_type") or ""),
        "captured_at": rec.get("captured_at") or _utc_now_iso(),
        "charset": str(rec.get("charset") or ""),
    }


_RESOURCES_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS resources (
    sha256 TEXT PRIMARY KEY,
    relative_path TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    role TEXT NOT NULL,
    size_bytes INTEGER NOT NULL
);
"""

_POST_RESOURCES_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS post_resources (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    role TEXT NOT NULL,
    source_url TEXT NOT NULL,
    final_url TEXT NOT NULL,
    resource_sha256 TEXT REFERENCES resources(sha256),
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    mime_type TEXT,
    size_bytes INTEGER,
    next_retry_at TEXT,
    kind TEXT,
    consumers TEXT NOT NULL DEFAULT 'epub',
    position INTEGER NOT NULL DEFAULT 0,
    media TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    rel TEXT,
    alternate INTEGER NOT NULL DEFAULT 0,
    base_url TEXT,
    source_stylesheet TEXT,
    import_position INTEGER,
    source_type TEXT,
    captured_at TEXT,
    charset TEXT,
    PRIMARY KEY (post_id, ordinal)
);
"""

_POST_RESOURCES_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_post_resources_sha
    ON post_resources(resource_sha256);
"""

_PENDING_POST_RESOURCES_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS pending_post_resources (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    role TEXT NOT NULL,
    source_url TEXT NOT NULL,
    final_url TEXT NOT NULL,
    resource_sha256 TEXT REFERENCES resources(sha256),
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    mime_type TEXT,
    size_bytes INTEGER,
    next_retry_at TEXT,
    kind TEXT,
    consumers TEXT NOT NULL DEFAULT 'epub',
    position INTEGER NOT NULL DEFAULT 0,
    media TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    rel TEXT,
    alternate INTEGER NOT NULL DEFAULT 0,
    base_url TEXT,
    source_stylesheet TEXT,
    import_position INTEGER,
    source_type TEXT,
    captured_at TEXT,
    charset TEXT,
    PRIMARY KEY (post_id, ordinal)
);
"""

# Executescript() source of truth for the create=True path; the
# migration path below runs the same statements one by one because
# executescript() would COMMIT the surrounding BEGIN IMMEDIATE.
_RESOURCES_DDL = "\n".join(
    stmt.strip("\n") for stmt in (
        _RESOURCES_TABLE_DDL,
        _POST_RESOURCES_TABLE_DDL,
        _POST_RESOURCES_INDEX_DDL,
        _PENDING_POST_RESOURCES_TABLE_DDL))

_YEAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY,
    url TEXT,
    year INTEGER NOT NULL,
    title TEXT NOT NULL,
    date TEXT NOT NULL,
    html TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    fingerprint TEXT,
    last_checked_at TEXT,
    source_status TEXT,
    comment_count INTEGER,
    pending_html TEXT,
    pending_fingerprint TEXT,
    pending_captured_at TEXT,
    comments_status TEXT,
    pending_comments_status TEXT,
    pending_images_captured INTEGER,
    pending_resources_captured INTEGER,
    styling_fingerprint TEXT,
    styling_checked_at TEXT,
    styling_error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_url
    ON posts(url) WHERE url IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_posts_year_date ON posts(year, date);
CREATE TABLE IF NOT EXISTS images (
    sha256 TEXT PRIMARY KEY,
    relative_path TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS post_images (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    source_url TEXT NOT NULL,
    image_sha256 TEXT REFERENCES images(sha256),
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    alt_text TEXT,
    consumers TEXT NOT NULL DEFAULT 'epub,md',
    next_retry_at TEXT,
    kind TEXT,
    PRIMARY KEY (post_id, ordinal)
);
"""
_YEAR_SCHEMA += _PENDING_POST_IMAGES_DDL
_YEAR_SCHEMA += _RESOURCES_DDL

# Schema v2 additions (Ruling 4), applied to v1 DBs via ALTER TABLE
# when opened with create=True. comment_count was reserved here for
# the F5 comments work.
_SCHEMA_V2_POSTS_COLUMNS = (
    ("fingerprint", "TEXT"),
    ("last_checked_at", "TEXT"),
    ("source_status", "TEXT"),
    ("comment_count", "INTEGER"),
    # Pending source revision (G2): a refresh-changed capture stored
    # while some formats still fail; promoted to the main columns
    # only when every enabled format is complete for it. Added via
    # the same guarded ALTER pattern; schema_version stays '2'.
    ("pending_html", "TEXT"),
    ("pending_fingerprint", "TEXT"),
    ("pending_captured_at", "TEXT"),
    # Comments completeness per captured post (G4): 'complete' /
    # 'partial' / 'none', derived from the structured comments
    # extraction; pending_comments_status carries it for a pending
    # revision and promotion copies it to comments_status.
    ("comments_status", "TEXT"),
    ("pending_comments_status", "TEXT"),
    # H5: pending capture's image state (1 = captured, incl. zero
    # images; NULL/0 = unknown). Promotion clears on 1, preserves
    # (legacy) on falsy. Same guarded ALTER pattern; version stays '2'.
    ("pending_images_captured", "INTEGER"),
    # review12 #24 §1: the same tri-state for captured EPUB resources
    # (stylesheets/fonts), so promotion never binds promoted html to
    # the superseded revision's stylesheets.
    ("pending_resources_captured", "INTEGER"),
    # review13 #30: styling state is fingerprinted independently from
    # the post HTML. A CSS-only change can then invalidate the EPUB
    # without pretending the post body changed.
    ("styling_fingerprint", "TEXT"),
    ("styling_checked_at", "TEXT"),
    ("styling_error", "TEXT"),
)
# review13 #30: per-usage association metadata added to both the main
# and pending resource tables (additive, schema_version stays '2').
_SCHEMA_V2_RESOURCE_COLUMNS = (
    ("position", "INTEGER NOT NULL DEFAULT 0"),
    ("media", "TEXT"),
    ("disabled", "INTEGER NOT NULL DEFAULT 0"),
    ("rel", "TEXT"),
    ("alternate", "INTEGER NOT NULL DEFAULT 0"),
    ("base_url", "TEXT"),
    ("source_stylesheet", "TEXT"),
    ("import_position", "INTEGER"),
    ("source_type", "TEXT"),
    ("captured_at", "TEXT"),
    ("charset", "TEXT"),
)
_SCHEMA_V2_POST_IMAGES_COLUMNS = (
    ("alt_text", "TEXT"),
    ("consumers", "TEXT NOT NULL DEFAULT 'epub,md'"),
    ("next_retry_at", "TEXT"),
    ("kind", "TEXT"),
)


def epub_year_dir(base_dir, year) -> Path:
    return Path(base_dir) / EPUB_YEAR_DIRNAME / str(int(year))


def epub_db_path(base_dir, year) -> Path:
    return epub_year_dir(base_dir, year) / "epub-data" / EPUB_DB_FILENAME


def epub_media_dir(base_dir, year) -> Path:
    return epub_year_dir(base_dir, year) / "epub-data" / "images"


# review12 #24 §1/§4: content-addressed media for captured
# stylesheets and fonts. Not images: the image pool keeps its own
# dedup and filename rules, and a captured resource never reuses
# image-only columns.
def epub_styles_dir(base_dir, year) -> Path:
    return epub_year_dir(base_dir, year) / "epub-data" / "styles"


def epub_fonts_dir(base_dir, year) -> Path:
    return epub_year_dir(base_dir, year) / "epub-data" / "fonts"


def epub_book_path(base_dir, username, year) -> Path:
    safe_user = sanitize_filename(str(username))
    return epub_year_dir(base_dir, year) / f"{safe_user}.{int(year)}.epub"


def _image_ext(local_name: str, mime_type: str) -> str:
    suffix = Path(str(local_name or "")).suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
        return suffix
    guessed = mimetypes.guess_extension(mime_type or "")
    if guessed and re.fullmatch(r"\.[a-z0-9]{1,5}", guessed):
        return guessed
    return ".bin"


_IMAGE_MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp",
    ".svg": "image/svg+xml", ".avif": "image/avif",
}
_IMAGE_EXTS_BY_MIME = {
    "image/jpeg": {".jpg"}, "image/jpg": {".jpg"},
    "image/png": {".png"}, "image/gif": {".gif"},
    "image/webp": {".webp"}, "image/bmp": {".bmp"},
    "image/x-bmp": {".bmp"}, "image/svg+xml": {".svg"},
    "image/avif": {".avif"},
}


def _image_ext_for_mime(mime) -> str:
    """Whitelisted image extension for a declared media type.

    An unknown type gets ``.bin``: an opaque binary that the packager
    refuses rather than names (review12 §4).
    """
    text = str(mime or "").split(";")[0].strip().lower()
    allowed = _IMAGE_EXTS_BY_MIME.get(text)
    if allowed:
        return sorted(allowed)[0]
    return ".bin"


def _validate_image_content(data, declared_mime=None):
    """(ok, canonical_mime, error) for downloaded image bytes.

    HTML error pages (leading '<' after whitespace) and bytes with
    no recognized image signature are rejected; a declared
    Content-Type, when present, must agree in family with the
    sniffed signature.
    """
    if not data:
        return (False, None, "empty image content")
    ext = _sniff_image_ext(data)
    if ext is None:
        if data.lstrip()[:1] == b"<":
            return (False, None, "HTML/XML payload, not a supported image")
        return (False, None, "unrecognized image signature")
    mime = _IMAGE_MIME_BY_EXT[ext]
    if declared_mime:
        declared = str(declared_mime).split(";")[0].strip().lower()
        if declared:
            allowed = _IMAGE_EXTS_BY_MIME.get(declared)
            if allowed is None or ext not in allowed:
                return (False, None,
                        f"declared mime {declared} does not match "
                        f"sniffed {mime}")
    return (True, mime, "")


MAX_SVG_BYTES = 2 * 1024 * 1024
MAX_SVG_NODES = 20_000
MAX_SVG_DEPTH = 64
_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_SVG_ALLOWED_ELEMENTS = frozenset({
    "svg", "g", "defs", "symbol", "use", "image", "rect", "circle",
    "ellipse", "line", "polyline", "polygon", "path", "text", "tspan",
    "textPath", "linearGradient", "radialGradient", "stop", "pattern",
    "clipPath", "mask", "filter", "feBlend", "feColorMatrix",
    "feComponentTransfer", "feComposite", "feConvolveMatrix",
    "feDiffuseLighting", "feDisplacementMap", "feDistantLight",
    "feDropShadow", "feFlood", "feFuncA", "feFuncB", "feFuncG",
    "feFuncR", "feGaussianBlur", "feMerge", "feMergeNode",
    "feMorphology", "feOffset", "fePointLight", "feSpecularLighting",
    "feSpotLight", "feTile", "feTurbulence", "marker", "view",
    "style", "title", "desc",
})
_SVG_ALLOWED_ATTRIBUTES = frozenset({
    "id", "class", "role", "tabindex", "xml:space", "xmlns",
    "xmlns:xlink", "width", "height", "x", "y", "x1", "x2", "y1",
    "y2", "cx", "cy", "r", "rx", "ry", "d", "points", "transform",
    "viewBox", "preserveAspectRatio", "fill", "fill-opacity",
    "fill-rule", "stroke", "stroke-width", "stroke-linecap",
    "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
    "stroke-opacity", "stroke-miterlimit", "opacity", "color",
    "display", "visibility", "overflow", "clip", "clip-rule",
    "clip-path", "mask", "filter", "marker-start", "marker-mid",
    "marker-end", "stop-color", "stop-opacity", "offset",
    "gradientUnits", "gradientTransform", "spreadMethod", "fx", "fy",
    "fr", "patternUnits", "patternContentUnits", "patternTransform",
    "clipPathUnits", "maskUnits", "maskContentUnits", "filterUnits",
    "primitiveUnits", "markerWidth", "markerHeight", "refX", "refY",
    "orient", "markerUnits", "href", "preserveAlpha", "in", "in2",
    "result", "mode", "type", "values", "tableValues", "slope",
    "intercept", "amplitude", "exponent", "operator", "k1", "k2",
    "k3", "k4", "stdDeviation", "edgeMode", "dx", "dy", "radius",
    "scale", "baseFrequency", "numOctaves", "seed", "stitchTiles",
    "surfaceScale", "specularConstant", "specularExponent",
    "diffuseConstant", "kernelMatrix", "kernelUnitLength", "order",
    "divisor", "bias", "targetX", "targetY", "textLength",
    "lengthAdjust", "rotate", "startOffset", "method", "spacing",
    "side", "dominant-baseline", "text-anchor", "font-family",
    "font-size", "font-style", "font-weight", "letter-spacing",
    "word-spacing", "direction", "unicode-bidi", "writing-mode",
    "shape-rendering", "text-rendering", "image-rendering",
    "color-interpolation", "color-interpolation-filters",
    "paint-order", "vector-effect", "mix-blend-mode", "isolation",
    "pointer-events", "color-profile", "stroke-linejoin",
})
_SVG_PAINT_ATTRIBUTES = frozenset({
    "fill", "stroke", "clip-path", "mask", "filter", "marker-start",
    "marker-mid", "marker-end", "color-profile",
})
_SVG_DISALLOWED_ELEMENTS = frozenset({
    "script", "foreignObject", "handler", "listener", "prefetch",
    "animate", "animateMotion", "animateTransform", "set", "discard",
})


class _SvgLimitError(Exception):
    pass


def _svg_parser():
    return etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False,
        huge_tree=False, recover=False)


def _svg_local_name(name):
    if not isinstance(name, str):
        return ""
    if "}" in name:
        name = name.rsplit("}", 1)[-1]
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    return name


def _svg_has_doctype_or_entity(data):
    lowered = bytes(data or b"").lower()
    return b"<!doctype" in lowered or b"<!entity" in lowered


def _svg_root_kind(data: bytes):
    """Return '.svg' only for an exact SVG-namespace <svg> root."""
    raw = bytes(data or b"")
    if not raw or len(raw) > MAX_SVG_BYTES \
            or _svg_has_doctype_or_entity(raw):
        return None
    if raw.lstrip()[:1] != b"<":
        return None
    try:
        root = etree.fromstring(raw, _svg_parser())
    except Exception:
        return None
    if not isinstance(root.tag, str):
        return None
    if root.tag != "{" + _SVG_NS + "}svg":
        return None
    return ".svg"


def _epub_data_uri_raster_is_safe(value):
    text = str(value or "").strip()
    if not _is_data_uri(text) or not _epub_data_uri_is_safe(text):
        return False
    meta = text[5:].split(",", 1)[0].strip().lower()
    mime = meta.split(";", 1)[0].strip()
    return mime in {
        "image/png", "image/jpeg", "image/jpg", "image/gif",
        "image/webp",
    }


def _svg_safe_href(value):
    text = str(value or "").strip()
    if not text:
        return False
    if text.startswith("#") and len(text) > 1 \
            and not any(ch.isspace() or ord(ch) < 0x20
                        or ord(ch) == 0x7F for ch in text):
        return True
    return _epub_data_uri_raster_is_safe(text)


def _svg_css_text(text, declarations_only=False):
    """tinycss2 pass removing every non-fragment url() and @import."""
    if declarations_only:
        return _epub_sanitize_style_attribute(
            str(text or ""), member_paths=frozenset(),
            fragment_only=True)
    return _safe_epub_css(
        str(text or ""), member_paths=frozenset(),
        allow_import=False, fragment_only=True)


def _svg_paint_is_safe(value):
    text = str(value or "").strip()
    if not text:
        return False
    sanitized = _svg_css_text("x:" + text, declarations_only=True)
    return bool(sanitized.strip())


def sanitize_svg_bytes(data: bytes):
    """Strict static SVG sanitizer for EPUB packaging.

    Returns sanitized UTF-8 bytes, the original bytes when nothing
    needed changing, or None for a non-SVG/unparseable/over-limit or
    actively unsafe document that cannot be reduced safely.
    """
    raw = bytes(data or b"")
    if not raw or len(raw) > MAX_SVG_BYTES \
            or _svg_root_kind(raw) != ".svg":
        return None
    try:
        root = etree.fromstring(raw, _svg_parser())
    except Exception:
        return None
    changed = False
    counter = [0]

    def clean(node, depth):
        nonlocal changed
        if depth > MAX_SVG_DEPTH:
            raise _SvgLimitError("svg depth limit")
        counter[0] += 1
        if counter[0] > MAX_SVG_NODES:
            raise _SvgLimitError("svg node limit")
        if not isinstance(node.tag, str):
            return False
        local = _svg_local_name(node.tag)
        if local in _SVG_DISALLOWED_ELEMENTS \
                or local not in _SVG_ALLOWED_ELEMENTS:
            return False
        if node.tag.startswith("{") \
                and not node.tag.startswith("{" + _SVG_NS + "}"):
            return False
        if local == "style":
            text = node.text or ""
            safe = _svg_css_text(text, declarations_only=False)
            if not safe.strip():
                return False
            if safe != text:
                node.text = safe
                changed = True
            for child in list(node):
                node.remove(child)
                changed = True
            return True
        for attr in list(node.attrib):
            attr_name = str(attr)
            local_attr = _svg_local_name(attr_name)
            value = node.get(attr)
            lower_name = attr_name.lower()
            if lower_name.startswith("on") or lower_name == "xml:base" \
                    or local_attr.startswith("on"):
                del node.attrib[attr]
                changed = True
                continue
            if attr_name == "{" + _XLINK_NS + "}href":
                if not _svg_safe_href(value):
                    del node.attrib[attr]
                    changed = True
                continue
            if local_attr == "href":
                if not _svg_safe_href(value):
                    del node.attrib[attr]
                    changed = True
                continue
            if local_attr == "style":
                safe = _svg_css_text(value, declarations_only=True)
                if not safe.strip():
                    del node.attrib[attr]
                    changed = True
                elif safe != value:
                    node.set(attr, safe)
                    changed = True
                continue
            if local_attr in _SVG_PAINT_ATTRIBUTES:
                if not _svg_paint_is_safe(value):
                    del node.attrib[attr]
                    changed = True
                continue
            if local_attr.startswith("aria-"):
                continue
            if local_attr not in _SVG_ALLOWED_ATTRIBUTES:
                del node.attrib[attr]
                changed = True
        for child in list(node):
            if not clean(child, depth + 1):
                node.remove(child)
                changed = True
        return True

    try:
        if not clean(root, 0):
            return None
    except _SvgLimitError:
        return None
    except Exception:
        return None
    if not changed and counter[0] == 1 and not list(root):
        # Root-only safe SVG still returns its original bytes below.
        pass
    if not changed:
        return raw
    try:
        return etree.tostring(
            root, encoding="utf-8", xml_declaration=False)
    except Exception:
        return None


MAX_EPUB_IMAGE_PIXELS = 40_000_000


def _epub_safe_raster(data, mime):
    """Decode one AVIF/BMP image and re-encode for EPUB 3.3 readers.

    Returns ``(bytes, mime, ext)`` (ext ``png`` or ``jpg``), or None
    on decode failure/pixel-cap violation. Animated inputs use frame 0
    only; BMP always becomes lossless PNG; AVIF keeps alpha via PNG and
    otherwise becomes JPEG.
    """
    declared = str(mime or "").split(";")[0].strip().lower()
    if declared not in ("image/avif", "image/bmp", "image/x-bmp"):
        return None
    try:
        image = Image.open(io.BytesIO(bytes(data or b"")))
        image.seek(0)
        width, height = image.size
        if width * height > MAX_EPUB_IMAGE_PIXELS:
            return None
        image.load()
    except (Image.UnidentifiedImageError,
            Image.DecompressionBombError, OSError, ValueError):
        return None
    try:
        alpha = (
            "A" in image.getbands()
            or image.mode in ("RGBA", "LA")
            or (image.mode == "P"
                and "transparency" in image.info)
        )
        buf = io.BytesIO()
        if declared != "image/avif" or alpha:
            mode = "RGBA" if alpha else "RGB"
            image.convert(mode).save(buf, "PNG", optimize=True)
            return bytes(buf.getvalue()), "image/png", "png"
        image.convert("RGB").save(
            buf, "JPEG", quality=85, optimize=True)
        return bytes(buf.getvalue()), "image/jpeg", "jpg"
    except (OSError, ValueError):
        return None


def _epub_book_image_member(sha, relative_path, data, mime):
    """Normalize one image to (images/<sha>.<ext>, book_bytes, mime).

    SVG gets its strict sanitized variant under the same .svg member;
    AVIF/BMP are re-encoded to PNG/JPEG under images/<sha>.<ext>;
    other images pass through unchanged. None means unavailable for
    EPUB.
    """
    name = Path(str(relative_path or "")).name
    text = str(relative_path or "").strip()
    if "/" in text and not text.startswith("images/"):
        return None
    if not name or not str(sha or "").strip():
        return None
    member = f"images/{name}"
    declared = str(mime or "").split(";")[0].strip().lower()
    if declared == "image/svg+xml" or name.lower().endswith(".svg"):
        sanitized = sanitize_svg_bytes(data)
        if sanitized is None:
            return None
        return member, sanitized, "image/svg+xml"
    if declared in ("image/avif", "image/bmp", "image/x-bmp") \
            or name.lower().endswith((".avif", ".bmp")):
        raster = _epub_safe_raster(data, declared or mime)
        if raster is None:
            return None
        raster_bytes, raster_mime, ext = raster
        stem = str(sha or "").strip().lower() or Path(name).stem
        return f"images/{stem}.{ext}", raster_bytes, raster_mime
    return member, bytes(data or b""), declared or mime


def _pick_srcset_candidate(srcset):
    """Best URL from a srcset: largest width descriptor, else
    largest density descriptor, else the first candidate."""
    entries = []
    for part in str(srcset or "").split(","):
        tokens = part.split()
        if not tokens:
            continue
        width = density = None
        for token in tokens[1:]:
            if token.endswith("w") and token[:-1].isdigit():
                width = int(token[:-1])
            elif token.endswith("x"):
                try:
                    density = float(token[:-1])
                except ValueError:
                    pass
        entries.append((tokens[0], width, density))
    if not entries:
        return None
    widths = [e for e in entries if e[1] is not None]
    if widths:
        return max(widths, key=lambda e: e[1])[0]
    densities = [e for e in entries if e[2] is not None]
    if densities:
        return max(densities, key=lambda e: e[2])[0]
    return entries[0][0]


def _resolve_image_url(candidate, post_url=""):
    resolved = urljoin(post_url, candidate.strip()) if post_url \
        else candidate.strip()
    if resolved.startswith("//"):
        resolved = "https:" + resolved
    return resolved


def _image_candidate_url(img_tag, post_url=""):
    """Source URL for one <img>: srcset (picture <source> first, then
    img srcset) > src > data-src > data-original, resolved against
    post_url when given."""
    parent = getattr(img_tag, "parent", None)
    if getattr(parent, "name", None) == "picture":
        for source in parent.find_all("source"):
            picked = _pick_srcset_candidate(source.get("srcset"))
            if picked:
                return _resolve_image_url(picked, post_url)
    picked = _pick_srcset_candidate(img_tag.get("srcset"))
    if picked:
        return _resolve_image_url(picked, post_url)
    for attr in ("src", "data-src", "data-original"):
        value = (img_tag.get(attr) or "").strip()
        if value:
            return _resolve_image_url(value, post_url)
    return None


def _image_candidates(container, post_url="", start=1):
    """Ordered (ordinal, img_tag, url) embed candidates in container.

    Shared by embed_images_and_save and the content-refresh
    fingerprint probe so both pick exactly the same source per
    <img> (see _image_candidate_url). Ordinal is the 1-based index
    among ALL <img> tags (the embed local-name rule); only
    http/https URLs are candidates. ``start`` offsets ordinals so
    a following fragment (comments) continues the combined order.
    """
    candidates = []
    if container is None:
        return candidates
    try:
        img_tags = container.find_all("img")
    except Exception:
        return candidates
    for idx, img_tag in enumerate(img_tags, start=start):
        src = _image_candidate_url(img_tag, post_url)
        if src and src.startswith(("http://", "https://")):
            candidates.append((idx, img_tag, src))
    return candidates


def _image_candidate_urls(container, post_url=""):
    """Ordered resolved candidate URLs (fingerprint image list)."""
    return [src for _idx, _tag, src in _image_candidates(container,
                                                         post_url)]


def _srcset_urls(value) -> list:
    if isinstance(value, list):
        value = " ".join(str(v) for v in value)
    urls = []
    for part in str(value or "").split(","):
        tokens = part.split()
        if tokens:
            urls.append(tokens[0])
    return urls


def _strip_img_srcset(img_tag, local_name=None) -> None:
    """Drop srcset (and remote/unchosen source src) from one <img>.

    The picked candidate is already reflected in img[src]; keeping
    srcset would leak the unpicked remote URLs into MD/EPUB/DB html.
    <source src> is kept only when it is the chosen local file.
    """
    img_tag.attrs.pop("srcset", None)
    parent = getattr(img_tag, "parent", None)
    if getattr(parent, "name", None) != "picture":
        return
    chosen = f"./images/{local_name}" if local_name else None
    for source in parent.find_all("source"):
        source.attrs.pop("srcset", None)
        src = source.get("src") or ""
        if src and src != chosen and not src.startswith("./images/"):
            source.attrs.pop("src", None)


def _match_image_record(value, norm_rows):
    """Record matching one URL-ish value, or None.

    Exact source_url / relative_path / local_name basename first,
    then a unique stem fallback (canonical ext may differ from the
    URL/local ext for the same bytes).
    """
    value = str(value or "").strip()
    if not value:
        return None
    norm = value[2:] if value.startswith("./") else value
    base = Path(urlparse(value).path).name
    for rec in norm_rows:
        if value == rec["source_url"] or norm == rec["relative_path"] \
                or norm == f"images/{rec['local_name']}" \
                or (base and base == rec["local_name"]) \
                or (base and base == rec["stored_name"]):
            return rec
    if base:
        stem = base.rsplit(".", 1)[0]
        stem_hits = [
            rec for rec in norm_rows
            if stem and stem in {
                Path(rec["local_name"]).stem, rec["stored_name"].rsplit(
                    ".", 1)[0]}]
        if len(stem_hits) == 1:
            return stem_hits[0]
    return None


def _img_candidate_values(img_tag) -> list:
    """URL values of one <img> in candidate-priority order."""
    values = []
    parent = getattr(img_tag, "parent", None)
    if getattr(parent, "name", None) == "picture":
        for source in parent.find_all("source"):
            values += _srcset_urls(source.get("srcset"))
            if source.get("src"):
                values.append(source.get("src"))
    values += _srcset_urls(img_tag.get("srcset"))
    for attr in ("src", "data-src", "data-original"):
        if img_tag.get(attr):
            values.append(img_tag.get(attr))
    return values


def _rewrite_stored_image_srcs(html_text, rows) -> str:
    """DOM-rewrite stored html srcs to content-addressed names.

    ``rows`` are normalized image records carrying source_url,
    local_name and relative_path (images/<sha>.<ext>). Every
    <img>/<source> whose src/srcset/data candidate matches a row
    gets src=./<relative_path>; srcset is removed from all img and
    source tags (H5/9.2: no remote srcset survives into stored
    html). Rows without a relative_path (failed downloads) never
    match, so their tags keep the downstream placeholder logic.
    Returns the input unchanged when nothing matches.
    """
    if not html_text:
        return html_text or ""
    norm_rows = []
    for row in rows or []:
        rel = row.get("relative_path") or ""
        if not rel:
            continue
        if not rel.startswith("images/"):
            rel = f"images/{Path(rel).name}"
        norm_rows.append({
            "source_url": row.get("source_url") or "",
            "local_name": Path(row.get("local_name") or "").name,
            "relative_path": rel,
            "stored_name": Path(rel).name,
        })
    if not norm_rows:
        return html_text
    soup = BeautifulSoup(str(html_text), "html.parser")
    had_srcset = any(
        t.get("srcset") for t in soup.find_all(["img", "source"]))
    changed = False
    for img_tag in soup.find_all("img"):
        rec = None
        for value in _img_candidate_values(img_tag):
            rec = _match_image_record(value, norm_rows)
            if rec is not None:
                break
        if rec is not None:
            img_tag["src"] = f"./{rec['relative_path']}"
            changed = True
        _strip_img_srcset(
            img_tag, Path(rec["local_name"]).name if rec else None)
        if rec is not None and "srcset" in (img_tag.attrs or {}):
            changed = True
    for source in soup.find_all("source"):
        src = source.get("src") or ""
        rec = _match_image_record(src, norm_rows) if src else None
        if rec is not None:
            # A <source src> naming the picked image follows it.
            if f"./{rec['relative_path']}" != src:
                source["src"] = f"./{rec['relative_path']}"
                changed = True
        if "srcset" in (source.attrs or {}):
            source.attrs.pop("srcset", None)
            changed = True
    if not changed and not had_srcset:
        # Nothing matched and nothing to strip: preserve the input
        # byte-for-byte instead of a re-serialized soup.
        return html_text
    return str(soup)


def _sniff_image_ext(data: bytes) -> str | None:
    """Canonical extension from magic bytes (None if unknown).

    Dedup is by SHA-256 of the actual bytes, so the stored media
    filename must not depend on the (possibly wrong) URL extension:
    the same bytes served as .jpg and as .png are one image.
    """
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    if data[4:8] == b"ftyp":
        try:
            box = int.from_bytes(data[:4], "big")
        except Exception:
            box = 0
        end = min(len(data), box if box >= 12 else min(len(data), 64))
        brands = data[8:end]
        if b"avif" in brands or b"avis" in brands:
            return ".avif"
    if data.lstrip()[:1] == b"<":
        if _svg_root_kind(data) == ".svg":
            return ".svg"
    return None


# review12 #24 §4: font magic bytes -> canonical extension/mime. The
# signature wins over the (possibly wrong) URL extension because
# dedup is by SHA-256 of the actual bytes.
_FONT_SIGNATURES = (
    (b"wOF2", ".woff2", "font/woff2"),
    (b"wOFF", ".woff", "font/woff"),
    (b"OTTO", ".otf", "font/otf"),
    (b"\x00\x01\x00\x00", ".ttf", "font/ttf"),
    (b"true", ".ttf", "font/ttf"),
    (b"ttcf", ".ttf", "font/ttf"),
)
_FONT_EXTS_BY_NAME = {
    ".woff2": ".woff2", ".woff": ".woff", ".ttf": ".ttf",
    ".otf": ".otf", ".eot": ".eot",
}
# Declared media type -> canonical extension (the promotion path has
# no bytes to sniff, only the recorded mime).
_FONT_MIME_EXT = {
    "font/woff2": ".woff2", "font/woff": ".woff", "font/ttf": ".ttf",
    "font/otf": ".otf", "application/font-woff": ".woff",
    "application/font-woff2": ".woff2",
    "application/x-font-ttf": ".ttf", "application/x-font-otf": ".otf",
    "application/vnd.ms-opentype": ".eot",
}


def _font_ext_for_mime(mime) -> str:
    """Whitelisted font extension for a declared media type.

    An unknown type gets the ``.bin``-equivalent: an opaque binary
    that the packager will refuse rather than rename (review12 §4).
    """
    text = str(mime or "").split(";")[0].strip().lower()
    return _FONT_MIME_EXT.get(text, ".bin")


def _sniff_font_ext(data: bytes) -> str | None:
    """Canonical font extension from magic bytes (None if unknown)."""
    for signature, ext, _mime in _FONT_SIGNATURES:
        if data[:len(signature)] == signature:
            return ext
    return None


def _font_ext_for_name(basis) -> str | None:
    """Whitelisted font extension of a local name / URL (else None).

    A path whose extension is not a known font type is refused (§4:
    "else .bin-equivalent refusal"): an unknown extension would put
    an opaque binary in the book.
    """
    suffix = Path(str(basis or "")).suffix.lower()
    return _FONT_EXTS_BY_NAME.get(suffix)


def _resource_mime_for_role(role, data: bytes):
    """Canonical mime for captured bytes of one role (None if not)."""
    if role == _RESOURCE_ROLE_STYLESHEET:
        return "text/css"
    if role == _RESOURCE_ROLE_IMAGE:
        ext = _sniff_image_ext(data)
        return _IMAGE_MIME_BY_EXT.get(ext) if ext else None
    for _signature, _ext, mime in _FONT_SIGNATURES:
        if data[:len(_signature)] == _signature:
            return mime
    return None


def _resource_byte_cap(role) -> int:
    """Per-role byte cap for one captured resource body."""
    if role == _RESOURCE_ROLE_FONT:
        return MAX_FONT_BYTES
    if role == _RESOURCE_ROLE_IMAGE:
        return MAX_IMAGE_BYTES
    return MAX_CSS_BYTES


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f"{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _sha256_file(path) -> str:
    """SHA-256 hex digest of a file's bytes."""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _tmp_artifact_path(path: Path) -> Path:
    return path.with_name(
        f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")


def _fsync_file(path) -> None:
    """Best-effort flush/fsync of a just-written file."""
    try:
        with open(path, "r+b") as f:
            f.flush()
            os.fsync(f.fileno())
    except (OSError, ValueError):
        pass


def _commit_replace(path: Path, tmp: Path, validator) -> str:
    """Validate tmp, then atomically replace path; return sha256.

    On any failure the tmp file is removed and a previously valid
    target is left untouched.
    """
    try:
        if validator is not None and not validator(tmp):
            raise ValueError(f"artifact validation failed: {path}")
        _fsync_file(tmp)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return _sha256_file(path)


def commit_artifact(path, write_fn, validator=None) -> str:
    """Write via a same-directory tmp file, validate, os.replace.

    write_fn(tmp_path) produces the artifact bytes at tmp; the tmp
    file is fsynced before replacement. Returns the SHA-256 hex of
    the final file. Validation failure raises ValueError and leaves
    any previous valid target untouched (tmp removed).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_artifact_path(path)
    try:
        write_fn(tmp)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return _commit_replace(path, tmp, validator)


async def commit_artifact_async(path, write_fn, validator=None) -> str:
    """Async commit_artifact: write_fn(tmp) is awaited when it
    returns an awaitable (e.g. Playwright page.pdf)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_artifact_path(path)
    try:
        result = write_fn(tmp)
        if inspect.isawaitable(result):
            await result
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return _commit_replace(path, tmp, validator)


PDF_EOF_WINDOW = 1024
_PDF_CHECK_TIMEOUT = 30


def validate_pdf_bytes(data: bytes) -> bool:
    """Structural, dependency-free PDF validation.

    Requires a ``%PDF-`` header, ``%%EOF`` in the final
    :data:`PDF_EOF_WINDOW` bytes, and page evidence: a visible
    ``/Type /Page``, a positive ``/Count``, or a `/ObjStm`/`/XRef`
    stream (the page dictionary may be compressed there). No optional
    Python parser is imported.
    """
    if not data or not data.startswith(b"%PDF-"):
        return False
    if b"%%EOF" not in data[-PDF_EOF_WINDOW:]:
        return False
    if re.search(rb"/Type\s*/Page[^s]", data):
        return True
    if b"/ObjStm" in data or b"/XRef" in data:
        return True
    match = re.search(rb"/Count\s+(\d+)", data)
    return bool(match and int(match.group(1)) >= 1)


def _pdf_external_check(path):
    """Optional ``pdfinfo``/``qpdf --check`` verdict.

    Returns ``None`` when ``LJ_PDF_CHECK=none`` or neither external
    tool is installed, otherwise the tool's boolean verdict. This is
    optional host tooling, never a test dependency.
    """
    mode = str(os.getenv("LJ_PDF_CHECK", "auto")).strip().lower()
    if mode == "none":
        return None
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        try:
            result = subprocess.run(
                [pdfinfo, str(path)], capture_output=True, text=True,
                timeout=_PDF_CHECK_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if getattr(result, "returncode", 1) != 0:
            return False
        match = re.search(
            r"^Pages:\s*(\d+)", getattr(result, "stdout", "") or "",
            re.MULTILINE)
        return bool(match and int(match.group(1)) >= 1)
    qpdf = shutil.which("qpdf")
    if qpdf:
        try:
            result = subprocess.run(
                [qpdf, "--check", str(path)], capture_output=True,
                text=True, timeout=_PDF_CHECK_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return getattr(result, "returncode", 1) == 0
    return None


def validate_pdf_file(path) -> bool:
    """Structural file validation plus the optional external check."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return False
    if not validate_pdf_bytes(data):
        return False
    external = _pdf_external_check(path)
    return True if external is None else external


def _pdf_bytes_present(path) -> bool:
    """True when the file at path passes validate_pdf_file."""
    return validate_pdf_file(path)


_UNSET_SENTINEL = object()

# #26: one retry pass fetches at most this many due resource rows.
MAX_RESOURCE_RETRIES_PER_RUN = 200


def _image_row_due(row, include_permanent, now_dt) -> bool:
    """Due-for-retry predicate for one post_images row dict."""
    kind = row.get("kind")
    status = row.get("status")
    if kind in ("permanent", "blocked") or (
            kind is None and status == "unavailable"):
        return bool(include_permanent)
    next_retry_at = row.get("next_retry_at")
    if not next_retry_at:
        return True
    due_dt = _parse_iso_datetime(next_retry_at)
    if due_dt is None:
        return True
    moment = now_dt or datetime.datetime.now(datetime.timezone.utc)
    return due_dt <= moment


def _resource_row_due(row, include_permanent, now_dt) -> bool:
    """Due-for-retry predicate for one post_resources row dict.

    ``skipped`` rows are never retried (they were deliberately not
    fetched); permanent/blocked rows only with ``include_permanent``;
    everything else follows the image due-time rule.
    """
    if row.get("status") == "skipped":
        return False
    return _image_row_due(row, include_permanent, now_dt)


def _image_kind_and_retry(status, error, attempts):
    """(kind, next_retry_at) for an image outcome; downloaded -> (None, None)."""
    if status == "downloaded":
        return None, None
    kind = classify_failure("image", message=str(error or ""))
    next_retry_at = None
    if kind in ("transient", "suspect"):
        base = datetime.datetime.now(datetime.timezone.utc)
        nxt = base + datetime.timedelta(
            seconds=failure_backoff_seconds(attempts))
        next_retry_at = nxt.isoformat()
    return kind, next_retry_at


def pending_image_retries(store, include_permanent=False, now=None,
                          post_id=None):
    """Module-level wrapper: due failed image rows in ``store``."""
    return store.pending_image_retries(
        post_id, include_permanent=include_permanent, now=now)


def record_image_result(store, post_id, ordinal, **fields):
    """Module-level wrapper around YearEpubStore.record_image_result.

    Accepts friendly field names: sha256/sha/image_sha256, status,
    error/last_error, attempts/attempt_count, mime_type, size_bytes,
    relative_path, kind, next_retry_at, alt_text, consumers.
    """
    sha = fields.pop("sha256", None)
    if sha is None:
        sha = fields.pop("sha", None)
    if sha is None:
        sha = fields.pop("image_sha256", None)
    else:
        fields.pop("sha", None)
        fields.pop("image_sha256", None)
    error = fields.pop("error", None)
    if error is None:
        error = fields.pop("last_error", None)
    else:
        fields.pop("last_error", None)
    attempts = fields.pop("attempts", None)
    if attempts is None:
        attempts = fields.pop("attempt_count", None)
    else:
        fields.pop("attempt_count", None)
    return store.record_image_result(
        post_id, ordinal, sha, fields.pop("status", None), error,
        attempts, fields.pop("mime_type", None),
        fields.pop("size_bytes", None),
        fields.pop("relative_path", None), **fields)


_MD_WRITE_FAILED_PREFIX = "md write failed:"


def record_resource_result(store, post_id, ordinal, **fields):
    """Module-level wrapper around
    YearEpubStore.record_resource_result.

    Accepts friendly field names: sha256/sha/resource_sha256, status,
    error/last_error, attempts/attempt_count, mime_type, size_bytes,
    relative_path, kind, next_retry_at, consumers.
    """
    sha = fields.pop("sha256", None)
    if sha is None:
        sha = fields.pop("sha", None)
    else:
        fields.pop("sha", None)
    if sha is None:
        sha = fields.pop("resource_sha256", None)
    error = fields.pop("error", None)
    if error is None:
        error = fields.pop("last_error", None)
    attempts = fields.pop("attempts", None)
    if attempts is None:
        attempts = fields.pop("attempt_count", None)
    else:
        fields.pop("attempt_count", None)
    return store.record_resource_result(
        post_id, ordinal, sha, fields.pop("status", None), error,
        attempts, fields.pop("mime_type", None),
        fields.pop("size_bytes", None),
        fields.pop("relative_path", None), **fields)


def _consumer_status_and_error(rec):
    """Map an embed/manual record to (row_status, row_error).

    H5 split-consumer encoding (no new DB column): when validated
    bytes exist for the canonical store the row status is
    "downloaded" (EPUB uses the image, pending retries skip it),
    and an MD-copy failure is encoded in the error text as
    "md write failed: ..." with consumers still naming md, so
    recovery can recreate the MD copy from the store with no
    refetch and then clear the marker. Failed fetches keep their
    detailed status (retryable_failed/unavailable) unchanged.
    """
    status = rec.get("status") or "unavailable"
    error = rec.get("error") or rec.get("last_error") or ""
    bytes_ok = status == "downloaded" \
        or rec.get("epub_status") == "downloaded" \
        or rec.get("md_status") == "downloaded"
    if bytes_ok and (rec.get("data") is not None
                     or rec.get("sha256") or rec.get("image_sha256")
                     or status == "downloaded"):
        status = "downloaded"
    if status == "downloaded" and rec.get("md_status") == "failed":
        if error and not error.startswith(_MD_WRITE_FAILED_PREFIX):
            error = f"{_MD_WRITE_FAILED_PREFIX} {error}"
        elif not error:
            error = _MD_WRITE_FAILED_PREFIX
    return status, error


def _is_md_write_failed_row(row) -> bool:
    """True for downloaded rows whose MD copy must be recreated
    from the canonical store (H5 error-marker encoding)."""
    if not isinstance(row, dict):
        return False
    if row.get("status") != "downloaded" or not row.get("image_sha256"):
        return False
    error = row.get("last_error") or row.get("error") or ""
    return str(error).startswith(_MD_WRITE_FAILED_PREFIX)


class YearEpubStore:
    """Per-year SQLite EPUB source store (stdlib sqlite3 only).

    create=True: opens/creates the DB (schema v2, migrating v1) under
    epub/<year>/epub-data/. create=False: opens an existing DB
    read-only (URI mode=ro); a missing DB yields a missing-state
    store whose reads return empty/False and which creates nothing
    (used by preflight and read-only mode).
    """

    def __init__(self, base_dir, year, *, create=True):
        self._create_mode = bool(create)
        self.base_dir = Path(base_dir)
        self.year = int(year)
        self.db_path = epub_db_path(base_dir, year)
        self.media_dir = epub_media_dir(base_dir, year)
        # review12 #24 §1: captured stylesheet/font media pools.
        self.styles_dir = epub_styles_dir(base_dir, year)
        self.fonts_dir = epub_fonts_dir(base_dir, year)
        self._conn = None
        self.missing = False
        # True only for a validated create=False connection; drives
        # the -wal/-shm cleanup in close() (see there).
        self._read_only_validated = False
        if create:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys=ON")
            # Refuse an unsupported future schema BEFORE WAL or any
            # executescript: such a database must stay untouched.
            try:
                has_meta = self._conn.execute(
                    "SELECT 1 FROM sqlite_master"
                    " WHERE type = 'table' AND name = 'meta'"
                ).fetchone() is not None
                early_version = (
                    self._read_schema_version() if has_meta else None)
            except sqlite3.Error:
                early_version = None
            if early_version is not None \
                    and early_version not in EPUB_SUPPORTED_SCHEMA_VERSIONS:
                self.close()
                raise RuntimeError(
                    f"EPUB database {self.db_path} has schema "
                    f"version {early_version!r}; this version supports "
                    f"{sorted(EPUB_SUPPORTED_SCHEMA_VERSIONS)}. "
                    "Upgrade lj-archiver or rebuild the epub/ "
                    "directory from scratch."
                )
            # Multi-process hardening: another process may hold the
            # same yearly DB open and write concurrently, so wait
            # out lock contention (30s) instead of failing with
            # "database is locked", and use WAL so writers/readers
            # do not block each other. WAL is a persistent per-file
            # setting: mode=ro connections can read WAL databases
            # on local disk while the -wal/-shm sidecars are
            # accessible (a ro open may recreate them transiently;
            # close() cleans them up again). Both pragmas are
            # best-effort: some filesystems reject WAL, and that
            # must never fail opening the store (busy_timeout alone
            # still serialises writers safely in DELETE mode).
            try:
                self._conn.execute("PRAGMA busy_timeout=30000")
            except sqlite3.Error as e:
                logger.debug(
                    f"EPUB database {self.db_path}: busy_timeout "
                    f"pragma failed ({e}); continuing without it")
            try:
                row = self._conn.execute(
                    "PRAGMA journal_mode=WAL").fetchone()
                if row is None or str(row[0]).lower() != "wal":
                    logger.warning(
                        f"EPUB database {self.db_path}: WAL journal "
                        f"mode unavailable "
                        f"({row[0] if row else 'no result'}); "
                        "continuing in the existing journal mode")
            except sqlite3.Error as e:
                logger.debug(
                    f"EPUB database {self.db_path}: WAL pragma "
                    f"failed ({e}); continuing without WAL")
            self._conn.executescript(_YEAR_SCHEMA)
            existing_version = self._read_schema_version()
            if existing_version is None or \
                    existing_version in EPUB_SUPPORTED_SCHEMA_VERSIONS:
                # Fresh or v1/v2 DB: migrate in place to v2. A future
                # schema version must be refused untouched (below).
                self._migrate_schema_v2()
            version = self._read_schema_version()
            if version not in EPUB_SUPPORTED_SCHEMA_VERSIONS:
                self.close()
                raise RuntimeError(
                    f"EPUB database {self.db_path} has schema "
                    f"version {version!r}; this version supports "
                    f"{sorted(EPUB_SUPPORTED_SCHEMA_VERSIONS)}. "
                    "Upgrade lj-archiver or rebuild the epub/ "
                    "directory from scratch."
                )
        elif self.db_path.exists():
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            # Read-only connections never set WAL (a ro connection
            # must not change persistent settings or create files
            # beyond what SQLite itself needs to read a WAL DB);
            # they only wait out lock contention like writers do.
            # PRAGMA busy_timeout on a ro connection is allowed and
            # writes nothing; timeout=30 covers the connect itself.
            self._conn = sqlite3.connect(uri, uri=True, timeout=30)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys=ON")
            try:
                self._conn.execute("PRAGMA busy_timeout=30000")
            except sqlite3.Error as e:
                logger.debug(
                    f"EPUB database {self.db_path}: busy_timeout "
                    f"pragma failed ({e}); continuing without it")
            try:
                version = self._read_schema_version()
            except sqlite3.Error as e:
                logger.error(
                    f"EPUB database {self.db_path} unreadable ({e}); "
                    "treating as missing")
                self.close()
                version = "unreadable"
            if version not in EPUB_SUPPORTED_SCHEMA_VERSIONS:
                if version != "unreadable":
                    logger.error(
                        f"EPUB database {self.db_path} has unsupported "
                        f"schema version {version!r}; treating as missing")
                self.close()
                self.missing = True
            else:
                self._read_only_validated = True
        else:
            self.missing = True

    def _read_schema_version(self) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        return row[0] if row else None

    # -- source/published generations (M2) --------------------------
    # meta['source_generation'] is bumped by +1 in the SAME
    # transaction as every mutation that changes the published
    # (main) book content. meta['published_generation'] records the
    # generation the current book file was built from; it is set
    # only after a successful os.replace, under the publish lock.
    # A MISSING entry still reads as 0 (pre-M2 databases), but a
    # byte that is present but unparseable, or any SQLite failure,
    # is an error: never silently downgrade it to generation 0,
    # which could fake a successful generation comparison. The bump
    # itself reuses that strict read, so a corrupt value aborts the
    # caller's transaction instead of being CAST back to 0.
    @staticmethod
    def _bump_source_generation(conn) -> None:
        """+1 on meta['source_generation'] in the caller's transaction.

        The current value is read with the strict ``_read_generation``:
        a MISSING row starts from 0 (legacy pre-M2 databases keep their
        documented behaviour), but a present-but-unparseable or
        negative value raises ValueError and any SQLite failure
        propagates. Never derive the counter in SQL with
        ``CAST(value AS INTEGER)``: CAST('bogus') is 0, so a corrupt
        byte would silently reset the generation to 1 and fake
        "nothing changed". The increment is computed in Python and
        written as a plain decimal string. No transaction is opened
        here: callers already wrap their mutations, so a raise inside
        this helper rolls the post/image changes back with them.
        """
        gen = YearEpubStore._read_generation(
            conn, "source_generation") + 1
        conn.execute(
            "INSERT INTO meta(key, value)"
            " VALUES ('source_generation', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(gen),))

    @staticmethod
    def _set_published_generation(conn, gen) -> None:
        conn.execute(
            "INSERT INTO meta(key, value)"
            " VALUES ('published_generation', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(int(gen)),))

    @staticmethod
    def _read_generation(conn, key) -> int:
        """Read one generation from meta.

        Missing metadata (``conn is None`` or no row) returns 0 so
        legacy pre-M2 databases keep their documented behaviour.
        A present-but-unparseable value raises ValueError and any
        SQLite error propagates: a database failure must never look
        like a valid generation zero.
        """
        if conn is None:
            return 0
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return 0
        value = row[0]
        try:
            gen = int(str(value).strip())
        except (TypeError, ValueError):
            raise ValueError(
                f"invalid generation metadata {key!r}: {value!r}"
            ) from None
        if gen < 0:
            raise ValueError(
                f"negative generation metadata {key!r}: {gen}")
        return gen

    def _generation_present(self, key) -> bool:
        """True when the meta row for ``key`` exists.

        SQLite errors propagate: an unreadable database must not be
        treated as "no published generation", which would fake the
        documented rebuild-once behaviour for pre-M2 archives.
        """
        if self._conn is None:
            return False
        row = self._conn.execute(
            "SELECT 1 FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row is not None

    # -- book-visible signature (review12 §4) --------------------------
    # The counter means "the published book changed", not "a write
    # happened": an identical re-upsert, a metadata-only refresh or a
    # still-failed retry that leaves the book byte-identical must not
    # force a rebuild, while every write that changes what
    # build_year_epub renders must. The contract is a deterministic
    # signature of exactly those fields, read on the caller's
    # connection INSIDE the same write transaction as the mutation
    # (once before it, once after it), so the comparison can never be
    # torn by a peer committing between a check and a write: BEGIN
    # IMMEDIATE already keeps such a writer waiting. It pins the
    # CURRENT builder's inputs only — a future reader that renders a
    # column excluded here needs its own signature field, and no
    # forward output contract is claimed.
    def _visible_signature(self, conn, post_id):
        """Book-visible signature of one post, or None when absent.

        Covers what the EPUB builder renders from the store: the
        post's url/year/title/date/html and its stored content hash,
        plus — ordered by ordinal — every image row's status, content
        SHA-256 and local media path, and every resource row that is
        actually packaged (a ``downloaded`` row whose content SHA-256
        and content-addressed media name resolve to a real member), by
        role, content SHA-256, local media path, declared media type
        and normalized source/final URL: a recovered or renamed
        resource and a URL mapping change both alter what the build
        can rewrite.

        Deliberately excluded, because the builder never reads them:
        ``captured_at``, ``fingerprint``, ``last_checked_at``,
        ``source_status``, ``comment_count`` and ``comments_status``
        (the comments themselves live inside the stored html), and the
        per-row attempt counters, error strings, retry backoff
        timestamps, failure kinds, alt texts and consumer lists.
        Resource rows the builder packages as nothing (a failed
        capture, or a downloaded row whose media is unresolvable) are
        absent here, so a failed stylesheet and no stylesheet compare
        equal while losing a packaged one does not.

        ``conn`` must be the caller's own connection, inside the write
        transaction that is about to mutate this post: reading on a
        second connection (or before the transaction begins) would
        resurrect the check-then-write race the generations exist to
        close. Returns None for a post the store does not have, so a
        new post never compares equal to a missing one.
        """
        if conn is None:
            return None
        row = conn.execute(
            "SELECT url, year, title, date, html, content_sha256"
            " FROM posts WHERE id = ?", (post_id,)).fetchone()
        if row is None:
            return None
        images = conn.execute(
            "SELECT pi.ordinal, pi.status, pi.image_sha256,"
            " im.relative_path, pi.source_url"
            " FROM post_images pi"
            " LEFT JOIN images im ON im.sha256 = pi.image_sha256"
            " WHERE pi.post_id = ?"
            " ORDER BY pi.ordinal", (post_id,)).fetchall()
        image_sig = tuple(
            (int(r[0]), r[1], r[2], r[3],
             _resource_url_key(r[4])
             if r[1] == "downloaded" and r[3] else "")
            for r in images)
        resource_sig = ()
        if self._post_resources_table_exists():
            columns = self._table_columns("post_resources")
            extra = ""
            if "position" in columns:
                extra = (", pr.position, pr.media, pr.disabled, pr.rel,"
                         " pr.alternate, pr.base_url,"
                         " pr.source_stylesheet, pr.import_position,"
                         " pr.source_type, pr.charset")
            rows = conn.execute(
                "SELECT pr.ordinal, pr.role, pr.status,"
                " pr.resource_sha256, rs.relative_path, pr.mime_type,"
                " pr.source_url, pr.final_url" + extra +
                " FROM post_resources pr"
                " LEFT JOIN resources rs"
                " ON rs.sha256 = pr.resource_sha256"
                " WHERE pr.post_id = ?"
                " ORDER BY pr.ordinal", (post_id,)).fetchall()
            packaged = []
            for raw in rows:
                (ordinal, role, status, sha, rel, mime,
                 source_url, final_url) = raw[:8]
                if status != "downloaded":
                    continue
                member_role = (role if role == _RESOURCE_ROLE_IMAGE
                               else None)
                if _epub_resource_member_name(
                        sha, rel, member_role) is None:
                    continue
                assoc = ()
                if extra and role == _RESOURCE_ROLE_STYLESHEET:
                    # Order/media/import metadata is book-visible only
                    # for stylesheets; an image/font response-order
                    # change does not alter packaged bytes.
                    assoc = tuple(raw[8:])
                packaged.append(
                    (int(ordinal), role, sha, rel, mime,
                     _resource_url_key(source_url),
                     _resource_url_key(final_url), assoc))
            resource_sig = tuple(packaged)
        styling = ""
        post_columns = self._table_columns("posts")
        if "styling_fingerprint" in post_columns:
            srow = conn.execute(
                "SELECT styling_fingerprint FROM posts WHERE id = ?",
                (post_id,)).fetchone()
            styling = (srow[0] if srow and srow[0] else "")
        return (row[0], int(row[1] or 0), row[2], row[3], row[4],
                row[5], image_sig, resource_sig, styling)

    def _bump_if_visible_changed(self, conn, post_id, before) -> None:
        """+1 on ``source_generation`` only when the book moved.

        ``before`` is the signature read inside this same write
        transaction, before the mutation. The after-read, the
        comparison and the bump all run on the caller's connection
        inside that transaction, so an unchanged post (identical
        re-upsert, metadata-only refresh, still-failed retry) leaves
        the counter — and the rebuild decision derived from it —
        exactly where it was, while any visible change still fails
        closed on corrupt metadata like every other bump (#21).
        """
        if self._visible_signature(conn, post_id) != before:
            self._bump_source_generation(conn)

    def source_generation(self) -> int:
        return self._read_generation(self._conn, "source_generation")

    def published_generation(self) -> int:
        return self._read_generation(
            self._conn, "published_generation")

    # -- write transaction helper (M3, review11 §4) -----------------
    # The publication sequence must re-read source_generation and
    # write published_generation inside ONE write transaction, so a
    # concurrent SQLite writer cannot commit between the generation
    # check and the metadata update. BEGIN IMMEDIATE takes the
    # RESERVED lock up front: competing writers wait (busy_timeout),
    # and a rollback leaves published_generation older than
    # source_generation so the next build rebuilds the book.
    def _begin_immediate(self) -> None:
        if not self._create_mode or self._conn is None:
            raise RuntimeError(
                "writable EPUB store required for publish transaction")
        if self._conn.in_transaction:
            self._conn.commit()
        self._conn.execute("BEGIN IMMEDIATE")

    def _commit(self) -> None:
        self._conn.commit()

    def _rollback(self) -> None:
        self._conn.rollback()

    @contextmanager
    def publish_transaction(self):
        """Exclusive write transaction (publish sequence and writes).

        Rolls back on any exception or early exit; commits only when
        the body completes. The generator's exit must never be
        swallowed by callers. Also used by the general book writes
        (``upsert_post``, ``promote_pending_revision``): their
        before/after visible-signature comparison and the bump must
        happen inside ONE ``BEGIN IMMEDIATE`` transaction on this
        single connection, so a concurrent writer can neither commit
        between the comparison and the mutation nor be compared
        through a second connection.
        """
        self._begin_immediate()
        try:
            yield self._conn
        except BaseException:
            try:
                self._rollback()
            except sqlite3.Error:
                pass
            raise
        else:
            self._commit()

    def mark_published(self, gen) -> None:
        """Record that the book on disk was built from generation
        ``gen``. Writable stores only; raises on read-only stores."""
        if not self._create_mode or self._conn is None:
            raise RuntimeError(
                "mark_published requires a writable EPUB store")
        with self.publish_transaction():
            self._set_published_generation(self._conn, gen)

    def _table_columns(self, table) -> set:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r[1] for r in rows}

    def _migrate_schema_v2(self) -> None:
        """Add v2 columns to a v1 database (idempotent) and stamp
        meta schema_version='2'. Only called on the create=True path;
        create=False opens never write.

        The check-and-alter runs inside one BEGIN IMMEDIATE
        transaction (re-checking the columns under the write lock),
        so concurrent creators serialize instead of racing ALTERs;
        a 'duplicate column' error means a peer already migrated
        and is swallowed as already-migrated."""
        # End any implicit transaction left by executescript so
        # BEGIN IMMEDIATE can start cleanly.
        if self._conn.in_transaction:
            self._conn.commit()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for table, additions in (
                    ("posts", _SCHEMA_V2_POSTS_COLUMNS),
                    ("post_images", _SCHEMA_V2_POST_IMAGES_COLUMNS),
                    ("post_resources", _SCHEMA_V2_RESOURCE_COLUMNS),
                    ("pending_post_resources",
                     _SCHEMA_V2_RESOURCE_COLUMNS)):
                if not self._table_exists(table):
                    continue
                existing = self._table_columns(table)
                for name, decl in additions:
                    if name not in existing:
                        try:
                            self._conn.execute(
                                f"ALTER TABLE {table} ADD COLUMN "
                                f"{name} {decl}")
                        except sqlite3.OperationalError as e:
                            if "duplicate column" not in str(e).lower():
                                raise
            # Pending-revision images table (H1) for old venues.
            self._conn.execute(_PENDING_POST_IMAGES_DDL)
            # review12 #24 §1: resource tables + guarded column.
            # Statement by statement: executescript() would commit
            # this BEGIN IMMEDIATE first.
            self._conn.execute(_RESOURCES_TABLE_DDL)
            self._conn.execute(_POST_RESOURCES_TABLE_DDL)
            self._conn.execute(_POST_RESOURCES_INDEX_DDL)
            self._conn.execute(_PENDING_POST_RESOURCES_TABLE_DDL)
            self._conn.execute(
                "INSERT INTO meta(key, value)"
                " VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (EPUB_SCHEMA_VERSION,),
            )
            self._conn.commit()
        except sqlite3.OperationalError as e:
            self._conn.rollback()
            if "duplicate column" not in str(e).lower():
                raise
        except BaseException:
            self._conn.rollback()
            raise

    def set_source_status(self, post_id, status) -> bool:
        """Set posts.source_status for one row; True if a row matched."""
        if self._conn is None:
            return False
        with self._conn:
            cur = self._conn.execute(
                "UPDATE posts SET source_status = ? WHERE id = ?",
                (status, post_id))
        return cur.rowcount > 0

    def get_post_fingerprint(self, post_id):
        """Stored posts.fingerprint for one row, or None if absent."""
        if self._conn is None:
            return None
        try:
            row = self._conn.execute(
                "SELECT fingerprint FROM posts WHERE id = ?",
                (post_id,)).fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    def record_styling_state(self, post_id, fingerprint,
                             checked_at=None, error=None) -> bool:
        """Record styling fingerprint without bumping generation.

        Used to establish the baseline on the first unchanged refresh;
        operational metadata alone never invalidates a published book.
        """
        if self._conn is None:
            return False
        cols = self._table_columns("posts")
        if "styling_fingerprint" not in cols:
            return False
        try:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE posts SET styling_fingerprint = ?,"
                    " styling_checked_at = ?, styling_error = ?"
                    " WHERE id = ?",
                    (fingerprint, checked_at or _utc_now_iso(),
                     error, post_id))
        except sqlite3.Error:
            return False
        return cur.rowcount > 0

    def touch_post_checked(self, post_id, ts) -> bool:
        """Update only posts.last_checked_at; True if a row matched."""
        if self._conn is None:
            return False
        try:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE posts SET last_checked_at = ? WHERE id = ?",
                    (ts, post_id))
        except sqlite3.Error:
            return False
        return cur.rowcount > 0

    # -- pending source revisions (G2) -------------------------------
    # A pending revision is a newer source capture held beside the
    # main revision while some enabled formats are still missing for
    # it. EPUB builds read only the main html, so a pending revision
    # is invisible until promoted.

    def _pending_images_table_exists(self) -> bool:
        return self._table_exists("pending_post_images")

    def _prepare_pending_resource_rows(self, resources):
        """Normalize pending resource records (same shape
        upsert_post accepts); downloaded bytes go to the
        content-addressed pool first, so pending rows reference a
        durable sha. Pre-resolved records (sha256 keys, no data) are
        accepted as-is and resolved against the resources pool."""
        rows = []
        for rec in resources or []:
            role = _normalize_resource_role(rec.get("role"))
            sha = rec.get("sha256") or rec.get("resource_sha256")
            relative_path = rec.get("relative_path")
            mime = rec.get("mime_type")
            size = rec.get("size_bytes")
            if rec.get("status") == "downloaded" \
                    and rec.get("data") is not None:
                info = self.store_resource_bytes(
                    rec["data"], role,
                    rec.get("local_name") or "",
                    rec.get("source_url") or "")
                sha = info["sha256"]
                relative_path = info["relative_path"]
                mime = info["mime_type"]
                size = info["size_bytes"]
            elif sha and not relative_path and self._conn is not None \
                    and self._resources_table_exists():
                try:
                    existing = self._conn.execute(
                        "SELECT relative_path, mime_type FROM resources"
                        " WHERE sha256 = ?", (sha,)).fetchone()
                except sqlite3.Error:
                    existing = None
                if existing is not None:
                    relative_path = existing["relative_path"]
                    mime = existing["mime_type"]
            row = {
                "post_id": None,  # filled by the caller
                "ordinal": int(rec.get("ordinal") or 0),
                "role": role,
                "source_url": rec.get("source_url") or "",
                "final_url": rec.get("final_url") or "",
                "relative_path": relative_path,
                "resource_sha256": sha,
                "status": rec.get("status") or "skipped",
                "attempts": int(rec.get("attempts")
                                or rec.get("attempt_count") or 0),
                "error": rec.get("error") or rec.get("last_error") or "",
                "mime_type": mime,
                "size_bytes": size,
                "next_retry_at": rec.get("next_retry_at"),
                "kind": rec.get("kind"),
                "consumers": rec.get("consumers") or "epub",
            }
            row.update(_resource_association_fields(rec))
            rows.append(row)
        return rows

    def _insert_pending_resource_rows(self, conn, post_id, rows):
        """Replace pending_post_resources for one post (in the
        caller's transaction): pool rows first (the resource_sha256
        FK points at them), then the pending rows themselves."""
        conn.execute(
            "DELETE FROM pending_post_resources WHERE post_id = ?",
            (post_id,))
        for row in rows:
            if row["resource_sha256"] and row["relative_path"] \
                    and row["mime_type"]:
                size = row.get("size_bytes")
                if size is None:
                    media = self._resource_media_path(
                        row["role"], row["relative_path"])
                    try:
                        size = media.stat().st_size
                    except OSError:
                        size = 0
                conn.execute(
                    "INSERT OR IGNORE INTO resources"
                    " (sha256, relative_path, mime_type, role,"
                    " size_bytes)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (row["resource_sha256"], row["relative_path"],
                     row["mime_type"], row["role"], int(size)))
            conn.execute(
                "INSERT INTO pending_post_resources"
                " (post_id, ordinal, role, source_url, final_url,"
                " resource_sha256, status, attempt_count, last_error,"
                " mime_type, size_bytes, next_retry_at, kind, consumers,"
                " position, media, disabled, rel, alternate, base_url,"
                " source_stylesheet, import_position, source_type,"
                " captured_at, charset)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, row["ordinal"], row["role"],
                 row["source_url"], row["final_url"],
                 row["resource_sha256"], row["status"],
                 row["attempts"], row["error"] or None,
                 row["mime_type"], row["size_bytes"],
                 row["next_retry_at"], row["kind"],
                 row["consumers"], row["position"], row["media"],
                 row["disabled"], row["rel"], row["alternate"],
                 row["base_url"], row["source_stylesheet"],
                 row["import_position"], row["source_type"],
                 row["captured_at"], row["charset"]))

    def _prepare_pending_image_rows(self, images, fingerprint):
        """Normalize pending image records (same shape upsert_post
        accepts); downloaded bytes go to the SHA store first, exactly
        as upsert_post does, so pending rows reference durable
        sha/relative_path/mime. Pre-resolved records (sha256 /
        image_sha256 keys, no data) are accepted as-is."""
        rows = []
        for rec in images or []:
            _status, _error = _consumer_status_and_error(rec)
            row = {
                "post_id": None,  # filled by caller
                "fingerprint": fingerprint,
                "ordinal": int(rec.get("ordinal") or 0),
                "source_url": rec.get("source_url") or "",
                "image_sha256": (rec.get("image_sha256")
                                 or rec.get("sha256")),
                "relative_path": rec.get("relative_path"),
                "mime_type": rec.get("mime_type"),
                "local_name": rec.get("local_name") or "",
                "alt_text": rec.get("alt_text") or "",
                "status": _status,
                "error": _error,
                "attempts": int(rec.get("attempts")
                                or rec.get("attempt_count") or 0),
                "kind": rec.get("kind"),
                "next_retry_at": rec.get("next_retry_at"),
                "consumers": rec.get("consumers") or "epub,md",
                "size_bytes": rec.get("size_bytes"),
            }
            if row["status"] == "downloaded" \
                    and rec.get("data") is not None:
                info = self.store_image_bytes(
                    rec["data"], row["local_name"], row["source_url"])
                row["image_sha256"] = info["sha256"]
                row["relative_path"] = info["relative_path"]
                row["mime_type"] = info["mime_type"]
                row["size_bytes"] = info["size_bytes"]
            elif row["image_sha256"] and not row["relative_path"] \
                    and self._conn is not None:
                try:
                    existing = self._conn.execute(
                        "SELECT relative_path, mime_type FROM images"
                        " WHERE sha256 = ?",
                        (row["image_sha256"],)).fetchone()
                except sqlite3.Error:
                    existing = None
                if existing is not None:
                    row["relative_path"] = existing["relative_path"]
                    row["mime_type"] = existing["mime_type"]
            rows.append(row)
        return rows

    def _insert_pending_image_rows(self, conn, post_id, rows):
        """Replace pending_post_images for one post (in the caller's
        transaction): images-table rows first (FK), then pending rows."""
        conn.execute(
            "DELETE FROM pending_post_images WHERE post_id = ?",
            (post_id,))
        for row in rows:
            if row["image_sha256"] and row["relative_path"] \
                    and row["mime_type"]:
                size = row.get("size_bytes")
                if size is None:
                    media = self.media_dir / Path(
                        row["relative_path"]).name
                    try:
                        size = media.stat().st_size
                    except OSError:
                        size = 0
                conn.execute(
                    "INSERT OR IGNORE INTO images"
                    " (sha256, relative_path, mime_type, size_bytes)"
                    " VALUES (?, ?, ?, ?)",
                    (row["image_sha256"], row["relative_path"],
                     row["mime_type"], int(size)))
            conn.execute(
                "INSERT INTO pending_post_images"
                " (post_id, fingerprint, ordinal, source_url,"
                " image_sha256, relative_path, mime_type, local_name,"
                " alt_text, status, error, attempts, kind,"
                " next_retry_at, consumers)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, row["fingerprint"], row["ordinal"],
                 row["source_url"], row["image_sha256"],
                 row["relative_path"], row["mime_type"],
                 row["local_name"], row["alt_text"], row["status"],
                 row["error"] or None, row["attempts"], row["kind"],
                 row["next_retry_at"], row["consumers"]))

    def upsert_pending_revision(self, post_id, html, fingerprint,
                                captured_at, comments_status=None,
                                images=None, resources=None,
                                styling_fingerprint=None,
                                styling_checked_at=None,
                                styling_error=None) -> bool:
        """Store a pending revision; True if a row matched.

        The posts row must already exist (callers upsert the main
        revision first when needed, following upsert_post patterns).
        ``comments_status`` is the pending capture's own status,
        carried in pending_comments_status until promotion.

        Image state (H5) is tri-state via pending_images_captured:
        ``images`` a list (incl. []) means captured (1): pending
        rows are replaced in the same transaction (zero rows =
        confirmed zero) and downloaded srcs are DOM-rewritten to
        content-addressed names. ``images=None`` means unknown (0):
        stale pending rows of the superseded revision are cleared
        (they must not pair with this html) but promotion will
        preserve the main post_images.

        Resource state (review12 #24 §7) is the same tri-state for
        the captured stylesheet/font rows, carried in
        pending_resources_captured: a list (incl. []) is captured
        (1), None is unknown (0) and promotion then preserves the
        main post_resources. Resources never touch the pending html.
        """
        if self._conn is None:
            return False
        captured = 1 if images is not None else 0
        rows = None
        if images is not None:
            rows = self._prepare_pending_image_rows(images, fingerprint)
            html = _rewrite_stored_image_srcs(html, rows)
        resources_captured = 1 if resources is not None else 0
        resource_rows = None
        if resources is not None:
            resource_rows = self._prepare_pending_resource_rows(resources)
        has_table = self._pending_images_table_exists()
        has_res_table = self._pending_resources_table_exists()
        try:
            cols = self._table_columns("posts")
        except sqlite3.Error:
            cols = set()
        sets = ["pending_html = ?", "pending_fingerprint = ?",
                "pending_captured_at = ?"]
        params = [html, fingerprint, captured_at]
        if "pending_comments_status" in cols:
            sets.append("pending_comments_status = ?")
            params.append(comments_status)
        if "pending_images_captured" in cols:
            sets.append("pending_images_captured = ?")
            params.append(captured)
        if "pending_resources_captured" in cols:
            sets.append("pending_resources_captured = ?")
            params.append(resources_captured)
        if "styling_fingerprint" in cols:
            sets.append("styling_fingerprint = COALESCE(?,"
                        " styling_fingerprint)")
            params.append(styling_fingerprint)
            sets.append("styling_checked_at = COALESCE(?,"
                        " styling_checked_at)")
            params.append(styling_checked_at)
            sets.append("styling_error = ?")
            params.append(styling_error)
        params.append(post_id)
        try:
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE posts SET {', '.join(sets)} WHERE id = ?",
                    params)
                if has_table and cur.rowcount > 0:
                    if rows is not None:
                        self._insert_pending_image_rows(
                            self._conn, post_id, rows)
                    else:
                        self._conn.execute(
                            "DELETE FROM pending_post_images"
                            " WHERE post_id = ?", (post_id,))
                if has_res_table and cur.rowcount > 0:
                    if resource_rows is not None:
                        self._insert_pending_resource_rows(
                            self._conn, post_id, resource_rows)
                    else:
                        # Stale pending rows of a superseded
                        # revision must not pair with this html.
                        self._conn.execute(
                            "DELETE FROM pending_post_resources"
                            " WHERE post_id = ?", (post_id,))
        except sqlite3.Error:
            return False
        return cur.rowcount > 0

    def get_pending_revision(self, post_id) -> dict | None:
        """{'html', 'fingerprint', 'captured_at', 'comments_status'}
        or None.

        None when there is no row, the pending fingerprint is falsy,
        or the DB predates the pending columns (read-only opens).
        A DB predating pending_comments_status yields
        comments_status=None."""
        if self._conn is None:
            return None
        try:
            cols = self._table_columns("posts")
        except sqlite3.Error:
            cols = set()
        select_cols = ["pending_html", "pending_fingerprint",
                       "pending_captured_at"]
        if "pending_comments_status" in cols:
            select_cols.append("pending_comments_status")
        if "pending_images_captured" in cols:
            select_cols.append("pending_images_captured")
        try:
            row = self._conn.execute(
                f"SELECT {', '.join(select_cols)} FROM posts"
                " WHERE id = ?", (post_id,)).fetchone()
        except sqlite3.Error:
            return None
        if row is None or not row[1]:
            return None
        values = dict(row) if isinstance(row, sqlite3.Row) else {}
        # Dict shape is a pinned contract (no images_captured key);
        # promote reads that column directly before clearing it.
        return {"html": row[0], "fingerprint": row[1],
                "captured_at": row[2],
                "comments_status": values.get("pending_comments_status")}

    def _swap_pending_images(self, conn, post_id,
                             captured=_UNSET_SENTINEL) -> None:
        """Swap post_images to the pending capture's own rows, in the
        caller's transaction (H5 tri-state).

        pending_images_captured truthy (list incl. [] was stored):
        DELETE main rows and INSERT from pending rows — zero
        pending rows therefore CLEARS main images. Falsy/NULL
        (unknown, legacy, or a DB predating the column): preserve
        main rows untouched. Either way pending rows are consumed.
        """
        if not self._pending_images_table_exists():
            return
        if captured is _UNSET_SENTINEL:
            try:
                captured_row = conn.execute(
                    "SELECT pending_images_captured FROM posts"
                    " WHERE id = ?", (post_id,)).fetchone()
                captured = captured_row[0] if captured_row else None
            except sqlite3.Error:
                captured = None
        if not captured:
            conn.execute(
                "DELETE FROM pending_post_images WHERE post_id = ?",
                (post_id,))
            return
        rows = conn.execute(
            "SELECT image_sha256, relative_path, mime_type"
            " FROM pending_post_images WHERE post_id = ?"
            " AND image_sha256 IS NOT NULL", (post_id,)).fetchall()
        for sha, rel, mime in rows:
            if rel and mime:
                media = self.media_dir / Path(rel).name
                try:
                    size = media.stat().st_size
                except OSError:
                    size = 0
                conn.execute(
                    "INSERT OR IGNORE INTO images"
                    " (sha256, relative_path, mime_type, size_bytes)"
                    " VALUES (?, ?, ?, ?)", (sha, rel, mime, size))
        conn.execute(
            "DELETE FROM post_images WHERE post_id = ?", (post_id,))
        # pending error/attempts map to post_images last_error /
        # attempt_count; relative_path/mime_type/local_name live in
        # the images join / are pending-only bookkeeping.
        conn.execute(
            "INSERT INTO post_images"
            " (post_id, ordinal, source_url, image_sha256, status,"
            " attempt_count, last_error, alt_text, consumers,"
            " next_retry_at, kind)"
            " SELECT post_id, ordinal, source_url, image_sha256,"
            " status, COALESCE(attempts, 0), error, alt_text,"
            " COALESCE(consumers, 'epub,md'), next_retry_at, kind"
            " FROM pending_post_images WHERE post_id = ?",
            (post_id,))
        conn.execute(
            "DELETE FROM pending_post_images WHERE post_id = ?",
            (post_id,))

    def _swap_pending_resources(self, conn, post_id,
                                 captured=_UNSET_SENTINEL) -> None:
        """Swap post_resources to the pending capture's own rows, in
        the caller's transaction (review12 #24 §7, H5 tri-state).

        pending_resources_captured truthy (a list, incl. [], was
        stored): DELETE the main rows and INSERT from the pending
        rows — zero pending rows therefore CLEARS main resources, so
        promoted html is never published against the superseded
        revision's stylesheets. Falsy/NULL (unknown, legacy, or a DB
        predating the column): preserve the main rows untouched.
        Either way the pending rows are consumed.
        """
        if not self._pending_resources_table_exists():
            return
        if captured is _UNSET_SENTINEL:
            try:
                captured_row = conn.execute(
                    "SELECT pending_resources_captured FROM posts"
                    " WHERE id = ?", (post_id,)).fetchone()
                captured = captured_row[0] if captured_row else None
            except sqlite3.Error:
                captured = None
        if not captured:
            conn.execute(
                "DELETE FROM pending_post_resources WHERE post_id = ?",
                (post_id,))
            return
        rows = conn.execute(
            "SELECT resource_sha256, role, mime_type, size_bytes"
            " FROM pending_post_resources WHERE post_id = ?"
            " AND resource_sha256 IS NOT NULL", (post_id,)).fetchall()
        for sha, role, mime, size in rows:
            role = _normalize_resource_role(role)
            if role == _RESOURCE_ROLE_STYLESHEET:
                relative_path = f"styles/{sha}.css"
            elif role == _RESOURCE_ROLE_IMAGE:
                relative_path = (
                    f"images/{sha}{_image_ext_for_mime(mime)}")
            else:
                relative_path = (
                    f"fonts/{sha}{_font_ext_for_mime(mime)}")
            conn.execute(
                "INSERT OR IGNORE INTO resources"
                " (sha256, relative_path, mime_type, role, size_bytes)"
                " VALUES (?, ?, ?, ?, ?)",
                (sha, relative_path,
                 mime or "application/octet-stream", role,
                 int(size or 0)))
        conn.execute(
            "DELETE FROM post_resources WHERE post_id = ?", (post_id,))
        conn.execute(
            "INSERT INTO post_resources"
            " (post_id, ordinal, role, source_url, final_url,"
            " resource_sha256, status, attempt_count, last_error,"
            " mime_type, size_bytes, next_retry_at, kind, consumers,"
            " position, media, disabled, rel, alternate, base_url,"
            " source_stylesheet, import_position, source_type,"
            " captured_at, charset)"
            " SELECT post_id, ordinal, role, source_url, final_url,"
            " resource_sha256, status, COALESCE(attempt_count, 0),"
            " last_error, mime_type, size_bytes, next_retry_at, kind,"
            " COALESCE(consumers, 'epub'),"
            " COALESCE(position, ordinal), media,"
            " COALESCE(disabled, 0), rel, COALESCE(alternate, 0),"
            " base_url, source_stylesheet, import_position,"
            " source_type, captured_at, charset"
            " FROM pending_post_resources WHERE post_id = ?",
            (post_id,))
        conn.execute(
            "DELETE FROM pending_post_resources WHERE post_id = ?",
            (post_id,))

    def promote_pending_revision(self, post_id, checked_at=None) -> bool:
        """Promote the pending revision to the main columns.

        Main html/fingerprint/captured_at become the pending values
        (content_sha256 recomputed from the pending html), the
        pending columns are cleared, and — when the pending capture
        carried its own image rows (H1) — post_images is swapped to
        them in the same transaction, so new html never pairs with
        the old revision's images. Legacy pending revisions without
        image rows keep the existing post_images. ``checked_at``,
        when given, also sets last_checked_at. True if a pending
        row matched.

        review12 §4 / #25: the promotion runs in one ``BEGIN
        IMMEDIATE`` transaction and bumps ``source_generation`` only
        when the promoted book-visible state (html, swapped image
        rows, swapped resource rows) differs from the main one, so
        promoting an identical revision is a bookkeeping no-op. An
        exception (the fail-closed bump on corrupt metadata included)
        rolls the promotion back."""
        if self._conn is None:
            return False
        try:
            with self.publish_transaction() as conn:
                # Every pending read (html/fingerprint/captured_at,
                # captured flags and posts columns) happens AFTER
                # BEGIN IMMEDIATE on this connection, so a peer cannot
                # replace the pending revision between these reads and
                # the swap below.
                pending = self.get_pending_revision(post_id)
                if pending is None:
                    return False
                sha = hashlib.sha256(
                    (pending["html"] or "").encode("utf-8")).hexdigest()
                has_table = self._pending_images_table_exists()
                has_res_table = self._pending_resources_table_exists()
                # Read the captured flags BEFORE clearing them below:
                # the swap decisions use this pending capture's state.
                try:
                    _cap_row = conn.execute(
                        "SELECT pending_images_captured FROM posts"
                        " WHERE id = ?", (post_id,)).fetchone()
                    captured_flag = _cap_row[0] if _cap_row else None
                except sqlite3.Error:
                    captured_flag = None
                try:
                    _res_cap_row = conn.execute(
                        "SELECT pending_resources_captured FROM posts"
                        " WHERE id = ?", (post_id,)).fetchone()
                    resources_captured_flag = (
                        _res_cap_row[0] if _res_cap_row else None)
                except sqlite3.Error:
                    resources_captured_flag = None
                try:
                    cols = self._table_columns("posts")
                except sqlite3.Error:
                    cols = set()
                sets = ["html = ?", "fingerprint = ?",
                        "content_sha256 = ?", "captured_at = ?",
                        "pending_html = NULL",
                        "pending_fingerprint = NULL",
                        "pending_captured_at = NULL"]
                params = [pending["html"], pending["fingerprint"], sha,
                          pending["captured_at"] or _utc_now_iso()]
                if "comments_status" in cols:
                    sets.append(
                        "comments_status ="
                        " COALESCE(?, comments_status)")
                    params.append(pending.get("comments_status"))
                if "pending_comments_status" in cols:
                    sets.append("pending_comments_status = NULL")
                if "pending_images_captured" in cols:
                    sets.append("pending_images_captured = NULL")
                if "pending_resources_captured" in cols:
                    sets.append("pending_resources_captured = NULL")
                sets.append(
                    "last_checked_at = COALESCE(?, last_checked_at)")
                params.append(checked_at)
                params.append(post_id)
                # The before-signature is read inside this same write
                # transaction, so a peer's committed change cannot
                # slip between the check and the mutation below.
                before = self._visible_signature(conn, post_id)
                cur = conn.execute(
                    f"UPDATE posts SET {', '.join(sets)} WHERE id = ?",
                    params)
                if has_table and cur.rowcount > 0:
                    self._swap_pending_images(
                        conn, post_id, captured=captured_flag)
                if has_res_table and cur.rowcount > 0:
                    self._swap_pending_resources(
                        conn, post_id,
                        captured=resources_captured_flag)
                if cur.rowcount > 0:
                    # review12 §4: only a promoted visible change
                    # advances the generation.
                    self._bump_if_visible_changed(
                        conn, post_id, before)
                promoted = cur.rowcount > 0
        except sqlite3.Error:
            return False
        return promoted

    def clear_pending_revision(self, post_id) -> bool:
        """Drop the pending revision without touching the main one."""
        if self._conn is None:
            return False
        has_table = self._pending_images_table_exists()
        try:
            cols = self._table_columns("posts")
        except sqlite3.Error:
            cols = set()
        sets = ["pending_html = NULL", "pending_fingerprint = NULL",
                "pending_captured_at = NULL"]
        if "pending_comments_status" in cols:
            sets.append("pending_comments_status = NULL")
        if "pending_images_captured" in cols:
            sets.append("pending_images_captured = NULL")
        if "pending_resources_captured" in cols:
            sets.append("pending_resources_captured = NULL")
        has_res_table = self._pending_resources_table_exists()
        try:
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE posts SET {', '.join(sets)} WHERE id = ?",
                    (post_id,))
                if has_table:
                    self._conn.execute(
                        "DELETE FROM pending_post_images"
                        " WHERE post_id = ?", (post_id,))
                if has_res_table:
                    self._conn.execute(
                        "DELETE FROM pending_post_resources"
                        " WHERE post_id = ?", (post_id,))
        except sqlite3.Error:
            return False
        return cur.rowcount > 0

    def pending_revision_posts(self) -> list[dict]:
        """Posts holding a pending revision: {id,url,year,title,date}."""
        if self._conn is None:
            return []
        try:
            rows = self._conn.execute(
                "SELECT id, url, year, title, date FROM posts"
                " WHERE pending_fingerprint IS NOT NULL"
                " AND pending_fingerprint != ''"
                " ORDER BY date, title").fetchall()
        except sqlite3.Error:
            return []
        return [dict(r) for r in rows]

    def _cleanup_readonly_wal_sidecars(self):
        """Remove -wal/-shm recreated by a read-only open, if safe.

        SQLite deletes the WAL sidecars only when the last open
        connection closes, and a mode=ro connection does not do
        that cleanup: it leaves a 0-byte -wal and a -shm behind.
        That would break the read-only zero-modification guarantee
        (whole-tree snapshots) for WAL databases. A brief rw probe
        connection restores it safely: SQLite removes the sidecars
        only when the probe is the last remaining connection, so
        a concurrently running writer process is never disturbed.
        Best-effort: on truly read-only media the probe fails and
        the sidecars simply remain, as after a crashed writer.
        """
        db = str(self.db_path)
        if not self.db_path.exists():
            return
        if not (Path(db + "-wal").exists()
                or Path(db + "-shm").exists()):
            return
        try:
            probe = sqlite3.connect(db, timeout=5)
            try:
                # Touching the DB in WAL mode (not SELECT 1) joins
                # the wal-index; closing as last connection then
                # checkpoints and unlinks the sidecars.
                probe.execute("PRAGMA journal_mode").fetchone()
            finally:
                probe.close()
        except sqlite3.Error as e:
            logger.debug(
                f"EPUB database {self.db_path}: read-only WAL "
                f"sidecar cleanup skipped ({e})")

    def close(self):
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            conn.close()
            if getattr(self, "_read_only_validated", False):
                self._read_only_validated = False
                self._cleanup_readonly_wal_sidecars()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # -- media ------------------------------------------------------
    def _resource_dir(self, role):
        """Directory holding one resource role's content-addressed
        media (a read-only store may still answer the question)."""
        if role == _RESOURCE_ROLE_FONT:
            return self.fonts_dir
        if role == _RESOURCE_ROLE_IMAGE:
            return self.media_dir
        return self.styles_dir

    def _resources_table_exists(self) -> bool:
        return self._table_exists("resources")

    def _post_resources_table_exists(self) -> bool:
        return self._table_exists("post_resources")

    def _pending_resources_table_exists(self) -> bool:
        return self._table_exists("pending_post_resources")

    def _table_exists(self, table) -> bool:
        """True when ``table`` exists (a v1 read-only DB answers no).

        Never raises: a store without the review12 resource tables
        must read (and preflight) as "no resources", not crash.
        """
        if self._conn is None:
            return False
        try:
            row = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = ?", (table,)).fetchone()
        except sqlite3.Error:
            return False
        return row is not None

    def store_resource_bytes(self, data: bytes, role,
                             local_name: str = "",
                             source_url: str = "") -> dict:
        """Store captured resource bytes, deduplicated by SHA-256.

        Returns {"sha256", "relative_path", "mime_type", "size_bytes"}
        with relative_path 'styles/<sha>.css', 'fonts/<sha>.<ext>' or
        (for the CSS-only image role) 'images/<sha>.<ext>'. Mirrors
        store_image_bytes: an existing resources row's relative_path
        wins; an image whose SHA-256 is already in the legacy images
        pool reuses that row's file and media type; otherwise the
        extension comes from the magic bytes (then the URL's
        whitelisted extension), and a file whose bytes do not match its
        hash is atomically rewritten (same-size corruption must stay
        recoverable).
        """
        role = _normalize_resource_role(role)
        sha = hashlib.sha256(data).hexdigest()
        basis = local_name or source_url
        mime = (_resource_mime_for_role(role, data)
                or mimetypes.guess_type(basis)[0]
                or "application/octet-stream")
        existing = None
        if self._conn is not None and self._resources_table_exists():
            try:
                existing = self._conn.execute(
                    "SELECT relative_path, mime_type FROM resources"
                    " WHERE sha256 = ?", (sha,),
                ).fetchone()
            except sqlite3.Error:
                existing = None
        if existing is not None and existing["relative_path"]:
            relative_path = existing["relative_path"]
            mime = existing["mime_type"] or mime
        elif role == _RESOURCE_ROLE_IMAGE:
            pool_row = None
            if self._conn is not None:
                try:
                    pool_row = self._conn.execute(
                        "SELECT relative_path, mime_type FROM images"
                        " WHERE sha256 = ?", (sha,),
                    ).fetchone()
                except sqlite3.Error:
                    pool_row = None
            pool_path = (pool_row["relative_path"]
                         if pool_row is not None else "")
            if pool_row is not None and str(pool_path).startswith(
                    "images/"):
                relative_path = pool_path
                mime = pool_row["mime_type"] or mime
            else:
                ext = _sniff_image_ext(data) or _image_ext(basis, mime)
                relative_path = f"images/{sha}{ext}"
        else:
            if role == _RESOURCE_ROLE_STYLESHEET:
                relative_path = f"styles/{sha}.css"
            else:
                ext = (_sniff_font_ext(data)
                       or _font_ext_for_name(basis)
                       or ".bin")
                relative_path = f"fonts/{sha}{ext}"
        target = self._resource_dir(role) / Path(relative_path).name
        intact = False
        try:
            intact = (target.is_file()
                      and hashlib.sha256(target.read_bytes()).hexdigest()
                      == sha)
        except OSError:
            intact = False
        if not intact:
            _atomic_write_bytes(target, data)
        return {"sha256": sha, "relative_path": relative_path,
                "mime_type": mime, "size_bytes": len(data)}

    def _resource_media_path(self, role, relative_path):
        """Absolute path of one stored resource's bytes."""
        return self._resource_dir(role) / Path(str(relative_path)).name

    def store_image_bytes(self, data: bytes, local_name: str = "",
                          source_url: str = "") -> dict:
        """Store binary image bytes deduplicated by SHA-256.

        Returns {"sha256", "relative_path", "mime_type", "size_bytes"}.
        One SHA-256 has exactly one stored filename: an existing
        images row's relative_path wins; otherwise the extension is
        canonicalized from the bytes' magic numbers. An existing
        file is re-hashed and atomically rewritten when its content
        does not match (same-size corruption must be recoverable).
        """
        sha = hashlib.sha256(data).hexdigest()
        basis = local_name or source_url
        mime = mimetypes.guess_type(basis)[0] or "application/octet-stream"
        existing = None
        if self._conn is not None:
            try:
                existing = self._conn.execute(
                    "SELECT relative_path, mime_type FROM images"
                    " WHERE sha256 = ?", (sha,),
                ).fetchone()
            except sqlite3.Error:
                existing = None
        if existing is not None and existing["relative_path"]:
            relative_path = existing["relative_path"]
            mime = existing["mime_type"] or mime
        else:
            sniffed = _sniff_image_ext(data)
            if sniffed:
                ext = sniffed
                mime = (mimetypes.guess_type("x" + ext)[0]
                        or mime)
            else:
                ext = _image_ext(basis, mime)
            relative_path = f"images/{sha}{ext}"
        target = self.media_dir / Path(relative_path).name
        intact = False
        try:
            intact = (target.is_file()
                      and hashlib.sha256(target.read_bytes()).hexdigest()
                      == sha)
        except OSError:
            intact = False
        if not intact:
            _atomic_write_bytes(target, data)
        return {"sha256": sha, "relative_path": relative_path,
                "mime_type": mime, "size_bytes": len(data)}

    # -- posts ------------------------------------------------------
    def upsert_post(self, entry: dict, image_records,
                    resource_records=None,
                    comment_count=None, comments_status=None) -> str:
        """Insert/replace one post and its image rows; return post id.

        entry: {"url", "title", "date" (YYYY-MM-DD HH:MM), "html"}
        plus optional "id". image_records follow Task 5's shape
        ({"ordinal", "source_url", "local_name", "status", "data",
        "error", "attempts"}); downloaded records have their media
        stored (atomically, before the DB transaction) and their
        html src DOM-rewritten to ./images/<sha><ext>.

        H5 tri-state: ``image_records=None`` preserves existing
        post_images rows untouched (metadata-only re-upsert);
        ``[]`` confirms zero images and clears them; a list
        replaces them (capture upserts pass explicit lists).

        review12 #24 §7: ``resource_records`` carries the same
        tri-state for the captured stylesheet/font/CSS-image rows and
        never touches the html (a stylesheet is a structural
        association, not markup): None preserves post_resources, []
        clears them, a list replaces them. Records are shaped like
        image records
        ({"ordinal","source_url","final_url","role","status","data",
        ...}) so their bytes are stored through the same
        media-before-transaction rule. A missing post_resources
        table (legacy/read-only store) is a no-op, never an error.

        review12 §4 / #25: ``source_generation`` advances only when
        the BOOK-visible state moves. The whole write runs in one
        ``BEGIN IMMEDIATE`` transaction: the before/after signature
        pair (``_visible_signature``) and the conditional bump all
        happen on that connection inside it, so an identical or
        metadata-only re-upsert (same html, same image rows, same
        packaged resources; only captured_at / fingerprint /
        last_checked_at / source_status / comment bookkeeping
        differing) leaves the counter — and the rebuild decision
        derived from it — untouched, and any exception (including the
        fail-closed bump on corrupt metadata) rolls the write back.
        """
        url = entry.get("url") or ""
        title = entry.get("title") or ""
        date = entry.get("date") or ""
        html_text = entry.get("html") or ""
        post_id = entry.get("id") or epub_entry_id(url, title, date)
        try:
            year = int(str(date)[:4])
        except (TypeError, ValueError):
            year = self.year

        # Media first: binary files are durable before any DB row
        # references them; one shared implementation for dedup.
        preserve_images = image_records is None
        per_record = []
        for rec in (image_records or []):
            _status, _error = _consumer_status_and_error(rec)
            row = {
                "ordinal": int(rec.get("ordinal") or 0),
                "source_url": rec.get("source_url") or "",
                "status": _status,
                "error": _error,
                "attempts": int(rec.get("attempts") or 0),
                "sha256": None, "relative_path": None,
                "mime_type": None, "size_bytes": None,
                "local_name": rec.get("local_name") or "",
                "alt_text": rec.get("alt_text") or "",
                "kind": rec.get("kind"),
                "next_retry_at": rec.get("next_retry_at"),
                "consumers": rec.get("consumers") or "epub,md",
            }
            if row["status"] == "downloaded" \
                    and rec.get("data") is not None:
                info = self.store_image_bytes(
                    rec["data"], row["local_name"], row["source_url"])
                row.update(info)
                row["sha256"] = info["sha256"]
            elif row["status"] == "downloaded" and (
                    rec.get("sha256") or rec.get("image_sha256")):
                row["sha256"] = rec.get("sha256") \
                    or rec.get("image_sha256")
                row["relative_path"] = rec.get("relative_path")
                row["mime_type"] = rec.get("mime_type")
                row["size_bytes"] = rec.get("size_bytes")
            per_record.append(row)

        # Captured EPUB resources (stylesheets/fonts): same
        # media-first rule, but no DOM rewrite — nothing in the
        # stored html names a stylesheet.
        preserve_resources = resource_records is None
        resource_rows = []
        for rec in (resource_records or []):
            role = _normalize_resource_role(rec.get("role"))
            row = {
                "ordinal": int(rec.get("ordinal") or 0),
                "role": role,
                "source_url": rec.get("source_url") or "",
                "final_url": rec.get("final_url") or "",
                "status": rec.get("status") or "skipped",
                "error": rec.get("error") or rec.get("last_error") or "",
                "attempts": int(rec.get("attempts")
                                or rec.get("attempt_count") or 0),
                "sha256": None, "relative_path": None,
                "mime_type": None, "size_bytes": None,
                "kind": rec.get("kind"),
                "next_retry_at": rec.get("next_retry_at"),
                "consumers": rec.get("consumers") or "epub",
            }
            row.update(_resource_association_fields(rec))
            if row["status"] == "downloaded" \
                    and rec.get("data") is not None:
                info = self.store_resource_bytes(
                    rec["data"], role,
                    rec.get("local_name") or "", row["source_url"])
                row["sha256"] = info["sha256"]
                row["relative_path"] = info["relative_path"]
                row["mime_type"] = info["mime_type"]
                row["size_bytes"] = info["size_bytes"]
            elif row["status"] == "downloaded" and (
                    rec.get("sha256") or rec.get("resource_sha256")):
                row["sha256"] = rec.get("sha256") \
                    or rec.get("resource_sha256")
                row["relative_path"] = rec.get("relative_path")
                row["mime_type"] = rec.get("mime_type")
                row["size_bytes"] = rec.get("size_bytes")
            resource_rows.append(row)

        # DOM-rewrite downloaded srcs to content-addressed names
        # (also strips srcset; failed rows keep placeholder logic).
        html_text = _rewrite_stored_image_srcs(html_text, per_record)

        content_sha = hashlib.sha256(html_text.encode("utf-8")).hexdigest()
        # One write transaction for the whole mutation: the visible
        # signature is read inside it (BEGIN IMMEDIATE already holds
        # the write lock, so no peer can commit between the read and
        # the write), the rows are replaced, and the bump happens only
        # if the signature moved. Any exception rolls everything back.
        with self.publish_transaction() as conn:
            before = self._visible_signature(conn, post_id)
            conn.execute(
                """
                INSERT INTO posts(id, url, year, title, date, html,
                                  content_sha256, captured_at,
                                  fingerprint, last_checked_at,
                                  source_status, comment_count,
                                  comments_status, styling_fingerprint,
                                  styling_checked_at, styling_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    url=excluded.url, year=excluded.year,
                    title=excluded.title, date=excluded.date,
                    html=excluded.html,
                    content_sha256=excluded.content_sha256,
                    captured_at=excluded.captured_at,
                    fingerprint=COALESCE(excluded.fingerprint,
                                         posts.fingerprint),
                    last_checked_at=COALESCE(excluded.last_checked_at,
                                             posts.last_checked_at),
                    source_status=excluded.source_status,
                    comment_count=COALESCE(excluded.comment_count,
                                           posts.comment_count),
                    comments_status=COALESCE(excluded.comments_status,
                                             posts.comments_status),
                    styling_fingerprint=COALESCE(
                        excluded.styling_fingerprint,
                        posts.styling_fingerprint),
                    styling_checked_at=COALESCE(
                        excluded.styling_checked_at,
                        posts.styling_checked_at),
                    styling_error=excluded.styling_error
                """,
                (post_id, url or None, year, title, date, html_text,
                 content_sha, _utc_now_iso(),
                 entry.get("fingerprint"), entry.get("last_checked_at"),
                 entry.get("source_status"),
                 (comment_count if comment_count is not None
                  else entry.get("comment_count")),
                 (comments_status if comments_status is not None
                  else entry.get("comments_status")),
                 entry.get("styling_fingerprint"),
                 entry.get("styling_checked_at"),
                 entry.get("styling_error")),
            )
            if preserve_images:
                # Metadata-only re-upsert: existing rows untouched.
                per_record = []
            else:
                conn.execute(
                    "DELETE FROM post_images WHERE post_id = ?",
                    (post_id,))
            if preserve_resources:
                resource_rows = []
            elif self._post_resources_table_exists():
                conn.execute(
                    "DELETE FROM post_resources WHERE post_id = ?",
                    (post_id,))
            for row in per_record:
                if row["sha256"]:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO images
                            (sha256, relative_path, mime_type, size_bytes)
                        VALUES (?, ?, ?, ?)
                        """,
                        (row["sha256"], row["relative_path"],
                         row["mime_type"], row["size_bytes"]),
                    )
                conn.execute(
                    """
                    INSERT INTO post_images
                        (post_id, ordinal, source_url, image_sha256,
                         status, attempt_count, last_error, alt_text,
                         consumers, next_retry_at, kind)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (post_id, row["ordinal"], row["source_url"],
                     row["sha256"], row["status"], row["attempts"],
                     row["error"] or None, row["alt_text"],
                     row["consumers"], row["next_retry_at"], row["kind"]),
                )
            for row in resource_rows:
                if row["sha256"] and self._resources_table_exists():
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO resources
                            (sha256, relative_path, mime_type, role,
                             size_bytes)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (row["sha256"], row["relative_path"],
                         row["mime_type"], row["role"],
                         row["size_bytes"]),
                    )
                if self._post_resources_table_exists():
                    conn.execute(
                        """
                        INSERT INTO post_resources
                            (post_id, ordinal, role, source_url,
                             final_url, resource_sha256, status,
                             attempt_count, last_error, mime_type,
                             size_bytes, next_retry_at, kind, consumers,
                             position, media, disabled, rel, alternate,
                             base_url, source_stylesheet,
                             import_position, source_type, captured_at,
                             charset)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (post_id, row["ordinal"], row["role"],
                         row["source_url"], row["final_url"],
                         row["sha256"], row["status"], row["attempts"],
                         row["error"] or None, row["mime_type"],
                         row["size_bytes"], row["next_retry_at"],
                         row["kind"], row["consumers"],
                         row["position"], row["media"],
                         row["disabled"], row["rel"], row["alternate"],
                         row["base_url"], row["source_stylesheet"],
                         row["import_position"], row["source_type"],
                         row["captured_at"], row["charset"]),
                    )
            # review12 §4: bump only when the book-visible signature
            # actually moved inside this transaction.
            self._bump_if_visible_changed(conn, post_id, before)
        return post_id

    def get_post(self, post_id_or_url) -> dict | None:
        if self._conn is None:
            return None
        row = self._conn.execute(
            "SELECT * FROM posts WHERE id = ?", (post_id_or_url,)
        ).fetchone()
        if row is None and post_id_or_url:
            row = self._conn.execute(
                "SELECT * FROM posts WHERE url = ?", (post_id_or_url,)
            ).fetchone()
        if row is None:
            return None
        post = dict(row)
        # pi.* adapts to both schema v1 (legacy columns only) and v2.
        images = self._conn.execute(
            """
            SELECT pi.*, im.relative_path, im.mime_type
            FROM post_images pi
            LEFT JOIN images im ON im.sha256 = pi.image_sha256
            WHERE pi.post_id = ?
            ORDER BY pi.ordinal
            """,
            (post["id"],),
        ).fetchall()
        post["images"] = [dict(r) for r in images]
        # review12 #24 §7: captured stylesheet/font rows, same join
        # idiom. Absent on a legacy/read-only DB (empty list, never
        # an error) so a v1 store keeps building exactly as before.
        resources = []
        if self._post_resources_table_exists():
            resources = self._conn.execute(
                """
                SELECT pr.*, rs.relative_path, rs.mime_type AS pool_mime
                FROM post_resources pr
                LEFT JOIN resources rs
                    ON rs.sha256 = pr.resource_sha256
                WHERE pr.post_id = ?
                ORDER BY pr.ordinal
                """,
                (post["id"],),
            ).fetchall()
        post["resources"] = [dict(r) for r in resources]
        return post

    def verify_post(self, post_id) -> tuple[bool, str]:
        """(ok, reason): row valid, html hash matches, downloaded
        media present with matching SHA-256. Failed image rows do
        not invalidate the entry (reported via counters)."""
        if self._conn is None:
            return False, "database missing"
        try:
            post = self.get_post(post_id)
        except sqlite3.Error as e:
            return False, f"database error: {e}"
        return self._verify_post_dict(post)

    def _verify_post_dict(self, post) -> tuple[bool, str]:
        """verify_post checks against an already-fetched post dict
        (e.g. one entry of a snapshot_posts() read)."""
        if post is None:
            return False, "post missing"
        if not (post.get("title") or "").strip():
            return False, "empty title"
        if len(str(post.get("date") or "")) < 4:
            return False, "invalid date"
        digest = hashlib.sha256(
            (post.get("html") or "").encode("utf-8")).hexdigest()
        if digest != post.get("content_sha256"):
            return False, "content hash mismatch"
        for img in post["images"]:
            if img["status"] != "downloaded":
                continue
            sha = img.get("image_sha256")
            rel = img.get("relative_path")
            if not sha or not rel:
                return False, f"image ordinal {img['ordinal']} has no media"
            media_path = self.media_dir / Path(rel).name
            try:
                data = media_path.read_bytes()
            except OSError:
                return False, f"image file missing: {rel}"
            if hashlib.sha256(data).hexdigest() != sha:
                return False, f"image hash mismatch: {rel}"
        # review12 #24 §7: downloaded resource rows are verified the
        # same way (their bytes live under styles/ or fonts/); a
        # failed row never invalidates the post, exactly like images.
        for res in post.get("resources") or []:
            if res.get("status") != "downloaded":
                continue
            sha = res.get("resource_sha256")
            rel = res.get("relative_path")
            if not sha or not rel:
                return False, (
                    f"resource ordinal {res['ordinal']} has no media")
            media_path = self._resource_media_path(
                res.get("role"), rel)
            try:
                data = media_path.read_bytes()
            except OSError:
                return False, f"resource file missing: {rel}"
            if hashlib.sha256(data).hexdigest() != sha:
                return False, f"resource hash mismatch: {rel}"
        return True, "ok"

    def list_posts(self) -> list[dict]:
        if self._conn is None:
            return []
        rows = self._conn.execute(
            "SELECT id, url, year, title, date FROM posts"
            " ORDER BY date, title"
        ).fetchall()
        return [dict(r) for r in rows]

    def snapshot_posts(self) -> tuple[int, list[dict]]:
        """Consistent snapshot: (source_generation, [full posts]).

        All reads (generation + every post with its image rows and
        its captured stylesheet/font rows, review12 #24 §7) run
        inside ONE read transaction (explicit BEGIN … COMMIT),
        so a concurrent writer cannot tear the snapshot. Entries
        have the get_post() shape, ordered by (date, title). A
        missing store yields (0, [])."""
        if self._conn is None:
            return 0, []
        conn = self._conn
        conn.execute("BEGIN")
        try:
            gen = self._read_generation(conn, "source_generation")
            rows = conn.execute(
                "SELECT id FROM posts ORDER BY date, title"
            ).fetchall()
            posts = [self.get_post(r[0]) for r in rows]
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return gen, [p for p in posts if p is not None]

    def pending_image_retries(self, post_id=None, *,
                              include_permanent=False, now=None):
        """Failed image rows due for retry (optionally for one post).

        Due = status is not 'downloaded', kind is transient/suspect
        (legacy rows with kind NULL and status 'retryable_failed'
        count as transient), and next_retry_at is reached or None.
        Permanent rows (kind 'permanent', or legacy 'unavailable'
        rows) and blocked rows are included only with
        include_permanent=True.
        """
        if self._conn is None:
            return []
        sql = ("SELECT * FROM post_images"
               " WHERE status != 'downloaded'")
        params = ()
        if post_id is not None:
            sql += " AND post_id = ?"
            params = (post_id,)
        sql += " ORDER BY post_id, ordinal"
        rows = self._conn.execute(sql, params).fetchall()
        now_dt = _parse_iso_datetime(now) if now is not None else None
        due = []
        for r in rows:
            row = dict(r)
            if _image_row_due(row, include_permanent, now_dt):
                due.append(row)
        return due

    def pending_resource_retries(self, post_id=None, *,
                                 include_permanent=False, now=None):
        """Failed resource rows due for retry (optionally for one post).

        Covers every role in ``post_resources`` with the
        ``get_post()['resources']`` row shape (the pool join included).
        ``skipped`` rows are never selected; permanent/blocked rows
        (and legacy ``unavailable`` rows with kind NULL) only with
        ``include_permanent=True``; the rest use the image due-time
        rule. A missing table/connection yields ``[]``.
        """
        if self._conn is None \
                or not self._post_resources_table_exists():
            return []
        sql = ("SELECT pr.*, rs.relative_path,"
               " rs.mime_type AS pool_mime"
               " FROM post_resources pr"
               " LEFT JOIN resources rs"
               " ON rs.sha256 = pr.resource_sha256"
               " WHERE pr.status != 'downloaded'")
        params = ()
        if post_id is not None:
            sql += " AND pr.post_id = ?"
            params = (post_id,)
        sql += " ORDER BY pr.post_id, pr.ordinal"
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []
        now_dt = _parse_iso_datetime(now) if now is not None else None
        due = []
        for r in rows:
            row = dict(r)
            if _resource_row_due(row, include_permanent, now_dt):
                due.append(row)
        return due

    def downloaded_md_failed_rows(self, post_id=None) -> list:
        """Downloaded rows whose MD copy failed (H5 marker).

        These are NOT pending_image_retries (bytes are canonical);
        recovery recreates their MD copies from the store with no
        refetch. Rows carry the images-join relative_path/mime.
        """
        if self._conn is None:
            return []
        sql = (
            "SELECT pi.*, im.relative_path, im.mime_type"
            " FROM post_images pi"
            " LEFT JOIN images im ON im.sha256 = pi.image_sha256"
            " WHERE pi.status = 'downloaded'"
            " AND pi.image_sha256 IS NOT NULL"
            " AND pi.last_error LIKE ?")
        params = [f"{_MD_WRITE_FAILED_PREFIX}%"]
        if post_id is not None:
            sql += " AND pi.post_id = ?"
            params.append(post_id)
        sql += " ORDER BY pi.post_id, pi.ordinal"
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []
        return [dict(r) for r in rows
                if _is_md_write_failed_row(dict(r))
                and "md" in _consumers_list(dict(r))]

    def record_image_result(self, post_id, ordinal, sha256_or_None=None,
                            status=None, error=None, attempts=None,
                            mime_type=None, size_bytes=None,
                            relative_path=None, *, kind=_UNSET_SENTINEL,
                            next_retry_at=_UNSET_SENTINEL,
                            alt_text=None, consumers=None):
        """Update one post_images row after a (re)download attempt.

        ``attempts`` is the new attempt_count total; pass None to
        increment the stored count by 1. ``kind``/``next_retry_at``
        use a sentinel default: omitted leaves the column unchanged,
        an explicit None clears it.
        """
        if self._conn is None:
            return
        with self._conn:
            # M2: bump source_generation only when book-visible
            # state changes (status or media sha). A still-failed
            # retry (attempts/error/kind only) leaves the book
            # byte-identical and must not force a rebuild.
            old_row = self._conn.execute(
                "SELECT status, image_sha256 FROM post_images"
                " WHERE post_id = ? AND ordinal = ?",
                (post_id, ordinal)).fetchone()
            if sha256_or_None and relative_path:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO images
                        (sha256, relative_path, mime_type, size_bytes)
                    VALUES (?, ?, ?, ?)
                    """,
                    (sha256_or_None, relative_path,
                     mime_type or "application/octet-stream",
                     size_bytes or 0),
                )
            sets = ["image_sha256 = ?"]
            params = [sha256_or_None]
            if status is not None:
                sets.append("status = ?")
                params.append(status)
            if attempts is not None:
                sets.append("attempt_count = ?")
                params.append(attempts)
            else:
                sets.append("attempt_count = attempt_count + 1")
            sets.append("last_error = ?")
            params.append(error or None)
            if kind is not _UNSET_SENTINEL:
                sets.append("kind = ?")
                params.append(kind)
            if next_retry_at is not _UNSET_SENTINEL:
                sets.append("next_retry_at = ?")
                params.append(next_retry_at)
            if alt_text is not None:
                sets.append("alt_text = ?")
                params.append(alt_text)
            if consumers is not None:
                sets.append("consumers = ?")
                params.append(consumers)
            params.extend([post_id, ordinal])
            cur = self._conn.execute(
                f"UPDATE post_images SET {', '.join(sets)}"
                " WHERE post_id = ? AND ordinal = ?",
                params,
            )
            if cur.rowcount > 0 and old_row is not None and (
                    (status is not None
                     and status != old_row["status"])
                    or sha256_or_None != old_row["image_sha256"]):
                self._bump_source_generation(self._conn)

    def record_resource_result(self, post_id, ordinal,
                               sha256_or_None=None,
                               status=None, error=None, attempts=None,
                               mime_type=None, size_bytes=None,
                               relative_path=None, *,
                               kind=_UNSET_SENTINEL,
                               next_retry_at=_UNSET_SENTINEL,
                               consumers=None):
        """Update one post_resources row after a (re)fetch attempt.

        Mirrors record_image_result, including its generation rule
        (M2/review12 §7): the bump happens ONLY when the book-visible
        state changes (status or the resource hash), so a still
        failed retry that leaves the packaged bytes identical does
        not force a rebuild. Only used by the resource retry path;
        the browser capture itself writes rows through upsert_post.
        """
        if self._conn is None:
            return
        if not self._post_resources_table_exists():
            # A legacy/read-only store has no resource rows to update.
            return
        with self._conn:
            old_row = self._conn.execute(
                "SELECT status, resource_sha256, role FROM post_resources"
                " WHERE post_id = ? AND ordinal = ?",
                (post_id, ordinal)).fetchone()
            if sha256_or_None and relative_path \
                    and self._resources_table_exists():
                role = _RESOURCE_ROLE_STYLESHEET
                if old_row is not None:
                    role = _normalize_resource_role(old_row["role"])
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO resources
                        (sha256, relative_path, mime_type, role,
                         size_bytes)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (sha256_or_None, relative_path,
                     mime_type or "application/octet-stream",
                     role, size_bytes or 0),
                )
            sets = ["resource_sha256 = ?"]
            params = [sha256_or_None]
            if status is not None:
                sets.append("status = ?")
                params.append(status)
            if attempts is not None:
                sets.append("attempt_count = ?")
                params.append(attempts)
            else:
                sets.append("attempt_count = attempt_count + 1")
            sets.append("last_error = ?")
            params.append(error or None)
            if kind is not _UNSET_SENTINEL:
                sets.append("kind = ?")
                params.append(kind)
            if next_retry_at is not _UNSET_SENTINEL:
                sets.append("next_retry_at = ?")
                params.append(next_retry_at)
            if mime_type is not None:
                sets.append("mime_type = ?")
                params.append(mime_type)
            if size_bytes is not None:
                sets.append("size_bytes = ?")
                params.append(size_bytes)
            if consumers is not None:
                sets.append("consumers = ?")
                params.append(consumers)
            params.extend([post_id, ordinal])
            cur = self._conn.execute(
                f"UPDATE post_resources SET {', '.join(sets)}"
                " WHERE post_id = ? AND ordinal = ?",
                params,
            )
            old_visible = old_row is not None and (
                old_row["status"] == "downloaded")
            new_status = (status if status is not None
                          else (old_row["status"]
                                if old_row is not None else None))
            new_visible = new_status == "downloaded"
            visible_change = old_visible != new_visible or (
                new_visible and old_row is not None
                and sha256_or_None != old_row["resource_sha256"])
            if cur.rowcount > 0 and old_row is not None \
                    and visible_change:
                self._bump_source_generation(self._conn)

    def rewrite_post_image_src(self, post_id, source_url,
                               relative_path):
        """Point a recovered image's <img src> at the stored media.

        Failed downloads keep their original remote src in the html;
        after a later successful local retry the src is rewritten to
        ./images/<sha><ext> and content_sha256 recomputed.
        """
        if self._conn is None or not source_url or not relative_path:
            return
        post = self.get_post(post_id)
        if post is None:
            return
        stored_name = Path(relative_path).name
        new_html = (post.get("html") or "")
        new_html = new_html.replace(
            f'src="{source_url}"', f'src="./images/{stored_name}"')
        new_html = new_html.replace(
            f"src='{source_url}'", f"src='./images/{stored_name}'")
        if new_html == post.get("html"):
            return
        digest = hashlib.sha256(new_html.encode("utf-8")).hexdigest()
        with self._conn:
            self._conn.execute(
                "UPDATE posts SET html = ?, content_sha256 = ?"
                " WHERE id = ?",
                (new_html, digest, post_id),
            )
            self._bump_source_generation(self._conn)

    def image_counters(self, post_id=None) -> dict:
        counters = {"downloaded": 0, "unavailable": 0,
                    "retryable_failed": 0}
        if self._conn is None:
            return counters
        if post_id:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) c FROM post_images"
                " WHERE post_id = ? GROUP BY status", (post_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) c FROM post_images"
                " GROUP BY status"
            ).fetchall()
        for r in rows:
            if r["status"] in counters:
                counters[r["status"]] = int(r["c"])
        return counters

    def comments_partial_count(self, post_ids=None) -> int:
        """Count posts stored with comments_status='partial'.

        Restricted to ``post_ids`` when given (empty -> 0). A DB
        predating the comments_status column counts as 0."""
        if self._conn is None:
            return 0
        try:
            if post_ids is not None:
                ids = list(post_ids)
                if not ids:
                    return 0
                marks = ",".join("?" * len(ids))
                row = self._conn.execute(
                    "SELECT COUNT(*) c FROM posts"
                    " WHERE comments_status = 'partial'"
                    f" AND id IN ({marks})", ids).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) c FROM posts"
                    " WHERE comments_status = 'partial'").fetchone()
        except sqlite3.Error:
            return 0
        return int(row[0]) if row else 0

    def stats(self) -> dict:
        return self.image_counters()


def epub_entry_complete(base_dir, post_info) -> bool:
    """Preflight EPUB clause: valid yearly-DB entry for this post.

    Opens the year store read-only; a missing DB/entry or failed
    verification means incomplete. Failed/retryable image rows do
    not invalidate the entry (they are retried locally later).
    """
    date_str = str(post_info.get("date") or "")
    try:
        year = int(date_str[:4])
    except (TypeError, ValueError):
        return False
    post_id = epub_entry_id(
        str(post_info.get("url") or ""),
        str(post_info.get("title") or ""),
        f"{date_str} {post_info.get('time') or '00:00'}",
    )
    try:
        store = YearEpubStore(base_dir, year, create=False)
    except sqlite3.Error:
        return False
    try:
        ok, _reason = store.verify_post(post_id)
        return ok
    finally:
        store.close()



# -------------------- Legacy EPUB migration + local image retry ----
def migrate_legacy_epub(base_dir, checkpoint) -> dict:
    """Migrate legacy EPUB entries into the yearly SQLite stores.

    Sources: checkpoint epub_data refs (root epub-data/<id>.json via
    load_epub_entry) and inline entries with html. Per entry: year
    from date, base64 images decoded to binary records, upserted
    into epub/<year>/, verified; only then is the checkpoint entry
    removed (DB becomes authoritative). Legacy JSON files are never
    deleted or modified. Idempotent: entries already verifying in
    the DB count as "already". Failures keep the legacy entry in
    the checkpoint and are reported (post stays recoverable online).

    Returns {"migrated": int, "already": int,
             "failed": [{"url": str, "error": str}]}.
    """
    report = {"migrated": 0, "already": 0, "failed": []}
    remaining = []
    for entry in list(checkpoint.get("epub_data") or []):
        if not isinstance(entry, dict):
            remaining.append(entry)
            continue
        url = str(entry.get("url") or "")
        title = str(entry.get("title") or "")
        date = str(entry.get("date") or "")
        label = url or title or entry.get("id") or "?"
        try:
            year = int(date[:4])
        except (TypeError, ValueError):
            report["failed"].append(
                {"url": label, "error": f"unparseable date: {date!r}"})
            remaining.append(entry)
            continue
        post_id = entry.get("id") or epub_entry_id(url, title, date)

        # Already migrated? (DB verifies -> drop the legacy ref.)
        try:
            with YearEpubStore(base_dir, year, create=False) as store:
                ok, _reason = store.verify_post(post_id)
        except sqlite3.Error:
            ok = False
        if ok:
            report["already"] += 1
            continue

        full = entry if "html" in entry else load_epub_entry(
            base_dir, entry)
        if full is None:
            report["failed"].append(
                {"url": label, "error": "legacy entry file missing/corrupt"})
            remaining.append(entry)
            continue

        records = []
        decode_error = None
        for idx, img in enumerate(full.get("images") or [], start=1):
            try:
                name, b64 = img[0], img[1]
                data = base64.b64decode(b64)
            except Exception as e:  # bad shape or bad base64
                decode_error = str(e)
                break
            records.append({
                "ordinal": idx, "source_url": str(name),
                "local_name": str(name), "status": "downloaded",
                "data": data, "error": "", "attempts": 0,
            })
        if decode_error is not None:
            report["failed"].append(
                {"url": label, "error": f"image decode failed: {decode_error}"})
            remaining.append(entry)
            continue

        try:
            with YearEpubStore(base_dir, year) as store:
                store.upsert_post({
                    "url": str(full.get("url") or url),
                    "title": str(full.get("title") or title),
                    "date": str(full.get("date") or date),
                    "html": full.get("html") or "",
                }, records)
                ok, reason = store.verify_post(post_id)
        except Exception as e:
            report["failed"].append({"url": label, "error": str(e)})
            remaining.append(entry)
            continue
        if not ok:
            report["failed"].append(
                {"url": label, "error": f"verification failed: {reason}"})
            remaining.append(entry)
            continue
        report["migrated"] += 1

    checkpoint["epub_data"] = remaining
    return report


async def retry_pending_epub_images(base_dir, checkpoint) -> dict:
    """Locally retry retryable_failed images from stored source URLs.

    No browser involved: downloads use the same HTTP retry policy
    as embed_images_and_save; media is stored and verified before
    the DB row flips to "downloaded". Returns
    {"retried", "recovered", "still_failed", "recovered_years"}
    counts, where recovered_years is the set of years in which at
    least one image was actually recovered (H1/8.2#1: only those
    years need their EPUB book rebuilt).
    """
    counts = {"retried": 0, "recovered": 0, "still_failed": 0,
              "recovered_years": set()}
    by_year: dict[int, list[dict]] = {}
    for post in checkpoint.get("posts") or []:
        if not isinstance(post, dict):
            continue
        try:
            year = int(str(post.get("date") or "")[:4])
        except (TypeError, ValueError):
            continue
        by_year.setdefault(year, []).append(post)

    for year in sorted(by_year):
        if not epub_db_path(base_dir, year).exists():
            continue
        try:
            store = YearEpubStore(base_dir, year, create=True)
        except sqlite3.Error:
            continue
        with store:
            for post in by_year[year]:
                post_id = epub_entry_id(
                    str(post.get("url") or ""),
                    str(post.get("title") or ""),
                    f"{post.get('date') or ''} {post.get('time') or '00:00'}",
                )
                try:
                    ok, _ = store.verify_post(post_id)
                    pending = (store.pending_image_retries(post_id)
                               if ok else [])
                except sqlite3.Error:
                    continue
                for row in pending:
                    src = row.get("source_url") or ""
                    if not src.startswith("http"):
                        counts["still_failed"] += 1
                        continue
                    counts["retried"] += 1
                    outcome = await _fetch_image(src)
                    attempts = int(row.get("attempt_count") or 0) \
                        + int(outcome.get("attempts") or 0)
                    if outcome["status"] == "downloaded":
                        ok, _mime, verdict = _validate_image_content(
                            outcome.get("data"),
                            outcome.get("declared_mime"))
                        if not ok:
                            logger.warning(
                                f"Invalid image content from {src}: "
                                f"{verdict}")
                            outcome = {
                                **outcome, "status": "retryable_failed",
                                "data": None,
                                "error": f"invalid image content: "
                                         f"{verdict}"}
                    if outcome["status"] == "downloaded":
                        info = store.store_image_bytes(
                            outcome["data"], "", src)
                        store.record_image_result(
                            post_id, row["ordinal"], info["sha256"],
                            "downloaded", "", attempts,
                            info["mime_type"], info["size_bytes"],
                            info["relative_path"],
                            kind=None, next_retry_at=None)
                        store.rewrite_post_image_src(
                            post_id, src, info["relative_path"])
                        counts["recovered"] += 1
                        counts["recovered_years"].add(year)
                    else:
                        kind, nxt = _image_kind_and_retry(
                            outcome["status"], outcome["error"], attempts)
                        store.record_image_result(
                            post_id, row["ordinal"], None,
                            outcome["status"], outcome["error"], attempts,
                            kind=kind, next_retry_at=nxt)
                        counts["still_failed"] += 1
    return counts



async def retry_pending_epub_resources(base_dir, checkpoint) -> dict:
    """Locally retry due failed EPUB resources from stored URLs.

    Uses the same pinned downloader/retry policy as the image retry,
    covers every resource role, never fetches ``skipped``,
    permanent/blocked rows, re-validates bytes against the per-role
    cap and the shared content rules, stores bytes before flipping the
    row, and stops after ``MAX_RESOURCE_RETRIES_PER_RUN`` fetches.
    Returns {"retried", "recovered", "still_failed",
    "recovered_years"} exactly like retry_pending_epub_images.
    """
    counts = {"retried": 0, "recovered": 0, "still_failed": 0,
              "recovered_years": set()}
    by_year: dict[int, list[dict]] = {}
    for post in checkpoint.get("posts") or []:
        if not isinstance(post, dict):
            continue
        try:
            year = int(str(post.get("date") or "")[:4])
        except (TypeError, ValueError):
            continue
        by_year.setdefault(year, []).append(post)

    def mark_permanent(store, post_id, row, error, attempts):
        store.record_resource_result(
            post_id, row["ordinal"], None, "unavailable", error,
            attempts, kind="permanent", next_retry_at=None)
        counts["still_failed"] += 1

    for year in sorted(by_year):
        if not epub_db_path(base_dir, year).exists():
            continue
        try:
            store = YearEpubStore(base_dir, year, create=True)
        except sqlite3.Error:
            continue
        with store:
            for post in by_year[year]:
                post_id = epub_entry_id(
                    str(post.get("url") or ""),
                    str(post.get("title") or ""),
                    f"{post.get('date') or ''} "
                    f"{post.get('time') or '00:00'}",
                )
                try:
                    ok, _ = store.verify_post(post_id)
                    pending = (store.pending_resource_retries(post_id)
                               if ok else [])
                except sqlite3.Error:
                    continue
                for row in pending:
                    if counts["retried"] >= \
                            MAX_RESOURCE_RETRIES_PER_RUN:
                        return counts
                    src = row.get("source_url") or ""
                    attempts = int(row.get("attempt_count") or 0)
                    prior_next = row.get("next_retry_at")
                    reason = _resource_url_policy(src)
                    if reason:
                        mark_permanent(store, post_id, row, reason,
                                       attempts)
                        continue
                    counts["retried"] += 1
                    outcome = await _fetch_image(src)
                    attempts += int(outcome.get("attempts") or 0)
                    role = _normalize_resource_role(row.get("role"))
                    status = outcome.get("status")
                    data = outcome.get("data")
                    if status == "downloaded":
                        invalid = None
                        if not isinstance(data, (bytes, bytearray)):
                            invalid = "downloaded body is not bytes"
                        elif len(data) > _resource_byte_cap(role):
                            invalid = (
                                "resource too large "
                                f"(> {_resource_byte_cap(role)} bytes)")
                        else:
                            ok, _mime, verdict = \
                                _validate_resource_content(
                                    bytes(data), role,
                                    outcome.get("declared_mime"))
                            if not ok:
                                invalid = (
                                    f"invalid resource content: "
                                    f"{verdict}")
                        if invalid is not None:
                            mark_permanent(store, post_id, row,
                                           invalid, attempts)
                            continue
                        info = store.store_resource_bytes(
                            bytes(data), role, "", src)
                        store.record_resource_result(
                            post_id, row["ordinal"], info["sha256"],
                            "downloaded", "", attempts,
                            info["mime_type"], info["size_bytes"],
                            info["relative_path"],
                            kind=None, next_retry_at=None)
                        counts["recovered"] += 1
                        counts["recovered_years"].add(year)
                        continue
                    error = outcome.get("error") or "retry failed"
                    kind, nxt = _image_kind_and_retry(
                        status, error, attempts)
                    lowered = str(error).lower()
                    if kind == "blocked" or any(
                            marker in lowered for marker in
                            ("blocked", "non-public", "refused")):
                        kind, nxt = "permanent", None
                    if kind == "permanent":
                        mark_permanent(store, post_id, row, error,
                                       attempts)
                        continue
                    if prior_next is None and row.get("kind") == kind:
                        # The row already carried this classification
                        # without a schedule (a failed capture): keep
                        # it immediately retryable instead of parking
                        # it behind a backoff the capture never set.
                        # A new kind, or an existing schedule, gets
                        # the normal backoff.
                        nxt = None
                    store.record_resource_result(
                        post_id, row["ordinal"], None,
                        "retryable_failed", error, attempts,
                        kind=kind, next_retry_at=nxt)
                    counts["still_failed"] += 1
    return counts


# -------------------- Yearly EPUB book building --------------------
# Image references inside a chapter are classified, not
# string-prefix matched: embedded in-book resources, inline data
# URLs and internal fragments are safe; everything else (external
# network, protocol-relative, unsupported scheme, unresolved local
# reference) must never survive into the produced book.
_EPUB_IMAGE_REF_SAFE_CLASSES = {
    "absent", "internal", "embedded", "data",
}


def _epub_embedded_image_stems(names) -> set:
    """sha-like stems of the resources actually embedded in the book."""
    stems = set()
    for name in names:
        segments = str(name).split("/")
        if len(segments) < 2 or segments[-2] != "images":
            continue
        base = segments[-1]
        stems.add(base.rsplit(".", 1)[0] if "." in base else base)
    return stems


def _epub_srcset_values(value) -> list:
    """Candidate URLs of a srcset attribute (first token each)."""
    out = []
    for candidate in str(value or "").split(","):
        candidate = candidate.strip()
        if candidate:
            out.append(candidate.split()[0])
    return out


# review12 §5: a local reference is accepted only when it resolves to
# a member that is really packaged in the ZIP, so ``..`` is allowed
# just as long as the normalized target stays inside the book.
_EPUB_DATA_URI_MAX_CHARS = 4096
_EPUB_SAFE_DATA_URI_MIME = (
    "image/", "font/", "application/font-", "application/x-font-",
)


def _is_data_uri(value) -> bool:
    text = str(value or "").strip()
    return text[:5].lower() == "data:"


def _epub_data_uri_is_safe(value) -> bool:
    """Bounded, base64-encoded inline data URI (no script-capable type).

    Anything that is not ``data:<mime>;base64,<base64>`` is refused:
    non-base64 payloads (``image/svg+xml,...``) and text payloads are
    unbounded and script-capable, and so is an over-long base64 URI.
    """
    text = str(value or "").strip()
    if not _is_data_uri(text):
        return False
    if len(text) > _EPUB_DATA_URI_MAX_CHARS:
        return False
    payload = text.split(",", 1)
    if len(payload) != 2:
        return False
    meta, data = payload[0], payload[1]
    if ";" not in meta:
        return False
    mime, _, params = meta.partition(";")
    mime = mime[len("data:"):].strip().lower()
    if not mime or mime.startswith("image/svg"):
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F
           for ch in mime):
        return False
    if not mime.startswith(_EPUB_SAFE_DATA_URI_MIME):
        return False
    if params.strip().lower() != "base64":
        return False
    data = data.strip()
    if not data:
        return False
    try:
        decoded = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        return False
    if not decoded:
        return False
    return True


def _epub_resolved_member(value, member_paths, source_member) -> str | None:
    """ZIP member a relative reference points at, else ``None``.

    ``EPUB/styles/a.css`` + ``../images/x.png`` -> ``EPUB/images/x.png``
    when that member exists; a ``../`` chain that leaves the book, or a
    name no member carries, resolves to nothing. Implemented with plain
    string joins (no ``posixpath`` import) so the dependency test keeps
    seeing the pre-existing stdlib set.
    """
    text = str(value or "").strip()
    if not text or text.startswith("#"):
        return None
    source = str(source_member or "").strip("/")
    base = source.rsplit("/", 1)[0] if "/" in source else ""
    head = f"{base}/{text}" if base else text
    segments = []
    for segment in head.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not segments:
                return None
            segments.pop()
            continue
        segments.append(segment)
    resolved = "/".join(segments)
    return resolved if resolved and resolved in member_paths else None


def _epub_member_relative_ref(source_member, target_member) -> str:
    """Relative reference from one book member to another.

    Both members are book-relative (an optional leading ``EPUB/`` is
    ignored). ``styles/a.css`` -> ``images/x.png`` becomes
    ``../images/x.png`` and ``abc.xhtml`` -> ``images/x.png`` stays
    ``images/x.png``. A member whose ``..`` segments leave the book
    raises ``ValueError``: a packaged reference must never escape.
    """
    def segments(member):
        raw = str(member or "").strip()
        if raw.startswith("/"):
            raise ValueError(f"absolute member refused: {member!r}")
        if raw.startswith("EPUB/"):
            raw = raw[len("EPUB/"):]
        parts = []
        for part in raw.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if not parts:
                    raise ValueError(
                        f"member leaves the book: {member!r}")
                parts.pop()
                continue
            parts.append(part)
        return parts

    source = segments(source_member)
    target = segments(target_member)
    if not source:
        raise ValueError(f"empty source member: {source_member!r}")
    base = source[:-1]
    common = 0
    while common < len(base) and common < len(target) \
            and base[common] == target[common]:
        common += 1
    parts = [".."] * (len(base) - common) + target[common:]
    return "/".join(parts) or "."


# review13 #29: tinycss2 is the only CSS syntax implementation.
# These wrappers keep lj-archiver's semantic layer (resource discovery,
# base-URL resolution, policy findings) on top of tinycss2's public AST
# and serializer. There is deliberately no span splicing, no custom
# tokenizer/parser, and no regex URL discovery: references are found by
# walking tinycss2 component values and rewritten by mutating tokens.
_CSS_MAX_SOURCE_CHARS = 2_000_000
_CSS_MAX_NESTING = 64
_CSS_IMPORT_MAX_DEPTH = 8
_CSS_IMPORT_MAX_SOURCES = 64


class _CssDocument(NamedTuple):
    """Parsed CSS plus conservative malformed-state metadata."""

    source: str
    children: tuple
    malformed_at: Optional[int]
    malformed_reason: str
    declarations_only: bool = False


class _CssReference(NamedTuple):
    kind: str
    value: str
    raw: str
    start: int
    end: int
    value_start: int
    value_end: int
    quote: str
    base_url: Optional[str]
    resolved_url: Optional[str]
    node: object = None


def _css_unterminated_offset(source):
    """First offset of an unterminated quote/comment/block, or None.

    tinycss2 follows the CSS syntax spec and auto-closes an unclosed
    construct at EOF. That is correct for browsers but unsafe for a
    final offline package (an unclosed string can hide a URL from the
    parser). This small balance sentinel detects only that EOF state;
    it does not tokenize or discover URLs, and all actual parsing and
    serialization stays in tinycss2.
    """
    text = str(source or "")
    stack = []
    quote = None
    quote_at = None
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
                quote_at = None
            elif char in "\n\r\f":
                return quote_at
            index += 1
            continue
        if char == "/" and index + 1 < size and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end < 0:
                return index
            index = end + 2
            continue
        if char in "\"'":
            quote = char
            quote_at = index
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in "{[(":
            stack.append((char, index))
        elif char in "}])":
            if not stack:
                return index
            opening, opening_at = stack.pop()
            if (opening, char) not in (("{", "}"), ("[", "]"),
                                       ("(", ")")):
                return opening_at
        index += 1
    if quote is not None:
        return quote_at
    if stack:
        return stack[-1][1]
    return None


def _css_eof_truncation_offset(source):
    """Offset of an EOF construct that can hide resources, or None.

    An unclosed string/comment/unquoted url()/bracket can swallow an
    otherwise visible URL, so the sanitizer truncates there. An unclosed
    curly block is safe to let tinycss2 auto-close: every declaration
    before EOF is still parsed and policy-checked, which keeps large
    malformed sheets linear instead of repeatedly re-parsing prefixes.
    """
    text = str(source or "")
    stack = []
    quote = None
    quote_at = None
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
                quote_at = None
            elif char in "\n\r\f":
                return quote_at
            index += 1
            continue
        if char == "/" and index + 1 < size and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end < 0:
                return index
            index = end + 2
            continue
        if char in "\"'":
            quote = char
            quote_at = index
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in "{([":
            stack.append((char, index))
        elif char in "})]" and stack:
            stack.pop()
        index += 1
    if quote is not None:
        return quote_at
    if stack and stack[-1][0] in "([":
        return stack[-1][1]
    return None


def _css_has_raw_escape(source):
    """Offset of a backslash outside a string/comment, or None.

    Escaped function/property names can smuggle a resource reference
    past a plain AST name check; lj-archiver's policy already refuses
    escapes outside strings. tinycss2 decodes them, so this conservative
    source-level check preserves that guarantee without parsing CSS.
    """
    text = str(source or "")
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if char == "/" and index + 1 < size and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end < 0:
                return None
            index = end + 2
            continue
        if char in "\"'":
            quote = char
            index += 1
            while index < size:
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == quote:
                    index += 1
                    break
                if text[index] in "\n\r\f":
                    return None
                index += 1
            continue
        if char == "\\":
            return index
        index += 1
    return None


def _css_ast_depth(nodes, limit=_CSS_MAX_NESTING):
    """Maximum component/block depth (iterative, bounded)."""
    stack = [(node, 1) for node in nodes]
    deepest = 0
    while stack:
        node, depth = stack.pop()
        if depth > deepest:
            deepest = depth
        if deepest > limit:
            return deepest
        children = ()
        if isinstance(node, (AtRule, QualifiedRule)):
            if isinstance(node.content, (list, tuple)):
                children = node.content
        elif type(node).__name__ == "CurlyBracketsBlock":
            if isinstance(node.content, (list, tuple)):
                children = node.content
        for child in children:
            stack.append((child, depth + 1))
    return deepest


def _css_first_parse_error(nodes):
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, ParseError):
            return node
        if isinstance(node, FunctionBlock):
            stack.extend(node.arguments)
        elif hasattr(node, "content") and isinstance(
                node.content, (list, tuple)):
            stack.extend(node.content)
        elif hasattr(node, "value") and isinstance(
                node.value, (list, tuple)):
            stack.extend(node.value)
    return None


def _css_parse(text, *, declarations_only=False):
    """Parse CSS with tinycss2; never raises on malformed input."""
    source = str(text or "")
    if len(source) > _CSS_MAX_SOURCE_CHARS:
        return _CssDocument(
            source, (), _CSS_MAX_SOURCE_CHARS,
            "stylesheet exceeds the source size limit",
            declarations_only)
    try:
        if declarations_only:
            children = tinycss2.parse_declaration_list(
                source, skip_comments=False, skip_whitespace=False)
        else:
            children = tinycss2.parse_stylesheet(
                source, skip_comments=False, skip_whitespace=False)
    except Exception:
        return _CssDocument(source, (), 0, "malformed css",
                            declarations_only)
    children = tuple(children)
    error = _css_first_parse_error(children)
    if error is not None:
        offset = _css_unterminated_offset(source)
        if offset is None:
            offset = 0
        return _CssDocument(
            source, children, offset,
            f"malformed css: {getattr(error, 'message', 'parse error')}",
            declarations_only)
    offset = _css_unterminated_offset(source)
    if offset is not None:
        return _CssDocument(
            source, children, offset,
            "unterminated css construct", declarations_only)
    if _css_ast_depth(children) > _CSS_MAX_NESTING:
        return _CssDocument(
            source, children, 0, "nesting limit exceeded",
            declarations_only)
    return _CssDocument(source, children, None, "", declarations_only)


def _css_parse_bytes(css_bytes, *, protocol_encoding=None,
                     declarations_only=False):
    """Parse CSS bytes with tinycss2's BOM/@charset decoding.

    Returns ``(document, encoding)``. ``parse_stylesheet_bytes`` is
    used for complete stylesheets (the public API that applies protocol
    encoding, BOM and ``@charset``); declaration lists first decode with
    tinycss2's public byte decoder and then use the declaration parser.
    """
    data = bytes(css_bytes or b"")
    if declarations_only:
        text, encoding = tinycss2.bytes.decode_stylesheet_bytes(
            data, protocol_encoding=protocol_encoding)
        return _css_parse(text, declarations_only=True), encoding
    children, encoding = tinycss2.parse_stylesheet_bytes(
        data, protocol_encoding=protocol_encoding,
        skip_comments=False, skip_whitespace=False)
    text, _decoded = tinycss2.bytes.decode_stylesheet_bytes(
        data, protocol_encoding=protocol_encoding)
    document = _css_parse(text, declarations_only=False)
    if document.malformed_at is None and _css_first_parse_error(
            children) is not None:
        document = _CssDocument(
            text, tuple(children), 0, "malformed css", False)
    return document, encoding


def _css_decode_resource_bytes(css_bytes, protocol_encoding=None):
    """Decode stylesheet bytes with tinycss2's BOM/@charset rules.

    Returns ``(text, encoding_name_or_None)``. HTTP ``charset`` is
    passed as the protocol encoding when the collector saw one; BOM and
    ``@charset`` still take their normal precedence inside tinycss2.
    """
    data = bytes(css_bytes or b"")
    try:
        text, encoding = tinycss2.bytes.decode_stylesheet_bytes(
            data, protocol_encoding=protocol_encoding)
    except Exception:
        return data.decode("utf-8", "replace"), None
    return text, (encoding.name if encoding is not None else None)


def _css_parse_contents(content):
    """Parse an at-rule/rule content list with tinycss2."""
    try:
        return tuple(tinycss2.parse_blocks_contents(
            list(content or ()), skip_comments=False,
            skip_whitespace=False))
    except Exception:
        return ()


def _css_serialize(nodes):
    try:
        return tinycss2.serialize(list(nodes or ()))
    except Exception:
        return ""


def _css_serialize_node(node):
    try:
        return tinycss2.serialize([node])
    except Exception:
        return ""


def _css_function_url_value(node):
    """Decoded URL of a url() FunctionBlock and its mutable token."""
    arguments = list(node.arguments or ())
    meaningful = [token for token in arguments
                  if not isinstance(token, WhitespaceToken)]
    if len(meaningful) == 1:
        token = meaningful[0]
        if isinstance(token, StringToken):
            return token.value, token, token.representation[:1] or '"'
        if isinstance(token, URLToken):
            return token.value, token, ""
        if hasattr(token, "value") and isinstance(token.value, str):
            return token.value, token, ""
    return _css_serialize(arguments).strip(), node, ""


def _css_import_target(prelude):
    for token in prelude or ():
        if isinstance(token, (WhitespaceToken, Comment)):
            continue
        if isinstance(token, StringToken):
            return token.value, token, token.representation[:1] or '"'
        if isinstance(token, URLToken):
            return token.value, token, ""
        if isinstance(token, FunctionBlock) \
                and token.lower_name == "url":
            return _css_function_url_value(token)
        return None
    return None


def _css_resolved_url(value, base_url):
    text = str(value or "").strip()
    if not base_url or not text:
        return None
    if text.lower().startswith("data:"):
        return None
    if text.startswith("#"):
        return None
    try:
        return urljoin(str(base_url), text)
    except ValueError:
        return None


def _css_reference_from_value(kind, value, node, quote, base_url):
    raw = _css_serialize_node(node)
    return _CssReference(
        kind, str(value or ""), raw, 0, 0, 0, 0, quote, base_url,
        _css_resolved_url(value, base_url), node)


def _css_collect_component_urls(values, refs, base_url,
                                property_name=None, string_depth=0):
    stack = [(node, string_depth)
             for node in reversed(list(values or ()))]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, URLToken):
            refs.append(_css_reference_from_value(
                "url", node.value, node, "", base_url))
            continue
        if isinstance(node, FunctionBlock):
            if node.lower_name == "url":
                value, token, quote = _css_function_url_value(node)
                refs.append(_css_reference_from_value(
                    "url", value, token, quote, base_url))
                continue
            for child in reversed(node.arguments):
                stack.append((child, depth + 1))
            continue
        if isinstance(node, StringToken):
            if property_name == "src" and depth == 0:
                refs.append(_css_reference_from_value(
                    "src-string", node.value, node,
                    node.representation[:1] or '"', base_url))
            continue
        children = None
        if hasattr(node, "content") and isinstance(
                node.content, (list, tuple)):
            children = node.content
        elif hasattr(node, "arguments") and isinstance(
                node.arguments, (list, tuple)):
            children = node.arguments
        if children is not None:
            for child in reversed(children):
                stack.append((child, depth + 1))


def _css_collect_references(document, base_url=None):
    """All resource references from the parsed structure, in order."""
    refs = []

    def emit_declaration(node):
        _css_collect_component_urls(
            node.value, refs, base_url, str(node.name).lower(), 0)

    def visit(nodes):
        for node in nodes or ():
            if isinstance(node, Declaration):
                emit_declaration(node)
                continue
            if isinstance(node, QualifiedRule):
                _css_collect_component_urls(
                    node.prelude, refs, base_url)
                visit(_css_parse_contents(node.content))
                continue
            if isinstance(node, AtRule):
                if node.lower_at_keyword == "import":
                    target = _css_import_target(node.prelude)
                    if target is not None:
                        value, token, quote = target
                        refs.append(_css_reference_from_value(
                            "import", value, token, quote, base_url))
                    # Conditions cannot load resources themselves, but
                    # a url() smuggled through supports() is still
                    # classified fail-closed like the old scanner.
                    if target is None:
                        remaining = list(node.prelude or ())
                    else:
                        remaining = [
                            token for token in (node.prelude or ())
                            if token is not target[1]]
                    _css_collect_component_urls(
                        remaining, refs, base_url)
                elif node.lower_at_keyword == "namespace":
                    # A namespace URI is an identifier, not a resource
                    # browser/e-reader loads (review13 context rule).
                    pass
                else:
                    _css_collect_component_urls(
                        node.prelude, refs, base_url)
                if node.content is not None:
                    visit(_css_parse_contents(node.content))
                continue
            if isinstance(node, (Comment, WhitespaceToken, ParseError)):
                continue
            _css_collect_component_urls(
                getattr(node, "value", ()), refs, base_url)

    visit(document.children)
    return refs


def _css_discover_references(css_text, base_url=None, *,
                             declarations_only=False):
    """Pure, local, deterministic reference extraction.

    ``declarations_only=True`` parses a ``style`` attribute declaration
    list instead of a stylesheet; the default call is unchanged.
    """
    document = _css_parse(css_text,
                          declarations_only=declarations_only)
    return _css_collect_references(document, base_url)


def _resource_url_key(value) -> str:
    """Stable http(s) correlation key for one URL ('' when unusable).

    Fragment stripped, scheme/host lowercased, default ports dropped,
    path/query preserved, and a protocol-relative value treated as
    ``https`` for correlation only (it never authorizes a fetch;
    ``_resource_url_policy`` still refuses it). Relative, ``data:``,
    non-http(s) and unparseable values return ``''``.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return ""
    host = parts.hostname
    if not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    host = host.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != (443 if scheme == "https" else 80):
        host = f"{host}:{port}"
    key = f"{scheme}://{host}{parts.path or ''}"
    if parts.query:
        key += f"?{parts.query}"
    return key


def _css_expand_import_sources(seeds, css_by_url, *,
                               max_depth=_CSS_IMPORT_MAX_DEPTH,
                               max_sources=_CSS_IMPORT_MAX_SOURCES):
    """Seed dicts in depth-first traversal order, each with ``depth``.

    ``seeds`` carry key/css_text/base_url/declarations_only;
    ``css_by_url`` maps ``_resource_url_key(url)`` to a seed dict.
    Depth-first in seed order; each key once; a discovered ``@import``
    whose resolved URL key is captured is followed unless already
    visited, deeper than ``max_depth``, or beyond ``max_sources``.
    Never fetches: a non-captured import is ignored.
    """
    mapping = css_by_url or {}
    expanded = []
    visited = set()
    stack = []

    def push_imports(row):
        if row["depth"] >= max_depth:
            return
        targets = []
        try:
            refs = _css_discover_references(
                row["css_text"], row["base_url"],
                declarations_only=row["declarations_only"])
        except Exception:
            refs = []
        for ref in refs:
            if ref.kind != "import":
                continue
            target = mapping.get(_resource_url_key(ref.resolved_url))
            if target is not None:
                targets.append(target)
        if targets:
            stack.append([row["depth"], targets, 0])

    def add(seed, depth):
        if len(expanded) >= max_sources:
            return None
        key = seed.get("key")
        if key in visited:
            return None
        visited.add(key)
        row = {"key": key, "css_text": seed.get("css_text") or "",
               "base_url": seed.get("base_url") or "",
               "declarations_only": bool(seed.get("declarations_only")),
               "depth": int(depth)}
        expanded.append(row)
        return row

    for seed in seeds or ():
        if len(expanded) >= max_sources:
            break
        row = add(seed, 0)
        if row is not None:
            push_imports(row)
        while stack:
            frame = stack[-1]
            depth, targets, index = frame
            if index >= len(targets):
                stack.pop()
                continue
            frame[2] += 1
            row = add(targets[index], depth + 1)
            if row is not None:
                push_imports(row)
    return expanded


def _css_set_token_value(node, value, quote=None):
    """Mutate one tinycss2 URL/string token through public fields."""
    text = str(value)
    if isinstance(node, URLToken):
        node.value = text
        node.representation = "url(" + serialize_url(text) + ")"
        return
    if isinstance(node, StringToken):
        node.value = text
        chosen = quote or node.representation[:1] or '"'
        if chosen not in ("'", '"'):
            chosen = '"'
        node.representation = (
            chosen + serialize_string_value(text) + chosen)
        return
    if isinstance(node, FunctionBlock) and node.lower_name == "url":
        _value, token, token_quote = _css_function_url_value(node)
        if token is node:
            # Complex/invalid url() arguments: replace the whole
            # argument list with one properly escaped string token.
            representation = '"' + serialize_string_value(text) + '"'
            node.arguments = [
                StringToken(0, 0, text, representation)]
            return
        _css_set_token_value(token, text, token_quote or quote)
        return
    if hasattr(node, "value"):
        node.value = text
        if hasattr(node, "representation"):
            node.representation = (
                '"' + serialize_string_value(text) + '"')


def _css_rewrite_references(css_text, resolver, *, base_url=None,
                            declarations_only=False):
    """Rewrite discovered references via ``resolver(ref)``.

    tinycss2 parses, the resolver returns a replacement for a reference,
    the reference's token is mutated, and tinycss2 serializes the
    stylesheet. When no resolver returns a replacement the original
    source is returned byte-identically.
    """
    source = str(css_text or "")
    document = _css_parse(source, declarations_only=declarations_only)
    refs = _css_collect_references(document, base_url)
    changed = False
    for ref in refs:
        replacement = resolver(ref)
        if replacement is None:
            continue
        if not isinstance(replacement, str):
            raise TypeError("resolver must return str or None")
        if ref.node is None:
            continue
        _css_set_token_value(ref.node, replacement, ref.quote)
        changed = True
    if not changed:
        return source
    return _css_serialize(document.children)


def _epub_rewrite_css_refs(css_text, *, base_url, source_member,
                           url_members, declarations_only=False) -> str:
    """Rewrite only references whose resolved URL is packaged.

    Unmapped references (external, ``data:``, ``#fragment``, an
    unresolved local name) stay byte-identical for the policy pass to
    reject or keep; tinycss2's structured parse/rewrite/serialize is
    the only CSS syntax path.
    """
    mapping = url_members or {}

    def resolve(ref):
        target = mapping.get(_resource_url_key(ref.resolved_url))
        if not target:
            return None
        return _epub_member_relative_ref(source_member, target)

    return _css_rewrite_references(
        css_text, resolve, base_url=base_url,
        declarations_only=declarations_only)


def _classify_epub_image_ref(value, available_stems=None,
                             member_paths=None, source_member=None) -> str:
    """Classify one image-bearing URL for EPUB chapters.

    Returns one of: absent, internal (``#fragment``), embedded
    (``images/<stem>`` resolving to an embedded resource, or a
    relative path resolving to a real ZIP member when
    ``member_paths``/``source_member`` are given), data
    (inline data URL), external (http/https or protocol-relative
    ``//host/path``), unsupported (file/ftp/other scheme), invalid
    (unparseable URL), relative-unresolved (local reference that is
    not an embedded resource). ``available_stems=None`` treats any
    embedded-looking name as embedded.
    """
    if value is None:
        return "absent"
    text = str(value)
    if not text.strip():
        return "absent"
    try:
        parts = urlsplit(text)
    except ValueError:
        return "invalid"
    scheme = (parts.scheme or "").lower()
    if scheme == "data":
        return "data" if _epub_data_uri_is_safe(text) else "unsupported"
    if scheme in ("http", "https"):
        return "external"
    if scheme:
        return "unsupported"
    if parts.netloc:
        # Protocol-relative URL: network reference without a scheme.
        return "external"
    if text.startswith("#"):
        return "internal"
    path = (parts.path or "").lstrip("/")
    while path.startswith("./"):
        path = path[2:]
    if not path:
        return "absent"
    if member_paths is not None:
        if _epub_resolved_member(text, member_paths, source_member):
            return "embedded"
        return "relative-unresolved"
    if path.startswith("images/"):
        name = path[len("images/"):]
        if "/" in name:
            return "relative-unresolved"
        stem = name.rsplit(".", 1)[0] if "." in name else name
        if available_stems is None or stem in available_stems:
            return "embedded"
        return "relative-unresolved"
    return "relative-unresolved"


# review12 §5: hyperlink schemes the EPUB validator accepts. CSS
# references are scanned by the shared tokenizer/parser policy below;
# no second regex scanner exists.
_EPUB_A_HREF_SAFE_SCHEMES = {"http", "https", "mailto"}


def _css_reference_class(value, available_stems=None, member_paths=None,
                         source_member=None) -> str:
    """Classification of one CSS reference target (shared classifier)."""
    if _is_data_uri(value):
        return "data" if _epub_data_uri_is_safe(value) else "unsupported"
    return _classify_epub_image_ref(
        value, available_stems, member_paths, source_member)


def _epub_css_ref_class(value, available_stems=None, member_paths=None,
                        source_member=None) -> str:
    """Classification of one CSS reference target.

    The image vocabulary is reused, with one M1 addition: a ``data:``
    reference is only ``data`` when it is bounded and base64, because
    an ``image/svg+xml`` or a text payload is unbounded and
    script-capable and a long base64 URI is not bounded.
    """
    return _css_reference_class(
        value, available_stems, member_paths, source_member)


# review13 #29: one shared policy pass over the tinycss2 AST. Findings
# identify the offending node (when one exists); the sanitizer drops that
# node and serializes the surviving tree. No spans are spliced and no
# second parser/serializer exists.
_CSS_POLICY_SAFE_REF_CLASSES = {"absent", "internal", "data"}
_CSS_BANNED_FUNCTIONS = frozenset({
    "image-set", "-webkit-image-set", "-moz-image-set",
    "image", "cross-fade", "-webkit-cross-fade", "src",
})
_CSS_SCRIPT_FUNCTIONS = frozenset({"expression"})
_CSS_SCRIPT_PROPERTIES = frozenset({
    "behavior", "-moz-binding", "-ms-behavior", "binding",
})
_CSS_UNSAFE_COMMENT_MARKERS = (
    "url(", "@import", "image-set(", "src(", "javascript:",
    "expression(", "behavior:", "binding:", "://",
)


class _CssFinding(NamedTuple):
    code: str
    detail: str
    start: int
    end: int
    value: Optional[str] = None
    ref_class: Optional[str] = None
    node: object = None


class _CssAnalysis(NamedTuple):
    document: _CssDocument
    references: tuple
    findings: tuple
    tainted_vars: frozenset


def _css_finding(code, detail, node=None, value=None, ref_class=None):
    return _CssFinding(code, detail, 0, 0, value, ref_class, node)


def _css_comments_unsafe(text):
    lowered = str(text or "").lower()
    if any(marker in lowered for marker in _CSS_UNSAFE_COMMENT_MARKERS):
        return True
    index = lowered.find("//")
    while index >= 0:
        probe = index + 2
        if probe < len(lowered) and lowered[probe].isalnum():
            return True
        index = lowered.find("//", index + 1)
    return False


def _css_iter_values(values):
    """Depth-first component values (iterative, deterministic)."""
    stack = list(reversed(list(values or ())))
    while stack:
        node = stack.pop()
        yield node
        children = ()
        if isinstance(node, FunctionBlock):
            children = node.arguments
        elif hasattr(node, "content") and isinstance(
                node.content, (list, tuple)):
            children = node.content
        elif hasattr(node, "value") and isinstance(
                node.value, (list, tuple)):
            children = node.value
        for child in reversed(children):
            stack.append(child)


def _css_values_problem(values):
    """Banned function or script scheme anywhere in component values."""
    stack = [list(values or ())]
    while stack:
        sequence = stack.pop()
        for index, node in enumerate(sequence):
            if isinstance(node, FunctionBlock):
                name = node.lower_name
                if name in _CSS_SCRIPT_FUNCTIONS:
                    return "script", f"script css function '{name}('"
                if name in _CSS_BANNED_FUNCTIONS:
                    return ("banned-function",
                            f"unsupported css function '{name}('")
                stack.append(list(node.arguments))
                continue
            children = None
            if hasattr(node, "content") and isinstance(
                    node.content, (list, tuple)):
                children = node.content
            elif hasattr(node, "arguments") and isinstance(
                    node.arguments, (list, tuple)):
                children = node.arguments
            elif hasattr(node, "value") and isinstance(
                    node.value, (list, tuple)):
                children = node.value
            if children is not None:
                stack.append(list(children))
            if not (hasattr(node, "value")
                    and isinstance(node.value, str)):
                continue
            lowered = node.value.lower()
            if lowered not in ("javascript", "vbscript"):
                continue
            # A colon following the identifier is a scheme even when
            # tinycss2 split it into component values, at any nesting.
            for after in sequence[index + 1:]:
                if isinstance(after, WhitespaceToken):
                    continue
                if getattr(after, "value", None) == ":":
                    return "script", "script url scheme"
                break
    return None


def _css_var_usage(values):
    """(referenced custom-property names, invalid) for var() usage."""
    names = []
    invalid = False
    # _css_iter_values is iterative, so deeply nested fallbacks cannot
    # hit Python's recursion limit (review12 performance guarantee).
    for node in _css_iter_values(values):
        if not isinstance(node, FunctionBlock) \
                or node.lower_name != "var":
            continue
        arguments = list(node.arguments)
        depth = 0
        first = []
        fallback = []
        seen_comma = False
        for token in arguments:
            if isinstance(token, FunctionBlock):
                depth += 1
            elif getattr(token, "value", None) == "(":
                depth += 1
            elif getattr(token, "value", None) == ")":
                depth = max(0, depth - 1)
            if not seen_comma and depth == 0 \
                    and getattr(token, "value", None) == ",":
                seen_comma = True
                continue
            if seen_comma:
                fallback.append(token)
            else:
                first.append(token)
        meaningful = [token for token in first
                      if not isinstance(token, WhitespaceToken)]
        if len(meaningful) != 1:
            invalid = True
            continue
        name = getattr(meaningful[0], "value", None)
        if not isinstance(name, str) or not name.startswith("--") \
                or len(name) <= 2:
            invalid = True
            continue
        names.append(name)
        if seen_comma:
            fallback_meaningful = [
                token for token in fallback
                if not isinstance(token, WhitespaceToken)
                and getattr(token, "value", None) != ","]
            if not fallback_meaningful:
                invalid = True
    return names, invalid


def _css_refs_in_values(values, base_url=None):
    refs = []
    _css_collect_component_urls(values, refs, base_url)
    return refs


def _css_declaration_findings(node, classify, safe_classes):
    findings = []
    name = str(node.name)
    lowered = name.lower()
    if name.startswith("--") and len(name) <= 2:
        findings.append(_css_finding(
            "malformed", "invalid custom property name", node))
    error = _css_first_parse_error(node.value)
    if error is not None:
        findings.append(_css_finding(
            "malformed",
            f"malformed declaration value: "
            f"{getattr(error, 'message', 'parse error')}", node))
    if lowered in _CSS_SCRIPT_PROPERTIES:
        findings.append(_css_finding(
            "script", f"script css property '{lowered}'", node))
    problem = _css_values_problem(node.value)
    if problem is not None:
        findings.append(_css_finding(
            problem[0], problem[1], node))
    names, invalid = _css_var_usage(node.value)
    if invalid:
        findings.append(_css_finding("var-smuggle", "invalid var()", node))
    for ref in _css_refs_in_values(node.value):
        if ref.kind not in ("url", "src-string"):
            continue
        if isinstance(ref.node, FunctionBlock) and not ref.quote \
                and any(ch in ref.value for ch in "()\"'\\ \t\r\n\f"):
            findings.append(_css_finding(
                "unsafe-reference", f"unsafe unquoted url: {ref.value!r}",
                node, ref.value, "malformed"))
            continue
        cls = classify(ref.value)
        if cls not in safe_classes:
            findings.append(_css_finding(
                "unsafe-reference",
                f"unsafe reference ({cls}): {ref.value!r}",
                node, ref.value, cls))
    return findings, names


def _css_policy_scan(source, *, mode, available_stems, member_paths,
                     source_member, allow_local_members, allow_import,
                     fragment_only=False):
    document = _css_parse(
        source, declarations_only=mode == "declarations")
    references = tuple(_css_collect_references(document))
    stems = available_stems
    if stems is None and member_paths is None:
        # No member context: a local-looking ``images/...`` reference
        # must not inherit the legacy "any stem" acceptance.
        stems = frozenset()
    if fragment_only:
        safe_classes = {"absent", "internal"}
    else:
        safe_classes = set(_CSS_POLICY_SAFE_REF_CLASSES)
        if allow_local_members:
            safe_classes.add("embedded")
    findings = []
    declarations = []

    def classify(value):
        return _css_reference_class(
            value, stems, member_paths, source_member)

    def check_prelude(node, skip=None):
        prelude = [token for token in getattr(node, "prelude", ())
                   if token is not skip]
        problem = _css_values_problem(prelude)
        if problem is not None:
            findings.append(_css_finding(
                problem[0], problem[1], node))
        for ref in _css_refs_in_values(prelude):
            if ref.kind not in ("url", "src-string"):
                continue
            cls = classify(ref.value)
            if cls not in safe_classes:
                findings.append(_css_finding(
                    "unsafe-reference",
                    f"unsafe reference ({cls}): {ref.value!r}",
                    node, ref.value, cls))

    def visit(nodes):
        for node in nodes or ():
            if isinstance(node, Declaration):
                node_findings, names = _css_declaration_findings(
                    node, classify, safe_classes)
                findings.extend(node_findings)
                declarations.append((node, names))
                continue
            if isinstance(node, AtRule):
                if node.lower_at_keyword == "import":
                    target = _css_import_target(node.prelude)
                    if target is None:
                        findings.append(_css_finding(
                            "malformed", "malformed @import", node))
                    else:
                        value, token, _quote = target
                        cls = classify(value)
                        if not allow_import:
                            findings.append(_css_finding(
                                "forbidden-import",
                                "@import is not allowed", node, value))
                        elif cls != "embedded":
                            findings.append(_css_finding(
                                "unsafe-reference",
                                f"unsafe reference ({cls}): {value!r}",
                                node, value, cls))
                    if allow_import:
                        check_prelude(
                            node, skip=target[1] if target else None)
                    else:
                        # Every URL-like target in an import prelude is
                        # still an import reference; report each one.
                        for ref in _css_refs_in_values(node.prelude):
                            if ref.kind in ("url", "src-string"):
                                findings.append(_css_finding(
                                    "forbidden-import",
                                    "@import is not allowed", node,
                                    ref.value))
                elif node.lower_at_keyword == "namespace":
                    # Namespace URIs are identifiers, not loaded
                    # resources; preserve the valid at-rule.
                    pass
                else:
                    check_prelude(node)
                if node.content is not None:
                    visit(_css_parse_contents(node.content))
                continue
            if isinstance(node, QualifiedRule):
                check_prelude(node)
                visit(_css_parse_contents(node.content))
                continue
            if isinstance(node, Comment):
                if _css_comments_unsafe(node.value):
                    findings.append(_css_finding(
                        "unsafe-comment",
                        "comment contains unsafe reference", node))
                continue
            if isinstance(node, ParseError):
                findings.append(_css_finding(
                    "malformed",
                    f"malformed css: {getattr(node, 'message', '')}",
                    node))
                continue
            children = None
            if hasattr(node, "content") and isinstance(
                    node.content, (list, tuple)):
                children = node.content
            elif hasattr(node, "value") and isinstance(
                    node.value, (list, tuple)):
                children = node.value
            if children is not None:
                visit(children)

    visit(document.children)

    # var() taint: an unsafe custom property taints every property that
    # depends on it (transitively). A declaration using a tainted name is
    # removed even when its own URL visibility is indirect.
    unsafe_nodes = {id(finding.node) for finding in findings
                    if finding.node is not None}
    tainted = set()
    owners_by_dep = {}
    for node, names in declarations:
        if not str(node.name).startswith("--") or len(str(node.name)) <= 2:
            continue
        if id(node) in unsafe_nodes:
            tainted.add(str(node.name))
        for dep in names:
            owners_by_dep.setdefault(dep, set()).add(str(node.name))
    pending = list(tainted)
    while pending:
        dep = pending.pop()
        for owner in owners_by_dep.get(dep, ()):
            if owner not in tainted:
                tainted.add(owner)
                pending.append(owner)
    flagged = set()
    for node, names in declarations:
        hit = sorted(name for name in names if name in tainted)
        if hit and id(node) not in unsafe_nodes \
                and id(node) not in flagged:
            findings.append(_css_finding(
                "var-smuggle",
                f"unsafe css variable {hit[0]}", node))
            flagged.add(id(node))

    escape_at = _css_has_raw_escape(source)
    if escape_at is not None:
        findings.append(_css_finding(
            "escape", "css escape outside string"))

    malformed = document.malformed_at is not None
    if malformed:
        findings.append(_css_finding(
            "malformed",
            document.malformed_reason or "malformed css"))

    ordered = tuple(sorted(
        set(findings),
        key=lambda finding: (
            finding.code, finding.detail, finding.value or "",
            finding.ref_class or "")))
    return _CssAnalysis(document, references, ordered, frozenset(tainted))


def _css_policy_analyze(css_text, *, mode="stylesheet",
                        available_stems=None, member_paths=None,
                        source_member=None, allow_local_members=False,
                        allow_import=False, fragment_only=False):
    """Single shared policy pass over tinycss2's parsed structure."""
    source = str(css_text or "")
    try:
        return _css_policy_scan(
            source, mode=mode, available_stems=available_stems,
            member_paths=member_paths, source_member=source_member,
            allow_local_members=allow_local_members,
            allow_import=allow_import, fragment_only=fragment_only)
    except Exception:
        document = _CssDocument(source, (), 0, "malformed css")
        finding = _css_finding("malformed", "malformed css")
        return _CssAnalysis(document, (), (finding,), frozenset())


def _css_policy_problem(css_text, **kwargs):
    """First finding of :func:`_css_policy_analyze`, or ``None``."""
    analysis = _css_policy_analyze(css_text, **kwargs)
    return analysis.findings[0] if analysis.findings else None


def _epub_css_reference_problem(name, css_text, member_paths=None,
                                source_member=None, where=None):
    """First unsafe CSS finding formatted for the final validator."""
    if where == "<style>":
        css_text = _epub_unwrap_style_cdata(css_text)
        markup = _epub_style_markup_problem(css_text)
        if markup is not None:
            return f"{name}: unsafe css construct in <style>: {markup}"
    mode = "declarations" if where == "style attribute" else "stylesheet"
    finding = _css_policy_problem(
        str(css_text or ""), mode=mode, member_paths=member_paths,
        source_member=source_member,
        allow_local_members=member_paths is not None,
        allow_import=member_paths is not None and where is None)
    if finding is None:
        return None
    suffix = f" in {where}" if where else ""
    if finding.code in ("unsafe-reference", "forbidden-import"):
        cls = finding.ref_class or finding.code
        return (f"{name}: unsafe css url(){suffix} ({cls}): "
                f"{finding.value!r}")
    return f"{name}: unsafe css construct{suffix}: {finding.detail}"


_CSS_CDATA_OPEN = "<![CDATA["
_CSS_CDATA_CLOSE = "]]>"


def _epub_unwrap_style_cdata(text):
    """Unwrap one surrounding XHTML ``<style>`` CDATA wrapper."""
    source = str(text or "")
    stripped = source.strip()
    if not (stripped.startswith(_CSS_CDATA_OPEN)
            and stripped.endswith(_CSS_CDATA_CLOSE)):
        return source
    inner = stripped[len(_CSS_CDATA_OPEN):-len(_CSS_CDATA_CLOSE)]
    if _CSS_CDATA_OPEN in inner or _CSS_CDATA_CLOSE in inner:
        return source
    return inner


def _epub_html_css_sources(html_text, page_url="") -> list[dict]:
    """Seed dicts for every non-empty ``<style>`` body and ``style``
    attribute in document order.

    Keys are ``inline:<index>``; the base URL is the post/page URL;
    ``declarations_only`` is False for ``<style>`` bodies and True for
    style attributes; a style body has one outer CDATA wrapper
    unwrapped. The input string is never mutated or re-serialized.
    """
    soup = BeautifulSoup(str(html_text or ""), "html.parser")
    sources = []
    for tag in soup.find_all(True):
        if tag.name == "style":
            text = _epub_unwrap_style_cdata(tag.get_text())
            if text.strip():
                sources.append({
                    "key": f"inline:{len(sources)}", "css_text": text,
                    "base_url": page_url,
                    "declarations_only": False})
        attr = tag.get("style")
        if attr is not None:
            text = str(attr)
            if text.strip():
                sources.append({
                    "key": f"inline:{len(sources)}", "css_text": text,
                    "base_url": page_url,
                    "declarations_only": True})
    return sources


def _epub_style_markup_problem(text):
    """Reject XML-transparent markup in XHTML ``<style>`` text."""
    if "<" in text or "&" in text:
        return ("xml markup or character references are not "
                "supported inside <style>")
    return None


def _css_safe_prefix(source, malformed_at):
    """Conservative prefix before the first unterminated construct."""
    text = str(source or "")
    try:
        offset = int(malformed_at)
    except (TypeError, ValueError):
        offset = len(text)
    prefix = text[:max(0, min(offset, len(text)))]
    # Cut back to a completed top-level construct when the malformed
    # offset sits inside an open block or leaves an incomplete at-rule.
    while prefix:
        if _css_unterminated_offset(prefix) is None \
                and _css_parse(prefix).malformed_at is None:
            break
        cut = max(prefix.rfind("}"), prefix.rfind(";"))
        if cut < 0:
            prefix = ""
            break
        candidate = prefix[:cut + 1]
        if candidate == prefix:
            earlier = max(prefix.rfind("}", 0, cut),
                          prefix.rfind(";", 0, cut))
            candidate = prefix[:earlier + 1] if earlier >= 0 else ""
        if candidate == prefix:
            candidate = ""
        prefix = candidate
    stripped = prefix.rstrip()
    if stripped and not stripped.endswith(("}", ";")):
        cut = max(prefix.rfind("}"), prefix.rfind(";"))
        prefix = prefix[:cut + 1] if cut >= 0 else ""
    return prefix


def _css_unsafe_signatures(findings):
    """Node signatures robust across a nested-content reparse.

    The policy walks tinycss2's parsed child objects, while the
    sanitizer reparses at-rule/rule content as blocks. Object identity
    therefore cannot cross that boundary; the serialized declaration
    value (plus name) and rule prelude text are stable equivalents.
    """
    declaration_sigs = set()
    rule_sigs = set()
    comment_sigs = set()
    for finding in findings:
        node = finding.node
        if node is None:
            continue
        if isinstance(node, Declaration):
            declaration_sigs.add(
                (str(node.name), _css_serialize(node.value)))
        elif isinstance(node, Comment):
            comment_sigs.add(str(node.value))
        elif isinstance(node, (AtRule, QualifiedRule)):
            prelude = getattr(node, "prelude", ())
            rule_sigs.add((
                type(node).__name__,
                getattr(node, "lower_at_keyword", ""),
                _css_serialize(prelude)))
    return declaration_sigs, rule_sigs, comment_sigs


def _css_filter_tree(nodes, unsafe_ids, *, allow_import,
                     declaration_sigs=(), rule_sigs=(), comment_sigs=()):
    """Drop unsafe nodes and serialize-safe survivors."""
    out = []
    for node in nodes or ():
        if isinstance(node, ParseError):
            continue
        if id(node) in unsafe_ids:
            continue
        if isinstance(node, Comment):
            if str(node.value) in comment_sigs:
                continue
            out.append(node)
            continue
        if isinstance(node, Declaration):
            sig = (str(node.name), _css_serialize(node.value))
            if sig in declaration_sigs:
                continue
            out.append(node)
            continue
        if isinstance(node, AtRule):
            sig = (
                "AtRule", node.lower_at_keyword,
                _css_serialize(node.prelude))
            if sig in rule_sigs:
                continue
            if node.lower_at_keyword == "import":
                if not allow_import:
                    continue
                out.append(node)
                continue
            if node.content is not None:
                children = _css_parse_contents(node.content)
                filtered = _css_filter_tree(
                    children, unsafe_ids, allow_import=allow_import,
                    declaration_sigs=declaration_sigs,
                    rule_sigs=rule_sigs,
                    comment_sigs=comment_sigs)
                meaningful = [child for child in filtered
                              if not isinstance(child, WhitespaceToken)]
                if not meaningful:
                    continue
                node.content = filtered
            out.append(node)
            continue
        if isinstance(node, QualifiedRule):
            sig = (
                "QualifiedRule", "",
                _css_serialize(node.prelude))
            if sig in rule_sigs:
                continue
            children = _css_parse_contents(node.content)
            filtered = _css_filter_tree(
                children, unsafe_ids, allow_import=allow_import,
                declaration_sigs=declaration_sigs,
                rule_sigs=rule_sigs, comment_sigs=comment_sigs)
            meaningful = [child for child in filtered
                          if not isinstance(
                              child, (WhitespaceToken, Comment))]
            if not meaningful:
                continue
            node.content = filtered
            out.append(node)
            continue
        if isinstance(node, WhitespaceToken):
            out.append(node)
            continue
        out.append(node)
    return out


def _css_normalize_inert_at_rules(nodes):
    """Drop @charset and stringify @namespace url(...) preludes.

    Works on top-level tinycss2 nodes; returns ``(nodes, changed)``.
    String-form ``@namespace "uri";`` is left untouched. Namespace URIs
    remain identifiers, not discovered resources.
    """
    out = []
    changed = False
    for node in nodes or ():
        if isinstance(node, AtRule) \
                and node.lower_at_keyword == "charset":
            changed = True
            continue
        if isinstance(node, AtRule) \
                and node.lower_at_keyword == "namespace":
            prelude = list(node.prelude or ())
            for index, token in enumerate(prelude):
                value = None
                if isinstance(token, URLToken):
                    value = token.value
                elif isinstance(token, FunctionBlock) \
                        and token.lower_name == "url":
                    value, _inner, _quote = _css_function_url_value(token)
                if value is None:
                    continue
                representation = (
                    '"' + serialize_string_value(str(value)) + '"')
                prelude[index] = StringToken(
                    0, 0, str(value), representation)
                node.prelude = prelude
                changed = True
                break
        out.append(node)
    return tuple(out), changed


def _safe_epub_css(css_text, *, member_paths=None, source_member=None,
                   allow_import=False, fragment_only=False) -> str:
    """Sanitized stylesheet built from tinycss2's parsed structure.

    A stylesheet with no finding is returned byte-identically. Otherwise
    unsafe declarations/rules/comments are dropped, safe siblings and
    ordering survive, and the result is serialized by tinycss2. A
    malformed tail is cut at the first unterminated construct; if no
    safe prefix remains the result is empty. ``@import`` survives only
    when explicitly allowed and its target resolves to a packaged
    member.
    """
    source = str(css_text or "")
    allow_local = member_paths is not None
    import_ok = bool(allow_import) and allow_local
    document = _css_parse(source)
    if document.malformed_at is not None \
            and _css_eof_truncation_offset(source) is not None:
        # An EOF-auto-closed string/comment/block can hide a URL from
        # the parser; truncate at the last complete construct. A pure
        # isolated ParseError inside an otherwise closed rule is
        # handled by filtering that node while safe siblings survive.
        source = _css_safe_prefix(source, document.malformed_at)
        if not source:
            return ""
        document = _css_parse(source)
    if not any(isinstance(node, (AtRule, QualifiedRule, Declaration))
               for node in document.children):
        return ""
    normalized, normalized_changed = _css_normalize_inert_at_rules(
        document.children)
    if normalized_changed:
        source = _css_serialize(
            [node for node in normalized
             if not isinstance(node, ParseError)])
        if not any(
                isinstance(node, (AtRule, QualifiedRule, Declaration))
                for node in normalized):
            return ""
        document = _css_parse(source)
    analysis = _css_policy_analyze(
        source, mode="stylesheet", member_paths=member_paths,
        source_member=source_member,
        allow_local_members=allow_local, allow_import=import_ok,
        fragment_only=fragment_only)
    if not analysis.findings:
        return source
    unsafe_ids = {id(finding.node) for finding in analysis.findings
                  if finding.node is not None}
    declaration_sigs, rule_sigs, comment_sigs = \
        _css_unsafe_signatures(analysis.findings)
    document = analysis.document
    filtered = _css_filter_tree(
        document.children, unsafe_ids, allow_import=import_ok,
        declaration_sigs=declaration_sigs, rule_sigs=rule_sigs,
        comment_sigs=comment_sigs)
    if not any(
            isinstance(node, (AtRule, QualifiedRule, Declaration))
            for node in filtered):
        return ""
    return _css_serialize(filtered)


def _safe_epub_style_css(css_text, *, member_paths=None,
                         source_member=None, allow_import=False) -> str:
    """Sanitize one XHTML ``<style>`` text (CDATA-aware, fail closed)."""
    source = _epub_unwrap_style_cdata(css_text)
    if _epub_style_markup_problem(source) is not None:
        return ""
    return _safe_epub_css(
        source, member_paths=member_paths, source_member=source_member,
        allow_import=allow_import)


def _epub_css_structural_problem(text):
    """Compatibility wrapper: first shared policy finding detail."""
    finding = _css_policy_problem(str(text or ""), mode="stylesheet")
    return finding.detail if finding is not None else None


def _css_url_candidates(text):
    """Compatibility wrapper: unique decoded reference values."""
    seen = set()
    values = []
    for ref in _css_discover_references(str(text or "")):
        if ref.value not in seen:
            seen.add(ref.value)
            values.append(ref.value)
    return values


def _epub_css_declaration_is_safe(declaration, available_stems=None,
                                  member_paths=None, source_member=None):
    """True when a declaration list has no finding and is not malformed."""
    finding = _css_policy_problem(
        str(declaration or ""), mode="declarations",
        available_stems=available_stems, member_paths=member_paths,
        source_member=source_member, allow_local_members=True)
    return finding is None


def _epub_sanitize_style_attribute(value, available_stems=None,
                                   member_paths=None, source_member=None,
                                   fragment_only=False):
    """Style attribute text with every unsafe declaration removed.

    tinycss2 parses the declaration list; unsafe declarations are
    dropped as whole nodes and the survivors are serialized by tinycss2
    and joined with ``"; "``. A malformed tail is truncated before the
    first unterminated construct.
    """
    source = str(value or "")
    document = _css_parse(source, declarations_only=True)
    if document.malformed_at is not None:
        prefix = _css_safe_prefix(source, document.malformed_at)
        if not prefix:
            # A declaration list cut at ";" still has a complete prefix.
            prefix = source[:document.malformed_at].rsplit(";", 1)[0]
            if prefix and ":" not in prefix.rsplit(";", 1)[-1]:
                prefix = prefix.rsplit(";", 1)[0]
        source = prefix
    if not source.strip():
        return ""
    analysis = _css_policy_analyze(
        source, mode="declarations", available_stems=available_stems,
        member_paths=member_paths, source_member=source_member,
        allow_local_members=True, fragment_only=fragment_only)
    unsafe_ids = {id(finding.node) for finding in analysis.findings
                  if finding.node is not None}
    kept = []
    for node in analysis.document.children:
        if not isinstance(node, Declaration):
            continue
        if id(node) in unsafe_ids:
            continue
        text = _css_serialize_node(node).strip()
        if text.endswith(";"):
            text = text[:-1].rstrip()
        if text:
            kept.append(text)
    return "; ".join(kept)


def _epub_rewrite_style_attribute(value, *, base_url, source_member,
                                  url_members, member_paths) -> str:
    """Member-aware rewrite/sanitize of one ``style`` attribute.

    First rewrites packaged references relative to ``source_member``,
    then returns the rewritten text unchanged when every declaration is
    already safe in the member context; otherwise it drops the unsafe
    declarations with :func:`_epub_sanitize_style_attribute` (same
    member context). A safe, ref-free value is returned byte-identical.
    """
    original = str(value or "")
    rewritten = _epub_rewrite_css_refs(
        original, base_url=base_url, source_member=source_member,
        url_members=url_members, declarations_only=True)
    if _epub_css_declaration_is_safe(
            rewritten, member_paths=member_paths,
            source_member=source_member):
        return rewritten
    return _epub_sanitize_style_attribute(
        rewritten, member_paths=member_paths,
        source_member=source_member)


def _epub_style_css_text(html_str, *, base_url="",
                         source_member="styles/0.css",
                         url_members=None, member_paths=None) -> str:
    """Sanitized CSS text of the ``<style>`` elements of a fragment.

    ``<link>`` elements are never a CSS source here (this slice fetches
    no stylesheet) and the fragment is only read, so the stored HTML
    stays byte-identical. The capture happens before
    ``sanitize_xhtml`` removes the ``<style>`` elements.

    With ``url_members``/``member_paths`` supplied, each body is first
    rewritten relative to ``source_member`` (book-relative) and then
    sanitized with the matching ``EPUB/``-prefixed member context, so
    packaged references survive. Default arguments reproduce the
    previous output byte-for-byte.
    """
    soup = BeautifulSoup(str(html_str or ""), "html.parser")
    context_member = None
    if member_paths is not None:
        context_member = str(source_member or "")
        if context_member.startswith("EPUB/"):
            context_member = context_member[len("EPUB/"):]
        context_member = "EPUB/" + context_member
    parts = []
    for tag in soup.find_all("style"):
        text = _epub_unwrap_style_cdata(tag.get_text())
        if url_members is not None:
            text = _epub_rewrite_css_refs(
                text, base_url=base_url, source_member=source_member,
                url_members=url_members)
        sanitized = _safe_epub_style_css(
            text, member_paths=member_paths,
            source_member=context_member)
        if sanitized.strip():
            parts.append(sanitized)
    return "\n".join(parts)


_EPUB_CSS_MEMBER_PREFIX = "styles/"
_EPUB_CSS_DIGEST_CHARS = 16


def _epub_style_css_blocks(html_str, *, base_url="",
                           source_member="styles/0.css",
                           url_members=None, member_paths=None) -> list:
    """Per-``<style>`` sanitized CSS with its own ``media`` value.

    Legacy stored HTML has no captured stylesheet-order metadata; this
    fallback keeps each inline block separate so a ``media="print"``
    condition is not folded into an unconditional combined sheet.
    """
    soup = BeautifulSoup(str(html_str or ""), "html.parser")
    context_member = None
    if member_paths is not None:
        context_member = str(source_member or "")
        if context_member.startswith("EPUB/"):
            context_member = context_member[len("EPUB/"):]
        context_member = "EPUB/" + context_member
    blocks = []
    for tag in soup.find_all("style"):
        text = _epub_unwrap_style_cdata(tag.get_text())
        if url_members is not None:
            text = _epub_rewrite_css_refs(
                text, base_url=base_url, source_member=source_member,
                url_members=url_members)
        sanitized = _safe_epub_style_css(
            text, member_paths=member_paths,
            source_member=context_member)
        if sanitized.strip():
            blocks.append({"css_text": sanitized,
                           "media": str(tag.get("media") or "")})
    return blocks


def _epub_css_digest(css_text) -> str:
    """Short content hash of a stylesheet (the dedup key)."""
    return hashlib.sha256(
        str(css_text or "").encode("utf-8")).hexdigest()[:_EPUB_CSS_DIGEST_CHARS]


def _epub_css_member_name(css_text) -> str:
    """``styles/<sha>.css`` member name for one stylesheet text.

    Content-addressed, so the same stylesheet carried by two posts is
    one ZIP member and one manifest entry (review12 §4).
    """
    return f"{_EPUB_CSS_MEMBER_PREFIX}{_epub_css_digest(css_text)}.css"


def _epub_packaged_css_member_name(css_text) -> str:
    """``styles/<sha256(css_text)>.css`` for one emitted stylesheet.

    The full 64-hex digest addresses the packaged bytes; for captured
    CSS that sanitizes without ref rewriting this equals the existing
    raw-SHA member name.
    """
    digest = hashlib.sha256(
        str(css_text or "").encode("utf-8")).hexdigest()
    return f"{_EPUB_CSS_MEMBER_PREFIX}{digest}.css"


def _epub_package_stylesheet(css_text, *, base_url, url_members,
                             member_paths) -> str:
    """Rewrite and sanitize one captured stylesheet for the book.

    References mapped in ``url_members`` become member-relative
    (``../images/...``/``../fonts/...``) and the shared #27 policy then
    runs in member context; unmapped references are dropped exactly as
    before. An empty result means nothing packageable survived.
    """
    rewritten = _epub_rewrite_css_refs(
        css_text, base_url=base_url, source_member="styles/0.css",
        url_members=url_members)
    return _safe_epub_css(
        rewritten, member_paths=member_paths,
        source_member="EPUB/styles/0.css")


# review12 #24 §4/M6: the font extensions a packaged member may carry
# (without their leading dot). Only the signatures
# _validate_resource_content recognises are accepted: an opaque
# ``bin`` would put an unidentifiable binary in the book, and ``eot``
# has no recognised signature at all.
_EPUB_FONT_MEMBER_EXTS = ("woff2", "woff", "otf", "ttf")
# #26: CSS-only images join the book only with a signature-backed
# extension; the packager never names an opaque binary.
_EPUB_IMAGE_MEMBER_EXTS = ("jpg", "png", "gif", "webp", "bmp", "svg", "avif")


def _epub_resource_member_name(resource_sha256, relative_path,
                               role=None):
    """EPUB-relative member name of one captured resource row.

    The stored, content-addressed name (``styles/<sha>.css`` /
    ``fonts/<sha>.<ext>``) is reused verbatim, but only when it is a
    plain relative name inside the book's own media directories AND
    its stem is the row's own SHA-256: a tampered row can then neither
    place a member outside ``styles/``/``fonts/`` nor name a file its
    bytes do not back. The default (``role=None``) keeps that
    stylesheet/font contract; ``role="image"`` accepts
    ``images/<sha>.<jpg|png|gif|webp|bmp>`` instead. Anything else is
    ``None``: the row is not packageable, and the caller counts it as
    unavailable instead of publishing it.
    """
    text = str(relative_path or "").strip()
    parts = text.split("/")
    sha = str(resource_sha256 or "").strip().lower()
    if len(parts) != 2:
        return None
    directory = parts[0]
    if role is None:
        if directory not in ("styles", "fonts"):
            return None
    elif role == _RESOURCE_ROLE_IMAGE:
        if directory != "images":
            return None
    else:
        return None
    stem, separator, ext = parts[1].rpartition(".")
    if not separator or stem != sha:
        return None
    if directory == "images":
        allowed = _EPUB_IMAGE_MEMBER_EXTS
    elif directory == "fonts":
        allowed = _EPUB_FONT_MEMBER_EXTS
    else:
        allowed = ("css",)
    return text if ext.lower() in allowed else None


def _epub_resource_media_path(store, role, relative_path):
    """Absolute path of one captured resource row's bytes.

    The role chooses the media directory (``epub-data/fonts/`` for a
    font, ``epub-data/images/`` for a CSS-only image,
    ``epub-data/styles/`` otherwise), because a stored
    ``relative_path`` is relative to it; a row that names the image
    media directory is still read from where its bytes live. Only the
    last path segment is used, so a stored name can never walk out of
    its own media directory.
    """
    rel = str(relative_path or "").strip()
    name = Path(rel).name
    prefix = rel.split("/", 1)[0] if "/" in rel else ""
    if prefix == "images" or role == _RESOURCE_ROLE_IMAGE:
        return store.media_dir / name
    if prefix == "fonts" or role == _RESOURCE_ROLE_FONT:
        return store.fonts_dir / name
    return store.styles_dir / name


def _read_epub_resource_bytes(path, expected_sha, role,
                              declared_mime=None):
    """``(data, mime)`` of one captured resource, else ``(None, why)``.

    Local bytes only (no network), verified three ways before the
    caller may package them: the file must be readable and within the
    per-role byte cap, its SHA-256 must equal the row's hash (a
    truncated or tampered file is not the captured stylesheet), and
    the bytes must pass ``_validate_resource_content`` (signature
    agreeing with the declared media type). Any failure returns
    ``(None, reason)`` so a build fails closed instead of embedding
    unverified bytes; on success the second element is the canonical
    media type for the ZIP manifest.
    """
    try:
        size = path.stat().st_size
    except OSError as e:
        return None, f"unreadable resource file: {e}"
    if size > _resource_byte_cap(role):
        return None, f"resource too large: {size} bytes"
    try:
        data = path.read_bytes()
    except OSError as e:
        return None, f"unreadable resource file: {e}"
    if expected_sha and hashlib.sha256(data).hexdigest() != \
            str(expected_sha).strip().lower():
        return None, "resource hash mismatch"
    ok, mime, error = _validate_resource_content(data, role, declared_mime)
    if not ok:
        return None, error
    return data, mime


def _epub_resource_catalog(store, posts) -> dict:
    """Read-only catalog of the resources packaged into one book.

    Returns {
      "resources": {sha256: {"role", "relative_path", "mime_type",
          "data", "packageable", "reason"}},
      "post_rows": {post_id: [row metadata in ordinal order]},
      "url_members": {_resource_url_key(url): member},
      "member_paths": {"EPUB/" + member, ...},
    }.

    Every downloaded row's bytes are read through
    :func:`_read_epub_resource_bytes` at most once per
    ``(role, sha256, relative_path)``; a content/cap failure becomes
    ``packageable=False`` with the reason the builder reports as
    unavailable. Nothing is fetched and the database is never written.
    A legacy store without resource rows yields empty maps and only
    the chapter/post-image members.
    """
    catalog = {"resources": {}, "post_rows": {},
               "url_members": {}, "member_paths": set()}
    cache = {}

    def remember(value, member):
        key = _resource_url_key(value)
        if key and member:
            catalog["url_members"].setdefault(key, member)

    def inspect(role, sha, rel, declared):
        cached = cache.get((role, sha, rel))
        if cached is not None:
            return cached
        member = _epub_resource_member_name(
            sha, rel,
            role if role == _RESOURCE_ROLE_IMAGE else None)
        if member is None:
            info = {"role": role, "relative_path": rel,
                    "mime_type": declared, "data": None,
                    "packageable": False,
                    "reason": "resource member name is not packageable"}
        else:
            data, detail = _read_epub_resource_bytes(
                _epub_resource_media_path(store, role, rel), sha, role,
                declared)
            if data is None:
                info = {"role": role, "relative_path": member,
                        "mime_type": declared, "data": None,
                        "packageable": False, "reason": detail}
            else:
                if role == _RESOURCE_ROLE_IMAGE:
                    book = _epub_book_image_member(
                        sha, member, data, detail)
                    if book is None:
                        info = {"role": role, "relative_path": member,
                                "mime_type": detail, "data": None,
                                "packageable": False,
                                "reason": "image is not packageable "
                                          "for EPUB"}
                    else:
                        member, data, detail = book
                        info = {"role": role,
                                "relative_path": member,
                                "mime_type": detail, "data": data,
                                "packageable": True, "reason": ""}
                else:
                    info = {"role": role, "relative_path": member,
                            "mime_type": detail, "data": data,
                            "packageable": True, "reason": ""}
        cache[(role, sha, rel)] = info
        return info

    for post in posts or []:
        post_id = str(post.get("id") or "")
        catalog["member_paths"].add(f"EPUB/{post_id}.xhtml")
        for img in post.get("images") or []:
            if img.get("status") != "downloaded":
                continue
            rel = img.get("relative_path")
            if not rel:
                continue
            raw_name = Path(str(rel)).name
            member = f"images/{raw_name}"
            declared = str(
                img.get("mime_type") or "").split(";")[0].strip().lower()
            if raw_name.lower().endswith(
                    (".svg", ".avif", ".bmp")) \
                    or declared in (
                        "image/svg+xml", "image/avif", "image/bmp",
                        "image/x-bmp"):
                try:
                    raw = (store.media_dir / raw_name).read_bytes()
                except OSError:
                    raw = b""
                book = _epub_book_image_member(
                    img.get("image_sha256") or "", rel, raw,
                    declared or img.get("mime_type") or "")
                if book is None:
                    continue
                member = book[0]
            catalog["member_paths"].add("EPUB/" + member)
            remember(img.get("source_url"), member)
        rows = []
        for res in post.get("resources") or []:
            role = _normalize_resource_role(res.get("role"))
            sha = res.get("resource_sha256")
            rel = res.get("relative_path")
            declared = res.get("mime_type") or res.get("pool_mime")
            row = {
                "ordinal": int(res.get("ordinal") or 0),
                "position": int(res.get("position")
                                or res.get("ordinal") or 0),
                "role": role, "sha256": sha,
                "relative_path": rel,
                "source_url": res.get("source_url") or "",
                "final_url": res.get("final_url") or "",
                "base_url": res.get("base_url") or "",
                "media": res.get("media") or "",
                "disabled": 1 if res.get("disabled") else 0,
                "rel": res.get("rel") or "",
                "alternate": 1 if res.get("alternate") else 0,
                "source_stylesheet": res.get("source_stylesheet") or "",
                "import_position": res.get("import_position"),
                "source_type": res.get("source_type") or "",
                "charset": res.get("charset") or "",
                "status": res.get("status"),
                "error": res.get("last_error") or "",
                "packageable": False, "reason": "",
            }
            if row["status"] == "downloaded" and sha and rel:
                info = inspect(role, str(sha), str(rel), declared)
                row["packageable"] = info["packageable"]
                row["reason"] = info["reason"]
                catalog["resources"].setdefault(str(sha), info)
                if info["packageable"] and role in (
                        _RESOURCE_ROLE_IMAGE, _RESOURCE_ROLE_FONT):
                    member = info["relative_path"]
                    catalog["member_paths"].add("EPUB/" + member)
                    remember(row["source_url"], member)
                    remember(row["final_url"], member)
            elif row["status"] == "downloaded":
                row["reason"] = "resource row has no stored media"
            rows.append(row)
        rows.sort(key=lambda row: (
            int(row.get("position") or 0), int(row["ordinal"])))
        catalog["post_rows"][post_id] = rows
    return catalog


# -------------------- EPUB resource capture (review12 #24 §2/§6) ----
# M4: Playwright response metadata plus ONE body drain. The event
# handler never awaits (page progress is never delayed): stylesheet/
# font/document metadata goes to ``responses``, image metadata to a
# separate bucket, and XHR noise never reaches the store. Bounds are
# per post and explicit: a response beyond a cap is recorded as
# "skipped" with the reason, and an unreadable body as
# "retryable_failed", so one bad resource never crashes a run and
# never silently disappears from the ledger.
MAX_CSS_PER_POST = 12
MAX_FONTS_PER_POST = 12
MAX_RESOURCES_PER_POST = 24
MAX_CSS_BYTES = 256 * 1024
MAX_FONT_BYTES = 1024 * 1024
MAX_RESOURCE_BYTES_PER_POST = 4 * 1024 * 1024
# #26: images referenced only from CSS are discovered at the drain
# point and bounded separately from the stylesheet/font caps.
MAX_CSS_IMAGES_PER_POST = 32
MAX_CSS_IMAGE_BYTES_PER_POST = 8 * 1024 * 1024
# Chromium buffers a whole body before Python sees it, so the caps
# bound what is KEPT; Content-Length is still honoured to skip early
# (documented residual, plan §9).
_RESOURCE_PORTS = frozenset({80, 443, 8080, 8443})
_RESOURCE_BODY_TIMEOUT_SECONDS = 30.0
_RESOURCE_CAPTURE_TYPES = frozenset(
    {"stylesheet", "font", "document"})
# Image responses are metadata-only at event time; the drain point
# reads a body only when discovered CSS references its URL.
_RESOURCE_IMAGE_TYPES = frozenset({"image"})
# Acquisition is browser-body only (plan §6 path A): a dropped body
# is repaired locally by retry_pending_epub_resources through the
# pinned downloader, while a skipped row is never fetched implicitly.
# Chromium's own egress policy (_chromium_egress_blocked) already
# vetted every request this collector sees.
_FONT_MIME_ALIASES = {
    ".woff2": frozenset({"font/woff2", "application/font-woff2"}),
    ".woff": frozenset({"font/woff", "application/font-woff"}),
    ".ttf": frozenset({"font/ttf", "application/x-font-ttf"}),
    ".otf": frozenset({"font/otf", "application/x-font-otf"}),
}


def _is_ip_literal_host(host) -> bool:
    """True for an IPv4/IPv6 literal (no DNS bypass attempt)."""
    text = str(host or "").strip().strip("[]")
    if not text:
        return False
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _resource_role_for_mime(mime, resource_type=""):
    """'stylesheet' / 'font' / None for one response's declared type.

    The declared Content-Type decides first (plan §2); Playwright's
    resource_type is the fallback for a response without a usable
    header. Anything else is not a styling resource and is not
    captured at all.
    """
    text = str(mime or "").split(";")[0].strip().lower()
    if text == "text/css":
        return _RESOURCE_ROLE_STYLESHEET
    if text.startswith("font/") or text in _FONT_MIME_EXT:
        return _RESOURCE_ROLE_FONT
    rtype = str(resource_type or "").lower()
    if rtype == "stylesheet":
        return _RESOURCE_ROLE_STYLESHEET
    if rtype == "font":
        return _RESOURCE_ROLE_FONT
    return None


def _resource_url_policy(url: str) -> str:
    """Reason string for a refused resource URL; '' means allowed.

    Capture-side half of the §6 policy (the packaging half is
    _classify_epub_image_ref and the CSS scanner, the refetch half is
    _validate_image_url): http/https only, no userinfo, no
    IP-literal host, no exotic port and no dotless/local name. A
    protocol-relative URL is refused rather than defaulted to https
    — it has no scheme, hence no verdict.
    """
    text = str(url or "").strip()
    if not text:
        return "empty resource url"
    try:
        parts = urlsplit(text)
    except ValueError as e:
        return f"unparseable resource url: {e}"
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return f"blocked resource URL scheme: {parts.scheme!r}"
    if parts.username or parts.password:
        return "userinfo in resource URL"
    host = parts.hostname
    if not host:
        return "resource URL without host"
    if _is_ip_literal_host(host):
        return f"IP-literal resource host refused: {host}"
    if host == "localhost" or host.endswith(".localhost"):
        return f"local resource host refused: {host}"
    if "." not in host:
        return f"dotless resource host refused: {host}"
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        return "invalid resource URL port"
    if port not in _RESOURCE_PORTS:
        return f"blocked resource URL port: {port}"
    return ""


def _css_markup_tag_at(text, start):
    """Whether ``text[start]`` opens an HTML/XML-like tag."""
    if start < 0 or start >= len(text) or text[start] != "<":
        return False
    pos = start + 1
    if pos >= len(text):
        return False
    if text[pos] in ("!", "?"):
        return text.find(">", pos + 1) >= 0
    if text[pos] == "/":
        pos += 1
    if pos >= len(text) or not text[pos].isalpha():
        return False
    pos += 1
    while pos < len(text) and (
            text[pos].isalnum() or text[pos] in "-:_"):
        pos += 1
    if pos >= len(text) or text[pos] not in " \t\r\n\f>/":
        return False
    # Fail closed: any later ``>`` makes this tag-like, even when
    # attribute quotes or an unquoted ``<`` confuse a naive parser.
    return text.find(">", pos) >= 0


def _css_markup_payload_problem(text):
    """HTML/XML markup outside CSS strings or comments, else ``None``.

    The scan skips strings and comments and only recognizes a tag-like
    ``<``; actual CSS parsing remains tinycss2's. This catches a login
    wall or an HTML error page persisted as a stylesheet without
    treating markup-like text inside a string value as active content.
    """
    source = str(text or "")
    index = 0
    size = len(source)
    while index < size:
        char = source[index]
        if source.startswith("<!--", index):
            index += 4
            continue
        if source.startswith("-->", index):
            index += 3
            continue
        if char == "/" and index + 1 < size and source[index + 1] == "*":
            end = source.find("*/", index + 2)
            if end < 0:
                return None
            index = end + 2
            continue
        if char in "\"'":
            quote = char
            index += 1
            while index < size:
                if source[index] == "\\":
                    index += 2
                    continue
                if source[index] == quote:
                    index += 1
                    break
                index += 1
            continue
        if char == "<" and _css_markup_tag_at(source, index):
            return "HTML or XML markup payload, not a stylesheet"
        index += 1
    return None


def _validate_resource_content(data, role, declared_mime=None):
    """(ok, canonical_mime, error) for captured resource bytes.

    Stylesheets must be text (no NUL byte, no leading HTML tag, which
    is what a login wall or an error page serves); fonts must match a
    known signature (wOFF/wOF2/OTTO/TTF/ttcf). The declared
    Content-Type must agree with the sniffed bytes in family, exactly
    like _validate_image_content.
    """
    if not data:
        return (False, None, "empty resource content")
    declared = str(declared_mime or "").split(";")[0].strip().lower()
    if role == _RESOURCE_ROLE_IMAGE:
        return _validate_image_content(data, declared_mime)
    if role == _RESOURCE_ROLE_FONT:
        ext = _sniff_font_ext(data)
        if ext is None:
            return (False, None, "unrecognized font signature")
        mime = _resource_mime_for_role(_RESOURCE_ROLE_FONT, data)
        if declared and declared not in _FONT_MIME_ALIASES.get(
                ext, frozenset({mime})):
            return (False, None,
                    f"declared mime {declared} does not match "
                    f"sniffed {mime}")
        return (True, mime, "")
    if b"\x00" in data:
        return (False, None, "binary payload, not a stylesheet")
    problem = _css_markup_payload_problem(
        data.decode("utf-8", "replace"))
    if problem is not None:
        return (False, None, problem)
    if declared and declared != "text/css":
        return (False, None,
                f"declared mime {declared} is not text/css")
    return (True, "text/css", "")


class _PageResourceCollector:
    """Synchronous metadata recorder for Playwright 'response' events.

    The handler keeps only cheap metadata and never awaits, so page
    progress is never delayed. Stylesheet/font metadata is recorded in
    ``responses``; image metadata is recorded separately in
    ``image_responses`` and its body is read only if discovered CSS
    references the URL. Bodies are read once, at the single drain
    point, by _drain_page_resources: Playwright keeps the body while
    the Response object is alive, and if it was already dropped body()
    raises and the row is recorded as retryable_failed (plan §9). The
    captured page HTML response is kept as ``document`` metadata only
    — its bytes are already ``page.content()`` — so it is never
    packaged or persisted as a resource.
    """

    def __init__(self):
        self.responses = []       # metadata dicts, in page-load order
        self.image_responses = []  # image metadata only, no body reads
        self.document = None      # metadata of the page's HTML response
        self.stylesheets = []     # document.styleSheets order metadata
        self.stylesheet_capture_error = None
        self._seen = set()    # ids of already recorded Response objects

    def on_response(self, response):
        # One Response event fires once, but a page that requests the
        # same URL twice can report the same object twice: never read
        # one response body twice.
        key = id(response)
        if key in self._seen:
            return
        meta = self._metadata(response)
        if meta is None:
            return
        self._seen.add(key)
        if meta.get("role") == _RESOURCE_ROLE_IMAGE:
            self.image_responses.append(meta)
            return
        self.responses.append(meta)
        if meta["resource_type"] == "document":
            self.document = meta

    @staticmethod
    def _metadata(response):
        request = getattr(response, "request", None)
        rtype = str(
            getattr(request, "resource_type", "") or "").lower()
        is_image = rtype in _RESOURCE_IMAGE_TYPES
        if not is_image and rtype not in _RESOURCE_CAPTURE_TYPES:
            return None
        source_url = str(getattr(request, "url", "") or "")
        final_url = str(getattr(response, "url", "") or source_url)
        headers = getattr(response, "headers", None) or {}
        declared = ""
        content_length = 0
        try:
            items = list(headers.items())
        except Exception:
            items = []
        for key, value in items:
            name = str(key).lower()
            if name == "content-type" and not declared:
                declared = str(value)
            elif name == "content-length" and not content_length:
                try:
                    content_length = int(str(value).strip())
                except (TypeError, ValueError):
                    content_length = 0
        redirects = 0
        node = getattr(response, "redirected_from", None)
        while node is not None and redirects <= MAX_IMAGE_REDIRECTS:
            redirects += 1
            node = getattr(node, "redirected_from", None)
        if is_image:
            # A declared text/css (or any other) type must never route
            # an image response into the stylesheet pool: the browser's
            # resource_type is authoritative for this metadata bucket.
            role = _RESOURCE_ROLE_IMAGE
        else:
            role = _resource_role_for_mime(declared, rtype)
        charset = ""
        for part in declared.split(";")[1:]:
            key, _sep, value = part.partition("=")
            if key.strip().lower() == "charset":
                charset = value.strip().strip("\"'")
                break
        return {"source_url": source_url, "final_url": final_url,
                "status": getattr(response, "status", None),
                "mime": declared, "charset": charset,
                "resource_type": rtype, "role": role,
                "content_length": content_length,
                "redirects": redirects, "response": response}


def _attach_page_resource_collector(page, collector) -> bool:
    """Attach the collector to a page's 'response' events.

    True when the handler was registered. A page without an event API
    (test fakes, other drivers) simply gets no capture: resource
    capture is best-effort and must never fail a post.
    """
    hook = getattr(page, "on", None)
    if not callable(hook):
        return False
    try:
        hook("response", collector.on_response)
    except Exception as e:
        logger.debug(f"Resource capture not attached: {e}")
        return False
    return True


def _css_image_record_stub(source_url, final_url):
    """Resource record shape for one CSS-discovered image (pre-ordinal)."""
    return {"ordinal": 0, "role": _RESOURCE_ROLE_IMAGE,
            "source_url": source_url, "final_url": final_url,
            "status": "skipped", "error": "", "attempts": 0,
            "kind": None, "next_retry_at": None, "consumers": "epub",
            "data": None, "sha256": None, "relative_path": None,
            "mime_type": None, "size_bytes": None}


_STYLESHEET_ORDER_JS = r"""
() => {
  const out = [];
  const walk = (sheet, parentHref, importPosition, depth) => {
    if (!sheet || depth > 8) return;
    const owner = sheet.ownerNode || null;
    const tag = owner && owner.tagName ? owner.tagName.toUpperCase() : "";
    const href = sheet.href || "";
    const text = tag === "STYLE" ? (owner.textContent || "") : "";
    const rel = owner && owner.getAttribute
      ? (owner.getAttribute("rel") || "") : "";
    const title = owner && owner.getAttribute
      ? (owner.getAttribute("title") || "") : "";
    const media = sheet.media && sheet.media.mediaText
      ? sheet.media.mediaText : "";
    out.push({
      href: href,
      text: text,
      type: parentHref ? "import" : (tag === "STYLE" ? "style" : "link"),
      media: media,
      disabled: !!sheet.disabled,
      rel: rel,
      title: title,
      parentHref: parentHref || "",
      importPosition: importPosition,
      position: out.length,
      depth: depth
    });
    try {
      const rules = sheet.cssRules || [];
      for (let i = 0; i < rules.length; i++) {
        const rule = rules[i];
        if (rule.styleSheet) {
          walk(rule.styleSheet, href || parentHref, i, depth + 1);
        }
      }
    } catch (e) { /* cross-origin CSSOM restriction */ }
  };
  const sheets = document.styleSheets || [];
  for (let i = 0; i < sheets.length; i++) {
    walk(sheets[i], "", i, 0);
  }
  return out;
}
"""


async def _capture_document_stylesheets(page):
    """Capture document.styleSheets order/applicability metadata.

    Returns a list of dicts (or None when the page cannot be
    evaluated). Response bodies are still captured independently by the
    response collector: cross-origin CSSOM access may throw, but the
    network response is unaffected. Dynamic stylesheets are represented
    by the loaded document state, not the original HTML.
    """
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return None
    try:
        data = await evaluate(_STYLESHEET_ORDER_JS)
    except Exception as e:
        logger.debug(f"document.styleSheets capture failed: {e}")
        return None
    if not isinstance(data, (list, tuple)):
        return None
    out = []
    for index, entry in enumerate(data):
        if not isinstance(entry, dict):
            continue
        try:
            position = int(entry.get("position", index))
        except (TypeError, ValueError):
            position = index
        try:
            import_position = int(entry.get("importPosition", 0))
        except (TypeError, ValueError):
            import_position = 0
        out.append({
            "href": str(entry.get("href") or ""),
            "text": str(entry.get("text") or ""),
            "source_type": str(entry.get("type") or "link"),
            "media": str(entry.get("media") or ""),
            "disabled": bool(entry.get("disabled")),
            "rel": str(entry.get("rel") or ""),
            "title": str(entry.get("title") or ""),
            "parent_href": str(entry.get("parentHref") or ""),
            "import_position": import_position,
            "position": position,
        })
    return out


def _apply_stylesheet_metadata(records, stylesheets, page_url=""):
    """Reorder/annotate captured records by document stylesheet order.

    ``stylesheets`` is the ``document.styleSheets`` metadata (or None
    when unavailable). An inline ``<style>`` body becomes a stylesheet
    resource association with its own media/position; captured
    ``@import`` targets are attached to their importing stylesheet so
    the builder can keep the import instead of appending a second
    top-level sheet. Without metadata the historical response-order
    list is returned untouched.
    """
    if not stylesheets:
        return records
    by_url = {}
    for record in records:
        if record.get("role") != _RESOURCE_ROLE_STYLESHEET:
            continue
        for value in (record.get("source_url"), record.get("final_url")):
            key = _resource_url_key(value)
            if key:
                by_url.setdefault(key, record)
    ordered = []
    placed = set()
    for index, meta in enumerate(stylesheets):
        href = meta.get("href") or ""
        record = by_url.get(_resource_url_key(href)) if href else None
        if record is None and not href and meta.get("text"):
            data = str(meta.get("text") or "").encode("utf-8")
            if not data.strip():
                continue
            record = {
                "ordinal": 0, "role": _RESOURCE_ROLE_STYLESHEET,
                "source_url": f"inline:{page_url}#{index}",
                "final_url": "", "status": "downloaded",
                "error": "", "attempts": 0, "kind": None,
                "next_retry_at": None, "consumers": "epub",
                "data": data, "sha256": hashlib.sha256(data).hexdigest(),
                "relative_path": None, "mime_type": "text/css",
                "size_bytes": len(data),
            }
        if record is None:
            continue
        key = id(record)
        if key in placed:
            continue
        placed.add(key)
        record["position"] = int(meta.get("position") or index)
        record["media"] = meta.get("media") or ""
        record["disabled"] = 1 if meta.get("disabled") else 0
        record["rel"] = meta.get("rel") or ""
        record["alternate"] = 1 if "alternate" in (
            record["rel"] or "").lower().split() else 0
        record["source_type"] = meta.get("source_type") or "link"
        record["base_url"] = record.get("final_url") \
            or record.get("source_url") or page_url
        parent_href = meta.get("parent_href") or ""
        if parent_href:
            parent = by_url.get(_resource_url_key(parent_href))
            if parent is not None and id(parent) not in placed:
                # The parent is emitted first by document order; this
                # import relation is kept for packaging/validation.
                record["source_stylesheet"] = parent.get("source_url") or ""
            else:
                record["source_stylesheet"] = parent_href
            record["import_position"] = int(
                meta.get("import_position") or 0)
        ordered.append(record)
    # Metadata may omit cross-origin imports or resources with no
    # stylesheet entry. Keep them, in response order, after the
    # document-ordered stylesheets.
    for record in records:
        if id(record) in placed:
            continue
        if record.get("role") == _RESOURCE_ROLE_STYLESHEET:
            record.setdefault("position", int(record.get("ordinal") or 0))
            record.setdefault("base_url", record.get("final_url")
                              or record.get("source_url") or page_url)
        ordered.append(record)
    # Derive missing @import relations from captured CSS itself. This
    # covers CSSOM-restricted cross-origin sheets while never fetching.
    css_by_url = {}
    for record in ordered:
        if record.get("role") != _RESOURCE_ROLE_STYLESHEET:
            continue
        for value in (record.get("source_url"), record.get("final_url")):
            key = _resource_url_key(value)
            if key:
                css_by_url.setdefault(key, record)
    for record in ordered:
        if record.get("role") != _RESOURCE_ROLE_STYLESHEET:
            continue
        if record.get("source_stylesheet"):
            continue
        if record.get("status") != "downloaded" \
                or record.get("data") is None:
            continue
        base = record.get("base_url") or record.get("final_url") \
            or record.get("source_url") or ""
        try:
            decoded, _encoding = _css_decode_resource_bytes(
                record["data"], record.get("charset"))
            refs = _css_discover_references(decoded, base)
        except Exception:
            continue
        import_index = 0
        for ref in refs:
            if ref.kind != "import":
                continue
            child = css_by_url.get(
                _resource_url_key(ref.resolved_url))
            if child is None or child is record:
                continue
            child.setdefault("source_stylesheet",
                             record.get("source_url") or "")
            child.setdefault("base_url", child.get("final_url")
                             or child.get("source_url") or base)
            child.setdefault("import_position", import_index)
            import_index += 1
    # Disabled stylesheets stay stored but are not applied by the book.
    for record in ordered:
        if record.get("role") == _RESOURCE_ROLE_STYLESHEET:
            record.setdefault("disabled", 0)
            record.setdefault("alternate", 0)
    return ordered


def _styling_fingerprint(records, stylesheets=None):
    """Deterministic fingerprint of the captured styling state.

    Includes stylesheet content/order/media/import structure and every
    resource association/dependency (role, URLs, base URL, position,
    import relationship, status and binary content hash). Attempts,
    errors/backoff and capture timestamps are operational metadata and
    are excluded unless they change the packaged bytes (status changes
    which bytes are available and is included).
    """
    rows = []
    for record in records or []:
        rows.append({
            "role": record.get("role") or "",
            "source_url": _resource_url_key(record.get("source_url")),
            "final_url": _resource_url_key(record.get("final_url")),
            "base_url": _resource_url_key(record.get("base_url")),
            "sha256": record.get("sha256")
            or record.get("resource_sha256") or "",
            "status": record.get("status") or "",
            "position": int(record.get("position")
                            or record.get("ordinal") or 0),
            "media": record.get("media") or "",
            "disabled": 1 if record.get("disabled") else 0,
            "rel": record.get("rel") or "",
            "alternate": 1 if record.get("alternate") else 0,
            "source_stylesheet": record.get("source_stylesheet") or "",
            "import_position": record.get("import_position"),
            "source_type": record.get("source_type") or "",
            "charset": record.get("charset") or "",
            "mime_type": record.get("mime_type") or "",
            "size_bytes": record.get("size_bytes"),
        })
    meta = []
    for sheet in stylesheets or ():
        meta.append({
            "href": _resource_url_key(sheet.get("href")),
            "type": sheet.get("source_type") or "",
            "media": sheet.get("media") or "",
            "disabled": 1 if sheet.get("disabled") else 0,
            "rel": sheet.get("rel") or "",
            "alternate": 1 if "alternate" in (
                sheet.get("rel") or "").lower().split() else 0,
            "position": int(sheet.get("position") or 0),
            "parent_href": _resource_url_key(
                sheet.get("parent_href")),
            "import_position": int(
                sheet.get("import_position") or 0),
        })
    payload = json.dumps(
        {"resources": rows, "stylesheets": meta},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _drain_css_image_records(collector, records, page_url,
                                   html_text):
    """role='image' records for CSS refs of captured/inline sources.

    ``records`` are the already-drained stylesheet/font rows, so a
    stylesheet body and its final URL are the base for its references.
    Captured ``@import`` bodies are followed locally (never fetched);
    an unobserved reference is ``skipped`` and never fetched, a dropped
    body is ``retryable_failed`` with the image backoff, and rows
    dedupe by resolved URL while identical bytes across URLs share a
    hash. Bodies are read at most once per referenced response.
    """
    css_seeds = []
    css_by_url = {}
    for record in records:
        if record.get("role") != _RESOURCE_ROLE_STYLESHEET:
            continue
        if record.get("status") != "downloaded" \
                or record.get("data") is None:
            continue
        source_url = record.get("source_url") or ""
        final_url = record.get("final_url") or source_url
        base_url = final_url or source_url
        if not base_url:
            continue
        css_text, _encoding = _css_decode_resource_bytes(
            record["data"], record.get("charset"))
        seed = {
            "key": f"css:{record.get('sha256')}:"
                   f"{_resource_url_key(base_url)}",
            "css_text": css_text,
            "base_url": base_url,
            "declarations_only": False,
        }
        css_seeds.append(seed)
        url_key = _resource_url_key(base_url)
        if url_key:
            css_by_url.setdefault(url_key, seed)
    css_seeds.extend(_epub_html_css_sources(html_text, page_url))
    sources = _css_expand_import_sources(css_seeds, css_by_url)

    captured_keys = set()
    for record in records:
        if record.get("role") not in (
                _RESOURCE_ROLE_STYLESHEET, _RESOURCE_ROLE_FONT):
            continue
        for url in (record.get("source_url"),
                    record.get("final_url")):
            url_key = _resource_url_key(url)
            if url_key:
                captured_keys.add(url_key)
    image_by_key = {}
    for meta in list(getattr(collector, "image_responses", None) or []):
        for url in (meta.get("source_url"), meta.get("final_url")):
            url_key = _resource_url_key(url)
            if url_key:
                image_by_key.setdefault(url_key, meta)

    out = []
    seen_keys = set()
    counted_shas = set()
    total_bytes = 0
    body_cache = {}
    for source in sources:
        try:
            refs = _css_discover_references(
                source["css_text"], source["base_url"],
                declarations_only=source["declarations_only"])
        except Exception:
            continue
        for ref in refs:
            if ref.kind == "import" or not ref.resolved_url:
                continue
            key = _resource_url_key(ref.resolved_url)
            if not key:
                # A real CSS ref that is not an http(s) URL after
                # resolution is never fetched: record it and move on.
                if ref.resolved_url in seen_keys:
                    continue
                seen_keys.add(ref.resolved_url)
            else:
                if key in captured_keys or key in seen_keys:
                    continue
                seen_keys.add(key)
            if len(out) >= MAX_CSS_IMAGES_PER_POST:
                # Bound the ledger too, not just the downloaded
                # bytes: one final skipped row marks the cap and no
                # further CSS ref can create a row.
                record = _css_image_record_stub(
                    ref.resolved_url, ref.resolved_url)
                record["error"] = "per-post image count cap reached"
                out.append(record)
                return out
            if not key:
                record = _css_image_record_stub(
                    ref.resolved_url, ref.resolved_url)
                record["error"] = (
                    _resource_url_policy(ref.resolved_url)
                    or "unsupported image url")
                out.append(record)
                continue
            meta = image_by_key.get(key)
            if meta is None:
                record = _css_image_record_stub(
                    ref.resolved_url, ref.resolved_url)
                record["error"] = (
                    "image response not observed in capture "
                    "(not fetched)")
                out.append(record)
                continue
            record = _css_image_record_stub(
                meta.get("source_url") or ref.resolved_url,
                meta.get("final_url") or "")
            final_url = record["final_url"]
            if not final_url:
                record["error"] = "response has no final url"
                out.append(record)
                continue
            reason = _resource_url_policy(final_url)
            if reason:
                record["error"] = reason
                out.append(record)
                continue
            if meta.get("redirects", 0) > MAX_IMAGE_REDIRECTS:
                record["error"] = (
                    f"too many redirects (> {MAX_IMAGE_REDIRECTS})")
                out.append(record)
                continue
            if meta.get("status") != 200:
                record["error"] = f"HTTP status {meta.get('status')}"
                out.append(record)
                continue
            if meta.get("content_length") \
                    and meta["content_length"] > MAX_IMAGE_BYTES:
                record["error"] = (
                    f"image too large (> {MAX_IMAGE_BYTES} bytes)")
                out.append(record)
                continue
            response = meta.get("response")
            if response is None:
                record["error"] = "response object no longer available"
                out.append(record)
                continue
            cache_key = id(response)
            if cache_key not in body_cache:
                try:
                    body_cache[cache_key] = (
                        await asyncio.wait_for(
                            response.body(),
                            timeout=_RESOURCE_BODY_TIMEOUT_SECONDS),
                        None)
                except Exception as e:
                    body_cache[cache_key] = (None, e)
            data, body_error = body_cache[cache_key]
            if body_error is not None:
                record["status"] = "retryable_failed"
                record["error"] = (
                    f"response body unreadable: {body_error}")
                kind, nxt = _image_kind_and_retry(
                    "retryable_failed", str(body_error), 0)
                record["kind"] = kind
                record["next_retry_at"] = nxt
                out.append(record)
                continue
            if not isinstance(data, (bytes, bytearray)):
                record["status"] = "retryable_failed"
                record["error"] = "response body is not bytes"
                kind, nxt = _image_kind_and_retry(
                    "retryable_failed", record["error"], 0)
                record["kind"] = kind
                record["next_retry_at"] = nxt
                out.append(record)
                continue
            data = bytes(data)
            if len(data) > MAX_IMAGE_BYTES:
                record["error"] = (
                    f"image too large (> {MAX_IMAGE_BYTES} bytes)")
                out.append(record)
                continue
            ok, mime, error = _validate_image_content(
                data, meta.get("mime"))
            if not ok:
                record["error"] = error
                out.append(record)
                continue
            sha = hashlib.sha256(data).hexdigest()
            if sha not in counted_shas:
                if total_bytes + len(data) \
                        > MAX_CSS_IMAGE_BYTES_PER_POST:
                    record["error"] = (
                        "per-post CSS image byte cap reached")
                    out.append(record)
                    continue
                counted_shas.add(sha)
                total_bytes += len(data)
            record.update({"status": "downloaded", "data": data,
                           "sha256": sha, "mime_type": mime,
                           "size_bytes": len(data), "error": ""})
            out.append(record)
    return out


async def _drain_page_resources(collector, page_url="", html_text="",
                                stylesheets=None):
    """resource_records for one captured page (the single drain point).

    Reads one body per recorded response. Stylesheet records are
    reordered by captured document order when ``stylesheets`` metadata
    is supplied (network completion order is only the fallback), and
    returns records shaped like the post_images records (ordinal /
    source_url / final_url / sha256 / relative_path / status / data /
    error / attempts / mime / size / kind / consumers) so
    upsert_post can store their bytes through the same
    media-before-transaction rule. Dedup is by content hash: the
    first capture of a hash keeps its ordinal and a later identical
    response adds no row. A response the policy refuses, a cap
    rejects, a non-200 status or a bad content type becomes a
    'skipped' row carrying the reason; an unreadable body becomes
    'retryable_failed'. After the stylesheet/font rows, image
    references discovered in the captured CSS, its captured
    ``@import``s and the ``html_text`` inline ``<style>``/``style``
    sources become role='image' rows, in discovery order. A missing
    post_resources table makes every persistence path a no-op, so a
    legacy store simply keeps no resources.
    """
    if stylesheets is None:
        stylesheets = getattr(collector, "stylesheets", None)
    records = []
    seen_urls = set()
    css_count = 0
    font_count = 0
    total_bytes = 0
    for meta in list(getattr(collector, "responses", None) or []):
        role = meta.get("role")
        if role is None:
            continue  # document metadata only: nothing to package
        is_css = role == _RESOURCE_ROLE_STYLESHEET
        cap = MAX_CSS_BYTES if is_css else MAX_FONT_BYTES
        source_url = meta.get("source_url") or ""
        final_url = meta.get("final_url") or ""
        record = {"ordinal": 0, "role": role, "source_url": source_url,
                  "final_url": final_url, "status": "skipped",
                  "error": "", "attempts": 0, "kind": None,
                  "next_retry_at": None, "consumers": "epub",
                  "data": None, "sha256": None, "relative_path": None,
                  "mime_type": None, "size_bytes": None,
                  "charset": meta.get("charset") or ""}

        def _skip(reason):
            record["error"] = str(reason)
            records.append(record)

        if not final_url:
            _skip("response has no final url")
            continue
        reason = _resource_url_policy(final_url)
        if reason:
            _skip(reason)
            continue
        if meta.get("redirects", 0) > MAX_IMAGE_REDIRECTS:
            _skip(f"too many redirects (> {MAX_IMAGE_REDIRECTS})")
            continue
        if meta.get("status") != 200:
            _skip(f"HTTP status {meta.get('status')}")
            continue
        count = css_count if is_css else font_count
        if count >= (MAX_CSS_PER_POST if is_css else MAX_FONTS_PER_POST):
            _skip(f"per-post {role} count cap reached")
            continue
        if (css_count + font_count) >= MAX_RESOURCES_PER_POST:
            _skip("per-post resource count cap reached")
            continue
        if meta.get("content_length") and meta["content_length"] > cap:
            _skip(f"{role} too large (> {cap} bytes)")
            continue
        response = meta.get("response")
        if response is None:
            _skip("response object no longer available")
            continue
        try:
            data = await asyncio.wait_for(
                response.body(),
                timeout=_RESOURCE_BODY_TIMEOUT_SECONDS)
        except Exception as e:
            # Playwright raises when the body was already dropped;
            # a failed read is retryable, never a crash (plan §9).
            record["status"] = "retryable_failed"
            record["error"] = f"response body unreadable: {e}"
            records.append(record)
            continue
        if not isinstance(data, (bytes, bytearray)):
            record["status"] = "retryable_failed"
            record["error"] = "response body is not bytes"
            records.append(record)
            continue
        data = bytes(data)
        if len(data) > cap:
            _skip(f"{role} too large (> {cap} bytes)")
            continue
        ok, mime, error = _validate_resource_content(
            data, role, meta.get("mime"))
        if not ok:
            _skip(error)
            continue
        if total_bytes + len(data) > MAX_RESOURCE_BYTES_PER_POST:
            _skip(f"per-post resource byte cap reached "
                  f"(> {MAX_RESOURCE_BYTES_PER_POST} bytes)")
            continue
        sha = hashlib.sha256(data).hexdigest()
        # Blob dedup happens in resources (PK sha256); associations must
        # keep every source URL. Only a duplicate *usage* (same final
        # URL) is skipped here, never identical bytes from another URL.
        usage_key = ((_resource_url_key(final_url)
                      or _resource_url_key(source_url)
                      or f"url:{final_url or source_url}"), sha)
        if usage_key in seen_urls:
            continue
        seen_urls.add(usage_key)
        total_bytes += len(data)
        if is_css:
            css_count += 1
        else:
            font_count += 1
        record.update({"status": "downloaded", "data": data,
                       "sha256": sha, "mime_type": mime,
                       "size_bytes": len(data), "error": ""})
        records.append(record)
    records = _apply_stylesheet_metadata(
        records, stylesheets, page_url)
    records.extend(await _drain_css_image_records(
        collector, records, page_url, html_text))
    for index, record in enumerate(records, start=1):
        record["ordinal"] = index
        if record.get("role") == _RESOURCE_ROLE_STYLESHEET:
            record.setdefault("position", index)
            record.setdefault("base_url", record.get("final_url")
                              or record.get("source_url") or page_url)
        else:
            record.setdefault("position", index)
    if page_url and any(r["status"] != "downloaded" for r in records):
        logger.debug(
            f"EPUB resource capture for {page_url}: "
            f"{sum(1 for r in records if r['status'] == 'downloaded')}"
            " captured, "
            f"{sum(1 for r in records if r['status'] != 'downloaded')}"
            " skipped/failed")
    return records


# Issue #28: one URL/attribute policy shared by the validator and the
# builder neutralizer. Every URL-bearing attribute is classified with
# the same primitives, so a value the reader refuses is also a value
# the writer cannot leave behind.
_EPUB_URL_ATTRIBUTES = frozenset({
    "action", "archive", "background", "cite", "classid", "codebase",
    "data", "dynsrc", "formaction", "href", "icon", "longdesc",
    "lowsrc", "manifest", "ping", "poster", "profile", "src",
    "srcset", "usemap", "xlink:href",
})
_EPUB_ALWAYS_ACTIVE_URL_ATTRIBUTES = frozenset({
    "action", "formaction", "manifest", "ping",
})
_EPUB_SVG_PRESENTATION_ATTRIBUTES = frozenset({
    "clip-path", "color-profile", "cursor", "fill", "filter",
    "marker-end", "marker-mid", "marker-start", "mask", "stroke",
})
_EPUB_SMIL_TARGET_TAGS = frozenset({"animate", "set"})
_EPUB_ACTIVE_LINK_RELS = frozenset({
    "preload", "prefetch", "preconnect", "dns-prefetch",
    "modulepreload", "prerender", "import",
})
_EPUB_MAX_SRCDOC_DEPTH = 3
_EPUB_MAX_SCAN_NODES = 200_000


def _epub_local_name(name) -> str:
    """Lowercase local part of an element/attribute name."""
    return str(name or "").lower().rsplit(":", 1)[-1]


def _epub_url_text(value) -> str:
    """Normalized URL text: list values join, breaks removed, edges cut."""
    if isinstance(value, (list, tuple)):
        text = " ".join(str(part) for part in value)
    else:
        text = str(value or "")
    for char in ("\t", "\n", "\r"):
        text = text.replace(char, "")
    return text.strip(
        "".join(chr(code) for code in range(0x21)) + "\x7f")


def _epub_url_has_control(value) -> bool:
    """True when a raw attribute value carries ASCII control characters."""
    if isinstance(value, (list, tuple)):
        text = " ".join(str(part) for part in value)
    else:
        text = str(value or "")
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in text)


def _epub_href_is_safe(value) -> bool:
    """Scheme safety of a hyperlink (``a href``).

    Only empty, fragments, relative paths, protocol-relative
    ``//host/path`` and http/https/mailto links may stay: every other
    scheme is refused because such a link is either unfollowable in an
    offline book or active. Ordinary external hyperlinks (a documented
    limit, §9) are *not* a failure, unlike a resource reference.
    """
    if _epub_url_has_control(value):
        return False
    text = _epub_url_text(value)
    if not text or text.startswith("#"):
        return True
    if "\\" in text:
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme:
        return scheme in _EPUB_A_HREF_SAFE_SCHEMES
    return True


def _epub_attribute_policy_problem(name, element, attr, value, *,
                                   available_stems=None, member_paths=None,
                                   source_member=None):
    """First problem with one URL-bearing attribute, or ``None``.

    The element is inspected but never mutated. ``href`` on ``a`` /
    ``area`` follows hyperlink policy; every other URL attribute is a
    resource reference. ``srcset`` is checked candidate by candidate,
    so one unsafe candidate refuses the whole attribute.
    """
    attr_name = str(attr or "").lower()
    local_attr = attr_name.rsplit(":", 1)[-1]
    display = _epub_url_text(value)
    element_name = _epub_local_name(getattr(element, "name", ""))
    if attr_name == "xml:base":
        return f"{name}: xml:base is not allowed"
    if local_attr in _EPUB_ALWAYS_ACTIVE_URL_ATTRIBUTES:
        return f"{name}: active {local_attr} attribute is not allowed"
    if _epub_url_has_control(value):
        return (f"{name}: unsafe {attr_name} attribute "
                f"(control characters): {value!r}")
    if local_attr == "usemap":
        if not (display.startswith("#") and len(display) > 1
                and not any(char.isspace() for char in display)):
            return f"{name}: unsupported usemap value: {value!r}"
        return None
    if local_attr == "href" and element_name in ("a", "area"):
        if not _epub_href_is_safe(value):
            return (f"{name}: unsupported href scheme in "
                    f"<{element_name}>: {value!r}")
        return None
    if local_attr not in _EPUB_URL_ATTRIBUTES:
        return None
    if local_attr == "srcset":
        for candidate in _epub_srcset_values(value):
            cls = _classify_epub_image_ref(
                candidate, available_stems, member_paths, source_member)
            if cls not in _EPUB_IMAGE_REF_SAFE_CLASSES:
                return (f"{name}: unsafe srcset reference ({cls}): "
                        f"{candidate!r}")
        return None
    cls = _classify_epub_image_ref(
        display, available_stems, member_paths, source_member)
    if cls in _EPUB_IMAGE_REF_SAFE_CLASSES:
        return None
    return (f"{name}: unsafe {attr_name} reference ({cls}): "
            f"{value!r}")


def _epub_css_value_problem(name, element, attr, value,
                            member_paths=None, source_member=None):
    """First CSS-policy problem in an SVG presentation attribute."""
    text = _epub_url_text(value)
    finding = _css_policy_problem(
        "x:" + text, mode="declarations", member_paths=member_paths,
        source_member=source_member,
        allow_local_members=member_paths is not None,
        allow_import=False)
    if finding is None:
        return None
    attr_name = _epub_local_name(attr)
    if finding.code in ("unsafe-reference", "forbidden-import"):
        cls = finding.ref_class or finding.code
        return (f"{name}: unsafe css SVG {attr_name} value ({cls}): "
                f"{value!r}")
    return (f"{name}: unsafe css SVG {attr_name} value: "
            f"{finding.detail}")


_EPUB_PI_HREF_RE = re.compile(
    r"""href\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)


def _epub_pi_problem(name, text, member_paths) -> str | None:
    """Reject XML stylesheet/model PIs that do not target a member."""
    lowered = str(text or "").strip().lower()
    if lowered.startswith("xml-stylesheet"):
        label = "xml-stylesheet"
    elif lowered.startswith("xml-model"):
        label = "xml-model"
    else:
        return None
    match = _EPUB_PI_HREF_RE.search(str(text or ""))
    href = (match.group(1) or match.group(2)) if match else ""
    target = _epub_zip_member_for_path(href, member_paths, name)
    if target is None or (label == "xml-stylesheet"
                          and not target.lower().endswith(".css")):
        return (f"{name}: active {label} processing instruction "
                "is not allowed")
    return None


def _epub_doctype_problem(text) -> bool:
    """Whether a DOCTYPE can pull external content or define entities.

    Plain HTML5 doctypes and the standard W3C XHTML/HTML DTD external
    identifiers stay accepted; a SYSTEM identifier, an internal subset
    or an unknown PUBLIC pair is fail-closed.
    """
    raw = str(text or "")
    lowered = raw.lower()
    if "[" in raw:
        return True
    if "public" not in lowered:
        return "system" in lowered
    quoted = re.findall(r'"([^"]*)"|\'([^\']*)\'', raw)
    ids = [first or second for first, second in quoted]
    if len(ids) < 2:
        return True
    public_id = ids[0].strip().lower()
    system_id = ids[1].strip().lower()
    known = public_id.startswith(
        ("-//w3c//dtd ", "-//w3c//entities "))
    w3c = system_id.startswith(
        ("http://www.w3.org/", "https://www.w3.org/"))
    return not (known and w3c)


def _epub_smil_values(tag) -> list:
    """Values a SMIL animate/set can write to its target attribute."""
    values = []
    for attr in list(tag.attrs):
        local = str(attr).lower().rsplit(":", 1)[-1]
        if local in ("to", "from", "by"):
            values.append(tag.get(attr))
        elif local == "values":
            raw = _epub_url_text(tag.get(attr))
            values.extend(part.strip() for part in raw.split(";")
                          if part.strip())
    return values


def _epub_smil_problem(name, tag, member_paths, embedded_stems,
                       source_member) -> str | None:
    """Reject SVG SMIL that retargets a URL, paint or script attribute.

    Benign animation (numeric/geometry targets) stays allowed; only an
    ``animate``/``set`` writing a URL-bearing, CSS paint or ``on*``
    attribute is active content the static policy cannot prove safe.
    """
    target = ""
    for attr in list(tag.attrs):
        local = str(attr).lower().rsplit(":", 1)[-1]
        if local == "attributename":
            target = _epub_url_text(tag.get(attr)).lower()
            break
    target = target.rsplit(":", 1)[-1]
    if not target:
        return None
    if target.startswith("on"):
        return (f"{name}: active SMIL event handler retarget "
                "is not allowed")
    for value in _epub_smil_values(tag):
        if target in _EPUB_URL_ATTRIBUTES:
            problem = _epub_attribute_policy_problem(
                name, tag, target, value,
                available_stems=embedded_stems,
                member_paths=member_paths,
                source_member=source_member)
            if problem is not None:
                return problem
        elif target in _EPUB_SVG_PRESENTATION_ATTRIBUTES:
            problem = _epub_css_value_problem(
                name, tag, target, value, member_paths, source_member)
            if problem is not None:
                return problem
        elif target == "style":
            problem = _epub_css_reference_problem(
                name, _epub_url_text(value), member_paths,
                source_member, "style attribute")
            if problem is not None:
                return problem
    return None


def _epub_scan_nested_document(name, text, member_paths, embedded_stems,
                               depth, budget, manifest_paths=None):
    """Scan the HTML carried by a ``srcdoc`` attribute recursively."""
    return _epub_scan_member(
        f"{name} (srcdoc)", text, member_paths, embedded_stems,
        depth=depth + 1, budget=budget,
        manifest_paths=manifest_paths)


def _epub_scan_member(name, text, member_paths, embedded_stems, *,
                      depth=0, budget=None, manifest_paths=None) -> str | None:
    """First unsafe construct in one XHTML/HTML/SVG member, or ``None``.

    Parsing failures, nested-document depth, the shared node budget,
    active elements, active link relations, meta refresh, ``xml:base``
    and every URL-bearing attribute are checked in fail-closed order.
    """
    if depth > _EPUB_MAX_SRCDOC_DEPTH:
        return f"{name}: nested document depth limit exceeded"
    if budget is None:
        budget = [_EPUB_MAX_SCAN_NODES]
    source = str(text or "").lstrip()
    if source.startswith("<?xml ") or source.startswith("<?xml?>"):
        end = source.find("?>")
        if end != -1:
            source = source[end + 2:].lstrip()
    try:
        soup = BeautifulSoup(source, "html.parser")
    except Exception:
        return f"{name}: malformed markup"
    for node in soup.find_all(string=True):
        kind = type(node).__name__
        text = str(node).strip()
        if kind == "Doctype":
            if _epub_doctype_problem(text):
                return (f"{name}: external or internal DOCTYPE "
                        "is not allowed")
            continue
        if kind != "ProcessingInstruction":
            continue
        problem = _epub_pi_problem(name, text, member_paths)
        if problem is not None:
            return problem
    for tag in soup.find_all(True):
        if budget[0] <= 0:
            return f"{name}: document scan budget exceeded"
        budget[0] -= 1
        local = _epub_local_name(tag.name)
        if local in _EPUB_ACTIVE_TAGS:
            return (f"{name}: active element <{tag.name}> "
                    "is not allowed")
        srcdoc = tag.get("srcdoc")
        if srcdoc is not None:
            problem = _epub_scan_nested_document(
                name, str(srcdoc), member_paths, embedded_stems,
                depth, budget, manifest_paths=manifest_paths)
            if problem is not None:
                return problem
            return f"{name}: active srcdoc attribute is not allowed"
        rel_tokens = set()
        if local == "meta":
            equiv = _epub_url_text(tag.get("http-equiv")).lower()
            if equiv == "refresh":
                return f"{name}: active meta refresh is not allowed"
        if local in _EPUB_SMIL_TARGET_TAGS:
            problem = _epub_smil_problem(
                name, tag, member_paths, embedded_stems, name)
            if problem is not None:
                return problem
        if local == "link":
            rel_text = _epub_url_text(tag.get("rel")).lower()
            rel_tokens = set(rel_text.split())
            for token in rel_tokens:
                if token in _EPUB_ACTIVE_LINK_RELS:
                    return (f"{name}: active link rel '{token}' "
                            "is not allowed")
            if "stylesheet" in rel_tokens:
                href = tag.get("href")
                if tag.find_parent("head") is None:
                    return (
                        f"{name}: unsafe stylesheet reference outside "
                        "the XHTML head is not allowed")
                if _epub_url_has_control(href):
                    return (f"{name}: unsafe href attribute "
                            f"(control characters): {href!r}")
                cls = _classify_epub_image_ref(
                    href, embedded_stems, member_paths, name)
                if cls not in _EPUB_IMAGE_REF_SAFE_CLASSES:
                    if cls == "relative-unresolved":
                        return (
                            f"{name}: unresolved stylesheet reference "
                            f"({cls}): {href!r}")
                    return (
                        f"{name}: unsafe stylesheet reference "
                        f"({cls}): {href!r}")
                href_text = _epub_url_text(href)
                if not urlsplit(href_text).path.lower().endswith(
                        ".css"):
                    return (
                        f"{name}: stylesheet reference is not a .css "
                        f"member: {href!r}")
                target = _epub_resolved_member(
                    href, member_paths, name)
                if manifest_paths and target not in manifest_paths:
                    return (
                        f"{name}: stylesheet reference is not in the "
                        f"EPUB manifest: {href!r}")
        for attr in list(tag.attrs):
            attr_name = str(attr)
            local_attr = attr_name.lower().rsplit(":", 1)[-1]
            value = tag.get(attr)
            if attr_name.lower() == "xml:base":
                return f"{name}: xml:base is not allowed"
            if attr_name.lower().startswith("on"):
                return (f"{name}: active event handler {attr_name} "
                        "is not allowed")
            if local_attr == "style":
                style_text = _epub_url_text(value)
                if style_text:
                    problem = _epub_css_reference_problem(
                        name, style_text, member_paths, name,
                        "style attribute")
                    if problem is not None:
                        return problem
                    if manifest_paths:
                        for ref in _css_discover_references(
                                style_text, name,
                                declarations_only=True):
                            target = _epub_resolved_member(
                                ref.value, member_paths, name)
                            if target is not None \
                                    and target not in manifest_paths:
                                return (
                                    f"{name}: style reference is not "
                                    f"in the EPUB manifest: "
                                    f"{ref.value!r}")
                continue
            if local_attr in _EPUB_SVG_PRESENTATION_ATTRIBUTES:
                problem = _epub_css_value_problem(
                    name, tag, attr_name, value, member_paths, name)
                if problem is not None:
                    return problem
                if manifest_paths:
                    for ref in _css_discover_references(
                            "x:" + _epub_url_text(value), name,
                            declarations_only=True):
                        target = _epub_resolved_member(
                            ref.value, member_paths, name)
                        if target is not None \
                                and target not in manifest_paths:
                            return (
                                f"{name}: SVG {attr_name} reference is "
                                f"not in the EPUB manifest: "
                                f"{ref.value!r}")
                continue
            if local_attr not in _EPUB_URL_ATTRIBUTES:
                continue
            if (local == "link" and "stylesheet" in rel_tokens
                    and attr_name.lower() == "href"):
                continue
            problem = _epub_attribute_policy_problem(
                name, tag, attr_name, value,
                available_stems=embedded_stems,
                member_paths=member_paths, source_member=name)
            if problem is not None:
                return problem
            if manifest_paths:
                candidates = (_epub_srcset_values(value)
                              if local_attr == "srcset"
                              else [_epub_url_text(value)])
                for candidate in candidates:
                    target = _epub_resolved_member(
                        candidate, member_paths, name)
                    if target is not None \
                            and target not in manifest_paths:
                        return (
                            f"{name}: reference is not in the EPUB "
                            f"manifest: {candidate!r}")
        if local == "style":
            style_text = tag.get_text()
            problem = _epub_css_reference_problem(
                name, style_text, member_paths, name, "<style>")
            if problem is not None:
                return problem
            if manifest_paths:
                for ref in _css_discover_references(
                        _epub_unwrap_style_cdata(style_text), name):
                    target = _epub_resolved_member(
                        ref.value, member_paths, name)
                    if target is not None \
                            and target not in manifest_paths:
                        return (
                            f"{name}: <style> reference is not in the "
                            f"EPUB manifest: {ref.value!r}")
    return None


def _epub_parse_xml(text):
    """Parse container/OPF XML with the pinned HTML parser.

    OPF/container documents are read for local names, attributes and
    text only, so the parser must not depend on the optional lxml
    extra: ``html.parser`` is deterministic in every install. A leading
    XML declaration is dropped first so BeautifulSoup does not emit its
    XML-parsed-as-HTML warning for every package document.
    """
    source = str(text or "").lstrip()
    if source.startswith("<?xml ") or source.startswith("<?xml?>"):
        end = source.find("?>")
        if end != -1:
            source = source[end + 2:].lstrip()
    return BeautifulSoup(source, "html.parser")


_EPUB_CONTAINER_PATH = "META-INF/container.xml"
_EPUB_PACKAGE_MEDIA_TYPE = "application/oebps-package+xml"
_EPUB_PROHIBITED_MANIFEST_PROPERTIES = frozenset({
    "remote-resources", "scripted",
})
_EPUB_MANIFEST_MEDIA_TYPES = frozenset({
    "application/xhtml+xml", "text/css",
    "application/x-dtbncx+xml", "application/smil+xml",
    "application/oebps-package+xml",
    "application/vnd.ms-opentype",
    "application/vnd.ms-fontobject",
})
_EPUB_MANIFEST_MEDIA_PREFIXES = (
    "image/", "audio/", "video/", "font/", "application/font-",
    "application/x-font-", "application/opentype",
)


def _epub_manifest_media_allowed(value) -> bool:
    text = str(value or "").strip().lower()
    return (text in _EPUB_MANIFEST_MEDIA_TYPES
            or text.startswith(_EPUB_MANIFEST_MEDIA_PREFIXES))


def _epub_normalize_member_path(path) -> str | None:
    """Normalized book-relative member path, or ``None`` if unsafe."""
    text = str(path or "")
    if not text or "\\" in text:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        return None
    if text.startswith("/"):
        return None
    segments = []
    for segment in text.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not segments:
                return None
            segments.pop()
            continue
        segments.append(segment)
    if not segments:
        return None
    return "/".join(segments)


def _epub_zip_member_for_path(value, member_paths,
                              base_member=None) -> str | None:
    """Resolve a container/OPF reference to one exact ZIP member."""
    if _epub_url_has_control(value):
        return None
    text = _epub_url_text(value)
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    path = parts.path
    if path.startswith("/") or "\\" in path:
        return None
    path = unquote(path)
    if _epub_url_has_control(path):
        return None
    if base_member:
        source = str(base_member).strip("/")
        base = source.rsplit("/", 1)[0] if "/" in source else ""
        path = f"{base}/{path}" if base else path
    resolved = _epub_normalize_member_path(path)
    if resolved and resolved in member_paths:
        return resolved
    return None


def _epub_validate_container(zf, member_paths):
    """Validate ``META-INF/container.xml``; return (opf member, problem)."""
    if _EPUB_CONTAINER_PATH not in member_paths:
        return None, "missing container.xml"
    try:
        raw = zf.read(_EPUB_CONTAINER_PATH)
        text = raw.decode("utf-8")
    except (OSError, KeyError, UnicodeDecodeError,
            zipfile.BadZipFile) as e:
        return None, f"unreadable container.xml: {e}"
    soup = _epub_parse_xml(text)
    root = soup.find(True)
    if root is None or _epub_local_name(root.name) != "container":
        return None, "container.xml is not a container"
    rootfiles = [
        tag for tag in root.find_all(True)
        if _epub_local_name(tag.name) == "rootfile"
    ]
    if not rootfiles:
        return None, "container.xml has no rootfile"
    first_problem = None
    for rootfile in rootfiles:
        full_path = rootfile.get("full-path")
        target = _epub_zip_member_for_path(full_path, member_paths)
        if target is None or not target.lower().endswith(".opf"):
            first_problem = (
                "container.xml rootfile is not a packaged .opf: "
                f"{full_path!r}")
            continue
        media_type = rootfile.get("media-type")
        if media_type is not None and str(media_type).strip().lower() \
                != _EPUB_PACKAGE_MEDIA_TYPE:
            first_problem = (
                "container.xml rootfile has unsupported media-type: "
                f"{media_type!r}")
            continue
        return target, None
    return None, first_problem or "container.xml has no usable rootfile"


def _epub_validate_package(zf, opf_name, member_paths):
    """Validate the OPF manifest/spine/nav of one book."""
    try:
        raw = zf.read(opf_name)
        text = raw.decode("utf-8")
    except (OSError, KeyError, UnicodeDecodeError,
            zipfile.BadZipFile) as e:
        return f"{opf_name}: unreadable package: {e}"
    soup = _epub_parse_xml(text)
    root = soup.find(True)
    if root is None or _epub_local_name(root.name) != "package":
        return f"{opf_name}: package root element is missing"
    version = root.get("version")
    version_text = str(version).strip() if version is not None else ""
    if version_text and version_text not in ("2.0", "3.0"):
        return f"{opf_name}: unsupported package version: {version!r}"
    manifests = [
        tag for tag in root.find_all(True)
        if _epub_local_name(tag.name) == "manifest"
    ]
    if not manifests:
        # A legacy/empty package is accepted by the pinned fixtures.
        return None
    if len(manifests) > 1:
        return f"{opf_name}: package has multiple manifest elements"
    manifest = manifests[0]
    items = [
        tag for tag in manifest.find_all(True)
        if _epub_local_name(tag.name) == "item"
    ]
    if not items:
        return f"{opf_name}: manifest has no items"
    entries = {}
    for item in items:
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            return f"{opf_name}: manifest item is missing id"
        if item_id in entries:
            return f"{opf_name}: duplicate manifest id: {item_id!r}"
        href = item.get("href")
        if not href:
            return f"{opf_name}: manifest item is missing href"
        media_type = str(item.get("media-type") or "").strip().lower()
        if not media_type:
            return f"{opf_name}: manifest item is missing media-type"
        if not _epub_manifest_media_allowed(media_type):
            return (
                f"{opf_name}: manifest item has unsupported "
                f"media-type: {media_type!r}")
        props = _epub_url_text(item.get("properties")).lower().split()
        bad = _EPUB_PROHIBITED_MANIFEST_PROPERTIES.intersection(props)
        if bad:
            return (
                f"{opf_name}: manifest item has prohibited "
                f"properties: {sorted(bad)!r}")
        target = _epub_zip_member_for_path(
            href, member_paths, opf_name)
        if target is None:
            return f"{opf_name}: unresolved manifest href: {href!r}"
        entries[item_id] = {
            "target": target, "media": media_type, "props": props,
        }
    spines = [
        tag for tag in root.find_all(True)
        if _epub_local_name(tag.name) == "spine"
    ]
    if len(spines) != 1:
        return f"{opf_name}: package must have exactly one spine"
    spine = spines[0]
    itemrefs = [
        tag for tag in spine.find_all(True)
        if _epub_local_name(tag.name) == "itemref"
    ]
    if not itemrefs:
        return f"{opf_name}: spine has no itemref"
    toc_target = None
    toc = spine.get("toc")
    if toc:
        toc_id = str(toc).strip()
        toc_entry = entries.get(toc_id)
        if toc_entry is None:
            return (
                f"{opf_name}: spine toc references missing "
                f"item: {toc_id!r}")
        if toc_entry["media"] != "application/x-dtbncx+xml":
            return (
                f"{opf_name}: spine toc is not an NCX item: "
                f"{toc_id!r}")
        toc_target = toc_entry
    for itemref in itemrefs:
        idref = str(itemref.get("idref") or "").strip()
        if not idref:
            return f"{opf_name}: spine itemref is missing idref"
        entry = entries.get(idref)
        if entry is None:
            return (
                f"{opf_name}: spine itemref references missing "
                f"item: {idref!r}")
        if entry["media"] != "application/xhtml+xml":
            return (
                f"{opf_name}: spine itemref is not an XHTML "
                f"item: {idref!r}")
    nav_entries = [
        entry for entry in entries.values()
        if "nav" in entry["props"]
    ]
    if not nav_entries:
        nav_entries = [
            entry for entry in entries.values()
            if entry["target"].rsplit("/", 1)[-1].lower()
            in ("nav.xhtml", "nav.html")
        ]
    if not nav_entries:
        if version_text == "2.0" and toc_target is not None:
            return None
        return f"{opf_name}: nav item is missing"
    if any(entry["media"] == "application/xhtml+xml"
           for entry in nav_entries):
        return None
    return f"{opf_name}: nav item is not an XHTML document"


def _epub_manifest_targets(zf, opf_name, member_paths):
    """Manifest href targets of one package, or an empty set."""
    try:
        raw = zf.read(opf_name)
        soup = _epub_parse_xml(raw.decode("utf-8"))
    except (OSError, KeyError, UnicodeDecodeError,
            zipfile.BadZipFile):
        return set()
    targets = set()
    for item in soup.find_all(True):
        if _epub_local_name(item.name) != "item":
            continue
        href = item.get("href")
        target = _epub_zip_member_for_path(
            href, member_paths, opf_name)
        if target is not None:
            targets.add(target)
    return targets


def _epub_canonical_image_url(value, available_by_stem) -> str | None:
    """Canonical ``images/<stored>`` name for a known image stem."""
    if _epub_url_has_control(value):
        return None
    text = _epub_url_text(value)
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    path = parts.path
    while path.startswith("./"):
        path = path[2:]
    if not path.startswith("images/"):
        return None
    name = path[len("images/"):]
    if not name or "/" in name:
        return None
    stem = name.rsplit(".", 1)[0] if "." in name else name
    canonical = (available_by_stem or {}).get(stem)
    if not canonical:
        return None
    return f"images/{canonical}"


def _epub_neutralize_url_attributes(
        dom, *, available_by_stem, member_paths, source_member,
        base_url, url_members) -> bool:
    """Remove or rewrite every URL attribute the validator refuses.

    Returns ``True`` when the DOM changed, so the caller serializes it.
    ``a``/``area`` keep only safe hyperlink schemes; other URL
    attributes either resolve to a packaged resource, are rewritten to
    the canonical image name, or disappear. SVG paint values are
    rewritten member-aware and removed when still unsafe.
    """
    changed = False
    for tag in list(dom.find_all(True)):
        if _epub_local_name(tag.name) in _EPUB_ACTIVE_TAGS:
            tag.decompose()
            changed = True
    for node in list(dom.find_all(string=True)):
        kind = type(node).__name__
        text = str(node).strip()
        active = (kind == "ProcessingInstruction"
                  and _epub_pi_problem(
                      source_member, text, member_paths) is not None)
        if kind == "Doctype":
            active = _epub_doctype_problem(text)
        if active:
            node.extract()
            changed = True
    for tag in list(dom.find_all(True)):
        if _epub_local_name(tag.name) not in _EPUB_SMIL_TARGET_TAGS:
            continue
        problem = _epub_smil_problem(
            source_member, tag, member_paths, available_by_stem,
            source_member)
        if problem is not None:
            tag.decompose()
            changed = True
    for tag in dom.find_all(True):
        element_name = _epub_local_name(tag.name)
        for attr in list(tag.attrs):
            attr_name = str(attr)
            local_attr = attr_name.lower().rsplit(":", 1)[-1]
            value = tag.get(attr)
            if attr_name.lower() in ("srcdoc", "xml:base"):
                del tag.attrs[attr]
                changed = True
                continue
            if attr_name.lower().startswith("on"):
                del tag.attrs[attr]
                changed = True
                continue
            if local_attr in _EPUB_ALWAYS_ACTIVE_URL_ATTRIBUTES:
                del tag.attrs[attr]
                changed = True
                continue
            if local_attr == "usemap":
                usemap = _epub_url_text(value)
                if not (usemap.startswith("#") and len(usemap) > 1
                        and not any(
                            char.isspace() for char in usemap)):
                    del tag.attrs[attr]
                    changed = True
                continue
            if local_attr in _EPUB_SVG_PRESENTATION_ATTRIBUTES:
                original = _epub_url_text(value)
                rewritten = _epub_rewrite_css_refs(
                    "x:" + original, base_url=base_url,
                    source_member=source_member,
                    url_members=url_members, declarations_only=True)
                if rewritten.startswith("x:"):
                    rewritten = rewritten[2:]
                problem = _epub_css_value_problem(
                    source_member, tag, attr_name, rewritten,
                    member_paths, source_member)
                if problem is not None:
                    del tag.attrs[attr]
                    changed = True
                elif rewritten != original:
                    tag[attr] = rewritten
                    changed = True
                continue
            if local_attr not in _EPUB_URL_ATTRIBUTES:
                continue
            if local_attr == "href" and element_name in ("a", "area"):
                if not _epub_href_is_safe(value):
                    del tag.attrs[attr]
                    changed = True
                continue
            if _epub_url_has_control(value):
                del tag.attrs[attr]
                changed = True
                continue
            if local_attr == "srcset":
                candidates = _epub_srcset_values(value)
                if any(
                        _classify_epub_image_ref(
                            candidate, available_by_stem,
                            member_paths, source_member)
                        not in _EPUB_IMAGE_REF_SAFE_CLASSES
                        for candidate in candidates):
                    del tag.attrs[attr]
                    changed = True
                continue
            text = _epub_url_text(value)
            cls = _classify_epub_image_ref(
                text, available_by_stem, member_paths, source_member)
            if cls in _EPUB_IMAGE_REF_SAFE_CLASSES:
                continue
            canonical = None
            if cls == "relative-unresolved":
                canonical = _epub_canonical_image_url(
                    text, available_by_stem)
            if canonical is not None:
                tag[attr] = canonical
                changed = True
            else:
                del tag.attrs[attr]
                changed = True
    return changed


def _validate_epub_book(path, expected_post_ids=()) -> tuple[bool, str]:
    """Structural EPUB validation shared by build and read-only.

    Checks: readable zip with intact entries, epub mimetype,
    container.xml, an .opf package file, a nav document, a chapter
    file for every expected post id, and that no text member keeps
    an unsafe reference: image/media references (img/src,
    source/src[set], poster, SVG image/use href/xlink:href,
    video/audio/track src), unsafe CSS (``style`` attributes,
    ``<style>`` bodies, linked stylesheet hrefs and every packaged
    ``.css`` member: url()/``@import``/``@font-face src``) and unsafe
    hyperlink schemes. Embedded in-book resources, bounded inline
    data URLs, internal fragments, relative paths resolving to a
    real ZIP member and http/https/mailto hyperlinks are the only
    accepted references.
    """
    path = Path(path)
    if not path.is_file():
        return False, f"book file missing: {path}"
    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as e:
        return False, f"not a readable zip: {e}"
    with zf:
        bad = zf.testzip()
        if bad is not None:
            return False, f"corrupt zip entry: {bad}"
        names = zf.namelist()
        if "mimetype" not in names:
            return False, "missing mimetype"
        try:
            mimetype = zf.read("mimetype").strip()
        except (OSError, KeyError, zipfile.BadZipFile) as e:
            return False, f"unreadable mimetype: {e}"
        if mimetype != b"application/epub+zip":
            return False, f"wrong mimetype: {mimetype!r}"
        if not any(n.endswith("container.xml") for n in names):
            return False, "missing container.xml"
        if not any(n.endswith(".opf") for n in names):
            return False, "missing .opf"
        if not any(n.endswith("nav.xhtml") for n in names):
            return False, "missing nav"
        for pid in expected_post_ids or ():
            if not any(n.endswith(f"{pid}.xhtml") for n in names):
                return False, f"missing chapter for {pid}"
        member_paths = set(names)
        embedded_stems = _epub_embedded_image_stems(names)
        opf_name, problem = _epub_validate_container(zf, member_paths)
        if problem is not None:
            return False, problem
        problem = _epub_validate_package(zf, opf_name, member_paths)
        if problem is not None:
            return False, problem
        manifest_targets = _epub_manifest_targets(
            zf, opf_name, member_paths)
        for name in names:
            if name.lower().endswith((".xhtml", ".html", ".svg")):
                try:
                    text = zf.read(name).decode("utf-8", "ignore")
                except (OSError, KeyError, zipfile.BadZipFile) as e:
                    return False, f"unreadable chapter {name}: {e}"
                problem = _epub_scan_member(
                    name, text, member_paths, embedded_stems,
                    manifest_paths=manifest_targets)
                if problem is not None:
                    return False, problem
                continue
            if not name.lower().endswith(".css"):
                continue
            try:
                text = zf.read(name).decode("utf-8", "ignore")
            except (OSError, KeyError, zipfile.BadZipFile) as e:
                return False, f"unreadable css: {e}"
            problem = _epub_css_reference_problem(
                name, text, member_paths, name)
            if problem is not None:
                return False, problem
            # Every local CSS reference must be manifested, not merely
            # present in the ZIP (review13 #31).
            for ref in _css_discover_references(text, name):
                if ref.kind not in ("url", "import", "src-string"):
                    continue
                if _is_data_uri(ref.value) or str(
                        ref.value or "").strip().startswith("#"):
                    continue
                target = _epub_resolved_member(
                    ref.value, member_paths, name)
                if manifest_targets and target is not None \
                        and target not in manifest_targets:
                    return False, (
                        f"{name}: css reference is not in the EPUB "
                        f"manifest: {ref.value!r}")
    return True, "ok"


# 1x1 grey PNG shown in a book chapter whose image is unavailable,
# so the book stays self-contained (no external remote references).
PLACEHOLDER_IMAGE_NAME = "placeholder-missing.png"
_PLACEHOLDER_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "YAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


_EPUB_ACTIVE_TAGS = frozenset({
    "script", "iframe", "object", "embed", "form",
    "frame", "frameset", "applet", "base", "portal",
    "fencedframe", "bgsound", "param", "handler", "listener",
    "prefetch",
})


_SANITIZE_REMOVE_TAGS = (
    "script", "style", "iframe", "form", "object", "embed",
    "link", "meta", "base", "frame", "frameset", "applet",
)


def sanitize_xhtml(html_str) -> str:
    """Strip active markup from stored HTML for EPUB chapters.

    Removes script/style/iframe/form/object/embed/link/meta elements,
    ``on*`` handlers, ``srcdoc`` and ``javascript:`` URL attributes,
    and every ``srcset`` attribute (H5 defense in depth: legacy
    stored HTML must not leak remote srcset URLs into a chapter),
    then serializes the body content. The stored original is never
    modified (this is a pure string transform).
    """
    if not html_str:
        return ""
    soup = BeautifulSoup(str(html_str), "html.parser")
    for tag in list(soup.find_all(True)):
        local = str(tag.name).lower().rsplit(":", 1)[-1]
        if local in _SANITIZE_REMOVE_TAGS:
            tag.decompose()
    for node in list(soup.find_all(string=True)):
        if isinstance(node, CData):
            node.replace_with(str(node))
    for tag in soup.find_all(True):
        for attr in list(tag.attrs.keys()):
            lowered = attr.lower()
            if lowered.startswith("on") or lowered == "srcdoc" \
                    or lowered == "srcset" or lowered == "xml:base":
                del tag.attrs[attr]
            elif lowered in ("href", "src", "action", "xlink:href"):
                value = tag.get(attr)
                if isinstance(value, list):
                    value = " ".join(str(v) for v in value)
                if str(value or "").strip().lower().startswith(
                        "javascript:"):
                    del tag.attrs[attr]
    body = soup.body
    if body is not None:
        return body.decode_contents()
    return str(soup)


EPUB_PUBLISH_LOCK_NAME = ".epub-publish.lock"


class _EpubSourceGenerationChanged(Exception):
    """Raised inside the publish transaction when the source
    generation moved past the snapshot generation: the transaction
    rolls back and the builder restarts from a fresh snapshot."""

    def __init__(self, built, current):
        super().__init__(
            f"source generation changed {built} -> {current}")
        self.built = built
        self.current = current


def _epub_publish_lock_path(base_dir, year) -> Path:
    return epub_year_dir(base_dir, year) / EPUB_PUBLISH_LOCK_NAME


@contextmanager
def _epub_publish_lock(base_dir, year):
    """Per-year EPUB publish lock (blocking exclusive flock).

    Held only around the generation re-check + os.replace +
    mark_published sequence in build_year_epub, so a slow builder
    can never overwrite a newer book with a stale snapshot. The
    lock file is stable (never deleted). Only used on the build
    path, never in read-only mode."""
    path = _epub_publish_lock_path(base_dir, year)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    try:
        _lock_file(fh)
        yield
    finally:
        try:
            _unlock_file(fh)
        except Exception:
            pass
        fh.close()


def build_year_epub(base_dir, username, year, expected_post_ids) -> dict:
    """Build epub/<year>/<UserName>.<year>.epub atomically from the DB.

    Returns a report dict {"year", "status", "chapters",
    "images_embedded", "images_unavailable", "resources_embedded",
    "resources_unavailable", "path", "error",
    "source_generation", "published_generation"}.
    Any expected post missing/corrupt, a missing database, or a
    failed validation yields FAILED and preserves any previous
    valid book (written to a unique tmp file, zip-validated with
    all expected chapters present, then os.replace). No empty
    books: an empty union of expected+stored posts fails without
    writing anything.

    M2 consistency: the build reads one snapshot (generation +
    posts) inside a single read transaction, builds the tmp book
    outside any lock, then publishes under the per-year publish
    lock: the current source_generation is re-read INSIDE one
    SQLite BEGIN IMMEDIATE transaction on the writable store and
    the book is replaced (and published_generation marked in the
    same transaction) only if it is still the snapshot generation.
    The write transaction serialises publication against concurrent
    SQLite writers, so no writer can commit between the generation
    check and the mark. If the source moved, the tmp book is
    discarded and the build restarts from a fresh snapshot (at
    most 3 restarts; a source that keeps changing fails the year
    rather than publishing a stale book). A rollback or a crash
    after os.replace but before commit leaves published < source,
    so the next run rebuilds and no false SUCCESS is reported.
    """
    year = int(year)
    report = {"year": year, "status": "FAILED", "chapters": 0,
              "images_embedded": 0, "images_unavailable": 0,
              "resources_embedded": 0, "resources_unavailable": 0,
              "path": None, "error": None,
              "source_generation": 0, "published_generation": 0}

    def fail(message):
        report["error"] = message
        logger.error(f"EPUB build for {year} failed: {message}")
        return report

    if not EPUB_AVAILABLE:
        return fail("EbookLib not installed. Install: pip install ebooklib")
    expected_post_ids = list(expected_post_ids or [])
    expected_set = set(expected_post_ids)

    target = epub_book_path(base_dir, username, year)
    tmp_path = None
    posts = []
    added_images: set[str] = set()
    added_resources: set[str] = set()
    unavailable = 0
    resources_unavailable = 0
    try:
        if not epub_db_path(base_dir, year).is_file():
            return fail("year database missing")
        with YearEpubStore(base_dir, year, create=True) as store:
            restarts = 0
            while True:
                gen0, all_posts = store.snapshot_posts()
                report["source_generation"] = gen0
                by_id = {p["id"]: p for p in all_posts}
                by_url = {p.get("url"): p for p in all_posts
                          if p.get("url")}
                # Expected posts are strict: missing/corrupt fails
                # the year. The book also includes every other
                # valid stored post of this year (union), so
                # previously archived posts survive a recollection
                # that no longer lists them; corrupt extras are
                # skipped with a warning.
                posts = []
                for pid in expected_post_ids:
                    post = by_id.get(pid) or by_url.get(pid)
                    if post is None:
                        return fail(
                            f"post {pid} incomplete: post missing")
                    ok, reason = store._verify_post_dict(post)
                    if not ok:
                        return fail(f"post {pid} incomplete: {reason}")
                    posts.append(post)
                for post in all_posts:
                    if post["id"] in expected_set \
                            or post.get("url") in expected_set:
                        continue
                    ok, reason = store._verify_post_dict(post)
                    if ok:
                        posts.append(post)
                    else:
                        logger.warning(
                            f"EPUB {year}: stored post {post['id']} "
                            f"not included in book "
                            f"(incomplete: {reason})")
                if not posts:
                    return fail("no posts for this year")
                posts.sort(key=lambda p: (p.get("date") or "",
                                          p.get("title") or ""))
                # #26: a read-only catalog of the packaged resources
                # for exactly these posts. Rebuilt on every snapshot
                # restart, like the snapshot itself.
                catalog = _epub_resource_catalog(store, posts)

                cyrillic_re = re.compile(r"[\u0400-\u04FF]")
                has_cyrillic = any(
                    cyrillic_re.search(p.get("title") or "")
                    or cyrillic_re.search(p.get("html") or "")
                    for p in posts
                )
                language = "ru" if has_cyrillic else "en"

                book = epub.EpubBook()
                book.set_identifier(f"lj-archive-{username}-{year}")
                book.set_title(f"{username} — LiveJournal Archive {year}")
                book.set_language(language)
                book.add_author(str(username))

                chapters = []
                by_month: dict[int, list] = {}
                added_images = set()
                added_css = set()
                added_resources = set()
                unavailable = 0
                resources_unavailable = 0
                placeholder_added = False
                with tqdm(total=len(posts), desc=f"Building EPUB {year}",
                          unit="post") as bar:
                    for post in posts:
                        chapter = epub.EpubHtml(
                            title=post.get("title") or "",
                            file_name=f"{post['id']}.xhtml",
                            lang=language,
                        )
                        # stem (sha256) -> canonical stored filename:
                        # html written under a different URL extension
                        # still resolves to the one deduped media file.
                        available_by_stem = {}
                        failed_refs = []
                        for img in post.get("images") or []:
                            if (img.get("status") == "downloaded"
                                    and img.get("relative_path")):
                                stored = Path(img["relative_path"]).name
                                stem = stored.rsplit(".", 1)[0]
                                raw = (
                                    store.media_dir / stored).read_bytes()
                                image_sha = img.get("image_sha256") \
                                    or stem
                                image_book = _epub_book_image_member(
                                    image_sha, img["relative_path"], raw,
                                    img.get("mime_type") or "")
                                if image_book is None:
                                    unavailable += 1
                                    if img.get("source_url"):
                                        failed_refs.append(
                                            img["source_url"])
                                    continue
                                book_name, book_bytes, book_mime = \
                                    image_book
                                available_by_stem[stem] = Path(
                                    book_name).name
                                if book_name not in added_images \
                                        and book_name not in added_resources:
                                    item = epub.EpubImage()
                                    item.file_name = book_name
                                    item.media_type = book_mime
                                    item.content = book_bytes
                                    book.add_item(item)
                                added_images.add(book_name)
                            else:
                                unavailable += 1
                                if img.get("source_url"):
                                    failed_refs.append(img["source_url"])

                        # review12 #24 §2/§7 M6 / #26: captured
                        # stylesheets, fonts and CSS-only images become
                        # book items. Bytes come from the read-only
                        # catalog only (never the network), CSS is
                        # rewritten against its own base URL and
                        # sanitized in member context, every emitted
                        # hash is added once, and a row that cannot be
                        # packaged is counted as unavailable instead of
                        # leaking a reference.
                        post_rows = catalog["post_rows"].get(
                            post["id"]) or []
                        style_rows = [
                            row for row in post_rows
                            if row["role"] == _RESOURCE_ROLE_STYLESHEET]
                        style_by_url = {}
                        for row in style_rows:
                            for value in (
                                    row.get("source_url"),
                                    row.get("final_url"),
                                    row.get("base_url")):
                                key = _resource_url_key(value)
                                if key:
                                    style_by_url.setdefault(key, row)
                        packaged_memo = {}

                        def _add_css_member(packaged):
                            member = _epub_packaged_css_member_name(
                                packaged)
                            if member not in added_resources:
                                item = epub.EpubItem(
                                    uid=f"style_{member}",
                                    file_name=member,
                                    media_type="text/css",
                                    content=packaged.encode("utf-8"))
                                book.add_item(item)
                                added_resources.add(member)
                            return member

                        def _package_style_row(row, stack, depth=0):
                            if depth > _CSS_IMPORT_MAX_DEPTH:
                                return None
                            info = catalog["resources"].get(
                                str(row.get("sha256"))) or {}
                            data = info.get("data")
                            if not row.get("packageable") \
                                    or data is None:
                                return None
                            base_url = (row.get("final_url")
                                        or row.get("base_url")
                                        or row.get("source_url") or "")
                            memo_key = (str(row.get("sha256")), base_url)
                            if memo_key in packaged_memo:
                                return packaged_memo[memo_key]
                            if memo_key in stack:
                                return None
                            text, _encoding = _css_decode_resource_bytes(
                                data, row.get("charset"))

                            def resolve(ref, _row=row):
                                key = _resource_url_key(
                                    ref.resolved_url)
                                if ref.kind == "import":
                                    child = style_by_url.get(key)
                                    if child is None or child is _row:
                                        return None
                                    child_member = _package_style_row(
                                        child, stack | {memo_key},
                                        depth + 1)
                                    if not child_member:
                                        return None
                                    catalog["member_paths"].add(
                                        "EPUB/" + child_member)
                                    return _epub_member_relative_ref(
                                        "styles/0.css", child_member)
                                target = catalog["url_members"].get(key)
                                if not target:
                                    return None
                                return _epub_member_relative_ref(
                                    "styles/0.css", target)

                            rewritten = _css_rewrite_references(
                                text, resolve, base_url=base_url)
                            packaged = _safe_epub_css(
                                rewritten,
                                member_paths=catalog["member_paths"],
                                source_member="EPUB/styles/0.css",
                                allow_import=True)
                            if not packaged.strip():
                                return None
                            member = _add_css_member(packaged)
                            packaged_memo[memo_key] = member
                            return member

                        chapter_links = set()
                        for row in post_rows:
                            if row["status"] != "downloaded":
                                resources_unavailable += 1
                                continue
                            info = catalog["resources"].get(
                                str(row["sha256"])) or {}
                            data = info.get("data")
                            role = row["role"]
                            if not row["packageable"] or data is None:
                                reason = (row["reason"]
                                          or "no packageable media")
                                logger.warning(
                                    f"EPUB {year}: resource "
                                    f"{row['relative_path']} of post"
                                    f" {post['id']} is not embedded:"
                                    f" {reason}")
                                resources_unavailable += 1
                                continue
                            member = info["relative_path"]
                            if role == _RESOURCE_ROLE_IMAGE:
                                if member not in added_resources:
                                    if member not in added_images:
                                        item = epub.EpubImage()
                                        item.file_name = member
                                        item.media_type = info["mime_type"]
                                        item.content = data
                                        book.add_item(item)
                                    added_resources.add(member)
                                continue
                            if role == _RESOURCE_ROLE_FONT:
                                if member not in added_resources:
                                    item = epub.EpubItem(
                                        uid=f"font_{row['sha256']}",
                                        file_name=member,
                                        media_type=info["mime_type"],
                                        content=data)
                                    book.add_item(item)
                                    added_resources.add(member)
                                continue
                            if row.get("source_stylesheet") \
                                    or row.get("disabled") \
                                    or row.get("alternate"):
                                # Imported/disabled/alternate sheets are
                                # not top-level links; imports are
                                # packaged through their parent.
                                if row.get("source_stylesheet"):
                                    _package_style_row(row, set())
                                continue
                            packaged_member = _package_style_row(row, set())
                            if not packaged_member:
                                resources_unavailable += 1
                                continue
                            link_key = (packaged_member,
                                        row.get("media") or "")
                            if link_key in chapter_links:
                                continue
                            chapter_links.add(link_key)
                            link_kwargs = {
                                "href": packaged_member,
                                "rel": "stylesheet",
                                "type": "text/css",
                            }
                            if row.get("media"):
                                link_kwargs["media"] = row["media"]
                            chapter.add_link(**link_kwargs)

                        # Legacy/no-metadata fallback: stored inline
                        # <style> CSS is packaged in its historical
                        # position (after captured sheets) only when the
                        # capture did not already store an inline style
                        # association.
                        has_inline_row = any(
                            str(row.get("source_url") or "").startswith(
                                "inline:")
                            for row in style_rows)
                        if not has_inline_row:
                            default_style_css = _epub_style_css_text(
                                post.get("html") or "")
                            for block in _epub_style_css_blocks(
                                    post.get("html") or "",
                                    base_url=post.get("url") or "",
                                    source_member="styles/0.css",
                                    url_members=catalog["url_members"],
                                    member_paths=catalog["member_paths"]):
                                style_css = block["css_text"]
                                css_name = _epub_css_member_name(style_css)
                                if css_name not in added_css:
                                    item = epub.EpubItem(
                                        uid=("style_"
                                             f"{_epub_css_digest(style_css)}"),
                                        file_name=css_name,
                                        media_type="text/css",
                                        content=style_css.encode("utf-8"),
                                    )
                                    book.add_item(item)
                                    added_css.add(css_name)
                                if style_css != default_style_css:
                                    added_resources.add(css_name)
                                link_kwargs = {
                                    "href": css_name,
                                    "rel": "stylesheet",
                                    "type": "text/css",
                                }
                                if block["media"]:
                                    link_kwargs["media"] = block["media"]
                                chapter.add_link(**link_kwargs)

                        def _rewrite(match, _avail=available_by_stem):
                            quote, name = match.group(1), match.group(2)
                            base = Path(name).name
                            stem = (base.rsplit(".", 1)[0]
                                    if "." in base else base)
                            canonical = _avail.get(stem)
                            if canonical is not None:
                                return (f'src={quote}images/{canonical}'
                                        f'{quote}')
                            return match.group(0)

                        # Failed candidates may have arrived via srcset
                        # only: collect the carrying <img> srcs from the
                        # pre-sanitize html so they placeholder too.
                        failed_set = set(failed_refs)
                        if failed_refs:
                            _orig = BeautifulSoup(
                                post.get("html") or "", "html.parser")
                            for _tag in _orig.find_all("img"):
                                if failed_set.intersection(
                                        _img_candidate_values(_tag)) \
                                        and _tag.get("src"):
                                    failed_set.add(_tag.get("src"))
                        post_html = re.sub(
                            r'''src\s*=\s*(["'])(?:\./)?images/([^"\']+)\1''',
                            _rewrite,
                            sanitize_xhtml(post.get("html") or ""),
                        )
                        # Unavailable images: point at the in-book
                        # placeholder instead of an external remote src.
                        # DOM-based: serialized html contains &amp; for
                        # '&' in attribute values, so string-replacing
                        # the raw URL would silently miss query URLs.
                        # Any remaining remote <img>/<source> src goes
                        # too (placeholder / attribute removal), so no
                        # remote reference survives into the chapter.
                        dom = BeautifulSoup(post_html, "html.parser")

                        def _unsafe_ref(value):
                            return _classify_epub_image_ref(
                                value, available_by_stem) \
                                not in _EPUB_IMAGE_REF_SAFE_CLASSES

                        _fix_imgs = [
                            t for t in dom.find_all("img")
                            if t.get("src") in failed_set
                            or _unsafe_ref(t.get("src"))]
                        _fix_sources = [
                            t for t in dom.find_all("source")
                            if any(_unsafe_ref(v) for v in
                                   _epub_srcset_values(
                                       t.get("srcset")))
                            or _unsafe_ref(t.get("src"))]
                        # review12 #24 P1/P2/P3/P4/P5: an element whose
                        # own media source cannot be embedded keeps the
                        # element and its fallback/inner text, not the
                        # remote reference; an external SVG <use> is
                        # dropped entirely; an unsafe poster becomes the
                        # in-book placeholder; unsafe CSS declarations
                        # leave a style attribute. One such element never
                        # fails the whole year book.
                        _fix_media = [
                            t for t in dom.find_all(
                                ["video", "audio", "track"])
                            if _unsafe_ref(t.get("src"))]
                        _drop_use = [
                            t for t in dom.find_all("use")
                            if _unsafe_ref(t.get("href"))
                            or _unsafe_ref(t.get("xlink:href"))]
                        _fix_posters = [
                            t for t in dom.find_all("video")
                            if _unsafe_ref(t.get("poster"))]
                        _style_changed = False
                        for style_tag in dom.find_all(
                                attrs={"style": True}):
                            old_style = style_tag.get("style")
                            if isinstance(old_style, list):
                                old_style = " ".join(old_style)
                            new_style = _epub_rewrite_style_attribute(
                                old_style,
                                base_url=post.get("url") or "",
                                source_member=(
                                    f"EPUB/{post['id']}.xhtml"),
                                url_members=catalog["url_members"],
                                member_paths=catalog["member_paths"])
                            if new_style == old_style:
                                continue
                            if new_style:
                                style_tag["style"] = new_style
                            else:
                                del style_tag.attrs["style"]
                            _style_changed = True
                        if _fix_media or _drop_use or _fix_posters \
                                or _style_changed:
                            for media_tag in _fix_media:
                                media_tag.attrs.pop("src", None)
                            for use_tag in _drop_use:
                                use_tag.decompose()
                            for poster_tag in _fix_posters:
                                poster_tag["poster"] = (
                                    f"images/{PLACEHOLDER_IMAGE_NAME}")
                            post_html = str(dom)
                        # The placeholder is shared: a poster with no
                        # images of its own still needs the in-book
                        # image the chapter now points at.
                        if (_fix_imgs or _fix_posters) \
                                and not placeholder_added:
                            item = epub.EpubImage()
                            item.file_name = (
                                f"images/{PLACEHOLDER_IMAGE_NAME}")
                            item.content = base64.b64decode(
                                _PLACEHOLDER_PNG_B64)
                            book.add_item(item)
                            placeholder_added = True
                        if _fix_imgs or _fix_sources or failed_refs:
                            for img_tag in _fix_imgs:
                                img_tag["src"] = (
                                    f"images/{PLACEHOLDER_IMAGE_NAME}")
                                img_tag.attrs.pop("srcset", None)
                            for src_tag in _fix_sources:
                                src_tag.attrs.pop("srcset", None)
                                if _unsafe_ref(src_tag.get("src")):
                                    src_tag.attrs.pop("src", None)
                            post_html = str(dom)
                        # Issue #28: one final shared pass removes or
                        # rewrites every URL attribute the stricter
                        # validator refuses, including attributes the
                        # legacy sanitizer never knew about.
                        neutralize_members = set(
                            catalog["member_paths"])
                        neutralize_members.add(
                            f"EPUB/images/{PLACEHOLDER_IMAGE_NAME}")
                        if _epub_neutralize_url_attributes(
                                dom,
                                available_by_stem=available_by_stem,
                                member_paths=neutralize_members,
                                source_member=(
                                    f"EPUB/{post['id']}.xhtml"),
                                base_url=post.get("url") or "",
                                url_members=catalog["url_members"]):
                            post_html = str(dom)
                        # Stylesheet links are attached through
                        # EbookLib's chapter API (head), never as raw
                        # body <link> elements (review13 #31).
                        chapter.content = f"""
                        <h1>{html.escape(post.get('title') or '')}</h1>
                        <p><em>{html.escape(post.get('date') or '')}</em></p>
                        {post_html}
                    """
                        book.add_item(chapter)
                        chapters.append(chapter)
                        try:
                            month = int(str(post.get("date") or "")[5:7])
                        except (TypeError, ValueError):
                            month = 0
                        by_month.setdefault(month, []).append(chapter)
                        bar.update(1)

                toc = []
                for month in sorted(by_month):
                    month_name = (calendar.month_name[month]
                                  if 1 <= month <= 12 else "Unknown")
                    toc.append((epub.Section(
                        f"{year}-{month:02d} {month_name}"),
                        by_month[month]))
                book.toc = tuple(toc)
                book.add_item(epub.EpubNcx())
                book.add_item(epub.EpubNav())
                book.spine = ["nav"] + chapters

                target.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = target.with_name(
                    f".{target.name}.tmp.{os.getpid()}."
                    f"{uuid.uuid4().hex}")
                epub.write_epub(str(tmp_path), book)

                # Validate the tmp book before replacing the
                # previous one.
                valid, reason = _validate_epub_book(
                    tmp_path, [p["id"] for p in posts])
                if not valid:
                    raise ValueError(reason)

                # Publish under the per-year lock, inside one SQLite
                # BEGIN IMMEDIATE transaction on the writable store:
                # re-read the source generation and, only if it is
                # still the snapshot generation, replace the book and
                # record published_generation in the SAME transaction.
                # A concurrent writer must therefore wait: it cannot
                # commit generation N+1 between the check and the
                # mark. A rollback (or a crash after os.replace
                # before commit) leaves published < source, so the
                # next run rebuilds; a moved source discards the tmp
                # book and restarts from a fresh snapshot.
                restart = False
                with _epub_publish_lock(base_dir, year):
                    try:
                        with store.publish_transaction() as conn:
                            current = store._read_generation(
                                conn, "source_generation")
                            if current != gen0:
                                raise _EpubSourceGenerationChanged(
                                    gen0, current)
                            os.replace(tmp_path, target)
                            tmp_path = None
                            store._set_published_generation(
                                conn, gen0)
                    except _EpubSourceGenerationChanged as changed:
                        if tmp_path is not None:
                            try:
                                Path(tmp_path).unlink(missing_ok=True)
                            except OSError:
                                pass
                            tmp_path = None
                        if restarts >= 3:
                            return fail(
                                "source keeps changing during EPUB "
                                f"build for {year} (generation "
                                f"{changed.built} -> "
                                f"{changed.current})")
                        restarts += 1
                        restart = True
                if not restart:
                    report["published_generation"] = gen0
                    break
    except Exception as e:
        if tmp_path is not None:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass
        return fail(str(e))

    report.update({
        "status": "SUCCESS", "chapters": len(posts),
        "images_embedded": len(added_images),
        "images_unavailable": unavailable,
        "resources_embedded": len(added_resources),
        "resources_unavailable": resources_unavailable,
        "path": target, "error": None,
    })
    logger.info(
        f"Created EPUB {year}: {target} with {len(posts)} posts")
    return report


# -------------------- Checkpoint --------------------
def epub_entry_id(url: str, title: str = "", date: str = "") -> str:
    """Deterministic short id for an EPUB entry (reprocessing overwrites)."""
    key = url if url else f"{title}|{date}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def _epub_entry_path(base_dir: Path, entry_id: str) -> Path:
    return Path(base_dir) / EPUB_DATA_DIRNAME / f"{entry_id}.json"


def load_epub_entry(base_dir: Path, ref: dict) -> dict | None:
    """Load an EPUB entry by ref; None when the file is missing/corrupt."""
    entry_id = ref.get("id") if isinstance(ref, dict) else None
    if not entry_id:
        return None
    path = _epub_entry_path(base_dir, entry_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError) as e:
        logger.error(f"EPUB entry file unreadable ({entry_id}): {e}")
        return None
    if not isinstance(data, dict):
        logger.error(f"EPUB entry file corrupt (not an object): {entry_id}")
        return None
    return data


def _checkpoint_schema_too_new(path) -> int | None:
    """Schema version in a raw checkpoint file if it is newer than
    supported (> 2), else None (missing/corrupt/non-dict/<= 2)."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    schema = data.get("schema")
    if (isinstance(schema, int) and not isinstance(schema, bool)
            and schema > 2):
        return schema
    return None


def load_checkpoint(base_dir: Path) -> dict:
    """Load checkpoint from JSON file."""
    path = base_dir / CHECKPOINT_FILE
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                logger.error("Corrupted checkpoint file: not an object. Starting fresh.")
                return _empty_checkpoint()
            raw_schema = data.get("schema")
            if (isinstance(raw_schema, int)
                    and not isinstance(raw_schema, bool)
                    and raw_schema > 2):
                logger.error(
                    f"Unsupported checkpoint schema {raw_schema} (> 2). "
                    "Starting fresh.")
                return _empty_checkpoint()
            empty = _empty_checkpoint()
            for key, default in empty.items():
                if key == "schema":
                    # Absent/invalid schema means a v1 file: mark it 1
                    # so the v1 -> v2 migration below triggers.
                    if not isinstance(data.get(key), int) \
                            or isinstance(data.get(key), bool):
                        data[key] = 1
                elif isinstance(default, dict):
                    if not isinstance(data.get(key), dict):
                        data[key] = {}
                elif not isinstance(data.get(key), list):
                    data[key] = []
            data.setdefault("months", {})
            data.setdefault("post_failures", {})
            data.setdefault("artifacts", {})
            data["tombstones"] = _normalize_tombstones(data)
            data.setdefault("schema", 1)
            try:
                data = migrate_checkpoint_v2(data, path)
            except RuntimeError as e:
                # Backup failure: abort before anything is written.
                logger.error(f"Checkpoint migration aborted: {e}")
                raise
            except Exception as e:
                logger.error(f"Checkpoint migration failed: {e}")
            # Loading is pure apart from the v1 backup above: legacy
            # EPUB migration into the yearly SQLite stores happens
            # in run() (normal mode only).
            logger.info(f"Loaded checkpoint: {len(data.get('posts', []))} posts tracked")
            return data
        except RuntimeError:
            raise
        except (OSError, TypeError, ValueError) as e:
            logger.error(f"Corrupted checkpoint file: {e}. Starting fresh.")
            return _empty_checkpoint()
    return _empty_checkpoint()

def _empty_checkpoint() -> dict:
    """Empty checkpoint (schema v2; additive ``tombstones``, schema stays 2)."""
    return {
        "schema": 2,
        "meta": {},
        "months": {},
        "posts": [],  # List of {"url": str, "date": str, "time": str, "title": str}
        "pdf_done": [],
        "md_done": [],
        "epub_data": [],
        "warc_done": [],
        "pdfa_done": [],
        "checked": [],
        "failed": [],
        "post_failures": {},
        "artifacts": {},
        "pending_revisions": {},
        "tombstones": {"failed": {}, "failures": {}, "pending": {}},
    }

def checkpoint_matches(cp: dict, username: str, start_year: int, end_year: int) -> bool:
    """Return True only if checkpoint meta matches the requested range."""
    return cp.get("meta") == {
        "username": username,
        "start_year": start_year,
        "end_year": end_year,
    }

def _canonical_username(username) -> str:
    """Canonical LJ username form: stripped, lowercased, '-' for '_'."""
    if not isinstance(username, str):
        return ""
    return username.strip().lower().replace("_", "-")

def foreign_checkpoint_owner(cp: dict, username: str) -> Optional[str]:
    """Stored checkpoint owner iff it is a *different* user.

    Returns the owner username recorded in checkpoint meta when it
    does not match `username` under canonicalization (case and
    '-' vs '_' variants count as the same user). Returns None when
    the users match or when the checkpoint records no owner (absent
    file, empty/absent/non-dict meta — legacy checkpoints adopt the
    current username instead of blocking).
    """
    meta = cp.get("meta") if isinstance(cp, dict) else None
    if not isinstance(meta, dict):
        return None
    owner = meta.get("username")
    if not isinstance(owner, str) or not owner.strip():
        return None
    if _canonical_username(owner) != _canonical_username(username):
        return owner
    return None

def refresh_checkpoint_meta(cp: dict, username: str, start_year: int, end_year: int) -> dict:
    """Refresh checkpoint meta, keeping per-post progress.

    Checkpoint identity is the username only: if meta already
    matches, return cp unchanged. On a canonical username mismatch
    (including legacy checkpoints without a username, whose owner
    is unknown) the cached post list and un-migrated legacy EPUB
    refs are cleared, because legacy entries carry no username
    stamp and could leak a previous user's posts. On the SAME
    username with a different year range, posts/epub_data/months
    and done-lists are all preserved (the range is a run parameter,
    not identity). Meta keeps username + years for now.
    """
    if checkpoint_matches(cp, username, start_year, end_year):
        return cp
    meta = cp.get("meta")
    old_username = meta.get("username") if isinstance(meta, dict) else None
    for key, default in _empty_checkpoint().items():
        if key != "meta":
            cp.setdefault(key, default)
    if _canonical_username(old_username) != _canonical_username(username):
        cp["posts"] = []
        cp["epub_data"] = []
        cp.pop("_epub_url_set", None)
    cp["meta"] = {
        "username": username,
        "start_year": start_year,
        "end_year": end_year,
    }
    return cp

def add_unique(cp: dict, key: str, url: str) -> bool:
    """Append url to cp[key] only if not already present; return whether appended."""
    lst = cp.setdefault(key, [])
    if url in lst:
        return False
    lst.append(url)
    return True

def _record_failure(cp: dict, url: str, reason: str) -> None:
    """Record a failure for url, replacing any existing entry for that url."""
    _discard_tombstone(cp, "failed", url)
    failed = cp.setdefault("failed", [])
    for idx, entry in enumerate(failed):
        if isinstance(entry, dict) and entry.get("url") == url:
            failed[idx] = {"url": url, "reason": reason}
            return
    failed.append({"url": url, "reason": reason})

def _clear_failed(cp: dict, url: str) -> None:
    """Remove all failed entries for url (e.g. after a successful run)."""
    _record_tombstone(cp, "failed", url)
    if "failed" in cp:
        cp["failed"] = [
            entry for entry in cp["failed"]
            if entry != url
            and not (isinstance(entry, dict) and entry.get("url") == url)
        ]


# -------------------- Per-format failure ledger --------------------

FAILURE_KINDS = {"transient", "permanent", "blocked", "suspect"}

_BLOCKED_MARKERS = (
    "captcha", "login", "adult", "access denied", "credentials",
)

# Status codes only count when explicitly phrased as HTTP statuses
# ("HTTP 404", "status 410", "404:", "gone: 410", "403 Forbidden") --
# never as bare substrings, so digits inside longer numbers (LJ post
# IDs in URLs like /140404.html) cannot misclassify a failure.
_STATUS_CODE_TEXT_RE = re.compile(
    r"\b(?:http|status|code)[^0-9]{0,3}(404|410|401|403)\b"
    r"|\b(404|410|401|403)\s*[:\-]"
    r"|[:=]\s*(404|410|401|403)\b"
    r"|\b(404|410|401|403)\b(?=\s+(?:unauthorized|forbidden|"
    r"not\s+found|gone)\b)",
    re.IGNORECASE)


def _text_status_code(text) -> Optional[int]:
    """Explicitly phrased HTTP status code in failure text, or None."""
    match = _STATUS_CODE_TEXT_RE.search(str(text or ""))
    if match is None:
        return None
    return int(next(g for g in match.groups() if g))


_SUSPECT_MARKERS = ("selector", "entry", "layout", "unexpected")


def _parse_iso_datetime(value):
    """Parse an ISO-8601 string/datetime to an aware datetime, or None."""
    if isinstance(value, datetime.datetime):
        dt = value
    elif isinstance(value, str) and value:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def classify_failure(fmt, *, status=None, exception=None,
                     message="") -> str:
    """Classify a per-format failure into a ``FAILURE_KINDS`` value.

    Order: permanent (404/410), blocked (401/403 markers), transient
    status (408/425/429/5xx), suspect markers, then exception-type
    fallback. The default kind is ``transient``.
    """
    try:
        status_code = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_code = None
    text = str(message or "")
    if exception is not None:
        text = f"{text} {exception}".strip()
    lowered = text.lower()
    text_code = _text_status_code(text)
    if status_code in (404, 410) or text_code in (404, 410):
        return "permanent"
    if status_code in (401, 403) or text_code in (401, 403) or any(
            marker in lowered for marker in _BLOCKED_MARKERS):
        return "blocked"
    if status_code in (408, 425, 429) or (
            status_code is not None and 500 <= status_code < 600):
        return "transient"
    if any(marker in lowered for marker in _SUSPECT_MARKERS):
        return "suspect"
    if isinstance(exception, (OSError, TimeoutError)):
        return "transient"
    if exception is not None and "Timeout" in type(exception).__name__:
        return "transient"
    return "transient"


def failure_backoff_seconds(attempts) -> int:
    """Exponential retry backoff in seconds, capped at 3600."""
    try:
        attempts = int(attempts)
    except (TypeError, ValueError):
        attempts = 1
    attempts = max(1, attempts)
    return int(min(RETRY_DELAY * (2 ** (attempts - 1)), 3600))


def _remove_legacy_failed(checkpoint, url) -> None:
    """Remove url (string or dict entries) from the legacy failed list."""
    if not url:
        return
    failed = checkpoint.get("failed") if isinstance(checkpoint, dict) \
        else None
    if not isinstance(failed, list):
        return
    _record_tombstone(checkpoint, "failed", url)
    checkpoint["failed"] = [
        entry for entry in failed
        if entry != url
        and not (isinstance(entry, dict) and entry.get("url") == url)
    ]


def record_format_failure(checkpoint, post_id, url, fmt, error,
                          kind=None, status=None, exception=None,
                          now=None, now_iso=None) -> None:
    """Record one per-format failure in ``checkpoint['post_failures']``.

    Creates/updates the post entry and its format record (attempts
    incremented, last error/try stored, ``next_retry_at`` scheduled
    with exponential backoff for transient/suspect kinds only), and
    maintains the legacy ``failed`` list (plain url strings) for
    compatibility. ``now`` is an ISO-8601 string (default: current
    UTC time); ``now_iso`` is accepted as an alias.
    """
    if now is None and now_iso is not None:
        now = now_iso
    if callable(now):
        now = now()
    if isinstance(now, datetime.datetime):
        now_str = now.isoformat()
    elif isinstance(now, str) and now:
        now_str = now
    else:
        now_str = datetime.datetime.now(
            datetime.timezone.utc).isoformat()
    url_str = str(url or "")
    pid = str(post_id) if post_id else post_identity_key(
        {"url": url_str})
    _discard_tombstone(checkpoint, "failures", f"{pid}|{fmt}")
    if url_str:
        _discard_tombstone(checkpoint, "failed", url_str)
    if kind is None:
        kind = classify_failure(fmt, status=status,
                                exception=exception,
                                message=str(error))
    if kind not in FAILURE_KINDS:
        kind = "transient"
    entries = checkpoint.get("post_failures")
    if not isinstance(entries, dict):
        entries = {}
        checkpoint["post_failures"] = entries
    rec = entries.get(pid)
    if not isinstance(rec, dict):
        rec = {"url": url_str, "first_failed": now_str, "formats": {}}
        entries[pid] = rec
    formats = rec.get("formats")
    if not isinstance(formats, dict):
        formats = {}
        rec["formats"] = formats
    rec["url"] = url_str or rec.get("url", "") or ""
    rec.setdefault("first_failed", now_str)
    fmt_rec = formats.get(fmt)
    if not isinstance(fmt_rec, dict):
        fmt_rec = {"kind": kind, "attempts": 0, "last_error": "",
                   "last_try": "", "next_retry_at": None}
        formats[fmt] = fmt_rec
    try:
        attempts = int(fmt_rec.get("attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    attempts += 1
    fmt_rec["kind"] = kind
    fmt_rec["attempts"] = attempts
    fmt_rec["last_error"] = str(error)[:500]
    fmt_rec["last_try"] = now_str
    if kind in ("transient", "suspect"):
        base = _parse_iso_datetime(now_str)
        if base is None:
            fmt_rec["next_retry_at"] = None
        else:
            nxt = base + datetime.timedelta(
                seconds=failure_backoff_seconds(attempts))
            fmt_rec["next_retry_at"] = nxt.isoformat()
    else:
        fmt_rec["next_retry_at"] = None
    legacy = checkpoint.get("failed")
    if not isinstance(legacy, list):
        legacy = []
        checkpoint["failed"] = legacy
    if url_str and not any(
            entry == url_str
            or (isinstance(entry, dict)
                and entry.get("url") == url_str)
            for entry in legacy):
        legacy.append(url_str)


def clear_format_failure(checkpoint, post_id, fmt) -> None:
    """Remove one format's failure record for a post.

    When the post's ``formats`` become empty, the post entry is
    removed and its url is dropped from the legacy ``failed`` list.
    """
    if not isinstance(checkpoint, dict) or not post_id:
        return
    entries = checkpoint.get("post_failures")
    if not isinstance(entries, dict):
        return
    pid = str(post_id)
    rec = entries.get(pid)
    if not isinstance(rec, dict):
        return
    formats = rec.get("formats")
    if isinstance(formats, dict):
        if fmt in formats:
            del formats[fmt]
            _record_tombstone(checkpoint, "failures", f"{pid}|{fmt}")
    else:
        formats = {}
    if not formats:
        url = str(rec.get("url", "") or "")
        entries.pop(pid, None)
        _remove_legacy_failed(checkpoint, url)


def failure_retry_due(fmt_rec, now=None) -> bool:
    """True if a format record is due for retry at ``now``.

    Permanent/blocked records are never due; transient/suspect
    records are due once ``next_retry_at`` is reached (or
    immediately when it is None).
    """
    if not isinstance(fmt_rec, dict):
        return False
    if "formats" in fmt_rec and "kind" not in fmt_rec:
        formats = fmt_rec.get("formats")
        if not isinstance(formats, dict):
            return False
        return any(failure_retry_due(rec, now=now)
                   for rec in formats.values())
    if fmt_rec.get("kind") in ("permanent", "blocked"):
        return False
    next_retry_at = fmt_rec.get("next_retry_at")
    if not next_retry_at:
        return True
    due_dt = _parse_iso_datetime(next_retry_at)
    if due_dt is None:
        return True
    now_dt = _parse_iso_datetime(now) if now is not None else None
    if now_dt is None:
        now_dt = datetime.datetime.now(datetime.timezone.utc)
    return due_dt <= now_dt


def _missing_formats_all_permanent(checkpoint, post_id, missing) -> bool:
    """True if every missing format has a permanent ledger record.

    Used by the normal-run permanent skip (issue #9 item 1): such a
    post's source is gone and reopening it can only 404 again.
    """
    if not missing or not isinstance(checkpoint, dict):
        return False
    entries = checkpoint.get("post_failures")
    rec = entries.get(str(post_id)) if isinstance(entries, dict) else None
    formats = rec.get("formats") if isinstance(rec, dict) else None
    if not isinstance(formats, dict):
        return False
    return all(
        isinstance(formats.get(fmt), dict)
        and formats[fmt].get("kind") == "permanent"
        for fmt in missing)


def _pending_failure_lines(checkpoint_or_failures) -> list:
    """Render the ``Pending failures:`` summary section lines."""
    failures = None
    if isinstance(checkpoint_or_failures, dict):
        inner = checkpoint_or_failures.get("post_failures")
        failures = inner if isinstance(inner, dict) \
            else checkpoint_or_failures
    if not failures:
        return []
    per_kind = {}
    for pid, rec in failures.items():
        if not isinstance(rec, dict):
            continue
        formats = rec.get("formats")
        if not isinstance(formats, dict):
            continue
        for fmt, fmt_rec in formats.items():
            if not isinstance(fmt_rec, dict):
                continue
            kind = fmt_rec.get("kind") or "transient"
            bucket = per_kind.setdefault(
                kind, {"posts": set(), "formats": {}})
            bucket["posts"].add(pid)
            bucket["formats"][fmt] = bucket["formats"].get(fmt, 0) + 1
    if not per_kind:
        return []
    fmt_order = ("pdf", "pdfa", "md", "epub", "warc")
    kind_order = ("transient", "permanent", "blocked", "suspect")
    ordered_kinds = [k for k in kind_order if k in per_kind]
    ordered_kinds += sorted(k for k in per_kind if k not in kind_order)
    lines = ["Pending failures:"]
    for kind in ordered_kinds:
        bucket = per_kind[kind]
        fmt_names = [f for f in fmt_order if f in bucket["formats"]]
        fmt_names += [f for f in sorted(bucket["formats"])
                      if f not in fmt_order]
        fmt_parts = ", ".join(
            f"{fmt}: {bucket['formats'][fmt]}" for fmt in fmt_names)
        lines.append(
            f"  {kind}: {len(bucket['posts'])} posts ({fmt_parts})")
    return lines


# -------------------- Checkpoint lock + merge --------------------

_DONE_LIST_KEYS = ("pdf_done", "md_done", "warc_done", "pdfa_done",
                   "checked")
_CHECKPOINT_LIST_KEYS = ("posts", "epub_data", "failed") \
    + _DONE_LIST_KEYS
_CHECKPOINT_DICT_KEYS = ("meta", "months", "post_failures",
                         "artifacts", "pending_revisions", "tombstones")
_CHECKPOINT_KNOWN_KEYS = frozenset(
    ("schema",) + _CHECKPOINT_LIST_KEYS + _CHECKPOINT_DICT_KEYS)


def _int_or_zero(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


_TOMBSTONE_SECTIONS = ("failed", "failures", "pending")


def _normalize_tombstones(cp) -> dict:
    out = {sec: {} for sec in _TOMBSTONE_SECTIONS}
    root = cp.get("tombstones") if isinstance(cp, dict) else None
    if isinstance(root, dict):
        for sec, values in root.items():
            if sec in out and isinstance(values, dict):
                out[sec] = {str(k): v for k, v in values.items() if isinstance(v, str)}
    return out


def _tombstone_entry_ts(cp, section, key):
    """Timestamp of the entry a tombstone is about to clear."""
    if not isinstance(cp, dict):
        return ""
    if section == "pending":
        rec = (cp.get("pending_revisions") or {}).get(str(key))
        return _ts_or_empty(rec.get("captured_at")) \
            if isinstance(rec, dict) else ""
    if section == "failures":
        pid, separator, fmt = str(key).partition("|")
        if not separator:
            return ""
        rec = (cp.get("post_failures") or {}).get(pid)
        formats = rec.get("formats") if isinstance(rec, dict) else None
        entry = formats.get(fmt) if isinstance(formats, dict) else None
        return _ts_or_empty(entry.get("last_try")) \
            if isinstance(entry, dict) else ""
    if section == "failed":
        for entry in cp.get("failed") or []:
            entry_key = _entry_url_key(entry) \
                if "_entry_url_key" in globals() else None
            if entry_key and entry_key[1] == str(key):
                if isinstance(entry, dict):
                    return _ts_or_empty(entry.get("last_try")) \
                        or _ts_or_empty(entry.get("ts"))
                return ""
    return ""


def _next_second_iso(value):
    try:
        parsed = datetime.datetime.strptime(
            str(value), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return _utc_now_iso()
    return (parsed + datetime.timedelta(seconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _record_tombstone(cp, section, key) -> None:  # persist clear at now
    if not isinstance(cp, dict) or section not in _TOMBSTONE_SECTIONS: return
    root = cp.setdefault("tombstones", {})
    if not isinstance(root, dict):
        root = cp["tombstones"] = {}
    values = root.setdefault(section, {})
    if not isinstance(values, dict):
        values = root[section] = {}
    now = _utc_now_iso()
    entry_ts = _tombstone_entry_ts(cp, section, key)
    if entry_ts and now <= entry_ts:
        # A local clear recorded in the same second as the entry needs
        # to be strictly newer to survive the merge. Manual/peer
        # tombstones with equal timestamps still lose ties (the
        # review13 #32 tie rule lives in _tombstone_drops).
        now = _next_second_iso(entry_ts)
    values[str(key)] = now


def _discard_tombstone(cp, section, key) -> None:  # re-recorded; never creates key
    root = cp.get("tombstones") if isinstance(cp, dict) else None
    if isinstance(root, dict) and isinstance(root.get(section), dict): root[section].pop(str(key), None)


def _ts_or_empty(value) -> str:
    """ISO timestamp for string comparison; missing/non-str is ''."""
    return value if isinstance(value, str) else ""


def _locking_module():
    try:
        import fcntl
        return fcntl
    except ImportError:
        import msvcrt
        return msvcrt


def _lock_file(fh, nb=False):
    """Lock fh exclusively; False iff nb and the lock would block."""
    mod = None
    try:
        mod = _locking_module()
        if hasattr(mod, "flock"):
            mod.flock(fh.fileno(),
                      mod.LOCK_EX | (mod.LOCK_NB if nb else 0))
        else:
            fh.seek(0)
            mod.locking(fh.fileno(),
                        mod.LK_NBLCK if nb else mod.LK_LOCK, 1)
    except ImportError:
        raise RuntimeError(
            "advisory locking unavailable (no fcntl/msvcrt)") from None
    except OSError as e:
        win = mod is not None and not hasattr(mod, "flock")
        if nb and (win or isinstance(e, BlockingIOError)
                   or e.errno in (errno.EAGAIN, errno.EACCES)):
            return False
        if nb:
            raise
        raise RuntimeError(f"cannot lock checkpoint: {e}") from e
    return True


def _unlock_file(fh):
    mod = _locking_module()
    if hasattr(mod, "flock"):
        mod.flock(fh.fileno(), mod.LOCK_UN)
    else:
        fh.seek(0)
        mod.locking(fh.fileno(), mod.LK_UNLCK, 1)


@contextmanager
def _checkpoint_lock(base_dir):
    """Exclusive checkpoint lock (fail-closed: RuntimeError)."""
    lock_file = open(Path(base_dir) / (CHECKPOINT_FILE + ".lock"), "a+")
    try:
        _lock_file(lock_file)
        yield
    finally:
        try:
            _unlock_file(lock_file)
        except Exception:
            pass
        lock_file.close()


# -------------------- Per-post process claims --------------------
# Stable flock files in <base>/.claims/: the OS releases the lock
# when the holder's fd closes (crash/kill included), so there is
# no heartbeat, staleness or takeover race. Files never deleted.
_OWN_CLAIMS: dict[Path, object] = {}
# PID owning the process-local registry above. fork() copies the
# registry and the open file descriptions, so a child must never
# treat the parent's entries as its own.
_OWN_CLAIMS_PID: Optional[int] = None


def _discard_inherited_claims() -> None:
    """Close inherited claim fds without changing their flock state."""
    for fh in list(_OWN_CLAIMS.values()):
        try:
            fh.close()
        except BaseException:
            pass
    _OWN_CLAIMS.clear()


def _claim_registry_after_fork() -> None:
    """after_in_child: drop the parent's claims, adopt the child PID."""
    global _OWN_CLAIMS_PID
    try:
        _discard_inherited_claims()
    except BaseException:
        pass
    try:
        _OWN_CLAIMS_PID = os.getpid()
    except BaseException:
        pass


def _ensure_claim_registry_owner() -> None:
    """Discard entries inherited across fork (no at-fork hook case)."""
    global _OWN_CLAIMS_PID
    pid = os.getpid()
    if _OWN_CLAIMS_PID == pid:
        return
    _discard_inherited_claims()
    _OWN_CLAIMS_PID = pid


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_claim_registry_after_fork)


def _claims_logger():
    return logger or logging.getLogger(__name__)


def _claim_path(base_dir, identity) -> Path:
    """Stable short claim lock-file path for an identity string."""
    digest = hashlib.sha256(
        str(identity).encode("utf-8")).hexdigest()[:32]
    return Path(base_dir) / ".claims" / f"{digest}.lock"


def _cleanup_legacy_claim_files(base_dir) -> None:
    """Best-effort unlink of pre-flock *.claim lease litter."""
    try:
        for path in (Path(base_dir) / ".claims").glob("*.claim"):
            try:
                path.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _acquire_post_claim_once(base_dir, identity, pid=None) -> str:
    """One non-blocking flock attempt; OSError propagates."""
    _ensure_claim_registry_owner()
    path = _claim_path(base_dir, identity)
    if path in _OWN_CLAIMS:
        return "acquired"
    (Path(base_dir) / ".claims").mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    try:
        locked = _lock_file(fh, nb=True)
    except BaseException:
        fh.close()
        raise
    if not locked:
        fh.close()
        return "busy"
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps(
            {"pid": pid or os.getpid(), "started_at": _utc_now_iso()}))
        fh.flush()
    except Exception as e:
        _claims_logger().debug(f"claim diagnostic write failed: {e}")
    _OWN_CLAIMS[path] = fh
    return "acquired"


def _claim_poll_seconds(value=None) -> float:
    """Clamp a claim poll interval to the required 2-5 second band."""
    if value is None:
        value = LJ_CLAIM_POLL_SECONDS
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = 3.0
    return min(5.0, max(2.0, value))


def _claim_owner_pid(base_dir, identity):
    """PID recorded in a claim file, or None when unknown/dead."""
    try:
        raw = _claim_path(base_dir, identity).read_text(
            encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
        pid = int(data.get("pid") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return pid
    except OSError:
        return None
    return pid


def acquire_post_claim(base_dir, identity, pid=None,
                       wait_seconds=0, poll_seconds=None) -> str:
    """Flock-claim identity: 'acquired' | 'busy'; OSError propagates.

    ``wait_seconds`` defaults to 0 so existing callers keep the
    immediate skip contract. A caller that opts in (the reclaim pass,
    review13 #32) polls a neighbouring live owner until it releases or
    the timeout expires; only then is 'busy' returned. Waiting never
    records a failure by itself.
    """
    if wait_seconds is None:
        wait_seconds = LJ_CLAIM_WAIT_SECONDS
    try:
        wait_seconds = max(0.0, float(wait_seconds))
    except (TypeError, ValueError):
        wait_seconds = 0.0
    poll = _claim_poll_seconds(poll_seconds)
    deadline = time.monotonic() + wait_seconds
    while True:
        result = _acquire_post_claim_once(base_dir, identity, pid)
        if result != "busy":
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "busy"
        # busy means the kernel flock is held; the PID diagnostic is
        # informational only (empty/stale diagnostics must not shorten
        # a bounded wait, review14 #36).
        owner = _claim_owner_pid(base_dir, identity)
        label = f"owned by {owner}" if owner is not None \
            else "with unknown/dead diagnostic"
        _claims_logger().debug(
            f"Waiting for post claim {identity} {label} "
            f"({remaining:.0f}s left)")
        time.sleep(min(poll, remaining))


async def acquire_post_claim_async(base_dir, identity, pid=None,
                                   wait_seconds=None,
                                   poll_seconds=None) -> str:
    """Async claim poll used by the reclaim pass.

    Sleeps with ``asyncio.sleep`` so Playwright tasks stay responsive
    while a neighbouring archive process finishes its post. The
    synchronous attempt (and its fork-safe registry handling) is
    delegated to :func:`acquire_post_claim`.
    """
    if wait_seconds is None:
        wait_seconds = LJ_CLAIM_WAIT_SECONDS
    try:
        wait_seconds = max(0.0, float(wait_seconds))
    except (TypeError, ValueError):
        wait_seconds = 0.0
    poll = _claim_poll_seconds(poll_seconds)
    deadline = time.monotonic() + wait_seconds
    while True:
        result = acquire_post_claim(
            base_dir, identity, pid, wait_seconds=0)
        if result != "busy":
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "busy"
        owner = _claim_owner_pid(base_dir, identity)
        label = f"owned by {owner}" if owner is not None \
            else "with unknown/dead diagnostic"
        _claims_logger().debug(
            f"Waiting for post claim {identity} {label} "
            f"({remaining:.0f}s left)")
        await asyncio.sleep(min(poll, remaining))


def _release_claim_path(path) -> None:
    _ensure_claim_registry_owner()
    fh = _OWN_CLAIMS.pop(path, None)
    if fh is None:
        return
    try:
        _unlock_file(fh)
    except Exception as e:
        _claims_logger().debug(f"claim unlock failed: {e}")
    try:
        fh.close()
    except Exception:
        pass


def release_post_claim(base_dir, identity, pid=None) -> None:
    """Unlock + close our claim (never unlinks, never raises)."""
    _ensure_claim_registry_owner()
    _release_claim_path(_claim_path(base_dir, identity))


def _release_all_own_claims() -> None:
    _ensure_claim_registry_owner()
    for path in list(_OWN_CLAIMS):
        _release_claim_path(path)


def _copy_for_merge(cp) -> dict:
    """Deep-copy a checkpoint for merging (private keys by ref)."""
    if not isinstance(cp, dict):
        return {}
    out = {}
    for key, value in cp.items():
        if isinstance(key, str) and key.startswith("_"):
            out[key] = value
        else:
            out[key] = copy.deepcopy(value)
    return out


def _normalized_for_merge(cp: dict) -> dict:
    """Known keys of a checkpoint with load-style type defaults."""
    out = {"schema": 2}
    schema = cp.get("schema")
    if isinstance(schema, int) and not isinstance(schema, bool):
        out["schema"] = schema
    for key in _CHECKPOINT_DICT_KEYS:
        value = cp.get(key)
        out[key] = value if isinstance(value, dict) else {}
    for key in _CHECKPOINT_LIST_KEYS:
        value = cp.get(key)
        out[key] = value if isinstance(value, list) else []
    return out


def _union_values(disk_list, memory_list) -> list:
    """Union preserving disk order, then memory-only extras."""
    out = []
    seen = set()
    seen_unhashable = []
    for item in list(disk_list) + list(memory_list):
        try:
            hash(item)
        except TypeError:
            if item not in seen_unhashable:
                seen_unhashable.append(item)
                out.append(item)
            continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _union_keyed_lists(disk_list, memory_list, key_fn) -> list:
    """Union keyed lists; memory entries win duplicate keys."""
    out = []
    index = {}
    for item in disk_list:
        key = key_fn(item)
        if key is not None and key in index:
            continue
        if key is not None:
            index[key] = len(out)
        out.append(item)
    for item in memory_list:
        key = key_fn(item)
        if key is not None and key in index:
            out[index[key]] = item
        else:
            if key is not None:
                index[key] = len(out)
            out.append(item)
    return out


def _entry_url_key(entry):
    if isinstance(entry, dict):
        url = entry.get("url")
    elif isinstance(entry, str):
        url = entry
    else:
        url = None
    return ("url", url) if isinstance(url, str) and url else None


def _epub_data_key(entry):
    if not isinstance(entry, dict):
        return None
    if entry.get("id") is not None:
        return ("id", str(entry["id"]))
    return _entry_url_key(entry)


def _merge_meta(disk_meta, memory_meta) -> dict:
    meta = copy.deepcopy(disk_meta)
    for key, value in memory_meta.items():
        if key != "username" and value is not None:
            meta[key] = copy.deepcopy(value)
    disk_user = disk_meta.get("username")
    memory_user = memory_meta.get("username")
    if isinstance(disk_user, str) and disk_user.strip():
        meta["username"] = disk_user
    elif isinstance(memory_user, str) and memory_user.strip():
        meta["username"] = memory_user
    elif "username" in memory_meta:
        meta["username"] = copy.deepcopy(memory_user)
    elif "username" in disk_meta:
        meta["username"] = copy.deepcopy(disk_user)
    else:
        meta.pop("username", None)
    return meta


def _merge_known_entry(disk_entry, memory_entry):
    """Known-post merge: later last_seen wins; first_seen = earlier."""
    if not isinstance(disk_entry, dict) \
            or not isinstance(memory_entry, dict):
        return copy.deepcopy(memory_entry)
    if _ts_or_empty(memory_entry.get("last_seen")) >= \
            _ts_or_empty(disk_entry.get("last_seen")):
        winner = memory_entry
    else:
        winner = disk_entry
    out = copy.deepcopy(winner)
    first_seens = [fs for fs in (
        _ts_or_empty(disk_entry.get("first_seen")),
        _ts_or_empty(memory_entry.get("first_seen"))) if fs]
    if first_seens:
        out["first_seen"] = min(first_seens)
    return out


def _later_record(disk_rec, memory_rec, ts_key):
    """Whole record with the later ``ts_key`` timestamp (tie: memory)."""
    if isinstance(disk_rec, dict) and isinstance(memory_rec, dict):
        if _ts_or_empty(memory_rec.get(ts_key)) >= \
                _ts_or_empty(disk_rec.get(ts_key)):
            return copy.deepcopy(memory_rec)
        return copy.deepcopy(disk_rec)
    if isinstance(memory_rec, dict):
        return copy.deepcopy(memory_rec)
    if isinstance(disk_rec, dict):
        return copy.deepcopy(disk_rec)
    return copy.deepcopy(memory_rec) if memory_rec is not None \
        else copy.deepcopy(disk_rec)


def _merge_month(disk_month, memory_month) -> dict:
    disk_month = disk_month if isinstance(disk_month, dict) else {}
    memory_month = memory_month if isinstance(memory_month, dict) else {}
    disk_known = disk_month.get("known_posts")
    disk_known = disk_known if isinstance(disk_known, dict) else {}
    memory_known = memory_month.get("known_posts")
    memory_known = memory_known if isinstance(memory_known, dict) else {}
    known = {}
    for pid, entry in disk_known.items():
        known[pid] = copy.deepcopy(entry)
    for pid, entry in memory_known.items():
        if pid in known:
            known[pid] = _merge_known_entry(disk_known[pid], entry)
        else:
            known[pid] = copy.deepcopy(entry)
    merged = {"known_posts": known}
    merged["last_success"] = _later_record(
        disk_month.get("last_success"),
        memory_month.get("last_success"), "fetched_at")
    # last_attempt: later last_try wins; attempts = max of both.
    disk_attempt = disk_month.get("last_attempt")
    memory_attempt = memory_month.get("last_attempt")
    attempt = _later_record(disk_attempt, memory_attempt, "last_try")
    if isinstance(attempt, dict):
        values = [_int_or_zero(rec.get("attempts"))
                  for rec in (disk_attempt, memory_attempt)
                  if isinstance(rec, dict) and "attempts" in rec]
        if values:
            attempt["attempts"] = max(values)
    merged["last_attempt"] = attempt
    for source in (disk_month, memory_month):
        for key, value in source.items():
            if key not in ("known_posts", "last_success", "last_attempt"):
                merged[key] = copy.deepcopy(value)
    return merged


def _merge_per_post_dicts(disk_dict, memory_dict, merge_fn) -> dict:
    """Union per-post dicts; merge_fn resolves duplicate post keys."""
    merged = {}
    for pid, rec in disk_dict.items():
        merged[pid] = copy.deepcopy(rec)
    for pid, rec in memory_dict.items():
        if pid in merged:
            merged[pid] = merge_fn(disk_dict[pid], rec)
        else:
            merged[pid] = copy.deepcopy(rec)
    return merged


def _format_failure_winner(disk_rec, memory_rec):
    """More attempts wins; tie -> later last_try -> memory."""
    if isinstance(disk_rec, dict) and isinstance(memory_rec, dict):
        disk_att = _int_or_zero(disk_rec.get("attempts"))
        memory_att = _int_or_zero(memory_rec.get("attempts"))
        if memory_att > disk_att:
            return copy.deepcopy(memory_rec)
        if disk_att > memory_att:
            return copy.deepcopy(disk_rec)
        if _ts_or_empty(memory_rec.get("last_try")) >= \
                _ts_or_empty(disk_rec.get("last_try")):
            return copy.deepcopy(memory_rec)
        return copy.deepcopy(disk_rec)
    if isinstance(memory_rec, dict):
        return copy.deepcopy(memory_rec)
    if isinstance(disk_rec, dict):
        return copy.deepcopy(disk_rec)
    return copy.deepcopy(memory_rec)


def _failure_score(rec):
    formats = rec.get("formats") if isinstance(rec, dict) else None
    if not isinstance(formats, dict):
        return (0, "")
    attempts = 0
    last_try = ""
    for frec in formats.values():
        if isinstance(frec, dict):
            attempts = max(attempts, _int_or_zero(frec.get("attempts")))
            last_try = max(last_try, _ts_or_empty(frec.get("last_try")))
    return (attempts, last_try)


def _merge_post_failure(disk_rec, memory_rec, cleared_fmts=()):
    """Per-format winner takes each format; non-format keys (url,
    first_failed, ...) come from the overall winner record (more
    attempts, then later last_try, then memory), falling back to
    the other side when the winner lacks the key. Disk formats in
    ``cleared_fmts`` (tombstoned by this process) are excluded."""
    if not isinstance(disk_rec, dict) \
            or not isinstance(memory_rec, dict):
        return copy.deepcopy(memory_rec)
    disk_formats = disk_rec.get("formats")
    disk_formats = disk_formats if isinstance(disk_formats, dict) else {}
    cleared = {str(fmt) for fmt in cleared_fmts}
    disk_formats = {fmt: frec for fmt, frec in disk_formats.items()
                    if str(fmt) not in cleared}
    memory_formats = memory_rec.get("formats")
    memory_formats = memory_formats \
        if isinstance(memory_formats, dict) else {}
    merged_formats = {}
    for fmt, frec in disk_formats.items():
        merged_formats[fmt] = copy.deepcopy(frec)
    for fmt, frec in memory_formats.items():
        if fmt in merged_formats:
            merged_formats[fmt] = _format_failure_winner(
                disk_formats[fmt], frec)
        else:
            merged_formats[fmt] = copy.deepcopy(frec)
    disk_view = dict(disk_rec, formats=disk_formats)
    if _failure_score(memory_rec) >= _failure_score(disk_view):
        winner, loser = memory_rec, disk_view
    else:
        winner, loser = disk_view, memory_rec
    merged = {}
    for source in (loser, winner):
        for key, value in source.items():
            if key != "formats":
                merged[key] = copy.deepcopy(value)
    merged["formats"] = merged_formats
    return merged


def _merge_post_failures(disk_pf, memory_pf, cleared) -> dict:
    """Union per-post failure ledgers honouring format tombstones."""
    merged = {}
    for pid, disk_rec in disk_pf.items():
        cleared_fmts = {fmt for (owner, fmt) in cleared
                        if owner == str(pid)}
        if pid in memory_pf:
            merged[pid] = _merge_post_failure(
                disk_rec, memory_pf[pid], cleared_fmts)
            continue
        if cleared_fmts:
            if not isinstance(disk_rec, dict):
                continue
            formats = disk_rec.get("formats")
            formats = formats if isinstance(formats, dict) else {}
            remaining = {fmt: copy.deepcopy(frec)
                         for fmt, frec in formats.items()
                         if str(fmt) not in cleared_fmts}
            if not remaining:
                # Every format deliberately cleared: post is gone.
                continue
            merged[pid] = dict(disk_rec, formats=remaining)
        else:
            merged[pid] = copy.deepcopy(disk_rec)
    for pid, memory_rec in memory_pf.items():
        if pid not in merged:
            merged[pid] = copy.deepcopy(memory_rec)
    return merged


def _merge_artifact_entry(disk_entry, memory_entry):
    """Record with the later generated_at wins (tie: memory)."""
    if isinstance(disk_entry, dict) and isinstance(memory_entry, dict):
        if _ts_or_empty(memory_entry.get("generated_at")) >= \
                _ts_or_empty(disk_entry.get("generated_at")):
            return copy.deepcopy(memory_entry)
        return copy.deepcopy(disk_entry)
    if isinstance(memory_entry, dict):
        return copy.deepcopy(memory_entry)
    if isinstance(disk_entry, dict):
        return copy.deepcopy(disk_entry)
    return copy.deepcopy(memory_entry)


def _merge_artifacts_for_post(disk_per, memory_per):
    if not isinstance(disk_per, dict) \
            or not isinstance(memory_per, dict):
        return copy.deepcopy(memory_per)
    merged = {}
    for source in (disk_per, memory_per):
        for key, value in source.items():
            if not isinstance(value, dict):
                merged[key] = copy.deepcopy(value)
    for fmt, entry in disk_per.items():
        if isinstance(entry, dict):
            merged[fmt] = copy.deepcopy(entry)
    for fmt, entry in memory_per.items():
        if fmt in merged and isinstance(entry, dict):
            merged[fmt] = _merge_artifact_entry(disk_per[fmt], entry)
        elif isinstance(entry, dict):
            merged[fmt] = copy.deepcopy(entry)
    return merged


def _tombstone_drops(tomb_ts, entry_ts) -> bool:
    """True only when a tombstone is strictly newer than the entry.

    A tie is deliberately kept: at second resolution a tombstone and a
    neighbouring process's write can share the same timestamp, and the
    review13 #32 requirement is that a tombstone never silently erases
    that write. Missing timestamps are the oldest possible value, so a
    tombstone still clears legacy entries without a timestamp.
    """
    if not isinstance(tomb_ts, str) or not tomb_ts:
        return False
    if not isinstance(entry_ts, str):
        entry_ts = ""
    return tomb_ts > entry_ts


def _prune_tombstones(tombstones, max_per_section=None) -> dict:
    """Bound each tombstone section to its newest N entries.

    Keeps the checkpoint small without age-expiring a marker whose
    stale peers might still be online. Ordering is deterministic
    ``(timestamp, key)`` descending, so concurrent writers converge on
    the same retained set. Unknown sections are preserved.
    """
    if not isinstance(tombstones, dict):
        return tombstones
    cap = LJ_TOMBSTONE_MAX_PER_SECTION if max_per_section is None \
        else max(1, int(max_per_section))
    pruned = {}
    for section, values in tombstones.items():
        if not isinstance(values, dict):
            pruned[section] = values
            continue
        if len(values) <= cap:
            pruned[section] = dict(values)
            continue
        ranked = sorted(
            ((str(key), ts) for key, ts in values.items()),
            key=lambda item: (str(item[1]), item[0]),
            reverse=True)
        pruned[section] = dict(sorted(ranked[:cap]))
    return pruned


def _filter_tombstoned_failed(entries, tomb_failed):
    out = []
    for entry in entries:
        key = _entry_url_key(entry)
        entry_ts = (_ts_or_empty(entry.get("last_try")) or _ts_or_empty(entry.get("ts"))) if isinstance(entry, dict) else ""
        if not key or not _tombstone_drops(tomb_failed.get(key[1]), entry_ts):
            out.append(entry)
    return out


def _filter_tombstoned_post_failures(pf, tomb_failures):
    out = {}
    for pid, rec in pf.items():
        formats = rec.get("formats") if isinstance(rec, dict) else None
        if not isinstance(formats, dict):
            if not any(k.startswith(f"{pid}|") for k in tomb_failures):
                out[pid] = copy.deepcopy(rec)
            continue
        kept = {fmt: copy.deepcopy(f) for fmt, f in formats.items()
                if not _tombstone_drops(tomb_failures.get(f"{pid}|{fmt}"), _ts_or_empty(f.get("last_try")) if isinstance(f, dict) else "")}
        if kept or not formats:
            out[pid] = dict(copy.deepcopy(rec), formats=kept)
    return out


def _filter_tombstoned_pending(pendings, tomb_pending):
    return {pid: copy.deepcopy(rec) for pid, rec in pendings.items()
            if not _tombstone_drops(tomb_pending.get(str(pid)), _ts_or_empty(rec.get("captured_at")) if isinstance(rec, dict) else "")}


def merge_checkpoints(disk: dict, memory: dict) -> dict:
    """Merge two checkpoint dicts into one (pure function).

    ``disk`` is the on-disk state re-read under the checkpoint
    lock; ``memory`` is the calling process's in-memory state.
    Union-style rules keep concurrent processes from losing each
    other's progress: done-lists union in disk order; legacy
    ``posts``/``failed``/``epub_data`` union by url (epub_data by
    id when present) with memory winning duplicates; ``months``
    merge per month (known_posts union, later last_seen wins,
    first_seen = earlier, last_success = later fetched_at,
    last_attempt = later last_try with attempts = max);
    ``post_failures`` keep per-format winners (more attempts,
    then later last_try); ``artifacts`` keep later generated_at
    per format; ``pending_revisions`` union with later ``captured_at``
    winning (tie: memory). Persisted versioned ``tombstones``
    (disk+memory union, max ts) drop failed / ``identity|format`` /
    pending entries from either side when tombstone ts >= entry ts
    (missing ts = oldest); strictly newer entries survive.
    ``meta`` keeps the
    disk username when non-empty (both processes guard ownership
    at load) and memory's other fields when set; ``schema`` is
    the max. Private "_" keys are session-local: memory's are
    kept, disk's dropped. Unknown top-level keys: memory if
    present, else disk. Neither input is mutated.
    """
    disk_cp = _copy_for_merge(disk)
    memory_cp = _copy_for_merge(memory)
    d = _normalized_for_merge(disk_cp)
    m = _normalized_for_merge(memory_cp)
    tomb = {sec: {} for sec in _TOMBSTONE_SECTIONS}
    for _src in (disk_cp, memory_cp):
        for _sec, _vals in _normalize_tombstones(_src).items():
            for _k, _ts in _vals.items():
                if _ts > tomb[_sec].get(_k, ""): tomb[_sec][_k] = _ts
    merged = {
        "schema": max(d["schema"], m["schema"]),
        "meta": _merge_meta(d["meta"], m["meta"]),
        "months": _merge_per_post_dicts(
            d["months"], m["months"], _merge_month),
        "posts": _union_keyed_lists(d["posts"], m["posts"],
                                    _entry_url_key),
        "pdf_done": _union_values(d["pdf_done"], m["pdf_done"]),
        "md_done": _union_values(d["md_done"], m["md_done"]),
        "epub_data": _union_keyed_lists(d["epub_data"], m["epub_data"],
                                        _epub_data_key),
        "warc_done": _union_values(d["warc_done"], m["warc_done"]),
        "pdfa_done": _union_values(d["pdfa_done"], m["pdfa_done"]),
        "checked": _union_values(d["checked"], m["checked"]),
        "failed": _union_keyed_lists(_filter_tombstoned_failed(d["failed"], tomb["failed"]), _filter_tombstoned_failed(m["failed"], tomb["failed"]), _entry_url_key),
        "post_failures": _merge_post_failures(
            _filter_tombstoned_post_failures(d["post_failures"], tomb["failures"]),
            _filter_tombstoned_post_failures(m["post_failures"], tomb["failures"]), ()),
        "artifacts": _merge_per_post_dicts(
            d["artifacts"], m["artifacts"], _merge_artifacts_for_post),
        # Union by identity; later captured_at wins (tie: memory).
        "pending_revisions": _merge_per_post_dicts(
            _filter_tombstoned_pending(d["pending_revisions"], tomb["pending"]),
            _filter_tombstoned_pending(m["pending_revisions"], tomb["pending"]),
            lambda a, b: _later_record(a, b, "captured_at")),
        # Persisted union, bounded by the deterministic newest-N rule.
        "tombstones": _prune_tombstones(tomb),
    }
    for source in (disk_cp, memory_cp):
        for key, value in source.items():
            if key not in _CHECKPOINT_KNOWN_KEYS \
                    and not (isinstance(key, str)
                             and key.startswith("_")):
                merged[key] = value
    for key, value in memory_cp.items():
        if isinstance(key, str) and key.startswith("_"):
            merged[key] = value
    return merged


def _converge_checkpoint(checkpoint: dict, merged: dict) -> None:
    """Replace ``checkpoint`` contents with ``merged``, in place.

    Equivalent to ``checkpoint.clear(); checkpoint.update(merged)``
    but preserves the identity of nested dicts present on both
    sides, so references held by callers stay attached to the
    live checkpoint instead of pointing at a detached copy.
    """
    for key in list(checkpoint.keys()):
        if key not in merged:
            del checkpoint[key]
    for key, value in merged.items():
        current = checkpoint.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _converge_checkpoint(current, value)
        else:
            checkpoint[key] = value


def _read_raw_checkpoint(path: Path) -> dict:
    """Raw on-disk checkpoint JSON (no migration/normalization).

    Missing, corrupt, or non-object content yields {} so the
    in-memory state wins the merge. Never calls save_checkpoint.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_checkpoint_locked(base_dir: Path, checkpoint: dict) -> None:
    """Save without acquiring the checkpoint lock.

    The caller must already hold ``_checkpoint_lock(base_dir)``
    (a second fd flock would deadlock). Same merge/atomic-write/
    converge semantics as ``save_checkpoint``.
    """
    path = base_dir / CHECKPOINT_FILE
    merged = merge_checkpoints(_read_raw_checkpoint(path), checkpoint)
    merged["tombstones"] = _prune_tombstones(
        merged.get("tombstones") or {})
    # Private in-memory keys (starting with "_") never persist.
    to_save = {
        k: v for k, v in merged.items() if not k.startswith("_")
    }
    tmp_path = path.with_name(
        f"{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(json.dumps(to_save, indent=2, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        try:
            dir_fd = os.open(base_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception as e:
        logger.error(f"Failed to save checkpoint: {e}", exc_info=True)
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    _converge_checkpoint(checkpoint, merged)
    logger.debug("Checkpoint saved")


def save_checkpoint(base_dir: Path, checkpoint: dict) -> None:
    """Save checkpoint atomically, merging with the on-disk state.

    Under an exclusive cross-process lock: re-read the raw
    on-disk checkpoint, merge it with ``checkpoint``
    (``merge_checkpoints``), write the result via a unique temp
    file in the same dir + fsync + os.replace, then converge
    ``checkpoint`` to the merged state. On write failure the
    exception propagates (callers must not report success when
    progress was not persisted) and ``checkpoint`` is left
    unmodified.
    """
    with _checkpoint_lock(base_dir):
        _save_checkpoint_locked(base_dir, checkpoint)


def _ensure_checkpoint_owner(base_dir: Path, checkpoint: dict,
                             username: str, start_year=None,
                             end_year=None) -> bool:
    """Atomically claim a fresh archive for ``username`` at startup.

    Under the checkpoint lock, re-read the RAW on-disk checkpoint:
    a stored foreign owner (canonical compare) refuses (False,
    disk untouched); a stored canonical-equal owner proceeds
    without touching disk; no stored owner persists the initial
    checkpoint NOW (first writer wins — a concurrent second
    process with a different username then sees the stored owner
    at its locked re-check and is refused before downloading).
    Memory is converged by the locked save. Years default to the
    checkpoint meta years (or 0) when not given by the caller.
    """
    path = Path(base_dir) / CHECKPOINT_FILE
    with _checkpoint_lock(base_dir):
        raw = _read_raw_checkpoint(path)
        if foreign_checkpoint_owner(raw, username) is not None:
            return False
        meta = raw.get("meta") if isinstance(raw, dict) else None
        stored = meta.get("username") if isinstance(meta, dict) else None
        if isinstance(stored, str) and stored.strip():
            return True  # canonical-equal owner already on disk
        mem_meta = checkpoint.get("meta") \
            if isinstance(checkpoint, dict) else None
        if not isinstance(mem_meta, dict):
            mem_meta = {}
        if not isinstance(start_year, int) \
                or isinstance(start_year, bool):
            start_year = mem_meta.get("start_year")
            if not isinstance(start_year, int) \
                    or isinstance(start_year, bool):
                start_year = 0
        if not isinstance(end_year, int) \
                or isinstance(end_year, bool):
            end_year = mem_meta.get("end_year")
            if not isinstance(end_year, int) \
                    or isinstance(end_year, bool):
                end_year = 0
        refresh_checkpoint_meta(checkpoint, username,
                                start_year, end_year)
        _save_checkpoint_locked(base_dir, checkpoint)
        return True


# -------------------- Month ledger (schema v2) --------------------

def month_key(year, month) -> str:
    """Return the zero-padded ``YYYY-MM`` key for a year/month."""
    return f"{int(year):04d}-{int(month):02d}"


def post_identity_key(post) -> str:
    """Stable identity for a post dict, canonical across key forms.

    A non-empty ``post_id`` wins; otherwise the numeric ID extracted
    from the URL; otherwise the normalized URL. A legacy ``post_id``
    holding the URL itself (pre-ID merge/migration convention) is
    reduced to its extracted ID so legacy and new entries converge.
    """
    if isinstance(post, dict):
        pid = post.get("post_id")
        url = post.get("url", "") or ""
    else:
        pid = None
        url = ""
    if pid:
        pid_str = str(pid)
        extracted = extract_post_id(pid_str)
        return extracted if extracted is not None else pid_str
    extracted = extract_post_id(str(url))
    if extracted:
        return extracted
    return normalize_url(str(url))


def _month_skeleton() -> dict:
    return {"known_posts": {}, "last_success": None,
            "last_attempt": None}


def _ensure_month(checkpoint: dict, month_key_str: str) -> dict:
    months = checkpoint.get("months")
    if not isinstance(months, dict):
        months = {}
        checkpoint["months"] = months
    month = months.get(month_key_str)
    if not isinstance(month, dict):
        month = _month_skeleton()
        months[month_key_str] = month
        return month
    if not isinstance(month.get("known_posts"), dict):
        month["known_posts"] = {}
    month.setdefault("last_success", None)
    month.setdefault("last_attempt", None)
    return month


def merge_month_posts(checkpoint, month_key_str, observed_posts,
                      fetched_at) -> int:
    """Merge observed posts into a month; return newly added count.

    Absent previously known posts are never deleted. Sets
    ``last_success``/``last_attempt`` for this month.
    """
    month = _ensure_month(checkpoint, month_key_str)
    known = month["known_posts"]
    observed = list(observed_posts) if observed_posts else []
    added = 0
    for post in observed:
        if not isinstance(post, dict):
            continue
        pid = post_identity_key(post)
        prev = known.get(pid)
        if not isinstance(prev, dict):
            prev = None
        # Rekey consolidation: a legacy entry stored under a different
        # key (e.g. its URL) whose dict computes to this identity is
        # the same post — adopt it (keeping its first_seen) and drop
        # the old storage key so no duplicate remains.
        legacy_prev = None
        for stored_key, stored in list(known.items()):
            if stored_key == pid or not isinstance(stored, dict):
                continue
            if post_identity_key(stored) == pid:
                if legacy_prev is None:
                    legacy_prev = stored
                del known[stored_key]
        if prev is None:
            prev = legacy_prev
        is_new = prev is None
        first_seen = (prev or {}).get("first_seen") \
            or (legacy_prev or {}).get("first_seen") or fetched_at
        merged = {
            **(prev or {}),
            **post,
            "post_id": post.get("post_id") or pid,
            "first_seen": first_seen,
            "last_seen": fetched_at,
        }
        known[pid] = merged
        if is_new:
            added += 1
    month["last_success"] = {
        "fetched_at": fetched_at,
        "observed_count": len(observed),
    }
    month["last_attempt"] = {
        "status": "ok",
        "attempts": 0,
        "last_try": fetched_at,
        "error": "",
    }
    return added


def record_month_failure(checkpoint, month_key_str, error,
                         attempted_at) -> None:
    """Record a failed month fetch without touching known data."""
    month = _ensure_month(checkpoint, month_key_str)
    prev_attempt = month.get("last_attempt")
    prev_attempts = 0
    if isinstance(prev_attempt, dict):
        try:
            prev_attempts = int(prev_attempt.get("attempts") or 0)
        except (TypeError, ValueError):
            prev_attempts = 0
    attempts = prev_attempts + 1
    base = _parse_iso_datetime(attempted_at)
    if base is None:
        next_retry_at = None
    else:
        nxt = base + datetime.timedelta(
            seconds=failure_backoff_seconds(attempts))
        next_retry_at = nxt.strftime("%Y-%m-%dT%H:%M:%SZ")
    month["last_attempt"] = {
        "status": "failed",
        "attempts": attempts,
        "last_try": attempted_at,
        "error": str(error),
        "next_retry_at": next_retry_at,
    }


def _due_reference_now(today, now=None):
    """Reference instant for month backoff comparisons.

    ``now`` wins when given; otherwise it is derived from ``today``
    (a datetime is used as-is, a plain date means midnight UTC at
    the start of that day — the convention existing tests use).
    Returns None when neither parses, which callers treat as due.
    """
    if now is not None:
        parsed = _parse_iso_datetime(now)
        if parsed is not None:
            return parsed
        if isinstance(now, datetime.date):
            return datetime.datetime(
                now.year, now.month, now.day,
                tzinfo=datetime.timezone.utc)
    if isinstance(today, datetime.datetime):
        return _parse_iso_datetime(today)
    if isinstance(today, datetime.date):
        return datetime.datetime(
            today.year, today.month, today.day,
            tzinfo=datetime.timezone.utc)
    return _parse_iso_datetime(today)


def month_keys_due(checkpoint, start_year, end_year, today,
                   refresh_months=2, rescan=None, now=None) -> list:
    """Month keys in range due for (re)fetch, newest first.

    Months after today's month are clamped out. A month is due if
    rescan covers it, its failed attempt's ``next_retry_at`` backoff
    has elapsed (compared against ``now``, else derived from
    ``today``) and that failure came after its ``last_success``,
    it has no ``last_success``, or it is within the refresh window
    ending at today's month. A failed month still inside a future
    backoff is not due (even in the window / without success)
    unless rescan covers it. A missing/unparseable
    ``next_retry_at`` on a failed attempt is treated as retry-due
    (legacy rows), subject to the after-success check.
    """
    try:
        refresh = max(0, int(refresh_months))
    except (TypeError, ValueError):
        refresh = 0
    today_index = int(today.year) * 12 + (int(today.month) - 1)
    window_index = today_index - refresh
    threshold = month_key(window_index // 12, window_index % 12 + 1)
    current = month_key(today.year, today.month)
    months = checkpoint.get("months") if isinstance(
        checkpoint, dict) else None
    if not isinstance(months, dict):
        months = {}
    rescan_str = str(rescan) if rescan is not None else None
    reference_now = _due_reference_now(today, now)
    due = []
    for year in range(int(end_year), int(start_year) - 1, -1):
        for month_num in range(12, 0, -1):
            key = month_key(year, month_num)
            if key > current:
                continue
            month = months.get(key)
            last_success = month.get("last_success") \
                if isinstance(month, dict) else None
            has_success = bool(last_success)
            rescan_covers = (
                rescan_str == "all"
                or (rescan_str is not None
                    and rescan_str == str(year)))
            if rescan_covers:
                due.append(key)
                continue
            attempt = month.get("last_attempt") \
                if isinstance(month, dict) else None
            failed = isinstance(attempt, dict) \
                and attempt.get("status") == "failed"
            retry_at = _parse_iso_datetime(
                attempt.get("next_retry_at")) if failed else None
            in_backoff = (
                failed and retry_at is not None
                and reference_now is not None
                and retry_at > reference_now)
            if not failed or not has_success:
                failed_after_success = failed
            else:
                success_at = _parse_iso_datetime(
                    last_success.get("fetched_at")) \
                    if isinstance(last_success, dict) else None
                attempt_at = _parse_iso_datetime(
                    attempt.get("last_try"))
                # Unparseable timestamps: order unknown, so treat the
                # failure as after the success (legacy rows).
                failed_after_success = (
                    success_at is None or attempt_at is None
                    or attempt_at >= success_at)
            retry_due = (
                failed and failed_after_success and not in_backoff
                and (retry_at is None or reference_now is None
                     or retry_at <= reference_now))
            if retry_due or (not in_backoff and not has_success) \
                    or (not in_backoff and key >= threshold):
                due.append(key)
    return due


def _post_year_in_range(post, start_year, end_year) -> bool:
    date_str = str(post.get("date", "") or "")
    year_part = date_str[:4]
    if len(year_part) < 4 or not year_part.isdigit():
        return False
    return int(start_year) <= int(year_part) <= int(end_year)


def known_posts_in_range(checkpoint, start_year, end_year) -> list:
    """Known posts (month ledger, or legacy list) in the year range.

    Sorted by (date, time, url). Posts with an unparseable date
    year are excluded.
    """
    months = checkpoint.get("months") if isinstance(
        checkpoint, dict) else None
    candidates = []
    if isinstance(months, dict) and months:
        for month_key_str in sorted(months):
            month = months[month_key_str]
            if not isinstance(month, dict):
                continue
            known = month.get("known_posts")
            if isinstance(known, dict):
                candidates.extend(
                    p for p in known.values() if isinstance(p, dict))
            elif isinstance(known, list):
                candidates.extend(
                    p for p in known if isinstance(p, dict))
    else:
        legacy = checkpoint.get("posts") if isinstance(
            checkpoint, dict) else None
        if isinstance(legacy, list):
            candidates = [p for p in legacy if isinstance(p, dict)]
    # Dedup by post identity: the same post can be known to two
    # months (e.g. after a date correction). Keep the entry with
    # the latest ``last_seen`` (ISO string compare; missing sorts
    # lowest); on a tie the later entry wins, which — months being
    # iterated in sorted order above — is the later month.
    deduped = {}
    for post in candidates:
        identity = post_identity_key(post)
        prev = deduped.get(identity)
        if prev is None or str(post.get("last_seen") or "") >= str(
                prev.get("last_seen") or ""):
            deduped[identity] = post
    result = [p for p in deduped.values()
              if _post_year_in_range(p, start_year, end_year)]
    result.sort(key=lambda p: (str(p.get("date") or ""),
                               str(p.get("time") or ""),
                               str(p.get("url") or "")))
    return result


def migrate_checkpoint_v2(checkpoint, checkpoint_path):
    """Migrate a v1 (schema-less/1) checkpoint to schema v2.

    Backs up the on-disk file to ``checkpoint.json.v1.bak`` once
    (atomic copy) before mutating anything; a backup failure
    raises RuntimeError so the caller aborts untouched.
    Idempotent: schema-2 checkpoints are returned unchanged.
    """
    if not isinstance(checkpoint, dict):
        return checkpoint
    if checkpoint.get("schema") == 2:
        return checkpoint
    if checkpoint_path is not None:
        path = Path(checkpoint_path)
        if path.exists():
            bak = path.parent / (path.name + ".v1.bak")
            if not bak.exists():
                tmp_path = bak.with_name(
                    f"{bak.name}.tmp.{os.getpid()}."
                    f"{uuid.uuid4().hex}")
                try:
                    payload = path.read_bytes()
                    with open(tmp_path, "wb") as fh:
                        fh.write(payload)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_path, bak)
                except Exception as e:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"checkpoint v1 backup failed: {e}") from e
    checkpoint["schema"] = 2
    meta = checkpoint.get("meta")
    if not isinstance(meta, dict):
        meta = {}
        checkpoint["meta"] = meta
    meta.setdefault("username", "")
    if not isinstance(checkpoint.get("months"), dict):
        checkpoint["months"] = {}
    legacy_posts = checkpoint.get("posts")
    if isinstance(legacy_posts, list):
        for post in legacy_posts:
            if not isinstance(post, dict):
                continue
            date_str = str(post.get("date", "") or "")
            bucket = date_str[:7]
            if not re.fullmatch(r"\d{4}-\d{2}", bucket):
                continue
            month = _ensure_month(checkpoint, bucket)
            pid = post_identity_key(post)
            month["known_posts"][pid] = {
                **post,
                "post_id": post.get("post_id") or pid,
                "first_seen": post.get("first_seen", ""),
                "last_seen": post.get("last_seen", ""),
            }
    post_failures = checkpoint.get("post_failures")
    if not isinstance(post_failures, dict):
        post_failures = {}
        checkpoint["post_failures"] = post_failures
    failed = checkpoint.get("failed")
    if isinstance(failed, list):
        for entry in failed:
            if isinstance(entry, str):
                url = entry
            elif isinstance(entry, dict):
                url = entry.get("url", "") or ""
            else:
                continue
            if not url:
                continue
            url = str(url)
            key = post_identity_key({"url": url})
            post_failures.setdefault(
                key, {"url": url, "first_failed": "", "formats": {}})
    if not isinstance(checkpoint.get("artifacts"), dict):
        checkpoint["artifacts"] = {}
    return checkpoint


# -------------------- Login --------------------
class LoginBlockedError(RuntimeError):
    """Login refused by a captcha/challenge or rejected credentials.

    Distinguishable from a plain False return so callers can record a
    ``blocked`` failure instead of a generic transient one.
    """

    kind = "blocked"

    def __init__(self, message="Login blocked (captcha or rejected "
                               "credentials)"):
        super().__init__(message)
        self.kind = "blocked"


_BLOCKED_PAGE_PHRASES = (
    "complete the captcha", "verify you are human", "are you a robot",
    "robot challenge", "confirm you are not a robot",
    "enter the code shown", "confirm you are over 18",
    "you must be 18 to view", "are you 18",
)
_BLOCKED_WALL_RE = re.compile(r"captcha|challenge", re.IGNORECASE)
_LOGIN_BLOCKED_PHRASES = (
    "invalid username", "invalid password", "incorrect username",
    "incorrect password", "wrong username", "wrong password",
)


def _page_is_blocked_wall(soup) -> bool:
    """True if the page looks like a captcha/challenge wall."""
    for tag in soup.find_all(True):
        classes = tag.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        haystack = " ".join([str(tag.get("id") or "")]
                             + [str(c) for c in classes])
        if _BLOCKED_WALL_RE.search(haystack):
            return True
    text = soup.get_text(" ", strip=True).lower()
    return any(phrase in text for phrase in _BLOCKED_PAGE_PHRASES)


def _login_text_blocked(soup) -> bool:
    if _page_is_blocked_wall(soup):
        return True
    text = soup.get_text(" ", strip=True).lower()
    if "captcha" in text:
        return True
    return any(phrase in text for phrase in _LOGIN_BLOCKED_PHRASES)


def _content_shows_authenticated(soup, user) -> bool:
    """True if page content ties the session to ``user``'s account.

    Marker: a profile-subdomain link (href or link text) for the
    canonical username, or the canonical username / profile
    subdomain appearing in the page content. A non-login URL alone
    is not a marker.
    """
    canonical = _canonical_username(user)
    if not canonical:
        return False
    subdomain = f"{canonical}.livejournal.com"
    for tag in soup.find_all("a"):
        href = str(tag.get("href") or "").lower()
        if subdomain in href:
            return True
        text = tag.get_text(" ", strip=True).lower()
        if text == canonical:
            return True
        if isinstance(user, str) and text == user.strip().lower():
            return True
    lowered = str(soup).lower()
    return subdomain in lowered or canonical in lowered


async def _save_storage_state(context, storage_state_path) -> None:
    """Best-effort storage_state save; never logs cookie values."""
    if context is None or not storage_state_path:
        return
    try:
        result = context.storage_state(path=str(storage_state_path))
        if inspect.isawaitable(result):
            await result
        try:
            os.chmod(str(storage_state_path), 0o600)
        except OSError:
            pass
    except Exception as e:
        logger.debug(f"Could not save storage state: {e}")


def _resolve_login_args(context_or_page, page_or_username, username,
                        password, context):
    """Normalize login() calls.

    New form: ``login(context, page, username, password)``. Legacy
    form (kept for compatibility): ``login(page, username, password)``
    positionally or by keyword. Returns (context, page, user, passwd)
    plus the resolved context again as a fifth element.
    """
    def _is_page(value):
        return callable(getattr(value, "goto", None))

    if _is_page(page_or_username):
        return context_or_page, page_or_username, username, password, \
            context if context is not None else context_or_page
    page = context_or_page
    user = page_or_username if page_or_username is not None else username
    passwd = password if password is not None else username
    ctx = context
    if ctx is None:
        try:
            candidate = getattr(page, "context", None)
            ctx = candidate() if callable(candidate) else candidate
        except Exception:
            ctx = None
    return ctx, page, user, passwd, ctx


async def login(context_or_page, page_or_username=None, username=None,
                password=None, *, context=None,
                storage_state_path=None) -> bool:
    """Login to LiveJournal.

    Preferred call: ``login(context, page, username, password)``; the
    legacy ``login(page, username, password)`` form still works (the
    context is then taken from ``page.context`` when available).

    After submitting, waits for the authenticated-only profile link
    (``a[href*="<canonical-username>.livejournal.com"]``, canonical
    meaning '_' -> '-' and lowercased) with the default page timeout.
    On selector timeout, falls back to a content check for an
    authenticated marker tied to the account (see
    :func:`_content_shows_authenticated`); a non-login URL alone is
    not sufficient. Captcha/challenge walls and rejected-credential
    markers raise :class:`LoginBlockedError` (``kind == "blocked"``,
    checked before the content fallback); other failures return
    False, as before. On success, ``storage_state_path`` is saved
    best-effort (0o600).
    """
    ctx, page, user, passwd, _direct_ctx = _resolve_login_args(
        context_or_page, page_or_username, username, password, context)
    if ctx is None:
        ctx = _direct_ctx
    login_urls = [
        "https://www.livejournal.com/login.bml",
    ]

    for url in login_urls:
        try:
            logger.info(f"Attempting login at {url}...")
            await page.goto(
                url, wait_until="domcontentloaded",
                timeout=int(DEFAULT_PAGE_TIMEOUT * 1000))

            # Fill login form
            await page.fill("input[name='user']", user)
            await page.fill("input[name='password']", passwd)
            await page.press("input[name='password']", "Enter")

            timeout_ms = int(DEFAULT_PAGE_TIMEOUT * 1000)
            canonical_user = _canonical_username(user) or (
                user if isinstance(user, str) else "")
            authenticated = False
            try:
                await page.wait_for_selector(
                    f'a[href*="{canonical_user}.livejournal.com"]',
                    timeout=timeout_ms,
                )
                authenticated = True
            except Exception:
                authenticated = False

            if not authenticated:
                try:
                    page_soup = BeautifulSoup(
                        await page.content(), "html.parser")
                    if _login_text_blocked(page_soup):
                        raise LoginBlockedError(
                            "Login blocked by captcha/challenge or "
                            "rejected credentials")
                    if _content_shows_authenticated(page_soup, user):
                        authenticated = True
                except LoginBlockedError:
                    raise
                except Exception:
                    pass

            if authenticated:
                logger.info("Login successful")
                await _save_storage_state(ctx, storage_state_path)
                return True

        except LoginBlockedError:
            raise
        except Exception as e:
            logger.warning(f"Login attempt at {url} failed: {e}")
            continue

    logger.error("All login attempts failed")
    return False

def _find_comments_container(soup):
    """First comments container in priority order, or None.

    Shared by has_comments() and extract_comments_structured() so the
    container is located independently of the entry div.
    """
    if soup is None:
        return None
    if isinstance(soup, str):
        soup = BeautifulSoup(soup, "html.parser")
    finders = (
        lambda: soup.find('div', class_=re.compile(r'comments?-wrapper')),
        lambda: soup.find('div', class_=re.compile(r'comments?-content')),
        lambda: soup.find('div', id=re.compile(r'comments?')),
        lambda: soup.find('ul', class_='b-leaf-inner'),
        lambda: soup.find('div', class_='b-tree'),
    )
    for finder in finders:
        found = finder()
        if found is not None:
            return found
    return None


def _tag_classes(tag) -> list:
    classes = tag.get("class") or []
    if isinstance(classes, str):
        return classes.split()
    return [str(c) for c in classes]


# Comment-node detection is heuristic (issue #9 item 2): real LJ
# markup variants may still differ from every rule below. What this
# now guarantees is honesty instead of silence — a recognized
# comments container holding text but zero recognized comment nodes
# is flagged 'unrecognized'/'partial' (see
# extract_comments_structured) rather than silently 'complete'.
#
# "Strong" legacy matches keep their historical semantics: a class
# token exactly "b-comment"/"lj-comment" or an id starting "ljc_"
# is one comment node wherever it appears, including nested reply
# comments inside another comment (the comments_nested fixture
# pins count == 3). "Weak" broadened matches — any class token or
# id containing "comment" (case-insensitive), e.g. comment-item,
# comment-reply, user-comment — are counted only outermost-first:
# a weak match with an already-counted ancestor is a sub-element
# of that comment (comment-text, comment-reply, comment-author)
# and must not double-count it.
_COMMENT_NODE_CLASSES = {"b-comment", "lj-comment"}

# Substrings (in any class token or the id, case-insensitive) that
# mark chrome rather than a comment node: reply forms/counts/links
# and add-comment controls, the legitimate no-comments empty
# markers, and container/list wrappers whose descendant items are
# the actual comment nodes.
_COMMENT_EXCLUDED_SUBSTRINGS = (
    "comment-form", "add-comment", "comments-count", "comment-count",
    "comment-link", "make-comment", "no-comment",
    "comments-wrapper", "comments-content", "comments-list",
    "comment-list", "comments-thread", "comment-thread",
    "comments-container", "comment-container",
)

# Form controls themselves are never comment nodes.
_COMMENT_CONTROL_TAGS = {"form", "textarea", "button"}


def _comment_node_kind(tag):
    """'strong', 'weak', or None for a potential comment node tag."""
    if (tag.name or "").lower() in _COMMENT_CONTROL_TAGS:
        return None
    tokens = [t.lower() for t in _tag_classes(tag)]
    tag_id = str(tag.get("id") or "").lower()
    haystacks = tokens + [tag_id]
    if any(s in h for s in _COMMENT_EXCLUDED_SUBSTRINGS
           for h in haystacks):
        return None
    if set(tokens) & _COMMENT_NODE_CLASSES or tag_id.startswith("ljc_"):
        return "strong"
    if any("comment" in h for h in haystacks):
        return "weak"
    return None


def _comment_nodes(container) -> list:
    nodes = []
    counted = set()
    for tag in container.find_all(True):
        kind = _comment_node_kind(tag)
        if kind is None:
            continue
        if kind == "weak":
            # Outermost only: skip when a counted ancestor already
            # represents this comment (nested replies, author/text
            # sub-elements).
            ancestor = tag.parent
            nested = False
            while ancestor is not None and ancestor is not container:
                if id(ancestor) in counted:
                    nested = True
                    break
                ancestor = ancestor.parent
            if nested:
                continue
        nodes.append(tag)
        counted.add(id(tag))
    return nodes


def _has_lazy_marker(container) -> bool:
    for tag in container.find_all(True):
        haystack = " ".join(
            _tag_classes(tag) + [str(tag.get("id") or "")]).lower()
        if "lazy" in haystack:
            return True
        if tag.has_attr("data-lazy") or tag.has_attr("data-lazyload") \
                or tag.has_attr("data-lazy-load"):
            return True
    return False


def _soup_expander_count(container) -> int:
    count = 0
    for tag in container.find_all(True):
        if any("expand" in cls.lower() for cls in _tag_classes(tag)):
            count += 1
    return count


def _container_has_unrecognized_text(container) -> bool:
    """True when the container carries real text we cannot attribute
    to recognized comment nodes: non-empty collapsed text outside
    no-comment markers, script/style, buttons and expander chrome.
    A no-comment marker anywhere makes the container a legitimate
    empty state (mirroring has_comments), never unrecognized.
    """
    parts = []
    for string in container.find_all(string=True):
        ancestor = string.parent
        skip = False
        while ancestor is not None and ancestor is not container:
            name = (ancestor.name or "").lower()
            tokens = [t.lower() for t in _tag_classes(ancestor)]
            if name in ("script", "style", "button") \
                    or any("no-comment" in t for t in tokens):
                skip = True
                break
            if any("expand" in t for t in tokens):
                skip = True
                break
            ancestor = ancestor.parent
        if not skip:
            parts.append(str(string))
    return bool(" ".join(" ".join(parts).split()))


def extract_comments_structured(soup) -> dict:
    """Extract the comments subtree independently of the entry div.

    Returns {'comments_html', 'count', 'expanders_found',
    'expanders_clicked', 'expanders_failed', 'complete',
    'unrecognized'}. ``count`` is the number of comment nodes
    (legacy strong classes/ids wherever they appear, plus
    broadened 'comment'-substring matches counted outermost-only;
    see _comment_node_kind). ``complete`` is True when no expander
    failed, no lazy-load markers remain, and the container is not
    'unrecognized': a container with non-trivial text but zero
    recognized nodes sets ``unrecognized=True`` and
    ``complete=False`` so derive_comments_status reports
    'partial' instead of silently claiming completeness for
    markup this heuristic does not understand. An empty or
    no-comment-marked container with zero nodes stays complete
    (legitimately no comments). Clicking is the live page's job
    (expand_comments); this pure-soup extractor therefore reports
    clicked/failed as 0 and callers merge the live expand stats in.
    """
    container = _find_comments_container(soup)
    if container is None:
        return {"comments_html": "", "count": 0,
                "expanders_found": 0, "expanders_clicked": 0,
                "expanders_failed": 0, "complete": True,
                "unrecognized": False}
    nodes = _comment_nodes(container)
    lazy = _has_lazy_marker(container)
    unrecognized = not nodes \
        and _container_has_unrecognized_text(container)
    return {
        "comments_html": str(container) if nodes else "",
        "count": len(nodes),
        "expanders_found": _soup_expander_count(container),
        "expanders_clicked": 0,
        "expanders_failed": 0,
        "complete": not lazy and not unrecognized,
        "unrecognized": unrecognized,
    }


def derive_comments_status(comments_info) -> str:
    """Map a structured comments extraction to a persisted status.

    'partial' when the extraction is incomplete (``complete`` is
    False: lazy markers remain, or live expanders failed — callers
    merging expand stats also set ``complete=False`` then, and a
    nonzero ``expanders_failed`` is honored here too; or the
    container was 'unrecognized': text present but zero recognized
    comment nodes, T2); 'complete' when comments were extracted
    and nothing failed; 'none' when there are no comments and no
    incompleteness. Presence is count>0 or non-empty
    comments_html (the extractor has no container-present key; a
    container with zero comment nodes and no incompleteness is
    'none'). A False ``complete`` (or ``unrecognized``) only arises
    with a container present, so it outweighs the presence
    heuristic — which is what lets --strict-comments catch
    unrecognized markup. No container at all stays 'none'.
    """
    info = comments_info if isinstance(comments_info, dict) else {}
    try:
        failed = int(info.get("expanders_failed") or 0)
    except (TypeError, ValueError):
        failed = 0
    if failed or info.get("complete") is False \
            or info.get("unrecognized"):
        return "partial"
    if info.get("count") or info.get("comments_html"):
        return "complete"
    return "none"


def has_comments(soup: BeautifulSoup) -> bool:
    """Return True if the soup looks like a post with comments.

    Looks for actual comment containers (not just the word
    "comments") and rejects pages carrying a "no-comment" marker.
    """
    # Also check that it's not "no comments" marker
    no_comment_markers = soup.find_all(class_=re.compile(r'no-comment'))

    return bool(_find_comments_container(soup) is not None
                and not no_comment_markers)


_EXPANDER_INFO_SCRIPT = (
    "el => { const c = el.closest ? el.closest("
    "'.b-tree, .comments-wrapper, .comments-content, "
    "ul.b-leaf-inner, [id*=\"comment\"]') : null; "
    "return {tag: (el.tagName || '').toLowerCase(), "
    "href: el.getAttribute ? el.getAttribute('href') : null, "
    "cls: (typeof el.className === 'string' ? el.className : ''), "
    "inComments: !!c}; } /* ljArchiverInfo */"
)

_CLICK_MARK_SCRIPT = (
    "el => { if (el.dataset && el.dataset.ljArchiverClicked) "
    "return true; if (el.dataset) "
    "el.dataset.ljArchiverClicked = '1'; return false; }"
)


def _href_navigates(tag, href) -> bool:
    """True for anchor hrefs that would leave the post page."""
    if tag != "a" or not href:
        return False
    lowered = str(href).strip().lower()
    if lowered.startswith("javascript:"):
        return False
    if lowered.startswith(("http://", "https://", "//", "/")):
        return True
    return bool(re.match(r"#c\d+", lowered))


async def _expander_info(element) -> dict:
    """Best-effort {tag, href, cls, inComments} for a page element."""
    info = None
    try:
        result = await element.evaluate(_EXPANDER_INFO_SCRIPT)
        if isinstance(result, dict):
            info = result
    except Exception:
        info = None
    if info is None:
        info = {}
        get_attribute = getattr(element, "get_attribute", None)
        if callable(get_attribute):
            for key, attr in (("href", "href"), ("cls", "class")):
                try:
                    value = await get_attribute(attr)
                except Exception:
                    value = None
                if value is not None:
                    info[key] = value
    if not info.get("cls"):
        for attr in ("class_name", "className"):
            value = getattr(element, attr, None)
            if value:
                info["cls"] = value
                break
    if info.get("href") is None:
        value = getattr(element, "href", None)
        if value is not None:
            info["href"] = value
    if not info.get("tag"):
        value = getattr(element, "tag_name", None) or getattr(
            element, "tag", None)
        if value:
            info["tag"] = str(value).lower()
    if "inComments" not in info:
        value = getattr(element, "in_comments", None)
        if value is not None:
            info["inComments"] = value
    return info


async def expand_comments(page: Page) -> dict:
    """Expand comments by scrolling and clicking expanders only.

    Hardened (F5): candidates come from a container-scoped query and
    must be inside the comments container, carry an expander class
    and (additionally) match COMMENT_KEYWORDS in their text. Anchors
    whose href navigates away (http(s)/root-relative links and
    ``#c<id>`` permalinks) are never clicked. ``page.url`` is
    recorded before each click; a change after a click triggers a
    best-effort ``go_back()``, counts as failed and stops expansion.

    Returns stats ``{'found', 'clicked', 'failed'}`` where found is
    the number of unique in-container expander-class elements seen.
    """
    logger.debug("Expanding comments...")
    stats = {"found": 0, "clicked": 0, "failed": 0}
    seen = set()
    stopped = False

    for pass_num in range(3):
        if stopped:
            break
        # Scroll to load lazy content
        last_height = 0
        for scroll_attempt in range(12):
            height = await page.evaluate("document.body.scrollHeight")
            if height == last_height:
                break
            last_height = height
            await page.evaluate(
                "window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(
                int(DEFAULT_SCROLL_PAUSE * 1000))

        expanded = 0
        try:
            elements = await page.query_selector_all(EXPANDER_SELECTOR)
        except Exception:
            elements = []
        for element in elements or []:
            if stopped:
                break
            try:
                info = await _expander_info(element)
                if info.get("inComments") is False:
                    continue
                if "expand" not in str(info.get("cls") or "").lower():
                    continue
                key = id(element)
                if key not in seen:
                    seen.add(key)
                    stats["found"] += 1
                tag = str(info.get("tag") or "").lower()
                if _href_navigates(tag, info.get("href")):
                    continue
                text = (await element.inner_text()).lower()
                if not any(keyword in text
                       for keyword in COMMENT_KEYWORDS):
                    continue
                try:
                    already_clicked = await element.evaluate(
                        _CLICK_MARK_SCRIPT)
                except Exception:
                    already_clicked = False
                if already_clicked:
                    continue
                before_url = getattr(page, "url", None)
                await element.click()
                await page.wait_for_timeout(500)
                after_url = getattr(page, "url", None)
                if before_url and after_url \
                        and after_url != before_url:
                    stats["failed"] += 1
                    try:
                        back = page.go_back()
                        if inspect.isawaitable(back):
                            await back
                    except Exception:
                        pass
                    stopped = True
                    break
                stats["clicked"] += 1
                expanded += 1
            except Exception:
                stats["failed"] += 1
                continue

        logger.debug(
            f"Pass {pass_num + 1}: clicked {expanded} "
            "comment expansion elements")
        if expanded == 0:
            break

    logger.debug(
        f"Clicked {stats['clicked']} comment expansion elements")
    await page.wait_for_timeout(int(DEFAULT_RENDER_PAUSE * 1000))
    return stats


# -------------------- Collect Posts --------------------
def parse_month_page(html: str, year: int, month: int) -> list[dict]:
    """Parse one LJ month/calendar page into post metadata.

    Returns:
        List of dicts with keys: url, date, time, title, post_id
        ('' when the URL has no numeric ID), deduplicated by URL
        within the page, in order of appearance.
    """
    soup = BeautifulSoup(html, 'html.parser')
    posts = []
    seen_urls = set()

    # Find post entries in the calendar
    for dd in soup.find_all('dd', class_='viewsubjects'):
        # Get the full HTML content of the dd (including <a> tags)
        html_content = str(dd)

        # Find all post links
        links = dd.find_all('a', href=re.compile(r'\.html$'))
        if not links:
            continue

        # Find the day by looking at preceding <dt>
        date = f"{year}-{month:02d}-01"
        dt = dd.find_previous_sibling('dt')
        if dt:
            day_link = dt.find('a')
            if day_link:
                try:
                    day = int(day_link.get_text(strip=True))
                    if 1 <= day <= calendar.monthrange(year, month)[1]:
                        date = f"{year}-{month:02d}-{day:02d}"
                except ValueError:
                    pass

        # Split by <a> tags and process each segment
        # This ensures we get the time immediately before each link
        parts = re.split(r'(<a[^>]*>.*?</a>)', html_content, flags=re.DOTALL)

        for part_index, part in enumerate(parts):
            # Check if this part is a link
            link_match = re.search(r'<a[^>]*href="([^"]*\.html)"[^>]*>(.*?)</a>', part, flags=re.DOTALL)
            if not link_match:
                continue

            href = link_match.group(1)
            title = html_unescape(re.sub(r'<[^>]+>', '', link_match.group(2))).strip()
            url = normalize_url(href)
            # Calendar links must stay on LiveJournal: normalize_url
            # already forces https and resolves relative hrefs
            # against livejournal.com, so only absolute foreign
            # (or lookalike) hosts are dropped here. Skip, never crash.
            parsed_url = urlparse(url)
            if parsed_url.scheme != "https" or not _is_livejournal_host(
                    parsed_url.hostname):
                if logger is not None:
                    logger.warning(
                        f"Skipping non-LiveJournal calendar link: {url}")
                continue

            # Time only from the immediately preceding text segment
            # (last HH:MM in it); never walk back across other links.
            post_time = "00:00"
            if part_index > 0:
                times = re.findall(r'(\d{2}:\d{2}):', parts[part_index - 1])
                if times:
                    post_time = times[-1]

            if (not post_time or post_time == "00:00") and logger is not None:
                logger.warning(f"No time found for URL: {url}")

            if url not in seen_urls:
                seen_urls.add(url)
                posts.append({
                    "url": url,
                    "date": date,
                    "time": post_time,
                    "title": title,
                    "post_id": extract_post_id(url) or "",
                })

    return posts

def collection_months(
    start_year: int, end_year: int, today: datetime.date,
) -> list[tuple[int, int]]:
    """Descending (year, month) pairs to visit, clamped to today.

    The effective end is today's year/month (the current month is
    always included); nothing in the future is ever visited, whatever
    end year was requested. Returns [] when the clamped end precedes
    the start.
    """
    effective_end_year = min(end_year, today.year)
    months = []
    for year in range(effective_end_year, start_year - 1, -1):
        last_month = today.month if year == today.year else 12
        for month in range(last_month, 0, -1):
            months.append((year, month))
    return months

async def _fetch_month_html(page, archive_url) -> str:
    """Fetch one calendar month page, retrying transient failures.

    Exactly the per-month logic previously inlined in collect_posts:
    the whole fetch (goto + status check + wait + content) is retried
    via retry_async, and an HTTP status >= 400 counts as a failed
    attempt (Playwright does not raise on HTTP errors).
    """
    label_match = re.search(r"/(\d{4}/\d{2})/", archive_url)
    label = label_match.group(1) if label_match else archive_url

    async def _load_month_html():
        response = await page.goto(
            archive_url,
            wait_until="domcontentloaded",
            timeout=int(DEFAULT_PAGE_TIMEOUT * 1000),
        )
        if response is not None and response.status >= 400:
            raise RuntimeError(f"HTTP {response.status} for {archive_url}")
        await page.wait_for_timeout(int(DEFAULT_PAGE_PAUSE * 1000))
        return await page.content()

    return await retry_async(_load_month_html, label=label)


async def collect_posts(
    page: Page, username: str, start_year: int, end_year: int, pbar: tqdm,
    today: datetime.date | None = None,
) -> list[dict]:
    """Collect all post URLs with metadata from archive pages.

    Each month is fetched via retry_async: up to MAX_RETRIES attempts
    with exponential backoff. An HTTP status >= 400 counts as a failed
    attempt (Playwright does not raise on HTTP errors). An empty
    calendar page is success (no posts that month), not a failure.
    Months in the future are never visited: the effective end is
    clamped to today's year/month (`today` is injectable for tests).

    Returns:
        List of dicts with keys: url, date, time, title

    Raises:
        RuntimeError: If any month still fails after all retries. The
            partial post list is not returned, so the caller cannot
            persist it to the checkpoint as if it were complete.
    """
    lj_user = username.replace("_", "-")
    posts = []
    seen_urls = set()

    logger.info(f"Collecting posts from {start_year} to {end_year}...")
    pbar.set_description("Collecting posts")

    if today is None:
        today = datetime.date.today()
    visit_months = collection_months(start_year, end_year, today)
    if visit_months and visit_months[0] != (end_year, 12):
        eff_year, eff_month = visit_months[0]
        logger.info(
            f"End year {end_year} is in the future; collecting "
            f"only up to {eff_year}/{eff_month:02d}."
        )
    elif not visit_months:
        logger.warning(
            f"No months to collect in {start_year}..{end_year} "
            f"as of {today.isoformat()} (range is in the future)."
        )

    total_months = len(visit_months)
    month_pbar = tqdm(total=total_months, desc="Scanning months", leave=False)

    failed_months = []
    for year, month in visit_months:
        archive_url = f"https://{lj_user}.livejournal.com/{year}/{month:02d}/"

        try:
            # Retry the whole month fetch (see retry_async): a
            # navigation failure must not silently drop a month
            # from the archive.
            html = await _fetch_month_html(page, archive_url)

            # Parse the page content
            month_posts = []
            for post in parse_month_page(html, year, month):
                if post["url"] not in seen_urls:
                    seen_urls.add(post["url"])
                    posts.append(post)
                    month_posts.append(post["url"])

            if month_posts:
                month_pbar.set_postfix_str(
                    f"Found {len(month_posts)} in {year}/{month:02d}")

        except Exception as e:
            failed_months.append(f"{year}/{month:02d}")
            logger.error(
                f"Failed to collect posts for {year}/{month:02d} "
                f"after {MAX_RETRIES} attempts: {e}"
            )
        finally:
            month_pbar.update(1)

    month_pbar.close()
    if failed_months:
        # Do not return a partial list: the caller would persist it to
        # the checkpoint and reuse it as complete on the next run.
        raise RuntimeError(
            "Post collection incomplete, failed months: " + ", ".join(failed_months)
        )
    posts.sort(key=lambda p: (p['date'], p['time']))
    logger.info(f"Total posts collected: {len(posts)}")
    for p in posts:
        logger.info(f"\t - {p['date']} {p['time']} - {p['url']}")
    return posts


async def collect_due_months(
    page, base_url, checkpoint, checkpoint_path, username,
    start_year, end_year, *, today=None, refresh_months=2,
    rescan=None, save=True,
) -> list[dict]:
    """Fetch only due calendar months and merge them into the ledger.

    A month is due per ``month_keys_due`` (no last success yet, inside
    the refresh window ending at today's month, or covered by
    ``rescan``). After every month (success or failure) the ledger is
    merged/recorded, ``checkpoint['posts']`` is re-synced to the known
    union in range, and — when ``save`` — the checkpoint is persisted,
    so a crash mid-collection loses at most one month. A failed month
    never raises and never discards previously known posts; it is
    recorded via ``record_month_failure`` and becomes due again
    once its retry backoff expires (rescan overrides it).
    ``checkpoint_path`` may be the archive
    directory or the checkpoint file path itself. Returns the known
    posts in range (legacy list fallback when the ledger is empty).
    Failed month keys for this call are also recorded in the
    private ``checkpoint['_failed_months']`` list (stripped on
    save) so run() can surface them in its summary/exit code.
    """
    checkpoint["_failed_months"] = []
    effective_today = today or datetime.date.today()
    # Production (today=None): compare month backoff against the
    # real clock so recovery is timely (backoff caps at 3600s).
    # An explicit ``today`` (tests) stays deterministic: the
    # reference instant is derived from it inside month_keys_due.
    due_now = None
    if today is None:
        due_now = datetime.datetime.now(datetime.timezone.utc)
    due = month_keys_due(
        checkpoint, start_year, end_year, effective_today,
        refresh_months, rescan, now=due_now,
    )
    lj_user = str(username).replace("_", "-")
    base = str(base_url).rstrip("/")
    save_dir = None
    if save and checkpoint_path is not None:
        path = Path(checkpoint_path)
        save_dir = path.parent if path.suffix == ".json" else path

    pbar = tqdm(total=len(due), desc="Collecting months", leave=False)
    # Claims are only created when actually saving (never in
    # read-only/save=False mode, preserving zero-modification).
    try:
        for mk in due:
            year_str, month_str = mk.split("-")
            year, month = int(year_str), int(month_str)
            url = f"{base}/{lj_user}/{year}/{month:02d}/"
            month_identity = f"month:{year:04d}-{month:02d}"
            claimed = False
            claim_error = None
            if save_dir is not None:
                try:
                    claim = acquire_post_claim(save_dir, month_identity)
                except OSError as e:
                    claim_error = e
                else:
                    if claim == "busy":
                        _claims_logger().info(
                            f"Skipping month {mk}: claimed by "
                            "another process")
                        pbar.update(1)
                        continue
                    claimed = True
            try:
                if claim_error is not None:
                    raise claim_error
                html = await _fetch_month_html(page, url)
                observed = parse_month_page(html, year, month)
                merge_month_posts(
                    checkpoint, mk, observed, _utc_now_iso())
            except Exception as e:
                record_month_failure(checkpoint, mk, str(e), _utc_now_iso())
                failed = checkpoint.setdefault("_failed_months", [])
                if mk not in failed:
                    failed.append(mk)
                logger.error(
                    f"Failed to collect month {mk} "
                    f"after {MAX_RETRIES} attempts: {e}")
            finally:
                checkpoint["posts"] = known_posts_in_range(
                    checkpoint, start_year, end_year)
                if save_dir is not None:
                    save_checkpoint(save_dir, checkpoint)
                pbar.update(1)
                if claimed:
                    release_post_claim(save_dir, month_identity)
    finally:
        pbar.close()
        _release_all_own_claims()
    # Sync even when nothing was due (no save in that case).
    checkpoint["posts"] = known_posts_in_range(
        checkpoint, start_year, end_year)
    return checkpoint["posts"]


# -------------------- Archive Post --------------------
def _requested_formats(pdf, md, epub, warc, pdfa) -> list[str]:
    """Requested format keys in canonical order."""
    pairs = (("pdf", pdf), ("pdfa", pdfa), ("md", md),
             ("epub", epub), ("warc", warc))
    return [name for name, enabled in pairs if enabled]


def _outcomes_result(requested, created, unsatisfied=(),
                     pdf_dependency=False, hard_failure=False,
                     refresh_status=None, permanent_skip=False) -> dict:
    """Build archive_post's per-format outcome dict.

    Each requested format maps to "created" (produced this run),
    "reused" (already valid before this run) or "failed".
    ``pdf_dependency`` marks that the PDF was generated/used only as
    the PDF/A source (pdfa requested without pdf) — it is a note,
    never a requested-format outcome.
    """
    result = {}
    for fmt in requested:
        if fmt in unsatisfied:
            result[fmt] = "failed"
        elif fmt in created:
            result[fmt] = "created"
        else:
            result[fmt] = "reused"
    if pdf_dependency:
        result["pdf_dependency"] = True
    if refresh_status:
        result["_refresh"] = refresh_status
    if permanent_skip:
        result["_permanent_skip"] = True
    if hard_failure and not requested:
        # No formats were requested, but the visit itself failed:
        # keep the failure visible to _post_fully_archived().
        result["_error"] = True
    return result


def _post_fully_archived(result) -> bool:
    """True iff every requested format outcome is created/reused.

    Accepts the dict returned by archive_post; plain bools (legacy
    test fakes) pass through unchanged.
    """
    if isinstance(result, bool):
        return result
    if not isinstance(result, dict):
        return bool(result)
    if result.get("_error"):
        return False
    keys = ("pdf", "pdfa", "md", "epub", "warc")
    return all(result.get(k) in ("created", "reused")
               for k in keys if k in result)


class FormatStats:
    """Per-format counters for the final summary (§5).

    Invariants (asserted by tests): complete == created + reused and
    complete + failed == total for every tracked format.
    """

    FORMATS = ("pdf", "pdfa", "md", "epub", "warc")

    def __init__(self):
        self.rows = {
            f: {"total": 0, "complete": 0, "created": 0,
                "reused": 0, "failed": 0}
            for f in self.FORMATS
        }
        self.enabled = []
        self.posts_total = 0
        self.fully_archived = 0
        self.partially_archived = 0
        self.permanent_gaps = 0
        self.skipped_shared = 0
        # PDF/A validation split among this run's complete PDF/A
        # (see note_pdfa_validation); unverified never fails a run.
        self.pdfa_validated = 0
        self.pdfa_unverified = 0
        self.epub_image_stats = {
            "downloaded": 0, "unavailable": 0, "retryable_failed": 0,
        }

    def set_total(self, fmt, total):
        if fmt not in self.enabled:
            self.enabled.append(fmt)
        self.rows[fmt]["total"] = total

    def record(self, fmt, outcome):
        if outcome not in ("created", "reused", "failed"):
            outcome = "failed"
        row = self.rows[fmt]
        row[outcome] += 1
        if outcome != "failed":
            row["complete"] += 1

    def note_pdfa_validation(self, validation):
        """Count one complete PDF/A by validation level. Anything
        other than 'validated' (incl. legacy manifest entries with
        no 'validation' key) counts as unverified: those files were
        produced before levels existed, in structural-only mode."""
        if validation == "validated":
            self.pdfa_validated += 1
        else:
            self.pdfa_unverified += 1

    def record_result(self, result, enabled):
        if isinstance(result, bool):
            outcome = "reused" if result else "failed"
            for fmt in enabled:
                self.record(fmt, outcome)
            return
        for fmt in enabled:
            self.record(fmt, result.get(fmt, "failed")
                        if isinstance(result, dict) else "failed")

    def record_permanent_skip(self, result, enabled):
        """Count a permanently-gone post in its own bucket: neither
        fully archived nor failed. Complete formats still count as
        reused; gap formats leave the denominator so the invariant
        complete + failed == total is preserved."""
        self.permanent_gaps += 1
        for fmt in enabled:
            outcome = result.get(fmt, "failed") \
                if isinstance(result, dict) else "failed"
            if outcome in ("created", "reused"):
                self.record(fmt, outcome)
            else:
                self.rows[fmt]["total"] -= 1

    def assert_invariants(self):
        for fmt, row in self.rows.items():
            assert row["complete"] == row["created"] + row["reused"], fmt
            assert row["complete"] + row["failed"] == row["total"], fmt

    def exit_ok(self):
        return all(self.rows[f]["failed"] == 0 for f in self.enabled)


def format_summary(stats, epub_year_reports, base_dir, args,
                   fully_archived=None, partially_archived=None,
                   checkpoint=None) -> list[str]:
    """Render the §5 final summary lines (enabled formats only)."""
    if fully_archived is None:
        fully_archived = stats.fully_archived
    if partially_archived is None:
        partially_archived = stats.partially_archived
    labels = {"pdf": "PDF", "pdfa": "PDF/A", "md": "Markdown",
              "epub": "EPUB source entries", "warc": "WARC"}
    lines = [
        f"Posts discovered: {stats.posts_total}",
        f"Fully archived: {fully_archived}",
        f"Partially archived: {partially_archived}",
    ]
    permanent_gaps = getattr(stats, "permanent_gaps", 0) or 0
    if permanent_gaps:
        lines.append(
            f"Permanent gaps: {permanent_gaps} posts (gone, not retried)")
    skipped_shared = getattr(stats, "skipped_shared", 0) or 0
    if skipped_shared:
        lines.append(
            f"Skipped (claimed by another process): {skipped_shared}")

    def pdfa_validation_counts():
        # Per-run counters (set by run()) take precedence; otherwise
        # derive from the checkpoint manifest. Legacy entries with
        # no 'validation' key count as unverified (conservative:
        # pre-level files came from structural-only mode).
        validated = getattr(stats, "pdfa_validated", 0) or 0
        unverified = getattr(stats, "pdfa_unverified", 0) or 0
        if validated + unverified:
            return validated, unverified
        if not isinstance(checkpoint, dict):
            return 0, 0
        if not stats.rows.get("pdfa", {}).get("complete"):
            return 0, 0
        artifacts = checkpoint.get("artifacts")
        if not isinstance(artifacts, dict):
            return 0, 0
        for per_post in artifacts.values():
            entry = per_post.get("pdfa") \
                if isinstance(per_post, dict) else None
            if not isinstance(entry, dict):
                continue
            if entry.get("validation") == "validated":
                validated += 1
            else:
                unverified += 1
        return validated, unverified

    def row_line(fmt):
        r = stats.rows[fmt]
        line = (f"{labels[fmt]}: {r['complete']}/{r['total']} complete "
                f"({r['created']} created, {r['reused']} reused, "
                f"{r['failed']} failed)")
        if fmt == "pdfa":
            validated, unverified = pdfa_validation_counts()
            if unverified:
                line = (f"{labels[fmt]}: {r['complete']} complete "
                        f"({validated} validated, {unverified} "
                        f"unverified (no veraPDF); {r['created']} "
                        f"created, {r['reused']} reused, "
                        f"{r['failed']} failed)")
        return line

    for fmt in ("pdf", "pdfa", "md"):
        if fmt in stats.enabled:
            lines.append(row_line(fmt))
    if "epub" in stats.enabled:
        lines.append(row_line("epub"))
        img = stats.epub_image_stats
        lines.append(
            f"EPUB images: {img['downloaded']} downloaded, "
            f"{img['unavailable']} unavailable, "
            f"{img['retryable_failed']} retryable failures"
        )
    if epub_year_reports:
        lines.append("EPUB books:")
        for rep in epub_year_reports:
            if rep.get("status") == "SUCCESS":
                lines.append(
                    f"  {rep['year']}: SUCCESS — {rep['chapters']} chapters, "
                    f"{rep['images_embedded']} images embedded, "
                    f"{rep['images_unavailable']} unavailable "
                    f"({rep.get('path')})"
                )
            else:
                lines.append(
                    f"  {rep['year']}: FAILED — {rep.get('error')}"
                )
    if "warc" in stats.enabled:
        lines.append(row_line("warc"))
    if checkpoint is not None:
        lines.extend(_pending_failure_lines(checkpoint))
    lines.append(f"Archive location: {base_dir}")
    return lines


def _file_present(path: Path) -> bool:
    """True if a regular file with non-zero size exists at path."""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _pdf_file_present(path: Path) -> bool:
    """Light structural PDF check: '%PDF-' magic in the first 1024
    bytes (full PDF/A validation is out of scope)."""
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        with open(path, "rb") as f:
            return b"%PDF-" in f.read(1024)
    except OSError:
        return False


def _warc_file_present(path: Path) -> bool:
    """Light structural WARC check: parseable WARC 1.0 records with
    declared Content-Lengths matching the actual record bodies,
    containing at least a warcinfo and a response record (the shape
    write_warc produces)."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return False
    if not data.startswith(b"WARC/1.0"):
        return False
    types = set()
    pos = 0
    while pos < len(data):
        # Skip record separators between records.
        while data[pos:pos + 2] == b"\r\n":
            pos += 2
        if pos >= len(data):
            break
        header_end = data.find(b"\r\n\r\n", pos)
        if header_end == -1:
            return False
        header_lines = data[pos:header_end].decode("utf-8", "ignore").split("\r\n")
        if not header_lines or not header_lines[0].startswith("WARC/1.0"):
            return False
        headers = {}
        for line in header_lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip()] = value.strip()
        if "WARC-Type" in headers:
            types.add(headers["WARC-Type"])
        try:
            clen = int(headers.get("Content-Length", ""))
        except ValueError:
            return False
        body_start = header_end + 4
        if body_start + clen > len(data):
            return False
        pos = body_start + clen
    return {"warcinfo", "response"} <= types


def _post_paths(base_dir: Path, post_info: dict, checkpoint: dict) -> dict:
    """Resolve all local paths for a post (purely local, no writes)."""
    base_dir = Path(base_dir)
    url = str(post_info.get("url") or "")
    date_str = str(post_info.get("date") or "")
    time_str = str(post_info.get("time") or "00:00")
    title = str(post_info.get("title") or "")
    year = date_str[:4]
    filename_base = _filename_bases_for(checkpoint, post_info).get(
        url, post_filename_base(url, date_str, time_str, title))
    legacy_base = legacy_filename_base(date_str, time_str, title)
    pdf_dir = base_dir / "pdf" / year
    pdfa_dir = base_dir / "pdfa" / year
    md_dir = base_dir / "md" / year
    warc_dir = base_dir / "warc" / year
    return {
        "url": url, "date_str": date_str, "time_str": time_str,
        "title": title, "year": year,
        "filename_base": filename_base, "legacy_base": legacy_base,
        "pdf_dir": pdf_dir, "pdfa_dir": pdfa_dir, "md_dir": md_dir,
        "warc_dir": warc_dir,
        "post_pdf_path": pdf_dir / f"{filename_base}.pdf",
        "pdfa_path": pdfa_dir / f"{filename_base}.pdf",
        "post_md_path": md_dir / f"{filename_base}.md",
        "md_post_dir": md_dir / filename_base,
        "warc_path": warc_dir / f"{filename_base}.warc",
        "legacy_pdf_path": pdf_dir / f"{legacy_base}.pdf",
        "legacy_pdfa_path": pdfa_dir / f"{legacy_base}.pdf",
        "legacy_md_path": md_dir / f"{legacy_base}.md",
        "legacy_md_dir": md_dir / legacy_base,
        "legacy_warc_path": warc_dir / f"{legacy_base}.warc",
        "epub_date": f"{date_str} {time_str}",
    }


def extract_post_meta(soup) -> dict:
    """Best-effort post tags/security/title from page markup.

    Returns {"tags": [...], "security": str, "title": str}: tag
    texts from a[rel~=tag], .post-tags a and [class*='tags'] a
    anchors (deduplicated, stripped, in document order), security
    from a [class*='security'] element's title/text, else a
    .post-meta [class*='lock'] (then any lock marker) title/text,
    and title (H3) as the first non-empty text among '.entry-title',
    '[class*="entry-title"]', an h1 inside the entry container
    (CONTENT_SELECTORS), then any document h1. Limitation:
    selector-based and best-effort only; when the markup differs
    (or soup is None) tags=[], security="" and title="" are
    returned, never an exception.
    """
    tags: list[str] = []
    if soup is None:
        return {"tags": tags, "security": "", "title": ""}

    def _clean_text(element):
        try:
            text = re.sub(r"\s+", " ",
                          element.get_text(" ", strip=True)).strip()
        except Exception:
            return ""
        return text

    title = ""
    for selector in (".entry-title", '[class*="entry-title"]'):
        try:
            elements = soup.select(selector) or []
        except Exception:
            continue
        for element in elements:
            title = _clean_text(element)
            if title:
                break
        if title:
            break
    if not title:
        for selector in CONTENT_SELECTORS:
            try:
                container = soup.select_one(selector)
            except Exception:
                continue
            if container is None:
                continue
            heading = None
            try:
                heading = container.find("h1")
            except Exception:
                heading = None
            if heading is not None:
                title = _clean_text(heading)
            if title:
                break
    if not title:
        try:
            heading = soup.find("h1")
        except Exception:
            heading = None
        if heading is not None:
            title = _clean_text(heading)
    # Collect matching anchors from every selector, then walk the
    # document once so tag order is document order (deduplicated).
    matched: set[int] = set()
    for selector in ("a[rel~=tag]", ".post-tags a", "[class*='tags'] a"):
        try:
            anchors = soup.select(selector) or []
        except Exception:
            continue
        for anchor in anchors:
            matched.add(id(anchor))
    seen: set[str] = set()
    try:
        all_anchors = soup.find_all("a") or []
    except Exception:
        all_anchors = []
    for anchor in all_anchors:
        if id(anchor) not in matched:
            continue
        try:
            text = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True))
            text = text.strip()
        except Exception:
            continue
        if text and text not in seen:
            seen.add(text)
            tags.append(text)

    def _meta_value(element):
        # Title attr (often the real label, e.g. on a lock icon)
        # wins over element text; descendants' titles count too.
        title = re.sub(r"\s+", " ",
                       str(element.get("title") or "")).strip()
        if title:
            return title
        for child in element.find_all(attrs={"title": True}) or []:
            title = re.sub(r"\s+", " ",
                           str(child.get("title") or "")).strip()
            if title:
                return title
        text = re.sub(r"\s+", " ",
                      element.get_text(" ", strip=True)).strip()
        # Security labels are short; long text is page content.
        return text if len(text) <= 64 else ""

    security = ""
    for selector in ("[class*='security']", ".post-meta [class*='lock']",
                     "[class*='lock']"):
        try:
            elements = soup.select(selector)
        except Exception:
            continue
        for element in elements or []:
            try:
                value = _meta_value(element)
            except Exception:
                continue
            if value:
                security = value
                break
        if security:
            break
    return {"tags": tags, "security": security, "title": title}


def calculate_content_fingerprint(capture: dict) -> str:
    """SHA-256 fingerprint of a normalized post capture (spec F4).

    capture keys: html, comments, title, date, time, tags, security,
    images (ordered source URLs). html/comments have whitespace runs
    collapsed to single spaces (ends stripped); other scalar fields
    are stringified with '' defaults, so missing keys never crash.
    Reordering images changes the fingerprint.
    """
    capture = capture or {}

    def _norm(value):
        text = "" if value is None else str(value)
        return re.sub(r"\s+", " ", text).strip()

    def _text(key):
        value = capture.get(key)
        if value is None:
            return ""
        # A tag list joins like its plain string form, so the
        # legacy "" and the new [] fingerprint identically.
        if isinstance(value, (list, tuple)):
            return ", ".join(str(v).strip() for v in value
                             if str(v).strip())
        return str(value)

    raw_images = capture.get("images") or []
    if isinstance(raw_images, str):
        raw_images = [raw_images]
    payload = json.dumps({
        "html": _norm(capture.get("html")),
        "comments": _norm(capture.get("comments")),
        "title": _text("title"),
        "date": _text("date"),
        "time": _text("time"),
        "tags": _text("tags"),
        "security": _text("security"),
        "images": [str(u) for u in raw_images],
    }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_markdown_front_matter(title="", date="", time="", url="",
                                post_id=None, tags="", security="",
                                comment_count=None) -> str:
    """YAML front matter for a .md file (Ruling 3).

    Keys in order: title, date, time, url, post_id, tags, security,
    comment_count. Empty/unavailable values are omitted (comment_count
    is included whenever it is not None, including 0). Every string
    value is emitted via json.dumps(..., ensure_ascii=False) -- a
    valid YAML double-quoted scalar -- so no unescaped user data is
    ever concatenated into the block. A list value (tags) dumps as
    a JSON array, a valid YAML flow sequence.
    """
    pairs = (
        ("title", title), ("date", date), ("time", time),
        ("url", url), ("post_id", post_id), ("tags", tags),
        ("security", security),
    )
    lines = []
    for key, value in pairs:
        if value is None or value == "":
            continue
        if isinstance(value, (list, tuple)):
            if not value:
                continue
            # JSON array is a valid YAML flow sequence.
            dumped = json.dumps([str(v) for v in value],
                                ensure_ascii=False)
        else:
            dumped = json.dumps(str(value), ensure_ascii=False)
        lines.append(f"{key}: {dumped}")
    if comment_count is not None:
        lines.append(
            f"comment_count: {json.dumps(int(comment_count))}")
    if not lines:
        return ""
    return "---\n" + "\n".join(lines) + "\n---\n"


def _entry_html_with_comments(entry_html, comments_html) -> str:
    """Stored post HTML: entry markup plus a comments section."""
    if not comments_html:
        return entry_html or ""
    return (f"{entry_html or ''}\n"
            f'<section class="post-comments">{comments_html}'
            "</section>")


def record_artifact(checkpoint, post_id, fmt, sha256,
                    source_fingerprint=None, generated_at_iso=None,
                    validation=None):
    """Record one committed artifact in the checkpoint manifest:
    checkpoint['artifacts'][post_id][fmt] = {sha256,
    source_fingerprint, generated_at, valid}. Returns the entry.
    ``validation`` (PDF/A level: 'validated'/'unverified') is stored
    only when given, so non-PDF/A entries keep their legacy shape."""
    if not isinstance(checkpoint.get("artifacts"), dict):
        checkpoint["artifacts"] = {}
    per_post = checkpoint["artifacts"].setdefault(str(post_id), {})
    if not isinstance(per_post, dict):
        per_post = {}
        checkpoint["artifacts"][str(post_id)] = per_post
    entry = {
        "sha256": sha256,
        "source_fingerprint": source_fingerprint,
        "generated_at": generated_at_iso or _utc_now_iso(),
        "valid": True,
    }
    if validation is not None:
        entry["validation"] = validation
    per_post[str(fmt)] = entry
    return entry


def _checkpoint_pending_entry(checkpoint, post_id):
    """Checkpoint-side pending revision for post_id, or None.

    Shape: {html, fingerprint, captured_at, url} under
    checkpoint['pending_revisions'][post_id]. Used only when no
    yearly DB pending is available (both EPUB and MD disabled).
    """
    pendings = checkpoint.get("pending_revisions") \
        if isinstance(checkpoint, dict) else None
    if not isinstance(pendings, dict):
        return None
    entry = pendings.get(str(post_id))
    if not isinstance(entry, dict) or not entry.get("fingerprint"):
        return None
    return entry


def _stored_fingerprint_for(checkpoint, post_id, store_or_none=None,
                            epub_id=None):
    """Stored source fingerprint for a post, DB first then manifest.

    When a yearly store is supplied its fingerprint wins; otherwise
    (PDF/WARC-only configs with no DB) fall back to the manifest's
    source_fingerprint, preferring pdf, then warc, then pdfa/md/epub.
    """
    if store_or_none is not None:
        try:
            fp = store_or_none.get_post_fingerprint(
                epub_id or str(post_id))
        except Exception:
            fp = None
        if fp is not None:
            return fp
    artifacts = checkpoint.get("artifacts") \
        if isinstance(checkpoint, dict) else None
    per_post = artifacts.get(str(post_id)) \
        if isinstance(artifacts, dict) else None
    if not isinstance(per_post, dict):
        return None
    for fmt in ("pdf", "warc", "pdfa", "md", "epub"):
        entry = per_post.get(fmt)
        if isinstance(entry, dict) and entry.get("source_fingerprint"):
            return entry["source_fingerprint"]
    return None


def _manifest_entry(manifest, fmt):
    if not isinstance(manifest, dict):
        return None
    entry = manifest.get(fmt)
    return entry if isinstance(entry, dict) else None


def _manifest_matches(manifest, fmt, candidate_paths) -> bool:
    """True when no manifest hash is recorded for fmt, or the first
    existing candidate file hashes to the recorded sha256. A present
    file whose hash differs counts as missing (tampered/stale)."""
    entry = _manifest_entry(manifest, fmt)
    if entry is None:
        return True
    expected = entry.get("sha256")
    if not expected:
        return True
    for candidate in candidate_paths:
        candidate = Path(candidate)
        try:
            if candidate.is_file():
                return _sha256_file(candidate) == expected
        except OSError:
            return False
    return True


def assess_post_outputs(base_dir, post_info, checkpoint, *, pdf, md, epub,
                        warc, pdfa, manifest=None,
                        pending_fingerprint=None) -> dict:
    """Local preflight: which requested formats are already complete.

    Purely local — no browser, no writes. A format counts complete
    only when its artifact(s) exist on disk and pass structural
    validation (MD also needs its images/ dir; PDF/PDF-A must pass
    validate_pdf_bytes); a checkpoint listing alone never suffices.
    When a manifest entry (checkpoint['artifacts'][post_id]) is
    passed and the present file's SHA-256 differs from the recorded
    hash, the format counts as missing. Legacy-named files count
    too (read-only never renames; normal mode renames before
    assessing). Returns {format: bool} for requested formats only,
    in canonical order.

    With ``pending_fingerprint`` (a pending source revision exists),
    a file format counts complete only when a manifest entry exists
    whose source_fingerprint equals it (plus the usual file+sha
    checks); the epub clause counts missing until promotion, since
    the stored main entry still holds the older revision.
    """

    def _complete(fmt, present, candidates):
        if not present:
            return False
        if pending_fingerprint:
            entry = _manifest_entry(manifest, fmt)
            if entry is None or entry.get("source_fingerprint") \
                    != pending_fingerprint:
                return False
        return _manifest_matches(manifest, fmt, candidates)

    base_dir = Path(base_dir)
    paths = _post_paths(base_dir, post_info, checkpoint)
    result = {}
    if pdf:
        result["pdf"] = bool(_complete(
            "pdf",
            _pdf_bytes_present(paths["post_pdf_path"])
            or _pdf_bytes_present(paths["legacy_pdf_path"]),
            (paths["post_pdf_path"], paths["legacy_pdf_path"])))
    if pdfa:
        result["pdfa"] = bool(_complete(
            "pdfa",
            _pdf_bytes_present(paths["pdfa_path"])
            or _pdf_bytes_present(paths["legacy_pdfa_path"]),
            (paths["pdfa_path"], paths["legacy_pdfa_path"])))
    if md:
        new_ok = (_file_present(paths["post_md_path"])
                  and (paths["md_post_dir"] / "images").is_dir())
        legacy_ok = (_file_present(paths["legacy_md_path"])
                     and (paths["legacy_md_dir"] / "images").is_dir())
        result["md"] = bool(_complete(
            "md", new_ok or legacy_ok,
            (paths["post_md_path"], paths["legacy_md_path"])))
    if epub:
        result["epub"] = False if pending_fingerprint else \
            epub_entry_complete(base_dir, post_info)
    if warc:
        result["warc"] = bool(_complete(
            "warc",
            _warc_file_present(paths["warc_path"])
            or _warc_file_present(paths["legacy_warc_path"]),
            (paths["warc_path"], paths["legacy_warc_path"])))
    return result


def _had_disabled_format_output(base_dir, post_info, checkpoint,
                                disabled) -> bool:
    """True if a disabled format already has output for this post:
    a manifest entry, a done-list entry, or a complete on-disk
    artifact (which would now hold stale content after a refresh
    change). Snapshot before archive_post runs."""
    if not disabled:
        return False
    identity = post_identity_key(post_info)
    url = str(post_info.get("url") or "")
    artifacts = checkpoint.get("artifacts") \
        if isinstance(checkpoint, dict) else None
    manifest = artifacts.get(identity) \
        if isinstance(artifacts, dict) else None
    if isinstance(manifest, dict) and any(
            isinstance(manifest.get(fmt), dict) for fmt in disabled):
        return True
    done_keys = {"pdf": "pdf_done", "pdfa": "pdfa_done",
                 "md": "md_done", "warc": "warc_done",
                 "epub": "epub_data"}
    for fmt in disabled:
        key = done_keys.get(fmt)
        if not key:
            continue
        for entry in checkpoint.get(key) or []:
            entry_url = entry.get("url") \
                if isinstance(entry, dict) else entry
            entry_url = str(entry_url or "")
            if entry_url and url and (
                    entry_url == url
                    or normalize_url(entry_url) == normalize_url(url)):
                return True
    try:
        assessed = assess_post_outputs(
            base_dir, post_info, checkpoint,
            pdf="pdf" in disabled, md="md" in disabled,
            epub="epub" in disabled, warc="warc" in disabled,
            pdfa="pdfa" in disabled,
            manifest=manifest if isinstance(manifest, dict) else None)
    except Exception:
        return False
    return any(assessed.values())


class _GotoStatusError(RuntimeError):
    """Transient HTTP goto status (429/5xx) raised to trigger retry."""

    def __init__(self, status):
        super().__init__(f"HTTP {status} (transient goto status)")
        self.status = status


async def _goto_page(page, url):
    """page.goto wrapper: transient statuses raise for retry_async."""
    response = await page.goto(
        url, wait_until="domcontentloaded",
        timeout=int(DEFAULT_PAGE_TIMEOUT * 1000))
    try:
        status = int(getattr(response, "status", None))
    except (TypeError, ValueError):
        status = None
    if status in (408, 425, 429) or (
            status is not None and 500 <= status < 600):
        raise _GotoStatusError(status)
    return response


def _note_epub_source_change(checkpoint, year) -> None:
    """Record a year whose EPUB sources changed this run.

    Stored under a private ("_"-prefixed) checkpoint key, which
    save_checkpoint never persists; run()'s EPUB stage reads it to
    skip rebuilding books that cannot have changed.
    """
    if not isinstance(checkpoint, dict):
        return
    try:
        changed = checkpoint.setdefault("_epub_changed_years", set())
        changed.add(int(year))
    except (TypeError, ValueError):
        pass


async def archive_post(
    context: BrowserContext, post_info: dict, base_dir: Path,
    checkpoint: dict, pdf: bool, md: bool, epub: bool, warc: bool,
    pdfa: bool, read_only: bool, pbar: tqdm,
    refresh_post: bool = False,
    allow_permanent_skip: bool = False,
) -> dict:
    """Archive a single LiveJournal post in multiple formats.
    
    This function handles the complete archival workflow for a single post:
    1. Navigates to the post URL using Playwright browser
    2. Attempts to expand all comments (if they exist)
    3. Extracts post content and metadata using BeautifulSoup
    4. Generates requested output formats (PDF, Markdown, WARC)
    5. Downloads and embeds images for Markdown format
    6. Tracks progress in checkpoint file for resumability
    7. Skips already-archived content to avoid duplication
    
    Args:
        context: Playwright browser context for page operations
        post_info: Dictionary containing post metadata with keys:
            - url (str): Full URL to the LiveJournal post
            - date (str): Post date in YYYY-MM-DD format
            - time (str): Post time in HH:MM format
            - title (str): Post title/subject
        base_dir: Root directory for archive output
        checkpoint: Dictionary tracking archival progress with keys:
            - pdf_done (list): URLs of posts with completed PDFs
            - md_done (list): URLs of posts with completed Markdown
            - warc_done (list): URLs of posts with completed WARC
            - pdfa_done (list): URLs of posts with completed PDF/A
            - epub_data (list): Un-migrated legacy EPUB refs (normally empty;
              the yearly SQLite stores are authoritative)
            - checked (list): All processed URLs
            - failed (list): Failed posts with error reasons
        pdf: Whether to generate PDF files
        md: Whether to generate Markdown files with local images
        epub: Whether to collect data for EPUB book generation
        warc: Whether to save raw HTML in WARC format
        pdfa: Whether to convert PDFs to archival PDF/A format
        read_only: If True, only checks status without downloading
        pbar: tqdm progress bar for visual feedback
        allow_permanent_skip: Normal runs only: when every missing
            format already has a permanent ledger record (and no
            pending revision exists), skip the visit entirely and
            report a permanent gap (result["_permanent_skip"]).
            Recovery callers leave this False.
    
    Returns:
        dict: Per-format outcomes for every requested format
        ({"pdf": "created"|"reused"|"failed", "pdfa": ..., "md": ...,
        "epub": ..., "warc": ...}; epub = source-entry outcome).
        When PDF/A is requested without PDF, the result also carries
        "pdf_dependency": True. Use _post_fully_archived() for a bool.
    
    Side Effects:
        - Creates year-based subdirectories in base_dir
        - Writes files to disk (PDF, Markdown, images, WARC)
        - Updates checkpoint dictionary with progress
        - Logs operations and errors to configured logger
        - Updates progress bar description
    
    File Naming:
        Files are named using pattern:
        {date}_{time}.{sanitized_title}.{post_id}.{ext}, where
        post_id is the numeric LJ ID from the post URL (unique
        within the journal). Posts whose URL has no ID keep the
        plain legacy name, with a synthetic .n1/.n2 suffix only
        when another ID-less post would collide on the same name.
        Legacy-named files are renamed to the new names on the
        next normal run.
        Example: 2005-03-15_14-30.My_First_Post.123456789.pdf
        
    Error Handling:
        - Gracefully handles missing comments (posts without comments)
        - Continues if content selectors don't match (tries all variants)
        - Logs errors but continues to next format on failure
        - Tracks failed posts in checkpoint for later review
        - Always closes browser page in finally block
    
    Notes:
        - Uses retry logic with exponential backoff for network operations
        - Respects rate limiting between requests
        - Downloads images with 3 retry attempts
        - Skips already-archived content based on checkpoint
        - In read-only mode, reports status without file operations
    """
    url = post_info['url']
    date_str = post_info['date']
    time_str = post_info['time']
    stored_title = post_info['title']

    requested = _requested_formats(pdf, md, epub, warc, pdfa)
    created_this_run: set[str] = set()
    pdf_created_this_run = False
    # fmt -> (error text, exception, status) captured at each
    # per-format except site, threaded into the failure ledger.
    format_errors: dict = {}
    # Content-refresh probe outcome (only when run() opted this post
    # in): None/"unchanged"/"changed"/"failed"/"unavailable". Threaded
    # into every return via _outcomes_result as result["_refresh"].
    refresh_status = None
    source_upserted = False
    capture_fingerprint = None
    pdf_dependency = bool(pdfa and not pdf)
    page = None

    pbar.set_description(f"Processing: {stored_title[:30]}")
    logger.info(f"Processing: {url} ({date_str} {time_str})")

    # ---- Local resolution + preflight (browser only if something is
    # actually missing; checkpoint listing alone never suffices) ----
    paths = _post_paths(base_dir, post_info, checkpoint)
    filename_base = paths["filename_base"]
    legacy_base = paths["legacy_base"]
    year = paths["year"]
    epub_date = paths["epub_date"]
    pdf_dir = paths["pdf_dir"]
    pdfa_dir = paths["pdfa_dir"]
    post_pdf_path = paths["post_pdf_path"]
    pdfa_path = paths["pdfa_path"]
    post_md_path = paths["post_md_path"]
    md_post_dir = paths["md_post_dir"]
    warc_path = paths["warc_path"]

    # Legacy (pre-ID) names: one-time rename migration (normal mode
    # only), done before assessment so renamed files count complete.
    if not read_only and legacy_base != filename_base:
        _rename_legacy_file(paths["legacy_pdf_path"], post_pdf_path)
        _rename_legacy_file(paths["legacy_pdfa_path"], pdfa_path)
        _rename_legacy_file(paths["legacy_warc_path"], warc_path)
        _migrate_legacy_markdown(
            legacy_base, filename_base,
            paths["legacy_md_path"], post_md_path,
            paths["legacy_md_dir"], md_post_dir,
        )

    # Pending source revision (G2): read once up front so preflight
    # completeness is judged against it. With a yearly store in play
    # (epub or md enabled) the DB pending governs. With neither
    # (PDF/PDF-A/WARC-only), a checkpoint-side pending revision is
    # used instead (H4): it is read for preflight and cleared once
    # promoted / superseded / a DB source upsert succeeds.
    pending_revision = None
    pending_fp = None
    ckpt_pending = _checkpoint_pending_entry(
        checkpoint, post_identity_key(post_info))
    ckpt_pending_fp = ckpt_pending["fingerprint"] if ckpt_pending \
        else None
    if epub or md:
        try:
            if epub_db_path(base_dir, int(year)).exists():
                _pid_epub = epub_entry_id(url, stored_title, epub_date)
                with YearEpubStore(base_dir, int(year),
                                   create=False) as _store:
                    pending_revision = _store.get_pending_revision(
                        _pid_epub)
                if pending_revision:
                    pending_fp = pending_revision["fingerprint"]
        except Exception as e:
            logger.debug(f"Pending revision lookup failed: {e}")
    elif ckpt_pending:
        pending_fp = ckpt_pending_fp

    def _save_checkpoint_now():
        # H5: checkpoint pending_revisions are persisted the
        # moment they change (store/replace/clear), not only at
        # run()'s periodic saves, so a kill loses nothing held
        # solely in memory. save_checkpoint converges the dict
        # only after a successful write, so a failure cannot
        # corrupt in-memory state.
        if not read_only:
            save_checkpoint(base_dir, checkpoint)

    def _clear_ckpt_pending():
        nonlocal ckpt_pending, ckpt_pending_fp, pending_fp
        if ckpt_pending is None:
            return
        _fp = ckpt_pending_fp
        _identity = post_identity_key(post_info)
        _record_tombstone(checkpoint, "pending", _identity)
        pendings = checkpoint.get("pending_revisions")
        if isinstance(pendings, dict):
            pendings.pop(_identity, None)
        ckpt_pending = None
        ckpt_pending_fp = None
        if pending_fp == _fp:
            pending_fp = None
        _save_checkpoint_now()

    def _assess():
        pid = post_identity_key(post_info)
        artifacts = checkpoint.get("artifacts")
        manifest = artifacts.get(pid) \
            if isinstance(artifacts, dict) else None
        return assess_post_outputs(
            base_dir, post_info, checkpoint,
            pdf=pdf, md=md, epub=epub, warc=warc, pdfa=pdfa,
            manifest=manifest, pending_fingerprint=pending_fp)

    def _db_fingerprint():
        """Stored yearly-DB fingerprint for this post, or None."""
        try:
            if not epub_db_path(base_dir, int(year)).exists():
                return None
            pid_epub = epub_entry_id(url, stored_title, epub_date)
            with YearEpubStore(base_dir, int(year),
                               create=False) as _store:
                return _store.get_post_fingerprint(pid_epub)
        except Exception as e:
            logger.debug(f"DB fingerprint lookup failed: {e}")
            return None

    def _db_source_status():
        """Yearly-DB source_status for this post, or None."""
        try:
            if not epub_db_path(base_dir, int(year)).exists():
                return None
            pid_epub = epub_entry_id(url, stored_title, epub_date)
            with YearEpubStore(base_dir, int(year),
                               create=False) as _store:
                row = _store.get_post(pid_epub)
            return row.get("source_status") if isinstance(row, dict) \
                else None
        except Exception as e:
            logger.debug(f"DB source_status lookup failed: {e}")
            return None

    _fp_unset = object()

    def _record_manifest(fmt, sha, fingerprint=_fp_unset,
                         validation=None):
        if fingerprint is _fp_unset:
            fingerprint = capture_fingerprint
            if fingerprint is None:
                fingerprint = _db_fingerprint()
        record_artifact(checkpoint, post_identity_key(post_info), fmt,
                        sha, fingerprint, _utc_now_iso(),
                        validation=validation)

    def _apply_refresh_changed(final):
        """Refresh-changed: a format counts satisfied only if it was
        created this run or its manifest source_fingerprint equals
        the current capture fingerprint. Preserved stale artifacts
        (whose manifest still matches their own old bytes) must not
        mask a failed regeneration."""
        if refresh_status != "changed" \
                or capture_fingerprint is None:
            return final
        pid = post_identity_key(post_info)
        artifacts = checkpoint.get("artifacts")
        manifest = artifacts.get(pid) \
            if isinstance(artifacts, dict) else None
        adjusted = dict(final)
        for fmt_key in list(adjusted):
            if fmt_key in created_this_run:
                continue
            if fmt_key == "epub":
                satisfied = _db_fingerprint() == capture_fingerprint
            else:
                entry = manifest.get(fmt_key) \
                    if isinstance(manifest, dict) else None
                satisfied = isinstance(entry, dict) and entry.get(
                    "source_fingerprint") == capture_fingerprint
            if not satisfied:
                adjusted[fmt_key] = False
        return adjusted

    def _finish():
        final = _apply_refresh_changed(_assess())
        unsatisfied = [f for f, ok in final.items() if not ok]
        pid = post_identity_key(post_info)
        for fmt_key, ok in final.items():
            if ok:
                clear_format_failure(checkpoint, pid, fmt_key)
        if unsatisfied:
            reason = f"Unsatisfied formats: {', '.join(unsatisfied)}"
            logger.error(f"Archive incomplete for {url}: {reason}")
            for fmt_key in unsatisfied:
                err_text, exc, status = format_errors.get(
                    fmt_key, (reason, None, None))
                record_format_failure(
                    checkpoint, pid, url, fmt_key, err_text,
                    status=status, exception=exc)
            return _outcomes_result(requested, created_this_run,
                                    unsatisfied=unsatisfied,
                                    pdf_dependency=pdf_dependency,
                                    refresh_status=refresh_status)
        # Checkpoint pending promotion: every requested format's
        # manifest source_fingerprint equals the pending fingerprint
        # (they were generated from that capture) -> clear it.
        if ckpt_pending is not None and not (epub or md):
            _arts = checkpoint.get("artifacts")
            _man = _arts.get(pid) if isinstance(_arts, dict) else None
            if isinstance(_man, dict) and all(
                    isinstance(_man.get(f), dict)
                    and _man[f].get("source_fingerprint")
                    == ckpt_pending_fp for f in requested):
                _clear_ckpt_pending()
        # Fully satisfied: drop any orphan legacy entry (no ledger
        # entry left for this post, e.g. failures predating it).
        if pid not in (checkpoint.get("post_failures") or {}):
            _clear_failed(checkpoint, url)
        add_unique(checkpoint, "checked", url)
        return _outcomes_result(requested, created_this_run,
                                pdf_dependency=pdf_dependency,
                                refresh_status=refresh_status)

    def _mark_source_unavailable():
        """Record source_status='unavailable' in the yearly DB (if
        the post was captured before); artifacts are kept as-is."""
        try:
            if not epub_db_path(base_dir, int(year)).exists():
                return
            pid_epub = epub_entry_id(url, stored_title, epub_date)
            with YearEpubStore(base_dir, int(year)) as store:
                store.set_source_status(pid_epub, "unavailable")
        except Exception as e:
            logger.debug(f"Could not mark source unavailable: {e}")

    try:
        assessment = _assess()
        missing = [f for f, ok in assessment.items() if not ok]

        if read_only:
            # Per-post EPUB completeness is the verified yearly-DB
            # entry; the yearly book file itself is checked by run()
            # per year (there is no single global book any more).
            if missing:
                logger.warning(
                    f"Read-only check: archive incomplete for {filename_base}, "
                    f"missing: {', '.join(missing)}"
                )
                return _outcomes_result(requested, created_this_run,
                                        unsatisfied=missing,
                                        pdf_dependency=pdf_dependency)
            logger.info(f"Would archive: {filename_base}")
            return _outcomes_result(requested, created_this_run,
                                    pdf_dependency=pdf_dependency)

        if refresh_post and not missing \
                and _db_source_status() == "unavailable":
            # Known-gone source (DB row): skip the refresh probe too —
            # no page visit, last_checked_at untouched; the post stays
            # fully archived on its existing artifacts.
            pid = post_identity_key(post_info)
            for fmt_key in requested:
                clear_format_failure(checkpoint, pid, fmt_key)
            if pid not in (checkpoint.get("post_failures") or {}):
                _clear_failed(checkpoint, url)
            add_unique(checkpoint, "checked", url)
            return _outcomes_result(requested, created_this_run,
                                    pdf_dependency=pdf_dependency)

        if not missing and not refresh_post:
            # Fully archived already: zero browser pages, zero writes.
            # (A refresh candidate bypasses this and is probed below.)
            pid = post_identity_key(post_info)
            for fmt_key in requested:
                clear_format_failure(checkpoint, pid, fmt_key)
            if pid not in (checkpoint.get("post_failures") or {}):
                _clear_failed(checkpoint, url)
            add_unique(checkpoint, "checked", url)
            return _outcomes_result(requested, created_this_run,
                                    pdf_dependency=pdf_dependency)

        # Only PDF/A missing and a valid PDF exists: convert locally.
        if missing == ["pdfa"] and _file_present(post_pdf_path) \
                and not refresh_post:
            try:
                pdfa_result = await convert_pdf_to_pdfa_async(
                    post_pdf_path, pdfa_dir)
                if pdfa_result is not None:
                    _record_manifest(
                        "pdfa", _sha256_file(pdfa_result),
                        validation=await validate_pdfa_level_async(
                            pdfa_result))
                    add_unique(checkpoint, "pdfa_done", url)
                    created_this_run.add("pdfa")
            except Exception as e:
                format_errors["pdfa"] = (str(e), e, None)
                logger.error(f"Failed to convert to PDF/A: {e}",
                             exc_info=True)
            return _finish()

        # Normal-run permanent skip (issue #9 item 1): every missing
        # format already has a permanent ledger record and no pending
        # revision exists, so the source is gone — do not open a page,
        # do not record/increment any failure, do not touch files.
        if allow_permanent_skip and missing and pending_fp is None \
                and ckpt_pending is None \
                and _missing_formats_all_permanent(
                    checkpoint, post_identity_key(post_info), missing):
            logger.info(
                f"Skipping permanently gone post: {url} "
                f"(missing: {', '.join(missing)})")
            return _outcomes_result(requested, created_this_run,
                                    unsatisfied=missing,
                                    pdf_dependency=pdf_dependency,
                                    permanent_skip=True)

        # ---- Browser stage: visit once, generate only the missing ----
        missing_set = set(missing)
        page = await context.new_page()
        # review12 #24 M4: capture the page's stylesheet/font
        # responses from here on. The handler records metadata only
        # (never awaits) and the bodies are read once, at the drain
        # point after the final page.content(). A page without an
        # event API simply gets no capture: best-effort, never fatal.
        resource_collector = _PageResourceCollector()
        _attach_page_resource_collector(page, resource_collector)

        # Navigate to post with longer timeout and retry; transient
        # HTTP statuses raise inside _goto_page so retry_async retries
        # them (429/5xx -> transient failure after retries exhaust).
        goto_response = await retry_async(_goto_page, page, url)
        goto_status = getattr(goto_response, "status", None)
        if goto_status in (404, 410):
            # Deleted source: keep existing artifacts, mark the DB
            # row unavailable, and record permanent failures only
            # for the still-missing formats.
            logger.error(f"Post source gone (HTTP {goto_status}): {url}")
            _mark_source_unavailable()
            pid = post_identity_key(post_info)
            for fmt_key in requested:
                if fmt_key not in missing:
                    clear_format_failure(checkpoint, pid, fmt_key)
            for fmt_key in missing:
                record_format_failure(
                    checkpoint, pid, url, fmt_key,
                    f"HTTP {goto_status} (source unavailable)",
                    kind="permanent")
            if refresh_post:
                refresh_status = "unavailable"
            return _outcomes_result(requested, created_this_run,
                                    unsatisfied=missing,
                                    pdf_dependency=pdf_dependency,
                                    hard_failure=True,
                                    refresh_status=refresh_status)

        if goto_status in (401, 403):
            # Blocked (login wall / forbidden): record blocked for the
            # still-missing formats, write no artifacts from this
            # capture; already-complete formats stay complete.
            logger.error(f"Post fetch blocked (HTTP {goto_status}): {url}")
            pid = post_identity_key(post_info)
            for fmt_key in requested:
                if fmt_key not in missing:
                    clear_format_failure(checkpoint, pid, fmt_key)
            for fmt_key in missing:
                record_format_failure(
                    checkpoint, pid, url, fmt_key,
                    f"HTTP {goto_status} (blocked)",
                    kind="blocked", status=goto_status)
            if refresh_post:
                refresh_status = "failed"
            return _outcomes_result(requested, created_this_run,
                                    unsatisfied=missing,
                                    pdf_dependency=pdf_dependency,
                                    hard_failure=True,
                                    refresh_status=refresh_status)

        # Wait a bit for page to stabilize
        await page.wait_for_timeout(int(DEFAULT_PAGE_PAUSE * 1000))

        # Check if post has comments before trying to expand
        html = await page.content()
        soup_check = BeautifulSoup(html, 'html.parser')

        # Look for actual comment content, not just the word "comments"
        # Check for comment containers, not metadata
        post_has_comments = has_comments(soup_check)

        # Captcha/challenge or adult-confirm wall with no entry: a
        # blocked capture must never produce artifacts.
        _has_entry = any(
            soup_check.select_one(sel) for sel in CONTENT_SELECTORS)
        if not _has_entry and _page_is_blocked_wall(soup_check):
            logger.error(f"Post fetch blocked (challenge wall): {url}")
            pid = post_identity_key(post_info)
            for fmt_key in requested:
                if fmt_key not in missing:
                    clear_format_failure(checkpoint, pid, fmt_key)
            for fmt_key in missing:
                record_format_failure(
                    checkpoint, pid, url, fmt_key,
                    "Blocked wall (captcha/challenge detected)",
                    kind="blocked")
            if refresh_post:
                refresh_status = "failed"
            return _outcomes_result(requested, created_this_run,
                                    unsatisfied=missing,
                                    pdf_dependency=pdf_dependency,
                                    hard_failure=True,
                                    refresh_status=refresh_status)

        expand_stats = {"found": 0, "clicked": 0, "failed": 0}
        if post_has_comments:
            logger.debug("Post has comments, scrolling to load all content")
            try:
                _expand_result = await expand_comments(page)
                if isinstance(_expand_result, dict):
                    expand_stats = _expand_result
            except Exception as e:
                logger.debug(f"Could not scroll page: {e}")
        else:
            logger.debug("Post has no comments, skipping scroll")

        # Get page content (refresh after scrolling if comments exist)
        if post_has_comments:
            html = await page.content()

        soup = BeautifulSoup(html, 'html.parser')

        # Extract entry content (post + comments)
        entry_div = None
        for sel in CONTENT_SELECTORS:
            entry_div = soup.select_one(sel)
            if entry_div:
                break

        if not entry_div:
            logger.warning(f"Could not extract content for {url}")
            pid = post_identity_key(post_info)
            for fmt_key in requested:
                if fmt_key not in missing:
                    clear_format_failure(checkpoint, pid, fmt_key)
            for fmt_key in missing:
                record_format_failure(
                    checkpoint, pid, url, fmt_key,
                    "Could not extract content: entry selector missing",
                    kind="suspect")
            if refresh_post:
                refresh_status = "failed"
            return _outcomes_result(requested, created_this_run,
                                    unsatisfied=missing,
                                    pdf_dependency=pdf_dependency,
                                    hard_failure=True,
                                    refresh_status=refresh_status)

        logger.debug(
            f"Post metadata - Date: {date_str}, Time: {time_str}, "
            f"Title: {sanitize_filename(stored_title)}")

        # Capture + fingerprint: always computed (from the pristine
        # entry markup, before embed rewrites img srcs) so every
        # yearly-DB source record carries it. Comments are extracted
        # from their own container, independent of the entry div;
        # live expand stats are merged into the extraction result.
        comments_info = extract_comments_structured(soup)
        if post_has_comments:
            comments_info["expanders_found"] = expand_stats.get(
                "found", comments_info["expanders_found"])
            comments_info["expanders_clicked"] = expand_stats.get(
                "clicked", 0)
            comments_info["expanders_failed"] = expand_stats.get(
                "failed", 0)
            if comments_info["expanders_failed"]:
                comments_info["complete"] = False
        comments_html = comments_info["comments_html"]
        comment_count = int(comments_info["count"])
        # Persisted per post (G4): 'partial' flags incomplete comment
        # expansion without blocking format completeness — the
        # visible comments are archived either way, and the capture
        # fingerprint already includes comments_html.
        comments_status = derive_comments_status(comments_info)
        logger.debug(
            f"Comments: count={comment_count} "
            f"complete={comments_info['complete']} "
            f"expanders_found={comments_info['expanders_found']} "
            f"clicked={comments_info['expanders_clicked']} "
            f"failed={comments_info['expanders_failed']}")
        # review12 #24 M4 / #26: the SINGLE drain point — after the
        # final page.content() and the comment extraction, before any
        # store write. The fragment passed here is the inline CSS the
        # builder can rewrite. Only the EPUB consumer needs captured
        # resources, so a PDF/MD-only run never pays for reading
        # stylesheet/image bodies.
        # review13 #30: resources are captured from the same browser
        # session whenever EPUB styling is applicable, including a
        # refresh that found no missing format. A capture exception is
        # None (unknown), never [] (authoritative empty): a failed
        # capture must not erase previously stored associations.
        resource_records = None
        stylesheet_metadata = None
        styling_fingerprint_value = None
        resource_capture_error = None
        if epub and ("epub" in missing_set or refresh_post):
            try:
                stylesheet_metadata = await _capture_document_stylesheets(
                    page)
                resource_records = await _drain_page_resources(
                    resource_collector, url,
                    html_text=_entry_html_with_comments(
                        str(entry_div), comments_html),
                    stylesheets=stylesheet_metadata)
                styling_fingerprint_value = _styling_fingerprint(
                    resource_records, stylesheet_metadata)
            except Exception as e:
                resource_capture_error = str(e)
                logger.warning(
                    f"Resource capture failed for {url}; keeping "
                    f"previous styling associations: {e}")
                resource_records = None
                styling_fingerprint_value = None
        # Fingerprint parity: images use the embed pipeline's own
        # candidate rules (srcset>src>data-src>data-original), and
        # tags/security come from best-effort markup extraction
        # (see extract_post_meta), not hard-coded empties. Comment
        # images join the probe in combined order (entry first,
        # then comments — H3), and the capture title is the page
        # title when present so title-only edits are detectable.
        # Filename bases stay ledger-derived (computed above from
        # post_info): a page-title edit never renames files here.
        post_meta = extract_post_meta(soup)
        capture_title = post_meta.get("title") or stored_title
        comments_soup = (BeautifulSoup(comments_html, "html.parser")
                         if comments_html else None)
        capture_images = _image_candidate_urls(entry_div, url)
        if comments_soup is not None:
            capture_images += _image_candidate_urls(comments_soup, url)
        capture_fingerprint = calculate_content_fingerprint({
            "html": str(entry_div), "comments": comments_html,
            "title": capture_title, "date": date_str, "time": time_str,
            "tags": post_meta["tags"],
            "security": post_meta["security"],
            "images": capture_images,
        })

        if refresh_post:
            pid_epub = epub_entry_id(url, stored_title, epub_date)
            db_fingerprint = None
            db_styling_fingerprint = None
            try:
                _identity = post_identity_key(post_info)
                if epub_db_path(base_dir, int(year)).exists():
                    with YearEpubStore(base_dir, int(year),
                                       create=False) as _store:
                        db_fingerprint = _stored_fingerprint_for(
                            checkpoint, _identity, _store,
                            epub_id=pid_epub)
                        _stored_post = _store.get_post(pid_epub)
                        if _stored_post is not None:
                            db_styling_fingerprint = _stored_post.get(
                                "styling_fingerprint")
                else:
                    # No yearly DB (PDF/WARC-only): manifest fallback.
                    db_fingerprint = _stored_fingerprint_for(
                        checkpoint, _identity, None)
            except Exception as e:
                logger.debug(f"Refresh fingerprint lookup failed: {e}")
            # A legacy/unfingerprinted row is *unknown*, not changed:
            # the first successful refresh records the baseline without
            # regenerating every artifact. Later captures compare.
            styling_changed = (
                bool(db_styling_fingerprint)
                and styling_fingerprint_value is not None
                and db_styling_fingerprint != styling_fingerprint_value)
            if db_fingerprint is not None \
                    and db_fingerprint == capture_fingerprint \
                    and not styling_changed:
                refresh_status = "unchanged"
                # Keep the preflight missing set: only genuinely
                # missing formats are generated below (usually none).
                try:
                    if epub_db_path(base_dir, int(year)).exists():
                        with YearEpubStore(base_dir, int(year)) as _store:
                            _store.touch_post_checked(
                                pid_epub, _utc_now_iso())
                            if styling_fingerprint_value \
                                    and not db_styling_fingerprint:
                                _store.record_styling_state(
                                    pid_epub,
                                    styling_fingerprint_value,
                                    error=resource_capture_error)
                            elif resource_capture_error:
                                _store.record_styling_state(
                                    pid_epub,
                                    db_styling_fingerprint,
                                    error=resource_capture_error)
                except Exception as e:
                    logger.debug(f"Could not touch last_checked_at: {e}")
                if not missing:
                    # Unchanged and fully archived: the touch above
                    # is the only write; no artifact regeneration.
                    pid = post_identity_key(post_info)
                    for fmt_key in requested:
                        clear_format_failure(checkpoint, pid, fmt_key)
                    if pid not in (checkpoint.get("post_failures")
                                   or {}):
                        _clear_failed(checkpoint, url)
                    add_unique(checkpoint, "checked", url)
                    return _outcomes_result(
                        requested, created_this_run,
                        pdf_dependency=pdf_dependency,
                        refresh_status=refresh_status)
            else:
                refresh_status = "changed"
                # Force regeneration of every enabled format from
                # this capture; the source upsert below stores the
                # new revision together with its fingerprint.
                missing_set = set(requested)

        # Generate PDF (pdfa implies needing the PDF source); regenerate
        # when the preflight found it missing/invalid. Never on a
        # refresh-changed post when both pdf and pdfa are disabled:
        # disabled formats stay untouched on disk.
        if (pdf or pdfa) and (
            "pdf" in missing_set
            or ("pdfa" in missing_set and not _file_present(post_pdf_path))
            or (refresh_post and refresh_status == "changed")
        ):
            try:
                pdf_dir.mkdir(parents=True, exist_ok=True)

                async def _write_pdf(tmp):
                    await page.pdf(path=str(tmp), format="A4",
                                   print_background=True)

                pdf_sha = await commit_artifact_async(
                    post_pdf_path, _write_pdf, _pdf_bytes_present)
                logger.info(f"Saved PDF: {post_pdf_path.name}")
                _record_manifest("pdf", pdf_sha)
                add_unique(checkpoint, "pdf_done", url)
                pdf_created_this_run = True
                if pdf:
                    created_this_run.add("pdf")
            except Exception as e:
                format_errors["pdf"] = (str(e), e, None)
                logger.error(f"Failed to generate PDF: {e}", exc_info=True)

        # Convert to PDF/A if requested and missing; only mark done
        # on success.
        if "pdfa" in missing_set:
            if _file_present(post_pdf_path):
                # Refresh-changed but the PDF was not regenerated this
                # run: converting the stale PDF must not stamp the
                # new capture fingerprint, nor count as created.
                stale_source = refresh_status == "changed" \
                    and not pdf_created_this_run
                try:
                    pdfa_result = await convert_pdf_to_pdfa_async(
                        post_pdf_path, pdfa_dir)
                    if pdfa_result is not None:
                        pdfa_level = await validate_pdfa_level_async(
                            pdfa_result)
                        if stale_source:
                            _record_manifest(
                                "pdfa", _sha256_file(pdfa_result),
                                fingerprint=_db_fingerprint(),
                                validation=pdfa_level)
                            format_errors["pdfa"] = format_errors.get(
                                "pdf", ("PDF/A source PDF is stale "
                                        "(not regenerated)", None, None))
                        else:
                            _record_manifest(
                                "pdfa", _sha256_file(pdfa_result),
                                validation=pdfa_level)
                            add_unique(checkpoint, "pdfa_done", url)
                            created_this_run.add("pdfa")
                except Exception as e:
                    format_errors["pdfa"] = (str(e), e, None)
                    logger.error(f"Failed to convert to PDF/A: {e}", exc_info=True)
            else:
                if "pdf" in format_errors:
                    format_errors["pdfa"] = format_errors["pdf"]
                else:
                    format_errors["pdfa"] = (
                        "PDF missing on disk for PDF/A conversion",
                        None, None)
                logger.warning(f"PDF/A skipped, PDF missing on disk: {post_pdf_path.name}")

        # Generate Markdown with images and collect EPUB data. Only
        # (re)download images when a needed format is missing.
        image_records = []
        need_md = "md" in missing_set
        need_epub = "epub" in missing_set
        need_images = need_md or need_epub
        # review12 #24 §7 tri-state parity with images: only a run
        # that actually drained responses passes an explicit list
        # (incl. [] = confirmed zero stylesheets). A run that did
        # not drain (PDF/WARC-only, or md-only re-embed of an
        # already-complete epub) passes None, which preserves the
        # stored resource rows instead of clearing them.
        _capture_resources = resource_records if need_epub else None
        if need_images:
            try:
                # H3: comment images go through the same pipeline
                # (comments_soup is rewritten in place, ordinals
                # continue). Signature-aware dispatch keeps older
                # embed callables (test stubs) on the legacy path.
                _embed = embed_images_and_save
                _embed_kwargs = {}
                try:
                    _params = inspect.signature(_embed).parameters
                    if "comments_soup" in _params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in _params.values()):
                        _embed_kwargs["comments_soup"] = comments_soup
                    # H5 per-consumer status: only explicit params
                    # (legacy stubs stay on the old call shape).
                    if "epub_enabled" in _params:
                        _embed_kwargs["epub_enabled"] = need_epub
                    if "md_enabled" in _params:
                        _embed_kwargs["md_enabled"] = need_md
                except (TypeError, ValueError):
                    _embed_kwargs = {}
                img_count, image_records = await _embed(
                    entry_div, md_post_dir, date_str,
                    write_files=need_md, post_url=url, **_embed_kwargs)
                if _embed_kwargs and comments_soup is not None:
                    comments_html = str(comments_soup)
                # Image ledger: every fetched image is recorded in
                # the yearly DB for the formats it was fetched for
                # (Ruling 7), so later recovery never reopens the post.
                consumers = ",".join(
                    name for name, on in (("epub", need_epub),
                                          ("md", need_md)) if on)
                for rec in image_records:
                    rec.setdefault("consumers", consumers)
                    if rec.get("status") != "downloaded" \
                            and rec.get("kind") is None:
                        kind, nxt = _image_kind_and_retry(
                            rec.get("status"), rec.get("error"),
                            rec.get("attempts"))
                        rec["kind"] = kind
                        rec["next_retry_at"] = nxt

                if need_md:
                    md_content = markdownify(str(entry_div), heading_style="ATX")
                    # Images live in md/<year>/<base>/images/ but the .md
                    # file sits at md/<year>/<base>.md; fix relative links.
                    # (Soup srcs stay ./images/... for the EPUB path.)
                    md_content = md_content.replace("./images/", f"./{filename_base}/images/")
                    if comment_count > 0 and comments_html:
                        comments_md = markdownify(
                            comments_html, heading_style="ATX").strip()
                        # Comment images were embedded like entry
                        # images (./images/...); point them at the
                        # per-post images dir like the entry links.
                        comments_md = comments_md.replace(
                            "./images/", f"./{filename_base}/images/")
                        if comments_md:
                            md_content = (
                                md_content.rstrip()
                                + "\n\n## Comments\n\n"
                                + comments_md + "\n")
                    front_matter = build_markdown_front_matter(
                        title=capture_title, date=date_str,
                        time=time_str, url=url,
                        post_id=extract_post_id(url),
                        tags=post_meta["tags"],
                        security=post_meta["security"],
                        comment_count=comment_count)
                    post_md_path.parent.mkdir(parents=True, exist_ok=True)
                    md_bytes = (front_matter + md_content).encode("utf-8")
                    md_sha = commit_artifact(
                        post_md_path,
                        lambda tmp: Path(tmp).write_bytes(md_bytes),
                        _file_present)
                    _record_manifest("md", md_sha)

                    logger.info(f"Saved Markdown: {post_md_path.name} ({img_count} images)")
                    add_unique(checkpoint, "md_done", url)
                    created_this_run.add("md")

                if need_epub or (need_md and image_records):
                    epub_entry = {
                        "url": url,
                        "title": capture_title,
                        "date": epub_date,
                        "html": _entry_html_with_comments(
                            str(entry_div), comments_html),
                        "fingerprint": capture_fingerprint,
                        "last_checked_at": _utc_now_iso(),
                        "source_status": "ok",
                        "comment_count": comment_count,
                        "comments_status": comments_status,
                        "styling_fingerprint":
                            styling_fingerprint_value,
                        "styling_checked_at":
                            (_utc_now_iso()
                             if styling_fingerprint_value
                             else None),
                        "styling_error": resource_capture_error,
                    }
                    # Content goes to the yearly SQLite store
                    # immediately (binary media deduplicated by
                    # SHA-256); the checkpoint keeps no per-post ref.
                    # MD-only captures still write the image ledger
                    # (Ruling 7) so MD image recovery works locally.
                    # Refresh-changed captures defer the upsert until
                    # every requested format has succeeded (below), so
                    # the stored fingerprint is never advanced past a
                    # failed regeneration.
                    if refresh_status == "changed":
                        pass
                    else:
                        with YearEpubStore(base_dir, int(year)) as store:
                            _old_fp = store.get_post_fingerprint(
                                epub_entry_id(url, stored_title, epub_date))
                            store.upsert_post(
                                epub_entry, image_records,
                                _capture_resources,
                                comments_status=comments_status)
                        if _old_fp != capture_fingerprint:
                            _note_epub_source_change(checkpoint, year)
                        source_upserted = True
                        if need_epub:
                            created_this_run.add("epub")

            except Exception as e:
                # Image-download failures alone never land here (the
                # embed pipeline records them per image and returns);
                # only a genuine MD/EPUB generation exception does.
                for fmt_key in ("md", "epub"):
                    if fmt_key in missing_set:
                        format_errors[fmt_key] = (str(e), e, None)
                logger.error(f"Failed to generate Markdown: {e}", exc_info=True)

        # Save WARC
        if "warc" in missing_set:
            try:
                warc_sha = commit_artifact(
                    warc_path,
                    lambda tmp: write_warc(
                        Path(tmp), url, html, _utc_now_iso()),
                    _warc_file_present)
                _record_manifest("warc", warc_sha)
                logger.info(f"Saved WARC: {warc_path.name}")
                add_unique(checkpoint, "warc_done", url)
                created_this_run.add("warc")
            except Exception as e:
                format_errors["warc"] = (str(e), e, None)
                logger.error(f"Failed to save WARC: {e}", exc_info=True)

        # Refresh-changed capture with no MD/EPUB source write above
        # (e.g. PDF-only, or MD with no images): still store the new
        # source revision + fingerprint so the next refresh can
        # compare. Skipped when any generation failed, so a failed
        # format never silently replaces the stored fingerprint;
        # the F2 failure record drives recovery instead.
        if refresh_post and refresh_status == "changed" \
                and not source_upserted and not format_errors:
            try:
                with YearEpubStore(base_dir, int(year)) as store:
                    _pid_epub = epub_entry_id(url, stored_title, epub_date)
                    _old_fp = store.get_post_fingerprint(_pid_epub)
                    # H5 caller audit: embed ran -> explicit list
                    # (incl. [] = confirmed zero); embed did not
                    # run (PDF/WARC-only or already-complete
                    # md/epub) -> None preserves stored rows.
                    # _capture_resources follows the same rule.
                    _capture_images = image_records if need_images \
                        else None
                    store.upsert_post({
                        "url": url, "title": capture_title,
                        "date": epub_date,
                        "html": _entry_html_with_comments(
                            str(entry_div), comments_html),
                        "fingerprint": capture_fingerprint,
                        "last_checked_at": _utc_now_iso(),
                        "source_status": "ok",
                        "comment_count": comment_count,
                        "comments_status": comments_status,
                        "styling_fingerprint":
                            styling_fingerprint_value,
                        "styling_checked_at":
                            (_utc_now_iso()
                             if styling_fingerprint_value
                             else None),
                        "styling_error": resource_capture_error,
                    }, _capture_images, _capture_resources,
                        comments_status=comments_status)
                    # Full success: any pending revision is promoted
                    # by this upsert, so drop it.
                    store.clear_pending_revision(_pid_epub)
                if _old_fp != capture_fingerprint:
                    _note_epub_source_change(checkpoint, year)
                source_upserted = True
                pending_revision = None
                pending_fp = None
                if "epub" in requested:
                    created_this_run.add("epub")
            except Exception as e:
                # H1/8.2#3: an EPUB source-store failure this run is a
                # format error, not a silent log line — it must gate
                # pending promotion below and park the capture as
                # pending instead of dropping it.
                if epub:
                    format_errors.setdefault(
                        "epub", (str(e), e, None))
                elif md:
                    format_errors.setdefault(
                        "md", (str(e), e, None))
                logger.error(f"Could not store refreshed source: {e}")

        # Refresh-changed partial failure (G2): the new capture is
        # valid but some enabled format failed, so hold it as a
        # PENDING revision instead of discarding it. Main
        # html/fingerprint stay put; formats regenerate from the
        # pending html locally (recovery) and promotion happens only
        # once every enabled format is complete for the pending
        # fingerprint. Only applies with a yearly store in play
        # (epub or md enabled); PDF/WARC-only runs use the
        # checkpoint-side pending below instead (H4).
        if refresh_post and refresh_status == "changed" \
                and not source_upserted and format_errors \
                and (epub or md) and capture_fingerprint:
            try:
                _combined = _entry_html_with_comments(
                    str(entry_div), comments_html)
                _pid_epub = epub_entry_id(url, stored_title, epub_date)
                # H5: unknown-images capture (embed did not run)
                # stores pending images=None so promotion
                # preserves main rows. The same holds for captured
                # resources (review12 #24 §7): an unknown-resources
                # capture leaves the main post_resources rows alone.
                _capture_images = image_records if need_images \
                    else None
                with YearEpubStore(base_dir, int(year)) as store:
                    if store.get_post(_pid_epub) is None:
                        # Row must exist for the pending UPDATE; park
                        # the capture as an unfingerprinted main row.
                        store.upsert_post({
                            "url": url, "title": capture_title,
                            "date": epub_date, "html": _combined,
                            "fingerprint": None,
                            "last_checked_at": _utc_now_iso(),
                            "source_status": "ok",
                            "comment_count": comment_count,
                            "comments_status": comments_status,
                            "styling_fingerprint":
                                styling_fingerprint_value,
                            "styling_checked_at":
                                (_utc_now_iso()
                                 if styling_fingerprint_value
                                 else None),
                            "styling_error": resource_capture_error,
                        }, _capture_images, _capture_resources,
                            comments_status=comments_status)
                    # H1/8.1: the pending revision carries the SAME
                    # structured image records as the main upsert, so
                    # promotion never pairs new html with old images —
                    # and the SAME resource records, so promoted html
                    # never pairs with the old revision's stylesheets.
                    store.upsert_pending_revision(
                        _pid_epub, _combined, capture_fingerprint,
                        _utc_now_iso(),
                        comments_status=comments_status,
                        images=_capture_images,
                        resources=_capture_resources,
                        styling_fingerprint=(
                            styling_fingerprint_value),
                        styling_checked_at=(
                            _utc_now_iso()
                            if styling_fingerprint_value else None),
                        styling_error=resource_capture_error)
                pending_revision = {
                    "html": _combined,
                    "fingerprint": capture_fingerprint,
                    "comments_status": comments_status,
                    "styling_fingerprint":
                        styling_fingerprint_value,
                    "styling_checked_at":
                        (_utc_now_iso()
                         if styling_fingerprint_value else None),
                    "styling_error": resource_capture_error,
                    "captured_at": None}
                pending_fp = capture_fingerprint
            except Exception as e:
                if epub:
                    format_errors.setdefault(
                        "epub", (str(e), e, None))
                logger.error(f"Could not store pending revision: {e}")

        # Checkpoint-side pending (H4): same partial-failure capture,
        # but both epub and md are disabled this run so no yearly DB
        # pending is available. Store the full captured source html
        # (the same combined entry html a DB upsert would hold) in
        # the checkpoint; recovery regenerates locally from it. A
        # superseding capture simply replaces this entry.
        if refresh_post and refresh_status == "changed" \
                and not source_upserted and format_errors \
                and not (epub or md) and capture_fingerprint:
            try:
                _combined = _entry_html_with_comments(
                    str(entry_div), comments_html)
                _entry = {"html": _combined,
                          "fingerprint": capture_fingerprint,
                          "captured_at": _utc_now_iso(), "url": url}
                checkpoint.setdefault("pending_revisions", {})[
                    post_identity_key(post_info)] = _entry
                _discard_tombstone(checkpoint, "pending",
                                   post_identity_key(post_info))
                ckpt_pending = dict(_entry)
                ckpt_pending_fp = capture_fingerprint
                pending_fp = capture_fingerprint
                # H5: persist immediately (a kill -9 before the
                # next periodic save must not lose this revision).
                # A save failure is logged by this site's except
                # below; the in-memory entry is untouched either way.
                _save_checkpoint_now()
            except Exception as e:
                logger.error(
                    f"Could not store checkpoint pending revision: {e}")

        # Pending disposition for the other flows: a capture equal
        # to the pending fingerprint whose missing formats all
        # generated promotes it (or finds it already promoted by the
        # main upsert above); a newer capture supersedes it. A
        # failed generation keeps the pending revision for recovery.
        if pending_revision is not None:
            # H1/8.2#3: never promote (or clear) a pending revision
            # when EPUB generation recorded an error this run, even
            # if every other format is complete for it. EPUB
            # completeness-for-pending is otherwise satisfied by the
            # pending storage itself (circularity kept); the gate is
            # on this-run errors only. Disabled EPUB: unchanged.
            _epub_error = bool(epub and "epub" in format_errors)
            _pid_epub = epub_entry_id(url, stored_title, epub_date)
            if source_upserted and not _epub_error and (
                    capture_fingerprint != pending_fp
                    or not format_errors):
                try:
                    with YearEpubStore(base_dir, int(year)) as store:
                        store.clear_pending_revision(_pid_epub)
                except Exception as e:
                    logger.debug(
                        f"Could not clear pending revision: {e}")
                if capture_fingerprint == pending_fp \
                        and "epub" in requested:
                    created_this_run.add("epub")
                pending_revision = None
                pending_fp = None
            elif not source_upserted and capture_fingerprint \
                    and capture_fingerprint == pending_fp \
                    and not _epub_error \
                    and not format_errors:
                _promoted = False
                _old_fp = None
                try:
                    with YearEpubStore(base_dir, int(year)) as store:
                        _old_fp = store.get_post_fingerprint(_pid_epub)
                        _promoted = store.promote_pending_revision(
                            _pid_epub, checked_at=_utc_now_iso())
                except Exception as e:
                    logger.error(
                        f"Could not promote pending revision: {e}")
                if _promoted:
                    if _old_fp != capture_fingerprint:
                        _note_epub_source_change(checkpoint, year)
                    if "epub" in requested:
                        created_this_run.add("epub")
                    pending_revision = None
                    pending_fp = None

        # Checkpoint pending disposition (H4): cleared when a DB
        # source upsert succeeded error-free (a later epub/md-enabled
        # run supersedes the checkpoint copy), or when this capture
        # is the pending revision and every format is complete for
        # it (promotion: manifest fingerprints equal pending).
        if ckpt_pending is not None:
            if source_upserted and not format_errors:
                _clear_ckpt_pending()
            elif capture_fingerprint \
                    and capture_fingerprint == ckpt_pending_fp \
                    and not format_errors and all(_assess().values()):
                _clear_ckpt_pending()

        return _finish()

    except Exception as e:
        logger.error(f"Failed to archive {url}: {e}", exc_info=True)
        if refresh_post:
            _status = getattr(e, "status", None)
            if _status in (404, 410) or _text_status_code(
                    str(e)) in (404, 410):
                refresh_status = "unavailable"
            else:
                refresh_status = "failed"
        if _text_status_code(str(e)) in (404, 410):
            _mark_source_unavailable()
        try:
            final = _apply_refresh_changed(_assess())
            unsatisfied = [f for f, ok in final.items() if not ok]
        except Exception:
            unsatisfied = [f for f in requested
                           if f not in created_this_run]
        pid = post_identity_key(post_info)
        for fmt_key in requested:
            if fmt_key not in unsatisfied:
                clear_format_failure(checkpoint, pid, fmt_key)
        if unsatisfied:
            for fmt_key in unsatisfied:
                err_text, exc, status = format_errors.get(
                    fmt_key, (str(e), e, None))
                if status is None:
                    status = getattr(e, "status", None)
                record_format_failure(
                    checkpoint, pid, url, fmt_key, err_text,
                    status=status, exception=exc)
        else:
            _record_failure(checkpoint, url, str(e))
        return _outcomes_result(requested, created_this_run,
                                unsatisfied=unsatisfied,
                                pdf_dependency=pdf_dependency,
                                hard_failure=True,
                                refresh_status=refresh_status)

    finally:
        if page is not None:
            await page.close()
# -------------------- Failure recovery --------------------
class _NullProgressBar:
    """Minimal progress-bar stub for archive_post calls in recovery."""

    def set_description(self, *args, **kwargs):
        pass

    def update(self, *args, **kwargs):
        pass


async def _generate_pdf_from_html(page, html, out_path_tmp) -> bool:
    """Render stored post HTML to a tmp PDF without LJ navigation.

    The page is fed local content via set_content (never goto), the
    PDF is written to ``out_path_tmp`` and structurally checked.
    Caller validates again and os.replace()s into place.
    """
    await page.set_content(html)
    await page.pdf(path=str(out_path_tmp))
    return _pdf_file_present(Path(out_path_tmp))


def _canonical_md_ext(relative_path="", mime_type="") -> str:
    """Canonical MD image extension from a stored DB record.

    The stored relative_path suffix (content-sniffed at store
    time) wins; mime_type is the fallback. A URL suffix must
    never name MD bytes of a different actual format (H5/9.2).
    """
    ext = Path(str(relative_path or "")).suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        return ext
    guessed = mimetypes.guess_extension(str(mime_type or ""))
    if guessed and re.fullmatch(r"\.[a-z0-9]{1,5}", guessed):
        return ".jpg" if guessed == ".jpeg" else guessed
    return ""


def _derived_md_local_name(date_str, ordinal, source_url,
                           fallback_ext="") -> str:
    """MD image filename for one ordinal.

    ``fallback_ext`` is the canonical stored extension (see
    _canonical_md_ext) and WINS over the URL suffix when given:
    a .png URL serving JPEG bytes must materialize as .jpg.
    """
    ext = str(fallback_ext or "").lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        ext = Path(urlparse(source_url or "").path).suffix.lower()
    if not ext:
        ext = ".jpg"
    return f"{date_str}-{ordinal}{ext}"


def _consumers_list(row) -> list:
    raw = row.get("consumers") if isinstance(row, dict) else None
    if not raw:
        raw = "epub,md"
    return [c.strip() for c in str(raw).split(",") if c.strip()]


def _post_info_from_db_row(row) -> dict:
    date_full = str((row or {}).get("date") or "")
    return {
        "url": str((row or {}).get("url") or ""),
        "date": date_full[:10],
        "time": date_full[11:16] or "00:00",
        "title": str((row or {}).get("title") or ""),
    }


def _rewrite_md_image_link(md_path, base_name, source_url,
                           local_name) -> bool:
    """Point one .md image reference at its recovered local file."""
    try:
        text = Path(md_path).read_text(encoding="utf-8")
    except OSError:
        return False
    new_text = text.replace(
        source_url, f"./{base_name}/images/{local_name}")
    if new_text == text:
        return False
    _atomic_write_bytes(Path(md_path), new_text.encode("utf-8"))
    return True


def _regenerate_md_from_db(store, db_row, post_info, base_dir,
                           checkpoint, html_override=None) -> bool:
    """Rebuild a missing .md from stored DB HTML + stored media.

    No image is refetched: downloaded rows are resolved by their
    content-addressed sha name or by source_url, copied from the
    yearly media store, and linked as ./<base>/images/<local>.
    ``html_override`` (pending-revision recovery) supplies the
    source HTML instead of the main stored html.
    """
    paths = _post_paths(base_dir, post_info, checkpoint)
    full = store.get_post(db_row["id"])
    if full is None:
        return False
    soup = BeautifulSoup(
        html_override if html_override is not None
        else full.get("html") or "", "html.parser")
    images_dir = paths["md_post_dir"] / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    by_sha, by_url = {}, {}
    for row in full.get("images") or []:
        if row.get("relative_path"):
            by_sha[Path(row["relative_path"]).name] = row
        if row.get("source_url"):
            by_url[row["source_url"]] = row
    date_str = str(full.get("date") or "")[:10]
    for img in soup.find_all("img"):
        src = img.get("src") or ""
        row = by_sha.get(Path(src).name) \
            if src.startswith(("./images/", "images/")) \
            else by_url.get(src)
        if row is None or row.get("status") != "downloaded":
            continue
        rel = row.get("relative_path") or ""
        local_name = _derived_md_local_name(
            date_str, row["ordinal"], row.get("source_url") or "",
            _canonical_md_ext(rel, row.get("mime_type") or ""))
        media = store.media_dir / Path(rel).name
        try:
            if media.is_file():
                _atomic_write_bytes(images_dir / local_name,
                                    media.read_bytes())
        except OSError:
            continue
        img["src"] = f"./images/{local_name}"
    base_name = paths["filename_base"]
    md_text = markdownify(str(soup), heading_style="ATX")
    md_text = md_text.replace("./images/", f"./{base_name}/images/")
    paths["post_md_path"].parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(paths["post_md_path"], md_text.encode("utf-8"))
    return True


class _RecoveryBrowser:
    """Lazily launched browser for recovery (local PDF / archive_post).

    Image-only recoveries never launch a browser at all. Login is
    performed only before the first real LJ navigation.
    """

    def __init__(self, headless):
        self.headless = headless
        self._cm = None
        self.browser = None
        self.context = None
        self.logged_in = False

    async def _discard(self, context):
        """Drop a rejected context, browser and driver; never raise."""
        self.context = None
        self.logged_in = False
        browser, cm = self.browser, self._cm
        self.browser = None
        self._cm = None
        await _close_quietly(context)
        await _close_quietly(browser)
        if cm is not None:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass

    async def ensure_context(self):
        if self.context is None:
            self._cm = async_playwright()
            pw = await self._cm.__aenter__()
            self.browser = await pw.chromium.launch(
                headless=self.headless)
            context = await self.browser.new_context(
                viewport={'width': 1920, 'height': 1080},
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
                           ' AppleWebKit/537.36',
                service_workers="block",
            )
            try:
                installed = await install_chromium_egress_policy(context)
            except Exception as e:
                if logger is not None:
                    logger.error(
                        "Chromium egress policy installation raised: "
                        f"{e}")
                installed = False
            if not installed:
                await self._discard(context)
                raise RuntimeError(
                    "Chromium egress policy could not be installed; "
                    "refusing to use an unprotected browser context")
            self.context = context
        return self.context

    async def ensure_login(self, username, password):
        context = await self.ensure_context()
        if self.logged_in:
            return context
        page = await context.new_page()
        try:
            try:
                ok = await login(context, page, username, password)
            except LoginBlockedError as e:
                logger.error(f"Login blocked: {e}")
                ok = False
        finally:
            await page.close()
        if not ok:
            return None
        self.logged_in = True
        return context

    async def close_all(self):
        if self.browser is not None:
            await self.browser.close()
            self.browser = None
        if self._cm is not None:
            await self._cm.__aexit__(None, None, None)
            self._cm = None


def _format_eligible(kind, fmt_rec, retry_permanent) -> bool:
    if kind in ("permanent", "blocked"):
        return bool(retry_permanent)
    return failure_retry_due(fmt_rec)


async def _attempt_local_pdf(browser, base_dir, checkpoint, post_info,
                             full_row, fmt) -> bool:
    """Generate PDF (and PDF/A when fmt='pdfa') from stored DB HTML."""
    paths = _post_paths(base_dir, post_info, checkpoint)
    pdf_path = paths["post_pdf_path"]
    context = await browser.ensure_context()
    page = await context.new_page()
    try:
        fingerprint = (full_row or {}).get("fingerprint")
        identity = post_identity_key(post_info)
        if fmt == "pdfa" and _pdf_file_present(pdf_path):
            converted = await convert_pdf_to_pdfa_async(
                pdf_path, paths["pdfa_dir"])
            if converted is not None \
                    and _pdf_file_present(Path(converted)):
                record_artifact(
                    checkpoint, identity, "pdfa",
                    _sha256_file(converted), fingerprint,
                    _utc_now_iso(),
                    validation=await validate_pdfa_level_async(converted))
                return True
            return False

        async def _write_tmp(tmp):
            await _generate_pdf_from_html(
                page, (full_row or {}).get("html") or "", tmp)

        try:
            pdf_sha = await commit_artifact_async(
                pdf_path, _write_tmp, _pdf_bytes_present)
        except Exception as e:
            logger.error(f"Local PDF generation failed: {e}")
            return False
        record_artifact(checkpoint, identity, "pdf", pdf_sha,
                        fingerprint, _utc_now_iso())
        if fmt == "pdf":
            return True
        converted = await convert_pdf_to_pdfa_async(
            pdf_path, paths["pdfa_dir"])
        if converted is not None \
                and _pdf_file_present(Path(converted)):
            record_artifact(
                checkpoint, identity, "pdfa",
                _sha256_file(converted), fingerprint, _utc_now_iso(),
                validation=await validate_pdfa_level_async(converted))
            return True
        return False
    finally:
        await page.close()


async def _run_recovery(args, base_dir, checkpoint):
    """Archive-wide --retry-failed-only mode (no calendar, no range).

    Years come from existing epub/<year>/epub-data/index.sqlite3
    directories plus the months/failure ledgers (a year with no DB
    uses the reopen-source path only, with no EPUB rebuild).
    Work per year: checkpoint post_failures for that
    year's posts (PDF from stored HTML when available, other formats
    via one archive_post visit) and due post_images retries (local
    download only, never refetching successful media). Affected
    years get their EPUB book rebuilt. Returns the exit code.
    """
    retry_permanent = bool(getattr(args, "retry_permanent", False))
    strict = bool(getattr(args, "strict", False))
    read_only = bool(getattr(args, "read_only", False))

    def _save():
        if not read_only:
            save_checkpoint(base_dir, checkpoint)

    checkpoint["posts"] = known_posts_in_range(checkpoint, 0, 9999)
    # Checkpoint-side pending revisions (H4): handled locally after
    # the DB pendings below and never via an LJ visit, so their
    # identities are excluded from the reopen-source paths.
    _ck_pendings = checkpoint.get("pending_revisions") \
        if isinstance(checkpoint.get("pending_revisions"), dict) else {}
    ckpt_pending_ids = {str(k) for k, v in _ck_pendings.items()
                        if isinstance(v, dict) and v.get("fingerprint")}
    ledger_by_url, ledger_by_identity = {}, {}
    for post in checkpoint.get("posts") or []:
        ledger_by_url[normalize_url(str(post.get("url") or ""))] = post
        ledger_by_identity[post_identity_key(post)] = post

    years = []
    epub_root = base_dir / EPUB_YEAR_DIRNAME
    if epub_root.is_dir():
        for child in sorted(epub_root.iterdir()):
            if not child.is_dir():
                continue
            try:
                year_val = int(child.name)
            except ValueError:
                continue
            if epub_db_path(base_dir, year_val).exists():
                years.append(year_val)
    # Years with failures but no EPUB DB (e.g. PDF/MD-only archives)
    # must not be silently skipped: derive years from the months
    # ledger keys, the known-post dates, and the failure ledger.
    extra_years = set()
    months_map = checkpoint.get("months")
    if isinstance(months_map, dict):
        for month_key_str in months_map:
            try:
                extra_years.add(int(str(month_key_str)[:4]))
            except (TypeError, ValueError):
                continue
    for post in checkpoint.get("posts") or []:
        if not isinstance(post, dict):
            continue
        try:
            extra_years.add(int(str(post.get("date") or "")[:4]))
        except (TypeError, ValueError):
            continue
    for key, rec in (checkpoint.get("post_failures") or {}).items():
        if not isinstance(rec, dict):
            continue
        fpost = ledger_by_url.get(
            normalize_url(str(rec.get("url") or ""))) \
            or ledger_by_identity.get(str(key))
        if fpost is None:
            continue
        try:
            extra_years.add(int(str(fpost.get("date") or "")[:4]))
        except (TypeError, ValueError):
            continue
    years = sorted(set(years) | extra_years)

    pending_posts, still_failed_posts = set(), set()
    skipped_shared = 0
    still_detail = []
    epub_img_recovered = epub_img_still = 0
    md_img_recovered = md_img_still = 0
    pending_promoted = 0
    books_rebuilt = []
    eligible_still_failed = False
    book_failed = False
    year_failed = False
    stopped = False
    browser = _RecoveryBrowser(getattr(args, "headless", True))

    def _still(identity, detail):
        still_failed_posts.add(identity)
        still_detail.append(detail)

    def _claim_or_skip(identity):
        """'acquired' (claimed, or read-only where claims are never
        taken), 'busy' (peer owns it; caller counts skipped-shared)
        or 'error' (claim OSError; the row is counted still-failed
        here and must never be marked recovered)."""
        nonlocal eligible_still_failed, stopped
        if read_only:
            return "acquired"
        try:
            claim = acquire_post_claim(base_dir, identity)
        except OSError as e:
            logger.error(f"Cannot claim post for recovery: {e}")
            pending_posts.add(identity)
            _still(identity, f"{identity} claim failed: {e}")
            eligible_still_failed = True
            if strict:
                stopped = True
            return "error"
        if claim == "acquired":
            return "acquired"
        logger.info(
            f"Skipping post claimed by another process: {identity}")
        return "busy"

    def _release_claim(identity):
        if not read_only:
            release_post_claim(base_dir, identity)

    try:
        for year in years:
            if stopped:
                break
            if not epub_db_path(base_dir, year).exists():
                # No-DB year: no stored HTML/media to work from, so
                # format failures go through the reopen-source path
                # (one archive_post visit); no EPUB rebuild here.
                nodb_groups = {}
                nodb_failures = checkpoint.get("post_failures") or {}
                for fkey, frec in list(nodb_failures.items()):
                    if not isinstance(frec, dict):
                        continue
                    if str(fkey) in ckpt_pending_ids:
                        continue  # checkpoint pending: local phase below
                    furl = str(frec.get("url") or "")
                    fpost = ledger_by_url.get(normalize_url(furl)) \
                        or ledger_by_identity.get(str(fkey))
                    if fpost is None:
                        continue
                    if str(fpost.get("date") or "")[:4] != str(year):
                        continue
                    fgroup = nodb_groups.setdefault(str(fkey), {
                        "post_info": fpost, "items": []})
                    fmts = frec.get("formats")
                    if isinstance(fmts, dict):
                        fgroup["items"].extend(fmts.items())
                for identity, fgroup in nodb_groups.items():
                    if stopped:
                        break
                    fpost = fgroup["post_info"]
                    claim = _claim_or_skip(identity)
                    if claim == "busy":
                        skipped_shared += 1
                        continue
                    if claim == "error":
                        continue
                    pending_posts.add(identity)
                    furl = str(fpost.get("url") or "")
                    source_items, reported_items = [], []
                    for fmt_key, fmt_rec in fgroup["items"]:
                        if not isinstance(fmt_rec, dict):
                            continue
                        fkind = str(fmt_rec.get("kind") or "transient")
                        if _format_eligible(
                                fkind, fmt_rec, retry_permanent):
                            source_items.append((fmt_key, fkind))
                        else:
                            reported_items.append((fmt_key, fkind))
                    attempted = False
                    post_still_eligible = False
                    if source_items:
                        attempted = True
                        wanted = {f for f, _k in source_items}
                        context = await browser.ensure_login(
                            getattr(args, "username", ""),
                            getattr(args, "password", ""))
                        if context is None:
                            logger.error(
                                f"Recovery login failed for {furl}")
                            for fmt_key, fkind in source_items:
                                _still(identity, f"{furl} format="
                                       f"{fmt_key} kind={fkind}")
                                eligible_still_failed = True
                                post_still_eligible = True
                        else:
                            try:
                                await archive_post(
                                    context, dict(fpost), base_dir,
                                    checkpoint,
                                    pdf=bool(getattr(args, "pdf", False))
                                    or "pdf" in wanted,
                                    md=bool(getattr(args, "md", False))
                                    or "md" in wanted,
                                    epub=bool(getattr(args, "epub", False))
                                    or "epub" in wanted,
                                    warc=bool(getattr(args, "warc", False))
                                    or "warc" in wanted,
                                    pdfa=bool(getattr(args, "pdfa", False))
                                    or "pdfa" in wanted,
                                    read_only=False,
                                    pbar=_NullProgressBar())
                            except Exception as e:
                                logger.error(
                                    f"Recovery archive_post failed "
                                    f"for {furl}: {e}")
                            live = (checkpoint.get("post_failures")
                                    or {}).get(identity) or {}
                            live_fmts = live.get("formats") \
                                if isinstance(live, dict) else {}
                            for fmt_key, fkind0 in source_items:
                                if not isinstance(live_fmts, dict) \
                                        or fmt_key not in live_fmts:
                                    continue
                                now_kind = str(
                                    (live_fmts.get(fmt_key) or {})
                                    .get("kind") or fkind0)
                                _still(identity, f"{furl} format="
                                       f"{fmt_key} kind={now_kind}")
                                if now_kind in ("transient", "suspect") \
                                        or (now_kind in ("permanent",
                                                         "blocked")
                                            and retry_permanent):
                                    eligible_still_failed = True
                                    post_still_eligible = True
                    for fmt_key, fkind in reported_items:
                        _still(identity, f"{furl} format={fmt_key}"
                               f" kind={fkind}")
                    if attempted:
                        _save()
                    if strict and post_still_eligible:
                        stopped = True
                    _release_claim(identity)
                continue
            # H1/8.2#2: single open. Existence was checked above
            # (epub_db_path(...).exists() gate), so open once with
            # create=True. A corrupt/unreadable DB raises here
            # (sqlite3.DatabaseError on the schema script) and the
            # year reports failed exactly as the old probe path did:
            # create=False marked it missing, create=True raises —
            # both land in year_failed/eligible_still_failed below.
            # A zero-byte file was "missing" to the probe (no meta
            # table) but create=True would mint a fresh DB; keep it
            # failed to preserve that behavior exactly.
            if epub_db_path(base_dir, year).stat().st_size == 0:
                logger.error(
                    f"Recovery: year {year} has no readable database; "
                    "skipping year")
                year_failed = True
                eligible_still_failed = True
                if strict:
                    stopped = True
                continue
            try:
                store = YearEpubStore(base_dir, year, create=True)
            except Exception as e:
                logger.error(f"Recovery: year {year} DB unreadable: {e}")
                year_failed = True
                eligible_still_failed = True
                if strict:
                    stopped = True
                continue

            epub_affected = False
            db_posts = []
            try:
                db_posts = store.list_posts()
                db_by_url = {
                    normalize_url(str(p.get("url") or "")): p
                    for p in db_posts if p.get("url")}
                db_by_id = {p["id"]: p for p in db_posts}

                # ---- (a0) pending source revisions (G2) ----
                # Enumerated archive-wide from every yearly DB in
                # this loop (the selected year range is ignored, as
                # everywhere in recovery) and handled entirely from
                # the pending html: no LJ visit while it exists.
                # Enabled formats = this run's flags UNION the
                # post's recorded failures (mirrors the flag logic
                # below). Promotion happens only once every enabled
                # format is complete for the pending fingerprint.
                pending_handled = set()
                for prow in store.pending_revision_posts():
                    if stopped:
                        break
                    pend = store.get_pending_revision(prow["id"])
                    if pend is None:
                        continue
                    post_info = ledger_by_url.get(
                        normalize_url(str(prow.get("url") or ""))) \
                        or _post_info_from_db_row(prow)
                    identity = post_identity_key(post_info)
                    url = str(post_info.get("url")
                              or prow.get("url") or "")
                    failures_now = checkpoint.get("post_failures") or {}
                    fkey, frec = identity, None
                    if isinstance(failures_now.get(identity), dict):
                        frec = failures_now[identity]
                    else:
                        for _k, _r in failures_now.items():
                            if isinstance(_r, dict) and normalize_url(
                                    str(_r.get("url") or "")) \
                                    == normalize_url(url):
                                fkey, frec = str(_k), _r
                                break
                    pending_handled.add(identity)
                    pending_handled.add(fkey)
                    claim = _claim_or_skip(identity)
                    if claim == "busy":
                        skipped_shared += 1
                        continue
                    if claim == "error":
                        continue
                    pending_posts.add(identity)
                    failure_fmts = {}
                    if isinstance(frec, dict) and isinstance(
                            frec.get("formats"), dict):
                        failure_fmts = {
                            str(f): r for f, r in
                            frec["formats"].items() if isinstance(r, dict)}
                    enabled = _requested_formats(
                        bool(getattr(args, "pdf", False)),
                        bool(getattr(args, "md", False)),
                        bool(getattr(args, "epub", False)),
                        bool(getattr(args, "warc", False)),
                        bool(getattr(args, "pdfa", False)))
                    for _f in failure_fmts:
                        if _f in ("pdf", "pdfa", "md", "epub", "warc") \
                                and _f not in enabled:
                            enabled.append(_f)
                    pend_fp = pend["fingerprint"]
                    pend_html = pend["html"] or ""

                    def _pend_manifest():
                        arts = checkpoint.get("artifacts")
                        if not isinstance(arts, dict):
                            return None
                        man = arts.get(fkey) or arts.get(identity)
                        return man if isinstance(man, dict) else None

                    def _pend_assess():
                        return assess_post_outputs(
                            base_dir, post_info, checkpoint,
                            pdf=True, md=True, epub=False, warc=True,
                            pdfa=True, manifest=_pend_manifest(),
                            pending_fingerprint=pend_fp)

                    def _pend_eligible(fmt_key):
                        rec = failure_fmts.get(fmt_key)
                        if rec is None:
                            return True
                        return _format_eligible(
                            str(rec.get("kind") or "transient"), rec,
                            retry_permanent)

                    attempted = False
                    post_still_eligible = False
                    pdf_ready = bool(_pend_assess().get("pdf"))
                    if not pdf_ready and (
                            "pdf" in enabled or "pdfa" in enabled) \
                            and _pend_eligible("pdf"):
                        attempted = True
                        pdf_ready = await _attempt_local_pdf(
                            browser, base_dir, checkpoint, post_info,
                            {"html": pend_html, "fingerprint": pend_fp},
                            "pdf")
                        if pdf_ready:
                            add_unique(checkpoint, "pdf_done", url)
                            clear_format_failure(
                                checkpoint, fkey, "pdf")
                    if "pdfa" in enabled \
                            and not _pend_assess().get("pdfa") \
                            and _pend_eligible("pdfa") and pdf_ready:
                        attempted = True
                        ok = await _attempt_local_pdf(
                            browser, base_dir, checkpoint, post_info,
                            {"html": pend_html, "fingerprint": pend_fp},
                            "pdfa")
                        if ok:
                            add_unique(checkpoint, "pdfa_done", url)
                            clear_format_failure(
                                checkpoint, fkey, "pdfa")
                    if "md" in enabled and not _pend_assess().get("md") \
                            and _pend_eligible("md"):
                        attempted = True
                        if _regenerate_md_from_db(
                                store, prow, post_info, base_dir,
                                checkpoint, html_override=pend_html):
                            _md_path = _post_paths(
                                base_dir, post_info,
                                checkpoint)["post_md_path"]
                            record_artifact(
                                checkpoint, identity, "md",
                                _sha256_file(_md_path), pend_fp,
                                _utc_now_iso())
                            add_unique(checkpoint, "md_done", url)
                            clear_format_failure(checkpoint, fkey, "md")
                    if "warc" in enabled \
                            and not _pend_assess().get("warc") \
                            and _pend_eligible("warc"):
                        attempted = True
                        try:
                            _warc_path = _post_paths(
                                base_dir, post_info,
                                checkpoint)["warc_path"]
                            _warc_sha = commit_artifact(
                                _warc_path,
                                lambda tmp: write_warc(
                                    Path(tmp), url, pend_html,
                                    _utc_now_iso()),
                                _warc_file_present)
                            record_artifact(
                                checkpoint, identity, "warc",
                                _warc_sha, pend_fp, _utc_now_iso())
                            add_unique(checkpoint, "warc_done", url)
                            clear_format_failure(
                                checkpoint, fkey, "warc")
                        except Exception as e:
                            logger.error(
                                f"Pending WARC generation failed "
                                f"for {url}: {e}")
                    final_assess = _pend_assess()
                    check_fmts = [f for f in enabled if f != "epub"]
                    complete = all(
                        final_assess.get(f) for f in check_fmts)
                    if complete:
                        promoted = store.promote_pending_revision(
                            prow["id"], checked_at=_utc_now_iso())
                        if promoted:
                            if "epub" in enabled:
                                epub_affected = True
                            for _f in list(failure_fmts):
                                clear_format_failure(
                                    checkpoint, fkey, _f)
                                clear_format_failure(
                                    checkpoint, identity, _f)
                            pending_promoted += 1
                        else:
                            complete = False
                    if not complete:
                        for fmt_key in check_fmts:
                            if final_assess.get(fmt_key):
                                continue
                            _kind = str((failure_fmts.get(fmt_key)
                                         or {}).get("kind")
                                        or "transient")
                            _still(identity, f"{url} format={fmt_key}"
                                   f" kind={_kind}")
                            if _pend_eligible(fmt_key):
                                eligible_still_failed = True
                                post_still_eligible = True
                        if "epub" in enabled and "epub" in failure_fmts:
                            _kind = str((failure_fmts.get("epub") or {})
                                        .get("kind") or "transient")
                            _still(identity, f"{url} format=epub"
                                   f" kind={_kind}")
                            if _pend_eligible("epub"):
                                eligible_still_failed = True
                                post_still_eligible = True
                    if attempted:
                        _save()
                    if strict and post_still_eligible:
                        stopped = True
                    _release_claim(identity)

                # ---- (a) checkpoint format failures for this year ----
                groups = {}
                failures = checkpoint.get("post_failures") or {}
                for key, rec in list(failures.items()):
                    if not isinstance(rec, dict):
                        continue
                    if str(key) in ckpt_pending_ids:
                        continue  # checkpoint pending: local phase below
                    furl = str(rec.get("url") or "")
                    db_row = db_by_url.get(normalize_url(furl)) \
                        or db_by_id.get(str(key))
                    post_info = ledger_by_url.get(normalize_url(furl)) \
                        or ledger_by_identity.get(str(key))
                    if db_row is None and post_info is None:
                        continue
                    if db_row is None and str(
                            post_info.get("date") or "")[:4] != str(year):
                        continue
                    if post_info is None:
                        post_info = _post_info_from_db_row(db_row)
                    group = groups.setdefault(str(key), {
                        "post_info": post_info, "db_row": db_row,
                        "items": []})
                    fmts = rec.get("formats")
                    if isinstance(fmts, dict):
                        group["items"].extend(fmts.items())

                for identity, group in groups.items():
                    if stopped:
                        break
                    if identity in pending_handled:
                        # Handled locally from the pending html above;
                        # never visit LJ for a pending post.
                        continue
                    post_info = group["post_info"]
                    db_row = group["db_row"]
                    full_row = store.get_post(db_row["id"]) \
                        if db_row else None
                    source_status = (full_row or {}).get("source_status")
                    fmts = [(str(f), r) for f, r in group["items"]
                            if isinstance(r, dict)]
                    if source_status == "unavailable" \
                            and not retry_permanent:
                        complete = assess_post_outputs(
                            base_dir, post_info, checkpoint,
                            pdf=True, md=True, epub=True, warc=True,
                            pdfa=True,
                            manifest=(checkpoint.get("artifacts") or {})
                            .get(identity)
                            if isinstance(
                                checkpoint.get("artifacts"), dict)
                            else None)
                        if complete and all(complete.values()):
                            for fmt_key, _rec in fmts:
                                clear_format_failure(
                                    checkpoint, identity, fmt_key)
                            _save()
                            continue
                    claim = _claim_or_skip(identity)
                    if claim == "busy":
                        skipped_shared += 1
                        continue
                    if claim == "error":
                        continue
                    pending_posts.add(identity)
                    url = str(post_info.get("url") or "")
                    local_items, source_items, reported = [], [], []
                    for fmt_key, fmt_rec in fmts:
                        kind = str(fmt_rec.get("kind") or "transient")
                        eligible = _format_eligible(
                            kind, fmt_rec, retry_permanent)
                        kind_eff = kind
                        # H3: a gone source only blocks actions that
                        # require reopening the post page. Local
                        # PDF/PDF-A generation from stored DB html
                        # needs no visit and proceeds regardless.
                        is_local_pdf = fmt_key in ("pdf", "pdfa") \
                            and full_row and (full_row.get("html") or "")
                        if source_status == "unavailable" \
                                and not retry_permanent \
                                and not is_local_pdf:
                            eligible = False
                            kind_eff = "permanent"
                        if not eligible:
                            reported.append((fmt_key, kind_eff))
                        elif is_local_pdf:
                            local_items.append((fmt_key, kind))
                        else:
                            source_items.append((fmt_key, kind))

                    attempted = False
                    post_still_eligible = False
                    for fmt_key, kind in local_items:
                        attempted = True
                        ok = await _attempt_local_pdf(
                            browser, base_dir, checkpoint, post_info,
                            full_row, fmt_key)
                        if ok:
                            clear_format_failure(
                                checkpoint, identity, fmt_key)
                            add_unique(
                                checkpoint,
                                "pdf_done" if fmt_key == "pdf"
                                else "pdfa_done", url)
                        else:
                            record_format_failure(
                                checkpoint, identity, url, fmt_key,
                                "local PDF generation failed", kind=kind)
                            _still(identity,
                                   f"{url} format={fmt_key} kind={kind}")
                            eligible_still_failed = True
                            post_still_eligible = True
                    if source_items:
                        attempted = True
                        wanted = {f for f, _k in source_items}
                        context = await browser.ensure_login(
                            args.username, args.password)
                        if context is None:
                            logger.error(
                                f"Recovery login failed for {url}")
                            for fmt_key, kind in source_items:
                                _still(identity, f"{url} format={fmt_key}"
                                       f" kind={kind}")
                                eligible_still_failed = True
                                post_still_eligible = True
                        else:
                            try:
                                result = await archive_post(
                                    context, dict(post_info), base_dir,
                                    checkpoint,
                                    pdf=bool(getattr(args, "pdf", False))
                                    or "pdf" in wanted,
                                    md=bool(getattr(args, "md", False))
                                    or "md" in wanted,
                                    epub=bool(getattr(args, "epub", False))
                                    or "epub" in wanted,
                                    warc=bool(getattr(args, "warc", False))
                                    or "warc" in wanted,
                                    pdfa=bool(getattr(args, "pdfa", False))
                                    or "pdfa" in wanted,
                                    read_only=False,
                                    pbar=_NullProgressBar())
                            except Exception as e:
                                logger.error(
                                    f"Recovery archive_post failed "
                                    f"for {url}: {e}")
                                result = {}
                            if isinstance(result, dict) \
                                    and result.get("epub") == "created":
                                epub_affected = True
                            # H1/8.2#1: archive_post marks source
                            # changes in checkpoint even when its
                            # epub outcome is "reused"; union those
                            # years so the book is never stale.
                            # Conservative: marking affected is safe,
                            # missing a rebuild is the bug.
                            if year in (checkpoint.get(
                                    "_epub_changed_years") or set()):
                                epub_affected = True
                            live = (checkpoint.get("post_failures") or {}
                                    ).get(identity) or {}
                            live_fmts = live.get("formats") \
                                if isinstance(live, dict) else {}
                            for fmt_key, kind in source_items:
                                if not isinstance(live_fmts, dict) \
                                        or fmt_key not in live_fmts:
                                    continue
                                now_kind = str(
                                    (live_fmts.get(fmt_key) or {})
                                    .get("kind") or kind)
                                _still(identity, f"{url} format={fmt_key}"
                                       f" kind={now_kind}")
                                if now_kind in ("transient", "suspect") \
                                        or (now_kind in ("permanent",
                                                         "blocked")
                                            and retry_permanent):
                                    eligible_still_failed = True
                                    post_still_eligible = True
                    for fmt_key, kind_eff in reported:
                        _still(identity, f"{url} format={fmt_key}"
                               f" kind={kind_eff}")
                    if attempted:
                        _save()
                    if strict and post_still_eligible:
                        stopped = True
                    _release_claim(identity)

                # ---- (b) pending image retries for this year ----
                rows = store.pending_image_retries(
                    include_permanent=True)
                last_img_post = None
                for row in rows:
                    if stopped:
                        break
                    if last_img_post is not None \
                            and row["post_id"] != last_img_post:
                        _save()
                    last_img_post = row["post_id"]
                    db_row = db_by_id.get(row["post_id"])
                    if db_row is None:
                        continue
                    full_row = store.get_post(row["post_id"])
                    post_info = ledger_by_url.get(normalize_url(
                        str(db_row.get("url") or ""))) \
                        or _post_info_from_db_row(db_row)
                    identity = post_identity_key(post_info)
                    url = str(db_row.get("url") or "")
                    consumers = _consumers_list(row)
                    pending_posts.add(identity)
                    kind = row.get("kind")
                    is_permanent = kind == "permanent" or (
                        kind is None and row.get("status") == "unavailable")
                    # H3: image URLs are stored in the ledger, so
                    # retries need no post visit and proceed even
                    # when the source is gone; only the row's own
                    # permanent/blocked kind gates them.
                    src = row.get("source_url") or ""
                    if is_permanent and not retry_permanent \
                            or kind == "blocked" \
                            and not retry_permanent:
                        eff_kind = "permanent" if is_permanent \
                            else str(kind)
                        if "epub" in consumers:
                            epub_img_still += 1
                        if "md" in consumers:
                            md_img_still += 1
                        _still(identity, f"{url} image"
                               f" ordinal={row['ordinal']}"
                               f" kind={eff_kind}")
                        continue
                    if not src.startswith("http"):
                        if "epub" in consumers:
                            epub_img_still += 1
                        if "md" in consumers:
                            md_img_still += 1
                        _still(identity, f"{url} image"
                               f" ordinal={row['ordinal']}"
                               " kind=permanent")
                        continue
                    claim = _claim_or_skip(identity)
                    if claim == "busy":
                        skipped_shared += 1
                        continue
                    if claim == "error":
                        continue
                    outcome = await _fetch_image(src)
                    total = int(row.get("attempt_count") or 0) \
                        + int(outcome.get("attempts") or 0)
                    if outcome.get("status") == "downloaded":
                        ok, _mime, verdict = _validate_image_content(
                            outcome.get("data"),
                            outcome.get("declared_mime"))
                        if not ok:
                            logger.warning(
                                f"Invalid image content from {src}: "
                                f"{verdict}")
                            outcome = {
                                **outcome, "status": "retryable_failed",
                                "data": None,
                                "error": f"invalid image content: "
                                         f"{verdict}"}
                    if outcome.get("status") == "downloaded":
                        info = store.store_image_bytes(
                            outcome["data"], "", src)
                        store.record_image_result(
                            row["post_id"], row["ordinal"],
                            info["sha256"], "downloaded", "", total,
                            info["mime_type"], info["size_bytes"],
                            info["relative_path"],
                            kind=None, next_retry_at=None)
                        if "epub" in consumers:
                            epub_img_recovered += 1
                            epub_affected = True
                        if "md" in consumers:
                            md_img_recovered += 1
                            _materialize_recovered_md_image(
                                store, db_row, post_info, base_dir,
                                checkpoint, row, outcome["data"], info)
                        store.rewrite_post_image_src(
                            row["post_id"], src, info["relative_path"])
                    else:
                        kind2, nxt = _image_kind_and_retry(
                            outcome.get("status"), outcome.get("error"),
                            total)
                        store.record_image_result(
                            row["post_id"], row["ordinal"], None,
                            outcome.get("status"), outcome.get("error"),
                            total, kind=kind2, next_retry_at=nxt)
                        if "epub" in consumers:
                            epub_img_still += 1
                        if "md" in consumers:
                            md_img_still += 1
                        _still(identity, f"{url} image"
                               f" ordinal={row['ordinal']} kind={kind2}")
                        if kind2 in ("transient", "suspect") or (
                                kind2 in ("permanent", "blocked")
                                and retry_permanent):
                            eligible_still_failed = True
                            if strict:
                                stopped = True
                    _release_claim(identity)
                # ---- (b2) MD copies for downloaded rows (H5) ----
                # Canonical bytes exist; only the MD-dir copy
                # failed at capture ("md write failed:" marker).
                # Recreate it from the store with NO fetch; clear
                # the marker only after the copy lands.
                md_rows = [] if stopped else \
                    store.downloaded_md_failed_rows()
                for row in md_rows:
                    if stopped:
                        break
                    db_row = db_by_id.get(row["post_id"])
                    if db_row is None:
                        continue
                    post_info = ledger_by_url.get(normalize_url(
                        str(db_row.get("url") or ""))) \
                        or _post_info_from_db_row(db_row)
                    identity = post_identity_key(post_info)
                    url = str(db_row.get("url") or "")
                    claim = _claim_or_skip(identity)
                    if claim == "busy":
                        skipped_shared += 1
                        continue
                    if claim == "error":
                        continue
                    pending_posts.add(identity)
                    try:
                        rel = row.get("relative_path") or ""
                        media = store.media_dir / Path(rel).name \
                            if rel else None
                        if media is None or not media.is_file():
                            raise OSError(
                                f"canonical media missing: {rel}")
                        data = media.read_bytes()
                        _materialize_recovered_md_image(
                            store, db_row, post_info, base_dir,
                            checkpoint, row, data,
                            {"relative_path": rel,
                             "mime_type": row.get("mime_type") or "",
                             "sha256": row.get("image_sha256")})
                    except Exception as e:
                        md_img_still += 1
                        eligible_still_failed = True
                        logger.error(
                            f"MD copy recreation failed for {url}"
                            f" ordinal={row['ordinal']}: {e}")
                        _still(identity, f"{url} image"
                               f" ordinal={row['ordinal']}"
                               " kind=transient")
                        _release_claim(identity)
                        continue
                    store.record_image_result(
                        row["post_id"], row["ordinal"],
                        row.get("image_sha256"), "downloaded", "",
                        int(row.get("attempt_count") or 0),
                        row.get("mime_type") or "", len(data), rel,
                        kind=None, next_retry_at=None,
                        consumers=row.get("consumers"))
                    md_img_recovered += 1
                    _release_claim(identity)
                if rows or md_rows:
                    _save()
            finally:
                store.close()

            # Rebuild this year even when --strict stopped processing
            # here; subsequent years are skipped by the loop guard.
            if epub_affected:
                expected_ids = [p["id"] for p in db_posts]
                report = build_year_epub(
                    base_dir, args.username, year, expected_ids)
                if report.get("status") == "SUCCESS":
                    books_rebuilt.append(year)
                else:
                    book_failed = True
                    logger.error(
                        f"Recovery: EPUB rebuild for {year} failed: "
                        f"{report.get('error')}")
        # ---- (a1) checkpoint pending revisions (H4) ----
        # After the DB pendings above: generate the missing enabled
        # PDF/PDF-A/WARC formats LOCALLY from the pending html (no LJ
        # visits), stamp the manifest with the pending fingerprint,
        # and clear the pending once every enabled format is
        # complete for it (promotion).
        for _ck_id in sorted(ckpt_pending_ids):
            if stopped:
                break
            pend = _ck_pendings.get(_ck_id)
            if not isinstance(pend, dict) or not pend.get("fingerprint"):
                continue
            pend_fp = pend["fingerprint"]
            pend_html = pend.get("html") or ""
            failures_now = checkpoint.get("post_failures") or {}
            frec = failures_now.get(_ck_id) \
                if isinstance(failures_now, dict) else None
            post_info = ledger_by_identity.get(_ck_id) \
                or ledger_by_url.get(normalize_url(
                    str(pend.get("url") or "")))
            if post_info is None:
                continue
            identity = _ck_id
            url = str(post_info.get("url") or pend.get("url") or "")
            claim = _claim_or_skip(identity)
            if claim == "busy":
                skipped_shared += 1
                continue
            if claim == "error":
                continue
            pending_posts.add(identity)
            failure_fmts = {}
            if isinstance(frec, dict) and isinstance(
                    frec.get("formats"), dict):
                failure_fmts = {
                    str(f): r for f, r in frec["formats"].items()
                    if isinstance(r, dict)}
            enabled = _requested_formats(
                bool(getattr(args, "pdf", False)),
                bool(getattr(args, "md", False)),
                bool(getattr(args, "epub", False)),
                bool(getattr(args, "warc", False)),
                bool(getattr(args, "pdfa", False)))
            for _f in failure_fmts:
                if _f in ("pdf", "pdfa", "md", "epub", "warc") \
                        and _f not in enabled:
                    enabled.append(_f)
            # Only PDF/PDF-A/WARC can be regenerated locally here.
            check_fmts = [f for f in enabled
                          if f in ("pdf", "pdfa", "warc")]

            def _ck_manifest():
                arts = checkpoint.get("artifacts")
                man = arts.get(identity) \
                    if isinstance(arts, dict) else None
                return man if isinstance(man, dict) else None

            def _ck_assess():
                return assess_post_outputs(
                    base_dir, post_info, checkpoint,
                    pdf=True, md=True, epub=False, warc=True,
                    pdfa=True, manifest=_ck_manifest(),
                    pending_fingerprint=pend_fp)

            def _ck_eligible(fmt_key):
                rec = failure_fmts.get(fmt_key)
                if rec is None:
                    return True
                return _format_eligible(
                    str(rec.get("kind") or "transient"), rec,
                    retry_permanent)

            attempted = False
            post_still_eligible = False
            pdf_ready = bool(_ck_assess().get("pdf"))
            if not pdf_ready and (
                    "pdf" in check_fmts or "pdfa" in check_fmts) \
                    and _ck_eligible("pdf"):
                attempted = True
                pdf_ready = await _attempt_local_pdf(
                    browser, base_dir, checkpoint, post_info,
                    {"html": pend_html, "fingerprint": pend_fp}, "pdf")
                if pdf_ready:
                    add_unique(checkpoint, "pdf_done", url)
                    clear_format_failure(checkpoint, identity, "pdf")
            if "pdfa" in check_fmts and not _ck_assess().get("pdfa") \
                    and _ck_eligible("pdfa") and pdf_ready:
                attempted = True
                ok = await _attempt_local_pdf(
                    browser, base_dir, checkpoint, post_info,
                    {"html": pend_html, "fingerprint": pend_fp}, "pdfa")
                if ok:
                    add_unique(checkpoint, "pdfa_done", url)
                    clear_format_failure(checkpoint, identity, "pdfa")
            if "warc" in check_fmts and not _ck_assess().get("warc") \
                    and _ck_eligible("warc"):
                attempted = True
                try:
                    _warc_path = _post_paths(
                        base_dir, post_info, checkpoint)["warc_path"]
                    _warc_sha = commit_artifact(
                        _warc_path,
                        lambda tmp: write_warc(
                            Path(tmp), url, pend_html, _utc_now_iso()),
                        _warc_file_present)
                    record_artifact(checkpoint, identity, "warc",
                                    _warc_sha, pend_fp, _utc_now_iso())
                    add_unique(checkpoint, "warc_done", url)
                    clear_format_failure(checkpoint, identity, "warc")
                except Exception as e:
                    logger.error(
                        f"Checkpoint-pending WARC generation failed "
                        f"for {url}: {e}")
            final_assess = _ck_assess()
            complete = bool(check_fmts) and all(
                final_assess.get(f) for f in check_fmts)
            if complete:
                pendings_now = checkpoint.get("pending_revisions")
                _record_tombstone(checkpoint, "pending", identity)
                if isinstance(pendings_now, dict):
                    pendings_now.pop(identity, None)
                for _f in list(failure_fmts):
                    clear_format_failure(checkpoint, identity, _f)
                pending_promoted += 1
            else:
                for fmt_key in check_fmts:
                    if final_assess.get(fmt_key):
                        continue
                    _kind = str((failure_fmts.get(fmt_key) or {})
                                .get("kind") or "transient")
                    _still(identity, f"{url} format={fmt_key}"
                           f" kind={_kind}")
                    if _ck_eligible(fmt_key):
                        eligible_still_failed = True
                        post_still_eligible = True
            if attempted or complete:
                _save()
            if strict and post_still_eligible:
                stopped = True
            _release_claim(identity)
    finally:
        _release_all_own_claims()
        await browser.close_all()

    _save()
    recovered_posts = len(pending_posts - still_failed_posts)
    logger.info("Recovery summary:")
    logger.info(f"  Posts pending: {len(pending_posts)}")
    logger.info(f"  Posts recovered: {recovered_posts}")
    logger.info(f"  Posts still failed: {len(still_failed_posts)}")
    logger.info(f"  Pending revisions promoted: {pending_promoted}")
    logger.info(f"  EPUB images recovered: {epub_img_recovered}")
    logger.info(f"  EPUB images still failed: {epub_img_still}")
    logger.info(f"  MD images recovered: {md_img_recovered}")
    logger.info(f"  MD images still failed: {md_img_still}")
    if skipped_shared:
        logger.info(
            f"  Skipped (claimed by another process): {skipped_shared}")
    rebuilt_text = ", ".join(str(y) for y in books_rebuilt) or "none"
    logger.info(f"  Books rebuilt: {rebuilt_text}")
    logger.info("  Calendar pages fetched: 0")
    logger.info("  Successful outputs untouched: yes")
    for detail in still_detail:
        logger.info(f"  Still failed: {detail}")
    if stopped:
        logger.info("  Stopped early (--strict)")
    if year_failed:
        logger.info("  Some years could not be read (see errors above)")
    return 1 if (eligible_still_failed or book_failed or year_failed) else 0


def _materialize_recovered_md_image(store, db_row, post_info, base_dir,
                                     checkpoint, row, data, info):
    """Copy a recovered image into the MD tree + fix the .md link."""
    paths = _post_paths(base_dir, post_info, checkpoint)
    md_path = paths["post_md_path"]
    post_dir = paths["md_post_dir"]
    base_name = paths["filename_base"]
    if not md_path.exists() and paths["legacy_md_path"].exists():
        md_path = paths["legacy_md_path"]
        post_dir = paths["legacy_md_dir"]
        base_name = paths["legacy_base"]
    date_str = str(post_info.get("date") or "")[:10] \
        or str(db_row.get("date") or "")[:10]
    rel = info.get("relative_path") or row.get("relative_path") or ""
    local_name = _derived_md_local_name(
        date_str, row["ordinal"], row.get("source_url") or "",
        _canonical_md_ext(
            rel, info.get("mime_type") or row.get("mime_type") or ""))
    if "md" not in _consumers_list(row):
        return
    images_dir = post_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(images_dir / local_name, data)
    if md_path.exists():
        _rewrite_md_image_link(
            md_path, base_name, row.get("source_url") or "", local_name)
    else:
        _regenerate_md_from_db(
            store, db_row, post_info, base_dir, checkpoint)


# -------------------- Main --------------------
async def run(args):
    """Main execution function."""
    global logger

    if getattr(args, "retry_failed_only", False) \
            and getattr(args, "read_only", False):
        _log = logger or logging.getLogger("lj_archiver")
        _log.error(
            "--retry-failed-only and --read-only are mutually "
            "exclusive: recovery rewrites artifacts and the "
            "checkpoint. Re-run with only one of the two flags.")
        return 1

    base_dir = Path(args.output).resolve()
    # Read-only runs create nothing: an unsuitable archive (no
    # checkpoint posts in range) must leave a nonexistent base_dir
    # nonexistent (and setup_logging adds no file handlers there).
    # A suitable read-only archive exists by definition, so the
    # guarded mkdir below after the suitability check is a no-op.
    if not getattr(args, "read_only", False):
        base_dir.mkdir(parents=True, exist_ok=True)

    logger = setup_logging(
        base_dir, args.verbose, read_only=args.read_only)
    logger.info("=" * 60)
    logger.info("LiveJournal Archiver started")
    logger.info(f"Archive directory: {base_dir}")
    logger.info(f"Date range: {args.start_year} - {args.end_year}")
    logger.info(f"Formats: PDF={args.pdf}, MD={args.md}, EPUB={args.epub}, WARC={args.warc}, PDF/A={args.pdfa}")
    logger.info(f"Read-only mode: {args.read_only}")
    logger.info(f"Headless mode: {getattr(args, 'headless', True)}")
    logger.info("=" * 60)

    if (getattr(args, "pdf", False) or getattr(args, "pdfa", False)) \
            and not getattr(args, "headless", True):
        logger.error(
            "--no-headless cannot be used with PDF/PDF-A (Playwright "
            "page.pdf requires headless); aborting before browser "
            "launch. Re-run with --headless (the default).")
        return 1

    if args.epub and not EPUB_AVAILABLE:
        logger.warning("EPUB requested but EbookLib not installed. Install: pip install ebooklib")
    
    # Ruling 8: a checkpoint written by a newer version must never
    # be loaded as empty and later overwritten by save_checkpoint.
    # Refuse before loading or launching anything (read-only too).
    too_new = _checkpoint_schema_too_new(
        base_dir / CHECKPOINT_FILE)
    if too_new is not None:
        logger.error(
            f"Checkpoint file {base_dir / CHECKPOINT_FILE} was "
            f"written by a newer version of lj-archiver (schema "
            f"{too_new} > 2); this version supports up to schema 2. "
            "Refusing to run so the newer checkpoint is not "
            "overwritten. Back it up, upgrade lj-archiver, or "
            "remove the file manually to start over.")
        return 1

    checkpoint = load_checkpoint(base_dir)

    # One output directory belongs to one journal: if the checkpoint
    # was made for a different username, refuse before launching the
    # browser or touching any files. Mixing two journals in one
    # directory would let per-post files/help data collide.
    foreign_owner = foreign_checkpoint_owner(checkpoint, args.username)
    if foreign_owner is not None:
        logger.error(
            f"Archive directory {base_dir} already belongs to user "
            f"'{foreign_owner}' (stored in checkpoint.json), but "
            f"--username '{args.username}' was given. Refusing to "
            "mix two journals in one archive directory. Use a "
            "separate --output directory per journal, or run with "
            f"--username {foreign_owner} for this directory. To "
            "start over, use an empty directory — deleting only "
            "checkpoint.json may leave files that collide or look "
            "current."
        )
        return 1

    # Empty format selection must not vacuously succeed: with
    # every format disabled, all() over zero formats is True, so
    # posts would count fully archived and exit 0 having done
    # nothing. Applies to normal and read-only modes. Recovery
    # (--retry-failed-only) is excluded: it derives its formats
    # from the recorded failures/pending work and must work even
    # when every CLI format flag is off.
    if not getattr(args, "retry_failed_only", False) \
            and not _requested_formats(
                getattr(args, "pdf", False),
                getattr(args, "md", False),
                getattr(args, "epub", False),
                getattr(args, "warc", False),
                getattr(args, "pdfa", False)):
        logger.error(
            "No output formats requested: PDF, MD, EPUB, WARC and "
            "PDF/A are all disabled, so there is nothing to "
            "archive. Re-run with at least one format enabled "
            "(e.g. --pdf, --md, --epub, --warc or --pdfa).")
        return 1

    # Read-only is truly local (P2-6): after the checkpoint load and
    # owner/schema/format guards above, it is suitable iff the
    # checkpoint knows posts in range. Suitable runs verify those
    # posts locally with no browser. Unsuitable runs have nothing
    # to verify: fail here, before any browser launch and before
    # base_dir is created (the mkdir above is skipped read-only).
    local_only = False
    if getattr(args, "read_only", False):
        known = known_posts_in_range(
            checkpoint, args.start_year, args.end_year)
        if not known:
            logger.error(
                f"Read-only check: checkpoint in {base_dir} has no "
                f"posts in range ({args.start_year}-{args.end_year}) "
                "to verify — nothing to verify. Run a normal "
                "archival run first to populate the archive, then "
                "re-run with --read-only.")
            return 1
        local_only = True
        checkpoint["posts"] = known
        # Harmless no-op (a suitable base_dir exists by definition);
        # kept so the invariant below does not depend on that proof.
        base_dir.mkdir(parents=True, exist_ok=True)

    # Atomic owner init (writable modes only): claim a fresh
    # archive on disk NOW under the checkpoint lock, so a second
    # process started with a different --username (whose in-memory
    # load raced the first writer) is refused here — before the
    # browser and before recovery — instead of silently converging
    # via the disk-username-wins merge rule at first save.
    if not getattr(args, "read_only", False):
        if not _ensure_checkpoint_owner(
                base_dir, checkpoint, args.username,
                args.start_year, args.end_year):
            disk_owner = foreign_checkpoint_owner(
                _read_raw_checkpoint(base_dir / CHECKPOINT_FILE),
                args.username)
            logger.error(
                f"Archive directory {base_dir} already belongs to "
                f"user '{disk_owner}' (stored in checkpoint.json), "
                f"but --username '{args.username}' was given. "
                "Refusing to mix two journals in one archive "
                "directory. Use a separate --output directory per "
                f"journal, or run with --username {disk_owner} "
                "for this directory.")
            return 1

    # Remove pre-flock lease litter (*.claim) from older versions.
    # Flock .lock files are stable and never deleted. Writable
    # modes only — read-only runs must modify nothing.
    if not getattr(args, "read_only", False):
        _cleanup_legacy_claim_files(base_dir)

    # Archive-wide failure recovery: no month collection, selected
    # year range ignored, fully-archived posts never opened.
    if getattr(args, "retry_failed_only", False):
        return await _run_recovery(args, base_dir, checkpoint)

    # Content refresh (F4): opt-in only, and ignored in read-only
    # and --retry-failed-only modes (the latter returned above).
    # Default (0 / False) leaves normal preflight behavior unchanged:
    # complete posts are never reopened.
    try:
        refresh_posts_days = int(
            getattr(args, "refresh_posts_days", 0) or 0)
    except (TypeError, ValueError):
        refresh_posts_days = 0
    refresh_posts_days = max(0, refresh_posts_days)
    refresh_posts_all = bool(getattr(args, "refresh_posts_all", False))
    refresh_enabled = bool(
        not args.read_only
        and (refresh_posts_all or refresh_posts_days > 0))
    strict = bool(getattr(args, "strict", False))
    # Opt-in (--strict-comments): partial comments alone fail the
    # exit code; formats/preflight are unaffected.
    strict_comments = bool(getattr(args, "strict_comments", False))
    refresh_today = datetime.date.today()
    refresh_checked = refresh_unchanged = refresh_changed = 0
    refresh_failed = refresh_unavailable = 0
    strict_abort = False
    failed_months = []
    stale_not_requested_posts = set()

    # Legacy EPUB migration (normal mode only): move checkpoint
    # refs/inline entries into the yearly SQLite stores before the
    # browser opens. Legacy files are never deleted.
    if args.epub and not args.read_only:
        mig = migrate_legacy_epub(base_dir, checkpoint)
        if mig["migrated"] or mig["already"]:
            logger.info(
                f"Legacy EPUB migration: {mig['migrated']} migrated, "
                f"{mig['already']} already present, "
                f"{len(mig['failed'])} failed"
            )
            save_checkpoint(base_dir, checkpoint)
        for failure in mig["failed"]:
            logger.error(
                f"Legacy EPUB migration failed for {failure['url']}: "
                f"{failure['error']}"
            )

    # Read-only local_only was decided (and unsuitable archives
    # rejected) right after the checkpoint guards above; suitable
    # read-only runs skip the browser entirely below.

    async def _process_posts(browser_context):
        """Archive every collected post, then final-save.

        Runs on the browser path while the Playwright driver
        is still alive (context is live); on the local-only
        read-only path it runs with context=None and no
        browser. Returns the counters run() needs for its
        EPUB stage, summary, and exit code.
        """
        refresh_checked = refresh_unchanged = refresh_changed = 0
        refresh_failed = refresh_unavailable = 0
        strict_abort = False

        # Process posts with a dedicated bar, closed before EPUB building.
        total = len(checkpoint["posts"])
        success_count = 0
        failed_count = 0
        skipped_shared = 0
        stats = FormatStats()
        stats.posts_total = total
        enabled_formats = _requested_formats(
            args.pdf, args.md, args.epub, args.warc, args.pdfa
        )
        for fmt in enabled_formats:
            stats.set_total(fmt, total)
        # First-pass busy posts ((idx, post_info)), for the reclaim
        # pass after the main loop.
        skipped_posts = []

        with tqdm(total=total, desc="Archiving posts",
                  unit="post") as pbar:
            async def _process_one(post_info, idx, *, is_reclaim=False,
                                   pos=None, count=None):
                """Claim + archive one post; True = stop (strict).

                Reused by the main pass and the reclaim pass.
                ``pos``/``count`` gate the rate-limit sleep (after
                every item except the last of its own pass).
                """
                nonlocal success_count, failed_count, skipped_shared
                nonlocal strict_abort, refresh_checked
                nonlocal refresh_unchanged, refresh_changed
                nonlocal refresh_failed, refresh_unavailable
                if pos is None:
                    pos = idx
                if count is None:
                    count = total
                claim_identity = None
                if not args.read_only:
                    claim_identity = post_identity_key(post_info)
                    try:
                        if is_reclaim:
                            claim = await acquire_post_claim_async(
                                base_dir, claim_identity)
                        else:
                            claim = acquire_post_claim(
                                base_dir, claim_identity)
                    except OSError as e:
                        claim_url = str(post_info.get("url") or "")
                        logger.error(
                            f"Cannot claim post {claim_url}: {e}")
                        _record_failure(checkpoint, claim_url, str(e))
                        if is_reclaim:
                            # Undo the first-pass provisional skip
                            # exclusion from the format denominators.
                            for fmt in enabled_formats:
                                stats.rows[fmt]["total"] += 1
                        stats.record_result({}, enabled_formats)
                        failed_count += 1
                        stats.partially_archived += 1
                        if not is_reclaim:
                            pbar.update(1)
                        if strict:
                            logger.error(
                                "Stopping after first failure "
                                "(--strict)")
                            strict_abort = True
                            return True
                        if not is_reclaim \
                                and idx % CHECKPOINT_SAVE_EVERY == 0:
                            save_checkpoint(base_dir, checkpoint)
                        return False
                    if claim == "busy":
                        url = str(post_info.get("url") or "")
                        if is_reclaim:
                            # Still claimed at the reclaim pass:
                            # counts as a failure (honest exit 1).
                            # skipped_shared keeps counting the
                            # first-pass skip, so both summary
                            # lines appear for this post.
                            logger.error(
                                "Post still claimed by another "
                                f"process at reclaim pass: {url}")
                            _record_failure(
                                checkpoint, url,
                                "still claimed by another process "
                                "(reclaim pass)")
                            for fmt in enabled_formats:
                                stats.rows[fmt]["total"] += 1
                            stats.record_result({}, enabled_formats)
                            failed_count += 1
                            stats.partially_archived += 1
                            if strict:
                                logger.error(
                                    "Stopping after first failure "
                                    "(--strict)")
                                strict_abort = True
                                return True
                            return False
                        skipped_shared += 1
                        stats.skipped_shared += 1
                        skipped_posts.append((idx, post_info))
                        for fmt in enabled_formats:
                            stats.rows[fmt]["total"] -= 1
                        logger.info(
                            "Skipping post claimed by another "
                            f"process: {post_info.get('url', '')}")
                        pbar.update(1)
                        return False
                    if is_reclaim:
                        # Reclaimed: re-include the post in the
                        # format denominators (the skip excluded it
                        # provisionally) before recording outcomes.
                        for fmt in enabled_formats:
                            stats.rows[fmt]["total"] += 1
                is_refresh_candidate = False
                if refresh_enabled:
                    if refresh_posts_all:
                        is_refresh_candidate = True
                    elif refresh_posts_days > 0:
                        try:
                            post_day = datetime.date.fromisoformat(
                                str(post_info.get("date") or "")[:10])
                        except (TypeError, ValueError):
                            post_day = None
                        is_refresh_candidate = (
                            post_day is not None
                            and (refresh_today - post_day).days
                            <= refresh_posts_days)
                if is_refresh_candidate:
                    refresh_checked += 1
                stale_disabled_before = False
                if is_refresh_candidate:
                    stale_disabled_before = _had_disabled_format_output(
                        base_dir, post_info, checkpoint,
                        [f for f in FormatStats.FORMATS
                         if f not in enabled_formats])
                try:
                    result = await archive_post(
                        browser_context, post_info, base_dir, checkpoint,
                        pdf=args.pdf, md=args.md, epub=args.epub,
                        warc=args.warc, pdfa=args.pdfa,
                        read_only=args.read_only, pbar=pbar,
                        refresh_post=is_refresh_candidate,
                        allow_permanent_skip=True,
                    )
                finally:
                    if claim_identity is not None:
                        release_post_claim(base_dir, claim_identity)

                # Permanent gap (issue #9 item 1): the post is gone and
                # was not reopened — its own bucket, neither fully
                # archived nor failed, and no exit-1 contribution.
                permanent_gap = isinstance(result, dict) \
                    and bool(result.get("_permanent_skip"))
                if permanent_gap:
                    stats.record_permanent_skip(result, enabled_formats)
                else:
                    stats.record_result(result, enabled_formats)
                if "pdfa" in enabled_formats:
                    pdfa_outcome = result.get("pdfa") \
                        if isinstance(result, dict) else (
                            "reused" if result else "failed")
                    if pdfa_outcome in ("created", "reused"):
                        _artifacts = checkpoint.get("artifacts")
                        _per_post = _artifacts.get(
                            post_identity_key(post_info)) \
                            if isinstance(_artifacts, dict) else None
                        _entry = _per_post.get("pdfa") \
                            if isinstance(_per_post, dict) else None
                        _level = _entry.get("validation") \
                            if isinstance(_entry, dict) else None
                        # No entry / no key (legacy): unverified.
                        stats.note_pdfa_validation(_level)
                if permanent_gap:
                    pass  # own bucket: neither fully nor failed
                elif _post_fully_archived(result):
                    success_count += 1
                    stats.fully_archived += 1
                else:
                    failed_count += 1
                    stats.partially_archived += 1

                # Refresh counters. A failed probe (fetch/capture) keeps
                # the post's pre-existing completeness above; it is only
                # counted here, plus as a changed-post failure when
                # regeneration of a changed post stayed incomplete.
                refresh_outcome = result.get("_refresh") \
                    if isinstance(result, dict) else None
                refresh_post_failed = False
                if is_refresh_candidate and not permanent_gap:
                    if refresh_outcome == "unchanged":
                        refresh_unchanged += 1
                    elif refresh_outcome == "changed":
                        refresh_changed += 1
                        if stale_disabled_before:
                            stale_not_requested_posts.add(
                                post_identity_key(post_info))
                        if not _post_fully_archived(result):
                            refresh_failed += 1
                            refresh_post_failed = True
                    elif refresh_outcome in ("failed", "unavailable"):
                        refresh_failed += 1
                        refresh_post_failed = True
                        if refresh_outcome == "unavailable":
                            refresh_unavailable += 1
                    elif not _post_fully_archived(result):
                        # No _refresh reported (legacy fakes): fall back
                        # to the pre-existing completeness verdict.
                        refresh_failed += 1
                        refresh_post_failed = True

                # Reclaimed posts were already counted by the bar
                # at their first-pass skip.
                if not is_reclaim:
                    pbar.update(1)
                if strict and is_refresh_candidate and refresh_post_failed:
                    logger.error(
                        "Stopping after first refresh failure (--strict)")
                    strict_abort = True
                    return True
                if strict and not permanent_gap \
                        and not _post_fully_archived(result):
                    logger.error(
                        "Stopping after first failure (--strict)")
                    strict_abort = True
                    return True
                # Periodic saves: EPUB sources live in the yearly
                # SQLite stores (durable per post), so serializing
                # the checkpoint after every post is wasted work. A
                # crash loses at most CHECKPOINT_SAVE_EVERY - 1
                # done-list updates; those posts redo idempotently.
                if not args.read_only and idx % CHECKPOINT_SAVE_EVERY == 0:
                    save_checkpoint(base_dir, checkpoint)

                # Rate limiting (skipped when nothing was fetched:
                # every requested format was already reused)
                all_reused = permanent_gap or (
                    isinstance(result, dict) and bool(result) and all(
                        v == "reused" for k, v in result.items()
                        if k in FormatStats.FORMATS
                    ))
                if pos < count and not all_reused:
                    await asyncio.sleep(DEFAULT_RATE_LIMIT)
                return False

            for idx, post_info in enumerate(checkpoint["posts"], 1):
                if await _process_one(post_info, idx):
                    break

            # Second-pass reclaim: retry each first-pass busy post
            # once. Acquired posts are processed normally (same
            # body); still-busy posts count as failed (see above).
            if skipped_posts and not strict_abort:
                logger.info(
                    f"Reclaim pass: retrying {len(skipped_posts)} "
                    "post(s) skipped as claimed")
                for pos, (sidx, spost) in enumerate(skipped_posts, 1):
                    if await _process_one(
                            spost, sidx, is_reclaim=True, pos=pos,
                            count=len(skipped_posts)):
                        break

        # Final save so a completed run persists all progress
        # (read-only runs never modify the checkpoint).
        if not args.read_only:
            save_checkpoint(base_dir, checkpoint)
        return {
            "success_count": success_count,
            "failed_count": failed_count,
            "skipped_shared": skipped_shared,
            "stats": stats,
            "strict_abort": strict_abort,
            "refresh_checked": refresh_checked,
            "refresh_unchanged": refresh_unchanged,
            "refresh_changed": refresh_changed,
            "refresh_failed": refresh_failed,
            "refresh_unavailable": refresh_unavailable,
        }

    processed = None
    context = None
    browser = None
    if not local_only:
        storage_state_path = (
            getattr(args, "storage_state", None)
            or os.getenv("LJ_STORAGE_STATE") or None)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=args.headless)
            context_kwargs = {
                'viewport': {'width': 1920, 'height': 1080},
                'user_agent': (
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                    'AppleWebKit/537.36'),
                'service_workers': 'block',
            }
            if storage_state_path and Path(
                    storage_state_path).exists():
                context_kwargs["storage_state"] = str(
                    storage_state_path)
            context = await browser.new_context(**context_kwargs)
            # Egress policy before login: handlers registered later
            # (login doubles) win per Playwright's reverse order,
            # everything else falls through to this policy. No page
            # may exist before both HTTP and WebSocket handlers are
            # installed; fail closed on any missing API or error.
            try:
                installed = await install_chromium_egress_policy(context)
            except Exception as e:
                logger.error(
                    f"Chromium egress policy installation raised: {e}")
                installed = False
            if not installed:
                logger.error(
                    "Chromium egress policy could not be installed; "
                    "refusing to continue with an unprotected browser")
                await _close_quietly(context)
                await _close_quietly(browser)
                return 1
            page = await context.new_page()

            # Login (no progress bar for this short stage)
            try:
                login_success = await login(
                    context, page, args.username, args.password,
                    storage_state_path=storage_state_path)
            except LoginBlockedError as e:
                logger.error(f"Login blocked: {e}. Exiting.")
                await browser.close()
                return 1
            if not login_success:
                logger.error("Login failed. Exiting.")
                await browser.close()
                return 1

            # Discovery via the month ledger: only due months are
            # fetched (refresh window / rescan / never succeeded),
            # each merged and checkpoint-saved immediately. A failed
            # month never aborts the run and never discards known
            # posts; the collecting bar is owned by
            # collect_due_months itself. Refresh meta but keep
            # per-post progress (done-lists; epub_data only for the
            # same username) across username/range changes and
            # upgrades from legacy checkpoints without meta.
            checkpoint = refresh_checkpoint_meta(
                checkpoint, args.username, args.start_year, args.end_year
            )
            try:
                posts = await collect_due_months(
                    page, BASE_URL, checkpoint, base_dir,
                    args.username, args.start_year, args.end_year,
                    today=None,
                    refresh_months=getattr(args, "refresh_months", 2),
                    rescan=getattr(args, "rescan", None),
                    save=not args.read_only,
                )
            except RuntimeError as e:
                # Discovery itself rarely raises (failed months are
                # recorded, not raised); checkpoint save/backup
                # errors land here and must abort before archiving.
                logger.error(f"Post collection failed: {e}")
                await browser.close()
                return 1
            failed_months = list(checkpoint.get("_failed_months") or [])
            checkpoint["posts"] = posts

            await page.close()
            try:
                processed = await _process_posts(context)
            finally:
                _release_all_own_claims()
            await browser.close()
            browser = None
    else:
        try:
            processed = await _process_posts(context)
        finally:
            _release_all_own_claims()

    failed_count = processed["failed_count"]
    stats = processed["stats"]
    strict_abort = processed["strict_abort"]
    refresh_checked = processed["refresh_checked"]
    refresh_unchanged = processed["refresh_unchanged"]
    refresh_changed = processed["refresh_changed"]
    refresh_failed = processed["refresh_failed"]
    refresh_unavailable = processed["refresh_unavailable"]

    # Yearly EPUB stage (normal mode): locally retry pending
    # images first, then build each requested year's book from
    # its SQLite store. A failed year build fails the run but
    # never counts as per-post failures (stats stay per-post).
    # Read-only mode: verify each year's book file exists.
    epub_year_reports = []
    book_failed = False
    if args.epub:
        years_posts: dict[int, list[dict]] = {}
        for post_info in checkpoint.get("posts") or []:
            try:
                post_year = int(str(post_info.get("date") or "")[:4])
            except (TypeError, ValueError):
                continue
            if not (args.start_year <= post_year <= args.end_year):
                continue
            years_posts.setdefault(post_year, []).append(post_info)
        # Also rebuild years that exist only as yearly DBs (all
        # their posts vanished from the recollected list): their
        # books must be regenerable from local data alone.
        epub_root = base_dir / EPUB_YEAR_DIRNAME
        if epub_root.is_dir():
            for child in sorted(epub_root.iterdir()):
                if not child.is_dir():
                    continue
                try:
                    db_year = int(child.name)
                except ValueError:
                    continue
                if not (args.start_year <= db_year <= args.end_year):
                    continue
                if not epub_db_path(base_dir, db_year).exists():
                    continue
                years_posts.setdefault(db_year, [])

        if not args.read_only:
            retry_counts = await retry_pending_epub_images(
                base_dir, checkpoint)
            if retry_counts["retried"]:
                logger.info(
                    "EPUB image retry pass: "
                    f"{retry_counts['recovered']} recovered, "
                    f"{retry_counts['still_failed']} still failed "
                    f"(of {retry_counts['retried']} retried)"
                )
            resource_retry_counts = \
                await retry_pending_epub_resources(
                    base_dir, checkpoint)
            if resource_retry_counts["retried"]:
                logger.info(
                    "EPUB resource retry pass: "
                    f"{resource_retry_counts['recovered']} recovered, "
                    f"{resource_retry_counts['still_failed']} still "
                    f"failed (of {resource_retry_counts['retried']} "
                    "retried)"
                )
            # Aggregate image counters for the summary.
            totals = {"downloaded": 0, "unavailable": 0,
                      "retryable_failed": 0}
            for post_year in sorted(years_posts):
                try:
                    with YearEpubStore(base_dir, post_year,
                                       create=False) as store:
                        counters = store.image_counters()
                except sqlite3.Error:
                    counters = {"downloaded": 0, "unavailable": 0,
                                "retryable_failed": 0}
                for key in totals:
                    totals[key] += counters.get(key, 0)
            stats.epub_image_stats = totals

            # M2: rebuild decisions are driven by the persisted
            # DB generations (source vs published), never by the
            # session-only _epub_changed_years hint: every
            # book-visible mutation bumps source_generation in its
            # own transaction (including image recoveries above), so
            # the generations reflect changes from ANY process,
            # including same-ID changes made before a crash, while a
            # write that leaves the book output identical does not
            # move them (review12 §4). The hint is retained only as
            # a log/diagnostic aid.
            _epub_hint_years = set(
                checkpoint.get("_epub_changed_years") or set())
            _epub_hint_years |= set(
                retry_counts.get("recovered_years") or set())
            _epub_hint_years |= set(
                resource_retry_counts.get("recovered_years") or set())
            if _epub_hint_years:
                logger.debug(
                    f"EPUB changed-year hints (advisory only): "
                    f"{sorted(_epub_hint_years)}")
            for post_year in sorted(years_posts):
                expected_ids = [
                    epub_entry_id(
                        str(p.get("url") or ""),
                        str(p.get("title") or ""),
                        f"{p.get('date') or ''} {p.get('time') or '00:00'}",
                    )
                    for p in years_posts[post_year]
                ]
                book_path = epub_book_path(
                    base_dir, args.username, post_year)
                try:
                    with YearEpubStore(base_dir, post_year,
                                       create=False) as store:
                        if store.missing:
                            stored_ids = []
                            generations_equal = False
                        else:
                            stored_ids = [p["id"] for p
                                          in store.list_posts()]
                            # A pre-M2 book/DB pair has no
                            # published_generation row at all:
                            # rebuild once (which marks it) rather
                            # than trusting the 0/0 defaults.
                            generations_equal = (
                                store._generation_present(
                                    "published_generation")
                                and store.published_generation()
                                == store.source_generation())
                except (sqlite3.Error, ValueError):
                    stored_ids = []
                    generations_equal = False
                unchanged = (
                    generations_equal
                    and bool(stored_ids)
                    and set(expected_ids) <= set(stored_ids)
                    and book_path.is_file()
                    and _validate_epub_book(book_path, stored_ids)[0])
                if unchanged:
                    logger.info(
                        f"EPUB book for {post_year} unchanged "
                        f"({book_path}); skipping rebuild")
                    epub_year_reports.append({
                        "year": post_year, "status": "SUCCESS",
                        "chapters": len(stored_ids),
                        "images_embedded": 0,
                        "images_unavailable": 0,
                        "path": book_path, "error": None,
                    })
                    continue
                report = build_year_epub(
                    base_dir, args.username, post_year, expected_ids)
                epub_year_reports.append(report)
                if report["status"] != "SUCCESS":
                    book_failed = True
        else:
            # Image counters from the DB (P2-6b), mirroring the
            # normal-mode totals via image_counters(); a missing or
            # corrupt DB keeps zero counters (and an invalid book).
            ro_totals = {"downloaded": 0, "unavailable": 0,
                         "retryable_failed": 0}
            for post_year in sorted(years_posts):
                book_path = epub_book_path(
                    base_dir, args.username, post_year)
                # Expected chapters = the year's stored DB posts;
                # existence alone is not enough (2.2): the book
                # must structurally validate with every chapter.
                counters = {"downloaded": 0, "unavailable": 0,
                            "retryable_failed": 0}
                gen_stale = False
                gen_pair = (0, 0)
                try:
                    with YearEpubStore(base_dir, post_year,
                                       create=False) as store:
                        if store.missing:
                            stored_ids = []
                            db_missing = True
                        else:
                            stored_ids = [p["id"]
                                          for p in store.list_posts()]
                            db_missing = False
                            # M2: a book whose published_generation
                            # lags the source is stale even when it
                            # is structurally valid.
                            gen_pair = (store.source_generation(),
                                        store.published_generation())
                            gen_stale = gen_pair[0] != gen_pair[1]
                            try:
                                counters = store.image_counters()
                            except sqlite3.Error:
                                counters = {"downloaded": 0,
                                            "unavailable": 0,
                                            "retryable_failed": 0}
                except (sqlite3.Error, ValueError):
                    stored_ids = []
                    db_missing = True
                for key in ro_totals:
                    ro_totals[key] += counters.get(key, 0)
                images_embedded = counters.get("downloaded", 0)
                images_unavailable = (
                    counters.get("unavailable", 0)
                    + counters.get("retryable_failed", 0))
                if db_missing:
                    valid, reason = False, "year database missing"
                elif gen_stale:
                    valid, reason = False, (
                        f"stale EPUB book: published_generation "
                        f"{gen_pair[1]} != source_generation "
                        f"{gen_pair[0]}")
                else:
                    valid, reason = _validate_epub_book(
                        book_path, stored_ids)
                if valid:
                    epub_year_reports.append({
                        "year": post_year, "status": "SUCCESS",
                        "chapters": len(stored_ids),
                        "images_embedded": images_embedded,
                        "images_unavailable": images_unavailable,
                        "path": book_path, "error": None,
                    })
                else:
                    logger.error(
                        f"Read-only check: EPUB book invalid for "
                        f"{post_year}: {reason} ({book_path})")
                    book_failed = True
                    epub_year_reports.append({
                        "year": post_year, "status": "FAILED",
                        "chapters": 0,
                        "images_embedded": images_embedded,
                        "images_unavailable": images_unavailable,
                        "path": None,
                        "error": f"{reason}: {book_path}",
                    })
            stats.epub_image_stats = ro_totals

    # Comments completeness (P2-4): count partial-capture posts
    # among those processed/verified this run, from their DB rows
    # when available (missing DBs simply contribute 0).
    comments_partial = 0
    _partial_ids_by_year: dict[int, list[str]] = {}
    for _post_info in checkpoint.get("posts") or []:
        if not isinstance(_post_info, dict):
            continue
        try:
            _post_year = int(str(_post_info.get("date") or "")[:4])
        except (TypeError, ValueError):
            continue
        if not (args.start_year <= _post_year <= args.end_year):
            continue
        _partial_ids_by_year.setdefault(_post_year, []).append(
            epub_entry_id(
                str(_post_info.get("url") or ""),
                str(_post_info.get("title") or ""),
                f"{_post_info.get('date') or ''} "
                f"{_post_info.get('time') or '00:00'}"))
    for _post_year, _ids in _partial_ids_by_year.items():
        try:
            with YearEpubStore(base_dir, _post_year,
                               create=False) as _store:
                if not _store.missing:
                    comments_partial += _store.comments_partial_count(
                        _ids)
        except sqlite3.Error:
            continue

    # Final summary (per-format statistics, §5)
    logger.info("=" * 60)
    logger.info("Archiving completed")
    for line in format_summary(stats, epub_year_reports, base_dir, args,
                               checkpoint=checkpoint):
        logger.info(line)
    if refresh_enabled:
        logger.info(
            f"Content refresh: checked={refresh_checked} "
            f"unchanged={refresh_unchanged} changed={refresh_changed} "
            f"failed={refresh_failed} "
            f"source_unavailable={refresh_unavailable}")
    if failed_months:
        logger.info(
            f"Months failed: {len(failed_months)} "
            f"({', '.join(failed_months)})")
    if stale_not_requested_posts:
        logger.info(
            f"Stale (not requested): "
            f"{len(stale_not_requested_posts)} posts")
    if comments_partial:
        logger.info(f"Comments partial: {comments_partial} posts")
    logger.info("=" * 60)

    return 0 if (stats.exit_ok() and failed_count == 0
                 and not book_failed and not strict_abort
                 and not failed_months
                 and not (strict_comments and comments_partial)) else 1

# -------------------- CLI --------------------
def _refresh_months_type(value) -> int:
    """argparse type for --refresh-months: a non-negative integer."""
    try:
        months = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"invalid --refresh-months value: {value!r} "
            "(expected a non-negative integer)")
    if months < 0:
        raise argparse.ArgumentTypeError(
            f"invalid --refresh-months value: {value!r} "
            "(expected a non-negative integer)")
    return months


def _refresh_posts_days_type(value) -> int:
    """argparse type for --refresh-posts-days: a non-negative integer."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            f"invalid --refresh-posts-days value: {value!r} "
            "(expected a non-negative integer)")
    if days < 0:
        raise argparse.ArgumentTypeError(
            f"invalid --refresh-posts-days value: {value!r} "
            "(expected a non-negative integer)")
    return days


def _rescan_type(value) -> str:
    """argparse type for --rescan: 'all' or a 4-digit year string."""
    text = str(value)
    if text == "all" or (len(text) == 4 and text.isdigit()):
        return text
    raise argparse.ArgumentTypeError(
        f"invalid --rescan value: {value!r} "
        "(expected 'all' or a 4-digit year)")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser.

    Environment variables are read here, at call time (not captured at
    import time via the module-level ``DEFAULT_*`` constants), so callers
    and tests can monkeypatch the environment before building the parser.
    """
    start_year = _env_int("LJ_START_YEAR", 2000)
    end_year = _env_int("LJ_END_YEAR", 2100)
    output = os.getenv("LJ_ARCHIVE_DIR", "archive")
    enable_pdf = os.getenv("LJ_ENABLE_PDF", "1") == "1"
    enable_md = os.getenv("LJ_ENABLE_MD", "1") == "1"
    enable_epub = os.getenv("LJ_ENABLE_EPUB", "0") == "1"
    enable_warc = os.getenv("LJ_ENABLE_WARC", "0") == "1"
    enable_pdf_a = os.getenv("LJ_ENABLE_PDF_A", "0") == "1"
    read_only = os.getenv("LJ_READ_ONLY", "0") == "1"
    headless = os.getenv("LJ_HEADLESS", "1") == "1"
    verbose = os.getenv("LJ_VERBOSE", "0") == "1"
    retry_failed_only = os.getenv("LJ_RETRY_FAILED_ONLY", "0") == "1"
    retry_permanent = os.getenv("LJ_RETRY_PERMANENT", "0") == "1"
    strict = os.getenv("LJ_STRICT", "0") == "1"
    strict_comments = os.getenv("LJ_STRICT_COMMENTS", "0") == "1"
    refresh_posts_all = os.getenv("LJ_REFRESH_POSTS_ALL", "0") == "1"

    parser = argparse.ArgumentParser(
        description="LiveJournal Archiver - Archive your LJ posts with comments",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  Basic usage:
    python lj_archiver.py --username myuser
  
  Archive only PDFs from 2010-2020:
    python lj_archiver.py --username myuser --pdf --start-year 2010 --end-year 2020
  
  Check existing archives (read-only):
    python lj_archiver.py --username myuser --read-only
  
  Create EPUB book:
    python lj_archiver.py --username myuser --epub
  
  Using environment variables:
    export LJ_USERNAME=myuser
    export LJ_PASSWORD=mypass
    python lj_archiver.py

Environment Variables:
  LJ_ARCHIVE_DIR      - Archive directory (default: archive)
  LJ_START_YEAR       - Start year (default: 2000)
  LJ_END_YEAR         - End year (default: 2100)
  LJ_ENABLE_PDF       - Enable PDF (default: 1)
  LJ_ENABLE_MD        - Enable Markdown (default: 1)
  LJ_ENABLE_EPUB      - Enable EPUB (default: 0)
  LJ_ENABLE_WARC      - Enable WARC (default: 0)
  LJ_ENABLE_PDF_A     - Enable PDF/A (default: 0)
  LJ_HEADLESS         - Headless browser (default: 1)
  LJ_RATE_LIMIT       - Delay between posts in seconds (default: 2.0)
  LJ_VERBOSE          - Verbose logging (default: 0)
  LJ_PAGE_TIMEOUT     - Page navigation timeout in seconds (default: 30)
  LJ_PAGE_PAUSE       - Pause after page load in seconds (default: 1.5)
  LJ_SCROLL_PAUSE     - Pause between scrolls in seconds (default: 0.8)
  LJ_RENDER_PAUSE     - Pause for rendering in seconds (default: 2.0)
  LJ_MAX_RETRIES      - Max navigation retries (default: 3)
  LJ_RETRY_DELAY      - Retry delay in seconds (default: 5.0)
  LJ_READ_ONLY        - Read-only mode (default: 0)
  LJ_REFRESH_MONTHS   - Re-fetch months within the last N months (default: 2)
  LJ_RESCAN           - Rescan mode: 'all' or a 4-digit year (default: unset)
  LJ_RETRY_FAILED_ONLY - Archive-wide failure-only recovery (default: 0)
  LJ_RETRY_PERMANENT  - Also retry permanent failures in recovery (default: 0)
  LJ_STRICT           - Recovery: stop at first unrecovered failure (default: 0)
  LJ_STRICT_COMMENTS  - Fail (exit 1) when any post has partial comments (default: 0)
  LJ_GS_LIBDIR        - Ghostscript lib search roots for PDFA_def.ps
                        (colon-separated; default:
                        /usr/share/ghostscript:/usr/local/share/ghostscript)
  LJ_REFRESH_POSTS_DAYS - Content refresh window in days (default: 0 = off)
  LJ_REFRESH_POSTS_ALL  - Content refresh for all posts in range (default: 0)
  LJ_STORAGE_STATE      - Browser storage state file (default: unset)
  LJ_GS_TIMEOUT         - Ghostscript timeout in seconds (default: 300)
  LJ_IMAGE_PROXY        - Image fetch mode: auto/pinned/system/direct (default: auto)
        """
    )
    
    # Required arguments (can also come from env)
    parser.add_argument("--username", 
                       default=os.getenv("LJ_USERNAME"),
                       help="LiveJournal username (or set LJ_USERNAME env var)")
    parser.add_argument("--password", 
                       default=os.getenv("LJ_PASSWORD"),
                       help="LiveJournal password (or set LJ_PASSWORD env var)")
    
    # Optional arguments
    parser.add_argument("--start-year", type=int, default=start_year,
                       help=f"Start year (default: {start_year})")
    parser.add_argument("--end-year", type=int, default=end_year,
                       help=f"End year (default: {end_year})")
    parser.add_argument("--output", default=output,
                       help=f"Output directory (default: {output})")

    # Format options
    parser.add_argument("--pdf", action=argparse.BooleanOptionalAction, default=enable_pdf,
                       help="Generate PDF files")
    parser.add_argument("--md", action=argparse.BooleanOptionalAction, default=enable_md,
                       help="Generate Markdown files")
    parser.add_argument("--epub", action=argparse.BooleanOptionalAction, default=enable_epub,
                       help="Generate EPUB book (requires ebooklib)")
    parser.add_argument("--warc", action=argparse.BooleanOptionalAction, default=enable_warc,
                       help="Save WARC archives")
    parser.add_argument("--pdfa", action=argparse.BooleanOptionalAction, default=enable_pdf_a,
                       help="Convert PDFs to PDF/A format (requires Ghostscript)")

    # Mode options
    parser.add_argument("--read-only", action=argparse.BooleanOptionalAction, default=read_only,
                       help="Check existing archives without downloading")
    parser.add_argument("--headless", action=argparse.BooleanOptionalAction, default=headless,
                       help=f"Run browser in headless mode (default: {headless})")
    parser.add_argument("--verbose", action=argparse.BooleanOptionalAction, default=verbose,
                       help="Enable verbose logging")
    parser.add_argument(
        "--retry-failed-only", action=argparse.BooleanOptionalAction,
        default=retry_failed_only,
        help="Archive-wide recovery of failed posts/images only "
             "(no calendar collection; year range ignored)")
    parser.add_argument(
        "--retry-permanent", action=argparse.BooleanOptionalAction,
        default=retry_permanent,
        help="In recovery, also retry permanent failures")
    parser.add_argument(
        "--strict", action=argparse.BooleanOptionalAction,
        default=strict,
        help="In recovery, stop at the first unrecovered failure")
    parser.add_argument(
        "--strict-comments", action=argparse.BooleanOptionalAction,
        default=strict_comments,
        help="Fail (exit 1) when any archived post has partial "
             "comments (comments_status='partial')")

    # Discovery options (month ledger): env defaults are strings so
    # argparse applies the type validators to them at parse time too
    # (an invalid LJ_REFRESH_MONTHS/LJ_RESCAN exits 2, like a bad flag).
    parser.add_argument("--refresh-months", type=_refresh_months_type,
                       default=os.getenv("LJ_REFRESH_MONTHS", "2"),
                       help="Re-fetch calendar months within the last N "
                            "months on each run (default: 2, or "
                            "LJ_REFRESH_MONTHS)")
    rescan_env = os.getenv("LJ_RESCAN", "")
    parser.add_argument("--rescan", type=_rescan_type,
                       default=rescan_env if rescan_env else None,
                       help="Force re-fetch of calendar months: 'all' "
                            "or a 4-digit year (default: None, or "
                            "LJ_RESCAN)")

    # Content-refresh options (F4): env defaults are strings so
    # argparse applies the type validator at parse time too (an
    # invalid LJ_REFRESH_POSTS_DAYS exits 2, like a bad flag).
    parser.add_argument("--refresh-posts-days",
                       type=_refresh_posts_days_type,
                       default=os.getenv("LJ_REFRESH_POSTS_DAYS", "0"),
                       help="Reopen posts published within the last N "
                            "days to check for edits and regenerate "
                            "changed ones (default: 0 = off, or "
                            "LJ_REFRESH_POSTS_DAYS)")
    parser.add_argument("--refresh-posts-all",
                       action=argparse.BooleanOptionalAction,
                       default=refresh_posts_all,
                       help="Content refresh for all posts in range "
                            "(default: off, or LJ_REFRESH_POSTS_ALL)")
    parser.add_argument(
        "--storage-state",
        default=os.getenv("LJ_STORAGE_STATE") or None,
        help="Browser storage state file: loaded into the context "
             "when it exists and saved (mode 0600) after a successful "
             "login (default: None, or LJ_STORAGE_STATE)")

    return parser


def main():
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args()
    
    # Validate required arguments
    if not args.username or not args.password:
        parser.error("Username and password are required (via arguments or environment variables)")
    
    # Run archiver
    try:
        exit_code = asyncio.run(run(args))
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("\n\nArchiving interrupted by user")
        sys.exit(130)
    except Exception as e:
        print(f"\nFATAL ERROR: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()

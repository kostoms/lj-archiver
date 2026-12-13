"""T3 (issue #9 item 3): canonical login selector + content fallback.

New file (choice flagged in report); no existing test file modified.
Contract pinned here: login() returns True/False, raises
LoginBlockedError (kind == "blocked") only for captcha / rejected
credentials. A selector timeout with no content marker and a
non-login URL must return False (URL alone is not authentication).
"""

import asyncio

import pytest

import lj_archiver


class FakeLoginPage:
    def __init__(self, html="", goto_url=None, wait_raises=False,
                 content_raises=False):
        self._html = html
        self._goto_url = goto_url
        self._wait_raises = wait_raises
        self._content_raises = content_raises
        self.goto_calls = []
        self.fill_calls = []
        self.press_calls = []
        self.wait_calls = []
        self.url = "about:blank"

    async def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        self.url = self._goto_url if self._goto_url else url

    async def content(self):
        if self._content_raises:
            raise RuntimeError("content unavailable")
        return self._html

    async def fill(self, selector, value):
        self.fill_calls.append((selector, value))

    async def press(self, selector, key):
        self.press_calls.append((selector, key))

    async def wait_for_selector(self, selector, timeout=None):
        self.wait_calls.append((selector, timeout))
        if self._wait_raises:
            raise RuntimeError("selector not found")
        return object()


def test_login_selector_uses_canonical_username():
    page = FakeLoginPage(
        goto_url="https://www.livejournal.com/login.bml")
    ok = asyncio.run(lj_archiver.login(page, "Alice_Smith", "pw"))
    assert ok is True
    assert page.wait_calls
    selector = page.wait_calls[0][0]
    assert "alice-smith.livejournal.com" in selector
    assert "Alice_Smith" not in selector
    assert "alice_smith" not in selector


def test_login_selector_success_authenticated():
    page = FakeLoginPage(
        goto_url="https://www.livejournal.com/login.bml",
        wait_raises=False)
    assert asyncio.run(lj_archiver.login(page, "alice", "pw")) is True


def test_login_fallback_content_marker_authenticates():
    html = (
        '<html><body><a href="https://alice-smith.livejournal.com/">'
        "alice-smith</a></body></html>")
    page = FakeLoginPage(
        html=html,
        goto_url="https://www.livejournal.com/login.bml",
        wait_raises=True)
    assert asyncio.run(lj_archiver.login(page, "Alice_Smith", "pw")) is True


def test_login_fallback_url_only_not_authenticated():
    # Key regression for bug 2: homepage URL alone must not pass.
    page = FakeLoginPage(
        html="<html><body>Welcome to LiveJournal</body></html>",
        goto_url="https://www.livejournal.com/",
        wait_raises=True)
    assert asyncio.run(lj_archiver.login(page, "alice", "pw")) is False


def test_login_blocked_wins_over_content_marker():
    html = (
        "<html><body>Please complete the captcha "
        '<a href="https://alice.livejournal.com/">alice</a>'
        "</body></html>")
    page = FakeLoginPage(
        html=html,
        goto_url="https://www.livejournal.com/",
        wait_raises=True)
    with pytest.raises(lj_archiver.LoginBlockedError) as ei:
        asyncio.run(lj_archiver.login(page, "alice", "pw"))
    assert ei.value.kind == "blocked"


def test_login_fallback_content_unavailable_not_authenticated():
    page = FakeLoginPage(
        goto_url="https://www.livejournal.com/",
        wait_raises=True,
        content_raises=True)
    assert asyncio.run(lj_archiver.login(page, "alice", "pw")) is False

import asyncio

from bs4 import BeautifulSoup

import lj_archiver


def soup(html):
    return BeautifulSoup(html, "html.parser")


# ----------------------------- has_comments -----------------------------

def test_has_comments_b_tree():
    assert lj_archiver.has_comments(soup('<div class="b-tree"></div>')) is True


def test_has_comments_comments_wrapper():
    s = soup('<div class="comments-wrapper"></div>')
    assert lj_archiver.has_comments(s) is True


def test_has_comments_no_comment_marker():
    s = soup(
        '<div class="comments-wrapper"></div>'
        '<div class="no-comments"></div>'
    )
    assert lj_archiver.has_comments(s) is False


def test_has_comments_plain_entry():
    s = soup('<div class="entry-text">hello</div>')
    assert lj_archiver.has_comments(s) is False


# ----------------------------- fakes -----------------------------

class FakeElement:
    def __init__(self, page, text, on_click=None, persist=False,
                 tag="BUTTON", href=None, class_name="b-expander",
                 in_comments=True):
        self._page = page
        self._text = text
        self._on_click = on_click
        self._persist = persist
        self.tag_name = tag
        self.href = href
        self.class_name = class_name
        self.in_comments = in_comments
        self.clicks = 0
        self.click_count = 0
        self.dataset = {}

    async def inner_text(self):
        return self._text

    async def get_attribute(self, name):
        if name == "href":
            return self.href
        if name == "class":
            return self.class_name
        return None

    async def evaluate(self, script):
        if "ljArchiverInfo" in script:
            return {"tag": self.tag_name.lower(), "href": self.href,
                    "cls": self.class_name,
                    "inComments": self.in_comments}
        # Implements the ljArchiverClicked marking semantics.
        if self.dataset.get("ljArchiverClicked"):
            return True
        self.dataset["ljArchiverClicked"] = "1"
        return False

    async def click(self):
        self.clicks += 1
        self.click_count += 1
        self._page.click_count += 1
        # Button disappears once expanded (unless persist is set).
        if not self._persist:
            self._text = ""
        if self._on_click is not None:
            self._on_click()


class FakePage:
    def __init__(self, elements=None, goto_url=None, wait_selector_raises=False):
        self.elements = list(elements or [])
        self.click_count = 0
        self.query_calls = 0
        self.query_selectors = []
        self.goto_calls = []
        self.fill_calls = []
        self.press_calls = []
        self.url = "about:blank"
        self.go_back_calls = 0
        self.wait_calls = []
        self._goto_url = goto_url
        self._wait_selector_raises = wait_selector_raises

    async def go_back(self):
        self.go_back_calls += 1

    async def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        self.url = self._goto_url if self._goto_url is not None else url

    async def content(self):
        return "<html><body></body></html>"

    async def wait_for_timeout(self, timeout):
        return None

    async def evaluate(self, script):
        return 1000

    async def fill(self, selector, value):
        self.fill_calls.append((selector, value))

    async def press(self, selector, key):
        self.press_calls.append((selector, key))

    async def query_selector_all(self, selector):
        self.query_calls += 1
        self.query_selectors.append(selector)
        return list(self.elements)

    async def wait_for_selector(self, selector, timeout=None):
        self.wait_calls.append((selector, timeout))
        if self._wait_selector_raises:
            raise RuntimeError("selector not found")
        return FakeElement(self, "")


# ----------------------------- expand_comments -----------------------------

def test_expand_comments_multi_pass_spawns_new_element():
    page = FakePage()
    second = FakeElement(page, "Show replies")
    first = FakeElement(page, "Show comments", on_click=lambda: page.elements.append(second))
    page.elements.append(first)

    asyncio.run(lj_archiver.expand_comments(page))

    assert page.click_count == 2
    assert first.clicks == 1
    assert second.clicks == 1
    # Loop happened: pass 1 clicks first, pass 2 clicks spawned second.
    assert page.query_calls >= 2
    # F5: query is scoped to the comments container's expanders.
    assert all(sel == lj_archiver.EXPANDER_SELECTOR
               for sel in page.query_selectors)


def test_expand_comments_does_not_reclick_same_element():
    page = FakePage()
    # Element persists (text unchanged) across passes; dataset marking
    # must prevent re-clicking on passes 2 and 3.
    el = FakeElement(page, "Show comments", persist=True)
    page.elements.append(el)

    asyncio.run(lj_archiver.expand_comments(page))

    assert el.click_count == 1
    assert el.clicks == 1
    assert page.click_count == 1


def test_expand_comments_no_elements_single_pass():
    page = FakePage()

    asyncio.run(lj_archiver.expand_comments(page))

    assert page.click_count == 0
    assert page.query_calls == 1


# ----------------------------- login -----------------------------

def test_login_success_url_without_login():
    page = FakePage(goto_url="https://www.livejournal.com/")

    assert asyncio.run(lj_archiver.login(page, "user", "pass")) is True
    assert ("input[name='user']", "user") in page.fill_calls
    assert ("input[name='password']", "pass") in page.fill_calls
    assert ("input[name='password']", "Enter") in page.press_calls


def test_login_uses_default_page_timeout(monkeypatch):
    monkeypatch.setattr(lj_archiver, "DEFAULT_PAGE_TIMEOUT", 7.5)
    page = FakePage(goto_url="https://www.livejournal.com/")

    assert asyncio.run(lj_archiver.login(page, "user", "pass")) is True
    assert page.goto_calls
    assert page.goto_calls[0][1].get("timeout") == 7500


def test_login_success_profile_link_when_url_stays_login():
    page = FakePage(
        goto_url="https://www.livejournal.com/login.bml",
        wait_selector_raises=False,
    )

    assert asyncio.run(lj_archiver.login(page, "user", "pass")) is True
    assert ("input[name='user']", "user") in page.fill_calls
    assert ("input[name='password']", "pass") in page.fill_calls


def test_login_failure_when_url_stays_login_and_no_profile_link():
    page = FakePage(
        goto_url="https://www.livejournal.com/login.bml",
        wait_selector_raises=True,
    )

    assert asyncio.run(lj_archiver.login(page, "user", "pass")) is False
    assert ("input[name='user']", "user") in page.fill_calls
    assert ("input[name='password']", "pass") in page.fill_calls


# ----------------------------- retry_async -----------------------------

def test_retry_async_eventually_succeeds(monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("boom")
        return "ok"

    assert asyncio.run(lj_archiver.retry_async(flaky, max_retries=3)) == "ok"
    assert len(calls) == 3

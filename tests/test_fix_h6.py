"""H6 (issue #10): Chromium egress policy + LJ host validation.

Offline: DNS comes from conftest's fake_dns (every host resolves to
93.184.216.34) unless a test monkeypatches getaddrinfo itself, as
tests/test_review_fixes.py does for the pinned image downloader.
"""
import asyncio
import socket

import pytest

import lj_archiver


def _month_html(*hrefs):
    links = "".join(
        f'10:0{i}: <a href="{href}">Post {i}</a>' for i, href in enumerate(hrefs)
    )
    return (
        "<html><body>"
        '<dt><a href="https://user.livejournal.com/2020/03/15/">15</a></dt>'
        f'<dd class="viewsubjects">{links}</dd>'
        "</body></html>"
    )


def _parse(*hrefs):
    return lj_archiver.parse_month_page(_month_html(*hrefs), 2020, 3)


# --- parse_month_page: LiveJournal host validation ---------------------------

def test_month_page_rejects_absolute_non_livejournal_link():
    posts = _parse("https://evil.example.com/123.html")
    assert posts == []


def test_month_page_rejects_lookalike_hosts():
    posts = _parse(
        "https://livejournal.com.evil.example.com/123.html",
        "https://evillivejournal.com/124.html",
        "https://notlivejournal.com/125.html",
    )
    assert posts == []


def test_month_page_accepts_subdomain():
    posts = _parse("https://user.livejournal.com/123.html")
    assert [p["url"] for p in posts] == [
        "https://user.livejournal.com/123.html"]


def test_month_page_accepts_apex():
    posts = _parse("https://livejournal.com/123.html")
    assert [p["url"] for p in posts] == [
        "https://livejournal.com/123.html"]


def test_month_page_accepts_relative_link():
    # Relative links resolve against livejournal.com in normalize_url.
    posts = _parse("/123.html")
    assert [p["url"] for p in posts] == [
        "https://livejournal.com/123.html"]


def test_month_page_http_link_upgraded_and_accepted():
    # normalize_url always rewrites the scheme to https.
    posts = _parse("http://user.livejournal.com/123.html")
    assert [p["url"] for p in posts] == [
        "https://user.livejournal.com/123.html"]


def test_month_page_mixed_links_keep_only_livejournal():
    posts = _parse(
        "https://evil.example.com/1.html",
        "https://user.livejournal.com/2.html",
    )
    assert [p["url"] for p in posts] == [
        "https://user.livejournal.com/2.html"]


# --- _chromium_egress_blocked -------------------------------------------------

def _dns_returning(ip):
    def fake(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (ip, port or 443))]
    return fake


def _dns_echo_host(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
             (host, port or 443))]


@pytest.mark.parametrize("url", [
    "http://localhost/admin",
    "http://127.0.0.1/admin",
    "http://192.168.1.1/router",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.64.0.1/",
    "http://[::1]/",
])
def test_egress_blocks_non_global_targets(url, monkeypatch):
    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", _dns_echo_host)
    assert lj_archiver._chromium_egress_blocked(url) is True


def test_egress_blocks_localhost_name_even_if_dns_says_public(
        monkeypatch):
    # conftest fake_dns maps every host to a public IP; a localhost
    # name must still never reach Chromium's resolver as a subresource.
    assert lj_archiver._chromium_egress_blocked(
        "http://localhost/admin") is True


def test_egress_blocks_host_resolving_to_private(monkeypatch):
    monkeypatch.setattr(
        lj_archiver.socket, "getaddrinfo", _dns_returning("10.0.0.5"))
    assert lj_archiver._chromium_egress_blocked(
        "https://internal.example.com/x") is True


def test_egress_blocks_when_any_resolved_ip_is_non_global(monkeypatch):
    def mixed(host, port, *args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "",
             ("93.184.216.34", port or 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "",
             ("192.168.1.1", port or 443)),
        ]
    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", mixed)
    assert lj_archiver._chromium_egress_blocked(
        "https://example.com/x") is True


def test_egress_blocks_on_resolution_failure(monkeypatch):
    def failing(host, port, *args, **kwargs):
        raise socket.gaierror("name resolution failed")
    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", failing)
    assert lj_archiver._chromium_egress_blocked(
        "https://example.com/x") is True


def test_egress_allows_public_host_via_fake_dns():
    # conftest fake_dns: example.com -> 93.184.216.34 (global).
    assert lj_archiver._chromium_egress_blocked(
        "https://example.com/x.png") is False
    assert lj_archiver._chromium_egress_blocked(
        "http://example.com/x.png") is False


@pytest.mark.parametrize("url", [
    "data:image/png;base64,iVBORw0KGgo=",
    "about:blank",
    "blob:https://example.com/550e8400-e29b-41d4-a716-446655440000",
])
def test_egress_allows_local_schemes(url):
    assert lj_archiver._chromium_egress_blocked(url) is False


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ws://example.com/socket",
    "chrome://settings/",
    "",
])
def test_egress_blocks_other_schemes(url):
    assert lj_archiver._chromium_egress_blocked(url) is True


# --- route handler --------------------------------------------------------------

class FakeRoute:
    def __init__(self, abort_raises=False):
        self.aborted = 0
        self.continued = 0
        self._abort_raises = abort_raises

    async def abort(self, *args, **kwargs):
        self.aborted += 1
        if self._abort_raises:
            raise RuntimeError("abort failed")

    async def continue_(self, *args, **kwargs):
        self.continued += 1


class FakeRequest:
    def __init__(self, url):
        self.url = url


def test_handler_aborts_blocked_and_continues_allowed(monkeypatch):
    # 127.0.0.1 is blocked by the IP-literal path before DNS; the
    # public host resolves via this stub.
    monkeypatch.setattr(
        lj_archiver.socket, "getaddrinfo",
        _dns_returning("93.184.216.34"))
    handler = lj_archiver._chromium_egress_route_handler

    blocked = FakeRoute()
    asyncio.run(handler(blocked, FakeRequest("http://127.0.0.1/x")))
    assert (blocked.aborted, blocked.continued) == (1, 0)

    allowed = FakeRoute()
    asyncio.run(handler(allowed, FakeRequest("https://example.com/x")))
    assert (allowed.aborted, allowed.continued) == (0, 1)


def test_handler_never_raises(monkeypatch):
    def exploding_dns(host, port, *args, **kwargs):
        raise RuntimeError("resolver exploded")
    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", exploding_dns)
    handler = lj_archiver._chromium_egress_route_handler

    route = FakeRoute()
    asyncio.run(handler(route, FakeRequest("https://example.com/x")))
    assert route.aborted == 1

    # Even a route whose abort() itself raises must not propagate,
    # and a request without a url attribute aborts instead of raising.
    broken = FakeRoute(abort_raises=True)
    asyncio.run(handler(broken, FakeRequest("https://example.com/x")))
    asyncio.run(handler(broken, object()))


# --- install helper -------------------------------------------------------------

class AsyncRouteContext:
    def __init__(self):
        self.routes = []
        self.websocket_routes = []

    async def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    async def route_web_socket(self, pattern, handler):
        self.websocket_routes.append((pattern, handler))


class SyncRouteContext:
    def __init__(self):
        self.routes = []
        self.websocket_routes = []

    def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    def route_web_socket(self, pattern, handler):
        self.websocket_routes.append((pattern, handler))


class NoRouteContext:
    async def new_page(self):
        raise AssertionError("unused")


class NoWebSocketRouteContext(NoRouteContext):
    async def route(self, pattern, handler):
        raise AssertionError("route must not be called when WS is missing")


def test_install_registers_handler_on_async_context():
    ctx = AsyncRouteContext()
    assert asyncio.run(
        lj_archiver.install_chromium_egress_policy(ctx)) is True
    assert ctx.routes == [
        ("**/*", lj_archiver._chromium_egress_route_handler)]
    assert ctx.websocket_routes == [
        ("**/*", lj_archiver._chromium_egress_websocket_handler)]


def test_install_registers_handler_on_sync_fake_context():
    ctx = SyncRouteContext()
    assert asyncio.run(
        lj_archiver.install_chromium_egress_policy(ctx)) is True
    assert ctx.routes == [
        ("**/*", lj_archiver._chromium_egress_route_handler)]
    assert ctx.websocket_routes == [
        ("**/*", lj_archiver._chromium_egress_websocket_handler)]


def test_install_guards_context_without_route():
    assert asyncio.run(lj_archiver.install_chromium_egress_policy(
        NoRouteContext())) is False


def test_install_guards_context_without_websocket_route():
    assert asyncio.run(lj_archiver.install_chromium_egress_policy(
        NoWebSocketRouteContext())) is False


def test_install_uses_same_handlers_for_both_contexts():
    first, second = AsyncRouteContext(), AsyncRouteContext()
    asyncio.run(lj_archiver.install_chromium_egress_policy(first))
    asyncio.run(lj_archiver.install_chromium_egress_policy(second))
    assert first.routes[0][1] is second.routes[0][1]
    assert first.websocket_routes[0][1] is second.websocket_routes[0][1]


# --- both run() code paths install the policy -----------------------------------

def test_run_normal_path_installs_egress_policy(tmp_path, monkeypatch):
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    installed = []

    async def spy(context):
        installed.append(context)
        return True

    monkeypatch.setattr(
        lj_archiver, "install_chromium_egress_policy", spy)
    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    assert len(installed) == 1


def test_recovery_browser_installs_egress_policy(monkeypatch):
    installed = []

    async def spy(context):
        installed.append(context)
        return True

    monkeypatch.setattr(
        lj_archiver, "install_chromium_egress_policy", spy)

    class FakeContext:
        def __init__(self):
            self.routes = []
            self.websocket_routes = []

        async def route(self, pattern, handler):
            self.routes.append((pattern, handler))

        async def route_web_socket(self, pattern, handler):
            self.websocket_routes.append((pattern, handler))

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

    async def exercise():
        browser = lj_archiver._RecoveryBrowser(headless=True)
        context = await browser.ensure_context()
        await browser.close_all()
        return context

    context = asyncio.run(exercise())
    assert context is not None
    assert len(installed) == 1
    assert installed[0] is context

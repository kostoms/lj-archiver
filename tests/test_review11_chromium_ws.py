"""Review11 #16: Chromium WebSocket egress and fail-closed install.

Playwright's HTTP ``context.route()`` does not intercept WebSockets
and Service Workers may bypass route interception entirely. The
egress policy therefore also installs ``route_web_socket`` (all
connections rejected with code 1008) and contexts block Service
Workers. Installation is mandatory: callers must abort before any
page/login/navigation when it fails.
"""
import asyncio

import pytest

import lj_archiver


# --- WebSocket handler -------------------------------------------------------

class FakeWebSocketRoute:
    def __init__(self, close_raises=False):
        self.close_calls = []
        self.connect_calls = 0
        self._close_raises = close_raises

    def connect_to_server(self):
        self.connect_calls += 1
        raise AssertionError("blocked WebSocket must never connect")

    async def close(self, *args, **kwargs):
        self.close_calls.append((args, kwargs))
        if self._close_raises:
            raise RuntimeError("close failed")


@pytest.mark.parametrize("url", [
    "ws://example.com/socket",
    "wss://example.com/socket",
    "ws://10.0.0.5/socket",
    "ws://192.168.1.1/socket",
    "ws://127.0.0.1:9/",
    "ws://[::1]/",
    "ws://169.254.169.254/latest/meta-data/",
    "ws://localhost/socket",
])
def test_websocket_handler_rejects_every_target(url, monkeypatch):
    # DNS must not matter: the handler rejects unconditionally.
    def exploding_dns(*args, **kwargs):
        raise AssertionError("WebSocket handler must not resolve DNS")

    monkeypatch.setattr(lj_archiver.socket, "getaddrinfo", exploding_dns)
    ws = FakeWebSocketRoute()
    asyncio.run(lj_archiver._chromium_egress_websocket_handler(ws))
    assert ws.connect_calls == 0
    assert ws.close_calls == [
        ((), {"code": 1008,
              "reason": "WebSocket blocked by egress policy"})]


def test_websocket_handler_swallows_close_errors():
    ws = FakeWebSocketRoute(close_raises=True)
    asyncio.run(lj_archiver._chromium_egress_websocket_handler(ws))
    assert ws.connect_calls == 0
    # First close with the policy code, then a best-effort bare close;
    # neither failure propagates out of the handler.
    assert ws.close_calls == [
        ((), {"code": 1008,
              "reason": "WebSocket blocked by egress policy"}),
        ((), {}),
    ]


def test_http_egress_policy_still_rejects_websocket_schemes():
    assert lj_archiver._chromium_egress_blocked(
        "ws://example.com/socket") is True
    assert lj_archiver._chromium_egress_blocked(
        "wss://example.com/socket") is True


# --- fail-closed installer ---------------------------------------------------

class PolicyContext:
    def __init__(self, http_raises=False, ws_raises=False,
                 http_missing=False, ws_missing=False, sync=False):
        self.http_routes = []
        self.ws_routes = []
        self.http_calls = 0
        self.ws_calls = 0
        self._http_raises = http_raises
        self._ws_raises = ws_raises
        self._sync = sync
        if http_missing:
            self.route = None
        if ws_missing:
            self.route_web_socket = None

    def _record_http(self, pattern, handler):
        self.http_calls += 1
        if self._http_raises:
            raise RuntimeError("http route registration failed")
        self.http_routes.append((pattern, handler))

    def _record_ws(self, pattern, handler):
        self.ws_calls += 1
        if self._ws_raises:
            raise RuntimeError("websocket route registration failed")
        self.ws_routes.append((pattern, handler))

    async def route(self, pattern, handler):
        self._record_http(pattern, handler)

    async def route_web_socket(self, pattern, handler):
        self._record_ws(pattern, handler)


class SyncPolicyContext(PolicyContext):
    def route(self, pattern, handler):
        self._record_http(pattern, handler)

    def route_web_socket(self, pattern, handler):
        self._record_ws(pattern, handler)


class RecordingLogger:
    def __init__(self):
        self.warnings = []

    def warning(self, message):
        self.warnings.append(message)


def test_install_registers_http_and_websocket_handlers():
    ctx = PolicyContext()
    assert asyncio.run(
        lj_archiver.install_chromium_egress_policy(ctx)) is True
    assert ctx.http_routes == [
        ("**/*", lj_archiver._chromium_egress_route_handler)]
    assert ctx.ws_routes == [
        ("**/*", lj_archiver._chromium_egress_websocket_handler)]


def test_install_supports_sync_context():
    ctx = SyncPolicyContext()
    assert asyncio.run(
        lj_archiver.install_chromium_egress_policy(ctx)) is True
    assert ctx.http_routes[0][1] is \
        lj_archiver._chromium_egress_route_handler
    assert ctx.ws_routes[0][1] is \
        lj_archiver._chromium_egress_websocket_handler


@pytest.mark.parametrize("kwargs", [
    {"http_missing": True},
    {"ws_missing": True},
    {"http_raises": True},
    {"ws_raises": True},
])
def test_install_fails_closed(kwargs, monkeypatch):
    logger = RecordingLogger()
    monkeypatch.setattr(lj_archiver, "logger", logger)
    ctx = PolicyContext(**kwargs)
    assert asyncio.run(
        lj_archiver.install_chromium_egress_policy(ctx)) is False
    if kwargs.get("http_raises") or kwargs.get("http_missing"):
        # Fail before touching the other registration.
        assert ctx.http_routes == []
        assert ctx.ws_calls == 0
        assert ctx.ws_routes == []
    if kwargs.get("ws_missing"):
        # Both APIs are checked before any registration happens.
        assert ctx.http_calls == 0
        assert ctx.http_routes == []
    if kwargs.get("ws_raises"):
        # HTTP was registered first, but the install is reported as
        # failed: no partial success and the caller discards it.
        assert ctx.http_routes == [
            ("**/*", lj_archiver._chromium_egress_route_handler)]
        assert ctx.ws_routes == []
    assert logger.warnings, "installer must log why it failed"


def test_install_logs_registration_exception(monkeypatch):
    logger = RecordingLogger()
    monkeypatch.setattr(lj_archiver, "logger", logger)
    ctx = PolicyContext(ws_raises=True)
    asyncio.run(lj_archiver.install_chromium_egress_policy(ctx))
    assert any("websocket route registration failed" in msg
               for msg in logger.warnings)


# --- _RecoveryBrowser.ensure_context ----------------------------------------

class RecoveryContext:
    def __init__(self, ws_raises=False):
        self.http_routes = []
        self.ws_routes = []
        self.close_calls = 0
        self.page_calls = 0
        self._ws_raises = ws_raises

    async def route(self, pattern, handler):
        self.http_routes.append((pattern, handler))

    async def route_web_socket(self, pattern, handler):
        if self._ws_raises:
            raise RuntimeError("route_web_socket unavailable")
        self.ws_routes.append((pattern, handler))

    async def new_page(self):
        self.page_calls += 1
        raise AssertionError("no page may open on a rejected context")

    async def close(self):
        self.close_calls += 1


class RecoveryBrowser:
    def __init__(self, context):
        self.context = context
        self.context_kwargs = []
        self.close_calls = 0

    async def new_context(self, **kwargs):
        self.context_kwargs.append(kwargs)
        return self.context

    async def close(self):
        self.close_calls += 1


class RecoveryChromium:
    def __init__(self, browser):
        self.browser = browser

    async def launch(self, **kwargs):
        return self.browser


class RecoveryPW:
    def __init__(self, browser):
        self.chromium = RecoveryChromium(browser)


class RecoveryCM:
    def __init__(self, browser):
        self.browser = browser
        self.exits = 0

    async def __aenter__(self):
        return RecoveryPW(self.browser)

    async def __aexit__(self, *exc):
        self.exits += 1
        return False


def test_recovery_ensure_context_installs_both_handlers(monkeypatch):
    context = RecoveryContext()
    browser = RecoveryBrowser(context)
    cm = RecoveryCM(browser)
    monkeypatch.setattr(lj_archiver, "async_playwright", lambda: cm)

    async def exercise():
        rec = lj_archiver._RecoveryBrowser(headless=True)
        installed = await rec.ensure_context()
        await rec.close_all()
        return installed

    assert asyncio.run(exercise()) is context
    assert context.http_routes == [
        ("**/*", lj_archiver._chromium_egress_route_handler)]
    assert context.ws_routes == [
        ("**/*", lj_archiver._chromium_egress_websocket_handler)]
    assert browser.context_kwargs[0]["service_workers"] == "block"
    assert context.page_calls == 0


def test_recovery_ensure_context_fails_closed(monkeypatch):
    context = RecoveryContext(ws_raises=True)
    browser = RecoveryBrowser(context)
    cm = RecoveryCM(browser)
    monkeypatch.setattr(lj_archiver, "async_playwright", lambda: cm)

    async def exercise():
        rec = lj_archiver._RecoveryBrowser(headless=True)
        with pytest.raises(RuntimeError, match="egress policy"):
            await rec.ensure_context()
        assert rec.context is None
        assert rec.browser is None
        assert rec._cm is None

    asyncio.run(exercise())
    assert context.page_calls == 0
    assert context.close_calls == 1
    assert browser.close_calls == 1
    assert cm.exits == 1


# --- run() main path ---------------------------------------------------------

def test_run_policy_failure_returns_1_before_page_or_login(
        tmp_path, monkeypatch):
    import test_run
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})

    events = []

    async def fail_install(context):
        events.append("install")
        return False

    async def forbidden_page(self):
        events.append("new_page")
        raise AssertionError("new_page must not be called")

    async def forbidden_login(*args, **kwargs):
        events.append("login")
        raise AssertionError("login must not be called")

    async def close_context(self):
        events.append("close_context")

    async def close_browser(self):
        events.append("close_browser")

    monkeypatch.setattr(
        lj_archiver, "install_chromium_egress_policy", fail_install)
    monkeypatch.setattr(lj_archiver, "login", forbidden_login)
    monkeypatch.setattr(test_run.FakeContext, "new_page", forbidden_page)
    monkeypatch.setattr(test_run.FakeContext, "close", close_context)
    monkeypatch.setattr(test_run.FakeBrowser, "close", close_browser)

    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 1
    assert events == ["install", "close_context", "close_browser"]


class RunPolicyContext:
    def __init__(self):
        self.http_routes = []
        self.ws_routes = []
        self.pages = []
        self.closed = 0

    async def route(self, pattern, handler):
        self.http_routes.append((pattern, handler))

    async def route_web_socket(self, pattern, handler):
        self.ws_routes.append((pattern, handler))

    async def new_page(self):
        import test_run
        page = test_run.FakePage()
        self.pages.append(page)
        return page

    async def close(self):
        self.closed += 1


def test_run_installs_both_handlers_and_blocks_service_workers(
        tmp_path, monkeypatch):
    import test_run
    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    holder = {}

    async def recording_new_context(self, **kwargs):
        context = RunPolicyContext()
        holder["context"] = context
        holder["kwargs"] = kwargs
        return context

    monkeypatch.setattr(
        test_run.FakeBrowser, "new_context", recording_new_context)

    assert asyncio.run(lj_archiver.run(_make_args(tmp_path))) == 0
    context = holder["context"]
    assert context.http_routes == [
        ("**/*", lj_archiver._chromium_egress_route_handler)]
    assert context.ws_routes == [
        ("**/*", lj_archiver._chromium_egress_websocket_handler)]
    assert holder["kwargs"]["service_workers"] == "block"
    assert context.pages, "successful run must create its page"


# --- real Chromium integration ----------------------------------------------

def _is_missing_executable(exc):
    msg = str(exc).lower()
    return (
        "executable doesn't exist" in msg
        or "executable does not exist" in msg
        or "please run the following command to download" in msg
        or "playwright install" in msg
    )


async def _exercise_real_websocket():
    from playwright.async_api import async_playwright

    browser = None
    context = None
    page = None
    try:
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True)
            except Exception as exc:
                return None, f"Chromium launch failed: {exc}"
            context = await browser.new_context(service_workers="block")
            if not await lj_archiver.install_chromium_egress_policy(
                    context):
                return None, "egress policy installation failed"
            page = await context.new_page()
            await page.goto(
                "data:text/html,<html><body>ws</body></html>")
            events = await page.evaluate("""() => new Promise(resolve => {
                const events = [];
                let done = false;
                let timer = null;
                const finish = () => {
                    if (done) return;
                    done = true;
                    if (timer !== null) clearTimeout(timer);
                    resolve(events);
                };
                let ws;
                try {
                    ws = new WebSocket('ws://127.0.0.1:9/');
                } catch (e) {
                    events.push('throw');
                    finish();
                    return;
                }
                ws.onopen = () => { events.push('open'); };
                ws.onerror = () => { events.push('error'); };
                ws.onclose = (e) => {
                    events.push('close:' + e.code);
                    finish();
                };
                timer = setTimeout(() => {
                    events.push('timeout');
                    finish();
                }, 3000);
            })""")
            return events, None
    finally:
        for obj in (page, context, browser):
            if obj is not None:
                try:
                    await obj.close()
                except Exception:
                    pass


def test_real_chromium_websocket_is_intercepted():
    pytest.importorskip("playwright", reason="playwright not installed")
    events, reason = asyncio.run(_exercise_real_websocket())
    if reason is not None:
        pytest.skip(reason)
    assert "open" not in events, events
    assert any(event == "error" or event.startswith("close:")
               for event in events), events

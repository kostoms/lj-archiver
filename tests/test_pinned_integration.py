"""Integration tests for pinned image downloads over real loopback TLS.

Unlike the fake-pool unit tests, these drive the real urllib3
stack: a local TLS server (certificate for example.test) and a
local HTTP CONNECT proxy that records the exact CONNECT target.
Skipped when openssl is unavailable. The SSRF validator is
monkeypatched to return 127.0.0.1 (validation itself is covered
by unit tests); everything downstream — TCP to the pinned IP,
TLS SNI/verification, CONNECT tunneling, Host header — is real.
"""
import shutil
import socket
import ssl
import subprocess
import threading

import pytest
import requests

import lj_archiver

_REAL_CREATE_CONNECTION = socket.create_connection
_REAL_CONNECT = socket.socket.connect
_REAL_GETADDRINFO = socket.getaddrinfo

pytestmark = pytest.mark.skipif(
    shutil.which("openssl") is None, reason="openssl CLI required")


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    work = tmp_path_factory.mktemp("pinned-tls-certs")
    ca, key, crt = work / "ca.pem", work / "server.key", work / "server.crt"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048",
         "-keyout", str(work / "ca.key"), "-out", str(ca),
         "-days", "2", "-nodes", "-subj", "/CN=TestCA",
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
        check=True, capture_output=True)
    subprocess.run(
        ["openssl", "req", "-newkey", "rsa:2048", "-keyout", str(key),
         "-out", str(work / "srv.csr"), "-nodes",
         "-subj", "/CN=example.test"],
        check=True, capture_output=True)
    ext = work / "san.ext"
    ext.write_text("subjectAltName=DNS:example.test\n")
    subprocess.run(
        ["openssl", "x509", "-req", "-in", str(work / "srv.csr"),
         "-CA", str(ca), "-CAkey", str(work / "ca.key"),
         "-CAcreateserial", "-out", str(crt), "-days", "2",
         "-extfile", str(ext)],
        check=True, capture_output=True)
    return ca, crt, key


def _forward(a, b):
    try:
        while True:
            data = a.recv(16384)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass


class _TlsServer:
    def __init__(self, crt, key):
        self.seen = {"sni": None, "host": None}
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(crt), str(key))

        def _sni(sslobj, server_name, _ctx):
            self.seen["sni"] = server_name

        ctx.sni_callback = _sni
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._ctx = ctx
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self.sock.settimeout(30)
        while True:
            try:
                raw, _ = self.sock.accept()
            except (socket.timeout, OSError):
                return
            try:
                conn = self._ctx.wrap_socket(raw, server_side=True)
                req = b""
                while b"\r\n\r\n" not in req:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    req += chunk
                for line in req.decode("latin1").splitlines():
                    if line.lower().startswith("host:"):
                        self.seen["host"] = line.split(":", 1)[1].strip()
                body = b"HELLO-TLS"
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n" + body)
                conn.close()
            except Exception:
                pass


class _ConnectProxy:
    def __init__(self):
        self.seen = {"connect_line": None}
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self.sock.settimeout(30)
        while True:
            try:
                client, _ = self.sock.accept()
            except (socket.timeout, OSError):
                return
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = client.recv(4096)
                if not chunk:
                    break
                buf += chunk
            first = buf.split(b"\r\n", 1)[0].decode("latin1")
            self.seen["connect_line"] = first
            parts = first.split()
            host, _, port_s = parts[1].rpartition(":")
            upstream = socket.create_connection((host, int(port_s)))
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            threading.Thread(target=_forward, args=(client, upstream),
                             daemon=True).start()
            threading.Thread(target=_forward, args=(upstream, client),
                             daemon=True).start()


@pytest.fixture
def loopback_ok(monkeypatch):
    # conftest blocks sockets globally; this integration test is
    # loopback-only by construction (servers bound to 127.0.0.1).
    monkeypatch.setattr(socket, "create_connection",
                        _REAL_CREATE_CONNECTION)
    monkeypatch.setattr(socket.socket, "connect", _REAL_CONNECT)
    # conftest fake_dns resolves every host to a public IP; the
    # real resolver is needed for loopback literals here.
    monkeypatch.setattr(socket, "getaddrinfo", _REAL_GETADDRINFO)
    monkeypatch.setattr(
        lj_archiver, "_validate_image_url", lambda url: ["127.0.0.1"])
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)


def _trust_test_ca(monkeypatch, ca_path):
    """Real urllib3 pools/manager, with the test CA injected as trust
    anchor (production code passes no ca_certs -> certifi bundle)."""
    real_pool = lj_archiver.urllib3.HTTPSConnectionPool
    real_manager = lj_archiver.urllib3.ProxyManager

    class _Pool(real_pool):
        def __init__(self, *a, **kw):
            kw.setdefault("ca_certs", str(ca_path))
            super().__init__(*a, **kw)

    class _Manager(real_manager):
        def __init__(self, *a, **kw):
            kw.setdefault("ca_certs", str(ca_path))
            super().__init__(*a, **kw)

    monkeypatch.setattr(lj_archiver.urllib3, "HTTPSConnectionPool", _Pool)
    monkeypatch.setattr(lj_archiver.urllib3, "ProxyManager", _Manager)


def test_integration_direct_pinned_tls(loopback_ok, monkeypatch, certs):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "direct")
    _trust_test_ca(monkeypatch, certs[0])
    server = _TlsServer(certs[1], certs[2])
    status, _headers, data = lj_archiver._http_get_image_pinned(
        f"https://example.test:{server.port}/img.jpg")
    assert status == 200
    assert data == b"HELLO-TLS"
    assert server.seen["sni"] == "example.test"
    assert server.seen["host"] == f"example.test:{server.port}"


def test_integration_wrong_hostname_cert_rejected(loopback_ok,
                                                  monkeypatch, certs):
    monkeypatch.setenv("LJ_IMAGE_PROXY", "direct")
    _trust_test_ca(monkeypatch, certs[0])
    server = _TlsServer(certs[1], certs[2])
    with pytest.raises(requests.ConnectionError):
        lj_archiver._pinned_fetch_once(
            f"https://other.test:{server.port}/img.jpg",
            ["127.0.0.1"], None)


def test_integration_pinned_connect_proxy(loopback_ok, monkeypatch, certs):
    _trust_test_ca(monkeypatch, certs[0])
    server = _TlsServer(certs[1], certs[2])
    proxy = _ConnectProxy()
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.port}")
    monkeypatch.setenv("LJ_IMAGE_PROXY", "auto")
    status, _headers, data = lj_archiver._http_get_image_pinned(
        f"https://example.test:{server.port}/img.jpg")
    assert status == 200
    assert data == b"HELLO-TLS"
    # The proxy was asked to CONNECT to the validated IP literal,
    # never to the origin hostname.
    assert proxy.seen["connect_line"].startswith(
        f"CONNECT 127.0.0.1:{server.port} HTTP/1.")
    assert server.seen["sni"] == "example.test"
    assert server.seen["host"] == f"example.test:{server.port}"

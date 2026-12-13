import asyncio
from pathlib import Path

import lj_archiver

URL = "https://u.livejournal.com/2020/01/01/1.html"
POST_INFO = {
    "url": URL,
    "date": "2020-01-01",
    "time": "10:00",
    "title": "T",
}
POST_HTML = '<html><body><div class="entry-text">Мой пост</div></body></html>'


def parse_warc_records(data: bytes):
    """Split a WARC file into (headers, body) records, checking Content-Length."""
    assert data.startswith(b"WARC/1.0\r\n")
    parts = data.split(b"WARC/1.0\r\n")
    assert parts[0] == b""
    records = []
    for part in parts[1:]:
        header_bytes, sep, rest = part.partition(b"\r\n\r\n")
        assert sep == b"\r\n\r\n"
        headers = {}
        for line in header_bytes.decode("utf-8").split("\r\n"):
            key, _, value = line.partition(":")
            headers[key.strip()] = value.strip()
        content_length = int(headers["Content-Length"])
        # The writer appends a \r\n\r\n record separator after each body.
        assert rest[content_length:content_length + 4] == b"\r\n\r\n"
        body = rest[:content_length]
        assert len(body) == content_length
        records.append((headers, body))
    return records


def test_write_warc(tmp_path):
    html = "<p>Мой пост</p>"
    path = tmp_path / "x.warc"

    lj_archiver.write_warc(path, URL, html, "2020-01-01T10:00:00Z")

    data = path.read_bytes()
    assert data.startswith(b"WARC/1.0")
    assert b"WARC-Type: warcinfo" in data
    assert b"WARC-Type: response" in data
    assert URL.encode("utf-8") in data
    assert b"WARC-Date: 2020-01-01T10:00:00Z" in data
    assert html.encode("utf-8") in data

    records = parse_warc_records(data)
    assert len(records) == 2
    (info_headers, info_body), (resp_headers, resp_body) = records
    assert info_headers["WARC-Type"] == "warcinfo"
    assert info_headers["Content-Type"] == "application/warc-fields"
    assert info_headers["WARC-Date"] == "2020-01-01T10:00:00Z"
    assert info_body == b"software: lj-archiver\r\n"

    assert resp_headers["WARC-Type"] == "response"
    assert resp_headers["WARC-Target-URI"] == URL
    assert resp_headers["WARC-Date"] == "2020-01-01T10:00:00Z"
    assert resp_headers["Content-Type"] == "application/http;msgtype=response"

    # Each record has its own UUID record ID.
    assert info_headers["WARC-Record-ID"] != resp_headers["WARC-Record-ID"]
    for headers, _body in records:
        assert headers["WARC-Record-ID"].startswith("<urn:uuid:")
        assert headers["WARC-Record-ID"].endswith(">")

    # Response body is a minimal HTTP response wrapping the html bytes.
    http_header, sep, http_body = resp_body.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n"
    assert http_header.startswith(b"HTTP/1.1 200 OK\r\n")
    http_headers = {}
    for line in http_header.decode("utf-8").split("\r\n")[1:]:
        key, _, value = line.partition(":")
        http_headers[key.strip()] = value.strip()
    assert http_headers["Content-Type"] == "text/html; charset=utf-8"
    assert int(http_headers["Content-Length"]) == len(http_body)
    assert http_body == html.encode("utf-8")


class FakePage:
    def __init__(self, html=POST_HTML):
        self._html = html
        self.goto_calls = 0
        self.closed = False

    async def goto(self, url, **kwargs):
        self.goto_calls += 1
        self.url = url

    async def content(self):
        return self._html

    async def wait_for_timeout(self, timeout):
        return None

    async def close(self):
        self.closed = True


class FakeContext:
    async def new_page(self):
        return FakePage()


class StubPBar:
    def set_description(self, *args, **kwargs):
        pass


FIXED_CAPTURE_TIME = "2026-01-02T03:04:05Z"


def test_archive_post_writes_real_warc_and_dedupes(tmp_path, monkeypatch):
    # Freeze capture time so the WARC-Date assertion cannot flake
    # around UTC midnight (real now could roll over between writing
    # the WARC file and reading the date back in the test).
    monkeypatch.setattr(lj_archiver, "_utc_now_iso", lambda: FIXED_CAPTURE_TIME)
    cp = lj_archiver._empty_checkpoint()

    def run():
        return asyncio.run(
            lj_archiver.archive_post(
                FakeContext(),
                dict(POST_INFO),
                tmp_path,
                cp,
                pdf=False,
                md=False,
                epub=False,
                warc=True,
                pdfa=False,
                read_only=False,
                pbar=StubPBar(),
            )
        )

    assert lj_archiver._post_fully_archived(run())

    warc_files = list(tmp_path.rglob("*.warc"))
    assert len(warc_files) == 1
    data = warc_files[0].read_bytes()
    assert data.startswith(b"WARC/1.0")
    assert b"WARC-Type: warcinfo" in data
    assert b"WARC-Type: response" in data
    # WARC-Date is the (frozen) capture time, not the 2020 post date (#17).
    assert data.count(f"WARC-Date: {FIXED_CAPTURE_TIME}".encode("utf-8")) == 2
    assert b"WARC-Date: 2020-01-01T10:00:00Z" not in data
    assert POST_HTML.encode("utf-8") in data
    assert cp["warc_done"] == [URL]

    records = parse_warc_records(data)
    assert len(records) == 2

    # Second run must not duplicate warc_done.
    assert lj_archiver._post_fully_archived(run())
    assert cp["warc_done"] == [URL]

import logging
import os
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Pin every LJ_* import-time var to its documented default BEFORE
# importing lj_archiver. load_dotenv() at import uses override=False,
# so these pre-set values win over the real .env and tests stay
# independent of the developer's environment.
for _key, _value in {
    "LJ_ARCHIVE_DIR": "archive",
    "LJ_START_YEAR": "2000",
    "LJ_END_YEAR": "2100",
    "LJ_PAGE_TIMEOUT": "30",
    "LJ_PAGE_PAUSE": "1.5",
    "LJ_SCROLL_PAUSE": "0.8",
    "LJ_RENDER_PAUSE": "2.0",
    "LJ_RATE_LIMIT": "2.0",
    "LJ_ENABLE_PDF": "1",
    "LJ_ENABLE_MD": "1",
    "LJ_ENABLE_EPUB": "0",
    "LJ_ENABLE_WARC": "0",
    "LJ_ENABLE_PDF_A": "0",
    "LJ_READ_ONLY": "0",
    "LJ_HEADLESS": "1",
    "LJ_VERBOSE": "0",
    "LJ_MAX_RETRIES": "3",
    "LJ_RETRY_DELAY": "5.0",
    "LJ_IMAGE_PROXY": "auto",
    "LJ_REFRESH_MONTHS": "2",
    "LJ_RESCAN": "",
    "LJ_REFRESH_POSTS_DAYS": "0",
    "LJ_REFRESH_POSTS_ALL": "0",
    "LJ_STORAGE_STATE": "",
}.items():
    os.environ[_key] = _value

import lj_archiver


@pytest.fixture(autouse=True)
def lj_logger(monkeypatch):
    logger = logging.getLogger("lj_archiver")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    monkeypatch.setattr(lj_archiver, "logger", logger, raising=False)
    return logger


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """Deterministic public DNS: image URL validation must never
    depend on the test machine's real resolver/network. Tests that
    exercise IP blocking override getaddrinfo themselves."""

    def _fake(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 ("93.184.216.34", port or 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError("network in tests")

    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket.socket, "connect", _blocked)

import logging
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
def no_network(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError("network in tests")

    monkeypatch.setattr(socket, "create_connection", _blocked)

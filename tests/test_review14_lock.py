"""Review14 #35: universal lock selects a Python-3.9-compatible webencodings."""

from pathlib import Path

LOCK = (Path(__file__).resolve().parent.parent
        / "requirements.lock.txt").read_text(encoding="utf-8")


def test_webencodings_has_python39_marker():
    assert "webencodings==0.5.1 ; python_full_version < '3.10'" in LOCK
    assert "webencodings==0.6.1 ; python_full_version >= '3.10'" in LOCK
    assert "tinycss2==1.4.0" in LOCK

import pytest

from lj_archiver import normalize_url, sanitize_filename


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", "untitled"),
        ("   \t\n  ", "untitled"),
        ("  a/b:c  ", "a_b_c"),
        ("...a...", "a"),
        ("Мой пост", "Мой_пост"),
        ("a b", "a_b"),
    ],
)
def test_sanitize_filename(raw, expected):
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_long_title_truncated():
    result = sanitize_filename("a" * 150)
    assert len(result) <= 100
    assert result == "a" * 100


def test_sanitize_filename_byte_cap_ascii_unchanged():
    # (a) 100-char cap still applies; 100 ASCII bytes <= 200-byte cap.
    result = sanitize_filename("a" * 150)
    assert len(result) == 100
    assert len(result.encode("utf-8")) == 100


def test_sanitize_filename_byte_cap_emoji():
    # (b) 4-byte chars: both char and byte caps must hold, non-empty.
    result = sanitize_filename("😀" * 100)
    assert result
    assert len(result) <= 100
    assert len(result.encode("utf-8")) <= 200


def test_sanitize_filename_byte_cap_cyrillic():
    # (c) 2-byte Cyrillic: byte length must be <= 200.
    result = sanitize_filename("п" * 100)
    assert result
    assert len(result.encode("utf-8")) <= 200


def test_normalize_url_strips_query_and_upgrades_https():
    assert (
        normalize_url("http://x.livejournal.com/1.html?a=1")
        == "https://x.livejournal.com/1.html"
    )


def test_normalize_url_relative_path_uses_livejournal_base():
    assert (
        normalize_url("/users/bob/123.html")
        == "https://livejournal.com/users/bob/123.html"
    )


def test_normalize_url_protocol_relative():
    assert (
        normalize_url("//bob.livejournal.com/1.html")
        == "https://bob.livejournal.com/1.html"
    )


def test_normalize_url_strips_trailing_slash_keeps_path():
    assert (
        normalize_url("http://x.livejournal.com/1.html/")
        == "https://x.livejournal.com/1.html"
    )
    assert (
        normalize_url("https://x.livejournal.com/some/path/")
        == "https://x.livejournal.com/some/path"
    )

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


def test_normalize_url_strips_query_and_upgrades_https():
    assert (
        normalize_url("http://x.livejournal.com/1.html?a=1")
        == "https://x.livejournal.com/1.html"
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

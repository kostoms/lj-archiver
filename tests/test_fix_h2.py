"""Fix group H2 (review 8.1/8.2#4): historical failed months become
due again after backoff; post_id in calendar posts and canonical
post identity across legacy/new forms.
"""
import datetime

from lj_archiver import (
    _empty_checkpoint,
    known_posts_in_range,
    merge_month_posts,
    month_keys_due,
    normalize_url,
    parse_month_page,
    post_identity_key,
)

TODAY = datetime.date(2026, 6, 15)
URL = "https://alice.livejournal.com/2024/01/15/123456.html"


# --- 8.1 P2: historical failed month retry --------------------------------

def _hist_cp(next_retry_at="2026-06-14T00:00:00Z", with_success=True,
             success_at="2020-04-01T00:00:00Z",
             attempt_at="2026-06-14T10:00:00Z", include_retry=True):
    attempt = {"status": "failed", "attempts": 1,
               "last_try": attempt_at, "error": "HTTP 500"}
    if include_retry:
        attempt["next_retry_at"] = next_retry_at
    cp = _empty_checkpoint()
    cp["months"]["2020-03"] = {
        "known_posts": {},
        "last_success": ({"fetched_at": success_at, "observed_count": 3}
                         if with_success else None),
        "last_attempt": attempt,
    }
    return cp


def test_historical_failed_month_due_after_retry_past():
    cp = _hist_cp()
    due = month_keys_due(cp, 2020, 2020, TODAY, refresh_months=2)
    assert "2020-03" in due


def test_historical_failed_month_not_due_before_retry():
    cp = _hist_cp(next_retry_at="2026-06-15T10:00:00Z")
    due = month_keys_due(cp, 2020, 2020, TODAY, refresh_months=2)
    assert "2020-03" not in due


def test_historical_failed_month_future_backoff_rescan_overrides():
    cp = _hist_cp(next_retry_at="2026-06-15T10:00:00Z")
    due = month_keys_due(cp, 2020, 2020, TODAY, refresh_months=2,
                         rescan="all")
    assert "2020-03" in due


def test_historical_failed_before_success_not_retry_due():
    cp = _hist_cp(next_retry_at="2026-06-02T00:00:00Z",
                  success_at="2026-06-10T00:00:00Z",
                  attempt_at="2026-06-01T00:00:00Z")
    due = month_keys_due(cp, 2020, 2020, TODAY, refresh_months=2)
    assert "2020-03" not in due


def test_historical_failed_missing_next_retry_is_due():
    cp = _hist_cp(include_retry=False)
    due = month_keys_due(cp, 2020, 2020, TODAY, refresh_months=2)
    assert "2020-03" in due


def test_historical_failed_unparseable_next_retry_is_due():
    cp = _hist_cp(next_retry_at="not-a-date")
    due = month_keys_due(cp, 2020, 2020, TODAY, refresh_months=2)
    assert "2020-03" in due


def test_no_success_failed_future_retry_not_due():
    cp = _hist_cp(next_retry_at="2026-06-15T10:00:00Z",
                  with_success=False)
    due = month_keys_due(cp, 2020, 2020, TODAY, refresh_months=2)
    assert "2020-03" not in due


def test_window_failed_month_still_gated_by_backoff():
    cp = _empty_checkpoint()
    cp["months"]["2026-06"] = {
        "known_posts": {},
        "last_success": {"fetched_at": "2026-06-01T00:00:00Z",
                         "observed_count": 0},
        "last_attempt": {"status": "failed", "attempts": 1,
                         "last_try": "2026-06-15T10:00:00Z",
                         "error": "boom",
                         "next_retry_at": "2026-06-15T10:00:05Z"},
    }
    due = month_keys_due(cp, 2026, 2026, TODAY, refresh_months=2)
    assert "2026-06" not in due
    later = datetime.datetime(2026, 6, 15, 10, 0, 6,
                              tzinfo=datetime.timezone.utc)
    assert "2026-06" in month_keys_due(
        cp, 2026, 2026, later, refresh_months=2)


# --- 8.2#4: post_id in parse_month_page ------------------------------------

def test_parse_month_page_yields_post_id():
    html = """
    <html><body>
    <dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
    <dd class="viewsubjects">09:05:
    <a href="https://example.livejournal.com/2020/03/15/123456.html">Hi</a></dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["post_id"] == "123456"


def test_parse_month_page_id_less_post_id_empty():
    html = """
    <html><body>
    <dt><a href="https://example.livejournal.com/2020/03/15/">15</a></dt>
    <dd class="viewsubjects">09:05:
    <a href="https://example.livejournal.com/2020/03/15/abc.html">Hi</a></dd>
    </body></html>
    """
    posts = parse_month_page(html, 2020, 3)
    assert len(posts) == 1
    assert posts[0]["post_id"] == ""


# --- 8.2#4: post_identity_key matrix ----------------------------------------

def test_post_identity_key_matrix():
    assert post_identity_key(
        {"post_id": "123", "url": "https://e.com/x/999.html"}) == "123"
    assert post_identity_key(
        {"post_id": "", "url": "https://e.com/a/1.html/"}) == "1"
    assert post_identity_key(
        {"url": "https://e.com/a/1.html"}) == "1"
    assert post_identity_key(
        {"post_id": "", "url": "https://e.com/about"}) == \
        "https://e.com/about"
    assert post_identity_key(
        {"url": "https://e.com/about"}) == normalize_url(
            "https://e.com/about")


def test_post_identity_key_legacy_url_as_post_id():
    legacy = {"post_id": "https://e.com/a/1.html",
              "url": "https://e.com/a/1.html"}
    assert post_identity_key(legacy) == "1"


# --- 8.2#4: merge consolidation across forms --------------------------------

def _legacy_cp(stored_post):
    cp = _empty_checkpoint()
    cp["months"]["2024-01"] = {
        "known_posts": {normalize_url(URL): stored_post},
        "last_success": {"fetched_at": "2024-02-01T00:00:00Z",
                         "observed_count": 1},
        "last_attempt": {"status": "ok", "attempts": 0,
                         "last_try": "2024-02-01T00:00:00Z", "error": ""},
    }
    return cp


def test_merge_legacy_url_keyed_entry_consolidates():
    legacy = {"url": URL, "date": "2024-01-15", "time": "10:00",
              "title": "old", "first_seen": "2024-02-01T00:00:00Z",
              "last_seen": "2024-02-01T00:00:00Z"}
    cp = _legacy_cp(legacy)
    observed = {"url": URL, "date": "2024-01-15", "time": "10:00",
                "title": "new", "post_id": "123456"}
    added = merge_month_posts(cp, "2024-01", [observed],
                              "2026-01-01T00:00:00Z")
    assert added == 0
    known = cp["months"]["2024-01"]["known_posts"]
    assert list(known) == ["123456"]
    assert known["123456"]["first_seen"] == "2024-02-01T00:00:00Z"
    assert known["123456"]["last_seen"] == "2026-01-01T00:00:00Z"
    assert known["123456"]["title"] == "new"
    assert known["123456"]["post_id"] == "123456"


def test_merge_legacy_url_as_post_id_entry_consolidates():
    legacy = {"url": URL, "date": "2024-01-15", "time": "10:00",
              "title": "old", "post_id": URL,
              "first_seen": "2024-02-01T00:00:00Z",
              "last_seen": "2024-02-01T00:00:00Z"}
    cp = _legacy_cp(legacy)
    observed = {"url": URL, "date": "2024-01-15", "time": "10:00",
                "title": "new", "post_id": "123456"}
    added = merge_month_posts(cp, "2024-01", [observed],
                              "2026-01-01T00:00:00Z")
    assert added == 0
    known = cp["months"]["2024-01"]["known_posts"]
    assert list(known) == ["123456"]
    assert known["123456"]["first_seen"] == "2024-02-01T00:00:00Z"


# --- 8.2#4: known_posts_in_range dedup across forms --------------------------

def test_known_posts_in_range_mixed_forms_dedup():
    cp = _empty_checkpoint()
    cp["months"]["2024-01"] = {"known_posts": {normalize_url(URL): {
        "url": URL, "date": "2024-01-15", "time": "10:00",
        "title": "old", "last_seen": "2024-02-01T00:00:00Z"}}}
    cp["months"]["2024-02"] = {"known_posts": {"123456": {
        "url": URL, "date": "2024-01-15", "time": "10:00",
        "title": "new", "post_id": "123456",
        "last_seen": "2024-03-01T00:00:00Z"}}}
    result = known_posts_in_range(cp, 2024, 2024)
    assert len(result) == 1
    assert result[0]["title"] == "new"

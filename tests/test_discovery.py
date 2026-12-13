"""F1b: fault-tolerant month-ledger discovery (collect_due_months)."""
import asyncio
import json
from datetime import date

import lj_archiver
from lj_archiver import (
    _empty_checkpoint,
    collect_due_months,
    merge_month_posts,
    month_keys_due,
)
from test_collect_posts import RoutingPage, _one_post_html

BASE = "https://example.livejournal.com"
USER = "alice"
TODAY = date(2026, 6, 15)
OLD = "2020-01-01T00:00:00+00:00"


def _seed_success(cp, keys, posts_by_key=None):
    posts_by_key = posts_by_key or {}
    for key in keys:
        merge_month_posts(cp, key, posts_by_key.get(key, []), OLD)


def _two_posts_june_html():
    return """
    <html><body>
    <dt><a href="https://example.livejournal.com/2026/06/15/">15</a></dt>
    <dd class="viewsubjects">09:05:
    <a href="https://example.livejournal.com/2026/06/15/1.html">One</a>
    10:05:
    <a href="https://example.livejournal.com/2026/06/16/2.html">Two</a>
    </dd>
    </body></html>
    """


def test_t1_new_post_in_current_month_discovered_next_run(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    page1 = RoutingPage({(2026, 6): _one_post_html(2026, 6)})
    posts = asyncio.run(collect_due_months(
        page1, BASE, cp, tmp_path, USER, 2026, 2026, today=TODAY))
    assert len(posts) == 1

    # Calendar v2: a new post appears in the current month. The
    # current month is always within the refresh window, so run B
    # (same today) discovers it without rescanning older months.
    page2 = RoutingPage({(2026, 6): _two_posts_june_html()})
    posts2 = asyncio.run(collect_due_months(
        page2, BASE, cp, tmp_path, USER, 2026, 2026, today=TODAY))
    assert len(posts2) == 2
    visited2 = {
        (int(u.split("/")[-3]), int(u.split("/")[-2]))
        for u in page2.goto_calls
    }
    assert (2026, 6) in visited2
    assert (2026, 1) not in visited2


def test_t2_failed_month_keeps_100_known_and_others_merge(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    known = [
        {
            "url": (
                "https://example.livejournal.com/2024/01/"
                f"{(i % 28) + 1:02d}/{i}.html"
            ),
            "date": f"2024-01-{(i % 28) + 1:02d}",
            "time": "10:00",
            "title": f"old {i}",
        }
        for i in range(1, 101)
    ]
    merge_month_posts(cp, "2024-01", known, "2024-02-01T00:00:00+00:00")
    # LJ post IDs are unique per journal: Feb/Mar posts must not reuse
    # January's IDs 1..100 (renumbered to 101/102).
    html = {
        (2024, 2): _one_post_html(2024, 2).replace("/1.html", "/101.html"),
        (2024, 3): _one_post_html(2024, 3).replace("/1.html", "/102.html"),
    }
    page = RoutingPage(html, failing_months={(2024, 1)})
    posts = asyncio.run(collect_due_months(
        page, BASE, cp, tmp_path, USER, 2024, 2024,
        today=TODAY, refresh_months=0, rescan="2024"))
    urls = {p["url"] for p in posts}
    # No raise; all 100 previously known posts retained.
    assert {p["url"] for p in known} <= urls
    month = cp["months"]["2024-01"]
    assert len(month["known_posts"]) == 100
    assert month["last_attempt"]["status"] == "failed"
    assert month["last_attempt"]["attempts"] >= 1
    jan_calls = [u for u in page.goto_calls if "/2024/01/" in u]
    assert len(jan_calls) == lj_archiver.MAX_RETRIES
    # Other due months were still collected and merged.
    assert "https://example.livejournal.com/2024/02/15/101.html" in urls
    assert "https://example.livejournal.com/2024/03/15/102.html" in urls


def test_t3_checkpoint_saved_after_every_due_month(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    saves = {"n": 0}
    real_save = lj_archiver.save_checkpoint

    def counting_save(base_dir, checkpoint):
        saves["n"] += 1
        return real_save(base_dir, checkpoint)

    monkeypatch.setattr(lj_archiver, "save_checkpoint", counting_save)

    cp = _empty_checkpoint()
    due = month_keys_due(cp, 2026, 2026, TODAY, 2, None)
    assert due  # sanity: empty ledger -> Jan..Jun due
    asyncio.run(collect_due_months(
        RoutingPage(), BASE, cp, tmp_path, USER, 2026, 2026,
        today=TODAY))
    assert saves["n"] == len(due)

    saves["n"] = 0
    cp2 = _empty_checkpoint()
    asyncio.run(collect_due_months(
        RoutingPage(), BASE, cp2, tmp_path, USER, 2026, 2026,
        today=TODAY, save=False))
    assert saves["n"] == 0


def test_t4_t6_months_outside_window_not_fetched(tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    _seed_success(cp, [f"2026-{m:02d}" for m in range(1, 7)])
    # Fetched Jan-Mar pages would contain posts; they must not be
    # visited (outside window), incl. the empty successful January.
    html = {(2026, m): _one_post_html(2026, m) for m in (1, 2, 3)}
    page = RoutingPage(html)
    posts = asyncio.run(collect_due_months(
        page, BASE, cp, tmp_path, USER, 2026, 2026, today=TODAY,
        refresh_months=2))
    visited = {
        (int(u.split("/")[-3]), int(u.split("/")[-2]))
        for u in page.goto_calls
    }
    assert visited == {(2026, 4), (2026, 5), (2026, 6)}
    assert posts == []
    jan = cp["months"]["2026-01"]
    assert jan["known_posts"] == {}
    assert jan["last_success"]["fetched_at"] == OLD


def test_t5_narrow_range_keeps_out_of_range_months(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    post24 = {
        "url": "https://example.livejournal.com/2024/05/01/9.html",
        "date": "2024-05-01", "time": "10:00", "title": "old",
    }
    post25 = {
        "url": "https://example.livejournal.com/2025/03/01/5.html",
        "date": "2025-03-01", "time": "10:00", "title": "t",
    }
    _seed_success(cp, ["2024-05"], {"2024-05": [post24]})
    _seed_success(
        cp, [f"2025-{m:02d}" for m in range(1, 13)],
        {"2025-03": [post25]})
    size_before = len(cp["months"])
    saves = {"n": 0}
    real_save = lj_archiver.save_checkpoint

    def counting_save(base_dir, checkpoint):
        saves["n"] += 1
        return real_save(base_dir, checkpoint)

    monkeypatch.setattr(lj_archiver, "save_checkpoint", counting_save)
    page = RoutingPage({(2025, 3): _one_post_html(2025, 3)})
    posts = asyncio.run(collect_due_months(
        page, BASE, cp, tmp_path, USER, 2025, 2025,
        today=TODAY, refresh_months=0))
    # Nothing due (all 2025 months succeeded, window is 2026-06):
    # no fetches, no saves, ledger untouched in size.
    assert page.goto_calls == []
    assert saves["n"] == 0
    assert len(cp["months"]) == size_before
    assert len(cp["months"]["2024-05"]["known_posts"]) == 1
    assert [p["url"] for p in posts] == [post25["url"]]
    assert cp["posts"] == posts
    assert post24["url"] not in {p["url"] for p in posts}


def test_t8_backdated_post_found_only_with_rescan(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    _seed_success(cp, [f"2024-{m:02d}" for m in range(1, 13)])
    html = {(2024, 3): _one_post_html(2024, 3)}

    page1 = RoutingPage(html)
    posts1 = asyncio.run(collect_due_months(
        page1, BASE, cp, tmp_path, USER, 2024, 2024,
        today=TODAY, refresh_months=0))
    assert page1.goto_calls == []
    assert posts1 == []

    page2 = RoutingPage(html)
    posts2 = asyncio.run(collect_due_months(
        page2, BASE, cp, tmp_path, USER, 2024, 2024,
        today=TODAY, refresh_months=0, rescan="2024"))
    assert any("/2024/03/" in u for u in page2.goto_calls)
    assert len(posts2) == 1
    assert posts2[0]["date"] == "2024-03-15"


def test_collect_due_months_records_failed_months_private_key(
        tmp_path, monkeypatch):
    monkeypatch.setattr(lj_archiver, "RETRY_DELAY", 0)
    cp = _empty_checkpoint()
    page = RoutingPage({}, status_by_month={(2024, 1): 500})
    asyncio.run(collect_due_months(
        page, BASE, cp, tmp_path, USER, 2024, 2024,
        today=TODAY, refresh_months=0, rescan="2024"))
    assert cp["_failed_months"] == ["2024-01"]
    # The private key is stripped on save like other "_" keys.
    saved = json.loads(
        (tmp_path / lj_archiver.CHECKPOINT_FILE).read_text(
            encoding="utf-8"))
    assert "_failed_months" not in saved

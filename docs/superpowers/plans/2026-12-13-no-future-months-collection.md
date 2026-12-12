# No Future Months in Collection — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Post collection must never visit calendar months in the future, whatever end year is configured — there are no posts there yet.

**Architecture:** `collect_posts` builds its visit list through a pure helper `collection_months(start_year, end_year, today)` that clamps the effective end to today's year/month (the current month itself is always included). The helper returns the descending `(year, month)` list; `collect_posts` iterates exactly that list, so the progress-bar total matches reality. `today` is an optional parameter (default `datetime.date.today()`) so tests are deterministic offline.

**Tech Stack:** Python ≥3.9, stdlib only (`datetime`), existing offline pytest suite (`RoutingPage` fake in `tests/test_collect_posts.py`).

**Spec:** Forgejo issue #3 «Программа не должна уходить в будущее при сборе постов». This plan file; no separate spec doc.

## Global Constraints

- Tests are offline only; run with `venv/bin/python -m pytest -q`.
- Checkpoint format and meta semantics do not change: `checkpoint_matches`/`refresh_checkpoint_meta` keep using the raw requested years; the clamp affects only which month pages are visited in a collection pass.
- Never read the contents of `archive*/` directories or `.env` values while working on this.
- Local git commits per task; push to `origin master` (Forgejo, HTTP) after the final task.

## Problem (current behaviour)

`collect_posts` (`lj_archiver.py:1116-1117`) iterates `for year in range(end_year, start_year - 1, -1)` / months 12→1, and the default `LJ_END_YEAR` is **2100** (`lj_archiver.py:1735`). With today's date (2026-12), every default run therefore loads ~888 future month pages (2100/12 down to 2027/01) before reaching any real month — each with navigation, pause and retries on failure. Worse, if LiveJournal answers a future calendar page with HTTP ≥ 400, the month counts as failed and the whole collection aborts with `RuntimeError` even though all real months are fine.

## Design decisions

1. **Clamp at collection time, to the current month inclusive.** Years after `today.year` are skipped; in `today.year`, months after `today.month` are skipped; the current month is always visited (a post dated later today / in the user's timezone still exists on the server). No timezone conversion: local `date.today()` is the clamp, and including the current month absorbs any tz skew.
2. **Pure helper + injected `today`.** `collection_months(start_year, end_year, today) -> list[tuple[int, int]]` (descending). `collect_posts(..., today=None)` resolves `today` once; existing positional callers/tests are unaffected (their fixture years are in the past relative to any real run date ≥2022).
3. **Whole range in the future** (`start_year > today.year`, or start in a future month of the current year): the visit list is empty, collection returns `[]` and logs a warning — same downstream behaviour as an empty journal today.
4. **Log the clamp.** When clamping actually cuts anything, log at info level, e.g. `End year 2100 is in the future; collecting up to 2026/12.` The requested range in the start log line stays as given (`Collecting posts from X to Y`), superseded by the clamp line when applicable.
5. Out of scope: the cached-posts-list behaviour (a matching meta reuses the previously collected list even in a later month) is pre-existing and unchanged by this fix.

## Review Focus

1. Default-like range (start 2020, end 2100, today 2026-12-12): no visit after 2026/12; visits count = full months up to current month.
2. End year == current year, today in December: all 12 months visited (nothing clamped); today in June: months 07–12 of the current year not visited, June visited.
3. End year in the past: behaviour byte-identical to today (all months of all years).
4. Entire range in the future: zero visits, empty result, no error.
5. Progress-bar total equals the number of actually visited months (no phantom future months in the total).

---

### Task 1: `collection_months` helper + clamp in collect_posts

**Files:**
- Modify: `lj_archiver.py` (helper next to `parse_month_page`; visit-list construction in `collect_posts` ~lines 1112-1117)
- Test: `tests/test_collect_posts.py` (unit tests for the helper; RoutingPage tests using the injected `today`)

**Interfaces:**
- Produces: `collection_months(start_year: int, end_year: int, today: datetime.date) -> list[tuple[int, int]]` — descending `(year, month)` pairs from the clamped end down to `(start_year, 1)`; `[]` when the clamped end is before the start.
- `collect_posts(page, username, start_year, end_year, pbar, today=None)` — `today` defaults to `datetime.date.today()`; iterates `collection_months(...)`, `total_months = len(visit_list)`, logs the clamp line when the visit list's head differs from `(end_year, 12)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_collection_months_clamps_future_years():
    months = collection_months(2020, 2100, datetime.date(2026, 12, 12))
    assert months[0] == (2026, 12)
    assert months[-1] == (2020, 1)
    assert len(months) == 7 * 12  # 2020..2026, December included fully

def test_collection_months_current_year_stops_at_current_month():
    months = collection_months(2021, 2021, datetime.date(2021, 6, 15))
    assert months[0] == (2021, 6)
    assert len(months) == 6

def test_collection_months_past_range_unchanged():
    months = collection_months(2020, 2021, datetime.date(2026, 1, 1))
    assert len(months) == 24 and months[0] == (2021, 12)

def test_collection_months_entire_range_future_is_empty():
    assert collection_months(2030, 2100, datetime.date(2026, 12, 12)) == []

def test_collect_posts_never_visits_future_months():  # RoutingPage + today=
    # today=2021-06-15, range 2020..2023 -> max visited (2021, 6), 18 visits,
    # post from 2021/06 present in results.

def test_collect_posts_future_range_visits_nothing():
    # today=2021-06-15, range 2030..2100 -> _visited == [], posts == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_collect_posts.py -q`
Expected: FAIL (`collection_months` undefined; future months visited).

- [ ] **Step 3: Implement**

In `collect_posts`, replace the nested range loops with iteration over `collection_months(start_year, end_year, today or datetime.date.today())`; set `total_months` from the list length; add the clamp info log. Keep the per-month retry/`failed_months` logic untouched.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python -m pytest -q`
Expected: PASS — whole suite green, including the existing multi-year/boundary/failure RoutingPage tests (they run with real today ≥ their fixture years, or pass `today` explicitly after this change).

- [ ] **Step 5: Commit**

```bash
git add lj_archiver.py tests/test_collect_posts.py
git commit -m "fix: never collect future months (clamp end year to current month)"
```

### Task 2: Docs

**Files:**
- Modify: `README.md`, `README.ru.md` (`LJ_END_YEAR` env-table row: default 2100, but collection never goes past the current month), `CHANGELOG.md` (`[Unreleased]` Fixed bullet)

**Interfaces:** Consumes final behaviour from Task 1. No code changes.

- [ ] **Step 1: Update docs**

README env table note + CHANGELOG bullet: «Collection stops at the current month even if the end year is in the future (default end year 2100 no longer causes hundreds of empty future month visits).»

- [ ] **Step 2: Verify and commit**

Run: `venv/bin/python -m pytest -q && venv/bin/python -m py_compile lj_archiver.py`
Expected: all green.

```bash
git add README.md README.ru.md CHANGELOG.md
git commit -m "docs: collection never goes past the current month"
git push origin master
```

---

## Self-review notes

- Spec coverage: clamp (Task 1), current-month inclusion (test 2), past-range invariance (test 3), all-future range (test 4), progress total (derived from visit list, asserted via visit counts in RoutingPage tests), docs (Task 2).
- No interface drift: helper signature frozen above; `collect_posts` gains only an optional keyword.

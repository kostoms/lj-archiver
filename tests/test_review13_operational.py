"""Review13 #32 operational regressions (offline).

Covers the reclaim-pass claim wait, per-process log identity, bounded
and tie-safe tombstones, and non-blocking external validators.
"""

import asyncio
import multiprocessing
import os
import time

import pytest

import lj_archiver


def _hold_claim(base, identity, seconds, ready):
    la = lj_archiver
    assert la.acquire_post_claim(base, identity) == "acquired"
    ready.set()
    time.sleep(seconds)
    la.release_post_claim(base, identity)


def _wait_owner_died(base, identity):
    la = lj_archiver
    assert la.acquire_post_claim(base, identity) == "acquired"
    # Exit without releasing: the OS closes the fd and drops the flock.
    os._exit(0)


def test_claim_wait_acquires_after_neighbour_releases(tmp_path):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_claim,
        args=(str(tmp_path), "post:wait", 1.2, ready))
    proc.start()
    assert ready.wait(10)
    started = time.monotonic()
    result = lj_archiver.acquire_post_claim(
        tmp_path, "post:wait", wait_seconds=10, poll_seconds=2)
    elapsed = time.monotonic() - started
    proc.join(10)
    assert proc.exitcode == 0
    assert result == "acquired"
    assert 1.0 <= elapsed < 9.0
    lj_archiver.release_post_claim(tmp_path, "post:wait")


def test_claim_wait_times_out_honestly(tmp_path):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_claim,
        args=(str(tmp_path), "post:busy", 6.0, ready))
    proc.start()
    assert ready.wait(10)
    started = time.monotonic()
    result = lj_archiver.acquire_post_claim(
        tmp_path, "post:busy", wait_seconds=0.4, poll_seconds=2)
    elapsed = time.monotonic() - started
    proc.join(10)
    assert result == "busy"
    assert elapsed < 3.0


def test_owner_death_is_recovered_by_wait(tmp_path):
    ctx = multiprocessing.get_context("fork")
    proc = ctx.Process(
        target=_wait_owner_died,
        args=(str(tmp_path), "post:dead"))
    proc.start()
    proc.join(10)
    assert proc.exitcode == 0
    assert lj_archiver.acquire_post_claim(
        tmp_path, "post:dead", wait_seconds=1,
        poll_seconds=2) == "acquired"
    lj_archiver.release_post_claim(tmp_path, "post:dead")


def _hold_with_bad_diagnostic(base, identity, ready, diagnostic):
    la = lj_archiver
    assert la.acquire_post_claim(base, identity) == "acquired"
    la._claim_path(base, identity).write_text(
        diagnostic, encoding="utf-8")
    ready.set()
    time.sleep(1.2)
    la.release_post_claim(base, identity)


@pytest.mark.parametrize("diagnostic", [
    "", '{"pid": 999999}', "not-json",
])
def test_wait_ignores_a_missing_or_dead_diagnostic(tmp_path, diagnostic):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_with_bad_diagnostic,
        args=(str(tmp_path), "post:diag", ready, diagnostic))
    proc.start()
    assert ready.wait(10)
    started = time.monotonic()
    result = lj_archiver.acquire_post_claim(
        tmp_path, "post:diag", wait_seconds=5, poll_seconds=2)
    elapsed = time.monotonic() - started
    proc.join(10)
    assert proc.exitcode == 0
    assert result == "acquired"
    assert elapsed >= 1.0
    lj_archiver.release_post_claim(tmp_path, "post:diag")


def test_zero_wait_keeps_the_immediate_busy_contract(tmp_path):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_with_bad_diagnostic,
        args=(str(tmp_path), "post:immediate", ready, ""))
    proc.start()
    assert ready.wait(10)
    started = time.monotonic()
    result = lj_archiver.acquire_post_claim(
        tmp_path, "post:immediate", wait_seconds=0)
    elapsed = time.monotonic() - started
    proc.join(10)
    assert proc.exitcode == 0
    assert result == "busy"
    assert elapsed < 0.5


def test_async_wait_ignores_an_empty_diagnostic(tmp_path):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_with_bad_diagnostic,
        args=(str(tmp_path), "post:async-diag", ready, ""))
    proc.start()
    assert ready.wait(10)
    started = time.monotonic()
    result = asyncio.run(lj_archiver.acquire_post_claim_async(
        tmp_path, "post:async-diag", wait_seconds=5,
        poll_seconds=2))
    elapsed = time.monotonic() - started
    proc.join(10)
    assert proc.exitcode == 0
    assert result == "acquired"
    assert elapsed >= 1.0
    lj_archiver.release_post_claim(tmp_path, "post:async-diag")


def test_logs_are_per_process_and_carry_pid(tmp_path):
    la = lj_archiver
    la.setup_logging(tmp_path)
    la.logger.info("first-process-log")
    la.setup_logging(tmp_path)
    la.logger.info("second-process-log")
    logs = sorted((tmp_path / "logs").glob("archiver_*.log"))
    assert len(logs) == 2
    assert len({path.name for path in logs}) == 2
    assert all(str(os.getpid()) in path.name for path in logs)
    text = "\n".join(path.read_text(encoding="utf-8") for path in logs)
    assert str(os.getpid()) in text
    assert "first-process-log" in text and "second-process-log" in text


def test_tombstone_tie_never_erases_a_same_second_write():
    ts = "2026-01-01T10:00:00Z"
    assert lj_archiver._tombstone_drops(ts, ts) is False
    assert lj_archiver._tombstone_drops(ts, ts + "x") is False
    assert lj_archiver._tombstone_drops(
        "2026-01-01T10:00:01Z", ts) is True
    # Missing entry timestamps are the oldest value and still drop.
    assert lj_archiver._tombstone_drops(ts, "") is True


def test_tombstones_are_pruned_to_a_bounded_newest_set():
    values = {
        f"key-{index:05d}": f"2026-01-01T00:{index // 60:02d}:"
                            f"{index % 60:02d}Z"
        for index in range(5000)
    }
    pruned = lj_archiver._prune_tombstones(
        {"failed": values, "failures": {}, "pending": {"x": "t"}},
        max_per_section=2000)
    assert len(pruned["failed"]) == 2000
    assert pruned["failures"] == {}
    assert pruned["pending"] == {"x": "t"}
    assert "key-04999" in pruned["failed"]
    assert "key-00000" not in pruned["failed"]
    again = lj_archiver._prune_tombstones(pruned, max_per_section=2000)
    assert again == pruned


def test_async_conversion_does_not_block_the_event_loop(monkeypatch):
    ticks = []

    def slow_convert(path, target):
        time.sleep(0.25)
        return target / "out.pdf"

    monkeypatch.setattr(
        lj_archiver, "convert_pdf_to_pdfa", slow_convert)

    async def scenario():
        async def ticker():
            for _ in range(5):
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        task = asyncio.create_task(ticker())
        result = await lj_archiver.convert_pdf_to_pdfa_async(
            "in.pdf", __import__("pathlib").Path("/tmp/out"))
        await task
        return result

    result = asyncio.run(scenario())
    assert str(result).endswith("out.pdf")
    assert len(ticks) == 5
    spread = ticks[-1] - ticks[0]
    assert spread < 0.20


def test_async_validation_preserves_result_and_errors(monkeypatch):
    monkeypatch.setattr(
        lj_archiver, "validate_pdfa_level", lambda path: "validated")
    assert asyncio.run(
        lj_archiver.validate_pdfa_level_async("x.pdf")) == "validated"

    def boom(path):
        raise RuntimeError("verapdf exploded")

    monkeypatch.setattr(lj_archiver, "validate_pdfa_level", boom)
    try:
        asyncio.run(lj_archiver.validate_pdfa_level_async("x.pdf"))
    except RuntimeError as exc:
        assert "verapdf exploded" in str(exc)
    else:  # pragma: no cover - explicit failure signal
        raise AssertionError("validator error was swallowed")

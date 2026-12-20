"""Review14 #34: Playwright integration collects without a browser."""

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_playwright_module_collects_without_browser_state():
    env = dict(os.environ)
    env["PLAYWRIGHT_BROWSERS_PATH"] = "/nonexistent"
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--collect-only",
         "tests/test_review13_playwright_integration.py"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
        timeout=60)
    assert completed.returncode == 0, completed.stderr
    combined = (completed.stdout + completed.stderr).lower()
    assert "error" not in combined
    assert "test_real_playwright_capture_then_offline_build" in combined


def test_playwright_module_skips_cleanly_without_browser():
    env = dict(os.environ)
    env["PLAYWRIGHT_BROWSERS_PATH"] = "/nonexistent"
    env.pop("LJ_REQUIRE_BROWSER", None)
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q",
         "tests/test_review13_playwright_integration.py"],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
        timeout=120)
    assert completed.returncode == 0, completed.stderr
    assert "skipped" in (completed.stdout + completed.stderr).lower()

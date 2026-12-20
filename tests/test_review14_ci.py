"""Review14 #37: Linux-only Forgejo Actions workflow contract."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".forgejo" / "workflows" / "ci.yml"


def test_forgejo_workflow_has_linux_matrix_and_jobs():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "runs-on: docker" in text
    assert "python: [\"3.9\", \"3.12\"]" in text
    assert "container:" in text
    assert "node:20-bookworm" in text
    assert "actions/checkout@v4" in text
    for job in ("test:", "browser:", "static:"):
        assert job in text
    assert "upload-artifact" not in text
    assert "PLAYWRIGHT_BROWSERS_PATH: /nonexistent" in text
    assert "LJ_REQUIRE_BROWSER" in text
    assert "pip install -r requirements.lock.txt" in text
    assert "playwright install --with-deps chromium" in text
    assert "pyflakes lj_archiver.py" in text
    assert "git diff --check" in text
    assert ".github/workflows" not in text


def test_no_github_duplicate_workflow():
    assert not (ROOT / ".github" / "workflows").exists()

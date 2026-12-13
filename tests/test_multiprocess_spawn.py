"""Real multiprocess spawn tests (M5).

Each scenario runs genuine child interpreters via
``sys.executable -c <script>`` with cwd/PYTHONPATH set to the repo
root, so ``import lj_archiver`` works exactly as in production.
Children do NO network/browser work: they only exercise locks,
claims, checkpoint files and yearly SQLite/EPUB stores under
tmp dirs. Starts are synchronised with a file-based gate (ready
files -> ``go`` file); results come back as JSON files; every
child is joined/terminated with timeouts so a stuck child can
never hang the suite.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

import lj_archiver as la

REPO_ROOT = Path(__file__).resolve().parent.parent

# Mirror of the LJ_* pinning in tests/conftest.py: children get
# these explicitly so they never depend on the developer's real
# .env values (load_dotenv at import uses override=False, so
# pre-set vars win even though the child cwd is the repo root).
_PINNED_ENV = {
    "LJ_ARCHIVE_DIR": "archive",
    "LJ_START_YEAR": "2000",
    "LJ_END_YEAR": "2100",
    "LJ_PAGE_TIMEOUT": "30",
    "LJ_PAGE_PAUSE": "1.5",
    "LJ_SCROLL_PAUSE": "0.8",
    "LJ_RENDER_PAUSE": "2.0",
    "LJ_RATE_LIMIT": "2.0",
    "LJ_ENABLE_PDF": "1",
    "LJ_ENABLE_MD": "1",
    "LJ_ENABLE_EPUB": "0",
    "LJ_ENABLE_WARC": "0",
    "LJ_ENABLE_PDF_A": "0",
    "LJ_READ_ONLY": "0",
    "LJ_HEADLESS": "1",
    "LJ_VERBOSE": "0",
    "LJ_MAX_RETRIES": "3",
    "LJ_RETRY_DELAY": "5.0",
    "LJ_IMAGE_PROXY": "auto",
    "LJ_REFRESH_MONTHS": "2",
    "LJ_RESCAN": "",
    "LJ_REFRESH_POSTS_DAYS": "0",
    "LJ_REFRESH_POSTS_ALL": "0",
    "LJ_STORAGE_STATE": "",
    "LJ_STRICT_COMMENTS": "0",
    "LJ_GS_LIBDIR": "/nonexistent-lj-test-gs-libdir",
    # Not pinned by conftest, but children must not inherit or
    # load credentials: empty-but-present blocks load_dotenv.
    "LJ_USERNAME": "",
    "LJ_PASSWORD": "",
}

_CHILD_PRELUDE = '''
import json
import sys
import time
import traceback
from pathlib import Path

import lj_archiver as la

BASE = Path(sys.argv[1])
GATE = Path(sys.argv[2])
IDX = int(sys.argv[3])
RESULT = Path(sys.argv[4])


def wait_gate():
    GATE.mkdir(parents=True, exist_ok=True)
    (GATE / f"ready-{IDX}").write_text("ready", encoding="utf-8")
    deadline = time.time() + 30
    while time.time() < deadline:
        if (GATE / "go").exists():
            return
        time.sleep(0.02)
    raise TimeoutError("start gate timeout")


def wait_file(path, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if Path(path).exists():
            return
        time.sleep(0.02)
    raise TimeoutError(f"timeout waiting for {path}")


def write_result(data):
    RESULT.write_text(json.dumps(data), encoding="utf-8")


def guarded(fn):
    try:
        fn()
    except Exception:
        write_result({"child_error": traceback.format_exc()})
        raise SystemExit(1)


'''


def _child_env():
    env = dict(os.environ)
    env.update(_PINNED_ENV)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + existing if existing else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _terminate_all(procs):
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def _launch(tmp_path, bodies, extra_args=()):
    """Start one child per body behind the start gate."""
    gate = tmp_path / "gate"
    gate.mkdir(parents=True, exist_ok=True)
    base = tmp_path / "base"
    base.mkdir(parents=True, exist_ok=True)
    procs = []
    result_paths = []
    try:
        for idx, body in enumerate(bodies):
            result_path = tmp_path / f"result-{idx}.json"
            result_paths.append(result_path)
            proc = subprocess.Popen(
                [sys.executable, "-c", _CHILD_PRELUDE + body,
                 str(base), str(gate), str(idx), str(result_path),
                 *extra_args],
                cwd=str(REPO_ROOT), env=_child_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True)
            procs.append(proc)
    except BaseException:
        _terminate_all(procs)
        raise
    return base, gate, procs, result_paths


def _wait_files(paths, procs=(), timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if all(p.exists() for p in paths):
            return
        for proc in procs:
            if proc.poll() is not None:
                raise AssertionError(
                    f"child exited early rc={proc.returncode} "
                    f"before signalling {paths}")
        time.sleep(0.02)
    raise AssertionError(f"timeout waiting for files: {paths}")


def _open_gate(gate, procs, count):
    _wait_files([gate / f"ready-{i}" for i in range(count)], procs)
    (gate / "go").write_text("go", encoding="utf-8")


def _finish(procs, timeout=60):
    """Join all children with a shared deadline; kill stragglers."""
    deadline = time.time() + timeout
    finished = []
    try:
        for proc in procs:
            remaining = max(1.0, deadline - time.time())
            try:
                out, err = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate(timeout=10)
            finished.append((proc.returncode, out, err))
        return finished
    finally:
        _terminate_all(procs)


def _results(result_paths, finished):
    out = []
    for path, (rc, stdout, stderr) in zip(result_paths, finished):
        assert rc == 0, (
            f"child failed rc={rc}\nstdout={stdout}\nstderr={stderr}")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "child_error" not in data, data["child_error"]
        out.append(data)
    return out


def _seed_checkpoint(base):
    cp = la._empty_checkpoint()
    cp["meta"] = {"username": "alice", "start_year": 2020,
                  "end_year": 2021}
    la.save_checkpoint(base, cp)
    return cp


# --- 1. claims: exactly one winner -------------------------------------------

_CLAIM_BODY = '''
def main():
    wait_gate()
    result = la.acquire_post_claim(BASE, "post:x")
    write_result({"idx": IDX, "result": result})
    if result == "acquired":
        wait_file(GATE / "release")
        la.release_post_claim(BASE, "post:x")


guarded(main)
'''


def test_spawn_claims_exactly_one_winner(tmp_path):
    base, gate, procs, result_paths = _launch(
        tmp_path, [_CLAIM_BODY] * 4)
    try:
        _open_gate(gate, procs, 4)
        # The winner holds its claim until every child has
        # reported, so all four attempts overlap deterministically.
        _wait_files(result_paths, procs)
        results = [json.loads(p.read_text(encoding="utf-8"))
                   for p in result_paths]
        assert sorted(r["result"] for r in results) == [
            "acquired", "busy", "busy", "busy"]
        (gate / "release").write_text("release", encoding="utf-8")
        finished = _finish(procs)
    finally:
        _terminate_all(procs)
    _results(result_paths, finished)
    # Release freed the lock: the parent can take it now.
    assert la.acquire_post_claim(base, "post:x") == "acquired"
    la.release_post_claim(base, "post:x")


# --- 2. crash recovery ---------------------------------------------------------

_CRASH_BODY = '''
def main():
    wait_gate()
    result = la.acquire_post_claim(BASE, "post:crash")
    write_result({"idx": IDX, "result": result})
    time.sleep(60)


guarded(main)
'''


def test_spawn_crash_recovery_releases_claim(tmp_path):
    base, gate, procs, result_paths = _launch(tmp_path, [_CRASH_BODY])
    proc = procs[0]
    try:
        _open_gate(gate, procs, 1)
        _wait_files(result_paths, procs)
        data = json.loads(result_paths[0].read_text(encoding="utf-8"))
        assert data["result"] == "acquired"
        proc.terminate()
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=10)
        assert proc.poll() is not None
    finally:
        _terminate_all(procs)
    # SIGTERM freed the flock: the parent acquires immediately.
    assert la.acquire_post_claim(base, "post:crash") == "acquired"
    la.release_post_claim(base, "post:crash")


# --- 3. checkpoint: 8 children, union on disk ---------------------------------

_CHECKPOINT_BODY = '''
def main():
    wait_gate()
    cp = la.load_checkpoint(BASE)
    url = f"https://alice.livejournal.com/2024/01/01/post{IDX}.html"
    la.add_unique(cp, "md_done", url)
    la.save_checkpoint(BASE, cp)
    write_result({"idx": IDX, "url": url})


guarded(main)
'''


def test_spawn_checkpoint_saves_union_of_all_children(tmp_path):
    base, gate, procs, result_paths = _launch(
        tmp_path, [_CHECKPOINT_BODY] * 8)
    try:
        _seed_checkpoint(base)
        _open_gate(gate, procs, 8)
        finished = _finish(procs)
    finally:
        _terminate_all(procs)
    results = _results(result_paths, finished)
    expected = {r["url"] for r in results}
    assert len(expected) == 8
    final = la.load_checkpoint(base)
    assert set(final["md_done"]) == expected


# --- 4. fail-closed checkpoint lock --------------------------------------------

_FAILCLOSED_BODY = '''
def main():
    wait_gate()
    import fcntl

    def boom(_fd, _op):
        raise OSError("lock syscall failed")

    fcntl.flock = boom
    cp = la.load_checkpoint(BASE)
    la.add_unique(cp, "md_done",
                  "https://alice.livejournal.com/2024/01/02/2.html")
    try:
        la.save_checkpoint(BASE, cp)
    except Exception as e:
        write_result({"exc_type": type(e).__name__, "exc": str(e)})
        return
    write_result({"exc_type": None, "exc": None})


guarded(main)
'''


def test_spawn_checkpoint_lock_fail_closed(tmp_path):
    base, gate, procs, result_paths = _launch(
        tmp_path, [_FAILCLOSED_BODY])
    try:
        _seed_checkpoint(base)
        before = (base / la.CHECKPOINT_FILE).read_bytes()
        _open_gate(gate, procs, 1)
        finished = _finish(procs)
    finally:
        _terminate_all(procs)
    (data,) = _results(result_paths, finished)
    assert data["exc_type"] == "RuntimeError"
    assert "cannot lock checkpoint" in data["exc"]
    assert (base / la.CHECKPOINT_FILE).read_bytes() == before


# --- 5a. SQLite: concurrent writers ---------------------------------------------

_SQLITE_BODY = '''
def main():
    wait_gate()
    store = la.YearEpubStore(BASE, 2024, create=True)
    try:
        for i in range(5):
            entry = {
                "id": f"child{IDX}-post{i}",
                "url": "https://alice.livejournal.com/2024/07/01/"
                       f"child{IDX}-post{i}.html",
                "title": f"Post child{IDX}-{i}",
                "date": f"2024-07-{(i % 28) + 1:02d} 10:00",
                "html": "<p>x</p>",
            }
            store.upsert_post(entry, [])
    finally:
        store.close()
    write_result({"idx": IDX, "count": 5})


guarded(main)
'''


def test_spawn_sqlite_concurrent_upserts_all_survive(tmp_path):
    base, gate, procs, result_paths = _launch(
        tmp_path, [_SQLITE_BODY] * 6)
    try:
        _open_gate(gate, procs, 6)
        finished = _finish(procs)
    finally:
        _terminate_all(procs)
    _results(result_paths, finished)
    db = la.epub_db_path(base, 2024)
    raw = sqlite3.connect(str(db))
    try:
        count = raw.execute(
            "SELECT COUNT(*) FROM posts").fetchone()[0]
    finally:
        raw.close()
    assert count == 30


# --- 5b. SQLite: v1 -> v2 migration race -----------------------------------------

_V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE posts (
    id TEXT PRIMARY KEY, url TEXT, year INTEGER NOT NULL,
    title TEXT NOT NULL, date TEXT NOT NULL, html TEXT NOT NULL,
    content_sha256 TEXT NOT NULL, captured_at TEXT NOT NULL);
CREATE TABLE images (
    sha256 TEXT PRIMARY KEY, relative_path TEXT NOT NULL,
    mime_type TEXT NOT NULL, size_bytes INTEGER NOT NULL);
CREATE TABLE post_images (
    post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, source_url TEXT NOT NULL,
    image_sha256 TEXT REFERENCES images(sha256), status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
    PRIMARY KEY (post_id, ordinal));
"""

_MIGRATION_BODY = '''
def main():
    wait_gate()
    store = la.YearEpubStore(BASE, 2024, create=True)
    try:
        version = store._read_schema_version()
        post = store.get_post("abc") or {}
    finally:
        store.close()
    write_result({"idx": IDX, "version": version,
                  "title": post.get("title")})


guarded(main)
'''


def _seed_v1_db(base, year=2024):
    db = la.epub_db_path(base, year)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(_V1_SCHEMA)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        conn.execute(
            "INSERT INTO posts VALUES ('abc', ?, 2024, 'T',"
            " '2024-03-10 10:00', '<p>hi</p>', ?, '2024-03-11T00:00:00Z')",
            ("https://alice.livejournal.com/abc.html",
             hashlib.sha256(b"<p>hi</p>").hexdigest()))
        conn.commit()
    finally:
        conn.close()
    return db


def test_spawn_sqlite_migration_race_all_succeed(tmp_path):
    base, gate, procs, result_paths = _launch(
        tmp_path, [_MIGRATION_BODY] * 4)
    try:
        _seed_v1_db(base)
        _open_gate(gate, procs, 4)
        finished = _finish(procs)
    finally:
        _terminate_all(procs)
    results = _results(result_paths, finished)
    assert all(r["version"] == "2" for r in results)
    assert all(r["title"] == "T" for r in results)
    with la.YearEpubStore(base, 2024, create=False) as store:
        assert store._read_schema_version() == "2"
        assert store.get_post("abc")["title"] == "T"


# --- 6. EPUB publish race ---------------------------------------------------------

_EPUB_BODY = '''
def main():
    wait_gate()
    expected = json.loads(sys.argv[5])
    report = la.build_year_epub(BASE, "alice", 2024, expected)
    write_result({
        "idx": IDX,
        "status": report.get("status"),
        "chapters": report.get("chapters"),
        "error": report.get("error"),
        "source_generation": report.get("source_generation"),
        "published_generation": report.get("published_generation"),
    })


guarded(main)
'''


def test_spawn_epub_concurrent_publish_consistent(tmp_path):
    pytest.importorskip("ebooklib")
    # Seed the year DB first; the children then only build/publish.
    base = tmp_path / "base"
    base.mkdir(parents=True, exist_ok=True)
    with la.YearEpubStore(base, 2024, create=True) as store:
        ids = []
        for i in (1, 2):
            entry = {
                "id": f"epub-{i}",
                "url": "https://alice.livejournal.com/2024/07/01/"
                       f"{i}.html",
                "title": f"EPUB post {i}",
                "date": f"2024-07-0{i} 10:00",
                "html": "<p>hello</p>",
            }
            ids.append(store.upsert_post(entry, []))
    base, gate, procs, result_paths = _launch(
        tmp_path, [_EPUB_BODY] * 2, extra_args=[json.dumps(ids)])
    try:
        _open_gate(gate, procs, 2)
        finished = _finish(procs)
    finally:
        _terminate_all(procs)
    results = _results(result_paths, finished)
    assert [r["status"] for r in results] == ["SUCCESS", "SUCCESS"]
    assert all(r["chapters"] == 2 for r in results)
    assert all(r["error"] is None for r in results)
    book = la.epub_book_path(base, "alice", 2024)
    ok, reason = la._validate_epub_book(book, ids)
    assert ok, reason
    with la.YearEpubStore(base, 2024, create=False) as store:
        assert store.source_generation() > 0
        assert store.published_generation() == \
            store.source_generation()


# --- 7. owner-init race ------------------------------------------------------------

_OWNER_BODY = '''
def main():
    wait_gate()
    username = "alice" if IDX < 2 else "bob"
    cp = la._empty_checkpoint()
    ok = la._ensure_checkpoint_owner(BASE, cp, username, 2020, 2021)
    write_result({"idx": IDX, "username": username, "ok": ok})


guarded(main)
'''


def test_spawn_owner_init_exactly_one_username_wins(tmp_path):
    base, gate, procs, result_paths = _launch(
        tmp_path, [_OWNER_BODY] * 4)
    try:
        _open_gate(gate, procs, 4)
        finished = _finish(procs)
    finally:
        _terminate_all(procs)
    results = _results(result_paths, finished)
    winners = {r["username"] for r in results if r["ok"]}
    losers = [r for r in results if not r["ok"]]
    # All True returns share ONE username; the other side refused.
    assert len(winners) == 1
    assert losers, "expected at least one refused caller"
    assert all(r["username"] not in winners for r in losers)
    # Both callers of the winning name proceed; both of the
    # losing name are refused.
    assert sum(1 for r in results if r["ok"]) == 2
    disk = la.load_checkpoint(base)
    assert la._canonical_username(
        disk["meta"]["username"]) == la._canonical_username(
            winners.pop())

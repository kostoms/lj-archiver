"""Fork-safety of per-post claim ownership (review11 #15).

The tests use real processes only: forked children come from
``multiprocessing.get_context("fork")``; the parent-exit scenario
(test 3) uses a spawned controller process that forks a grandchild.
No locking is mocked. Locking primitives are OS flocks on files
under the test's temporary directory; no network is used.
"""

import json
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import lj_archiver as la

REPO_ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 30


def _has_fork():
    return "fork" in multiprocessing.get_all_start_methods()


pytestmark = pytest.mark.skipif(
    not _has_fork(), reason="fork start method unavailable")


@pytest.fixture(autouse=True)
def _clean_claims():
    la._release_all_own_claims()
    yield
    la._release_all_own_claims()


def _write_json(path, data):
    Path(path).write_text(json.dumps(data), encoding="utf-8")


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _finish_child(proc, result_path, timeout=TIMEOUT):
    """Join a forked child with a hard deadline; kill a stuck one."""
    proc.join(timeout)
    if proc.is_alive():
        proc.terminate()
        proc.join(5)
    if proc.is_alive():
        proc.kill()
        proc.join(5)
    assert not proc.is_alive(), "child did not exit"
    try:
        code = proc.exitcode
    finally:
        proc.close()
    assert code == 0, f"child exited with {code}"
    assert Path(result_path).is_file(), "child wrote no result"
    data = _read_json(result_path)
    assert "error" not in data, data["error"]
    return data


def _child_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


# --- child entry points (module level so spawn/script use is possible) ----

def _child_acquire_same(base, identity, result_path):
    data = {"pid": os.getpid(), "registry_pid": la._OWN_CLAIMS_PID,
            "inherited": len(la._OWN_CLAIMS)}
    try:
        data["result"] = la.acquire_post_claim(base, identity)
        data["owned_after"] = len(la._OWN_CLAIMS)
        data["registry_pid_after"] = la._OWN_CLAIMS_PID
    except BaseException as exc:  # pragma: no cover - failure detail
        data["error"] = repr(exc)
    _write_json(result_path, data)


def _child_release_all(base, result_path):
    data = {"pid": os.getpid(), "inherited": len(la._OWN_CLAIMS)}
    try:
        la._release_all_own_claims()
        data["remaining"] = len(la._OWN_CLAIMS)
        data["registry_pid_after"] = la._OWN_CLAIMS_PID
    except BaseException as exc:  # pragma: no cover - failure detail
        data["error"] = repr(exc)
    _write_json(result_path, data)


def _child_other_claim(base, other, result_path):
    data = {"pid": os.getpid(), "registry_pid": la._OWN_CLAIMS_PID,
            "inherited": len(la._OWN_CLAIMS)}
    try:
        data["acquired"] = la.acquire_post_claim(base, other)
        data["held"] = len(la._OWN_CLAIMS)
        la.release_post_claim(base, other)
        data["after_release"] = len(la._OWN_CLAIMS)
        data["reacquired"] = la.acquire_post_claim(base, other)
        la.release_post_claim(base, other)
        data["final"] = len(la._OWN_CLAIMS)
    except BaseException as exc:  # pragma: no cover - failure detail
        data["error"] = repr(exc)
    _write_json(result_path, data)


def _child_cycle(base, identity, result_path):
    data = {"pid": os.getpid(), "inherited": len(la._OWN_CLAIMS)}
    try:
        data["acquired"] = la.acquire_post_claim(base, identity)
        la.release_post_claim(base, identity)
        data["after"] = len(la._OWN_CLAIMS)
    except BaseException as exc:  # pragma: no cover - failure detail
        data["error"] = repr(exc)
    _write_json(result_path, data)


def _fork_child(target, args):
    ctx = multiprocessing.get_context("fork")
    proc = ctx.Process(target=target, args=args)
    proc.start()
    return proc


# --- 1. a forked child cannot re-acquire the parent's claim ----------------

def test_forked_child_cannot_acquire_parent_claim(tmp_path):
    identity = "post:fork-same"
    assert la.acquire_post_claim(tmp_path, identity) == "acquired"
    path = la._claim_path(tmp_path, identity)
    assert path in la._OWN_CLAIMS
    result = tmp_path / "child.json"
    proc = _fork_child(
        _child_acquire_same, (str(tmp_path), identity, str(result)))
    data = _finish_child(proc, result)
    assert data["inherited"] == 0
    assert data["result"] == "busy"
    assert data["owned_after"] == 0
    assert data["registry_pid"] != os.getpid()
    assert data["registry_pid_after"] == data["pid"]
    # The parent's claim is untouched and still registered.
    assert path in la._OWN_CLAIMS
    assert la.acquire_post_claim(tmp_path, identity) == "acquired"
    la.release_post_claim(tmp_path, identity)
    assert path not in la._OWN_CLAIMS


# --- 2. child cleanup cannot release the parent's claim --------------------

_INDEPENDENT_CLAIM_SCRIPT = '''
import json
import os
import sys
from pathlib import Path

import lj_archiver as la

base = Path(sys.argv[1])
identity = sys.argv[2]
out = Path(sys.argv[3])
try:
    result = la.acquire_post_claim(base, identity)
    data = {"result": result, "pid": os.getpid(),
            "registry": len(la._OWN_CLAIMS)}
except BaseException as exc:
    data = {"error": repr(exc)}
out.write_text(json.dumps(data), encoding="utf-8")
'''


def _independent_claim(base, identity, out):
    proc = subprocess.run(
        [sys.executable, "-c", _INDEPENDENT_CLAIM_SCRIPT,
         str(base), identity, str(out)],
        cwd=str(REPO_ROOT), env=_child_env(), capture_output=True,
        text=True, timeout=TIMEOUT)
    assert proc.returncode == 0, (
        f"independent child failed rc={proc.returncode}\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}")
    return _read_json(out)


def test_child_release_all_cannot_free_parent_claim(tmp_path):
    identity = "post:fork-release"
    assert la.acquire_post_claim(tmp_path, identity) == "acquired"
    path = la._claim_path(tmp_path, identity)
    result = tmp_path / "child.json"
    proc = _fork_child(
        _child_release_all, (str(tmp_path), str(result)))
    data = _finish_child(proc, result)
    assert data["inherited"] == 0
    assert data["remaining"] == 0
    assert path in la._OWN_CLAIMS
    # A third, independent process still sees the parent's lock.
    data = _independent_claim(tmp_path, identity, tmp_path / "third.json")
    assert data["result"] == "busy"
    # Only after the parent releases can a new independent process win.
    la.release_post_claim(tmp_path, identity)
    data = _independent_claim(tmp_path, identity, tmp_path / "fourth.json")
    assert data["result"] == "acquired"
    assert path not in la._OWN_CLAIMS


# --- 3. parent exit while a forked grandchild lives ------------------------

_CONTROLLER_SCRIPT = '''
import multiprocessing
import os
import sys
import time
from pathlib import Path

import lj_archiver as la

base = Path(sys.argv[1])
identity = sys.argv[2]
ready = Path(sys.argv[3])
pidfile = Path(sys.argv[4])

claim = la.acquire_post_claim(base, identity)
if claim != "acquired":
    raise SystemExit(f"controller could not acquire: {claim}")


def grandchild(pidfile, ready):
    pidfile.write_text(str(os.getpid()), encoding="utf-8")
    ready.write_text("ready", encoding="utf-8")
    while True:
        time.sleep(0.5)


ctx = multiprocessing.get_context("fork")
child = ctx.Process(target=grandchild,
                    args=(pidfile, ready), daemon=True)
child.start()
deadline = time.time() + 20
while not ready.exists():
    if time.time() > deadline:
        raise SystemExit("grandchild did not become ready")
    time.sleep(0.02)
# Exit WITHOUT releasing the claim or joining the grandchild.
os._exit(0)
'''


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - not expected
        return True
    return True


def _kill_pid(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    deadline = time.time() + 10
    while time.time() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.02)


def test_parent_exit_while_grandchild_lives_frees_claim(tmp_path):
    identity = "post:fork-parent-exit"
    ready = tmp_path / "gc-ready"
    pidfile = tmp_path / "gc-pid"
    out_path = tmp_path / "controller.out"
    err_path = tmp_path / "controller.err"
    out = out_path.open("w", encoding="utf-8")
    err = err_path.open("w", encoding="utf-8")
    try:
        controller = subprocess.Popen(
            [sys.executable, "-c", _CONTROLLER_SCRIPT, str(tmp_path),
             identity, str(ready), str(pidfile)],
            cwd=str(REPO_ROOT), env=_child_env(),
            stdout=out, stderr=err, text=True)
    except BaseException:
        out.close()
        err.close()
        raise
    gc_pid = None
    try:
        try:
            controller.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            controller.kill()
            controller.wait(timeout=10)
            raise AssertionError("controller hang")
        err_text = err_path.read_text(encoding="utf-8")
        assert controller.returncode == 0, (
            f"controller failed rc={controller.returncode}\n"
            f"stderr={err_text}")
        assert ready.is_file(), "grandchild never signalled ready"
        gc_pid = int(pidfile.read_text(encoding="utf-8").strip())
        assert gc_pid != os.getpid()
        assert _pid_alive(gc_pid), "grandchild should still be alive"
        # The controller (claim owner) is gone; the living grandchild
        # inherited the fd.  Without the at-fork cleanup the flock
        # would still be held by the grandchild.
        data = _independent_claim(
            tmp_path, identity, tmp_path / "after.json")
        assert data["result"] == "acquired"
    finally:
        if controller.poll() is None:
            controller.kill()
            controller.wait(timeout=10)
        out.close()
        err.close()
        if gc_pid is not None:
            _kill_pid(gc_pid)


# --- 4. a forked child can own a different claim --------------------------

def test_forked_child_acquires_and_releases_other_claim(tmp_path):
    parent_identity = "post:fork-parent"
    other_identity = "post:fork-child"
    assert la.acquire_post_claim(tmp_path, parent_identity) == "acquired"
    parent_path = la._claim_path(tmp_path, parent_identity)
    other_path = la._claim_path(tmp_path, other_identity)
    result = tmp_path / "child.json"
    proc = _fork_child(
        _child_other_claim,
        (str(tmp_path), other_identity, str(result)))
    data = _finish_child(proc, result)
    assert data["inherited"] == 0
    assert data["registry_pid"] != os.getpid()
    assert data["acquired"] == "acquired"
    assert data["held"] == 1
    assert data["after_release"] == 0
    assert data["reacquired"] == "acquired"
    assert data["final"] == 0
    # The parent still owns only its own claim and can take the
    # child's released claim now.
    assert list(la._OWN_CLAIMS) == [parent_path]
    assert la.acquire_post_claim(tmp_path, other_identity) == "acquired"
    assert other_path in la._OWN_CLAIMS
    la.release_post_claim(tmp_path, other_identity)
    la.release_post_claim(tmp_path, parent_identity)
    assert not la._OWN_CLAIMS
    assert other_path.is_file()


# --- 5. repeated fork/acquire/release cycles leak no fds -------------------

def test_repeated_fork_cycles_no_fd_leak_no_deadlock(tmp_path):
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():  # pragma: no cover - Linux-only fd count
        pytest.skip("no /proc/self/fd on this platform")
    parent_identity = "post:fork-cycle-parent"
    identity = "post:fork-cycle"
    assert la.acquire_post_claim(tmp_path, parent_identity) == "acquired"
    before = len(os.listdir(fd_dir))
    for i in range(20):
        result = tmp_path / f"cycle-{i}.json"
        proc = _fork_child(
            _child_cycle, (str(tmp_path), identity, str(result)))
        data = _finish_child(proc, result)
        assert data["inherited"] == 0, i
        assert data["acquired"] == "acquired", i
        assert data["after"] == 0, i
    after = len(os.listdir(fd_dir))
    assert after == before, (before, after)
    assert list(la._OWN_CLAIMS) == [
        la._claim_path(tmp_path, parent_identity)]
    assert la._OWN_CLAIMS_PID == os.getpid()
    la._release_all_own_claims()
    assert not la._OWN_CLAIMS
    la._release_all_own_claims()  # idempotent, no deadlock
    assert la.acquire_post_claim(tmp_path, identity) == "acquired"
    la.release_post_claim(tmp_path, identity)

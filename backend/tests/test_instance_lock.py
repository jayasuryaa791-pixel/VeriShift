"""M2: one server process per database, enforced by app.services.instance_lock (OS-level file lock).

A real second process is needed to prove an OS lock, so these tests start small child PYTHON processes that load
only instance_lock.py (by file path: no app package, no settings, no .env). Nothing else runs on the host: no
COBOL, no candidate, no Docker, no Gemini.
"""
from __future__ import annotations

import os
import subprocess
import sys
import logging
import textwrap
import types
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from app import db as app_db
from app.main import StartupRecoveryError, app
from app.models import Project, Run, StageAttempt, utc_now
from app.services import instance_lock, orchestrator
from app.services.instance_lock import InstanceLockError, acquire, acquire_for_database, lock_path_for

MODULE = Path(instance_lock.__file__).resolve()

CHILD = textwrap.dedent("""
    import importlib.util, sys, time
    spec = importlib.util.spec_from_file_location("instance_lock_child", sys.argv[1])
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    from pathlib import Path
    path, mode = Path(sys.argv[2]), sys.argv[3]
    try:
        lock = mod.acquire(path, timeout=float(sys.argv[4]))
    except mod.InstanceLockError:
        print("BUSY", flush=True); sys.exit(0)
    print("ACQUIRED", flush=True)
    if mode == "probe":
        lock.release(); sys.exit(0)
    if mode == "hold":                      # hold until told to release (or killed)
        sys.stdin.readline(); lock.release(); print("RELEASED", flush=True); sys.stdin.readline()
    if mode == "release_after_1s":          # release while the process stays alive
        time.sleep(1.0); lock.release(); print("RELEASED", flush=True); time.sleep(30)
""")


def probe(path: Path, timeout: float = 0.0) -> str:
    """Can ANOTHER process take the lock right now?"""
    out = subprocess.run([sys.executable, "-c", CHILD, str(MODULE), str(path), "probe", str(timeout)],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout.strip()


class Holder:
    """A child process that holds the lock."""

    def __init__(self, path: Path, mode: str = "hold"):
        self.proc = subprocess.Popen([sys.executable, "-c", CHILD, str(MODULE), str(path), mode, "0"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        first = self.proc.stdout.readline().strip()
        assert first == "ACQUIRED", (first, self.proc.stderr.read()[-2000:] if first == "" else "")

    def release(self):
        self.proc.stdin.write("\n"); self.proc.stdin.flush()
        assert self.proc.stdout.readline().strip() == "RELEASED"

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=30)


@pytest.fixture
def lock_file(tmp_path):
    return tmp_path / "db" / "verishift.db.lock.db"


@pytest.fixture(autouse=True)
def no_leftover_locks():
    yield
    assert instance_lock._registry == {}, "a test left an in-process lock held"


# ---------------------------------------------------------------- the lock path

def test_every_spelling_of_one_database_maps_to_the_same_absolute_lock_file(tmp_path, monkeypatch):
    (tmp_path / "data" / "sub").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "data")
    target = (tmp_path / "data" / "app.db").resolve()
    spellings = [
        f"sqlite:///{target.as_posix()}",
        "sqlite:///./app.db",
        "sqlite:///app.db",
        "sqlite:///sub/../app.db",
        f"sqlite:///{(tmp_path / 'data' / 'sub' / '..' / 'app.db').as_posix()}",
    ]
    if os.name == "nt":
        spellings.append(f"sqlite:///{str(target).upper()}")      # case-insensitive file system
    paths = {os.path.normcase(str(lock_path_for(u))) for u in spellings}
    assert len(paths) == 1
    (only,) = paths
    assert Path(only).is_absolute()
    assert os.path.normcase(str(target.with_name("app.db.lock.db"))) == only


def test_different_databases_get_different_lock_files(tmp_path):
    a = lock_path_for(f"sqlite:///{(tmp_path / 'a.db').as_posix()}")
    b = lock_path_for(f"sqlite:///{(tmp_path / 'b.db').as_posix()}")
    c = lock_path_for(f"sqlite:///{(tmp_path / 'a.sqlite').as_posix()}")
    assert len({a, b, c}) == 3
    assert all(p.name.endswith(".lock.db") for p in (a, b, c))   # covered by the existing '*.db' ignore rule


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "sqlite:///file::memory:?uri=true"])
def test_in_memory_databases_need_no_lock(url, tmp_path):
    assert lock_path_for(url) is None
    lock = acquire_for_database(url)
    lock.release()
    lock.release()                                           # idempotent


def test_a_relative_url_resolves_against_the_working_directory_at_startup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert lock_path_for("sqlite:///./verishift.db") == Path(os.path.realpath(tmp_path)) / "verishift.db.lock.db"


# ---------------------------------------------------------------- the OS lock (real child processes)

def test_a_second_process_cannot_take_a_held_lock_until_it_is_released(lock_file):
    lock = acquire(lock_file, timeout=0)
    try:
        assert probe(lock_file) == "BUSY"
    finally:
        lock.release()
    assert probe(lock_file) == "ACQUIRED"


def test_the_os_releases_the_lock_when_the_holding_process_dies(lock_file):
    holder = Holder(lock_file)
    try:
        with pytest.raises(InstanceLockError):
            acquire(lock_file, timeout=0)
    finally:
        holder.kill()                                        # no release: the process just dies
    acquire(lock_file, timeout=5).release()


def test_an_explicit_release_frees_the_lock_while_the_holder_keeps_running(lock_file):
    holder = Holder(lock_file)
    try:
        holder.release()
        assert holder.proc.poll() is None                    # still alive
        acquire(lock_file, timeout=0).release()
    finally:
        holder.kill()


def test_the_retry_window_waits_for_a_holder_that_releases(lock_file):
    holder = Holder(lock_file, mode="release_after_1s")
    try:
        acquire(lock_file, timeout=10).release()             # succeeds after ~1 s, without the holder dying
        assert holder.proc.poll() is None
    finally:
        holder.kill()


def test_unlock_uses_the_locked_byte_range_whatever_the_file_position(lock_file):
    """msvcrt.locking locks/unlocks N bytes from the CURRENT position: release must seek back to the locked
    byte. Move the position first; if unlock targeted another range, the lock would stay held."""
    # Closing a file also drops its locks, so test unlock on a handle that STAYS OPEN: only a correct unlock of the
    # same range frees it (on Windows, unlocking a range that is not locked raises instead).
    handle = instance_lock._open_lock_file(lock_file)
    try:
        assert instance_lock._try_lock(handle)
        handle.seek(0, os.SEEK_END)
        handle.write(b"moved")                               # append mode: the position is now past byte 0
        handle.flush()
        assert probe(lock_file) == "BUSY"
        instance_lock._unlock(handle)
        assert not handle.closed
        assert probe(lock_file) == "ACQUIRED"                # freed by the unlock itself, the handle is still open
        assert instance_lock._try_lock(handle)               # and the same range can be locked again
        instance_lock._unlock(handle)
    finally:
        handle.close()
    lock = acquire(lock_file, timeout=0)                     # the public path: release() after moving the position
    held = instance_lock._registry[os.path.normcase(str(lock_file))]
    held.handle.seek(0, os.SEEK_END)
    lock.release()
    assert held.handle.closed and probe(lock_file) == "ACQUIRED"


def test_the_lock_file_is_initialised_and_never_truncated(lock_file):
    lock_file.parent.mkdir(parents=True)
    lock_file.write_bytes(b"")                               # an empty pre-existing file
    acquire(lock_file, timeout=0).release()
    assert lock_file.stat().st_size == 1                     # the locked byte now exists
    lock_file.write_bytes(b"existing content")
    acquire(lock_file, timeout=0).release()
    assert lock_file.read_bytes() == b"existing content"     # not truncated, nothing appended
    acquire(lock_file, timeout=0).release()                  # lock, unlock, lock again: same range each time
    assert probe(lock_file) == "ACQUIRED"


def test_the_lock_is_reference_counted_within_one_process(lock_file):
    first = acquire(lock_file, timeout=0)
    second = acquire(lock_file, timeout=0)                   # e.g. a nested lifespan in tests
    second.release()
    second.release()                                         # idempotent: does not drop the first holder
    assert probe(lock_file) == "BUSY"
    first.release()
    assert probe(lock_file) == "ACQUIRED"


def test_an_unopenable_lock_file_is_a_clear_error(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file")
    with pytest.raises(InstanceLockError, match="Cannot open the server lock file"):
        acquire(blocker / "x.lock.db", timeout=0)


# ---------------------------------------------------------------- the app lifespan

def app_lock_path() -> Path:
    return lock_path_for(app_db.engine.url)


@pytest.fixture
def active_runs():
    app_db.init_db()
    tag = uuid.uuid4().hex[:8]
    ids = {"queued": f"run_lock_q_{tag}", "running": f"run_lock_r_{tag}"}
    with app_db.SessionLocal() as s:
        s.add(Project(id=f"proj_lock_{tag}", name="lock", created_at=utc_now()))
        s.add(Run(id=ids["queued"], project_id=f"proj_lock_{tag}", status="queued", stage="queued",
                  created_at=utc_now()))
        s.add(Run(id=ids["running"], project_id=f"proj_lock_{tag}", status="running", stage="verifying",
                  created_at=utc_now(), started_at=utc_now()))
        s.commit()
    return ids


def states(ids):
    with app_db.SessionLocal() as s:
        return {k: (s.get(Run, rid).status, s.query(StageAttempt).filter_by(run_id=rid).count())
                for k, rid in ids.items()}


def test_the_app_lock_sits_next_to_the_test_database():
    assert app_lock_path() == Path(os.path.realpath(app_db.engine.url.database)).with_name("test.db.lock.db")


def test_startup_is_refused_while_another_process_holds_the_lock_and_no_run_is_touched(active_runs, monkeypatch):
    monkeypatch.setattr(instance_lock, "ACQUIRE_TIMEOUT_SECONDS", 0.3)
    holder = Holder(app_lock_path())
    try:
        with pytest.raises(InstanceLockError, match="one server process per database"):
            with TestClient(app):
                pass
        assert states(active_runs) == {"queued": ("queued", 0), "running": ("running", 0)}
    finally:
        holder.kill()


def test_startup_takes_the_lock_and_shutdown_releases_it(active_runs):
    with TestClient(app):
        assert probe(app_lock_path()) == "BUSY"
        assert states(active_runs) == {"queued": ("failed", 1), "running": ("failed", 1)}
    assert probe(app_lock_path()) == "ACQUIRED"
    with TestClient(app):                                    # a second start in the same process works
        pass


def test_a_recovery_failure_prevents_startup_and_releases_the_lock(monkeypatch):
    monkeypatch.setattr(orchestrator, "recover_interrupted_runs",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database unavailable")))
    with pytest.raises(StartupRecoveryError) as info:
        with TestClient(app):
            pass
    assert info.value.__context__ is None and info.value.__cause__ is None
    assert probe(app_lock_path()) == "ACQUIRED"


def test_an_init_db_failure_releases_the_lock(monkeypatch):
    monkeypatch.setattr(app_db, "init_db", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cannot create")))
    with pytest.raises(RuntimeError, match="cannot create"):
        with TestClient(app):
            pass
    assert probe(app_lock_path()) == "ACQUIRED"


# ---------------------------------------------------------------- F1: non-SQLite databases are refused

@pytest.mark.parametrize("url", ["postgresql://user:pw-SECRET@db.example/verishift",
                                 "postgresql+psycopg://user:pw-SECRET@DB.example:5432/verishift",
                                 "mysql+pymysql://user:pw-SECRET@localhost/verishift"])
def test_a_non_sqlite_database_is_refused_rather_than_given_an_unreliable_lock(url, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(InstanceLockError, match="supports SQLite only") as info:
        lock_path_for(url)
    assert "pw-SECRET" not in str(info.value)                # the URL (and its password) is not echoed
    with pytest.raises(InstanceLockError, match="supports SQLite only"):
        acquire_for_database(url, timeout=0)
    assert list(tmp_path.iterdir()) == []                    # no lock file was created anywhere here


def test_startup_is_refused_for_a_non_sqlite_database_and_no_run_is_touched(active_runs, monkeypatch):
    monkeypatch.setattr(app_db, "engine", types.SimpleNamespace(url=make_url("postgresql://u:pw@db.example/v")))
    with pytest.raises(InstanceLockError, match="supports SQLite only"):
        with TestClient(app):
            pass
    monkeypatch.undo()
    assert states(active_runs) == {"queued": ("queued", 0), "running": ("running", 0)}
    assert probe(app_lock_path()) == "ACQUIRED"              # nothing was taken


# ---------------------------------------------------------------- F2: only the first holder runs recovery

def test_only_the_first_acquisition_in_a_process_is_the_first_holder(lock_file):
    outer = acquire(lock_file, timeout=0)
    inner = acquire(lock_file, timeout=0)
    assert (outer.first, inner.first) == (True, False)
    inner.release()
    again = acquire(lock_file, timeout=0)                    # still held by `outer`: not first
    assert again.first is False
    again.release()
    outer.release()
    fresh = acquire(lock_file, timeout=0)                    # taken anew after the last release: first again
    assert fresh.first is True
    fresh.release()


def test_an_in_memory_database_is_reference_counted_too():
    outer = acquire_for_database("sqlite://")
    inner = acquire_for_database("sqlite:///:memory:")
    assert (outer.first, inner.first) == (True, False)
    inner.release()
    outer.release()
    fresh = acquire_for_database("sqlite://")
    assert fresh.first is True
    fresh.release()


def test_a_nested_lifespan_never_runs_recovery(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    calls = []
    real_recover = orchestrator.recover_interrupted_runs
    monkeypatch.setattr(orchestrator, "recover_interrupted_runs", lambda *a, **k: calls.append(1) or real_recover())
    with TestClient(app):                                    # outer lifespan: first holder, recovers once
        assert calls == [1]
        tag = uuid.uuid4().hex[:8]                           # work the outer process is doing "right now"
        ids = {"queued": f"run_live_q_{tag}", "running": f"run_live_r_{tag}"}
        with app_db.SessionLocal() as s:
            s.add(Project(id=f"proj_live_{tag}", name="live", created_at=utc_now()))
            s.add(Run(id=ids["queued"], project_id=f"proj_live_{tag}", status="queued", stage="queued",
                      created_at=utc_now()))
            s.add(Run(id=ids["running"], project_id=f"proj_live_{tag}", status="running", stage="verifying",
                      created_at=utc_now(), started_at=utc_now()))
            s.commit()
        with TestClient(app) as inner:                       # nested lifespan in the same process
            assert inner.get("/healthz").json() == {"status": "ok"}
            assert calls == [1]                              # recovery NOT run again
            assert states(ids) == {"queued": ("queued", 0), "running": ("running", 0)}
        assert "startup recovery skipped" in caplog.text
        assert states(ids) == {"queued": ("queued", 0), "running": ("running", 0)}
        assert probe(app_lock_path()) == "BUSY"             # the nested exit did not release the outer's lock
    assert probe(app_lock_path()) == "ACQUIRED"
    with TestClient(app):                                    # a later, non-nested start is first again: recovers
        assert calls == [1, 1]
        assert states(ids) == {"queued": ("failed", 1), "running": ("failed", 1)}

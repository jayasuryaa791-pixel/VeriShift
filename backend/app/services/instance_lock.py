"""MVP constraint: ONE VeriShift server process per database.

Runs execute in-process (FastAPI BackgroundTasks) and some state is process-local (routes._CODE_VERSIONS), so a
second server process sharing the database would split that state, and its startup recovery would fail runs the
first process is still executing. The app lifespan therefore takes an exclusive OS-level lock on a file next to the
database before touching any run, and refuses to start without it.

- The OS releases the lock when the process exits for ANY reason (shutdown, crash, kill), so a leftover lock file
  never blocks a restart. The file itself is left in place; only the lock on it matters.
- The lock file path is derived from the database file's absolute, normalised path, so every spelling of the same
  database (relative, '..', different case on Windows) maps to the same lock file.
- Same host only: a lock on a network share, or a database used from another machine, is not covered.
- SQLite only. A server database (PostgreSQL, ...) has no local file to identify it reliably (URL spellings differ,
  other hosts and containers cannot see a local lock), so a non-SQLite DATABASE_URL is refused instead of being
  given a lock that might protect nothing.
- `InstanceLock.first` is True only for the first holder in this process. A nested lifespan in the same process
  (tests, or an app embedded twice) shares the lock but must NOT run startup recovery: the first holder may be
  executing runs right now.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from sqlalchemy.engine import URL, make_url

log = logging.getLogger(__name__)

ACQUIRE_TIMEOUT_SECONDS = 5.0   # covers `uvicorn --reload`, where the old process may still be exiting
_POLL_SECONDS = 0.1
_LOCK_OFFSET = 0                 # the byte range locked on Windows: 1 byte at offset 0, for lock AND unlock
_LOCK_LENGTH = 1

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class InstanceLockError(RuntimeError):
    """Another live process holds the lock for this database, the lock file cannot be opened, or the database is
    not SQLite (unsupported by this MVP)."""


_IN_MEMORY_KEY = "<in-memory sqlite>"   # registry key for an in-memory database: no file, but still ref-counted


def lock_path_for(database_url: str | URL) -> Path | None:
    """The lock file for a SQLite database, or None for an in-memory one (never shared between processes).
    Raises InstanceLockError for any other database backend."""
    url = make_url(database_url) if isinstance(database_url, str) else database_url
    if url.get_backend_name() != "sqlite":
        raise InstanceLockError(
            f"Unsupported DATABASE_URL backend '{url.get_backend_name()}': this MVP supports SQLite only, because "
            "its one-server-process guarantee relies on a lock file next to the database file."
        )
    database = url.database or ""
    if database in ("", ":memory:") or database.startswith("file::memory:") or url.query.get("mode") == "memory":
        return None
    if database.startswith("file:"):                      # sqlite URI filename
        database = database[len("file:"):].split("?", 1)[0]
    db_path = Path(os.path.realpath(Path(database).expanduser().absolute()))
    # '<name>.lock.db': the repository's existing '*.db' ignore rule covers it.
    return db_path.with_name(db_path.name + ".lock.db")


def _key(path: Path | None) -> str:
    return _IN_MEMORY_KEY if path is None else os.path.normcase(str(path))


class _HeldLock:
    def __init__(self, path: Path | None, handle) -> None:   # handle is None for an in-memory database
        self.path = path
        self.handle = handle
        self.refs = 1


_registry: dict[str, _HeldLock] = {}
_registry_guard = threading.Lock()


def _try_lock(handle) -> bool:
    if os.name == "nt":
        handle.seek(_LOCK_OFFSET)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, _LOCK_LENGTH)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(handle) -> None:
    if os.name == "nt":
        handle.seek(_LOCK_OFFSET)    # msvcrt unlocks from the CURRENT position: same offset and length as locked
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, _LOCK_LENGTH)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _open_lock_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")       # creates the file if missing; never truncates one another process may hold
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() < _LOCK_OFFSET + _LOCK_LENGTH:
            # Make the locked byte exist. In append mode this write lands at the end, after any byte another
            # process may already have locked, so it can never collide with a held lock.
            handle.write(b"\0")
            handle.flush()
    except BaseException:
        handle.close()
        raise
    return handle


class InstanceLock:
    """A held lock. release() is idempotent; the lock is reference-counted within one process, because the app's
    lifespan can be entered more than once by the same process (tests). `first` is True only for the holder that
    actually took it (refs went 0 -> 1); only that holder may run startup recovery."""

    def __init__(self, path: Path | None, first: bool) -> None:
        self.path = path
        self.first = first
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        with _registry_guard:
            held = _registry.get(_key(self.path))
            if held is None:
                return
            held.refs -= 1
            if held.refs > 0:
                return
            del _registry[_key(self.path)]
            if held.handle is None:          # in-memory database: nothing to unlock
                return
            try:
                _unlock(held.handle)
            except OSError:
                log.warning("Could not unlock %s explicitly; closing the file releases it", held.path)
            finally:
                held.handle.close()


def acquire(path: Path | None, timeout: float | None = None) -> InstanceLock:
    """Take the lock at `path` (None: nothing to lock), retrying for up to `timeout` seconds (default
    ACQUIRE_TIMEOUT_SECONDS, read at call time)."""
    if timeout is None:
        timeout = ACQUIRE_TIMEOUT_SECONDS
    key = _key(path)
    with _registry_guard:
        held = _registry.get(key)
        if held is not None:
            held.refs += 1
            return InstanceLock(path, first=False)
        if path is None:                      # in-memory database: no OS lock, but ref-counted like any other
            _registry[key] = _HeldLock(None, None)
            return InstanceLock(None, first=True)
        try:
            handle = _open_lock_file(path)
        except OSError as exc:
            raise InstanceLockError(f"Cannot open the server lock file {path}: {type(exc).__name__}") from None
        deadline = time.monotonic() + max(timeout, 0.0)
        try:
            while not _try_lock(handle):
                if time.monotonic() >= deadline:
                    raise InstanceLockError(
                        f"Another VeriShift server process is using this database (lock file {path} is held). "
                        "This MVP supports one server process per database: stop the other process, or do not "
                        "start several workers."
                    )
                time.sleep(_POLL_SECONDS)
        except BaseException:
            handle.close()
            raise
        _registry[key] = _HeldLock(path, handle)
    return InstanceLock(path, first=True)


def acquire_for_database(database_url: str | URL, timeout: float | None = None) -> InstanceLock:
    """Take the lock for this database. Raises InstanceLockError for a non-SQLite URL (before taking anything)."""
    return acquire(lock_path_for(database_url), timeout)

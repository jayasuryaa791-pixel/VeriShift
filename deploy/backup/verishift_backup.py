#!/usr/bin/env python3
"""VeriShift backup, verification and restore (deployment layout B; see deploy/README.md).

    verishift_backup.py --env-file /etc/verishift/verishift.env backup --dest /var/backups/verishift --keep 14
    verishift_backup.py list   --dest /var/backups/verishift
    verishift_backup.py verify /var/backups/verishift/verishift-20261212T031500Z
    verishift_backup.py --env-file /etc/verishift/verishift.env restore /var/backups/verishift/verishift-... [--yes]

What a backup is: one directory `verishift-<UTC timestamp>/` holding
  verishift.db        a consistent copy of the SQLite database, made with SQLite's online backup API while the
                      backend keeps running (committed data only; a transaction in progress is not included)
  artifacts.tar.gz    the whole ARTIFACTS_DIR (uploads, test inputs, code snapshots, runner evidence), with owners
                      and modes
  manifest.json       written last: sizes, SHA-256 of both files, the database integrity check, row counts, the
                      source paths and the code commit
It is assembled in `.partial-<name>/` and renamed only when complete, so a crash never leaves something that looks
like a backup. The database is copied FIRST, then the artifacts are archived, and the pair is then CHECKED: every
artifact path stored in the copied database (ARTIFACT_PATH_COLUMNS) must name a regular file in the archive. If one
is missing (an artifact disappeared between the two steps), the whole backup is discarded and taken again once; if
it still fails, no backup is created and the command fails. `verify` (and therefore `restore`) applies the same
check, so a backup without that pairing is never accepted.

Settings: DATABASE_URL and ARTIFACTS_DIR, taken from --env-file (only those two keys are read; secrets in the same
file are ignored) or else from the environment. Both must be absolute, as in production. Only SQLite is supported,
like the backend itself.

Restore refuses to run while the backend is up: it takes the backend's own single-instance lock (the
`<database>.lock.db` file), which a running backend holds. Nothing is deleted: the current database (with any
journal) and artifact directory are renamed to `*.pre-restore-<timestamp>` first. Without --yes it only prints the
plan.

Runs with the backend's virtualenv Python (it reuses backend/app/services/instance_lock.py) on Python 3.12+.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import ntpath
import os
import posixpath
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

from sqlalchemy.engine import make_url  # noqa: E402

from app.services.instance_lock import InstanceLockError, acquire, lock_path_for  # noqa: E402

FORMAT_VERSION = 1
DB_FILE = "verishift.db"
ARCHIVE_FILE = "artifacts.tar.gz"
MANIFEST_FILE = "manifest.json"
ARCHIVE_ROOT = "artifacts"
NAME_RE = re.compile(r"^verishift-\d{8}T\d{6}Z$")
DEST_LOCK = ".backup.lock"
SQLITE_SIDE_FILES = ("-journal", "-wal", "-shm")   # must never sit next to a restored database
SETTING_KEYS = ("DATABASE_URL", "ARTIFACTS_DIR")
REFERENCE_ATTEMPTS = 2     # a backup whose database references artifacts missing from its archive is retried once
# Every column in which the backend stores the path of a file under ARTIFACTS_DIR (backend/app/models/entities.py).
# backend/tests/test_backup_tool.py fails if the models gain a path column that is not listed here.
ARTIFACT_PATH_COLUMNS = (
    ("files", "path"),
    ("gemini_calls", "artifact_path"),
    ("code_versions", "source_path"),
    ("test_cases", "input_path"),
    ("verification_attempts", "candidate_path"),
    ("verification_attempts", "error_path"),
    ("executions", "runner_json_path"),
    ("comparisons", "diff_path"),
)


class BackupError(RuntimeError):
    """A failure with a message meant for the operator."""


# ------------------------------------------------------------------------------------------------- settings


def read_env_file(path: Path) -> dict[str, str]:
    """DATABASE_URL and ARTIFACTS_DIR from an env file, parsed like backend/app/config.py. Other keys are skipped
    without being kept, so secrets in the same file never reach this process's data."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in SETTING_KEYS:
            values[key] = value.strip().strip('"').strip("'")
    return values


class Settings:
    def __init__(self, database_url: str, artifacts_dir: str) -> None:
        url = make_url(database_url)
        if url.get_backend_name() != "sqlite":
            raise BackupError(f"only SQLite is supported, DATABASE_URL uses '{url.get_backend_name()}'")
        lock = lock_path_for(url)
        if lock is None:
            raise BackupError("DATABASE_URL names an in-memory database; there is nothing to back up")
        if not Path(url.database or "").is_absolute():
            raise BackupError(f"DATABASE_URL must use an absolute path, got {url.database!r}")
        if not Path(artifacts_dir).is_absolute():
            raise BackupError(f"ARTIFACTS_DIR must be absolute, got {artifacts_dir!r}")
        self.database_url = database_url
        self.lock_path = lock
        self.db_path = lock.with_name(lock.name[: -len(".lock.db")])   # same resolution as the backend's lock
        self.artifacts_dir = Path(os.path.realpath(artifacts_dir))
        # The backend stores paths under ARTIFACTS_DIR as configured (not resolved); both forms are accepted.
        self.artifacts_dir_configured = os.path.normpath(artifacts_dir)

    @property
    def artifact_roots(self) -> list[str]:
        return list(dict.fromkeys([str(self.artifacts_dir), self.artifacts_dir_configured]))


def load_settings(env_file: Path | None) -> Settings:
    source = read_env_file(env_file) if env_file else {k: os.environ[k] for k in SETTING_KEYS if k in os.environ}
    missing = [k for k in SETTING_KEYS if not source.get(k)]
    if missing:
        where = str(env_file) if env_file else "the environment"
        raise BackupError(f"{', '.join(missing)} not set in {where}")
    return Settings(source["DATABASE_URL"], source["ARTIFACTS_DIR"])


# ------------------------------------------------------------------------------------------------- helpers


def _utc_stamp(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync(path: Path) -> None:
    is_dir = path.is_dir()
    if os.name == "nt" and is_dir:
        return                                   # directories cannot be fsynced on Windows
    # Files: read-write, because Windows refuses to flush a read-only handle. Directories: read-only (POSIX).
    fd = os.open(path, os.O_RDONLY if is_dir else os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private(path: Path, mode: int) -> None:
    if os.name != "nt":
        os.chmod(path, mode)


def _same_path(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _git_commit() -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=10, check=True)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _check_database(path: Path) -> dict:
    con = sqlite3.connect(path)
    try:
        integrity = [r[0] for r in con.execute("PRAGMA integrity_check")]
        fk_violations = len(con.execute("PRAGMA foreign_key_check").fetchall())
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        rows = {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        con.close()
    return {"integrity_check": integrity, "foreign_key_violations": fk_violations, "row_counts": rows}


def complete_backups(dest: Path) -> list[Path]:
    """Complete backups in `dest`, oldest first. Anything else in the directory is never touched."""
    if not dest.is_dir():
        return []
    found = [p for p in dest.iterdir()
             if NAME_RE.match(p.name) and p.is_dir() and not p.is_symlink() and (p / MANIFEST_FILE).is_file()]
    return sorted(found, key=lambda p: p.name)


# ------------------------------------------------------------------------------------------------- references


def _path_flavor(root: str):
    """posixpath for '/...' roots, ntpath otherwise: a backup is judged by the path rules of the system it was
    taken on, wherever `verify` runs."""
    return posixpath if root.startswith("/") else ntpath


def artifact_member_name(value: object, roots: list[str]) -> tuple[str | None, str | None]:
    """(archive member name, None) for a stored path inside one of `roots`, else (None, reason).

    Purely lexical: nothing is looked up on this machine's filesystem, so symlinks or files that happen to exist
    here cannot redirect the check. '..' segments are collapsed BEFORE the containment test, and containment
    requires the root followed by a separator, so '<root>/../x' and '<root>-other/x' are both outside."""
    if not isinstance(value, str):
        return None, f"not a text path ({type(value).__name__})"
    if "\x00" in value:
        return None, "contains a NUL byte"
    absolute = False
    for root in roots:
        pm = _path_flavor(root)
        # Explicit rule, identical on every Python version: Windows paths need a drive or UNC share (ntpath.isabs
        # accepts '/x' on 3.12 but not on 3.13+), POSIX paths start with '/'.
        if not (pm.isabs(value) and (pm is posixpath or pm.splitdrive(value)[0])):
            continue
        absolute = True
        norm_root = pm.normcase(pm.normpath(root)).rstrip(pm.sep)
        norm_value = pm.normcase(pm.normpath(value))
        prefix = norm_root + pm.sep
        if not norm_value.startswith(prefix):
            continue
        parts = norm_value[len(prefix):].split(pm.sep)
        if not parts or any(p in ("", ".", "..") for p in parts):      # defensive: normpath removes these
            return None, "unsafe path inside ARTIFACTS_DIR"
        return "/".join([ARCHIVE_ROOT, *parts]), None
    return None, ("outside ARTIFACTS_DIR" if absolute else "not an absolute path")


def archive_file_names(archive: Path) -> set[str]:
    """Names of the regular-file members of an artifact archive."""
    with tarfile.open(archive, "r:gz") as tar:
        return {m.name for m in tar.getmembers() if m.isreg()}


def reference_problems(db_file: Path, roots: list[str], file_names: set[str]) -> tuple[int, list[str]]:
    """(references checked, problems): every non-null, non-empty value in ARTIFACT_PATH_COLUMNS of the database
    copy must name a regular file inside the archive. Tables or columns absent from an older schema are skipped."""
    case_insensitive = _path_flavor(roots[0]) is ntpath
    present = {n.lower() for n in file_names} if case_insensitive else set(file_names)
    con = sqlite3.connect(f"{Path(db_file).as_uri()}?mode=ro", uri=True)
    checked, problems = 0, []
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table, column in ARTIFACT_PATH_COLUMNS:
            if table not in tables or column not in {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}:
                continue
            for (value,) in con.execute(
                    f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL AND "{column}" <> \'\''):
                checked += 1
                member, reason = artifact_member_name(value, roots)
                if member is not None and (member.lower() if case_insensitive else member) not in present:
                    reason = "missing from the archive"
                if reason:
                    problems.append(f"{table}.{column} {value!r}: {reason}")
    finally:
        con.close()
    return checked, problems


# ------------------------------------------------------------------------------------------------- backup


def _copy_database(db_path: Path, target: Path) -> None:
    if not db_path.is_file():
        raise BackupError(f"database not found: {db_path}")
    # Read-only: this process can never modify or create the live database. timeout: wait for a writer to finish.
    src = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)                       # one step: a consistent snapshot of committed data
    finally:
        dst.close()
        src.close()


def _archive_artifacts(root: Path, target: Path) -> dict:
    """Write `root` as a gzip tar with members under ARCHIVE_ROOT/. Regular files are read whole before their
    header is written, so a file changing during the backup cannot corrupt the archive. Files that disappear
    between listing and reading (unreferenced code files the backend removes) are listed in `vanished`."""
    if not root.is_dir():
        raise BackupError(f"ARTIFACTS_DIR not found: {root}")
    stats = {"files": 0, "dirs": 0, "symlinks": 0, "bytes": 0, "vanished": []}
    with tarfile.open(target, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        def add(path: Path, arcname: str) -> None:
            try:
                info = tar.gettarinfo(str(path), arcname=arcname)
                if info is None:                       # sockets and other unarchivable types
                    return
                if info.isreg():
                    data = path.read_bytes()
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
                    stats["files"] += 1
                    stats["bytes"] += len(data)
                else:
                    tar.addfile(info)
                    if info.isdir():
                        stats["dirs"] += 1
                    elif info.issym():
                        stats["symlinks"] += 1
            except FileNotFoundError:
                stats["vanished"].append(arcname)

        add(root, ARCHIVE_ROOT)
        for dirpath, dirnames, filenames in os.walk(root):     # does not follow symlinked directories
            dirnames.sort()
            base = Path(dirpath)
            rel = base.relative_to(root)
            for name in dirnames + sorted(filenames):
                add(base / name, (Path(ARCHIVE_ROOT) / rel / name).as_posix())
    return stats


def backup(settings: Settings, dest: Path, keep: int, now: dt.datetime | None = None) -> dict:
    if keep < 1:
        raise BackupError("--keep must be at least 1")
    fixed_now = now
    dest.mkdir(parents=True, exist_ok=True)
    _private(dest, 0o700)
    try:
        dest_lock = acquire(dest / DEST_LOCK, timeout=0)
    except InstanceLockError:
        raise BackupError(f"another backup or restore is using {dest}") from None
    try:
        for stale in dest.glob(".partial-*"):           # left by a crash; we hold the lock, so none is active
            shutil.rmtree(stale)
        roots = settings.artifact_roots
        for attempt in range(1, REFERENCE_ATTEMPTS + 1):
            now = fixed_now or dt.datetime.now(dt.timezone.utc)  # one clock reading for the name and manifest
            name = f"verishift-{_utc_stamp(now)}"
            final = dest / name
            if final.exists():
                raise BackupError(f"{final} already exists")
            work = dest / f".partial-{name}"
            work.mkdir()
            _private(work, 0o700)

            _copy_database(settings.db_path, work / DB_FILE)
            db_check = _check_database(work / DB_FILE)
            if db_check["integrity_check"] != ["ok"]:
                raise BackupError(
                    f"the database copy failed its integrity check: {db_check['integrity_check'][:5]}")
            artifacts = _archive_artifacts(settings.artifacts_dir, work / ARCHIVE_FILE)

            # The copied database and the archive must form a pair: every artifact the database references must
            # be in the archive. A miss means an artifact disappeared between the two steps; the whole backup is
            # discarded (never renamed to a complete backup) and taken again once.
            checked, ref_problems = reference_problems(work / DB_FILE, roots, archive_file_names(work / ARCHIVE_FILE))
            if not ref_problems:
                break
            shutil.rmtree(work)
            summary = "\n  ".join(ref_problems[:20]) + (
                f"\n  ... and {len(ref_problems) - 20} more" if len(ref_problems) > 20 else "")
            if attempt < REFERENCE_ATTEMPTS:
                print(f"WARNING: attempt {attempt}: the database copy references {len(ref_problems)} artifact(s) "
                      f"missing from the archive; retrying the whole backup:\n  {summary}", file=sys.stderr)
                continue
            raise BackupError(f"after {REFERENCE_ATTEMPTS} attempts the database copy still references "
                              f"{len(ref_problems)} artifact(s) missing from the archive; no backup was created:"
                              f"\n  {summary}")

        manifest = {
            "format_version": FORMAT_VERSION,
            "name": name,
            "created_at": now.isoformat(timespec="seconds"),
            "host": socket.gethostname(),
            "code_commit": _git_commit(),
            "source": {"database_path": str(settings.db_path), "artifacts_dir": str(settings.artifacts_dir),
                       "artifacts_dir_configured": settings.artifacts_dir_configured},
            "database": {"file": DB_FILE, "bytes": (work / DB_FILE).stat().st_size,
                         "sha256": _sha256(work / DB_FILE), "sqlite_version": sqlite3.sqlite_version, **db_check},
            "artifacts": {"file": ARCHIVE_FILE, "bytes": (work / ARCHIVE_FILE).stat().st_size,
                          "sha256": _sha256(work / ARCHIVE_FILE), **artifacts},
            "references": {"checked": checked, "attempts": attempt},
        }
        (work / MANIFEST_FILE).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        for f in (DB_FILE, ARCHIVE_FILE, MANIFEST_FILE):
            _private(work / f, 0o600)
            _fsync(work / f)
        os.replace(work, final)
        _fsync(dest)

        removed = []
        for old in complete_backups(dest)[:-keep]:
            shutil.rmtree(old)
            removed.append(old.name)
        return {"backup": str(final), "removed": removed, "database_bytes": manifest["database"]["bytes"],
                "artifact_files": artifacts["files"], "vanished": len(artifacts["vanished"]),
                "references_checked": checked, "attempts": attempt}
    finally:
        dest_lock.release()


# ------------------------------------------------------------------------------------------------- verify


def verify(backup_dir: Path) -> tuple[dict, list[str]]:
    """(manifest, problems). An empty problem list means the backup is complete and intact."""
    problems: list[str] = []
    try:
        manifest = json.loads((backup_dir / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"manifest unreadable: {type(exc).__name__}: {exc}"]
    if manifest.get("format_version") != FORMAT_VERSION:
        problems.append(f"unsupported format_version {manifest.get('format_version')!r}")
        return manifest, problems
    for key in ("database", "artifacts"):
        entry = manifest[key]
        path = backup_dir / entry["file"]
        if not path.is_file():
            problems.append(f"{entry['file']} missing")
        elif _sha256(path) != entry["sha256"]:
            problems.append(f"{entry['file']} does not match its SHA-256 in the manifest")
    if problems:
        return manifest, problems
    check = _check_database(backup_dir / DB_FILE)
    if check["integrity_check"] != ["ok"]:
        problems.append(f"database integrity check: {check['integrity_check'][:5]}")
    file_names: set[str] | None = None
    try:
        with tarfile.open(backup_dir / ARCHIVE_FILE, "r:gz") as tar:
            file_names = set()
            for m in tar.getmembers():
                parts = Path(m.name).parts
                if m.name.startswith(("/", "\\")) or ".." in parts or not parts or parts[0] != ARCHIVE_ROOT:
                    problems.append(f"archive member outside {ARCHIVE_ROOT}/: {m.name!r}")
                if m.isreg():
                    file_names.add(m.name)
            if len(file_names) != manifest["artifacts"]["files"]:
                problems.append(f"archive holds {len(file_names)} files, manifest says "
                                f"{manifest['artifacts']['files']}")
    except (OSError, tarfile.TarError, EOFError) as exc:
        problems.append(f"artifact archive unreadable: {type(exc).__name__}: {exc}")
        file_names = None
    if file_names is not None:
        # Same pairing check as at backup time, with the roots recorded in the manifest (older manifests have
        # only the resolved one).
        src = manifest.get("source", {})
        roots = list(dict.fromkeys(r for r in (src.get("artifacts_dir"), src.get("artifacts_dir_configured")) if r))
        if not roots:
            problems.append("manifest records no artifacts directory; references cannot be checked")
        else:
            _, ref_problems = reference_problems(backup_dir / DB_FILE, roots, file_names)
            problems += [f"reference: {p}" for p in ref_problems]
    return manifest, problems


# ------------------------------------------------------------------------------------------------- restore


def _ownership(path: Path, fallback: Path) -> tuple[int, int, int]:
    st = (path if path.exists() else fallback).stat()
    mode = st.st_mode & 0o777 if path.exists() else 0o644
    return st.st_uid, st.st_gid, mode


def restore(settings: Settings, backup_dir: Path, yes: bool, allow_path_change: bool,
            out=sys.stdout) -> int:
    manifest, problems = verify(backup_dir)
    if problems:
        raise BackupError("backup failed verification, nothing restored:\n  " + "\n  ".join(problems))
    src = manifest["source"]
    moved = []
    if not (_same_path(src["database_path"], settings.db_path)
            and _same_path(src["artifacts_dir"], settings.artifacts_dir)):
        msg = (f"backup was taken from {src['database_path']} and {src['artifacts_dir']}, current settings are "
               f"{settings.db_path} and {settings.artifacts_dir}. The database stores absolute artifact paths, so "
               "they would point at the old location.")
        if not allow_path_change:
            raise BackupError(msg + " Use --allow-path-change only if you know those paths are handled.")
        print("WARNING: " + msg, file=out)

    stamp = _utc_stamp()
    suffix = f".pre-restore-{stamp}"
    print(f"Restore {backup_dir.name} (taken {manifest['created_at']} on {manifest['host']}, "
          f"code {manifest.get('code_commit') or 'unknown'}):", file=out)
    print(f"  database   {settings.db_path}  <- {DB_FILE} ({manifest['database']['bytes']} bytes)", file=out)
    print(f"  artifacts  {settings.artifacts_dir}  <- {ARCHIVE_FILE} ({manifest['artifacts']['files']} files)",
          file=out)
    print(f"  current database, journal files and artifact directory are kept as *{suffix}", file=out)
    if not yes:
        print("Nothing changed. Stop verishift-backend, then re-run with --yes.", file=out)
        return 2

    try:
        dest_lock = acquire(backup_dir.parent / DEST_LOCK, timeout=0)
    except InstanceLockError:
        raise BackupError(f"a backup is running in {backup_dir.parent}; try again when it has finished") from None
    try:
        try:
            instance = acquire(settings.lock_path, timeout=0)
        except InstanceLockError:
            raise BackupError("the backend is running (its instance lock is held). Stop it first: "
                              "systemctl stop verishift-backend") from None
        try:
            db, arts = settings.db_path, settings.artifacts_dir
            db.parent.mkdir(parents=True, exist_ok=True)
            arts.parent.mkdir(parents=True, exist_ok=True)
            db_uid, db_gid, db_mode = _ownership(db, db.parent)

            # 1. Stage everything next to its final place; the live files are untouched until step 2.
            staging = arts.parent / f".restore-{stamp}"
            db_tmp = db.with_name(f".{db.name}.restore-{stamp}")
            staging.mkdir()
            try:
                with tarfile.open(backup_dir / ARCHIVE_FILE, "r:gz") as tar:
                    # "tar" filter: refuses absolute paths and paths leaving the target, keeps owners (as root)
                    # and modes, which the runner relies on (files read by uid 10001 through the "other" bits).
                    tar.extractall(staging, filter="tar", numeric_owner=True)
                shutil.copyfile(backup_dir / DB_FILE, db_tmp)
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    os.chown(db_tmp, db_uid, db_gid)
                _private(db_tmp, db_mode)
                _fsync(db_tmp)
                if _check_database(db_tmp)["integrity_check"] != ["ok"]:
                    raise BackupError(f"staged database {db_tmp} failed its integrity check")
            except BaseException as exc:
                shutil.rmtree(staging, ignore_errors=True)
                db_tmp.unlink(missing_ok=True)
                if isinstance(exc, (tarfile.TarError, OSError)):
                    raise BackupError(f"staging failed, live data untouched: {type(exc).__name__}: {exc}") from exc
                raise

            # 2. Swap. A leftover journal would be replayed onto the restored file, so it is moved aside too.
            for side in ("", *SQLITE_SIDE_FILES):
                p = db.with_name(db.name + side)
                if p.exists():
                    p.rename(p.with_name(p.name + suffix))
                    moved.append(str(p.with_name(p.name + suffix)))
            os.replace(db_tmp, db)
            if arts.exists():
                arts.rename(arts.with_name(arts.name + suffix))
                moved.append(str(arts.with_name(arts.name + suffix)))
            os.replace(staging / ARCHIVE_ROOT, arts)
            staging.rmdir()
            _fsync(db.parent)
            _fsync(arts.parent)
        finally:
            instance.release()
    finally:
        dest_lock.release()
    print("Restored. Previous data kept at:", file=out)
    for m in moved:
        print(f"  {m}", file=out)
    print("Start the backend (systemctl start verishift-backend), check it, then delete those copies.", file=out)
    return 0


# ------------------------------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--env-file", type=Path, help="read DATABASE_URL and ARTIFACTS_DIR from this file")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="make a backup and apply retention")
    b.add_argument("--dest", type=Path, required=True)
    b.add_argument("--keep", type=int, default=14, help="complete backups to keep (default 14)")
    ls = sub.add_parser("list", help="list complete backups, oldest first")
    ls.add_argument("--dest", type=Path, required=True)
    v = sub.add_parser("verify", help="check a backup's checksums, database and archive")
    v.add_argument("backup_dir", type=Path)
    r = sub.add_parser("restore", help="restore a backup (backend must be stopped)")
    r.add_argument("backup_dir", type=Path)
    r.add_argument("--yes", action="store_true", help="really restore; without it only the plan is printed")
    r.add_argument("--allow-path-change", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "backup":
            print(json.dumps(backup(load_settings(a.env_file), a.dest, a.keep)))
        elif a.cmd == "list":
            for p in complete_backups(a.dest):
                m = json.loads((p / MANIFEST_FILE).read_text(encoding="utf-8"))
                print(f"{p.name}  db={m['database']['bytes']}B  files={m['artifacts']['files']}  "
                      f"code={(m.get('code_commit') or 'unknown')[:12]}")
        elif a.cmd == "verify":
            manifest, problems = verify(a.backup_dir)
            for p in problems:
                print(f"PROBLEM: {p}")
            if problems:
                return 1
            print(f"OK: {a.backup_dir.name} ({manifest['artifacts']['files']} artifact files)")
        else:
            return restore(load_settings(a.env_file), a.backup_dir, a.yes, a.allow_path_change)
    except BackupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

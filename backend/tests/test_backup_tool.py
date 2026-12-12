"""deploy/backup/verishift_backup.py: online backup, retention, verification and restore, on temporary data only.

Locks held by "another process" are taken by a real child process: within one process the backend's instance lock
is reference-counted, so it would not refuse.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TOOL_PATH = ROOT / "deploy" / "backup" / "verishift_backup.py"
SYSTEMD = ROOT / "deploy" / "systemd"


def _load_tool():
    spec = importlib.util.spec_from_file_location("verishift_backup_tool", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load_tool()
T0 = dt.datetime(2026, 12, 12, 3, 15, 0, tzinfo=dt.timezone.utc)

_HOLDER = (
    "import sys; sys.path.insert(0, sys.argv[1])\n"
    "from pathlib import Path\n"
    "from app.services.instance_lock import acquire\n"
    "held = acquire(Path(sys.argv[2]), timeout=0)\n"
    "print('ready', flush=True)\n"
    "sys.stdin.read()\n"
)


@contextlib.contextmanager
def lock_held_by_other_process(path: Path):
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(BACKEND), str(path)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        yield
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)


def _rows(db: Path) -> list[tuple]:
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT id, name FROM projects ORDER BY id").fetchall()
    finally:
        con.close()


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def live(tmp_path):
    """A small 'production' layout: database, artifacts, env file (with a secret that must never be read)."""
    data, arts = tmp_path / "live" / "data", tmp_path / "live" / "artifacts"
    data.mkdir(parents=True)
    (arts / "uploads").mkdir(parents=True)
    (arts / "runner" / "run_1").mkdir(parents=True)
    db = data / "verishift.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL)")
    con.executemany("INSERT INTO projects VALUES (?, ?)", [("p1", "payroll"), ("p2", "ledger")])
    con.commit()
    con.close()
    (arts / "uploads" / "PAYROLL.cbl").write_text("IDENTIFICATION DIVISION.\n")
    (arts / "runner" / "run_1" / "stdout.txt").write_bytes(b"\x00\x01ok\n")
    env = tmp_path / "verishift.env"
    env.write_text(
        f"DATABASE_URL=sqlite:///{db.as_posix()}\n"
        f"ARTIFACTS_DIR={arts}\n"
        "GEMINI_API_KEY=secret-value-never-read\n", encoding="utf-8")
    return {"db": db, "arts": arts, "env": env, "dest": tmp_path / "backups",
            "settings": tool.load_settings(env)}


# --- settings ------------------------------------------------------------------------------------------------


def test_env_file_yields_only_the_two_settings(live):
    assert set(tool.read_env_file(live["env"])) == {"DATABASE_URL", "ARTIFACTS_DIR"}


@pytest.mark.parametrize("url, arts, fragment", [
    ("sqlite:///./verishift.db", "/abs/artifacts", "absolute path"),
    ("sqlite:///{db}", "runs", "ARTIFACTS_DIR must be absolute"),
    ("postgresql://u@h/db", "/abs/artifacts", "only SQLite"),
    ("sqlite://", "/abs/artifacts", "in-memory"),
])
def test_unsafe_settings_are_refused(live, url, arts, fragment):
    url = url.format(db=live["db"].as_posix())
    arts = str(live["arts"]) if arts == "/abs/artifacts" else arts
    with pytest.raises(tool.BackupError, match=fragment):
        tool.Settings(url, arts)


def test_missing_settings_are_reported(tmp_path):
    env = tmp_path / "e.env"
    env.write_text("GEMINI_API_KEY=x\n")
    with pytest.raises(tool.BackupError, match="DATABASE_URL, ARTIFACTS_DIR not set"):
        tool.load_settings(env)


# --- backup --------------------------------------------------------------------------------------------------


def test_backup_is_complete_and_verifies(live):
    result = tool.backup(live["settings"], live["dest"], keep=14, now=T0)
    bdir = Path(result["backup"])
    assert bdir.name == "verishift-20261212T031500Z"
    assert sorted(p.name for p in bdir.iterdir()) == ["artifacts.tar.gz", "manifest.json", "verishift.db"]
    assert not list(live["dest"].glob(".partial-*"))
    manifest, problems = tool.verify(bdir)
    assert problems == []
    assert manifest["database"]["integrity_check"] == ["ok"]
    assert manifest["created_at"] == "2026-12-12T03:15:00+00:00"          # same instant as the name
    assert manifest["database"]["row_counts"] == {"projects": 2}
    assert manifest["artifacts"]["files"] == 2 and manifest["artifacts"]["vanished"] == []
    assert manifest["source"]["artifacts_dir"] == str(live["settings"].artifacts_dir)
    assert "secret-value-never-read" not in (bdir / "manifest.json").read_text()
    assert _rows(bdir / "verishift.db") == [("p1", "payroll"), ("p2", "ledger")]
    with tarfile.open(bdir / "artifacts.tar.gz") as tar:
        names = set(tar.getnames())
    assert {"artifacts", "artifacts/uploads/PAYROLL.cbl", "artifacts/runner/run_1/stdout.txt"} <= names


def test_backup_contains_committed_data_only(live):
    writer = sqlite3.connect(live["db"])
    writer.execute("BEGIN")
    writer.execute("INSERT INTO projects VALUES ('p3', 'uncommitted')")
    try:
        bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    finally:
        writer.commit()
        writer.close()
    assert [r[0] for r in _rows(bdir / "verishift.db")] == ["p1", "p2"]
    assert [r[0] for r in _rows(live["db"])] == ["p1", "p2", "p3"]


def test_backup_never_writes_to_the_live_data(live):
    before = (_tree(live["arts"]), live["db"].read_bytes(), sorted(p.name for p in live["db"].parent.iterdir()))
    tool.backup(live["settings"], live["dest"], keep=14, now=T0)
    after = (_tree(live["arts"]), live["db"].read_bytes(), sorted(p.name for p in live["db"].parent.iterdir()))
    assert before == after


def test_retention_keeps_newest_and_touches_nothing_else(live):
    dest = live["dest"]
    (dest / "notes").mkdir(parents=True)
    (dest / "verishift-20200101T000000Z").mkdir()               # looks like a backup, but has no manifest
    (dest / ".partial-verishift-20200101T000001Z").mkdir()      # crash leftover
    for minutes in range(4):
        tool.backup(live["settings"], dest, keep=2, now=T0 + dt.timedelta(minutes=minutes))
    assert [p.name for p in tool.complete_backups(dest)] == ["verishift-20261212T031700Z",
                                                            "verishift-20261212T031800Z"]
    assert (dest / "notes").is_dir() and (dest / "verishift-20200101T000000Z").is_dir()
    assert not list(dest.glob(".partial-*"))


def test_second_backup_at_the_same_time_is_refused(live):
    live["dest"].mkdir()
    with lock_held_by_other_process(live["dest"] / ".backup.lock"):
        with pytest.raises(tool.BackupError, match="another backup or restore"):
            tool.backup(live["settings"], live["dest"], keep=14, now=T0)


def test_missing_database_fails_without_creating_it(live):
    live["db"].unlink()
    with pytest.raises(tool.BackupError, match="database not found"):
        tool.backup(live["settings"], live["dest"], keep=14, now=T0)
    assert not live["db"].exists()
    assert tool.complete_backups(live["dest"]) == []


# --- verify --------------------------------------------------------------------------------------------------


def test_verify_detects_a_damaged_archive(live):
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    data = bytearray((bdir / "artifacts.tar.gz").read_bytes())
    data[len(data) // 2] ^= 0xFF
    (bdir / "artifacts.tar.gz").write_bytes(bytes(data))
    _, problems = tool.verify(bdir)
    assert problems == ["artifacts.tar.gz does not match its SHA-256 in the manifest"]


def test_verify_detects_a_missing_manifest(live):
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    (bdir / "manifest.json").unlink()
    assert tool.verify(bdir)[1][0].startswith("manifest unreadable")


# --- restore -------------------------------------------------------------------------------------------------


def _change_live_data(live):
    con = sqlite3.connect(live["db"])
    con.execute("INSERT INTO projects VALUES ('p9', 'after backup')")
    con.commit()
    con.close()
    (live["arts"] / "uploads" / "PAYROLL.cbl").unlink()
    (live["arts"] / "uploads" / "NEW.cbl").write_text("new\n")
    stale = live["db"].with_name(live["db"].name + "-journal")
    stale.write_bytes(b"stale journal that must never be replayed onto the restored database")
    return stale


def test_restore_without_yes_changes_nothing(live):
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    _change_live_data(live)
    before = (_tree(live["arts"]), _rows(live["db"]))
    out = io.StringIO()
    assert tool.restore(live["settings"], bdir, yes=False, allow_path_change=False, out=out) == 2
    assert "Nothing changed" in out.getvalue()
    assert (_tree(live["arts"]), _rows(live["db"])) == before


def test_restore_refuses_while_the_backend_runs(live):
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    _change_live_data(live)
    before = (_tree(live["arts"]), _rows(live["db"]))
    with lock_held_by_other_process(live["settings"].lock_path):
        with pytest.raises(tool.BackupError, match="backend is running"):
            tool.restore(live["settings"], bdir, yes=True, allow_path_change=False, out=io.StringIO())
    assert (_tree(live["arts"]), _rows(live["db"])) == before
    assert not list(live["arts"].parent.glob(".restore-*"))


def test_restore_round_trip_keeps_previous_data(live):
    original_tree = _tree(live["arts"])
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    stale_journal = _change_live_data(live)
    changed_tree = _tree(live["arts"])

    assert tool.restore(live["settings"], bdir, yes=True, allow_path_change=False, out=io.StringIO()) == 0

    assert _rows(live["db"]) == [("p1", "payroll"), ("p2", "ledger")]
    assert _tree(live["arts"]) == original_tree
    assert not stale_journal.exists(), "a leftover journal next to the restored database would be replayed"
    kept_db = list(live["db"].parent.glob("verishift.db.pre-restore-*"))
    kept_journal = list(live["db"].parent.glob("verishift.db-journal.pre-restore-*"))
    kept_arts = list(live["arts"].parent.glob("artifacts.pre-restore-*"))
    assert len(kept_db) == len(kept_journal) == len(kept_arts) == 1
    assert ("p9", "after backup") in _rows(kept_db[0])
    assert _tree(kept_arts[0]) == changed_tree
    assert not list(live["arts"].parent.glob(".restore-*"))
    assert not list(live["db"].parent.glob(".verishift.db.restore-*"))


def test_restore_refuses_a_different_location(live, tmp_path):
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    elsewhere = tool.Settings(live["settings"].database_url, str(tmp_path / "other-artifacts"))
    with pytest.raises(tool.BackupError, match="absolute artifact paths"):
        tool.restore(elsewhere, bdir, yes=True, allow_path_change=False, out=io.StringIO())
    assert not (tmp_path / "other-artifacts").exists()
    assert tool.restore(elsewhere, bdir, yes=True, allow_path_change=True, out=io.StringIO()) == 0
    assert (tmp_path / "other-artifacts" / "uploads" / "PAYROLL.cbl").is_file()


def test_restore_rejects_an_archive_escaping_its_directory(live, tmp_path):
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    evil = bdir / "artifacts.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        payload = b"owned\n"
        info = tarfile.TarInfo("artifacts/../../escaped.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    manifest = json.loads((bdir / "manifest.json").read_text())
    manifest["artifacts"].update(sha256=tool._sha256(evil), files=1)
    (bdir / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(tool.BackupError, match="outside artifacts/"):
        tool.restore(live["settings"], bdir, yes=True, allow_path_change=False, out=io.StringIO())
    assert not list(tmp_path.rglob("escaped.txt"))
    assert _rows(live["db"]) == [("p1", "payroll"), ("p2", "ledger")]


# --- database-to-archive reference integrity -----------------------------------------------------------------


def _add_references(live) -> Path:
    """A `files` table like the backend's, referencing the upload by the configured path and the runner output by
    the resolved path (the runner resolves its workdir). Returns the referenced upload."""
    upload = live["arts"] / "uploads" / "PAYROLL.cbl"
    con = sqlite3.connect(live["db"])
    con.execute("CREATE TABLE files (id TEXT PRIMARY KEY, path TEXT NOT NULL)")
    con.executemany("INSERT INTO files VALUES (?, ?)", [
        ("f_upload", str(upload)),
        ("f_runner", str((live["arts"] / "runner" / "run_1" / "stdout.txt").resolve())),
    ])
    con.commit()
    con.close()
    return upload


def _racing_archive(live, upload: Path, times: int):
    """Wraps _archive_artifacts. For the first `times` calls, between the database copy and the archive, the live
    backend 'deletes' the row referencing `upload` and then the now-unreferenced file; afterwards both are put back
    so that the next attempt meets the same race again. Returns (wrapper, call counter)."""
    original = tool._archive_artifacts
    calls = {"n": 0}

    def wrapper(root, target):
        calls["n"] += 1
        if calls["n"] > times:
            return original(root, target)
        data = upload.read_bytes()
        con = sqlite3.connect(live["db"])
        con.execute("DELETE FROM files WHERE id = 'f_upload'")
        con.commit()
        upload.unlink()
        try:
            return original(root, target)
        finally:
            if times > 1:                      # restore the race's preconditions for the next attempt
                upload.write_bytes(data)
                con.execute("INSERT INTO files VALUES ('f_upload', ?)", (str(upload),))
                con.commit()
            con.close()

    return wrapper, calls


def test_backup_checks_every_reference(live):
    _add_references(live)
    result = tool.backup(live["settings"], live["dest"], keep=14, now=T0)
    assert result["references_checked"] == 2 and result["attempts"] == 1
    manifest, problems = tool.verify(Path(result["backup"]))
    assert problems == []
    assert manifest["references"] == {"checked": 2, "attempts": 1}


def test_forced_race_fails_the_backup_and_leaves_no_backup(live, monkeypatch):
    upload = _add_references(live)
    wrapper, calls = _racing_archive(live, upload, times=99)
    monkeypatch.setattr(tool, "_archive_artifacts", wrapper)
    with pytest.raises(tool.BackupError, match=r"after 2 attempts .* 1 artifact\(s\) missing from the archive"):
        tool.backup(live["settings"], live["dest"], keep=14, now=T0)
    assert calls["n"] == 2, "the whole backup must be retried exactly once"
    assert tool.complete_backups(live["dest"]) == []
    assert sorted(p.name for p in live["dest"].iterdir()) == [".backup.lock"]


def test_one_off_race_is_retried_into_a_consistent_backup(live, monkeypatch, capsys):
    upload = _add_references(live)
    wrapper, calls = _racing_archive(live, upload, times=1)
    monkeypatch.setattr(tool, "_archive_artifacts", wrapper)
    result = tool.backup(live["settings"], live["dest"], keep=14, now=T0)
    assert calls["n"] == 2 and result["attempts"] == 2
    assert "retrying the whole backup" in capsys.readouterr().err
    bdir = Path(result["backup"])
    assert tool.verify(bdir)[1] == []
    con = sqlite3.connect(bdir / "verishift.db")
    assert [r[0] for r in con.execute("SELECT id FROM files")] == ["f_runner"]   # second snapshot: row gone
    con.close()


def _rewrite_backup(bdir: Path, drop_member: str | None = None, db_sql: list[tuple] = ()) -> None:
    """Change a backup but keep its checksums consistent, as a backup made without the reference check (or by an
    attacker who can also edit the manifest) would be."""
    manifest = json.loads((bdir / "manifest.json").read_text())
    if drop_member:
        src = bdir / "artifacts.tar.gz"
        tmp = bdir / "rewritten.tar.gz"
        with tarfile.open(src) as old, tarfile.open(tmp, "w:gz") as new:
            for m in old.getmembers():
                if m.name != drop_member:
                    new.addfile(m, old.extractfile(m) if m.isreg() else None)
        tmp.replace(src)
        manifest["artifacts"]["files"] -= 1
    if db_sql:
        con = sqlite3.connect(bdir / "verishift.db")
        for statement, params in db_sql:
            con.execute(statement, params)
        con.commit()
        con.close()
    manifest["artifacts"]["sha256"] = tool._sha256(bdir / "artifacts.tar.gz")
    manifest["database"]["sha256"] = tool._sha256(bdir / "verishift.db")
    (bdir / "manifest.json").write_text(json.dumps(manifest))


def test_verify_and_restore_reject_a_missing_referenced_artifact(live):
    upload = _add_references(live)
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    _rewrite_backup(bdir, drop_member="artifacts/uploads/PAYROLL.cbl")
    _, problems = tool.verify(bdir)
    assert problems == [f"reference: files.path {str(upload)!r}: missing from the archive"]
    before = (_tree(live["arts"]), _rows(live["db"]))
    with pytest.raises(tool.BackupError, match="missing from the archive"):
        tool.restore(live["settings"], bdir, yes=True, allow_path_change=False, out=io.StringIO())
    assert (_tree(live["arts"]), _rows(live["db"])) == before


def test_verify_rejects_unsafe_reference_paths(live):
    _add_references(live)
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    root = live["settings"].artifacts_dir_configured
    sep = os.sep
    bad = {
        "f_climb": f"{root}{sep}uploads{sep}..{sep}..{sep}escaped.txt",   # '..' leaves the root
        "f_sibling": f"{root}-other{sep}uploads{sep}PAYROLL.cbl",       # shares the root as a string prefix
        "f_relative": f"uploads{sep}PAYROLL.cbl",
        "f_nul": f"{root}{sep}uploads{sep}PAYROLL.cbl\x00.txt",
    }
    _rewrite_backup(bdir, db_sql=[("INSERT INTO files VALUES (?, ?)", (k, v)) for k, v in bad.items()])
    _, problems = tool.verify(bdir)
    reasons = sorted(p.rsplit(": ", 1)[1] for p in problems)
    assert reasons == ["contains a NUL byte", "not an absolute path", "outside ARTIFACTS_DIR",
                       "outside ARTIFACTS_DIR"]


@pytest.mark.parametrize("value, roots, expected", [
    ("/srv/arts/p/f.cbl", ["/srv/arts"], ("artifacts/p/f.cbl", None)),
    ("/srv/arts/./p//f.cbl", ["/srv/arts/"], ("artifacts/p/f.cbl", None)),
    ("/srv/arts/p/../q/f.cbl", ["/srv/arts"], ("artifacts/q/f.cbl", None)),
    ("/srv/arts/../etc/passwd", ["/srv/arts"], (None, "outside ARTIFACTS_DIR")),
    ("/srv/arts-other/f.cbl", ["/srv/arts"], (None, "outside ARTIFACTS_DIR")),
    ("/srv/arts", ["/srv/arts"], (None, "outside ARTIFACTS_DIR")),
    ("/link/arts/f.cbl", ["/real/arts", "/link/arts"], ("artifacts/f.cbl", None)),
    ("p/f.cbl", ["/srv/arts"], (None, "not an absolute path")),
    ("/srv/arts/f\x00.cbl", ["/srv/arts"], (None, "contains a NUL byte")),
    (b"/srv/arts/f.cbl", ["/srv/arts"], (None, "not a text path (bytes)")),
    ("C:\\Data\\Arts\\p\\F.cbl", ["C:\\data\\arts"], ("artifacts/p/f.cbl", None)),
    ("C:/data/arts/../x.cbl", ["C:\\data\\arts"], (None, "outside ARTIFACTS_DIR")),
    ("/srv/arts/f.cbl", ["C:\\data\\arts"], (None, "not an absolute path")),
])
def test_artifact_member_name_is_lexical_and_contained(value, roots, expected):
    assert tool.artifact_member_name(value, roots) == expected


def test_every_artifact_path_column_is_checked():
    """A new column holding an artifact path must be added to ARTIFACT_PATH_COLUMNS, or backups would not check
    it. Convention: such columns are named `path` or `*_path`. Also fails if a listed column is renamed away."""
    from app.models import Base

    in_models = {(table.name, column.name) for table in Base.metadata.tables.values() for column in table.columns
                 if column.name == "path" or column.name.endswith("_path")}
    assert in_models == set(tool.ARTIFACT_PATH_COLUMNS)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs root on POSIX (chown)")
def test_restore_as_root_keeps_owners_and_modes(live):
    """The runner reads backend-written files as uid 10001 through the 'other' bits, and runner output is owned by
    uid 10001: a restore must bring back owners and modes exactly."""
    out_file = live["arts"] / "runner" / "run_1" / "stdout.txt"
    os.chown(out_file, 10001, 10001)
    os.chmod(out_file, 0o600)
    os.chown(live["arts"], 4242, 4242)
    os.chmod(live["arts"], 0o750)
    os.chown(live["db"], 4242, 4242)
    os.chmod(live["db"], 0o644)
    upload = live["arts"] / "uploads" / "PAYROLL.cbl"
    os.chmod(upload, 0o644)
    bdir = Path(tool.backup(live["settings"], live["dest"], keep=14, now=T0)["backup"])
    _change_live_data(live)
    assert tool.restore(live["settings"], bdir, yes=True, allow_path_change=False, out=io.StringIO()) == 0
    def owner_mode(p):
        st = p.stat()
        return st.st_uid, st.st_gid, st.st_mode & 0o7777
    assert owner_mode(out_file) == (10001, 10001, 0o600)
    assert owner_mode(live["arts"]) == (4242, 4242, 0o750)
    assert owner_mode(upload)[2] == 0o644
    assert owner_mode(live["db"]) == (4242, 4242, 0o644)


# --- CLI and systemd units -----------------------------------------------------------------------------------


def test_cli_backup_list_verify(live, capsys):
    env, dest = str(live["env"]), str(live["dest"])
    assert tool.main(["--env-file", env, "backup", "--dest", dest, "--keep", "3"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert tool.main(["list", "--dest", dest]) == 0
    assert Path(result["backup"]).name in capsys.readouterr().out
    assert tool.main(["verify", result["backup"]]) == 0
    assert capsys.readouterr().out.startswith("OK:")
    assert tool.main(["--env-file", env, "backup", "--dest", dest, "--keep", "0"]) == 1


def _unit(name: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    text = (SYSTEMD / name).read_text(encoding="utf-8").replace("\\\n", " ")
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith(("#", "[")):
            key, _, value = line.partition("=")
            directives.setdefault(key.strip(), []).append(" ".join(value.split()))
    return directives


def test_backup_units_match_the_tool_and_runbook():
    svc = _unit("verishift-backup.service")
    (exec_start,) = svc["ExecStart"]
    assert exec_start.startswith("/opt/verishift/venv/bin/python /opt/verishift/deploy/backup/verishift_backup.py ")
    assert "--env-file /etc/verishift/verishift.env backup --dest /var/backups/verishift" in exec_start
    assert svc["ReadWritePaths"] == ["/var/backups/verishift"]
    assert svc["Type"] == ["oneshot"] and svc["PrivateNetwork"] == ["yes"]
    assert svc["CapabilityBoundingSet"] == ["CAP_DAC_READ_SEARCH"]
    assert "EnvironmentFile" not in svc, "the env file holds secrets; the tool reads only two keys from it"
    timer = _unit("verishift-backup.timer")
    assert timer["Persistent"] == ["true"] and timer["OnCalendar"]
    runbook = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    for name in ("verishift-backend.service", "verishift-backup.service", "verishift-backup.timer"):
        assert (SYSTEMD / name).is_file() and name in runbook
    assert "file:///opt/verishift/deploy/README.md" in _unit("verishift-backend.service")["Documentation"]

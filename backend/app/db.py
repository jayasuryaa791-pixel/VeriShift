from __future__ import annotations

import logging
import sqlite3
from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import Base

log = logging.getLogger(__name__)


@event.listens_for(Engine, "connect")
def _sqlite_enforce_foreign_keys(dbapi_connection, _record) -> None:
    """SQLite does not enforce FOREIGN KEY constraints unless each connection turns them on. Applies to every
    SQLite engine in the process (the app's and any a test builds)."""
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def build_engine(database_url: str | None = None):
    url = database_url or settings.database_url
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    return create_engine(url, connect_args=connect_args)


engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


# ---------------------------------------------------------------- H1 schema additions for existing databases

# Columns added to tables that already exist in a pre-H1 database (create_all never alters an existing table).
# SQLite allows ADD COLUMN with a REFERENCES clause when the column is nullable with a NULL default.
_ADDED_COLUMNS = (
    ("executions", "verification_attempt_id VARCHAR(64) REFERENCES verification_attempts(id)"),
    ("comparisons", "verification_attempt_id VARCHAR(64) REFERENCES verification_attempts(id)"),
    # COBOL reference identity on attempts (added after the attempts table first existed).
    ("verification_attempts", "reference_file_id VARCHAR(64)"),
    ("verification_attempts", "reference_sha256 VARCHAR(64)"),
)

# Indexes the models declare; IF NOT EXISTS adds them to a pre-H1 database and is a no-op on a new one.
_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_code_versions_id_run ON code_versions (id, run_id)",
    "CREATE INDEX IF NOT EXISTS ix_executions_verification_attempt_id ON executions (verification_attempt_id)",
    "CREATE INDEX IF NOT EXISTS ix_comparisons_verification_attempt_id ON comparisons (verification_attempt_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_exec_attempt_case_impl "
    "ON executions (verification_attempt_id, test_case_id, impl)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_cmp_attempt_case ON comparisons (verification_attempt_id, test_case_id)",
)

_PY_EVIDENCE_STATUSES = "('ok', 'runtime_error', 'timeout', 'output_limit')"

# Database-level integrity of attempt-scoped evidence. Every trigger ignores legacy rows (no attempt id).
TRIGGERS = (
    # A comparison belongs to a RUNNING attempt, to that attempt's code version, and to a test case of its run.
    """CREATE TRIGGER IF NOT EXISTS trg_cmp_attempt_insert BEFORE INSERT ON comparisons
    WHEN NEW.verification_attempt_id IS NOT NULL
    BEGIN
        SELECT RAISE(ABORT, 'comparison inconsistent with its verification attempt')
        WHERE NOT EXISTS (
            SELECT 1 FROM verification_attempts a JOIN test_cases t ON t.id = NEW.test_case_id
            WHERE a.id = NEW.verification_attempt_id AND a.status = 'running'
              AND a.code_version_id = NEW.code_version_id AND t.run_id = a.run_id);
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_cmp_attempt_update BEFORE UPDATE ON comparisons
    WHEN OLD.verification_attempt_id IS NOT NULL OR NEW.verification_attempt_id IS NOT NULL
    BEGIN
        SELECT RAISE(ABORT, 'attempt-scoped comparison evidence is immutable');
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_cmp_attempt_delete BEFORE DELETE ON comparisons
    WHEN OLD.verification_attempt_id IS NOT NULL
     AND (SELECT status FROM verification_attempts WHERE id = OLD.verification_attempt_id) <> 'running'
    BEGIN
        SELECT RAISE(ABORT, 'evidence of a finished verification attempt cannot be deleted');
    END""",
    # An execution belongs to a RUNNING attempt and a test case of its run; python rows carry the attempt's code
    # version, cobol rows none.
    """CREATE TRIGGER IF NOT EXISTS trg_exec_attempt_insert BEFORE INSERT ON executions
    WHEN NEW.verification_attempt_id IS NOT NULL
    BEGIN
        SELECT RAISE(ABORT, 'execution inconsistent with its verification attempt')
        WHERE NOT EXISTS (
            SELECT 1 FROM verification_attempts a JOIN test_cases t ON t.id = NEW.test_case_id
            WHERE a.id = NEW.verification_attempt_id AND a.status = 'running' AND t.run_id = a.run_id
              AND ((NEW.impl = 'python' AND NEW.code_version_id = a.code_version_id)
                   OR (NEW.impl = 'cobol' AND NEW.code_version_id IS NULL)));
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_exec_attempt_update BEFORE UPDATE ON executions
    WHEN OLD.verification_attempt_id IS NOT NULL OR NEW.verification_attempt_id IS NOT NULL
    BEGIN
        SELECT RAISE(ABORT, 'attempt-scoped execution evidence is immutable');
    END""",
    """CREATE TRIGGER IF NOT EXISTS trg_exec_attempt_delete BEFORE DELETE ON executions
    WHEN OLD.verification_attempt_id IS NOT NULL
     AND (SELECT status FROM verification_attempts WHERE id = OLD.verification_attempt_id) <> 'running'
    BEGIN
        SELECT RAISE(ABORT, 'evidence of a finished verification attempt cannot be deleted');
    END""",
    # Allowed status changes only: queued -> running | interrupted; running -> succeeded | failed | interrupted.
    """CREATE TRIGGER IF NOT EXISTS trg_attempt_status_transition BEFORE UPDATE OF status ON verification_attempts
    WHEN NEW.status <> OLD.status AND NOT (
        (OLD.status = 'queued' AND NEW.status IN ('running', 'interrupted'))
        OR (OLD.status = 'running' AND NEW.status IN ('succeeded', 'failed', 'interrupted')))
    BEGIN
        SELECT RAISE(ABORT, 'illegal verification attempt status change');
    END""",
    # Success only with complete, valid evidence: compiled reference, verified candidate snapshot, exactly one
    # comparison and one cobol (ok) + one python execution per test case, no invalid/infra verdict.
    f"""CREATE TRIGGER IF NOT EXISTS trg_attempt_success_complete BEFORE UPDATE OF status ON verification_attempts
    WHEN NEW.status = 'succeeded' AND OLD.status <> 'succeeded'
    BEGIN
        SELECT RAISE(ABORT, 'verification attempt evidence is incomplete or invalid')
        WHERE NEW.cobol_compile_status IS NOT 'ok'
           OR NEW.candidate_path IS NULL
           OR NEW.code_sha256 IS NULL
           OR NEW.code_sha256 IS NOT (SELECT sha256 FROM code_versions WHERE id = NEW.code_version_id)
           OR (SELECT COUNT(*) FROM test_cases WHERE run_id = NEW.run_id) = 0
           OR (SELECT COUNT(*) FROM comparisons WHERE verification_attempt_id = NEW.id)
              <> (SELECT COUNT(*) FROM test_cases WHERE run_id = NEW.run_id)
           OR EXISTS (
               SELECT 1 FROM test_cases t WHERE t.run_id = NEW.run_id AND (
                   (SELECT COUNT(*) FROM comparisons c
                     WHERE c.test_case_id = t.id AND c.verification_attempt_id = NEW.id) <> 1
                OR (SELECT COUNT(*) FROM executions e
                     WHERE e.test_case_id = t.id AND e.verification_attempt_id = NEW.id
                       AND e.impl = 'cobol' AND e.status = 'ok') <> 1
                OR (SELECT COUNT(*) FROM executions e
                     WHERE e.test_case_id = t.id AND e.verification_attempt_id = NEW.id
                       AND e.impl = 'python' AND e.status IN {_PY_EVIDENCE_STATUSES}) <> 1))
           OR EXISTS (
               SELECT 1 FROM executions e WHERE e.verification_attempt_id = NEW.id
                 AND ((e.impl = 'cobol' AND e.status <> 'ok')
                      OR (e.impl = 'python' AND e.status NOT IN {_PY_EVIDENCE_STATUSES})))
           OR EXISTS (
               SELECT 1 FROM comparisons c WHERE c.verification_attempt_id = NEW.id
                 AND c.verdict IN ('REFERENCE_INVALID', 'INFRA_ERROR'));
    END""",
)


def ensure_schema(connection: Connection) -> None:
    """Bring a SQLite database to the H1 schema, idempotently: add the attempt columns to pre-H1 tables, the
    indexes, and the integrity triggers. Runs after every create_all (see the listener below), so a new database,
    a pre-H1 database and a test database all end up with the same constraints. Pre-existing foreign key
    violations are logged, never deleted, and do not prevent startup."""
    if connection.dialect.name != "sqlite":
        return
    for table, column_ddl in _ADDED_COLUMNS:
        existing = {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}
        column = column_ddl.split()[0]
        if existing and column not in existing:
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column_ddl}")
            log.info("Schema: added %s.%s", table, column)
    for ddl in _INDEXES + TRIGGERS:
        connection.exec_driver_sql(ddl)
    violations = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    if violations:
        by_table: dict[str, int] = {}
        for row in violations:
            by_table[row[0]] = by_table.get(row[0], 0) + 1
        log.warning("Existing rows violate foreign keys (left unchanged): %s", by_table)


@event.listens_for(Base.metadata, "after_create")
def _ensure_schema_after_create(_metadata, connection: Connection, **_kw) -> None:
    ensure_schema(connection)


def init_db(target_engine=engine) -> None:
    Base.metadata.create_all(bind=target_engine)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

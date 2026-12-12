from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    files: Mapped[list["ProjectFile"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    runs: Mapped[list["Run"]] = relationship(back_populates="project", cascade="all, delete-orphan")


class ProjectFile(Base):
    __tablename__ = "files"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    project: Mapped["Project"] = relationship(back_populates="files")


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False, index=True)
    mode: Mapped[str] = mapped_column(String(32), default="verishift", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="queued", nullable=False)
    stage: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    config_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    parent_run_id: Mapped[Optional[str]] = mapped_column(String(64), ForeignKey("runs.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    project: Mapped["Project"] = relationship(back_populates="runs")
    stage_attempts: Mapped[list["StageAttempt"]] = relationship(back_populates="run", cascade="all, delete-orphan")
    gemini_calls: Mapped[list["GeminiCall"]] = relationship(back_populates="run", cascade="all, delete-orphan")
    code_versions: Mapped[list["CodeVersion"]] = relationship(back_populates="run", cascade="all, delete-orphan")
    test_cases: Mapped[list["TestCaseRecord"]] = relationship(back_populates="run", cascade="all, delete-orphan")
    reviews: Mapped[list["ReviewRecord"]] = relationship(back_populates="run", cascade="all, delete-orphan")


class StageAttempt(Base):
    __tablename__ = "stage_attempts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("runs.id"), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_class: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    run: Mapped["Run"] = relationship(back_populates="stage_attempts")


class GeminiCall(Base):
    __tablename__ = "gemini_calls"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("runs.id"), nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    artifact_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    run: Mapped["Run"] = relationship(back_populates="gemini_calls")


class CodeVersion(Base):
    __tablename__ = "code_versions"
    __table_args__ = (
        UniqueConstraint("run_id", "version", name="uq_run_code_version"),
        # Parent key of verification_attempts' composite foreign key (code_version_id, run_id): an attempt's code
        # version must belong to the attempt's run. A unique INDEX, so app.db.ensure_schema can add it to an
        # existing (pre-H1) database with CREATE UNIQUE INDEX IF NOT EXISTS.
        Index("uq_code_versions_id_run", "id", "run_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("runs.id"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    author: Mapped[str] = mapped_column(String(32), nullable=False)
    source_path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mappings_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    run: Mapped["Run"] = relationship(back_populates="code_versions")
    executions: Mapped[list["ExecutionRecord"]] = relationship(back_populates="code_version")
    comparisons: Mapped[list["ComparisonRecord"]] = relationship(back_populates="code_version")
    reviews: Mapped[list["ReviewRecord"]] = relationship(back_populates="code_version")


class TestCaseRecord(Base):
    __tablename__ = "test_cases"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("runs.id"), nullable=False, index=True)
    case_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    input_path: Mapped[str] = mapped_column(Text, nullable=False)
    input_sha256: Mapped[str] = mapped_column(String(64), nullable=False)

    run: Mapped["Run"] = relationship(back_populates="test_cases")
    executions: Mapped[list["ExecutionRecord"]] = relationship(back_populates="test_case", cascade="all, delete-orphan")
    comparisons: Mapped[list["ComparisonRecord"]] = relationship(back_populates="test_case", cascade="all, delete-orphan")


ATTEMPT_KINDS = ("initial", "reverification")
ATTEMPT_STATUSES = ("queued", "running", "succeeded", "failed", "interrupted")
ACTIVE_ATTEMPT_STATUSES = ("queued", "running")
FAILURE_KINDS = (
    "infrastructure", "interrupted", "internal", "evidence_integrity", "candidate_integrity", "input_integrity",
    "comparator", "reference_invalid", "reference_integrity",
)


def _sql_in(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


class VerificationAttempt(Base):
    """One execution of the checks for ONE code version: COBOL and the candidate on the run's stored inputs, then
    the comparisons. Evidence (executions, comparisons) carries the attempt id; verdicts are only ever read from
    the CURRENT attempt of a version (highest attempt_no), and only when it succeeded.

    Integrity is enforced by the database too (app.db.ensure_schema adds triggers): evidence can only be added to
    a running attempt, must belong to the attempt's run and version, is immutable once the attempt has finished,
    and an attempt can only be marked succeeded when its evidence is complete."""

    __tablename__ = "verification_attempts"
    __table_args__ = (
        UniqueConstraint("code_version_id", "attempt_no", name="uq_attempt_no_per_version"),
        ForeignKeyConstraint(["code_version_id", "run_id"], ["code_versions.id", "code_versions.run_id"],
                             name="fk_attempt_version_same_run"),
        CheckConstraint(f"kind IN {_sql_in(ATTEMPT_KINDS)}", name="ck_attempt_kind"),
        CheckConstraint(f"status IN {_sql_in(ATTEMPT_STATUSES)}", name="ck_attempt_status"),
        CheckConstraint(f"failure_kind IS NULL OR failure_kind IN {_sql_in(FAILURE_KINDS)}",
                        name="ck_attempt_failure_kind"),
        CheckConstraint("status <> 'succeeded' OR (code_sha256 IS NOT NULL AND candidate_path IS NOT NULL "
                        "AND cobol_compile_status = 'ok')", name="ck_attempt_success_evidence"),
        # At most one active (queued/running) attempt per run: the database backstop behind the run lock.
        Index("uq_one_active_attempt_per_run", "run_id", unique=True,
              sqlite_where=text(f"status IN {_sql_in(ACTIVE_ATTEMPT_STATUSES)}"),
              postgresql_where=text(f"status IN {_sql_in(ACTIVE_ATTEMPT_STATUSES)}")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("runs.id"), nullable=False, index=True)
    code_version_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    code_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    candidate_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The COBOL reference this attempt verified against: the ProjectFile's id and the SHA-256 of the bytes that
    # were checked against the file's recorded hash and copied into the attempt's own reference snapshot.
    reference_file_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reference_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    cobol_compile_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    failure_kind: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    failed_check: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_class: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class ExecutionRecord(Base):
    __tablename__ = "executions"
    __table_args__ = (
        Index("uq_exec_attempt_case_impl", "verification_attempt_id", "test_case_id", "impl", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    test_case_id: Mapped[str] = mapped_column(String(64), ForeignKey("test_cases.id"), nullable=False, index=True)
    impl: Mapped[str] = mapped_column(String(16), nullable=False)
    code_version_id: Mapped[Optional[str]] = mapped_column(String(64), ForeignKey("code_versions.id"), nullable=True, index=True)
    runner_json_path: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    exit_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # NULL only for legacy (pre-H1) evidence.
    verification_attempt_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("verification_attempts.id"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    test_case: Mapped["TestCaseRecord"] = relationship(back_populates="executions")
    code_version: Mapped[Optional["CodeVersion"]] = relationship(back_populates="executions")


class ComparisonRecord(Base):
    __tablename__ = "comparisons"
    __table_args__ = (
        Index("uq_cmp_attempt_case", "verification_attempt_id", "test_case_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    test_case_id: Mapped[str] = mapped_column(String(64), ForeignKey("test_cases.id"), nullable=False, index=True)
    code_version_id: Mapped[str] = mapped_column(String(64), ForeignKey("code_versions.id"), nullable=False, index=True)
    verdict: Mapped[str] = mapped_column(String(64), nullable=False)
    diff_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # NULL only for legacy (pre-H1) evidence.
    verification_attempt_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("verification_attempts.id"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    test_case: Mapped["TestCaseRecord"] = relationship(back_populates="comparisons")
    code_version: Mapped["CodeVersion"] = relationship(back_populates="comparisons")


class ReviewRecord(Base):
    __tablename__ = "reviews"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), ForeignKey("runs.id"), nullable=False, index=True)
    code_version_id: Mapped[str] = mapped_column(String(64), ForeignKey("code_versions.id"), nullable=False, index=True)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    comment: Mapped[str] = mapped_column(Text, default="", nullable=False)
    acknowledged_flags_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    run: Mapped["Run"] = relationship(back_populates="reviews")
    code_version: Mapped["CodeVersion"] = relationship(back_populates="reviews")
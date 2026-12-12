from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import traceback
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import (
    CodeVersion,
    ComparisonRecord,
    ExecutionRecord,
    GeminiCall,
    ProjectFile,
    Run,
    StageAttempt,
    TestCaseRecord,
    VerificationAttempt,
    utc_now,
)
from app.schemas.runner import RunnerResult
from app.services import verification
from app.services.comparator import ComparatorError, compare
from app.services.ingest import persist_upload, sanitize_filename
from app.services.runner_adapter import InputIntegrityError, RunnerInfrastructureError, VerificationRunner
from app.services.scanner import scan_source
from app.services.test_generator import generate_tests
from app.services.translator import translate_source

log = logging.getLogger(__name__)

# A run in one of these states may still change. Every other status (failed, awaiting_review, accepted,
# accepted_with_mismatches, rejected) is terminal for the pipeline and is never overwritten by failure handling.
ACTIVE_RUN_STATUSES = ("queued", "running")

PIPELINE_STAGES = [
    "ingesting",
    "scanning",
    "generating_cases",
    "translating",
    "verifying",
    "comparing",
]
# Run by _execute_stages itself; "verifying" and "comparing" are one verification attempt (_run_verification),
# shared with re-verification of an edited version.
PREPARATION_STAGES = PIPELINE_STAGES[:4]

# Python results that are evidence about the candidate (verdicts), as opposed to pipeline faults.
PYTHON_EVIDENCE_STATUSES = ("ok", "runtime_error", "timeout", "output_limit")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cobol_source_file(session: Session, project_id: str) -> ProjectFile | None:
    files = (
        session.query(ProjectFile)
        .filter(ProjectFile.project_id == project_id)
        .order_by(ProjectFile.created_at.asc())
        .all()
    )
    if not files:
        return None
    return next((f for f in files if f.role == "cobol_source"), files[0])


def _load_cobol_source(session: Session, project_id: str) -> str | None:
    chosen = _cobol_source_file(session, project_id)
    if chosen is None:
        return None
    try:
        return Path(chosen.path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


class NoTestCasesError(RuntimeError):
    """Verification cannot start: there are no test cases for the run."""


class CandidateMissingError(RuntimeError):
    """Verification cannot start: no translated candidate (code version 1) is stored for the run."""


class VerificationCheckError(RuntimeError):
    """A verification attempt cannot produce a result. failure_kind / failed_check are stored on the attempt."""

    failure_kind = "internal"

    def __init__(self, failed_check: str, message: str, *, impl: str | None = None,
                 case_id: str | None = None) -> None:
        super().__init__(message)
        self.failed_check = failed_check
        self.impl = impl
        self.case_id = case_id

    def to_dict(self) -> dict[str, Any]:
        return {"error_class": type(self).__name__, "message": str(self), "impl": self.impl,
                "case_id": self.case_id, "detail": ""}


class ReferenceInvalidError(VerificationCheckError):
    """The COBOL reference did not compile, or a case's COBOL execution is not 'ok': there is nothing valid to
    compare against. Never a successful attempt."""

    failure_kind = "reference_invalid"


class CandidateIntegrityError(VerificationCheckError):
    """The stored candidate or the attempt's snapshot of it does not have the code version's recorded bytes."""

    failure_kind = "candidate_integrity"


class ReferenceIntegrityError(VerificationCheckError):
    """The stored COBOL reference is missing or does not have its recorded SHA-256, or the attempt's snapshot of it
    changed: the attempt would not verify against the original reference. Nothing is compiled or compared."""

    failure_kind = "reference_integrity"


class EvidenceIntegrityError(VerificationCheckError):
    """The attempt's evidence is incomplete or inconsistent at the success check (T5)."""

    failure_kind = "evidence_integrity"


def failure_classification(exc: BaseException) -> tuple[str, str | None]:
    """(failure_kind, failed_check) stored on a failed verification attempt."""
    if isinstance(exc, VerificationCheckError):
        return exc.failure_kind, exc.failed_check
    if isinstance(exc, RunnerInfrastructureError):
        return "infrastructure", None
    if isinstance(exc, InputIntegrityError):
        return "input_integrity", None
    if isinstance(exc, ComparatorError):
        return "comparator", None
    if isinstance(exc, CandidateMissingError):
        return "candidate_integrity", "source_missing"
    if isinstance(exc, IntegrityError):
        return "evidence_integrity", "database_constraint"
    return "internal", None


class RunInterruptedError(RuntimeError):
    """The server stopped while the run was queued or running (found active at the next startup)."""


class RunExecutionError(RuntimeError):
    """execute_run could not record a run's failure (e.g. the database is unavailable). Carries fixed text only and
    is always raised OUTSIDE any except block, so neither __cause__ nor __context__ holds the original exception:
    the ASGI server's traceback for the background task can never show it. The run stays active in the database
    until the next startup marks it failed."""

    def __init__(self, run_id: str, stage: str | None) -> None:
        super().__init__(
            f"Run {run_id} failed during stage {stage or 'queued'} and the failure could not be recorded; it is "
            "marked failed at the next server start. Sanitised details are in the log."
        )


# ---------------------------------------------------------------- error text that is safe to log and store
# Unexpected exceptions can wrap third-party errors (e.g. a Gemini SDK error whose message echoes request details).
# Only the top exception's own message is ever used, with known secrets redacted and its length capped; its
# chained causes/contexts are never formatted (only their class names are listed).

MAX_ERROR_MESSAGE_CHARS = 500
_TRUNCATED = "…[truncated]"
_REDACTED = "[REDACTED]"
_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]+"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|token|secret|password|key)[\"']?\s*[:=]\s*[\"']?)[^\s&\"',;]+"),
)


def _configured_secrets() -> list[str]:
    values = {settings.gemini_api_key or "", os.environ.get("GEMINI_API_KEY", "").strip()}
    return sorted((v for v in values if len(v) >= 8), key=len, reverse=True)


def safe_error_text(exc: BaseException, limit: int = MAX_ERROR_MESSAGE_CHARS) -> str:
    """The exception's own message, secrets redacted (before truncating, so a cut can never expose part of one),
    capped at `limit` characters. Never includes chained exceptions."""
    try:
        text = str(exc)
    except Exception:
        text = "<message unavailable>"
    for secret in _configured_secrets():
        text = text.replace(secret, _REDACTED)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.groups() else "") + _REDACTED, text)
    if len(text) > limit:
        text = text[:limit] + _TRUNCATED
    return text


def safe_traceback(exc: BaseException) -> str:
    """Stack lines of `exc` itself (code locations only) plus its safe message. Chained causes and contexts are
    omitted entirely; only their class names are listed, for debugging."""
    lines = traceback.format_tb(exc.__traceback__) if exc.__traceback__ is not None else []
    out = "Traceback (most recent call last):\n" + "".join(lines) + f"{type(exc).__qualname__}: {safe_error_text(exc)}"
    omitted: list[str] = []
    seen = {id(exc)}
    cur: BaseException | None = exc
    while cur is not None and len(omitted) < 10:
        cur = cur.__cause__ if cur.__cause__ is not None else (None if cur.__suppress_context__ else cur.__context__)
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        omitted.append(type(cur).__qualname__)
    if omitted:
        out += "\n(chained exceptions omitted: " + " <- ".join(omitted) + ")"
    return out


def _runner_workdir(run: Run) -> Path:
    return Path(settings.artifacts_dir) / "runner" / run.id


def _error_payload(stage_name: str, exc: BaseException, message: str | None = None,
                   extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = (
        exc.to_dict() if isinstance(exc, (RunnerInfrastructureError, VerificationCheckError)) and message is None
        else {"error_class": type(exc).__name__, "message": str(exc) if message is None else message,
              "impl": None, "case_id": None, "detail": ""}
    )
    payload["stage"] = stage_name
    if extra:
        payload.update(extra)
    return payload


def _record_stage_error(run: Run, stage_name: str, exc: Exception, message: str | None = None,
                        extra: dict[str, Any] | None = None) -> str | None:
    """Persist the failure detail next to the run's artifacts (stage_error.json). The StageAttempt row keeps
    only error_class; this file keeps the message and, for runner failures, the impl, case and runner text.
    `message` (unexpected failures) replaces str(exc) with already-sanitised text and drops any runner detail.
    Returns the file's path, or None when it could not be written."""
    payload = _error_payload(stage_name, exc, message, extra)
    try:
        path, _, _ = persist_upload(run.project_id, run.id, "stage_error.json",
                                    json.dumps(payload, indent=2, default=str).encode("utf-8"))
        return path
    except OSError:
        return None  # the run is still marked failed by _fail_run; only the detail file is lost


def _attempt_file(run: Run, attempt: VerificationAttempt, filename: str, data: bytes) -> str:
    """Write one evidence file of a verification attempt under files/<run>/verify/<attempt>/: nothing an attempt
    writes can overwrite another attempt's evidence."""
    path, _, _ = persist_upload(run.project_id, f"{run.id}/verify/{attempt.id}", filename, data)
    return path


def _persist_execution(session: Session, run: Run, tc_row: TestCaseRecord, res: RunnerResult,
                       code_version_id: str | None, attempt: VerificationAttempt) -> None:
    """Store the runner's own result JSON, unchanged, plus its attempt-scoped ExecutionRecord row."""
    path = _attempt_file(run, attempt, f"{tc_row.case_id}_{res.impl}.runner.json",
                         res.model_dump_json(indent=2).encode("utf-8"))
    session.add(
        ExecutionRecord(
            id=f"exe_{uuid4().hex[:10]}",
            test_case_id=tc_row.id,
            impl=res.impl,
            code_version_id=code_version_id if res.impl == "python" else None,
            runner_json_path=path,
            status=res.status,
            exit_code=res.exit_code,
            verification_attempt_id=attempt.id,
            created_at=utc_now(),
        )
    )


def _record_gemini_call(session: Session, run: Run, meta: dict[str, Any]) -> None:
    """One GeminiCall row per attempted request, success or failure. Metadata only: never the key or the prompt."""
    if not meta.get("model"):
        return  # no request was attempted (e.g. the key or model was not configured)
    session.add(
        GeminiCall(
            id=f"gem_{uuid4().hex[:10]}",
            run_id=run.id,
            purpose="translate",
            model_id=str(meta["model"])[:128],
            prompt_version=str(meta.get("prompt_version") or "unknown")[:64],
            attempt=1,
            http_status=meta.get("http_status"),
            input_tokens=int(meta.get("input_tokens") or 0),
            output_tokens=int(meta.get("output_tokens") or 0),
            latency_ms=int(meta.get("latency_ms") or 0),
            artifact_path=None,
            created_at=utc_now(),
        )
    )   # committed with the stage (success) or by _fail_run (failure)


def _translate_cobol_strict(
    source_text: str | None, session: Session, run: Run
) -> tuple[str, list[Any], list[Any], str]:
    if not source_text or not source_text.strip():
        raise ValueError("No COBOL source file uploaded for project; cannot translate.")
    meta: dict[str, Any] = {}
    try:
        result = translate_source(source_text, record=meta)
    finally:
        _record_gemini_call(session, run, meta)
    python_src = getattr(result, "python_source", None)
    if not python_src or not python_src.strip():
        raise RuntimeError("Translation API returned empty python_source.")
    mappings = [
        m.model_dump() if hasattr(m, "model_dump") else m
        for m in (getattr(result, "mappings", None) or [])
    ]
    rules = [
        r.model_dump() if hasattr(r, "model_dump") else r
        for r in (getattr(result, "rules", None) or [])
    ]
    return python_src, mappings, rules, "gemini"


def _transition(session: Session, run: Run, allowed_from: tuple[str, ...], to: str, **fields: Any) -> bool:
    """Conditional status change: UPDATE ... WHERE status IN allowed_from. Returns False (and changes nothing) when
    the run is no longer in one of those statuses, so a newer or terminal status is never overwritten. The session's
    `run` object is synchronised with what was written. The caller commits."""
    values = {Run.status: to, **{getattr(Run, name): value for name, value in fields.items()}}
    updated = (
        session.query(Run)
        .filter(Run.id == run.id, Run.status.in_(allowed_from))
        .update(values, synchronize_session="fetch")
    )
    return updated == 1


def _fail_run(
    session: Session,
    run: Run,
    attempt_row: StageAttempt,
    stage_name: str,
    exc: Exception,
) -> str:
    attempt_row.status = "failed"
    attempt_row.error_class = type(exc).__name__
    attempt_row.ended_at = utc_now()
    session.add(attempt_row)                 # the failed attempt is history: always recorded
    moved = _transition(session, run, ("running",), "failed", stage=stage_name, ended_at=utc_now())
    session.commit()
    if not moved:
        session.refresh(run)
        log.warning("Run %s failed in stage %s but is now '%s': status left unchanged", run.id, stage_name, run.status)
    return run.status


def _end_active_attempt(session: Session, run_id: str, status: str, failure_kind: str, exc: BaseException,
                        error_path: str | None) -> None:
    """Finish the run's active (queued/running) verification attempt, if any, conditionally. A queued attempt can
    only become interrupted (the database refuses queued -> failed)."""
    att = verification.active_attempt(session, run_id)
    if att is None:
        return
    new_status = "interrupted" if att.status == "queued" else status
    session.query(VerificationAttempt).filter(
        VerificationAttempt.id == att.id, VerificationAttempt.status == att.status,
    ).update({VerificationAttempt.status: new_status,
              VerificationAttempt.failure_kind: "interrupted" if new_status == "interrupted" else failure_kind,
              VerificationAttempt.error_class: type(exc).__name__,
              VerificationAttempt.error_path: error_path,
              VerificationAttempt.ended_at: utc_now()}, synchronize_session="fetch")


def _mark_failed_if_active(session: Session, run_id: str, stage_name: str | None, exc: Exception,
                           message: str | None = None, attempt_status: str = "failed") -> str | None:
    """Fail the run, but only if it is still queued/running (a conditional UPDATE, so a run that reached a terminal
    status meanwhile is never overwritten). Writes stage_error.json and a failed StageAttempt for get_run/report,
    and ends the run's active verification attempt (attempt_status: failed, or interrupted at startup).
    Returns the new status, or None if the run was not active (left unchanged). The caller commits."""
    run = session.get(Run, run_id)
    if run is None or run.status not in ACTIVE_RUN_STATUSES:
        return None
    stage = stage_name or run.stage or "queued"
    now = utc_now()
    updated = (
        session.query(Run)
        .filter(Run.id == run_id, Run.status.in_(ACTIVE_RUN_STATUSES))
        .update({Run.status: "failed", Run.stage: stage, Run.ended_at: now}, synchronize_session="fetch")
    )
    if updated != 1:
        return None
    error_path = _record_stage_error(run, stage, exc, message=message)
    _end_active_attempt(session, run_id, attempt_status, "interrupted" if attempt_status == "interrupted"
                        else "internal", exc, error_path)
    session.add(
        StageAttempt(
            id=f"att_{uuid4().hex[:10]}",
            run_id=run_id,
            stage=stage,
            attempt=1,
            status="failed",
            error_class=type(exc).__name__,
            started_at=now,
            ended_at=now,
        )
    )
    return "failed"


def _fail_unexpected(session: Session, run_id: str, stage_name: str | None, exc: Exception) -> str | None:
    """Last-resort handler for an exception that escaped the stage-specific handling. The session may be unusable
    (failed flush/commit), so it is rolled back first; uncommitted work of the failing stage is discarded.
    Never raises. Returns the run's status, or None if the failure could not be recorded (the caller then raises
    RunExecutionError). Logs only safe_traceback(): no exc_info, no chained exceptions, secrets redacted."""
    log.error("Run %s failed unexpectedly during stage %s:\n%s", run_id, stage_name, safe_traceback(exc))
    try:
        session.rollback()
        status = _mark_failed_if_active(session, run_id, stage_name, exc, message=safe_error_text(exc))
        session.commit()
        if status is None:
            run = session.get(Run, run_id)
            status = run.status if run is not None else "failed"
        return status
    except Exception as record_exc:
        # The failure could not even be recorded (e.g. the database is unavailable). The run stays active in the
        # database until recover_interrupted_runs() marks it failed at the next startup.
        log.error("Run %s: could not record the unexpected failure:\n%s", run_id, safe_traceback(record_exc))
        return None


def recover_interrupted_runs(db: Session | None = None) -> list[str]:
    """Called at startup. Runs execute in-process (FastAPI BackgroundTasks), so a run still queued or running when
    the server starts can no longer be executing: mark each one failed, with a RunInterruptedError detail.
    Terminal runs are never touched. Returns the ids of the runs marked failed.

    Only safe while this process is the ONLY server process using the database: the app lifespan calls it after
    taking app.services.instance_lock (and refuses to start without that lock), and before serving any request,
    so no run queued by this process can exist yet. There is no age rule: a queued run is never failed for
    waiting, only for having been left behind by a process that is gone."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        recovered: list[str] = []
        stale = session.query(Run).filter(Run.status.in_(ACTIVE_RUN_STATUSES)).order_by(Run.created_at).all()
        for run in stale:
            previous = run.status
            active = verification.active_attempt(session, run.id)
            if active is not None and active.kind == "reverification":
                # An interrupted RE-verification (queued: committed but its task never ran; or running) leaves the
                # run reviewable: back to awaiting_review, the attempt interrupted (retry allowed).
                if _interrupt_reverification(session, run, active, previous):
                    recovered.append(run.id)
                    log.warning("Run %s: re-verification attempt %s was %s when the server started; marked "
                                "interrupted, run back to awaiting_review", run.id, active.id, active.status)
                continue
            if previous == "queued":
                exc = RunInterruptedError(
                    "The server stopped before this run started (it was queued); no stages ran. It was marked "
                    "failed when the server restarted. Start a new run."
                )
            else:
                exc = RunInterruptedError(
                    f"The server stopped while this run was {previous} (stage '{run.stage or 'queued'}'). It was "
                    "marked failed when the server restarted; no further stages ran. Start a new run."
                )
            if _mark_failed_if_active(session, run.id, run.stage, exc, attempt_status="interrupted") is not None:
                recovered.append(run.id)
                log.warning("Run %s was %s when the server started; marked failed (interrupted)", run.id, previous)
        session.commit()
        return recovered
    finally:
        if owns_session:
            session.close()


def execute_run(run_id: str, db: Session | None = None) -> str:
    """Run the pipeline for a queued run. Stage-specific failures are recorded by each stage (_fail_run); any
    other exception is caught here and leaves the run failed with its detail, never stuck in 'running'.
    A run that is not queued (already started, finished or failed) is left unchanged."""
    owns_session = db is None
    session = db or SessionLocal()
    progress: dict[str, str | None] = {"stage": None}
    missing = False
    try:
        try:
            run = session.get(Run, run_id)
            if not run:
                missing = True
            elif run.status != "queued":
                log.warning("Run %s is '%s', not 'queued': not executed again", run_id, run.status)
                return run.status
            else:
                return _execute_stages(run_id, session, progress)
        except Exception as exc:
            status = _fail_unexpected(session, run_id, progress["stage"], exc)
            if status is not None:
                return status
        # Raised only here, after the except block has ended, so neither exception has a __context__ (or
        # __cause__) holding the original error: nothing of it reaches the ASGI server's traceback.
        if missing:
            raise ValueError(f"Run '{run_id}' not found")
        raise RunExecutionError(run_id, progress["stage"])
    finally:
        if owns_session:
            session.close()


def _execute_stages(run_id: str, db: Session, progress: dict[str, str | None]) -> str:
    owns_session = False   # the session belongs to execute_run
    session = db
    try:
        run = session.get(Run, run_id)
        if not run:
            raise ValueError(f"Run '{run_id}' not found")

        if not _transition(session, run, ("queued",), "running", started_at=run.started_at or utc_now()):
            session.rollback()
            session.refresh(run)
            log.warning("Run %s is '%s', not 'queued': not started", run.id, run.status)
            return run.status
        session.commit()

        cobol_source = _load_cobol_source(session, run.project_id)
        python_source_code = ""
        translation_author = "gemini"
        mappings_payload: list[Any] = []
        rules_payload: list[Any] = []

        for stage_name in PREPARATION_STAGES:
            progress["stage"] = stage_name
            run.stage = stage_name
            session.commit()

            started_at = utc_now()
            attempt_row = StageAttempt(
                id=f"att_{uuid4().hex[:10]}",
                run_id=run.id,
                stage=stage_name,
                attempt=1,
                status="succeeded",
                error_class=None,
                started_at=started_at,
                ended_at=started_at,
            )

            if stage_name == "ingesting":
                if not cobol_source or not cobol_source.strip():
                    return _fail_run(
                        session,
                        run,
                        attempt_row,
                        stage_name,
                        ValueError(f"No COBOL source found for project '{run.project_id}'"),
                    )

            elif stage_name == "scanning":
                assert cobol_source is not None
                try:
                    scan_report = scan_source(cobol_source)
                    scan_bytes = (
                        scan_report.model_dump_json(indent=2).encode("utf-8")
                        if hasattr(scan_report, "model_dump_json")
                        else json.dumps(scan_report, default=str, indent=2).encode("utf-8")
                    )
                    persist_upload(run.project_id, run.id, "scan_report.json", scan_bytes)
                except Exception as exc:
                    return _fail_run(session, run, attempt_row, stage_name, exc)

            elif stage_name == "generating_cases":
                assert cobol_source is not None
                # A generator failure or an empty result fails the run HERE, with its real message in
                # stage_error.json; it is never swallowed into an empty list.
                try:
                    generated_cases = list(generate_tests(cobol_source))
                    if not generated_cases:
                        raise NoTestCasesError(f"The test generator produced no test cases for run '{run.id}'")
                except Exception as exc:
                    _record_stage_error(run, stage_name, exc)
                    return _fail_run(session, run, attempt_row, stage_name, exc)

                for idx, tc in enumerate(generated_cases, start=1):
                    case_id = getattr(tc, "case_id", None) or f"TC-{idx:03d}"
                    stdin_text = getattr(tc, "stdin", "") or ""
                    stdin_sha = getattr(tc, "stdin_sha256", None) or _sha256_text(stdin_text)
                    reason = getattr(tc, "generation_reason", None) or "boundary"
                    input_path, _, _ = persist_upload(
                        run.project_id,
                        run.id,
                        f"{case_id}.stdin",
                        stdin_text.encode("utf-8"),
                    )
                    existing_tc = (
                        session.query(TestCaseRecord)
                        .filter_by(run_id=run.id, case_id=case_id)
                        .first()
                    )
                    if not existing_tc:
                        session.add(
                            TestCaseRecord(
                                id=f"tcr_{uuid4().hex[:10]}",
                                run_id=run.id,
                                case_id=case_id,
                                reason=reason,
                                input_path=input_path,
                                input_sha256=stdin_sha,
                            )
                        )

            elif stage_name == "translating":
                try:
                    (
                        python_source_code,
                        mappings_payload,
                        rules_payload,
                        translation_author,
                    ) = _translate_cobol_strict(cobol_source, session, run)

                    path, sha256, _ = persist_upload(
                        run.project_id,
                        run.id,
                        "v1.py",
                        python_source_code.encode("utf-8"),
                    )
                    existing_version = (
                        session.query(CodeVersion)
                        .filter_by(run_id=run.id, version=1)
                        .first()
                    )
                    if not existing_version:
                        existing_version = CodeVersion(
                            id=f"cv_{uuid4().hex[:10]}",
                            run_id=run.id,
                            version=1,
                            author=translation_author,
                            source_path=path,
                            sha256=sha256,
                            mappings_json=json.dumps(mappings_payload),
                            created_at=utc_now(),
                        )
                        session.add(existing_version)
                    else:
                        existing_version.author = translation_author
                        existing_version.source_path = path
                        existing_version.sha256 = sha256
                        existing_version.mappings_json = json.dumps(mappings_payload)

                    if rules_payload:
                        rules_bytes = json.dumps(rules_payload, default=str, indent=2).encode("utf-8")
                        persist_upload(run.project_id, run.id, "translation_rules.json", rules_bytes)

                    try:
                        from app.api import routes as api_routes

                        api_routes._CODE_VERSIONS[(run.id, 1)] = {
                            "version": 1,
                            "source": python_source_code,
                            "mappings": mappings_payload,
                        }
                    except Exception:
                        pass
                except Exception as exc:
                    _record_stage_error(run, stage_name, exc)   # fixed-text messages only (see translator)
                    return _fail_run(session, run, attempt_row, stage_name, exc)

            attempt_row.ended_at = utc_now()
            session.add(attempt_row)
            session.commit()

        # verifying + comparing: one verification attempt of code version 1 (the "initial" attempt).
        return _run_verification(session, run, None, progress)
    finally:
        if owns_session:
            session.close()


# ---------------------------------------------------------------- verification attempts (H1)
# Transaction boundaries (each numbered step is one transaction):
#   T1/T1'  (routes) create a queued re-verification attempt and move the run awaiting_review -> queued, under the
#           H2 run lock; the background task is registered only after that commit.
#   T3      claim: run queued -> running AND attempt queued -> running (both conditional), or nothing.
#   S1      snapshot: verify the stored candidate's bytes, write verify/<attempt>/candidate.py, record its hash.
#   T4a/b   per case: the COBOL execution row, then the Python execution row, each committed on its own; no write
#           lock is held while a container runs.
#   T5      success: lock the run, insert every comparison, check completeness, attempt running -> succeeded, run
#           running -> awaiting_review; any failed check rolls the whole transaction back.
#   T6      failure: attempt running -> failed (+ failure_kind), run running -> awaiting_review (re-verification)
#           or running -> failed (initial pipeline); executions already committed are kept as diagnostics.


def new_attempt(run_id: str, code_version_id: str, attempt_no: int, kind: str, status: str) -> VerificationAttempt:
    now = utc_now()
    return VerificationAttempt(
        id=f"va_{uuid4().hex[:10]}", run_id=run_id, code_version_id=code_version_id, attempt_no=attempt_no,
        kind=kind, status=status, created_at=now, started_at=now if status == "running" else None,
    )


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _update_attempt(session: Session, attempt: VerificationAttempt, from_status: str, **values: Any) -> bool:
    """Conditional attempt update (WHERE status = from_status); the session's object is synchronised."""
    updated = (
        session.query(VerificationAttempt)
        .filter(VerificationAttempt.id == attempt.id, VerificationAttempt.status == from_status)
        .update({getattr(VerificationAttempt, k): v for k, v in values.items()}, synchronize_session=False)
    )
    if updated == 1:
        session.refresh(attempt)        # re-read inside the same transaction: the object shows what was written
    return updated == 1


def _snapshot_candidate(session: Session, run: Run, attempt: VerificationAttempt, code_ver: CodeVersion) -> Path:
    """S1: the attempt's immutable copy of the candidate. Every case runs against this file, never the original."""
    src = Path(code_ver.source_path) if code_ver.source_path else None
    if src is None or not src.is_file():
        raise CandidateMissingError(
            f"No stored candidate (code version {code_ver.version}) for run '{run.id}'")
    data = src.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if sha != code_ver.sha256:
        raise CandidateIntegrityError(
            "source_hash_mismatch",
            f"The stored candidate of code version {code_ver.version} does not have its recorded SHA-256")
    meta = {"attempt_id": attempt.id, "run_id": run.id, "code_version": code_ver.version,
            "code_version_id": code_ver.id, "kind": attempt.kind, "attempt_no": attempt.attempt_no,
            "code_sha256": sha}
    meta_path = Path(_attempt_file(run, attempt, "attempt.json", json.dumps(meta, indent=2).encode("utf-8")))
    snapshot = meta_path.parent / "candidate.py"
    try:
        with open(snapshot, "xb") as fh:
            fh.write(data)
    except FileExistsError:
        raise CandidateIntegrityError("snapshot_exists",
                                      f"A candidate snapshot already exists for attempt {attempt.id}") from None
    if os.name != "nt":            # on Windows a read-only attribute would only block cleanup; re-hashing protects
        try:
            os.chmod(snapshot, 0o444)
        except OSError:
            pass
    if _file_sha256(snapshot) != code_ver.sha256:
        raise CandidateIntegrityError("snapshot_changed", f"The candidate snapshot of attempt {attempt.id} changed")
    if not _update_attempt(session, attempt, "running", code_sha256=sha, candidate_path=str(snapshot)):
        raise EvidenceIntegrityError("attempt_not_running", f"Attempt {attempt.id} is no longer running")
    session.commit()
    return snapshot


def _check_snapshot(attempt: VerificationAttempt, snapshot: Path) -> None:
    try:
        current = _file_sha256(snapshot)
    except OSError:
        current = None
    if current is None or current != attempt.code_sha256:
        raise CandidateIntegrityError("snapshot_changed",
                                      f"The candidate snapshot of attempt {attempt.id} is missing or changed")


def _snapshot_reference(session: Session, run: Run, attempt: VerificationAttempt) -> Path:
    """S2: the attempt's immutable copy of the original COBOL reference. The project's COBOL ProjectFile must still
    have its recorded SHA-256 (from upload); the copy is what gets compiled. Records the file id and hash."""
    ref = _cobol_source_file(session, run.project_id)
    if ref is None:
        raise ReferenceIntegrityError("reference_missing",
                                      f"No COBOL reference is stored for project '{run.project_id}'", impl="cobol")
    try:
        data = Path(ref.path).read_bytes()
    except OSError:
        raise ReferenceIntegrityError("reference_missing",
                                      f"The stored COBOL reference '{ref.filename}' cannot be read",
                                      impl="cobol") from None
    sha = hashlib.sha256(data).hexdigest()
    if sha != ref.sha256:
        raise ReferenceIntegrityError(
            "reference_hash_mismatch",
            f"The stored COBOL reference '{ref.filename}' does not have its recorded SHA-256", impl="cobol")
    ref_dir = Path(attempt.candidate_path).parent / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    snapshot = ref_dir / sanitize_filename(ref.filename, fallback="reference.cob")
    try:
        with open(snapshot, "xb") as fh:
            fh.write(data)
    except FileExistsError:
        raise ReferenceIntegrityError("reference_snapshot_exists",
                                      f"A COBOL reference snapshot already exists for attempt {attempt.id}",
                                      impl="cobol") from None
    if not _update_attempt(session, attempt, "running", reference_file_id=ref.id, reference_sha256=sha):
        raise EvidenceIntegrityError("attempt_not_running", f"Attempt {attempt.id} is no longer running")
    session.commit()
    _check_reference_snapshot(attempt, snapshot)
    return snapshot


def _check_reference_snapshot(attempt: VerificationAttempt, snapshot: Path) -> None:
    try:
        current = _file_sha256(snapshot)
    except OSError:
        current = None
    if current is None or current != attempt.reference_sha256:
        raise ReferenceIntegrityError("reference_snapshot_changed",
                                      f"The COBOL reference snapshot of attempt {attempt.id} is missing or changed",
                                      impl="cobol")


def _start_initial_attempt(session: Session, run: Run) -> tuple[VerificationAttempt, CodeVersion]:
    """The initial attempt pins code version 1 once translation has stored its final bytes."""
    session.flush()
    code_ver = session.query(CodeVersion).filter_by(run_id=run.id, version=1).first()
    if code_ver is None or not code_ver.source_path or not Path(code_ver.source_path).is_file():
        raise CandidateMissingError(f"No stored candidate (code version 1) for run '{run.id}'")
    attempt = new_attempt(run.id, code_ver.id, verification.next_attempt_no(session, code_ver.id), "initial",
                          "running")
    session.add(attempt)
    session.commit()
    return attempt, code_ver


def _set_stage(session: Session, run: Run, stage: str, progress: dict[str, str | None]) -> None:
    progress["stage"] = stage
    session.query(Run).filter(Run.id == run.id, Run.status == "running").update(
        {Run.stage: stage}, synchronize_session="fetch")
    session.commit()


def _execute_cases(session: Session, run: Run, attempt: VerificationAttempt, code_ver: CodeVersion,
                   snapshot: Path, reference: Path) -> list[tuple[TestCaseRecord, RunnerResult, RunnerResult]]:
    """Compile the reference snapshot once, then per case: COBOL (T4a), reference validity, snapshot check,
    Python (T4b)."""
    tc_rows = (
        session.query(TestCaseRecord)
        .filter_by(run_id=run.id)
        .order_by(TestCaseRecord.case_id.asc())
        .all()
    )
    if not tc_rows:
        raise NoTestCasesError(f"No test cases were generated for run '{run.id}'")

    runner = VerificationRunner(run.id, _runner_workdir(run) / attempt.id)
    # Compile ONCE, before any case runs, from the attempt's verified reference snapshot (checked right before and
    # after, so the compiled bytes are the recorded ones). infra_error raises here (infrastructure). compile_error
    # means the reference is invalid: the attempt fails before any case runs (reference_invalid).
    _check_reference_snapshot(attempt, reference)
    comp = runner.compile(reference)
    _check_reference_snapshot(attempt, reference)
    try:
        _attempt_file(run, attempt, "compile.log", (getattr(comp, "log_text", "") or "").encode("utf-8"))
    except OSError:
        pass
    if not _update_attempt(session, attempt, "running", cobol_compile_status=comp.status):
        raise EvidenceIntegrityError("attempt_not_running", f"Attempt {attempt.id} is no longer running")
    session.commit()
    if comp.status != "ok":
        raise ReferenceInvalidError("cobol_compile_error", "The COBOL reference did not compile", impl="cobol")

    executed: list[tuple[TestCaseRecord, RunnerResult, RunnerResult]] = []
    for tc_row in tc_rows:
        # The same stored input file goes to both implementations as stdin; the adapter checks that both runner
        # results hashed exactly tc_row.input_sha256.
        cobol_res = runner.run_cobol(tc_row.case_id, Path(tc_row.input_path), tc_row.input_sha256)
        _persist_execution(session, run, tc_row, cobol_res, None, attempt)
        session.commit()                                                     # T4a: kept even if Python fails
        runner.raise_if_infra(cobol_res)
        if cobol_res.status != "ok":
            raise ReferenceInvalidError(
                f"cobol_reference_{cobol_res.status}",
                f"The COBOL reference execution of {tc_row.case_id} is not valid ({cobol_res.status})",
                impl="cobol", case_id=tc_row.case_id)

        _check_snapshot(attempt, snapshot)
        py_res = runner.run_python(tc_row.case_id, snapshot, code_ver.version, Path(tc_row.input_path),
                                   tc_row.input_sha256)
        _persist_execution(session, run, tc_row, py_res, code_ver.id, attempt)
        session.commit()                                                     # T4b
        runner.raise_if_infra(py_res)
        executed.append((tc_row, cobol_res, py_res))
    return executed


def _check_success_invariants(session: Session, run: Run, attempt: VerificationAttempt,
                              code_ver: CodeVersion, snapshot: Path) -> None:
    """T5 completeness: raises EvidenceIntegrityError(<failed check>) on any incomplete or inconsistent evidence."""
    def fail(check: str, message: str) -> None:
        raise EvidenceIntegrityError(check, message)

    att = session.get(VerificationAttempt, attempt.id)
    session.refresh(att)
    if att.status != "running":
        fail("attempt_not_running", f"Attempt {att.id} is '{att.status}', not running")
    if att.run_id != run.id or att.code_version_id != code_ver.id or code_ver.run_id != run.id:
        fail("attempt_version_mismatch", "The attempt, its code version and the run do not belong together")
    latest = verification.latest_code_version(session, run)
    if latest is None or latest.id != code_ver.id:
        fail("not_latest_code_version", "The attempt's code version is no longer the latest")
    newest = (session.query(VerificationAttempt).filter(VerificationAttempt.run_id == run.id)
              .order_by(VerificationAttempt.created_at.desc(), VerificationAttempt.id.desc()).first())
    if newest is None or newest.id != att.id:
        fail("not_newest_attempt", "The attempt is no longer the run's newest attempt")
    if att.cobol_compile_status != "ok":
        fail("cobol_not_compiled", "The COBOL reference was not compiled successfully")
    try:
        snap_sha = _file_sha256(snapshot)
    except OSError:
        snap_sha = None
    if not (snap_sha == att.code_sha256 == code_ver.sha256) or att.candidate_path != str(snapshot):
        fail("candidate_hash_mismatch", "The candidate snapshot does not have the code version's recorded bytes")
    ref = session.get(ProjectFile, att.reference_file_id) if att.reference_file_id else None
    if ref is None or ref.project_id != run.project_id or att.reference_sha256 != ref.sha256:
        fail("reference_not_recorded", "The attempt does not record the run's original COBOL reference")

    cases = {tc.id: tc for tc in session.query(TestCaseRecord).filter(TestCaseRecord.run_id == run.id)}
    if not cases:
        fail("no_test_cases", "The run has no test cases")
    cmps = session.query(ComparisonRecord).filter(ComparisonRecord.verification_attempt_id == att.id).all()
    per_case: dict[str, int] = {}
    for c in cmps:
        if c.test_case_id not in cases:
            fail("comparison_foreign_case", "A comparison belongs to a test case of another run")
        if c.code_version_id != code_ver.id:
            fail("comparison_version_mismatch", "A comparison belongs to another code version")
        if c.verdict in (verification.REFERENCE_INVALID, verification.INFRA_ERROR):
            fail("invalid_verdict", f"Verdict {c.verdict} cannot be part of a successful attempt")
        per_case[c.test_case_id] = per_case.get(c.test_case_id, 0) + 1
    if len(cmps) != len(cases) or any(per_case.get(t, 0) != 1 for t in cases):
        fail("comparisons_incomplete", "Not every test case has exactly one comparison in this attempt")

    execs = session.query(ExecutionRecord).filter(ExecutionRecord.verification_attempt_id == att.id).all()
    by_case: dict[tuple[str, str], list[ExecutionRecord]] = {}
    for e in execs:
        if e.test_case_id not in cases:
            fail("execution_foreign_case", "An execution belongs to a test case of another run")
        by_case.setdefault((e.test_case_id, e.impl), []).append(e)
    for tc_id, tc in cases.items():
        cob = by_case.get((tc_id, "cobol"), [])
        py = by_case.get((tc_id, "python"), [])
        if len(cob) != 1 or cob[0].status != "ok":
            fail("cobol_execution_missing", f"{tc.case_id}: no single valid COBOL execution in this attempt")
        if len(py) != 1 or py[0].status not in PYTHON_EVIDENCE_STATUSES:
            fail("python_execution_missing", f"{tc.case_id}: no single usable Python execution in this attempt")
        if py[0].code_version_id != code_ver.id or cob[0].code_version_id is not None:
            fail("execution_version_mismatch", f"{tc.case_id}: execution linked to the wrong code version")
        for e, impl in ((cob[0], "cobol"), (py[0], "python")):
            try:
                res = RunnerResult.model_validate_json(Path(e.runner_json_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                fail("runner_json_unreadable", f"{tc.case_id}: the {impl} runner result file is missing or invalid")
            if res.impl != impl or res.case_id != tc.case_id or res.input_sha256 != tc.input_sha256:
                fail("runner_json_mismatch", f"{tc.case_id}: the {impl} runner result does not match the case")
            if impl == "python" and res.code_version != code_ver.version:
                fail("runner_json_mismatch", f"{tc.case_id}: the python runner result has the wrong code version")
    if len(execs) != 2 * len(cases):
        fail("unexpected_executions", "The attempt has executions beyond one COBOL and one Python per case")


def _finalize_success(session: Session, run: Run, attempt: VerificationAttempt, code_ver: CodeVersion,
                      snapshot: Path, compared: list[tuple[TestCaseRecord, Any, str]], initial: bool,
                      started_at: Any) -> None:
    """T5, one transaction: lock, comparisons, completeness check, attempt succeeded, run awaiting_review."""
    locked = (session.query(Run).filter(Run.id == run.id, Run.status == "running")
              .update({Run.stage: "finalizing"}, synchronize_session="fetch"))
    if locked != 1:
        raise EvidenceIntegrityError("run_not_running", f"Run {run.id} is no longer running")
    session.add_all([
        ComparisonRecord(id=f"cmp_{uuid4().hex[:10]}", test_case_id=tc.id, code_version_id=code_ver.id,
                         verdict=res.verdict, diff_path=diff_path, verification_attempt_id=attempt.id,
                         created_at=utc_now())
        for tc, res, diff_path in compared
    ])
    session.flush()
    _check_success_invariants(session, run, attempt, code_ver, snapshot)
    now = utc_now()
    if not _update_attempt(session, attempt, "running", status="succeeded", ended_at=now):
        raise EvidenceIntegrityError("attempt_not_running", f"Attempt {attempt.id} is no longer running")
    if initial:
        session.add(StageAttempt(id=f"att_{uuid4().hex[:10]}", run_id=run.id, stage="comparing", attempt=1,
                                 status="succeeded", error_class=None, started_at=started_at, ended_at=now))
    if not _transition(session, run, ("running",), "awaiting_review", stage="awaiting_review", ended_at=now):
        raise EvidenceIntegrityError("run_not_running", f"Run {run.id} is no longer running")
    session.commit()


def _fail_attempt(session: Session, run: Run, attempt: VerificationAttempt | None, stage: str,
                  exc: Exception, initial: bool, started_at: Any) -> str:
    """T6. Executions already committed stay (diagnostics); nothing else of the failed step does."""
    session.rollback()
    failure_kind, failed_check = failure_classification(exc)
    known = isinstance(exc, (VerificationCheckError, RunnerInfrastructureError, InputIntegrityError,
                             ComparatorError, CandidateMissingError, NoTestCasesError))
    message = None if known else safe_error_text(exc)
    extra = {"failure_kind": failure_kind, "failed_check": failed_check}
    if attempt is not None:
        extra.update({"attempt_id": attempt.id, "attempt_no": attempt.attempt_no, "kind": attempt.kind})
    if initial or attempt is None:
        error_path = _record_stage_error(run, stage, exc, message=message, extra=extra)
    else:
        try:
            error_path = _attempt_file(run, attempt, "stage_error.json", json.dumps(
                _error_payload(stage, exc, message, extra), indent=2, default=str).encode("utf-8"))
        except OSError:
            error_path = None
    if attempt is not None:
        _update_attempt(session, attempt, "running", status="failed", failure_kind=failure_kind,
                        failed_check=failed_check, error_class=type(exc).__name__, error_path=error_path,
                        ended_at=utc_now())
    if initial:
        attempt_row = StageAttempt(id=f"att_{uuid4().hex[:10]}", run_id=run.id, stage=stage, attempt=1,
                                   status="failed", error_class=None, started_at=started_at, ended_at=started_at)
        return _fail_run(session, run, attempt_row, stage, exc)
    moved = _transition(session, run, ("running",), "awaiting_review", stage="verification_failed",
                        ended_at=utc_now())
    session.commit()
    if not moved:
        session.refresh(run)
        log.warning("Run %s: re-verification failed but the run is now '%s': status left unchanged",
                    run.id, run.status)
    return run.status


def _run_verification(session: Session, run: Run, attempt: VerificationAttempt | None,
                      progress: dict[str, str | None]) -> str:
    """verifying + comparing for ONE attempt. attempt None: the initial pipeline (creates the v1 attempt);
    otherwise an already claimed re-verification attempt."""
    initial = attempt is None
    code_ver: CodeVersion | None = None
    _set_stage(session, run, "verifying", progress)
    started_at = utc_now()
    try:
        if initial:
            attempt, code_ver = _start_initial_attempt(session, run)
        else:
            code_ver = session.get(CodeVersion, attempt.code_version_id)
        snapshot = _snapshot_candidate(session, run, attempt, code_ver)
        reference = _snapshot_reference(session, run, attempt)
        executed = _execute_cases(session, run, attempt, code_ver, snapshot, reference)
    except Exception as exc:
        return _fail_attempt(session, run, attempt, "verifying", exc, initial, started_at)
    if initial:
        session.add(StageAttempt(id=f"att_{uuid4().hex[:10]}", run_id=run.id, stage="verifying", attempt=1,
                                 status="succeeded", error_class=None, started_at=started_at, ended_at=utc_now()))
        session.commit()

    _set_stage(session, run, "comparing", progress)
    started_at = utc_now()
    try:
        # Every comparison is computed in memory first: a ComparatorError on any case writes nothing at all.
        results = [(tc_row, compare(cobol_res, py_res)) for tc_row, cobol_res, py_res in executed]
        compared = [
            (tc_row, res, _attempt_file(run, attempt, f"{tc_row.case_id}_diff.json",
                                        res.model_dump_json(indent=2).encode("utf-8")))
            for tc_row, res in results
        ]
        _finalize_success(session, run, attempt, code_ver, snapshot, compared, initial, started_at)
    except Exception as exc:
        return _fail_attempt(session, run, attempt, "comparing", exc, initial, started_at)
    return run.status


def _claim_reverification(session: Session, run: Run, attempt: VerificationAttempt) -> bool:
    """T3: run queued -> running and attempt queued -> running in one transaction, only for the run's newest
    attempt of its latest code version. Anything else: nothing changes (a duplicate task does nothing)."""
    claimed_run = (session.query(Run).filter(Run.id == run.id, Run.status == "queued")
                   .update({Run.status: "running", Run.stage: "verifying"}, synchronize_session="fetch"))
    if claimed_run != 1:
        session.rollback()
        return False
    ok = attempt.kind == "reverification" and attempt.run_id == run.id
    latest = verification.latest_code_version(session, run)
    ok = ok and latest is not None and latest.id == attempt.code_version_id
    ok = ok and verification.next_attempt_no(session, attempt.code_version_id) == attempt.attempt_no + 1
    ok = ok and _update_attempt(session, attempt, "queued", status="running", started_at=utc_now())
    if not ok:
        session.rollback()
        return False
    session.commit()
    return True


def _fail_reverification_unexpected(session: Session, attempt_id: str, stage: str | None,
                                    exc: BaseException) -> None:
    """Last resort for an exception that escaped the re-verification's own handling. Never raises; if even this
    cannot be recorded, startup recovery marks the attempt interrupted."""
    log.error("Verification attempt %s failed unexpectedly during stage %s:\n%s", attempt_id, stage,
              safe_traceback(exc))
    try:
        session.rollback()
        attempt = session.get(VerificationAttempt, attempt_id)
        if attempt is None or attempt.status not in ("queued", "running"):
            return
        run = session.get(Run, attempt.run_id)
        payload = _error_payload(stage or "verifying", exc, safe_error_text(exc),
                                 {"failure_kind": "internal", "attempt_id": attempt.id})
        try:
            error_path = _attempt_file(run, attempt, "stage_error.json",
                                       json.dumps(payload, indent=2, default=str).encode("utf-8"))
        except OSError:
            error_path = None
        from_status = attempt.status
        new_status = "failed" if from_status == "running" else "interrupted"
        if _update_attempt(session, attempt, from_status, status=new_status,
                           failure_kind="internal" if new_status == "failed" else "interrupted",
                           error_class=type(exc).__name__, error_path=error_path, ended_at=utc_now()):
            _transition(session, run, ACTIVE_RUN_STATUSES, "awaiting_review", stage="verification_failed",
                        ended_at=utc_now())
        session.commit()
    except Exception as record_exc:
        log.error("Verification attempt %s: could not record the unexpected failure:\n%s", attempt_id,
                  safe_traceback(record_exc))


def execute_verification(attempt_id: str, db: Session | None = None) -> str | None:
    """Background task for a queued re-verification attempt. Safe to call more than once for the same attempt:
    only the call that claims it (T3) executes anything. Returns the run's status, or None if the attempt does
    not exist."""
    owns_session = db is None
    session = db or SessionLocal()
    progress: dict[str, str | None] = {"stage": None}
    try:
        try:
            attempt = session.get(VerificationAttempt, attempt_id)
            if attempt is None:
                log.warning("Verification attempt %s not found: nothing executed", attempt_id)
                return None
            run = session.get(Run, attempt.run_id)
            if not _claim_reverification(session, run, attempt):
                session.refresh(run)
                log.warning("Verification attempt %s not claimed (run '%s', attempt '%s'): nothing executed",
                            attempt_id, run.status, attempt.status)
                return run.status
            return _run_verification(session, run, attempt, progress)
        except Exception as exc:
            _fail_reverification_unexpected(session, attempt_id, progress["stage"], exc)
            try:
                attempt = session.get(VerificationAttempt, attempt_id)
                run = session.get(Run, attempt.run_id) if attempt is not None else None
                return run.status if run is not None else None
            except Exception:
                return None
    finally:
        if owns_session:
            session.close()


def _interrupt_reverification(session: Session, run: Run, attempt: VerificationAttempt, previous: str) -> bool:
    """Startup recovery of a re-verification attempt left queued or running: attempt -> interrupted, run ->
    awaiting_review (stage verification_interrupted). Conditional; the caller commits."""
    code_ver = session.get(CodeVersion, attempt.code_version_id)
    version = code_ver.version if code_ver is not None else "?"
    state = "queued (its task never started)" if attempt.status == "queued" else "running"
    exc = RunInterruptedError(
        f"The server stopped while code version {version} was being re-verified (attempt {attempt.attempt_no}, "
        f"{state}); no result was recorded. Retry the verification.")
    payload = _error_payload(run.stage or "verifying", exc, None,
                             {"failure_kind": "interrupted", "attempt_id": attempt.id})
    try:
        error_path = _attempt_file(run, attempt, "stage_error.json",
                                   json.dumps(payload, indent=2, default=str).encode("utf-8"))
    except OSError:
        error_path = None
    if not _update_attempt(session, attempt, attempt.status, status="interrupted", failure_kind="interrupted",
                           error_class="RunInterruptedError", error_path=error_path, ended_at=utc_now()):
        return False
    return _transition(session, run, (previous,), "awaiting_review", stage="verification_interrupted",
                       ended_at=utc_now())


def run_pipeline(source_path: str) -> dict[str, str]:
    return {"source_path": source_path, "status": "ready"}
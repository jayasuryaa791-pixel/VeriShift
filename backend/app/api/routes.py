from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, get_db
from app.models import (
    CodeVersion,
    ComparisonRecord,
    Project,
    ProjectFile,
    ReviewRecord,
    Run,
    TestCaseRecord,
    VerificationAttempt,
    utc_now,
)
from app.schemas.api import (
    CodeUpdateRequest,
    CodeUpdateResponse,
    VerifyRequest,
    VerifyResponse,
    ProjectCreateRequest,
    ProjectResponse,
    ReviewCreateRequest,
    ReviewCreateResponse,
    RunCreateRequest,
    RunQueuedResponse,
    RunStatusResponse,
    RuleItem,
)
from app.schemas.common import JobAccepted
from app.services.ingest import compute_sha256, persist_upload, sanitize_filename, validate_upload
from app.services.orchestrator import execute_run, execute_verification, new_attempt
from app.services.report import build_run_report
from app.services.scanner import scan_source
from app.services import verification

router = APIRouter(prefix="/api")

_CODE_VERSIONS: dict[tuple[str, int], dict[str, Any]] = {}


def _api_error(status_code: int, code: str, message: str, details: dict[str, Any] | None = None) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "details": details or {}},
    )


log = logging.getLogger(__name__)

# ---------------------------------------------------------------- run-state transitions (H2)
# queued -> running -> awaiting_review | failed            (orchestrator; conditional updates)
# awaiting_review -> queued (PUT /code adds vN + a queued re-verification attempt; POST /verify retries)  (H1)
# queued -> running -> awaiting_review                      (re-verification; success OR failure, never failed)
# awaiting_review -> accepted | accepted_with_mismatches    (accept: latest version, its CURRENT attempt succeeded)
# awaiting_review | failed -> rejected                      (reject)
# accepted, accepted_with_mismatches, rejected: terminal.
# Every request-side transition starts with a CONDITIONAL UPDATE of the run row. On SQLite that statement takes the
# database write lock, so every check that follows (latest code version, verification completeness) and the write
# itself happen in one transaction that no other writer (another request or the background run) can interleave.
EDITABLE_STATUSES = ("awaiting_review",)
ACCEPTABLE_STATUSES = ("awaiting_review",)
REJECTABLE_STATUSES = ("awaiting_review", "failed")


def _lock_run_if(db: Session, run_id: str, statuses: tuple[str, ...]) -> bool:
    """Take the write lock on the run row, but only if its status is one of `statuses` (atomically). A no-op
    UPDATE: SQLite counts the matched row, so 1 means 'locked and in an allowed status'. Raises 503 when the database
    stays locked by another writer beyond the driver's busy timeout."""
    try:
        matched = (
            db.query(Run)
            .filter(Run.id == run_id, Run.status.in_(statuses))
            .update({Run.status: Run.status}, synchronize_session=False)
        )
    except OperationalError:
        db.rollback()
        raise _api_error(503, "database_busy", "The database is busy; retry the request") from None
    return matched == 1


def _latest_code_version(db: Session, run_id: str) -> int:
    return db.query(func.max(CodeVersion.version)).filter(CodeVersion.run_id == run_id).scalar() or 1


def _is_code_version_conflict(exc: IntegrityError) -> bool:
    """True only for the (run_id, version) uniqueness constraint; any other integrity failure is not a stale base."""
    text = str(getattr(exc, "orig", exc))
    return "uq_run_code_version" in text or (
        "UNIQUE constraint failed" in text and "code_versions.run_id" in text and "code_versions.version" in text
    )


def _code_version_filename(version: int, code_version_id: str) -> str:
    """File name for a code version written by PUT /code: unique per attempt (the row id is in it), so a failed
    request's cleanup can only ever delete its own file, never the file of a request that committed meanwhile with
    the same version number. Readers never rebuild this name: they use CodeVersion.source_path, so files stored
    under the older 'vN.py' name keep working."""
    return f"v{version}-{code_version_id}.py"


def _remove_unreferenced_file(db: Session, path: str | None) -> None:
    """Delete a code file this request wrote, unless some code version row references it. Safe after rollback
    (when the write lock is already released) only because `path` is unique to this request; see
    _code_version_filename."""
    if not path:
        return
    try:
        referenced = db.query(CodeVersion.id).filter(CodeVersion.source_path == path).first() is not None
    except Exception:
        referenced = True               # cannot tell: keep the file rather than risk deleting a referenced one
    if referenced:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        log.warning("Could not remove the unsaved code file %s", path)


def _run_in_background(run_id: str) -> None:
    db = SessionLocal()
    try:
        execute_run(run_id, db=db)
    finally:
        db.close()


def _verify_in_background(attempt_id: str) -> None:
    db = SessionLocal()
    try:
        execute_verification(attempt_id, db=db)
    finally:
        db.close()


def _queue_reverification(db: Session, run_id: str, code_ver: CodeVersion) -> VerificationAttempt:
    """Inside the caller's locked transaction (run awaiting_review): a queued re-verification attempt for code_ver
    and the run awaiting_review -> queued. The caller commits, THEN registers the background task."""
    attempt = new_attempt(run_id, code_ver.id, verification.next_attempt_no(db, code_ver.id), "reverification",
                          "queued")
    db.add(attempt)
    db.flush()
    queued = (
        db.query(Run)
        .filter(Run.id == run_id, Run.status == "awaiting_review")
        .update({Run.status: "queued", Run.stage: "queued"}, synchronize_session="fetch")
    )
    if queued != 1:
        raise RuntimeError(f"run {run_id} left awaiting_review inside its own locked transaction")
    return attempt


def _artifact_path(project_id: str, run_id: str, filename: str) -> Path:
    base_dir = Path(settings.runs_dir) if hasattr(settings, "runs_dir") else Path("runs")
    return base_dir / "projects" / project_id / run_id / filename


def _extract_rules_from_scan(scan_data: dict[str, Any]) -> list[RuleItem]:
    items: list[RuleItem] = []
    seen_ids: set[str] = set()

    for group_key, default_cat in (
        ("unsupported_constructs", "unsupported"),
        ("uncertain_constructs", "uncertain"),
        ("findings", "finding"),
    ):
        raw_list = scan_data.get(group_key) or []
        if not isinstance(raw_list, list):
            continue
        for idx, entry in enumerate(raw_list, start=1):
            if not isinstance(entry, dict):
                continue
            rule_id = str(entry.get("rule_id") or entry.get("id") or f"{group_key[:4].upper()}-{idx:03d}")
            if rule_id in seen_ids:
                rule_id = f"{rule_id}_{idx}"
            seen_ids.add(rule_id)

            line_val = entry.get("line") or entry.get("line_number")
            lines = [int(line_val)] if isinstance(line_val, int) else []
            title = str(entry.get("title") or entry.get("construct") or entry.get("code") or rule_id)
            summary = str(entry.get("message") or entry.get("detail") or entry.get("description") or title)
            category = str(entry.get("category") or entry.get("severity") or default_cat)

            items.append(
                RuleItem(
                    id=rule_id,
                    title=title,
                    category=category,
                    summary=summary,
                    lines=lines,
                )
            )
    return items


@router.post("/jobs", response_model=JobAccepted)
async def create_job(source: UploadFile = File(...)) -> JobAccepted:
    if not source.filename or not source.filename.lower().endswith((".cob", ".cbl")):
        raise _api_error(400, "invalid_extension", "Upload a .cob or .cbl file")
    data = await source.read()
    report = validate_upload(data, role="cobol_source")
    if not report.valid:
        raise _api_error(400, "invalid_upload", "; ".join(report.errors), {"errors": report.errors})
    return JobAccepted(
        job_id=f"job_{uuid4().hex[:8]}",
        status="accepted",
        message="Upload accepted; use /api/runs for full pipeline workflow.",
    )


@router.post("/projects", response_model=ProjectResponse, status_code=201)
def create_project(payload: ProjectCreateRequest, db: Session = Depends(get_db)) -> ProjectResponse:
    project = Project(
        id=f"proj_{uuid4().hex[:10]}",
        name=payload.name,
        description=payload.description,
        created_at=utc_now(),
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    return ProjectResponse(
        id=project.id,
        name=project.name,
        description=project.description,
        created_at=project.created_at,
    )


@router.post("/projects/{project_id}/files", status_code=201)
async def upload_project_file(
    project_id: str,
    file: UploadFile = File(...),
    role: Literal["cobol_source", "input_data", "expected_output"] = Form("cobol_source"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    project = db.get(Project, project_id)
    if not project:
        raise _api_error(404, "project_not_found", f"Project '{project_id}' not found")

    data = await file.read()
    report = validate_upload(data, role=role)
    if not report.valid:
        raise _api_error(422, "validation_failed", "Uploaded file failed validation", {"errors": report.errors})

    file_id = f"file_{uuid4().hex[:10]}"
    safe_name = sanitize_filename(file.filename)
    stored_path, sha256, size = persist_upload(project_id, file_id, safe_name, data)

    record = ProjectFile(
        id=file_id,
        project_id=project_id,
        role=role,
        filename=safe_name,
        path=stored_path,
        sha256=sha256,
        size=size,
        created_at=utc_now(),
    )
    db.add(record)
    db.commit()

    return {
        "file_id": file_id,
        "role": role,
        "sha256": sha256,
        "size": size,
        "validation": report.model_dump(),
    }


@router.post("/runs", response_model=RunQueuedResponse, status_code=202)
def create_run(
    payload: RunCreateRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> RunQueuedResponse:
    # Always 404 for an unknown project: a run without a project has no COBOL source to verify. (USE_FIXTURE_MOCKS
    # no longer bypasses this; the frontend's fixture mode never calls the backend.)
    project = db.get(Project, payload.project_id)
    if not project:
        raise _api_error(404, "project_not_found", f"Project '{payload.project_id}' not found")

    run_id = f"run_{uuid4().hex[:10]}"
    run = Run(
        id=run_id,
        project_id=payload.project_id,
        mode=payload.config.mode,
        status="queued",
        stage="queued",
        config_json=payload.config.model_dump_json(),
        created_at=utc_now(),
    )
    db.add(run)

    v1_id = f"cv_{uuid4().hex[:10]}"
    initial_source = "# Translating COBOL source...\n"
    v1_path, v1_sha, _ = persist_upload(payload.project_id, run_id, "v1.py", initial_source.encode("utf-8"))
    db.add(
        CodeVersion(
            id=v1_id,
            run_id=run_id,
            version=1,
            author="gemini",
            source_path=v1_path,
            sha256=v1_sha,
            mappings_json="[]",
            created_at=utc_now(),
        )
    )
    db.commit()
    _CODE_VERSIONS[(run_id, 1)] = {"version": 1, "source": initial_source, "mappings": []}

    background_tasks.add_task(_run_in_background, run_id)
    return RunQueuedResponse(run_id=run_id, status="queued")


@router.get("/runs/{run_id}", response_model=RunStatusResponse)
def get_run(run_id: str, db: Session = Depends(get_db)) -> RunStatusResponse:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    latest_ver = max((v.version for v in run.code_versions), default=1)
    # Everything about verification comes from ONE state: the CURRENT attempt of the reported version (the reviewed
    # one, else the latest). An older successful attempt, or an older version, is never reported as current.
    view = verification.verification_view(db, run)
    return RunStatusResponse(
        run_id=run.id,
        project_id=run.project_id,
        mode=run.mode,  # type: ignore[arg-type]
        status=run.status,
        stage=run.stage,
        started_at=run.started_at,
        verdict_counts=view["verdict_counts"],
        verdict_counts_code_version=view["verdict_counts_code_version"],
        verification_outcome=view["outcome"],
        code_version=latest_ver,
        errors=view["errors"],
        latest_verification=view["latest_verification"],
        legacy_verification=view["legacy_verification"],
        acceptable=view["acceptable"],
        acceptance_blockers=view["acceptance_blockers"],
        retry_allowed=view["retry_allowed"],
        retry_blocked_reason=view["retry_blocked_reason"],
        next_actions=view["next_actions"],
    )


@router.get("/runs/{run_id}/events")
def stream_run_events(run_id: str, db: Session = Depends(get_db)) -> StreamingResponse:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    def event_generator():
        payload = {"run_id": run_id, "stage": run.stage or "queued", "state": run.status}
        yield f"id: 1\nevent: stage\ndata: {json.dumps(payload)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.get("/runs/{run_id}/rules", response_model=list[RuleItem])
def get_run_rules(run_id: str, db: Session = Depends(get_db)) -> list[RuleItem]:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    scan_path = _artifact_path(run.project_id, run.id, "scan_report.json")
    if scan_path.exists():
        try:
            scan_data = json.loads(scan_path.read_text(encoding="utf-8"))
            if isinstance(scan_data, dict):
                return _extract_rules_from_scan(scan_data)
        except (OSError, json.JSONDecodeError):
            pass

    files = (
        db.query(ProjectFile)
        .filter(ProjectFile.project_id == run.project_id)
        .order_by(ProjectFile.created_at.asc())
        .all()
    )
    cobol_file = next((f for f in files if f.role == "cobol_source"), files[0] if files else None)
    if cobol_file and cobol_file.path:
        try:
            source_text = Path(cobol_file.path).read_text(encoding="utf-8", errors="replace")
            report = scan_source(source_text)
            dumped = report.model_dump() if hasattr(report, "model_dump") else {}
            if isinstance(dumped, dict):
                return _extract_rules_from_scan(dumped)
        except Exception:
            pass

    return []


@router.get("/runs/{run_id}/code")
def get_run_code(
    run_id: str,
    version: int | None = Query(default=None, ge=1),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    versions = sorted([v.version for v in run.code_versions]) or [1]
    target_version = version if version is not None else versions[-1]
    db_ver = (
        db.query(CodeVersion)
        .filter(CodeVersion.run_id == run_id, CodeVersion.version == target_version)
        .first()
    )
    entry = _CODE_VERSIONS.get((run_id, target_version))

    if db_ver and db_ver.source_path:
        try:
            source_text = Path(db_ver.source_path).read_text(encoding="utf-8")
        except OSError:
            source_text = entry["source"] if entry else ""
        mappings = json.loads(db_ver.mappings_json or "[]")
        _CODE_VERSIONS[(run_id, target_version)] = {
            "version": target_version,
            "source": source_text,
            "mappings": mappings,
        }
    elif entry:
        source_text = entry["source"]
        mappings = entry["mappings"]
    else:
        raise _api_error(404, "code_version_not_found", f"Version {target_version} not found for run '{run_id}'")

    return {
        "version": target_version,
        "source": source_text,
        "mappings": mappings,
        "mapping_report": {"coverage_pct": 0.0, "unmapped_cobol": [], "unmapped_python": []},
        "versions": versions,
    }


@router.put("/runs/{run_id}/code", response_model=CodeUpdateResponse)
def update_run_code(run_id: str, payload: CodeUpdateRequest, background_tasks: BackgroundTasks = None,
                    db: Session = Depends(get_db)) -> CodeUpdateResponse:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    # Status first, under the write lock: only a run awaiting review can get a new version. Never reopens a
    # queued/running (being executed), failed, accepted or rejected run.
    if not _lock_run_if(db, run_id, EDITABLE_STATUSES):
        db.rollback()
        db.refresh(run)
        raise _api_error(
            409,
            "run_not_editable",
            f"Run '{run_id}' is '{run.status}': code can only be edited while the run is awaiting review",
            {"status": run.status},
        )

    # Read the latest version INSIDE the locked transaction, so a concurrent edit that committed first is seen.
    latest_version = _latest_code_version(db, run_id)
    if payload.base_version != latest_version:
        db.rollback()
        raise _api_error(
            409,
            "stale_base_version",
            f"base_version {payload.base_version} does not match latest version {latest_version}",
            {"expected_base_version": latest_version},
        )

    next_version = latest_version + 1
    data = payload.source.encode("utf-8")
    mappings = payload.mappings if payload.mappings is not None else []
    cv = CodeVersion(
        id=f"cv_{uuid4().hex[:10]}",
        run_id=run_id,
        version=next_version,
        author="human",
        source_path="",                  # set once the file is written (below)
        sha256=compute_sha256(data),
        mappings_json=json.dumps(mappings),
        created_at=utc_now(),
    )
    written: str | None = None
    attempt: VerificationAttempt | None = None
    try:
        db.add(cv)
        db.flush()                       # the row's constraints are checked BEFORE any file is written
        written, _, _ = persist_upload(run.project_id, run_id, _code_version_filename(next_version, cv.id), data)
        cv.source_path = written
        db.flush()
        # H1: the new version is re-verified. Same transaction: the version, its queued attempt, run -> queued.
        attempt = _queue_reverification(db, run_id, cv)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        _remove_unreferenced_file(db, written)
        if _is_code_version_conflict(exc):
            latest_now = _latest_code_version(db, run_id)
            raise _api_error(
                409,
                "stale_base_version",
                f"base_version {payload.base_version} does not match latest version {latest_now}",
                {"expected_base_version": latest_now},
            ) from None
        raise _api_error(500, "code_version_not_saved", "The new code version could not be saved") from None
    except OperationalError:
        db.rollback()
        _remove_unreferenced_file(db, written)
        raise _api_error(503, "database_busy", "The database is busy; retry the request") from None
    except BaseException:
        db.rollback()
        _remove_unreferenced_file(db, written)
        raise

    _CODE_VERSIONS[(run_id, next_version)] = {
        "version": next_version,
        "source": payload.source,
        "mappings": mappings,
    }
    # Registered only after the commit. If the task never runs (process ends, response not sent), the attempt stays
    # queued: POST /verify re-dispatches it, and startup recovery marks it interrupted.
    if background_tasks is not None:
        background_tasks.add_task(_verify_in_background, attempt.id)
    return CodeUpdateResponse(version=next_version, verification_run_status="queued")


@router.post("/runs/{run_id}/verify", response_model=VerifyResponse, status_code=202)
def verify_code_version(run_id: str, payload: VerifyRequest, background_tasks: BackgroundTasks = None,
                        db: Session = Depends(get_db)) -> VerifyResponse:
    """Retry the verification of the latest code version (new attempt), or re-dispatch its queued attempt whose
    background task never ran. Retry is refused when it cannot help (retry_rule)."""
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")
    code_ver = db.query(CodeVersion).filter(CodeVersion.run_id == run_id,
                                            CodeVersion.version == payload.code_version).first()
    if not code_ver:
        raise _api_error(404, "code_version_not_found", f"Code version {payload.code_version} not found")

    # Re-dispatch: no state change, so no lock. A duplicate task is harmless: only one can claim the attempt.
    if run.status == "queued":
        active = verification.active_attempt(db, run_id)
        current = verification.current_attempt(db, code_ver)
        if (active is not None and current is not None and active.id == current.id
                and current.status == "queued" and current.kind == "reverification"):
            if background_tasks is not None:
                background_tasks.add_task(_verify_in_background, current.id)
            return VerifyResponse(code_version=code_ver.version, attempt_id=current.id,
                                  attempt_no=current.attempt_no, status=current.status, redispatched=True,
                                  verification_run_status="queued")

    if not _lock_run_if(db, run_id, ("awaiting_review",)):
        db.rollback()
        db.refresh(run)
        if run.status in ("queued", "running"):
            raise _api_error(409, "verification_in_progress",
                             f"Run '{run_id}' is '{run.status}': a verification is already in progress",
                             {"status": run.status})
        raise _api_error(409, "run_not_verifiable",
                         f"Run '{run_id}' is '{run.status}': only a run awaiting review can be re-verified",
                         {"status": run.status})
    latest_version = _latest_code_version(db, run_id)
    if payload.code_version != latest_version:
        db.rollback()
        raise _api_error(409, "not_latest_code_version",
                         f"Cannot re-verify code version {payload.code_version}: version {latest_version} is newer",
                         {"code_version": payload.code_version, "latest_code_version": latest_version})
    state = verification.version_state(db, run, code_ver)
    allowed, reason = verification.retry_rule(run, state)
    if not allowed:
        db.rollback()
        current = state.attempt
        raise _api_error(409, "retry_not_allowed",
                         f"Code version {payload.code_version} cannot be re-verified: {reason}",
                         {"code_version": payload.code_version,
                          "attempt_id": current.id if current is not None else None,
                          "failure_kind": current.failure_kind if current is not None else None,
                          "failed_check": current.failed_check if current is not None else None,
                          "reason": reason})
    try:
        attempt = _queue_reverification(db, run_id, code_ver)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _api_error(409, "verification_in_progress", "Another verification of this run is already active",
                         {"status": "queued"}) from None
    except OperationalError:
        db.rollback()
        raise _api_error(503, "database_busy", "The database is busy; retry the request") from None
    if background_tasks is not None:
        background_tasks.add_task(_verify_in_background, attempt.id)
    return VerifyResponse(code_version=code_ver.version, attempt_id=attempt.id, attempt_no=attempt.attempt_no,
                          status="queued", redispatched=False, verification_run_status="queued")


@router.get("/runs/{run_id}/results")
def get_run_results(
    run_id: str,
    verdict: str | None = Query(default=None),
    version: int | None = Query(default=None, ge=1),
    attempt: int | None = Query(default=None, ge=1),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Per-case results of ONE code version: `version` (default: the reported one, i.e. the reviewed version, else
    the latest). By default the version's CURRENT attempt: its verdicts only when it succeeded, otherwise every
    case with verdict null. `attempt=K` returns that historical attempt, marked current: false."""
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    cases_q = db.query(TestCaseRecord).filter(TestCaseRecord.run_id == run_id).order_by(TestCaseRecord.case_id).all()
    if version is not None:
        code_ver = (db.query(CodeVersion)
                    .filter(CodeVersion.run_id == run_id, CodeVersion.version == version).first())
    else:
        code_ver = verification.reported_code_version(db, run)

    selected: VerificationAttempt | None = None
    current = verification.current_attempt(db, code_ver) if code_ver is not None else None
    if attempt is not None:
        if code_ver is None:
            raise _api_error(404, "code_version_not_found", f"Code version {version} not found")
        selected = (db.query(VerificationAttempt)
                    .filter(VerificationAttempt.code_version_id == code_ver.id,
                            VerificationAttempt.attempt_no == attempt).first())
        if selected is None:
            raise _api_error(404, "attempt_not_found",
                             f"Attempt {attempt} of code version {code_ver.version} not found")
    else:
        selected = current

    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    if code_ver is not None:
        cmps = verification.evidence_comparisons(db, run, code_ver, selected)
        show_uncompared = selected is not None and selected.status != "succeeded"
        for tc in cases_q:
            cmp = cmps.get(tc.id)
            if cmp is None and not show_uncompared:
                continue
            if verdict and (cmp is None or cmp.verdict != verdict):
                continue
            stdin_text = ""
            if tc.input_path:
                try:
                    stdin_text = Path(tc.input_path).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    stdin_text = ""
            diff_details: list[Any] = []
            if cmp is not None:
                counts[cmp.verdict] = counts.get(cmp.verdict, 0) + 1
                if cmp.diff_path:
                    try:
                        diff_obj = json.loads(Path(cmp.diff_path).read_text(encoding="utf-8"))
                        if isinstance(diff_obj, dict) and isinstance(diff_obj.get("differences"), list):
                            diff_details = diff_obj["differences"]
                    except (OSError, json.JSONDecodeError):
                        pass
            rows.append(
                {
                    "case_id": tc.case_id,
                    "reason": tc.reason,
                    "stdin": stdin_text,
                    "verdict": cmp.verdict if cmp is not None else None,
                    "diff_path": cmp.diff_path if cmp is not None else None,
                    "differences": diff_details,
                }
            )

    attempt_info = None
    if selected is not None and code_ver is not None:
        attempt_info = verification.describe_attempt(
            db, selected, code_ver, current=current is not None and selected.id == current.id,
            summary=verification.summarise_version(db, run, code_ver, selected))
    return {
        "summary": {"total_cases": len(cases_q), "verdict_counts": counts},
        "cases": rows,
        "code_version": code_ver.version if code_ver is not None else None,
        "current": attempt_info["current"] if attempt_info is not None else (code_ver is not None),
        "current_attempt": attempt_info,
        "filter": {"verdict": verdict, "version": version, "attempt": attempt},
    }


@router.post("/runs/{run_id}/review", response_model=ReviewCreateResponse, status_code=201)
def create_review(run_id: str, payload: ReviewCreateRequest, db: Session = Depends(get_db)) -> ReviewCreateResponse:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    if payload.decision == "reject" and not payload.comment.strip():
        raise _api_error(422, "comment_required", "A comment is required when rejecting a translation")

    code_ver = db.query(CodeVersion).filter(CodeVersion.run_id == run_id, CodeVersion.version == payload.code_version).first()
    if not code_ver:
        raise _api_error(404, "code_version_not_found", f"Code version {payload.code_version} not found")

    # Write lock first (conditional on the status), then every check, then the transition: one transaction, so no
    # concurrent PUT /code, review, retry or background run can change what was checked before the decision.
    allowed = ACCEPTABLE_STATUSES if payload.decision == "accept" else REJECTABLE_STATUSES
    if not _lock_run_if(db, run_id, allowed):
        db.rollback()
        db.refresh(run)
        if payload.decision == "reject":
            raise _api_error(
                409,
                "run_not_reviewable",
                f"Run '{run_id}' is '{run.status}': it can only be rejected while awaiting review or after failing",
                {"status": run.status},
            )
        summary = verification.summarise_version(db, run, code_ver)
        raise _api_error(
            422,
            "verification_incomplete",
            f"Cannot accept code version {payload.code_version}: its verification is not complete",
            {"status": run.status, "code_version": payload.code_version, "test_cases": summary.test_cases,
             "compared": summary.compared},
        )

    summary = verification.summarise_version(db, run, code_ver)
    if payload.decision == "accept":
        # Accept only the LATEST code version (a newer edit supersedes it), and only when its CURRENT attempt
        # succeeded with complete evidence (or, for legacy data, complete comparisons) and no comparison is
        # REFERENCE_INVALID or INFRA_ERROR. A refused accept writes nothing (rolled back).
        latest_version = _latest_code_version(db, run_id)
        if payload.code_version != latest_version:
            db.rollback()
            raise _api_error(
                409,
                "not_latest_code_version",
                f"Cannot accept code version {payload.code_version}: version {latest_version} is newer",
                {"code_version": payload.code_version, "latest_code_version": latest_version},
            )
        state = verification.version_state(db, run, code_ver)
        refusal = _acceptance_refusal(run, payload.code_version, state)
        if refusal is not None:
            db.rollback()
            raise refusal
        summary = state.summary

    review_id = f"rev_{uuid4().hex[:10]}"
    db.add(
        ReviewRecord(
            id=review_id,
            run_id=run_id,
            code_version_id=code_ver.id,
            decision=payload.decision,
            comment=payload.comment,
            acknowledged_flags_json=json.dumps(payload.acknowledged_flags),
            created_at=utc_now(),
        )
    )
    if payload.decision == "accept":
        # Mismatches may be accepted, but never under the plain "accepted" status: the run status (shown by get_run,
        # the report and the frontend) says so explicitly.
        run.status = "accepted" if summary.all_match else "accepted_with_mismatches"
    else:
        run.status = "rejected"
    db.commit()
    return ReviewCreateResponse(review_id=review_id, status=run.status, verification=summary)


def _acceptance_refusal(run: Run, code_version: int, state: verification.VersionState) -> HTTPException | None:
    """The 422 that refuses an acceptance of `code_version`, or None when it may be accepted."""
    incomplete = _api_error(
        422, "verification_incomplete",
        f"Cannot accept code version {code_version}: its verification is not complete",
        {"status": run.status, "code_version": code_version, "test_cases": state.summary.test_cases,
         "compared": state.summary.compared})
    if state.mode == "attempt":
        att = state.attempt
        if att.status == "failed" and att.failure_kind == "reference_invalid":
            err = verification.attempt_error(att)
            return _api_error(
                422, "reference_invalid",
                f"Cannot accept code version {code_version}: the COBOL reference is invalid ({att.failed_check})",
                {"code_version": code_version, "attempt_id": att.id, "attempt_no": att.attempt_no,
                 "failed_check": att.failed_check, "case_id": err.get("case_id")})
        if att.status in ("failed", "interrupted"):
            return _api_error(
                422, "verification_failed",
                f"Cannot accept code version {code_version}: its current verification attempt "
                f"{att.attempt_no} {att.status} ({att.failure_kind})",
                {"code_version": code_version, "attempt_id": att.id, "attempt_no": att.attempt_no,
                 "failure_kind": att.failure_kind})
        if att.status != "succeeded" or not state.complete:
            return incomplete
        bad = set(state.summary.verdict_counts) & {verification.REFERENCE_INVALID, verification.INFRA_ERROR}
        if verification.REFERENCE_INVALID in bad:
            return _api_error(422, "reference_invalid",
                              f"Cannot accept code version {code_version}: the COBOL reference is invalid",
                              {"code_version": code_version, "attempt_id": att.id, "attempt_no": att.attempt_no,
                               "failed_check": None, "case_id": None})
        if bad:
            return _api_error(422, "verification_failed",
                              f"Cannot accept code version {code_version}: an execution failed (infrastructure)",
                              {"code_version": code_version, "attempt_id": att.id, "attempt_no": att.attempt_no,
                               "failure_kind": "infrastructure"})
        return None
    if state.mode == "legacy":
        ref, infra = state.legacy_reference_invalid_cases, state.legacy_infra_error_cases
        if ref:
            return _api_error(
                422, "reference_invalid",
                f"Cannot accept code version {code_version}: the COBOL reference is invalid for {len(ref)} case(s)",
                {"code_version": code_version, "legacy": True, "reference_invalid_cases": ref,
                 "infra_error_cases": infra})
        if infra:
            return _api_error(
                422, "verification_failed",
                f"Cannot accept code version {code_version}: {len(infra)} case(s) could not execute "
                "(infrastructure); this does not show that the COBOL reference is invalid",
                {"code_version": code_version, "legacy": True, "failure_kind": "infrastructure",
                 "infra_error_cases": infra})
        return None if state.complete else incomplete
    return incomplete


@router.get("/runs/{run_id}/report")
def get_run_report(
    run_id: str,
    fmt: Literal["md", "html", "json"] = Query(default="md", alias="format"),
    db: Session = Depends(get_db),
):
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    content, media_type = build_run_report(run, fmt=fmt, db=db)
    return PlainTextResponse(content, media_type=media_type)
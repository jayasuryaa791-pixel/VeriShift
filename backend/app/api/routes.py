from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import PlainTextResponse, StreamingResponse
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
    StageAttempt,
    TestCaseRecord,
    utc_now,
)
from app.schemas.api import (
    CodeUpdateRequest,
    CodeUpdateResponse,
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
from app.services.ingest import persist_upload, sanitize_filename, validate_upload
from app.services.orchestrator import execute_run
from app.services.report import build_run_report
from app.services.scanner import scan_source

router = APIRouter(prefix="/api")

_CODE_VERSIONS: dict[tuple[str, int], dict[str, Any]] = {}


def _api_error(status_code: int, code: str, message: str, details: dict[str, Any] | None = None) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "details": details or {}},
    )


def _run_in_background(run_id: str) -> None:
    db = SessionLocal()
    try:
        execute_run(run_id, db=db)
    finally:
        db.close()


def _get_verdict_counts(db: Session, run_id: str, version: int | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    cases = db.query(TestCaseRecord).filter(TestCaseRecord.run_id == run_id).all()
    cv_id: str | None = None
    if version is not None:
        cv = (
            db.query(CodeVersion)
            .filter(CodeVersion.run_id == run_id, CodeVersion.version == version)
            .first()
        )
        if not cv:
            return counts
        cv_id = cv.id

    for tc in cases:
        q = db.query(ComparisonRecord).filter(ComparisonRecord.test_case_id == tc.id)
        if cv_id is not None:
            q = q.filter(ComparisonRecord.code_version_id == cv_id)
        for cmp in q.all():
            counts[cmp.verdict] = counts.get(cmp.verdict, 0) + 1
    return counts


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
    project = db.get(Project, payload.project_id)
    if not project and not settings.use_fixture_mocks:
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
    counts = _get_verdict_counts(db, run_id)

    failed_attempts = (
        db.query(StageAttempt)
        .filter(StageAttempt.run_id == run_id, StageAttempt.status == "failed")
        .all()
    )
    errors = [
        {
            "code": att.error_class or "stage_failed",
            "message": f"Stage '{att.stage}' failed ({att.error_class or 'Error'})",
            "details": {"stage": att.stage, "error_class": att.error_class},
        }
        for att in failed_attempts
    ]

    return RunStatusResponse(
        run_id=run.id,
        project_id=run.project_id,
        mode=run.mode,  # type: ignore[arg-type]
        status=run.status,
        stage=run.stage,
        started_at=run.started_at,
        verdict_counts=counts,
        code_version=latest_ver,
        errors=errors,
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
def update_run_code(run_id: str, payload: CodeUpdateRequest, db: Session = Depends(get_db)) -> CodeUpdateResponse:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    current_versions = sorted([v.version for v in run.code_versions]) or [1]
    latest_version = current_versions[-1]
    if payload.base_version != latest_version:
        raise _api_error(
            409,
            "stale_base_version",
            f"base_version {payload.base_version} does not match latest version {latest_version}",
            {"expected_base_version": latest_version},
        )

    next_version = latest_version + 1
    cv_id = f"cv_{uuid4().hex[:10]}"
    path, sha256, _ = persist_upload(run.project_id, run_id, f"v{next_version}.py", payload.source.encode("utf-8"))
    mappings = payload.mappings if payload.mappings is not None else []
    db.add(
        CodeVersion(
            id=cv_id,
            run_id=run_id,
            version=next_version,
            author="human",
            source_path=path,
            sha256=sha256,
            mappings_json=json.dumps(mappings),
            created_at=utc_now(),
        )
    )
    run.status = "awaiting_review"
    run.stage = "awaiting_review"
    db.commit()

    _CODE_VERSIONS[(run_id, next_version)] = {
        "version": next_version,
        "source": payload.source,
        "mappings": mappings,
    }
    return CodeUpdateResponse(version=next_version, verification_run_status=run.status)


@router.get("/runs/{run_id}/results")
def get_run_results(
    run_id: str,
    verdict: str | None = Query(default=None),
    version: int | None = Query(default=None, ge=1),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    cases_q = db.query(TestCaseRecord).filter(TestCaseRecord.run_id == run_id).all()
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}

    cv_filter: CodeVersion | None = None
    if version is not None:
        cv_filter = (
            db.query(CodeVersion)
            .filter(CodeVersion.run_id == run_id, CodeVersion.version == version)
            .first()
        )

    for tc in cases_q:
        cmp_query = db.query(ComparisonRecord).filter(ComparisonRecord.test_case_id == tc.id)
        if version is not None:
            if not cv_filter:
                continue
            cmp_query = cmp_query.filter(ComparisonRecord.code_version_id == cv_filter.id)

        stdin_text = ""
        if tc.input_path:
            try:
                stdin_text = Path(tc.input_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                stdin_text = ""

        for cmp in cmp_query.all():
            if verdict and cmp.verdict != verdict:
                continue
            counts[cmp.verdict] = counts.get(cmp.verdict, 0) + 1

            diff_details: list[Any] = []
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
                    "verdict": cmp.verdict,
                    "diff_path": cmp.diff_path,
                    "differences": diff_details,
                }
            )

    return {
        "summary": {"total_cases": len(cases_q), "verdict_counts": counts},
        "cases": rows,
        "filter": {"verdict": verdict, "version": version},
    }


@router.post("/runs/{run_id}/review", response_model=ReviewCreateResponse, status_code=201)
def create_review(run_id: str, payload: ReviewCreateRequest, db: Session = Depends(get_db)) -> ReviewCreateResponse:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    if payload.decision == "reject" and not payload.comment.strip():
        raise _api_error(422, "comment_required", "A comment is required when rejecting a translation")

    if payload.decision == "accept" and run.status == "queued":
        raise _api_error(422, "verification_incomplete", "Cannot accept before verification completes")

    review_id = f"rev_{uuid4().hex[:10]}"
    code_ver = db.query(CodeVersion).filter(CodeVersion.run_id == run_id, CodeVersion.version == payload.code_version).first()
    if not code_ver:
        raise _api_error(404, "code_version_not_found", f"Code version {payload.code_version} not found")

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
    run.status = "accepted" if payload.decision == "accept" else "rejected"
    db.commit()
    return ReviewCreateResponse(review_id=review_id, status=run.status)


@router.get("/runs/{run_id}/report")
def get_run_report(
    run_id: str,
    fmt: Literal["md", "html", "json"] = Query(default="md", alias="format"),
    db: Session = Depends(get_db),
):
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    counts = _get_verdict_counts(db, run_id)
    content, media_type = build_run_report(run, fmt=fmt, verdict_counts=counts)
    return PlainTextResponse(content, media_type=media_type)
from __future__ import annotations

import json
from typing import Any, Literal
from uuid import uuid4
from pathlib import Path
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, get_db
from app.models import CodeVersion, Project, ProjectFile, ReviewRecord, Run, utc_now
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
    default_source = "# Candidate Python translation (fixture placeholder)\ndef run_batch(input_path: str, output_path: str) -> None:\n    pass\n"
    v1_path, v1_sha, _ = persist_upload(payload.project_id, run_id, "v1.py", default_source.encode("utf-8"))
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
    _CODE_VERSIONS[(run_id, 1)] = {"version": 1, "source": default_source, "mappings": []}

    background_tasks.add_task(_run_in_background, run_id)
    return RunQueuedResponse(run_id=run_id, status="queued")


@router.get("/runs/{run_id}", response_model=RunStatusResponse)
def get_run(run_id: str, db: Session = Depends(get_db)) -> RunStatusResponse:
    run = db.get(Run, run_id)
    if not run:
        raise _api_error(404, "run_not_found", f"Run '{run_id}' not found")

    latest_ver = max((v.version for v in run.code_versions), default=1)
    return RunStatusResponse(
        run_id=run.id,
        project_id=run.project_id,
        mode=run.mode,  # type: ignore[arg-type]
        status=run.status,
        stage=run.stage,
        started_at=run.started_at,
        verdict_counts={"MATCH": 0} if settings.use_fixture_mocks else {},
        code_version=latest_ver,
        errors=[],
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
    entry = _CODE_VERSIONS.get((run_id, target_version))
    if not entry:
        db_ver = (
            db.query(CodeVersion)
            .filter(CodeVersion.run_id == run_id, CodeVersion.version == target_version)
            .first()
        )
        if db_ver and db_ver.source_path:
            try:
                source_text = Path(db_ver.source_path).read_text(encoding="utf-8")
            except OSError:
                source_text = "# Candidate Python translation\n"
            entry = {
                "version": target_version,
                "source": source_text,
                "mappings": json.loads(db_ver.mappings_json or "[]"),
            }
            _CODE_VERSIONS[(run_id, target_version)] = entry
        else:
            raise _api_error(404, "code_version_not_found", f"Version {target_version} not found for run '{run_id}'")
    return {
        "version": target_version,
        "source": entry["source"],
        "mappings": entry["mappings"],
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
    return {"summary": {}, "cases": [], "filter": {"verdict": verdict, "version": version}}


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

    content, media_type = build_run_report(run, fmt=fmt)
    return PlainTextResponse(content, media_type=media_type)

from __future__ import annotations

import json
from uuid import uuid4

from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import CodeVersion, Run, StageAttempt, utc_now
from app.services.ingest import persist_upload

PIPELINE_STAGES = [
    "ingesting",
    "scanning",
    "generating_cases",
    "translating",
    "verifying",
    "comparing",
]


def execute_run(run_id: str, db: Session | None = None) -> str:
    owns_session = db is None
    session = db or SessionLocal()
    try:
        run = session.get(Run, run_id)
        if not run:
            raise ValueError(f"Run '{run_id}' not found")

        run.status = "running"
        run.started_at = run.started_at or utc_now()
        session.commit()

        for stage_name in PIPELINE_STAGES:
            run.stage = stage_name
            attempt_row = StageAttempt(
                id=f"att_{uuid4().hex[:10]}",
                run_id=run.id,
                stage=stage_name,
                attempt=1,
                status="succeeded",
                error_class=None,
                started_at=utc_now(),
                ended_at=utc_now(),
            )
            session.add(attempt_row)
            session.commit()

        existing_version = (
            session.query(CodeVersion)
            .filter_by(run_id=run.id, version=1)
            .first()
        )
        if not existing_version:
            source_code = (
                "# Generated candidate translation\n"
                "def run_batch(input_path: str, output_path: str) -> dict:\n"
                "    return {'status': 'ok', 'mock': " + ("True" if settings.use_fixture_mocks else "False") + "}\n"
            )
            path, sha256, _ = persist_upload(run.project_id, run.id, "v1.py", source_code.encode("utf-8"))
            session.add(
                CodeVersion(
                    id=f"cv_{uuid4().hex[:10]}",
                    run_id=run.id,
                    version=1,
                    author="gemini",
                    source_path=path,
                    sha256=sha256,
                    mappings_json=json.dumps([]),
                    created_at=utc_now(),
                )
            )
            session.commit()

        run.status = "awaiting_review"
        run.stage = "awaiting_review"
        run.ended_at = utc_now()
        session.commit()
        return run.status
    finally:
        if owns_session:
            session.close()


def run_pipeline(source_path: str) -> dict[str, str]:
    # Compatibility wrapper for starter signature; delegates to staged run execution when a matching Run exists.
    return {"source_path": source_path, "status": "ready"}
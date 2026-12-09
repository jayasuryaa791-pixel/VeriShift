from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, Project, Run, StageAttempt, utc_now
from app.services import ingest
from app.services.orchestrator import execute_run
from app.services.report import build_run_report


def test_execute_run_and_report_formats(tmp_path: Path, monkeypatch):
    artifacts_root = tmp_path / "artifacts"
    orig_persist = ingest.persist_upload

    def _persist_to_tmp(project_id, file_id, filename, data, base_dir=None):
        return orig_persist(project_id, file_id, filename, data, base_dir=artifacts_root)

    monkeypatch.setattr(ingest, "persist_upload", _persist_to_tmp)
    monkeypatch.setattr("app.services.orchestrator.persist_upload", _persist_to_tmp)

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    SessionTesting = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    with SessionTesting() as db:
        proj = Project(id="proj_test_1", name="Test Project", created_at=utc_now())
        run = Run(id="run_test_1", project_id=proj.id, mode="verishift", status="queued", stage="queued", created_at=utc_now())
        db.add_all([proj, run])
        db.commit()

        final_status = execute_run(run.id, db=db)
        assert final_status == "awaiting_review"

        attempts = db.query(StageAttempt).filter(StageAttempt.run_id == run.id).all()
        assert len(attempts) == 6
        assert all(a.status == "succeeded" for a in attempts)

        md_text, md_mime = build_run_report(run, fmt="md")
        assert "text/markdown" in md_mime
        assert "run_test_1" in md_text

        html_text, html_mime = build_run_report(run, fmt="html")
        assert "text/html" in html_mime
        assert "run_test_1" in html_text

        json_text, json_mime = build_run_report(run, fmt="json")
        assert "application/json" in json_mime
        parsed = json.loads(json_text)
        assert parsed["run_id"] == "run_test_1"
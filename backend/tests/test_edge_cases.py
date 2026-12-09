from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import settings
from app.db import init_db
from app.main import app
from app.services import ingest


def test_not_found_and_validation_edge_cases(tmp_path: Path, monkeypatch):
    artifacts_root = tmp_path / "artifacts"
    orig_persist = ingest.persist_upload

    def _persist_to_tmp(project_id, file_id, filename, data, base_dir=None):
        return orig_persist(project_id, file_id, filename, data, base_dir=artifacts_root)

    monkeypatch.setattr(ingest, "persist_upload", _persist_to_tmp)
    monkeypatch.setattr("app.api.routes.persist_upload", _persist_to_tmp)

    init_db()
    client = TestClient(app)

    # 1. Missing project / run / code version -> 404 with error envelope
    missing_proj = client.post("/api/projects/proj_missing/files", files={"file": ("a.cbl", b"000100 ID.\n", "text/plain")})
    assert missing_proj.status_code == 404
    assert missing_proj.json()["error"]["code"] == "project_not_found"

    missing_run = client.get("/api/runs/run_missing")
    assert missing_run.status_code == 404
    assert missing_run.json()["error"]["code"] == "run_not_found"

    # 2. Create project and run
    proj_id = client.post("/api/projects", json={"name": "Edge Case Project"}).json()["id"]
    run_id = client.post("/api/runs", json={"project_id": proj_id, "config": {"mode": "verishift"}}).json()["run_id"]

    # Missing code version -> 404
    missing_ver = client.get(f"/api/runs/{run_id}/code?version=99")
    assert missing_ver.status_code == 404
    assert missing_ver.json()["error"]["code"] == "code_version_not_found"

    # 3. Non-UTF-8 / invalid byte sequence -> 422
    invalid_utf8 = client.post(
        f"/api/projects/{proj_id}/files",
        files={"file": ("ebcdic.cbl", b"\x80\x81\xff\xfe", "application/octet-stream")},
        data={"role": "cobol_source"},
    )
    assert invalid_utf8.status_code == 422
    assert invalid_utf8.json()["error"]["code"] == "validation_failed"

    # 4. Oversized upload -> 422
    monkeypatch.setattr(ingest, "max_upload_bytes", 16)
    #monkeypatch.setattr("app.services.ingest.settings.max_upload_bytes", 16)
    oversized = client.post(
        f"/api/projects/{proj_id}/files",
        files={"file": ("big.cbl", b"000100 IDENTIFICATION DIVISION.\n", "text/plain")},
        data={"role": "cobol_source"},
    )
    assert oversized.status_code == 422
    assert settings.max_upload_bytes >= 16

    # 5. Accepting a run while status is still "queued" -> 422
    queued_run = client.post("/api/runs", json={"project_id": proj_id, "config": {"mode": "verishift"}}).json()["run_id"]
    # Force status to queued if background task already ran
    from app.db import SessionLocal
    from app.models import Run

    with SessionLocal() as db:
        r = db.get(Run, queued_run)
        if r:
            r.status = "queued"
            db.commit()

    premature_accept = client.post(
        f"/api/runs/{queued_run}/review",
        json={"decision": "accept", "code_version": 1, "comment": "Too early"},
    )
    assert premature_accept.status_code == 422
    assert premature_accept.json()["error"]["code"] == "verification_incomplete"
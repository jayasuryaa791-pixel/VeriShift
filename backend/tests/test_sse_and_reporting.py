from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app
from app.services import ingest


def test_sse_rules_results_and_reports(tmp_path: Path, monkeypatch):
    artifacts_root = tmp_path / "artifacts"
    orig_persist = ingest.persist_upload

    def _persist_to_tmp(project_id, file_id, filename, data, base_dir=None):
        return orig_persist(project_id, file_id, filename, data, base_dir=artifacts_root)

    monkeypatch.setattr(ingest, "persist_upload", _persist_to_tmp)
    monkeypatch.setattr("app.api.routes.persist_upload", _persist_to_tmp)
    monkeypatch.setattr("app.services.orchestrator.persist_upload", _persist_to_tmp)

    init_db()
    client = TestClient(app)

    proj_id = client.post("/api/projects", json={"name": "Reporting Check"}).json()["id"]
    run_id = client.post("/api/runs", json={"project_id": proj_id, "config": {"mode": "verishift"}}).json()["run_id"]

    # SSE stream check
    with client.stream("GET", f"/api/runs/{run_id}/events") as sse_resp:
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers.get("content-type", "")
        body = "".join(sse_resp.iter_text())
        assert "event: stage" in body

    # Rules & results endpoints
    rules_resp = client.get(f"/api/runs/{run_id}/rules")
    assert rules_resp.status_code == 200
    assert isinstance(rules_resp.json(), list)

    results_resp = client.get(f"/api/runs/{run_id}/results")
    assert results_resp.status_code == 200
    assert "cases" in results_resp.json()

    # Markdown, HTML, and JSON reports
    md_resp = client.get(f"/api/runs/{run_id}/report?format=md")
    assert md_resp.status_code == 200
    assert "text/markdown" in md_resp.headers.get("content-type", "")
    assert run_id in md_resp.text

    html_resp = client.get(f"/api/runs/{run_id}/report?format=html")
    assert html_resp.status_code == 200
    assert "text/html" in html_resp.headers.get("content-type", "")
    assert run_id in html_resp.text

    json_resp = client.get(f"/api/runs/{run_id}/report?format=json")
    assert json_resp.status_code == 200
    parsed = json.loads(json_resp.text)
    assert parsed["run_id"] == run_id
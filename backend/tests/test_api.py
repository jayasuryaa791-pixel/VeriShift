from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app
from app.schemas.test_cases import GeneratedTestCase
from app.services import ingest, orchestrator, runner_adapter

from fakes import FakeEngine, FakeTranslator

CANDIDATE = (Path(__file__).resolve().parent / "data" / "shipping_calculator_candidate.py").read_text(encoding="utf-8")


def test_project_file_run_code_and_review_flow(tmp_path, monkeypatch, no_host_processes):
    artifacts_root = tmp_path / "artifacts"
    orig_persist = ingest.persist_upload

    def _persist_to_tmp(
        project_id: str,
        file_id: str,
        filename: str,
        data: bytes,
        base_dir: Path | None = None,
    ) -> tuple[str, str, int]:
        return orig_persist(project_id, file_id, filename, data, base_dir=artifacts_root)

    monkeypatch.setattr(ingest, "persist_upload", _persist_to_tmp)
    monkeypatch.setattr("app.api.routes.persist_upload", _persist_to_tmp)
    # The run must reach awaiting_review: code can only be edited, and a translation rejected, in that state (H2).
    # Fixed test cases (the two-line COBOL below is not a verifiable program), a fake translator and a fake runner
    # engine: no Gemini call, no Docker, nothing executed on the host.
    cases = [GeneratedTestCase(case_id=f"TC-{i:03d}", stdin=s, stdin_sha256=hashlib.sha256(s.encode()).hexdigest(),
                               generation_reason="boundary") for i, s in enumerate(["0999\n", "1000\n"], start=1)]
    monkeypatch.setattr(orchestrator, "generate_tests", lambda src: cases)
    monkeypatch.setattr(orchestrator, "translate_source", FakeTranslator(CANDIDATE))
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: FakeEngine())

    init_db()
    client = TestClient(app)

    # 1. Create project
    proj_res = client.post("/api/projects", json={"name": "Claims Batch", "description": "COBOL test"})
    assert proj_res.status_code == 201
    project_id = proj_res.json()["id"]

    # 2. Reject invalid (empty) file upload with unified error envelope
    bad_file = client.post(
        f"/api/projects/{project_id}/files",
        files={"file": ("empty.cbl", b"", "application/octet-stream")},
        data={"role": "cobol_source"},
    )
    assert bad_file.status_code == 422
    bad_body = bad_file.json()
    assert "error" in bad_body
    assert {"code", "message", "details"} <= set(bad_body["error"].keys())

    # 3. Upload valid COBOL source file
    cobol_bytes = b"000100 IDENTIFICATION DIVISION.\n000200 PROGRAM-ID. CLAIMS.\n"
    good_file = client.post(
        f"/api/projects/{project_id}/files",
        files={"file": ("claims.cbl", cobol_bytes, "text/plain")},
        data={"role": "cobol_source"},
    )
    assert good_file.status_code == 201
    assert len(good_file.json()["sha256"]) == 64

    # 4. Create and inspect a run
    run_res = client.post("/api/runs", json={"project_id": project_id, "config": {"mode": "verishift"}})
    assert run_res.status_code == 202
    run_id = run_res.json()["run_id"]

    status_res = client.get(f"/api/runs/{run_id}")
    assert status_res.status_code == 200
    assert status_res.json()["run_id"] == run_id
    assert status_res.json()["status"] == "awaiting_review"

    # 5. Stale base_version returns 409; matching base_version increments to v2
    stale_code = client.put(
        f"/api/runs/{run_id}/code",
        json={"base_version": 99, "source": "def run_batch(i, o):\n    pass\n"},
    )
    assert stale_code.status_code == 409
    assert stale_code.json()["error"]["code"] == "stale_base_version"

    ok_code = client.put(
        f"/api/runs/{run_id}/code",
        json={"base_version": 1, "source": "def run_batch(i, o):\n    return True\n"},
    )
    assert ok_code.status_code == 200
    assert ok_code.json()["version"] == 2

    # 6. Reject without comment returns 422; reject with comment succeeds
    no_comment_review = client.post(
        f"/api/runs/{run_id}/review",
        json={"decision": "reject", "code_version": 2, "comment": "   "},
    )
    assert no_comment_review.status_code == 422

    ok_review = client.post(
        f"/api/runs/{run_id}/review",
        json={"decision": "reject", "code_version": 2, "comment": "Rounding rule mismatch"},
    )
    assert ok_review.status_code == 201
    assert ok_review.json()["status"] == "rejected"
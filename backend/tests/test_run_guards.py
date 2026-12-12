"""Step 3 API guards: startup table creation, unknown projects, the accept guard (with explicit mismatch outcome)
and failure detail in get_run.

Rows are seeded directly in the isolated test database (see conftest.py); no pipeline, translator or runner runs.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.config import settings
from app.main import app
from app.models import (
    Base,
    CodeVersion,
    ComparisonRecord,
    Project,
    ReviewRecord,
    Run,
    StageAttempt,
    TestCaseRecord,
    utc_now,
)
from app.services import orchestrator
from app.services.ingest import stored_file_path
from app.services.runner_adapter import RunnerInfrastructureError


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


@pytest.fixture()
def client() -> TestClient:
    app_db.init_db()
    return TestClient(app)  # no `with`: background tasks are not used by these tests


def _seed(status: str = "awaiting_review", *, cases: int = 3, versions: int = 1,
          verdicts: dict[int, list[str]] | None = None) -> str:
    """A run with `cases` test cases, code versions 1..versions, and per-version verdict lists (one per case,
    in case order; a shorter list leaves the remaining cases uncompared)."""
    verdicts = verdicts or {}
    with app_db.SessionLocal() as s:
        proj = Project(id=_id("proj"), name="guards", created_at=utc_now())
        run = Run(id=_id("run"), project_id=proj.id, mode="verishift", status=status, stage=status,
                  created_at=utc_now())
        s.add_all([proj, run])
        cvs = {}
        for v in range(1, versions + 1):
            cv = CodeVersion(id=_id("cv"), run_id=run.id, version=v, author="gemini" if v == 1 else "human",
                             source_path="unused.py", sha256="0" * 64, mappings_json="[]", created_at=utc_now())
            s.add(cv)
            cvs[v] = cv
        tcs = []
        for i in range(cases):
            tc = TestCaseRecord(id=_id("tc"), run_id=run.id, case_id=f"case_{i:02d}", reason="r",
                                input_path="unused.txt", input_sha256="0" * 64)
            s.add(tc)
            tcs.append(tc)
        for v, vlist in verdicts.items():
            for tc, verdict in zip(tcs, vlist):
                s.add(ComparisonRecord(id=_id("cmp"), test_case_id=tc.id, code_version_id=cvs[v].id,
                                       verdict=verdict, created_at=utc_now()))
        s.commit()
        return run.id


def _accept(client: TestClient, run_id: str, version: int = 1):
    return client.post(f"/api/runs/{run_id}/review",
                       json={"decision": "accept", "code_version": version, "comment": ""})


def _assert_refused_unchanged(res, run_id: str, status: str) -> dict:
    assert res.status_code == 422, res.text
    err = res.json()["error"]
    assert err["code"] == "verification_incomplete"
    with app_db.SessionLocal() as s:
        assert s.get(Run, run_id).status == status
        assert s.query(ReviewRecord).filter(ReviewRecord.run_id == run_id).count() == 0
    return err["details"]


# ---- test isolation -----------------------------------------------------------------------------------------------

def test_tests_use_an_isolated_database_and_artifact_dir():
    import os
    import tempfile

    state_dir = Path(settings.artifacts_dir).resolve().parent
    base = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()).resolve()
    assert state_dir.name.startswith("verishift-tests-") and state_dir.parent == base
    assert Path(app_db.engine.url.database).resolve() == state_dir / "test.db"
    assert os.environ["DATABASE_URL"] == f"sqlite:///{(state_dir / 'test.db').as_posix()}"
    assert settings.gemini_api_key is None


# ---- P1: startup ---------------------------------------------------------------------------------------------------

def test_startup_creates_tables_on_a_fresh_database():
    Base.metadata.drop_all(bind=app_db.engine)
    with TestClient(app) as c:  # `with` runs the lifespan, which must create the tables
        res = c.post("/api/projects", json={"name": "fresh"})
    assert res.status_code == 201, res.text


def test_startup_calls_init_db(monkeypatch):
    calls = []
    monkeypatch.setattr(app_db, "init_db", lambda *a, **k: calls.append(1))
    with TestClient(app):
        pass
    assert calls == [1]


# ---- P2: unknown project -------------------------------------------------------------------------------------------

def test_unknown_project_is_404_even_with_fixture_mocks(client, monkeypatch):
    # Settings is a frozen dataclass: give the routes module a copy with the old bypass flag switched on.
    monkeypatch.setattr("app.api.routes.settings", dataclasses.replace(settings, use_fixture_mocks=True))
    with app_db.SessionLocal() as s:
        runs_before = s.query(Run).count()
    res = client.post("/api/runs", json={"project_id": "proj_does_not_exist", "config": {"mode": "verishift"}})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "project_not_found"
    with app_db.SessionLocal() as s:
        assert s.query(Run).count() == runs_before
    assert not (Path(settings.artifacts_dir) / "projects" / "proj_does_not_exist").exists()


# ---- P3/P4: accept guard -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["queued", "running", "failed", "accepted", "accepted_with_mismatches", "rejected"])
def test_accept_refused_unless_awaiting_review(client, status):
    run_id = _seed(status, verdicts={1: ["MATCH"] * 3})
    details = _assert_refused_unchanged(_accept(client, run_id), run_id, status)
    assert details["status"] == status


def test_accept_refused_without_test_cases(client):
    run_id = _seed(cases=0)
    details = _assert_refused_unchanged(_accept(client, run_id), run_id, "awaiting_review")
    assert details["test_cases"] == 0


def test_accept_refused_when_partially_compared(client):
    run_id = _seed(verdicts={1: ["MATCH", "MATCH"]})
    details = _assert_refused_unchanged(_accept(client, run_id), run_id, "awaiting_review")
    assert (details["compared"], details["test_cases"]) == (2, 3)


def test_accept_refused_for_an_unverified_human_version(client):
    run_id = _seed(versions=2, verdicts={1: ["MATCH"] * 3})
    details = _assert_refused_unchanged(_accept(client, run_id, version=2), run_id, "awaiting_review")
    assert (details["code_version"], details["compared"]) == (2, 0)


def test_accept_unknown_code_version_is_404(client):
    run_id = _seed(verdicts={1: ["MATCH"] * 3})
    res = _accept(client, run_id, version=9)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "code_version_not_found"


def test_accept_all_match_is_plain_accepted(client):
    run_id = _seed(verdicts={1: ["MATCH"] * 3})
    res = _accept(client, run_id)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "accepted"
    assert body["verification"] == {
        "code_version": 1, "test_cases": 3, "compared": 3, "all_match": True,
        "verdict_counts": {"MATCH": 3}, "non_match_cases": [],
    }
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "accepted"


@pytest.mark.parametrize("odd_verdict", ["MISMATCH_OUTPUT", "MATCH_WHITESPACE_ONLY"])
def test_accepting_mismatches_is_explicit(client, odd_verdict):
    run_id = _seed(verdicts={1: ["MATCH", odd_verdict, "MATCH"]})
    res = _accept(client, run_id)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "accepted_with_mismatches"
    v = body["verification"]
    assert v["all_match"] is False
    assert v["non_match_cases"] == ["case_01"]
    assert v["verdict_counts"] == {"MATCH": 2, odd_verdict: 1}
    # The stored run status (get_run, report, frontend) carries the same explicit outcome.
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "accepted_with_mismatches"
    with app_db.SessionLocal() as s:
        review = s.query(ReviewRecord).filter(ReviewRecord.run_id == run_id).one()
        assert review.decision == "accept"


def test_accept_is_refused_when_a_comparison_is_reference_invalid(client):
    """H1 policy: an invalid COBOL reference means nothing was verified, so the version can never be accepted, not
    even explicitly as accepted_with_mismatches. The refusal writes nothing."""
    run_id = _seed(verdicts={1: ["MATCH", "REFERENCE_INVALID", "MATCH"]})
    res = _accept(client, run_id)
    assert res.status_code == 422, res.text
    err = res.json()["error"]
    assert err["code"] == "reference_invalid"
    assert err["details"]["reference_invalid_cases"] == ["case_01"]
    with app_db.SessionLocal() as s:
        assert s.get(Run, run_id).status == "awaiting_review"
        assert s.query(ReviewRecord).filter(ReviewRecord.run_id == run_id).count() == 0


def test_latest_comparison_per_case_counts(client):
    run_id = _seed(verdicts={1: ["MISMATCH_OUTPUT", "MATCH", "MATCH"]})
    with app_db.SessionLocal() as s:
        tc = s.query(TestCaseRecord).filter_by(run_id=run_id, case_id="case_00").one()
        cv = s.query(CodeVersion).filter_by(run_id=run_id, version=1).one()
        s.add(ComparisonRecord(id=_id("cmp"), test_case_id=tc.id, code_version_id=cv.id, verdict="MATCH",
                               created_at=utc_now()))
        s.commit()
    body = _accept(client, run_id).json()
    assert body["status"] == "accepted"
    assert body["verification"]["compared"] == 3


def test_reject_still_allowed_on_a_failed_run(client):
    run_id = _seed("failed")
    res = client.post(f"/api/runs/{run_id}/review",
                      json={"decision": "reject", "code_version": 1, "comment": "infra failed"})
    assert res.status_code == 201, res.text
    assert res.json()["status"] == "rejected"
    assert res.json()["verification"]["compared"] == 0


# ---- P5: failure detail in get_run ---------------------------------------------------------------------------------

def _fail(run_id: str, stage: str, exc: Exception) -> None:
    with app_db.SessionLocal() as s:
        run = s.get(Run, run_id)
        s.add(StageAttempt(id=_id("att"), run_id=run_id, stage=stage, attempt=1, status="failed",
                           error_class=type(exc).__name__, started_at=utc_now(), ended_at=utc_now()))
        run.status, run.stage = "failed", stage
        s.commit()
        orchestrator._record_stage_error(run, stage, exc)  # the orchestrator's own writer


def test_get_run_exposes_runner_infra_detail(client):
    run_id = _seed("running", verdicts={})
    _fail(run_id, "verifying", RunnerInfrastructureError(
        "cobol run infra_error", impl="cobol", case_id="case_01", detail="docker: image not found"))
    errors = client.get(f"/api/runs/{run_id}").json()["errors"]
    assert len(errors) == 1
    assert errors[0]["code"] == "RunnerInfrastructureError"
    assert errors[0]["details"] == {
        "stage": "verifying", "error_class": "RunnerInfrastructureError", "message": "cobol run infra_error",
        "impl": "cobol", "case_id": "case_01", "detail": "docker: image not found",
    }


def test_get_run_exposes_message_for_other_failures(client):
    run_id = _seed("running")
    _fail(run_id, "translating", ValueError("GEMINI_API_KEY environment variable is not set"))
    details = client.get(f"/api/runs/{run_id}").json()["errors"][0]["details"]
    assert details["message"] == "GEMINI_API_KEY environment variable is not set"
    assert details["impl"] is None and details["case_id"] is None


@pytest.mark.parametrize("content", [None, "{not json", "[1, 2]", json.dumps({"stage": "other", "error_class": "X"})])
def test_get_run_tolerates_missing_bad_or_unrelated_stage_error(client, content):
    run_id = _seed("failed")
    with app_db.SessionLocal() as s:
        run = s.get(Run, run_id)
        s.add(StageAttempt(id=_id("att"), run_id=run_id, stage="verifying", attempt=1, status="failed",
                           error_class="RunnerInfrastructureError", started_at=utc_now()))
        s.commit()
        path = stored_file_path(run.project_id, run.id, "stage_error.json")
    if content is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    res = client.get(f"/api/runs/{run_id}")
    assert res.status_code == 200
    assert res.json()["errors"][0]["details"] == {"stage": "verifying", "error_class": "RunnerInfrastructureError"}

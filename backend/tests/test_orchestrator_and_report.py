"""Full pipeline through the API and orchestrator, with the real sample program (UNIT level).

Real: the API routes, upload of samples/shipping_calculator.cob, the scanner, the test generator (Member 2), the
orchestrator's stages, the comparator, persistence and the report.
Fake: the translator (a fixed Python candidate, no Gemini) and the runner engine (no Docker). The fake engine
never executes the COBOL or the candidate: each side's stdout comes from a small reference function in this file.
So these tests prove the pipeline's wiring, evidence and reporting; they prove NOTHING about the real COBOL or
candidate behaviour. That is the Docker integration level (backend/tests/integration/).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import app
from app.models import CodeVersion, ComparisonRecord, ExecutionRecord, Run, StageAttempt, TestCaseRecord
from app.schemas.runner import RunnerResult
from app.services import orchestrator, runner_adapter

from fakes import FakeEngine, FakeTranslator

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"
CANDIDATE = (Path(__file__).resolve().parent / "data" / "shipping_calculator_candidate.py").read_text(encoding="utf-8")


def shipping_reference(stdin: bytes, *, threshold_bug: bool = False, pad_status: bool = True) -> str:
    """What shipping_calculator.cob prints for one ACCEPT line (WS-STATUS is PIC X(16), WS-TOTAL is PIC 9(4))."""
    amount = int(stdin.decode().splitlines()[0])
    free = amount > 1000 if threshold_bug else amount >= 1000
    status, fee = ("FREE SHIPPING", 0) if free else ("SHIPPING CHARGED", 50)
    return f"{status.ljust(16) if pad_status else status}\n{amount + fee:04d}\n"


def script(python_variant: dict):
    def run(impl, case_index, data):
        out = shipping_reference(data) if impl == "cobol" else shipping_reference(data, **python_variant)
        return "ok", 0, out
    return run


@pytest.fixture()
def pipeline(monkeypatch, no_host_processes):
    """Upload the real sample, run the pipeline with the given python variant, return (client, run_id, fakes)."""
    app_db.init_db()
    client = TestClient(app)

    def start(python_variant: dict | None = None):
        translator = FakeTranslator(CANDIDATE)
        engine = FakeEngine(script=script(python_variant or {}), expected_candidate=CANDIDATE)
        monkeypatch.setattr(orchestrator, "translate_source", translator)
        monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: engine)

        project_id = client.post("/api/projects", json={"name": "shipping"}).json()["id"]
        up = client.post(f"/api/projects/{project_id}/files",
                         files={"file": ("shipping_calculator.cob", SAMPLE.read_bytes(), "text/plain")},
                         data={"role": "cobol_source"})
        assert up.status_code == 201, up.text
        res = client.post("/api/runs", json={"project_id": project_id, "config": {"mode": "verishift"}})
        assert res.status_code == 202, res.text   # TestClient runs the background pipeline before returning
        return res.json()["run_id"], translator, engine

    return client, start


def reports(client, run_id):
    md = client.get(f"/api/runs/{run_id}/report?format=md")
    html = client.get(f"/api/runs/{run_id}/report?format=html")
    js = client.get(f"/api/runs/{run_id}/report?format=json")
    assert md.headers["content-type"].startswith("text/markdown")
    assert html.headers["content-type"].startswith("text/html")
    assert js.headers["content-type"].startswith("application/json")
    return md.text, html.text, json.loads(js.text)


def test_execute_run_and_report_formats(pipeline):
    client, start = pipeline
    run_id, translator, engine = start()

    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["stage"]) == ("awaiting_review", "awaiting_review"), status
    assert status["verification_outcome"] == "no_differences_observed"

    with app_db.SessionLocal() as s:
        attempts = s.query(StageAttempt).filter_by(run_id=run_id).all()
        assert [a.stage for a in attempts] == list(orchestrator.PIPELINE_STAGES)
        assert all(a.status == "succeeded" for a in attempts)

        # The translator saw the uploaded COBOL; v1.py is exactly the candidate it returned.
        assert translator.sources[0].replace("\r\n", "\n") == SAMPLE.read_text(encoding="utf-8").replace("\r\n", "\n")
        cv = s.query(CodeVersion).filter_by(run_id=run_id, version=1).one()
        assert Path(cv.source_path).read_text(encoding="utf-8") == CANDIDATE

        # Real generator: one case per boundary of WS-ORDER-AMOUNT; stored stdin bytes match their recorded hash.
        cases = s.query(TestCaseRecord).filter_by(run_id=run_id).order_by(TestCaseRecord.case_id).all()
        assert len(cases) == 5
        for tc in cases:
            assert hashlib.sha256(Path(tc.input_path).read_bytes()).hexdigest() == tc.input_sha256

        # Evidence: two runner results per case, stored as the runner returned them, and one comparison per case.
        execs = s.query(ExecutionRecord).filter(ExecutionRecord.test_case_id.in_([t.id for t in cases])).all()
        assert sorted(e.impl for e in execs) == ["cobol"] * 5 + ["python"] * 5
        for e in execs:
            assert RunnerResult.model_validate_json(Path(e.runner_json_path).read_text()).status == "ok"
        comps = s.query(ComparisonRecord).filter(ComparisonRecord.test_case_id.in_([t.id for t in cases])).all()
        assert [c.verdict for c in comps] == ["MATCH"] * 5
        assert all(json.loads(Path(c.diff_path).read_text())["verdict"] == "MATCH" for c in comps)

    # Engine use: one compile, then cobol/python per case with identical stdin.
    assert [c[0] for c in engine.calls].count("compile") == 1
    by_case: dict[str, list] = {}
    for impl, case_id, data, stdin in engine.calls[1:]:
        by_case.setdefault(case_id, []).append((impl, data, stdin))
    assert all([i for i, _, _ in v] == ["cobol", "python"] and v[0][1] == v[1][1] and v[0][2] and v[1][2]
               for v in by_case.values())

    results = client.get(f"/api/runs/{run_id}/results").json()
    assert sorted(r["verdict"] for r in results["cases"]) == ["MATCH"] * 5

    md, html, js = reports(client, run_id)
    assert js["run_id"] == run_id and js["verification"]["verdict_counts"] == {"MATCH": 5}
    assert js["verification"]["outcome"] == "no_differences_observed"
    assert "not a proof of equivalence" in md and run_id in md and run_id in html

    accepted = client.post(f"/api/runs/{run_id}/review",
                           json={"decision": "accept", "code_version": 1, "comment": ""}).json()
    assert accepted["status"] == "accepted" and accepted["verification"]["all_match"] is True
    assert reports(client, run_id)[2]["status"] == "accepted"


@pytest.mark.parametrize(
    "variant, verdict, bad_cases",
    [
        ({"threshold_bug": True}, "MISMATCH_OUTPUT", 1),        # `> 1000` instead of `>= 1000`: only 1000 differs
        ({"pad_status": False}, "MATCH_WHITESPACE_ONLY", None),  # forgets PIC X(16) padding of "FREE SHIPPING"
    ],
)
def test_differences_flow_to_results_review_and_report(pipeline, variant, verdict, bad_cases):
    client, start = pipeline
    run_id, _, _ = start(variant)

    status = client.get(f"/api/runs/{run_id}").json()
    assert status["status"] == "awaiting_review"
    assert status["verification_outcome"] == "differences_found"
    assert verdict in status["verdict_counts"]
    if bad_cases is not None:
        assert status["verdict_counts"][verdict] == bad_cases

    body = client.post(f"/api/runs/{run_id}/review",
                       json={"decision": "accept", "code_version": 1, "comment": "reviewed"}).json()
    assert body["status"] == "accepted_with_mismatches"
    assert body["verification"]["all_match"] is False and body["verification"]["non_match_cases"]

    md, html, js = reports(client, run_id)
    assert js["status"] == "accepted_with_mismatches"
    assert js["verification"]["outcome"] == "differences_found"
    assert "not a successful verification" in js["review"]["statement"]
    for text in (md, html):
        assert "No differences observed" not in text and "not a successful verification" in text
    with app_db.SessionLocal() as s:
        assert s.get(Run, run_id).status == "accepted_with_mismatches"

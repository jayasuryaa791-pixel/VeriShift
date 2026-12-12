"""Step 4.3: the report and get_run tell the truth (UNIT level: rows seeded in the isolated test database).

The verification OUTCOME (what executions showed) is reported separately from the review DECISION. An accepted
run with mismatches must never read as a successful verification.
"""
from __future__ import annotations

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import app
from app.models import CodeVersion, ComparisonRecord, Project, ReviewRecord, Run, StageAttempt, TestCaseRecord, utc_now
from app.services import orchestrator
from app.services.runner_adapter import RunnerInfrastructureError

SUCCESS_WORDS = "No differences observed"


def _id(p):
    return f"{p}_{uuid4().hex[:10]}"


@pytest.fixture()
def client():
    app_db.init_db()
    return TestClient(app)


def seed(status="awaiting_review", *, cases=3, versions=1, verdicts=None, case_ids=None):
    verdicts = verdicts or {}
    with app_db.SessionLocal() as s:
        proj = Project(id=_id("proj"), name="report", created_at=utc_now())
        run = Run(id=_id("run"), project_id=proj.id, mode="verishift", status=status, stage=status,
                  created_at=utc_now())
        s.add_all([proj, run])
        cvs = {}
        for v in range(1, versions + 1):
            cvs[v] = CodeVersion(id=_id("cv"), run_id=run.id, version=v, author="gemini" if v == 1 else "human",
                                 source_path="x.py", sha256="0" * 64, created_at=utc_now())
            s.add(cvs[v])
        ids = case_ids or [f"case_{i:02d}" for i in range(cases)]
        tcs = [TestCaseRecord(id=_id("tc"), run_id=run.id, case_id=c, reason="boundary", input_path="x",
                              input_sha256="0" * 64) for c in ids]
        s.add_all(tcs)
        for v, vlist in verdicts.items():
            for tc, verdict in zip(tcs, vlist):
                s.add(ComparisonRecord(id=_id("cmp"), test_case_id=tc.id, code_version_id=cvs[v].id,
                                       verdict=verdict, created_at=utc_now()))
        s.commit()
        return run.id


def review(client, run_id, decision, version=1, comment=""):
    res = client.post(f"/api/runs/{run_id}/review",
                      json={"decision": decision, "code_version": version, "comment": comment})
    assert res.status_code == 201, res.text
    return res.json()


def report(client, run_id):
    md = client.get(f"/api/runs/{run_id}/report?format=md").text
    html = client.get(f"/api/runs/{run_id}/report?format=html").text
    js = json.loads(client.get(f"/api/runs/{run_id}/report?format=json").text)
    return md, html, js


# ---------------------------------------------------------------- outcomes without a review

def test_never_compared_is_not_verified_and_never_claims_no_differences(client):
    run_id = seed("awaiting_review")
    md, html, js = report(client, run_id)
    assert js["verification"]["outcome"] == "not_verified"
    assert js["verification"]["statement"] == "Not verified: no test case has been compared."
    assert SUCCESS_WORDS not in md and SUCCESS_WORDS not in html
    assert client.get(f"/api/runs/{run_id}").json()["verification_outcome"] == "not_verified"


def test_partially_compared_is_not_verified(client):
    run_id = seed(verdicts={1: ["MATCH", "MATCH"]})
    _, _, js = report(client, run_id)
    assert js["verification"]["outcome"] == "not_verified"
    assert "2 of 3 test cases were compared for code version v1" in js["verification"]["statement"]
    assert [c["verdict"] for c in js["verification"]["cases"]] == ["MATCH", "MATCH", None]


def test_all_match_says_no_differences_on_tested_cases_only(client):
    run_id = seed(verdicts={1: ["MATCH"] * 3})
    md, html, js = report(client, run_id)
    v = js["verification"]
    assert (v["outcome"], v["all_match"], v["verdict_counts"]) == ("no_differences_observed", True, {"MATCH": 3})
    assert "not a proof of equivalence" in v["statement"]
    assert "not a proof of equivalence" in md and "not a proof of equivalence" in html
    assert js["review"] is None


def test_differences_are_listed(client):
    run_id = seed(verdicts={1: ["MATCH", "MISMATCH_OUTPUT", "MATCH_WHITESPACE_ONLY"]})
    md, _, js = report(client, run_id)
    v = js["verification"]
    assert v["outcome"] == "differences_found"
    assert v["non_match_cases"] == ["case_01", "case_02"]
    assert "2 of 3 test cases did not MATCH" in v["statement"]
    assert "| `case_01` | boundary | MISMATCH_OUTPUT |" in md


def test_failed_run_reports_the_failure_and_no_result(client):
    run_id = seed("running", verdicts={})
    with app_db.SessionLocal() as s:
        run = s.get(Run, run_id)
        s.add(StageAttempt(id=_id("att"), run_id=run_id, stage="verifying", attempt=1, status="failed",
                           error_class="RunnerInfrastructureError", started_at=utc_now()))
        run.status, run.stage = "failed", "verifying"
        s.commit()
        orchestrator._record_stage_error(run, "verifying", RunnerInfrastructureError(
            "python run infra_error", impl="python", case_id="case_01", detail="no such image"))
    md, html, js = report(client, run_id)
    assert js["verification"]["outcome"] == "failed"
    assert "Run failed at stage 'verifying' (RunnerInfrastructureError): python run infra_error" in \
        js["verification"]["statement"]
    assert js["failures"][0]["impl"] == "python" and js["failures"][0]["case_id"] == "case_01"
    assert "## Failures" in md and "[impl=python, case=case_01]" in md
    assert SUCCESS_WORDS not in md and SUCCESS_WORDS not in html


# ---------------------------------------------------------------- outcomes with a review

def test_accepted_all_match(client):
    run_id = seed(verdicts={1: ["MATCH"] * 3})
    assert review(client, run_id, "accept")["status"] == "accepted"
    md, _, js = report(client, run_id)
    assert js["status"] == "accepted"
    assert js["verification"]["outcome"] == "no_differences_observed"
    assert js["review"]["statement"] == "Accepted by the reviewer; every generated test case matched."


def test_accepted_with_mismatches_is_never_reported_as_verified(client):
    run_id = seed(verdicts={1: ["MATCH", "MISMATCH_OUTPUT", "MATCH"]})
    assert review(client, run_id, "accept", comment="known rounding gap")["status"] == "accepted_with_mismatches"
    md, html, js = report(client, run_id)
    assert js["status"] == "accepted_with_mismatches"
    assert js["verification"]["outcome"] == "differences_found"      # the outcome does NOT change on acceptance
    assert js["verification"]["all_match"] is False
    assert js["review"]["decision"] == "accept"
    assert "DESPITE 1 non-matching" in js["review"]["statement"]
    assert "not a successful verification" in js["review"]["statement"]
    for text in (md, html):
        assert "accepted_with_mismatches" in text
        assert "not a successful verification" in text
        assert SUCCESS_WORDS not in text
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["verification_outcome"]) == ("accepted_with_mismatches", "differences_found")


def test_rejected(client):
    run_id = seed(verdicts={1: ["MISMATCH_EXIT"] * 3})
    review(client, run_id, "reject", comment="wrong exit codes")
    _, _, js = report(client, run_id)
    assert (js["status"], js["review"]["statement"]) == ("rejected", "Rejected by the reviewer.")
    assert js["verification"]["outcome"] == "differences_found"


def test_latest_review_wins_regardless_of_insert_order(client):
    run_id = seed(verdicts={1: ["MATCH"] * 3})
    now = utc_now()
    with app_db.SessionLocal() as s:
        cv = s.query(CodeVersion).filter_by(run_id=run_id, version=1).one()
        s.add(ReviewRecord(id="rev_zz_newer", run_id=run_id, code_version_id=cv.id, decision="reject",
                           comment="later", created_at=now))
        s.add(ReviewRecord(id="rev_aa_older", run_id=run_id, code_version_id=cv.id, decision="accept",
                           comment="earlier", created_at=now - timedelta(minutes=5)))
        s.commit()
    _, _, js = report(client, run_id)
    assert (js["review"]["id"], js["review"]["comment"]) == ("rev_zz_newer", "later")


# ---------------------------------------------------------------- one code version at a time

def test_an_unverified_human_edit_is_reported_as_not_verified_never_with_v1_counts(client):
    """H1: only the reported (latest, unreviewed) version's own evidence counts. v2 was never compared, so the run
    is reported as not verified; v1's comparisons are never shown as v2's result."""
    run_id = seed(versions=2, verdicts={1: ["MATCH", "MISMATCH_OUTPUT", "MATCH"]})
    md, html, js = report(client, run_id)
    assert js["latest_code_version"] == 2
    v = js["verification"]
    assert v["outcome"] == "not_verified"
    assert v["code_version"] is None                                  # no verification result for any version
    assert (v["test_cases"], v["compared"], v["all_match"]) == (0, 0, False)
    assert v["statement"].startswith("Not verified")
    assert "v1" not in v["statement"]
    for text in (v["statement"], md, html):
        assert SUCCESS_WORDS not in text
    assert "Verdicts (v1)" not in md

    status = client.get(f"/api/runs/{run_id}").json()
    assert status["code_version"] == 2
    assert status["verdict_counts"] == {}
    assert status["verdict_counts_code_version"] is None
    assert status["verification_outcome"] == "not_verified"
    assert status["acceptable"] is False
    assert status["acceptance_blockers"] == ["not_verified"]


def test_counts_never_mix_versions(client):
    run_id = seed(versions=2, verdicts={1: ["MISMATCH_OUTPUT"] * 3, 2: ["MATCH"] * 3})
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["verdict_counts_code_version"], status["verdict_counts"]) == (2, {"MATCH": 3})


def test_reported_version_follows_the_review(client):
    run_id = seed(versions=2, verdicts={1: ["MISMATCH_OUTPUT"] * 3, 2: ["MATCH"] * 3})
    review(client, run_id, "reject", version=1, comment="v1 is wrong")
    _, _, js = report(client, run_id)
    assert js["verification"]["code_version"] == 1 and js["review"]["code_version"] == 1


def test_html_is_escaped(client):
    run_id = seed(case_ids=["<script>x</script>"], verdicts={1: ["MISMATCH_OUTPUT"]})
    _, html, _ = report(client, run_id)
    assert "<script>" not in html and "&lt;script&gt;" in html

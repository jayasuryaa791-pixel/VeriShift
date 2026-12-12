"""H1 successful re-verification, end to end through the API (UNIT level: fake translator, fake test generator,
fake runner engine; no Docker, no Gemini, no host execution).

Path covered: upload COBOL -> POST /runs (translate v1, generate cases, initial verification) -> PUT /code (v2) ->
re-verification attempt -> comparison -> GET /runs, /results, /report -> accept v2.

The comparison step is the real comparator (`orchestrator.compare`, wrapped only to observe it). To show that
verdicts are COMPUTED from the two outputs rather than just recorded, the fake engine makes v1's Python output
differ from COBOL on one case (MISMATCH_OUTPUT) while v2's output equals COBOL on every case (MATCH). The stored
verdicts are then re-derived independently by calling the comparator on the stored runner results.

What this does NOT prove: anything about real containers, real COBOL or real Python execution (that is
backend/tests/integration and sandbox/tests/integration, run with VERISHIFT_REQUIRE_DOCKER=1).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import app
from app.models import (
    CodeVersion, ComparisonRecord, ExecutionRecord, ReviewRecord, Run, TestCaseRecord, VerificationAttempt,
)
from app.schemas.runner import RunnerResult
from app.schemas.test_cases import GeneratedTestCase
from app.services import comparator, orchestrator, runner_adapter

from fakes import FakeEngine, FakeTranslator

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"
STDINS = ["0999\n", "1000\n", "1001\n"]
CASE_IDS = ["TC-001", "TC-002", "TC-003"]
# Stored only; the fake engine reads (asserts) the snapshot text but never executes it.
V1 = "import sys\nprint('WRONG' if sys.stdin.readline().strip() == '1000' else 'echo')\n"
V2 = "import sys\nprint(sys.stdin.readline().strip())\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def echo(impl: str, idx: int, data: bytes) -> tuple:
    return "ok", 0, data.decode().splitlines()[0] + "\n"


def v1_wrong_on_second_case(impl: str, idx: int, data: bytes) -> tuple:
    """COBOL echoes the first line; v1's Python is wrong on TC-002 only."""
    if impl == "python" and idx == 1:
        return "ok", 0, "WRONG\n"
    return echo(impl, idx, data)


@pytest.fixture
def pipeline(monkeypatch, no_host_processes):
    app_db.init_db()
    monkeypatch.setattr(orchestrator, "translate_source", FakeTranslator(V1))
    cases = [GeneratedTestCase(case_id=cid, stdin=s, stdin_sha256=_sha(s.encode()), generation_reason="boundary")
             for cid, s in zip(CASE_IDS, STDINS)]
    monkeypatch.setattr(orchestrator, "generate_tests", lambda src: cases)

    compare_calls: list[tuple] = []
    real_compare = orchestrator.compare

    def spy_compare(cobol_res, py_res, *args, **kwargs):
        result = real_compare(cobol_res, py_res, *args, **kwargs)
        compare_calls.append((cobol_res, py_res, result))
        return result

    monkeypatch.setattr(orchestrator, "compare", spy_compare)
    with TestClient(app) as client:
        yield client, monkeypatch, compare_calls


def use_engine(monkeypatch, engine):
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: engine)
    return engine


def comparisons_of(attempt_id: str) -> dict[str, ComparisonRecord]:
    with app_db.SessionLocal() as s:
        rows = s.query(ComparisonRecord).filter_by(verification_attempt_id=attempt_id).all()
        return {s.get(TestCaseRecord, c.test_case_id).case_id: c for c in rows}


def inputs_by_case(engine) -> dict[str, list[bytes]]:
    """case_id -> [stdin bytes sent to cobol, stdin bytes sent to python] as the engine received them."""
    out: dict[str, list[bytes]] = {}
    for call in engine.calls:
        if call[0] in ("cobol", "python"):
            out.setdefault(call[1], []).append(call[2])
    return out


def test_edit_reverify_compare_report_and_accept_the_edited_version(pipeline):
    client, mp, compare_calls = pipeline

    # ------------------------------------------------------------ 1. upload COBOL, initial verification of v1
    engine_v1 = use_engine(mp, FakeEngine(script=v1_wrong_on_second_case, expected_candidate=V1))
    pid = client.post("/api/projects", json={"name": "reverify-success"}).json()["id"]
    up = client.post(f"/api/projects/{pid}/files",
                     files={"file": ("shipping_calculator.cob", SAMPLE.read_bytes(), "text/plain")},
                     data={"role": "cobol_source"})
    assert up.status_code == 201, up.text
    res = client.post("/api/runs", json={"project_id": pid, "config": {"mode": "verishift"}})
    assert res.status_code == 202, res.text
    run_id = res.json()["run_id"]

    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["code_version"]) == ("awaiting_review", 1), status
    assert status["verification_outcome"] == "differences_found"
    assert status["verdict_counts"] == {"MATCH": 2, "MISMATCH_OUTPUT": 1}
    v1_attempt_id = status["latest_verification"]["attempt_id"]
    assert status["latest_verification"]["kind"] == "initial"

    # The comparator ran once per case for v1, and its verdicts are what was stored.
    assert len(compare_calls) == 3
    v1_cmps = comparisons_of(v1_attempt_id)
    assert {cid: c.verdict for cid, c in v1_cmps.items()} == {
        "TC-001": "MATCH", "TC-002": "MISMATCH_OUTPUT", "TC-003": "MATCH"}
    v1_results = client.get(f"/api/runs/{run_id}/results").json()
    (tc2,) = [c for c in v1_results["cases"] if c["case_id"] == "TC-002"]
    assert tc2["verdict"] == "MISMATCH_OUTPUT" and tc2["differences"], tc2   # a real diff, not a recorded label

    with app_db.SessionLocal() as s:
        cases_before = sorted((t.id, t.case_id, t.input_path, t.input_sha256)
                              for t in s.query(TestCaseRecord).filter_by(run_id=run_id))
        v1_row = s.query(CodeVersion).filter_by(run_id=run_id, version=1).one()
        v1_id, v1_path, v1_sha = v1_row.id, v1_row.source_path, v1_row.sha256
    input_files_before = {cid: _sha(Path(p).read_bytes()) for _, cid, p, _ in cases_before}
    assert sorted(cid for _, cid, _, _ in cases_before) == CASE_IDS
    v1_evidence_before = sorted((c.id, c.verdict, c.diff_path, c.code_version_id) for c in v1_cmps.values())
    v1_diff_bytes = {cid: Path(c.diff_path).read_bytes() for cid, c in v1_cmps.items()}

    # ------------------------------------------------------------ 2. edit: PUT v2, background re-verification runs
    engine_v2 = use_engine(mp, FakeEngine(script=echo, expected_candidate=V2))
    compare_calls.clear()
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": V2})
    assert res.status_code == 200, res.text
    assert res.json() == {"version": 2, "verification_run_status": "queued"}

    # ------------------------------------------------------------ 3. the re-verification attempt succeeded
    with app_db.SessionLocal() as s:
        v2_row = s.query(CodeVersion).filter_by(run_id=run_id, version=2).one()
        v2_id = v2_row.id
        assert (v2_row.author, v2_row.sha256) == ("human", _sha(V2.encode()))
        assert Path(v2_row.source_path).read_bytes() == V2.encode()
        (att,) = s.query(VerificationAttempt).filter_by(code_version_id=v2_id).all()
        v2_attempt_id = att.id
        assert (att.kind, att.attempt_no, att.status, att.failure_kind) == ("reverification", 1, "succeeded", None)
        assert att.code_sha256 == v2_row.sha256 and att.cobol_compile_status == "ok"
        assert Path(att.candidate_path).read_bytes() == V2.encode()          # the attempt's snapshot is v2
        run = s.get(Run, run_id)
        assert (run.status, run.stage) == ("awaiting_review", "awaiting_review")

        execs = s.query(ExecutionRecord).filter_by(verification_attempt_id=v2_attempt_id).all()
        assert len(execs) == 6
        for e in execs:
            assert e.status == "ok"
            assert e.code_version_id == (v2_id if e.impl == "python" else None)
        runner_json = {(s.get(TestCaseRecord, e.test_case_id).case_id, e.impl): Path(e.runner_json_path)
                       for e in execs}

    # The python runs received the v2 snapshot (FakeEngine asserts its text) and COBOL was compiled once.
    assert [c[0] for c in engine_v2.calls].count("compile") == 1 and engine_v2.calls[0][0] == "compile"
    assert [(c[0], c[1]) for c in engine_v2.calls[1:]] == [(impl, cid) for cid in CASE_IDS
                                                          for impl in ("cobol", "python")]

    # Identical stored inputs: same bytes to COBOL and Python, in v1 and in v2, and the stored cases are unchanged.
    v1_inputs, v2_inputs = inputs_by_case(engine_v1), inputs_by_case(engine_v2)
    for cid, stdin in zip(CASE_IDS, STDINS):
        assert v1_inputs[cid] == v2_inputs[cid] == [stdin.encode(), stdin.encode()]
    with app_db.SessionLocal() as s:
        assert sorted((t.id, t.case_id, t.input_path, t.input_sha256)
                      for t in s.query(TestCaseRecord).filter_by(run_id=run_id)) == cases_before
    assert {cid: _sha(Path(p).read_bytes()) for _, cid, p, _ in cases_before} == input_files_before

    # ------------------------------------------------------------ 4. the normal comparison logic was exercised
    # The comparator was called exactly once per case, with this attempt's COBOL and v2 Python results.
    assert len(compare_calls) == 3
    v2_cmps = comparisons_of(v2_attempt_id)
    assert sorted(v2_cmps) == CASE_IDS
    for cobol_res, py_res, result in compare_calls:
        assert (cobol_res.impl, py_res.impl) == ("cobol", "python")
        assert cobol_res.case_id == py_res.case_id and py_res.code_version == 2
        assert cobol_res.input_sha256 == py_res.input_sha256 == result.input_sha256
        stored = v2_cmps[cobol_res.case_id]
        assert stored.verdict == result.verdict == "MATCH"
        assert stored.code_version_id == v2_id
        assert json.loads(Path(stored.diff_path).read_text(encoding="utf-8")) == json.loads(
            result.model_dump_json())
        outcomes = {ch.name: ch.outcome for ch in result.checks}
        for check in ("input_hash", "infrastructure", "reference_validity", "termination", "return_code",
                      "stdout"):
            assert outcomes[check] == "pass", (cobol_res.case_id, outcomes)
    # Independent re-derivation from the stored runner evidence: the comparator gives the stored verdict.
    for cid in CASE_IDS:
        cobol = RunnerResult.model_validate_json(runner_json[(cid, "cobol")].read_text(encoding="utf-8"))
        python = RunnerResult.model_validate_json(runner_json[(cid, "python")].read_text(encoding="utf-8"))
        assert python.code_version == 2
        assert comparator.compare(cobol, python).verdict == v2_cmps[cid].verdict
    # The same comparator on v1's stored TC-002 evidence still gives the mismatch: the verdicts are discriminating.
    with app_db.SessionLocal() as s:
        v1_execs = s.query(ExecutionRecord).filter_by(verification_attempt_id=v1_attempt_id).all()
        v1_json = {(s.get(TestCaseRecord, e.test_case_id).case_id, e.impl): Path(e.runner_json_path)
                   for e in v1_execs}
    v1_tc2 = [RunnerResult.model_validate_json(v1_json[("TC-002", impl)].read_text(encoding="utf-8"))
              for impl in ("cobol", "python")]
    assert comparator.compare(*v1_tc2).verdict == "MISMATCH_OUTPUT"

    # v1's evidence is untouched by the re-verification.
    v1_after = comparisons_of(v1_attempt_id)
    assert sorted((c.id, c.verdict, c.diff_path, c.code_version_id) for c in v1_after.values()) == v1_evidence_before
    assert {cid: Path(c.diff_path).read_bytes() for cid, c in v1_after.items()} == v1_diff_bytes
    assert Path(v1_path).read_bytes() == V1.encode() and _sha(V1.encode()) == v1_sha
    assert all(c.code_version_id == v1_id for c in v1_after.values())

    # ------------------------------------------------------------ 5. API and report show the v2 attempt
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["code_version"]) == ("awaiting_review", 2)
    assert status["verification_outcome"] == "no_differences_observed"
    assert status["verdict_counts"] == {"MATCH": 3}
    assert status["verdict_counts_code_version"] == 2
    lv = status["latest_verification"]
    assert (lv["attempt_id"], lv["code_version"], lv["kind"], lv["status"]) == (
        v2_attempt_id, 2, "reverification", "succeeded")
    assert lv["executions_recorded"] == 6 and lv["code_sha256"] == _sha(V2.encode())
    assert status["acceptable"] is True and status["acceptance_blockers"] == []
    assert status["errors"] == []

    results = client.get(f"/api/runs/{run_id}/results").json()
    assert results["code_version"] == 2 and results["current"] is True
    assert results["current_attempt"]["attempt_id"] == v2_attempt_id
    assert results["summary"] == {"total_cases": 3, "verdict_counts": {"MATCH": 3}}
    assert [(c["case_id"], c["verdict"], c["stdin"]) for c in results["cases"]] == [
        (cid, "MATCH", s) for cid, s in zip(CASE_IDS, STDINS)]
    assert all(c["diff_path"] == v2_cmps[c["case_id"]].diff_path for c in results["cases"])
    # The historical v1 view is still available and still shows its mismatch.
    old = client.get(f"/api/runs/{run_id}/results?version=1").json()
    assert old["code_version"] == 1 and old["summary"]["verdict_counts"] == {"MATCH": 2, "MISMATCH_OUTPUT": 1}

    rep = client.get(f"/api/runs/{run_id}/report?format=json")
    assert rep.status_code == 200, rep.text
    report = rep.json()
    ver = report["verification"]
    assert report["latest_code_version"] == 2
    assert (ver["code_version"], ver["test_cases"], ver["compared"], ver["all_match"]) == (2, 3, 3, True)
    assert ver["outcome"] == "no_differences_observed"
    assert ver["verdict_counts"] == {"MATCH": 3} and ver["non_match_cases"] == []
    assert [(c["case_id"], c["verdict"]) for c in ver["cases"]] == [(cid, "MATCH") for cid in CASE_IDS]
    assert ver["current_attempt"]["attempt_id"] == v2_attempt_id

    # ------------------------------------------------------------ 6. accept: only v2, and as "accepted"
    res = client.post(f"/api/runs/{run_id}/review", json={"decision": "accept", "code_version": 1, "comment": ""})
    assert res.status_code == 409 and res.json()["error"]["code"] == "not_latest_code_version", res.text

    res = client.post(f"/api/runs/{run_id}/review", json={"decision": "accept", "code_version": 2, "comment": ""})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "accepted"
    assert (body["verification"]["code_version"], body["verification"]["all_match"]) == (2, True)
    with app_db.SessionLocal() as s:
        (review,) = s.query(ReviewRecord).filter_by(run_id=run_id).all()
        assert (review.decision, review.code_version_id) == ("accept", v2_id)
        assert s.get(Run, run_id).status == "accepted"

    report = client.get(f"/api/runs/{run_id}/report?format=json").json()
    assert report["status"] == "accepted"
    assert (report["review"]["decision"], report["review"]["code_version"]) == ("accept", 2)
    assert report["verification"]["code_version"] == 2

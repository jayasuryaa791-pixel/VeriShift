"""H1 candidate integrity checks (UNIT level: no Docker, no Gemini, no host execution).

A re-verification attempt first verifies that the stored candidate still has its code version's recorded SHA-256
(`orchestrator._snapshot_candidate`). These tests corrupt stored files on purpose and check that the attempt fails
with the right classification, executes nothing, writes no verdicts, keeps existing evidence, and that the API
refuses to retry or accept.

The failure happens before any runner is created. The autouse `_forbid_real_runner_engine` guard in conftest.py
stays active as the backstop: if the orchestrator ever reached the engine factory here, the test would fail.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.api import routes
from app.main import app
from app.models import (
    CodeVersion, ComparisonRecord, ExecutionRecord, Project, ProjectFile, ReviewRecord, Run, TestCaseRecord,
    VerificationAttempt, utc_now,
)
from app.schemas.runner import RunnerResult
from app.services import ingest, orchestrator, runner_adapter

from fakes import FakeEngine


@pytest.fixture
def client():
    app_db.init_db()
    with TestClient(app) as c:
        yield c


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def seed_awaiting_review(cases: int = 2) -> str:
    """A run awaiting review: v1 stored as a real file, `cases` test cases, each compared MATCH for v1."""
    with app_db.SessionLocal() as s:
        proj = Project(id=_id("proj"), name="integrity", created_at=utc_now())
        run = Run(id=_id("run"), project_id=proj.id, mode="verishift", status="awaiting_review",
                  stage="awaiting_review", created_at=utc_now())
        s.add_all([proj, run])
        path, sha, _ = ingest.persist_upload(proj.id, run.id, "v1.py", b"print(1)\n")
        v1 = CodeVersion(id=_id("cv"), run_id=run.id, version=1, author="gemini", source_path=path, sha256=sha,
                         mappings_json="[]", created_at=utc_now())
        s.add(v1)
        for i in range(cases):
            tc = TestCaseRecord(id=_id("tc"), run_id=run.id, case_id=f"TC-{i:03d}", reason="boundary",
                                input_path="unused", input_sha256="0" * 64)
            s.add(tc)
            s.add(ComparisonRecord(id=_id("cmp"), test_case_id=tc.id, code_version_id=v1.id, verdict="MATCH",
                                   created_at=utc_now()))
        s.commit()
        return run.id


def state_of(run_id: str) -> dict:
    """Everything the failed attempt must leave untouched."""
    with app_db.SessionLocal() as s:
        tcs = s.query(TestCaseRecord).filter_by(run_id=run_id).all()
        cvs = {cv.version: cv for cv in s.query(CodeVersion).filter_by(run_id=run_id)}
        cmps = s.query(ComparisonRecord).filter(ComparisonRecord.test_case_id.in_([t.id for t in tcs])).all()
        return {
            "test_cases": sorted((t.id, t.case_id, t.input_path, t.input_sha256) for t in tcs),
            "comparisons": sorted((c.id, c.test_case_id, c.code_version_id, c.verdict,
                                   c.verification_attempt_id) for c in cmps),
            "versions": {v: (cv.id, cv.author, cv.source_path, cv.sha256) for v, cv in cvs.items()},
            "v1_bytes": Path(cvs[1].source_path).read_bytes(),
        }


def test_a_corrupted_stored_candidate_fails_reverification_as_source_hash_mismatch_and_is_not_retryable(
        client, monkeypatch):
    # 1-3. v1 awaiting review; PUT v2 with the background task held, so its attempt stays queued.
    run_id = seed_awaiting_review()
    dispatched: list[str] = []
    monkeypatch.setattr(routes, "_verify_in_background", lambda attempt_id: dispatched.append(attempt_id))
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": "print(2)\n"})
    assert res.status_code == 200, res.text
    assert res.json() == {"version": 2, "verification_run_status": "queued"}
    assert len(dispatched) == 1
    attempt_id = dispatched[0]
    with app_db.SessionLocal() as s:
        att = s.get(VerificationAttempt, attempt_id)
        assert (att.kind, att.status, att.attempt_no) == ("reverification", "queued", 1)

    # 4. What must survive the failure.
    before = state_of(run_id)
    assert len(before["test_cases"]) == 2 and len(before["comparisons"]) == 2
    v2_id, _, v2_path, v2_sha = before["versions"][2]
    assert _sha(before["v1_bytes"]) == before["versions"][1][3]
    assert _sha(Path(v2_path).read_bytes()) == v2_sha

    # 5. Corrupt the stored v2 file; its recorded SHA-256 stays as it was.
    corrupted = b"print('tampered')\n"
    Path(v2_path).write_bytes(corrupted)
    assert _sha(corrupted) != v2_sha

    # 6-7. Run the queued attempt directly.
    assert orchestrator.execute_verification(attempt_id) == "awaiting_review"

    # 8. The attempt failed as source_hash_mismatch, before any snapshot or compile.
    with app_db.SessionLocal() as s:
        att = s.get(VerificationAttempt, attempt_id)
        assert (att.status, att.failure_kind, att.failed_check, att.error_class) == (
            "failed", "candidate_integrity", "source_hash_mismatch", "CandidateIntegrityError")
        assert att.code_version_id == v2_id
        assert att.started_at is not None and att.ended_at is not None
        assert (att.code_sha256, att.candidate_path, att.cobol_compile_status) == (None, None, None)
        error_path = att.error_path

        # 9. The run went back to review, marked as a failed verification.
        run = s.get(Run, run_id)
        assert (run.status, run.stage) == ("awaiting_review", "verification_failed")
        assert run.ended_at is not None

        # 12. Nothing executed and nothing was compared in this attempt.
        assert s.query(ExecutionRecord).filter_by(verification_attempt_id=attempt_id).count() == 0
        assert s.query(ComparisonRecord).filter_by(verification_attempt_id=attempt_id).count() == 0
        assert s.query(ExecutionRecord).join(TestCaseRecord).filter(TestCaseRecord.run_id == run_id).count() == 0

    # 10. The error file records the failure.
    assert error_path is not None
    err = json.loads(Path(error_path).read_text(encoding="utf-8"))
    assert err["error_class"] == "CandidateIntegrityError"
    assert err["stage"] == "verifying"
    assert (err["failure_kind"], err["failed_check"]) == ("candidate_integrity", "source_hash_mismatch")
    assert (err["attempt_id"], err["attempt_no"], err["kind"]) == (attempt_id, 1, "reverification")

    # 11. No snapshot and no attempt manifest were written (only the error file, in the attempt's own folder).
    attempt_dir = Path(error_path).parent
    assert attempt_dir.name == attempt_id
    assert not (attempt_dir / "candidate.py").exists()
    assert not (attempt_dir / "attempt.json").exists()

    # 13. Existing evidence, test cases, v1 and the v2 row are unchanged; the corrupted file is not repaired.
    assert state_of(run_id) == before
    assert Path(v2_path).read_bytes() == corrupted

    # 14. GET /runs reports the failed v2 attempt and no verdicts for v2.
    status = client.get(f"/api/runs/{run_id}").json()
    assert status["status"] == "awaiting_review"
    assert status["code_version"] == 2
    assert status["verification_outcome"] == "verification_failed"
    assert status["verdict_counts"] == {}
    assert status["verdict_counts_code_version"] is None
    lv = status["latest_verification"]
    assert (lv["attempt_id"], lv["code_version"], lv["kind"], lv["status"]) == (attempt_id, 2, "reverification",
                                                                               "failed")
    assert (lv["failure_kind"], lv["failed_check"]) == ("candidate_integrity", "source_hash_mismatch")
    assert status["acceptable"] is False
    assert status["acceptance_blockers"] == ["current_verification_failed"]
    assert status["retry_allowed"] is False
    assert status["retry_blocked_reason"] == "stored_candidate_corrupted"

    # 15. Retry is refused and creates no attempt.
    res = client.post(f"/api/runs/{run_id}/verify", json={"code_version": 2})
    assert res.status_code == 409, res.text
    error = res.json()["error"]
    assert error["code"] == "retry_not_allowed"
    assert error["details"]["reason"] == "stored_candidate_corrupted"
    with app_db.SessionLocal() as s:
        assert s.query(VerificationAttempt).filter_by(run_id=run_id).count() == 1
        assert (s.get(Run, run_id).status, s.get(Run, run_id).stage) == ("awaiting_review", "verification_failed")

    # 16. Acceptance is refused and writes no review.
    res = client.post(f"/api/runs/{run_id}/review", json={"decision": "accept", "code_version": 2, "comment": ""})
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "verification_failed"
    with app_db.SessionLocal() as s:
        assert s.query(ReviewRecord).filter_by(run_id=run_id).count() == 0
        assert s.get(Run, run_id).status == "awaiting_review"
    assert state_of(run_id) == before


# ---------------------------------------------------------------- snapshot_changed (before a Python execution)

STDINS = ["0999\n", "1000\n"]


def seed_awaiting_review_with_inputs() -> str:
    """Like seed_awaiting_review, but runnable: a stored COBOL source and real input files whose SHA-256 is
    recorded on each test case (the runner adapter checks it). v1 has MATCH comparisons for every case."""
    with app_db.SessionLocal() as s:
        proj = Project(id=_id("proj"), name="integrity-run", created_at=utc_now())
        run = Run(id=_id("run"), project_id=proj.id, mode="verishift", status="awaiting_review",
                  stage="awaiting_review", created_at=utc_now())
        s.add_all([proj, run])
        cobol = b"       IDENTIFICATION DIVISION.\n       PROGRAM-ID. INTEGRITY.\n"
        cobol_path, cobol_sha, cobol_size = ingest.persist_upload(proj.id, "cobol", "integrity.cob", cobol)
        s.add(ProjectFile(id=_id("file"), project_id=proj.id, role="cobol_source", filename="integrity.cob",
                          path=cobol_path, sha256=cobol_sha, size=cobol_size, created_at=utc_now()))
        path, sha, _ = ingest.persist_upload(proj.id, run.id, "v1.py", b"print(1)\n")
        v1 = CodeVersion(id=_id("cv"), run_id=run.id, version=1, author="gemini", source_path=path, sha256=sha,
                         mappings_json="[]", created_at=utc_now())
        s.add(v1)
        for i, stdin in enumerate(STDINS):
            case_id = f"TC-{i:03d}"
            in_path, in_sha, _ = ingest.persist_upload(proj.id, run.id, f"{case_id}.stdin", stdin.encode())
            tc = TestCaseRecord(id=_id("tc"), run_id=run.id, case_id=case_id, reason="boundary",
                                input_path=in_path, input_sha256=in_sha)
            s.add(tc)
            s.add(ComparisonRecord(id=_id("cmp"), test_case_id=tc.id, code_version_id=v1.id, verdict="MATCH",
                                   created_at=utc_now()))
        s.commit()
        return run.id


class TamperingEngine(FakeEngine):
    """FakeEngine that overwrites the attempt's snapshot during its FIRST COBOL run: after the snapshot was created
    and recorded, before the orchestrator checks it ahead of the first Python execution. Nothing is executed."""

    TAMPERED = b"print('changed after the snapshot was taken')\n"

    def __init__(self, attempt_id: str, expected_source: bytes):
        super().__init__()
        self.attempt_id = attempt_id
        self.expected_source = expected_source
        self.tampered: list[str] = []

    def run_cobol_case(self, comp, input_file, run_id, case_id, *, stdin=False):
        if not self.tampered:
            with app_db.SessionLocal() as s:
                att = s.get(VerificationAttempt, self.attempt_id)
                candidate_path, recorded = att.candidate_path, att.code_sha256
            snapshot = Path(candidate_path)
            # The snapshot exists, was recorded, and still has v2's exact bytes.
            assert recorded is not None and _sha(snapshot.read_bytes()) == recorded
            assert snapshot.read_bytes() == self.expected_source
            os.chmod(snapshot, 0o644)          # the orchestrator makes it 0444 on POSIX; not on Windows
            snapshot.write_bytes(self.TAMPERED)
            self.tampered.append(case_id)
        return super().run_cobol_case(comp, input_file, run_id, case_id, stdin=stdin)


def test_a_snapshot_changed_during_the_first_cobol_run_fails_reverification_as_snapshot_changed_and_is_retryable(
        client, monkeypatch):
    # v1 awaiting review (runnable seed); PUT v2 with the background task held, so its attempt stays queued.
    run_id = seed_awaiting_review_with_inputs()
    dispatched: list[str] = []
    monkeypatch.setattr(routes, "_verify_in_background", lambda attempt_id: dispatched.append(attempt_id))
    v2_source = b"print(2)\n"
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": v2_source.decode()})
    assert res.status_code == 200, res.text
    assert res.json() == {"version": 2, "verification_run_status": "queued"}
    (attempt_id,) = dispatched

    before = state_of(run_id)
    v2_id, _, v2_path, v2_sha = before["versions"][2]
    assert _sha(Path(v2_path).read_bytes()) == v2_sha == _sha(v2_source)    # the stored source is intact
    inputs = {case_id: sha for _, case_id, _, sha in before["test_cases"]}

    # The fake engine (installed through engine_factory, so no real engine can be reached) tampers once.
    engine = TamperingEngine(attempt_id, v2_source)
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: engine)

    assert orchestrator.execute_verification(attempt_id) == "awaiting_review"

    # Engine: compiled once, ran COBOL for TC-000, tampered exactly then, and never ran Python.
    assert engine.tampered == ["TC-000"]
    assert [(c[0], c[1]) if c[0] != "compile" else ("compile",) for c in engine.calls] == [
        ("compile",), ("cobol", "TC-000")]

    with app_db.SessionLocal() as s:
        att = s.get(VerificationAttempt, attempt_id)
        assert (att.status, att.failure_kind, att.failed_check, att.error_class) == (
            "failed", "candidate_integrity", "snapshot_changed", "CandidateIntegrityError")
        assert (att.kind, att.attempt_no, att.code_version_id) == ("reverification", 1, v2_id)
        # Unlike source_hash_mismatch: the snapshot was created and recorded, and the COBOL compiled.
        assert att.code_sha256 == v2_sha
        assert att.candidate_path is not None
        assert att.cobol_compile_status == "ok"
        assert att.ended_at is not None
        candidate_path, error_path = Path(att.candidate_path), att.error_path

        run = s.get(Run, run_id)
        assert (run.status, run.stage) == ("awaiting_review", "verification_failed")

        # Diagnostic evidence: the one COBOL execution committed before the check is kept; nothing after it.
        execs = s.query(ExecutionRecord).filter_by(verification_attempt_id=attempt_id).all()
        assert len(execs) == 1
        (cob,) = execs
        tc = s.get(TestCaseRecord, cob.test_case_id)
        assert (tc.case_id, cob.impl, cob.status, cob.code_version_id) == ("TC-000", "cobol", "ok", None)
        assert s.query(ExecutionRecord).filter_by(verification_attempt_id=attempt_id, impl="python").count() == 0
        assert s.query(ComparisonRecord).filter_by(verification_attempt_id=attempt_id).count() == 0
        cob_json_path = Path(cob.runner_json_path)

    stored = RunnerResult.model_validate_json(cob_json_path.read_text(encoding="utf-8"))
    assert (stored.impl, stored.case_id, stored.status, stored.code_version) == ("cobol", "TC-000", "ok", None)
    assert stored.input_sha256 == inputs["TC-000"]

    # Files in the attempt's own folder.
    attempt_dir = candidate_path.parent
    assert attempt_dir.name == attempt_id and Path(error_path).parent == attempt_dir
    for name in ("attempt.json", "compile.log", "candidate.py", "stage_error.json", "TC-000_cobol.runner.json"):
        assert (attempt_dir / name).is_file(), name
    manifest = json.loads((attempt_dir / "attempt.json").read_text(encoding="utf-8"))
    assert (manifest["attempt_id"], manifest["code_sha256"], manifest["code_version"]) == (attempt_id, v2_sha, 2)
    assert candidate_path.read_bytes() == TamperingEngine.TAMPERED
    assert _sha(candidate_path.read_bytes()) != v2_sha
    err = json.loads(Path(error_path).read_text(encoding="utf-8"))
    assert (err["error_class"], err["stage"]) == ("CandidateIntegrityError", "verifying")
    assert (err["failure_kind"], err["failed_check"]) == ("candidate_integrity", "snapshot_changed")
    assert (err["attempt_id"], err["attempt_no"], err["kind"]) == (attempt_id, 1, "reverification")

    # The stored v2 source was never touched (only the attempt's copy), and v1 / the cases are unchanged.
    assert Path(v2_path).read_bytes() == v2_source
    assert state_of(run_id) == before

    # GET /runs: the failed v2 attempt, no verdicts, and a retry is offered.
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["code_version"], status["verification_outcome"]) == (
        "awaiting_review", 2, "verification_failed")
    lv = status["latest_verification"]
    assert (lv["attempt_id"], lv["code_version"], lv["status"]) == (attempt_id, 2, "failed")
    assert (lv["failure_kind"], lv["failed_check"]) == ("candidate_integrity", "snapshot_changed")
    assert status["verdict_counts"] == {}
    assert status["verdict_counts_code_version"] is None
    assert status["acceptable"] is False
    assert status["acceptance_blockers"] == ["current_verification_failed"]
    assert status["retry_allowed"] is True
    assert status["retry_blocked_reason"] is None
    assert status["next_actions"] == ["retry", "edit", "reject"]

    # POST /verify queues attempt 2 (held: the recorder captures it, nothing runs).
    res = client.post(f"/api/runs/{run_id}/verify", json={"code_version": 2})
    assert res.status_code == 202, res.text
    body = res.json()
    assert (body["code_version"], body["attempt_no"], body["status"], body["redispatched"]) == (2, 2, "queued", False)
    assert dispatched == [attempt_id, body["attempt_id"]]
    with app_db.SessionLocal() as s:
        attempts = {a.attempt_no: a for a in s.query(VerificationAttempt).filter_by(run_id=run_id)}
        assert sorted(attempts) == [1, 2]
        assert (attempts[1].id, attempts[1].status, attempts[1].failed_check) == (attempt_id, "failed",
                                                                                 "snapshot_changed")
        assert (attempts[2].id, attempts[2].status, attempts[2].kind) == (body["attempt_id"], "queued",
                                                                          "reverification")
        assert s.get(Run, run_id).status == "queued"
    assert engine.calls[-1][0] == "cobol"                          # attempt 2 did not execute


# ---------------------------------------------------------------- candidate_hash_mismatch (after every execution)

class LateTamperingEngine(FakeEngine):
    """FakeEngine that overwrites the attempt's snapshot during the LAST Python run (TC-001), after the normal fake
    execution: no further snapshot check runs before finalization, so only the T5 success check can catch it.
    Nothing is executed."""

    TAMPERED = b"print('changed after the last python run')\n"

    def __init__(self, attempt_id: str, expected_source: bytes):
        super().__init__()
        self.attempt_id = attempt_id
        self.expected_source = expected_source
        self.tampered: list[str] = []

    def run_python_case(self, code_file, code_version, input_file, run_id, case_id, *, stdin=False):
        res = super().run_python_case(code_file, code_version, input_file, run_id, case_id, stdin=stdin)
        if case_id == "TC-001" and not self.tampered:
            with app_db.SessionLocal() as s:
                att = s.get(VerificationAttempt, self.attempt_id)
                candidate_path, recorded = att.candidate_path, att.code_sha256
            snapshot = Path(candidate_path)
            # Python ran against the attempt's snapshot, which still has v2's exact, recorded bytes.
            assert Path(code_file) == snapshot
            assert recorded is not None and _sha(snapshot.read_bytes()) == recorded
            assert snapshot.read_bytes() == self.expected_source
            os.chmod(snapshot, 0o644)          # the orchestrator makes it 0444 on POSIX; not on Windows
            snapshot.write_bytes(self.TAMPERED)
            self.tampered.append(case_id)
        return res


def test_a_snapshot_changed_after_the_last_python_run_fails_reverification_as_candidate_hash_mismatch_and_is_retryable(
        client, monkeypatch):
    # v1 awaiting review (runnable seed); PUT v2 with the background task held, so its attempt stays queued.
    run_id = seed_awaiting_review_with_inputs()
    dispatched: list[str] = []
    monkeypatch.setattr(routes, "_verify_in_background", lambda attempt_id: dispatched.append(attempt_id))
    v2_source = b"print(2)\n"
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": v2_source.decode()})
    assert res.status_code == 200, res.text
    assert res.json() == {"version": 2, "verification_run_status": "queued"}
    (attempt_id,) = dispatched

    before = state_of(run_id)
    v2_id, _, v2_path, v2_sha = before["versions"][2]
    assert _sha(Path(v2_path).read_bytes()) == v2_sha == _sha(v2_source)    # the stored source is intact
    inputs = {case_id: sha for _, case_id, _, sha in before["test_cases"]}

    # The fake engine (installed through engine_factory, so no real engine can be reached) tampers once.
    engine = LateTamperingEngine(attempt_id, v2_source)
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: engine)

    assert orchestrator.execute_verification(attempt_id) == "awaiting_review"

    # Engine: every case ran on both sides; the snapshot was changed exactly once, during the last Python run.
    assert engine.tampered == ["TC-001"]
    assert [(c[0], c[1]) if c[0] != "compile" else ("compile",) for c in engine.calls] == [
        ("compile",), ("cobol", "TC-000"), ("python", "TC-000"), ("cobol", "TC-001"), ("python", "TC-001")]

    with app_db.SessionLocal() as s:
        att = s.get(VerificationAttempt, attempt_id)
        # Caught by the success check (T5), not by the per-case snapshot check: NOT candidate_integrity.
        assert (att.status, att.failure_kind, att.failed_check, att.error_class) == (
            "failed", "evidence_integrity", "candidate_hash_mismatch", "EvidenceIntegrityError")
        assert (att.kind, att.attempt_no, att.code_version_id) == ("reverification", 1, v2_id)
        assert att.code_sha256 == v2_sha
        assert att.candidate_path is not None
        assert att.cobol_compile_status == "ok"
        assert att.ended_at is not None
        candidate_path, error_path = Path(att.candidate_path), att.error_path

        run = s.get(Run, run_id)
        assert (run.status, run.stage) == ("awaiting_review", "verification_failed")
        assert run.ended_at is not None

        # All four executions were committed before finalization and are kept (diagnostics).
        execs = s.query(ExecutionRecord).filter_by(verification_attempt_id=attempt_id).all()
        assert len(execs) == 4
        by_key = {(s.get(TestCaseRecord, e.test_case_id).case_id, e.impl): e for e in execs}
        assert sorted(by_key) == [("TC-000", "cobol"), ("TC-000", "python"), ("TC-001", "cobol"),
                                  ("TC-001", "python")]
        runner_jsons = {}
        for (case_id, impl), e in by_key.items():
            assert e.status == "ok"
            assert e.code_version_id == (v2_id if impl == "python" else None)
            runner_jsons[(case_id, impl)] = Path(e.runner_json_path)

        # The comparisons flushed during finalization were rolled back: none is committed for this attempt.
        assert s.query(ComparisonRecord).filter_by(verification_attempt_id=attempt_id).count() == 0

    for (case_id, impl), path in runner_jsons.items():
        stored = RunnerResult.model_validate_json(path.read_text(encoding="utf-8"))
        assert (stored.impl, stored.case_id, stored.status) == (impl, case_id, "ok")
        assert stored.code_version == (2 if impl == "python" else None)
        assert stored.input_sha256 == inputs[case_id]

    # Files in the attempt's own folder. (The per-case diff files written before finalization are deliberately not
    # asserted: that they stay on disk after the rollback is a known implementation concern, not required behavior.)
    attempt_dir = candidate_path.parent
    assert attempt_dir.name == attempt_id and Path(error_path).parent == attempt_dir
    for name in ("attempt.json", "compile.log", "candidate.py", "stage_error.json"):
        assert (attempt_dir / name).is_file(), name
    manifest = json.loads((attempt_dir / "attempt.json").read_text(encoding="utf-8"))
    assert (manifest["attempt_id"], manifest["code_sha256"], manifest["code_version"]) == (attempt_id, v2_sha, 2)
    assert candidate_path.read_bytes() == LateTamperingEngine.TAMPERED
    assert _sha(candidate_path.read_bytes()) != v2_sha
    err = json.loads(Path(error_path).read_text(encoding="utf-8"))
    assert (err["error_class"], err["stage"]) == ("EvidenceIntegrityError", "comparing")
    assert (err["failure_kind"], err["failed_check"]) == ("evidence_integrity", "candidate_hash_mismatch")
    assert (err["attempt_id"], err["attempt_no"], err["kind"]) == (attempt_id, 1, "reverification")

    # The stored v2 source was never touched (only the attempt's copy), and v1 / the cases are unchanged.
    assert Path(v2_path).read_bytes() == v2_source
    assert state_of(run_id) == before

    # GET /runs: the failed v2 attempt, no verdicts, and a retry is offered.
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["code_version"], status["verification_outcome"]) == (
        "awaiting_review", 2, "verification_failed")
    lv = status["latest_verification"]
    assert (lv["attempt_id"], lv["code_version"], lv["kind"], lv["status"]) == (attempt_id, 2, "reverification",
                                                                               "failed")
    assert (lv["failure_kind"], lv["failed_check"], lv["error_class"]) == (
        "evidence_integrity", "candidate_hash_mismatch", "EvidenceIntegrityError")
    assert lv["executions_recorded"] == 4
    assert status["verdict_counts"] == {}
    assert status["verdict_counts_code_version"] is None
    assert status["acceptable"] is False
    assert status["acceptance_blockers"] == ["current_verification_failed"]
    assert status["retry_allowed"] is True
    assert status["retry_blocked_reason"] is None
    assert status["next_actions"] == ["retry", "edit", "reject"]

    # GET report: the failed finalization exposes no MATCH verdict, no counts, and no "No differences observed".
    res = client.get(f"/api/runs/{run_id}/report", params={"format": "json"})
    assert res.status_code == 200, res.text
    v = json.loads(res.text)["verification"]
    assert v["outcome"] == "verification_failed"
    assert v["statement"] == ("The current verification of code version v2 (attempt 1) failed (evidence_integrity, "
                              "EvidenceIntegrityError). code version v2 is NOT verified; no verdict is reported.")
    assert (v["code_version"], v["test_cases"], v["compared"], v["all_match"]) == (None, 0, 0, False)
    assert v["verdict_counts"] == {} and v["non_match_cases"] == []
    assert [(c["case_id"], c["verdict"]) for c in v["cases"]] == [("TC-000", None), ("TC-001", None)]
    assert (v["current_attempt"]["attempt_id"], v["current_attempt"]["failed_check"]) == (
        attempt_id, "candidate_hash_mismatch")
    md = client.get(f"/api/runs/{run_id}/report", params={"format": "md"}).text
    for text in (res.text, md):
        assert "No differences observed on" not in text
        assert '"MATCH"' not in text and "MATCH: " not in text

    # Acceptance is refused (before any retry) and writes no review.
    res = client.post(f"/api/runs/{run_id}/review", json={"decision": "accept", "code_version": 2, "comment": ""})
    assert res.status_code == 422, res.text
    error = res.json()["error"]
    assert error["code"] == "verification_failed"
    assert (error["details"]["attempt_id"], error["details"]["failure_kind"]) == (attempt_id, "evidence_integrity")
    with app_db.SessionLocal() as s:
        assert s.query(ReviewRecord).filter_by(run_id=run_id).count() == 0
        assert (s.get(Run, run_id).status, s.get(Run, run_id).stage) == ("awaiting_review", "verification_failed")
    assert state_of(run_id) == before

    # POST /verify queues attempt 2 (held: the recorder captures it, nothing runs).
    res = client.post(f"/api/runs/{run_id}/verify", json={"code_version": 2})
    assert res.status_code == 202, res.text
    body = res.json()
    assert (body["code_version"], body["attempt_no"], body["status"], body["redispatched"]) == (2, 2, "queued", False)
    assert dispatched == [attempt_id, body["attempt_id"]]
    with app_db.SessionLocal() as s:
        attempts = {a.attempt_no: a for a in s.query(VerificationAttempt).filter_by(run_id=run_id)}
        assert sorted(attempts) == [1, 2]
        assert (attempts[1].id, attempts[1].status, attempts[1].failed_check) == (attempt_id, "failed",
                                                                                 "candidate_hash_mismatch")
        assert (attempts[2].id, attempts[2].status, attempts[2].kind) == (body["attempt_id"], "queued",
                                                                          "reverification")
        assert s.get(Run, run_id).status == "queued"
    assert len(engine.calls) == 5 and engine.calls[-1][:2] == ("python", "TC-001")    # attempt 2 did not execute

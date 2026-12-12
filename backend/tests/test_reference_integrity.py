"""COBOL reference integrity during verification (UNIT level: fake translator, fake test generator, fake runner
engine; no Docker, no Gemini, no host execution).

Every verification attempt checks the project's original COBOL ProjectFile against the SHA-256 recorded at upload,
copies it into the attempt's own reference snapshot, compiles that snapshot, and records the file id and hash on
the attempt (orchestrator._snapshot_reference). A missing or changed reference fails the attempt as
reference_integrity before anything is compiled: no executions, no comparisons, no acceptance.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.main import app
from app.models import ComparisonRecord, ExecutionRecord, ProjectFile, ReviewRecord, Run, VerificationAttempt
from app.schemas.test_cases import GeneratedTestCase
from app.services import orchestrator, runner_adapter

from fakes import FakeEngine, FakeTranslator

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"
STDINS = ["0999\n", "1000\n", "1001\n"]
V1 = "import sys\nprint(sys.stdin.readline().strip())\n"
V2 = "import sys\nline = sys.stdin.readline().strip()\nprint(line)\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RecordingEngine(FakeEngine):
    """FakeEngine that records the exact path and bytes it was asked to compile; `on_compile` runs during the
    compile (after the orchestrator's pre-compile check). Nothing is executed."""

    def __init__(self, on_compile=None, **kw):
        super().__init__(**kw)
        self.compiled: list[tuple[Path, bytes]] = []
        self.on_compile = on_compile

    def compile_cobol(self, source):
        self.compiled.append((Path(source), Path(source).read_bytes()))
        if self.on_compile is not None:
            self.on_compile(Path(source))
        return super().compile_cobol(source)


@pytest.fixture
def client(monkeypatch, no_host_processes):
    app_db.init_db()
    monkeypatch.setattr(orchestrator, "translate_source", FakeTranslator(V1))
    cases = [GeneratedTestCase(case_id=f"TC-{i:03d}", stdin=s, stdin_sha256=_sha(s.encode()),
                               generation_reason="boundary") for i, s in enumerate(STDINS, start=1)]
    monkeypatch.setattr(orchestrator, "generate_tests", lambda src: cases)
    with TestClient(app) as c:
        yield c


def use(monkeypatch, engine):
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: engine)
    return engine


def start_run(client) -> tuple[str, str]:
    """Upload the sample COBOL and start a run (the initial pipeline runs as the request's background task)."""
    pid = client.post("/api/projects", json={"name": "reference-integrity"}).json()["id"]
    up = client.post(f"/api/projects/{pid}/files",
                     files={"file": ("shipping_calculator.cob", SAMPLE.read_bytes(), "text/plain")},
                     data={"role": "cobol_source"})
    assert up.status_code == 201, up.text
    res = client.post("/api/runs", json={"project_id": pid, "config": {"mode": "verishift"}})
    assert res.status_code == 202, res.text
    return pid, res.json()["run_id"]


def reference_of(project_id: str) -> ProjectFile:
    with app_db.SessionLocal() as s:
        return s.query(ProjectFile).filter_by(project_id=project_id, role="cobol_source").one()


def attempts_of(run_id: str) -> list[VerificationAttempt]:
    with app_db.SessionLocal() as s:
        return s.query(VerificationAttempt).filter_by(run_id=run_id).order_by(VerificationAttempt.created_at).all()


def evidence_counts(attempt_id: str) -> tuple[int, int]:
    with app_db.SessionLocal() as s:
        return (s.query(ExecutionRecord).filter_by(verification_attempt_id=attempt_id).count(),
                s.query(ComparisonRecord).filter_by(verification_attempt_id=attempt_id).count())


def awaiting_review_run(client, monkeypatch) -> tuple[str, str, ProjectFile]:
    use(monkeypatch, RecordingEngine(expected_candidate=V1))
    pid, run_id = start_run(client)
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "awaiting_review"
    return pid, run_id, reference_of(pid)


# ---------------------------------------------------------------- success: the recorded reference is what compiles

def test_initial_and_reverification_attempts_compile_a_verified_snapshot_of_the_original_reference(client,
                                                                                               monkeypatch):
    engine_v1 = use(monkeypatch, RecordingEngine(expected_candidate=V1))
    pid, run_id = start_run(client)
    ref = reference_of(pid)
    original = SAMPLE.read_bytes()
    assert ref.sha256 == _sha(original) and Path(ref.path).read_bytes() == original

    engine_v2 = use(monkeypatch, RecordingEngine(expected_candidate=V2))
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": V2})
    assert res.status_code == 200, res.text

    initial, reverify = attempts_of(run_id)
    assert (initial.kind, initial.status, reverify.kind, reverify.status) == (
        "initial", "succeeded", "reverification", "succeeded")
    for att, engine in ((initial, engine_v1), (reverify, engine_v2)):
        # The attempt records which reference it used and the hash that was verified.
        assert (att.reference_file_id, att.reference_sha256) == (ref.id, ref.sha256)
        # It compiled exactly once, from its OWN snapshot (not the project file), holding the original bytes.
        ((compiled_path, compiled_bytes),) = engine.compiled
        assert compiled_path == Path(att.candidate_path).parent / "reference" / "shipping_calculator.cob"
        assert compiled_path != Path(ref.path)
        assert compiled_bytes == original and compiled_path.read_bytes() == original
    assert engine_v1.compiled[0][0] != engine_v2.compiled[0][0]          # one snapshot per attempt

    lv = client.get(f"/api/runs/{run_id}").json()["latest_verification"]
    assert (lv["attempt_id"], lv["reference_file_id"], lv["reference_sha256"]) == (reverify.id, ref.id, ref.sha256)
    res = client.post(f"/api/runs/{run_id}/review", json={"decision": "accept", "code_version": 2, "comment": ""})
    assert res.status_code == 201 and res.json()["status"] == "accepted", res.text


# ---------------------------------------------------------------- a changed or missing reference is refused

def _assert_refused_reference_attempt(client, run_id: str, attempt: VerificationAttempt, engine, failed_check: str):
    assert (attempt.kind, attempt.status, attempt.failure_kind, attempt.failed_check, attempt.error_class) == (
        "reverification", "failed", "reference_integrity", failed_check, "ReferenceIntegrityError")
    assert (attempt.reference_file_id, attempt.reference_sha256) == (None, None)
    assert attempt.cobol_compile_status is None
    assert engine.calls == [] and engine.compiled == []                  # nothing compiled, nothing executed
    assert evidence_counts(attempt.id) == (0, 0)                         # no executions, no comparisons

    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["code_version"], status["verification_outcome"]) == (
        "awaiting_review", 2, "verification_failed")
    assert status["verdict_counts"] == {}
    assert status["acceptable"] is False
    assert status["acceptance_blockers"] == ["reference_integrity"]
    assert (status["retry_allowed"], status["retry_blocked_reason"]) == (False, "stored_reference_corrupted")
    assert status["next_actions"] == ["reject"]                          # editing Python cannot fix the reference
    lv = status["latest_verification"]
    assert (lv["attempt_id"], lv["failure_kind"], lv["failed_check"]) == (attempt.id, "reference_integrity",
                                                                          failed_check)
    assert client.get(f"/api/runs/{run_id}/results").json()["summary"]["verdict_counts"] == {}
    report = client.get(f"/api/runs/{run_id}/report?format=json").json()
    ver = report["verification"]
    assert report["latest_code_version"] == 2
    assert (ver["outcome"], ver["compared"], ver["verdict_counts"]) == ("verification_failed", 0, {})
    assert (ver["current_attempt"]["attempt_id"], ver["current_attempt"]["failure_kind"]) == (
        attempt.id, "reference_integrity")
    assert "NOT verified" in ver["statement"] and "reference_integrity" in ver["statement"]

    res = client.post(f"/api/runs/{run_id}/review", json={"decision": "accept", "code_version": 2, "comment": ""})
    assert res.status_code == 422, res.text
    err = res.json()["error"]
    assert err["code"] == "verification_failed" and err["details"]["failure_kind"] == "reference_integrity"
    res = client.post(f"/api/runs/{run_id}/verify", json={"code_version": 2})
    assert res.status_code >= 400, res.text                              # retry is refused too
    with app_db.SessionLocal() as s:
        assert s.query(ReviewRecord).filter_by(run_id=run_id).count() == 0
        assert s.get(Run, run_id).status == "awaiting_review"


def test_a_modified_original_reference_fails_reverification_before_anything_is_compiled(client, monkeypatch):
    pid, run_id, ref = awaiting_review_run(client, monkeypatch)
    Path(ref.path).write_bytes(SAMPLE.read_bytes().replace(b"1000", b"2000"))     # same name, different program

    engine = use(monkeypatch, RecordingEngine(expected_candidate=V2))
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": V2})
    assert res.status_code == 200, res.text

    initial, reverify = attempts_of(run_id)
    assert initial.status == "succeeded" and evidence_counts(initial.id) == (6, 3)   # v1 evidence kept
    _assert_refused_reference_attempt(client, run_id, reverify, engine, "reference_hash_mismatch")
    assert reference_of(pid).sha256 == ref.sha256                         # the recorded hash is never rewritten


def test_a_missing_original_reference_fails_reverification_safely(client, monkeypatch):
    pid, run_id, ref = awaiting_review_run(client, monkeypatch)
    Path(ref.path).unlink()

    engine = use(monkeypatch, RecordingEngine(expected_candidate=V2))
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": V2})
    assert res.status_code == 200, res.text

    _, reverify = attempts_of(run_id)
    _assert_refused_reference_attempt(client, run_id, reverify, engine, "reference_missing")


def test_a_modified_reference_fails_the_initial_verification_and_the_run(client, monkeypatch):
    """Changed after upload, before the run: translation reads it (fake translator), but the initial attempt
    refuses it before compiling; the run fails with no comparisons."""
    engine = use(monkeypatch, RecordingEngine(expected_candidate=V1))
    pid = client.post("/api/projects", json={"name": "reference-integrity"}).json()["id"]
    client.post(f"/api/projects/{pid}/files",
                files={"file": ("shipping_calculator.cob", SAMPLE.read_bytes(), "text/plain")},
                data={"role": "cobol_source"})
    Path(reference_of(pid).path).write_bytes(b"       IDENTIFICATION DIVISION.\n       PROGRAM-ID. OTHER.\n")
    run_id = client.post("/api/runs", json={"project_id": pid, "config": {"mode": "verishift"}}).json()["run_id"]

    (att,) = attempts_of(run_id)
    assert (att.kind, att.status, att.failure_kind, att.failed_check) == (
        "initial", "failed", "reference_integrity", "reference_hash_mismatch")
    assert engine.calls == [] and evidence_counts(att.id) == (0, 0)
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["stage"]) == ("failed", "verifying")
    assert status["acceptable"] is False


def test_a_snapshot_changed_during_compile_is_detected_and_nothing_runs(client, monkeypatch):
    """The compiled file is the attempt's snapshot, re-checked right after the compile: a change during the compile
    window fails the attempt (retryable: the original reference itself is intact)."""
    pid, run_id, ref = awaiting_review_run(client, monkeypatch)
    engine = use(monkeypatch, RecordingEngine(expected_candidate=V2,
                                              on_compile=lambda p: p.write_bytes(b"      * tampered\n")))
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": V2})
    assert res.status_code == 200, res.text

    _, reverify = attempts_of(run_id)
    assert (reverify.status, reverify.failure_kind, reverify.failed_check) == (
        "failed", "reference_integrity", "reference_snapshot_changed")
    assert [c[0] for c in engine.calls] == ["compile"]                    # no COBOL or Python case ran
    assert evidence_counts(reverify.id) == (0, 0)
    assert Path(ref.path).read_bytes() == SAMPLE.read_bytes()             # the original is untouched
    status = client.get(f"/api/runs/{run_id}").json()
    assert status["acceptable"] is False and status["acceptance_blockers"] == ["reference_integrity"]
    assert (status["retry_allowed"], status["retry_blocked_reason"]) == (True, None)

"""Orchestrator <-> RunnerEngine integration, with a FAKE engine (no Docker, no Gemini, no host execution).

The fake engine has RunnerEngine's three methods and signatures. It hashes the real input file bytes the
orchestrator hands it (as RunnerEngine does), records every call, and returns results scripted per test.
These tests prove the orchestrator's sequencing, failure handling and persistence. They do NOT prove anything
about real containers: that is sandbox/tests/integration/.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import (
    Base, CodeVersion, ComparisonRecord, ExecutionRecord, Project, ProjectFile, Run, StageAttempt,
    TestCaseRecord, VerificationAttempt, utc_now,
)
from app.schemas.runner import RunnerResult
from app.schemas.test_cases import GeneratedTestCase
from app.services import ingest, orchestrator, runner_adapter
from app.services.comparator import ComparatorError
from app.services.runner_adapter import RunnerInfrastructureError

from fakes import FakeEngine as _FakeEngine, FakeTranslator

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"
CANDIDATE = "import sys\nprint(sys.stdin.readline().strip())\n"   # stored only; the fake engine never runs it
STDINS = ["0999\n", "1000\n", "1001\n"]


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def env(tmp_path, monkeypatch, no_host_processes):
    root = tmp_path / "artifacts"
    orig = ingest.persist_upload

    def persist(project_id, file_id, filename, data, base_dir=None):
        return orig(project_id, file_id, filename, data, base_dir=root)

    monkeypatch.setattr(orchestrator, "persist_upload", persist)

    monkeypatch.setattr(orchestrator, "translate_source", FakeTranslator(CANDIDATE))
    cases = [GeneratedTestCase(case_id=f"TC-{i:03d}", stdin=s, stdin_sha256=hashlib.sha256(s.encode()).hexdigest(),
                               generation_reason="boundary") for i, s in enumerate(STDINS, start=1)]
    monkeypatch.setattr(orchestrator, "generate_tests", lambda src: cases)

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    db = Session()
    src = tmp_path / "shipping_calculator.cob"
    src.write_bytes(SAMPLE.read_bytes())
    db.add_all([
        Project(id="proj_t", name="t", created_at=utc_now()),
        ProjectFile(id="file_t", project_id="proj_t", role="cobol_source", filename=src.name, path=str(src),
                    sha256=hashlib.sha256(src.read_bytes()).hexdigest(), size=1, created_at=utc_now()),
        Run(id="run_t", project_id="proj_t", mode="verishift", status="queued", stage="queued", created_at=utc_now()),
    ])
    db.commit()
    yield db, root, monkeypatch
    db.close()


def FakeEngine(**kw):
    """The shared fake, checking that the stored v1 candidate file is what python runs receive."""
    return _FakeEngine(expected_candidate=CANDIDATE, **kw)


def use(monkeypatch, fake):
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: fake)
    return fake


def rows(db, model):
    return db.query(model).all()


def stage_error(root):
    hits = list(root.rglob("stage_error.json"))
    assert len(hits) == 1
    return json.loads(hits[0].read_text())


# ---------------------------------------------------------------- happy path

def test_compiles_once_first_and_sends_identical_stdin_to_both(env):
    db, root, mp = env
    fake = use(mp, FakeEngine())
    assert orchestrator.execute_run("run_t", db=db) == "awaiting_review"

    assert fake.calls[0] == ("compile", "shipping_calculator.cob")
    assert [c[0] for c in fake.calls].count("compile") == 1
    runs = fake.calls[1:]
    assert [(c[0], c[1]) for c in runs] == [(impl, f"TC-{i:03d}") for i in (1, 2, 3) for impl in ("cobol", "python")]
    for i, s in enumerate(STDINS, start=1):
        cobol, python = [c for c in runs if c[1] == f"TC-{i:03d}"]
        assert cobol[2] == python[2] == s.encode() and cobol[3] is True and python[3] is True

    assert sorted(c.verdict for c in rows(db, ComparisonRecord)) == ["MATCH"] * 3
    assert all(a.status == "succeeded" for a in rows(db, StageAttempt)) and len(rows(db, StageAttempt)) == 6


def test_execution_evidence_is_the_runner_output_unchanged(env):
    db, root, mp = env
    use(mp, FakeEngine())
    orchestrator.execute_run("run_t", db=db)
    execs = rows(db, ExecutionRecord)
    assert len(execs) == 6 and {e.impl for e in execs} == {"cobol", "python"}
    cv = db.query(CodeVersion).filter_by(run_id="run_t", version=1).one()
    for e in execs:
        stored = RunnerResult.model_validate_json(Path(e.runner_json_path).read_text())
        tc = db.get(TestCaseRecord, e.test_case_id)
        assert stored.impl == e.impl and stored.case_id == tc.case_id and stored.status == e.status
        assert stored.input_sha256 == tc.input_sha256
        assert stored.image_digest == f"sha256:fake-{e.impl}"          # not a placeholder digest
        assert e.code_version_id == (cv.id if e.impl == "python" else None)
    for c in rows(db, ComparisonRecord):
        cmp = json.loads(Path(c.diff_path).read_text())
        assert cmp["verdict"] == c.verdict and {ch["name"] for ch in cmp["checks"]} >= {"input_hash", "stdout"}


def test_broken_candidate_is_never_a_match(env):
    db, root, mp = env
    use(mp, FakeEngine(script=lambda impl, i, d: ("ok", 0, "WRONG\n" if impl == "python" else d.decode())))
    assert orchestrator.execute_run("run_t", db=db) == "awaiting_review"
    assert sorted(c.verdict for c in rows(db, ComparisonRecord)) == ["MISMATCH_OUTPUT"] * 3


def test_cobol_compile_error_fails_the_initial_attempt_as_reference_invalid(env):
    """H1 policy: a COBOL reference that does not compile leaves nothing to compare against. The initial attempt
    fails (reference_invalid) before any case runs, the run fails, and no comparison is written, so nothing can
    look like a verification result."""
    db, root, mp = env
    fake = use(mp, FakeEngine(compile_status="compile_error"))
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    attempts = rows(db, VerificationAttempt)
    assert len(attempts) == 1
    att = attempts[0]
    assert (att.kind, att.status, att.failure_kind, att.failed_check, att.cobol_compile_status) == (
        "initial", "failed", "reference_invalid", "cobol_compile_error", "compile_error")
    assert [c[0] for c in fake.calls] == ["compile"]          # compiled once; no COBOL or Python case ran
    assert rows(db, ExecutionRecord) == []
    assert rows(db, ComparisonRecord) == []


# ---------------------------------------------------------------- infrastructure failures

def _assert_failed_without_comparisons(db, root, impl, case_id):
    run = db.get(Run, "run_t")
    assert (run.status, run.stage) == ("failed", "verifying") and run.ended_at is not None
    failed = [a for a in rows(db, StageAttempt) if a.status == "failed"]
    assert [(a.stage, a.error_class) for a in failed] == [("verifying", "RunnerInfrastructureError")]
    assert "comparing" not in {a.stage for a in rows(db, StageAttempt)}
    assert rows(db, ComparisonRecord) == []
    err = stage_error(root)
    assert (err["stage"], err["error_class"], err["impl"], err["case_id"]) == \
        ("verifying", "RunnerInfrastructureError", impl, case_id)
    assert err["detail"]


def test_compile_infra_error_fails_before_any_case_runs(env):
    db, root, mp = env
    fake = use(mp, FakeEngine(compile_status="infra_error"))
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert [c[0] for c in fake.calls] == ["compile"]
    assert rows(db, ExecutionRecord) == []
    _assert_failed_without_comparisons(db, root, "cobol", None)


def test_cobol_infra_error_stops_immediately_and_keeps_the_evidence(env):
    db, root, mp = env
    fake = use(mp, FakeEngine(script=lambda impl, i, d: ("infra_error", None, "") if impl == "cobol"
                              else ("ok", 0, d.decode())))
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert [c[0] for c in fake.calls] == ["compile", "cobol"]            # python never started
    (e,) = rows(db, ExecutionRecord)
    assert (e.impl, e.status) == ("cobol", "infra_error")
    assert RunnerResult.model_validate_json(Path(e.runner_json_path).read_text()).status == "infra_error"
    _assert_failed_without_comparisons(db, root, "cobol", "TC-001")


def test_python_infra_error_mid_run_stops_and_writes_no_comparison_at_all(env):
    db, root, mp = env
    fake = use(mp, FakeEngine(script=lambda impl, i, d: ("infra_error", None, "") if (impl, i) == ("python", 1)
                              else ("ok", 0, d.decode())))
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert [(c[0], c[1]) for c in fake.calls[1:]] == [
        ("cobol", "TC-001"), ("python", "TC-001"), ("cobol", "TC-002"), ("python", "TC-002")]
    assert sorted((e.impl, e.status) for e in rows(db, ExecutionRecord)) == [
        ("cobol", "ok"), ("cobol", "ok"), ("python", "infra_error"), ("python", "ok")]
    _assert_failed_without_comparisons(db, root, "python", "TC-002")   # TC-001 matched but is NOT compared


def test_runner_that_cannot_load_fails_the_run(env):
    db, root, mp = env

    def factory(workdir):
        raise RunnerInfrastructureError("cannot load the runner (sandbox/runner/run_case.py)", detail="ImportError")
    mp.setattr(runner_adapter, "engine_factory", factory)
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert rows(db, ExecutionRecord) == [] and rows(db, ComparisonRecord) == []
    assert stage_error(root)["error_class"] == "RunnerInfrastructureError"


# ---------------------------------------------------------------- other pipeline faults

def test_input_hash_mismatch_is_a_pipeline_fault_not_a_verdict(env):
    db, root, mp = env
    use(mp, FakeEngine(wrong_hash_for=("python", "TC-002")))
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert rows(db, ComparisonRecord) == []
    assert stage_error(root)["error_class"] == "InputIntegrityError"


def test_no_test_cases_fails_without_compiling(env):
    db, root, mp = env
    mp.setattr(orchestrator, "generate_tests", lambda src: [])
    fake = use(mp, FakeEngine())
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert fake.calls == [] and stage_error(root)["error_class"] == "NoTestCasesError"
    assert db.get(Run, "run_t").stage == "generating_cases"        # fails where the problem is (step 4.4)


def test_comparator_refusal_fails_the_run_and_writes_no_partial_comparisons(env, monkeypatch):
    db, root, mp = env
    use(mp, FakeEngine())
    real = orchestrator.compare
    seen = []

    def flaky(c, p):
        seen.append(c.case_id)
        if len(seen) == 2:
            raise ComparatorError("stdout does not match stdout_sha256")
        return real(c, p)

    monkeypatch.setattr(orchestrator, "compare", flaky)
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert db.get(Run, "run_t").stage == "comparing"
    assert rows(db, ComparisonRecord) == []                       # TC-001 compared fine, but nothing written
    assert stage_error(root)["error_class"] == "ComparatorError"


# ---------------------------------------------------------------- test generation faults (step 4.4)

def test_generator_exception_fails_at_generating_cases_with_its_message(env):
    db, root, mp = env

    def broken(src):
        raise ValueError("Cannot safely interpret ACCEPT statement at line 9")
    mp.setattr(orchestrator, "generate_tests", broken)
    fake = use(mp, FakeEngine())
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    run = db.get(Run, "run_t")
    assert run.stage == "generating_cases" and fake.calls == []
    assert [(a.stage, a.error_class) for a in rows(db, StageAttempt) if a.status == "failed"] == \
        [("generating_cases", "ValueError")]
    err = stage_error(root)
    assert (err["stage"], err["message"]) == ("generating_cases", "Cannot safely interpret ACCEPT statement at line 9")
    assert rows(db, TestCaseRecord) == [] and rows(db, ComparisonRecord) == []


def test_real_generator_on_payroll_fails_at_generating_cases_with_the_cause(env):
    """samples/payroll.cob is the only decimal sample; the real (Member 2) generator cannot derive inputs from it.
    The run must say so, not fail later with an unexplained NoTestCasesError."""
    db, root, mp = env
    from app.services.test_generator import generate_tests as real_generator
    mp.setattr(orchestrator, "generate_tests", real_generator)
    src = Path(db.get(ProjectFile, "file_t").path)
    src.write_bytes((SAMPLE.parent / "payroll.cob").read_bytes())
    fake = use(mp, FakeEngine())
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert db.get(Run, "run_t").stage == "generating_cases" and fake.calls == []
    err = stage_error(root)
    assert err["error_class"] == "ValueError" and "ACCEPT" in err["message"]

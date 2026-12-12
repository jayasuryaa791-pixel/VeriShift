"""M2: a run must never stay 'queued'/'running' forever (FAKE engine and translator; no Docker, no Gemini).

1. An exception that escapes the stage-specific handling leaves the run failed, with a failed StageAttempt and a
   stage_error.json detail (orchestrator.execute_run -> _fail_unexpected).
2. At startup, runs still queued/running (interrupted by a shutdown) are marked failed (recover_interrupted_runs,
   called from the app lifespan).
3. Terminal runs are never overwritten by either path.
4. Privacy: an unexpected failure never puts the original exception chain, or unredacted/uncapped text, into the
   logs, stage_error.json, the API, or the exception the background task hands to the ASGI server.
(The one-server-process lock that makes startup recovery safe is tested in test_instance_lock.py.)
"""
from __future__ import annotations

import hashlib
import json
import logging
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker

from app import db as app_db
from app.api import routes
from app.config import settings
from app.main import app
from app.models import Base, ComparisonRecord, Project, ProjectFile, Run, StageAttempt, TestCaseRecord, utc_now
from app.models import ExecutionRecord, ReviewRecord, VerificationAttempt
from app.schemas.runner import RunnerResult
from app.schemas.test_cases import GeneratedTestCase
from app.main import StartupRecoveryError
from app.services import ingest, orchestrator, runner_adapter, translator

from fakes import FakeEngine, FakeTranslator
# The runnable awaiting-review seed and the evidence snapshot used by the H1 integrity tests (reused, not copied).
from test_candidate_integrity import seed_awaiting_review_with_inputs, state_of

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"
CANDIDATE = "import sys\nprint(sys.stdin.readline().strip())\n"   # stored only; never executed
STDINS = ["0999\n", "1000\n", "1001\n"]
TERMINAL = ["failed", "awaiting_review", "accepted", "accepted_with_mismatches", "rejected"]


# ---------------------------------------------------------------- orchestrator fixture (isolated in-memory DB)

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
    fake = FakeEngine(expected_candidate=CANDIDATE)
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: fake)

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)()
    src = tmp_path / "shipping_calculator.cob"
    src.write_bytes(SAMPLE.read_bytes())
    db.add_all([
        Project(id="proj_t", name="t", created_at=utc_now()),
        ProjectFile(id="file_t", project_id="proj_t", role="cobol_source", filename=src.name, path=str(src),
                    sha256=hashlib.sha256(src.read_bytes()).hexdigest(), size=1, created_at=utc_now()),
        Run(id="run_t", project_id="proj_t", mode="verishift", status="queued", stage="queued", created_at=utc_now()),
    ])
    db.commit()
    yield db, root, monkeypatch, fake, persist
    db.close()


def stage_error(root):
    (hit,) = list(root.rglob("stage_error.json"))
    return json.loads(hit.read_text())


def failed_attempts(db, run_id="run_t"):
    return [(a.stage, a.error_class) for a in db.query(StageAttempt).filter_by(run_id=run_id, status="failed")]


def assert_failed(db, root, stage, error_class, message_part):
    run = db.get(Run, "run_t")
    db.refresh(run)
    assert (run.status, run.stage) == ("failed", stage)
    assert run.ended_at is not None
    assert failed_attempts(db) == [(stage, error_class)]
    err = stage_error(root)
    assert (err["stage"], err["error_class"]) == (stage, error_class)
    assert message_part in err["message"]
    assert db.query(ComparisonRecord).count() == 0


# ---------------------------------------------------------------- 1. unexpected exceptions during execution

def test_exception_while_persisting_test_case_inputs_fails_the_run(env):
    db, root, mp, fake, persist = env

    def persist_failing_inputs(project_id, file_id, filename, data, base_dir=None):
        if filename.endswith(".stdin"):
            raise OSError("disk full (simulated)")
        return persist(project_id, file_id, filename, data, base_dir)

    mp.setattr(orchestrator, "persist_upload", persist_failing_inputs)
    assert orchestrator.execute_run("run_t", db=db) == "failed"        # returned, not raised
    assert_failed(db, root, "generating_cases", "OSError", "disk full")
    assert db.query(TestCaseRecord).count() == 0                       # the failing stage's partial work is rolled back
    assert fake.calls == []                                             # nothing was executed


def test_unexpected_exception_before_the_first_stage_fails_the_run(env):
    db, root, mp, fake, _ = env

    def boom(session, project_id):
        raise RuntimeError("unexpected failure loading the source")

    mp.setattr(orchestrator, "_load_cobol_source", boom)
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert_failed(db, root, "queued", "RuntimeError", "unexpected failure loading the source")
    assert fake.calls == []


def test_exception_inside_stage_failure_handling_still_fails_the_run(env):
    db, root, mp, fake, _ = env
    mp.setattr(orchestrator, "translate_source", lambda src, record=None: (_ for _ in ()).throw(
        RuntimeError("translator failed")))
    real_record = orchestrator._record_stage_error
    calls = []

    def record_once_failing(run, stage_name, exc, **kw):     # **kw: the unexpected-failure path passes message=
        calls.append(type(exc).__name__)
        if len(calls) == 1:                      # the translating stage's own error handling breaks
            raise RuntimeError("cannot write the stage detail")
        return real_record(run, stage_name, exc, **kw)

    mp.setattr(orchestrator, "_record_stage_error", record_once_failing)
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    assert_failed(db, root, "translating", "RuntimeError", "cannot write the stage detail")
    assert fake.calls == []


def test_exception_in_the_final_commit_fails_the_run_and_hides_nothing(env):
    """Comparisons were written, but the run never reached awaiting_review: it is failed, so it cannot be accepted."""
    db, root, mp, fake, _ = env
    real_commit = db.commit
    state = {"armed": False}

    def commit():
        if state["armed"] and db.get(Run, "run_t").status == "awaiting_review":
            raise RuntimeError("database write failed (simulated)")
        return real_commit()

    mp.setattr(db, "commit", commit)
    real_compare = orchestrator.compare

    def compare_then_arm(c, p):
        state["armed"] = True
        return real_compare(c, p)

    mp.setattr(orchestrator, "compare", compare_then_arm)
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    run = db.get(Run, "run_t")
    db.refresh(run)
    assert (run.status, run.stage) == ("failed", "comparing")
    assert failed_attempts(db) == [("comparing", "RuntimeError")]
    assert "database write failed" in stage_error(root)["message"]


# ---------------------------------------------------------------- 3. terminal runs are never overwritten (execution)

def test_failure_handler_never_overwrites_a_run_that_became_terminal(env):
    db, root, mp, fake, _ = env

    def finish_elsewhere_then_fail(session, project_id):
        session.execute(update(Run).where(Run.id == "run_t").values(status="awaiting_review", stage="awaiting_review"))
        session.commit()
        raise RuntimeError("late failure")

    mp.setattr(orchestrator, "_load_cobol_source", finish_elsewhere_then_fail)
    assert orchestrator.execute_run("run_t", db=db) == "awaiting_review"
    run = db.get(Run, "run_t")
    db.refresh(run)
    assert (run.status, run.stage) == ("awaiting_review", "awaiting_review")
    assert failed_attempts(db) == []
    assert list(root.rglob("stage_error.json")) == []


@pytest.mark.parametrize("status", TERMINAL + ["running"])
def test_execute_run_does_not_restart_a_run_that_is_not_queued(env, status):
    db, root, mp, fake, _ = env
    db.execute(update(Run).where(Run.id == "run_t").values(status=status, stage="verifying"))
    db.commit()
    assert orchestrator.execute_run("run_t", db=db) == status
    run = db.get(Run, "run_t")
    db.refresh(run)
    assert (run.status, run.stage) == (status, "verifying")
    assert fake.calls == [] and db.query(StageAttempt).count() == 0


# ---------------------------------------------------------------- 2 + 3. startup recovery (the app lifespan, shared test DB)

FIXED_END = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


@pytest.fixture
def seeded_runs():
    app_db.init_db()
    tag = uuid.uuid4().hex[:8]
    pid = f"proj_rec_{tag}"
    specs = {
        "queued": ("queued", None),
        "running": ("verifying", None),
        **{s: ("awaiting_review" if s != "failed" else "translating", FIXED_END) for s in TERMINAL},
    }
    ids = {}
    with app_db.SessionLocal() as s:
        s.add(Project(id=pid, name="recovery", created_at=utc_now()))
        for status, (stage, ended) in specs.items():
            rid = f"run_rec_{status}_{tag}"
            ids[status] = rid
            s.add(Run(id=rid, project_id=pid, mode="verishift", status=status, stage=stage, created_at=utc_now(),
                      started_at=utc_now() if status != "queued" else None, ended_at=ended))
        s.commit()
    return ids


def snapshot_exists(rid):
    with app_db.SessionLocal() as s:
        return s.get(Run, rid) is not None


def snapshot(rid):
    with app_db.SessionLocal() as s:
        r = s.get(Run, rid)
        attempts = [(a.stage, a.status, a.error_class) for a in s.query(StageAttempt).filter_by(run_id=rid)]
        return r.status, r.stage, r.ended_at, attempts


def test_startup_marks_interrupted_runs_failed_with_details(seeded_runs):
    with TestClient(app) as client:          # `with` runs the lifespan
        for prior, stage in (("queued", "queued"), ("running", "verifying")):
            rid = seeded_runs[prior]
            status, run_stage, ended, attempts = snapshot(rid)
            assert (status, run_stage) == ("failed", stage)
            assert ended is not None
            assert attempts == [(stage, "failed", "RunInterruptedError")]
            body = client.get(f"/api/runs/{rid}").json()
            assert (body["status"], body["verification_outcome"]) == ("failed", "failed")
            (err,) = body["errors"]
            assert err["code"] == "RunInterruptedError"
            message = err["details"]["message"]
            assert "Start a new run" in message
            if prior == "queued":
                assert "before this run started" in message and "no stages ran" in message
            else:
                assert "while this run was running (stage 'verifying')" in message
            res = client.post(f"/api/runs/{rid}/review", json={"decision": "accept", "code_version": 1})
            assert res.status_code in (404, 422)          # never acceptable


def test_startup_leaves_terminal_runs_unchanged(seeded_runs):
    before = {s: snapshot(seeded_runs[s]) for s in TERMINAL}
    with TestClient(app):
        pass
    after = {s: snapshot(seeded_runs[s]) for s in TERMINAL}
    assert after == before
    for s in TERMINAL:
        status, _, ended, attempts = after[s]
        assert status == s and ended.replace(tzinfo=timezone.utc) == FIXED_END and attempts == []


def test_recovery_is_idempotent(seeded_runs):
    first = orchestrator.recover_interrupted_runs()
    assert {seeded_runs["queued"], seeded_runs["running"]} <= set(first)
    snap = snapshot(seeded_runs["running"])
    second = orchestrator.recover_interrupted_runs()
    assert seeded_runs["queued"] not in second and seeded_runs["running"] not in second
    assert snapshot(seeded_runs["running"]) == snap          # no second attempt row, no change


def test_a_recovery_error_prevents_startup(monkeypatch, caplog):
    """Changed by the approved M2 revision: a server that could not recover would leave runs active forever, so it
    must not start. (Lock release on this path: test_instance_lock.py.)"""
    monkeypatch.setattr(orchestrator, "recover_interrupted_runs",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db unavailable")))
    with pytest.raises(StartupRecoveryError):
        with TestClient(app):
            pass
    assert "Startup recovery of interrupted runs failed" in caplog.text and "db unavailable" in caplog.text


def test_a_run_queued_while_the_server_is_up_is_never_failed_for_waiting(seeded_runs):
    """Recovery runs once, before the first request; there is no age rule and no periodic sweep."""
    run_id = f"run_wait_{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(app):
            with app_db.SessionLocal() as s:
                s.add(Run(id=run_id, project_id=s.get(Run, seeded_runs["queued"]).project_id,
                          status="queued", stage="queued", created_at=datetime(2020, 1, 1, tzinfo=timezone.utc)))
                s.commit()
            assert snapshot(run_id)[:2] == ("queued", "queued")
        assert snapshot(run_id)[:2] == ("queued", "queued")     # still queued after a normal shutdown
    finally:
        # This run is deliberately left queued; remove it so a later test's startup recovery does not find it in
        # the shared test database. (It has no related rows: it never started.)
        with app_db.SessionLocal() as s:
            s.query(Run).filter(Run.id == run_id).delete()
            s.commit()
    assert snapshot_exists(run_id) is False


# ---------------------------------------------------------------- 4. privacy of unexpected failures

CANARY = "AIzaPRIVACYcanary-not-a-real-key-0123456789"   # shaped like a Gemini key; never a real one
CANARY_PART = "PRIVACYcanary"


class FakeSDKError(Exception):
    """Shaped like google.genai.errors.APIError; its message echoes the key (the risk being tested)."""

    def __init__(self, message):
        super().__init__(message)
        self.code = 401


class FakeGenaiClient:
    def __init__(self, api_key=None, http_options=None, **kw):
        self.models = self

    def generate_content(self, **kw):
        raise FakeSDKError(f"API key not valid. Please pass a valid API key. key={CANARY}")


def leaked(text: str) -> bool:
    # A boolean, never `assert CANARY not in text`: a failing assertion must not print the text.
    return CANARY in text or CANARY_PART in text


def chain_of(exc: BaseException) -> list[BaseException]:
    seen, out, cur = set(), [], exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur)); out.append(cur)
        cur = cur.__cause__ or cur.__context__
    return out


@pytest.fixture
def api_run(monkeypatch, no_host_processes):
    """The real API, real background task, real translator code with a fake genai client whose error echoes the
    configured key, and a stage-detail writer that breaks once so the chain reaches _fail_unexpected."""
    monkeypatch.setenv("GEMINI_API_KEY", CANARY)
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setattr(translator.genai, "Client", FakeGenaiClient)
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: FakeEngine())
    real_record = orchestrator._record_stage_error
    state = {"calls": 0}

    def record_once_failing(run, stage_name, exc, **kw):
        state["calls"] += 1
        if state["calls"] == 1:              # the translating stage's own handler breaks while handling the error
            raise RuntimeError("cannot write the stage detail")
        return real_record(run, stage_name, exc, **kw)

    def start(client, extra=None):
        # Patched only now, after the app started: startup recovery (which also marks runs failed) must not
        # consume or trip these fakes.
        monkeypatch.setattr(orchestrator, "_record_stage_error", record_once_failing)
        for name, fake in (extra or {}).items():
            monkeypatch.setattr(orchestrator, name, fake)
        pid = client.post("/api/projects", json={"name": "privacy"}).json()["id"]
        client.post(f"/api/projects/{pid}/files",
                    files={"file": ("shipping_calculator.cob", SAMPLE.read_bytes(), "text/plain")},
                    data={"role": "cobol_source"})
        return client.post("/api/runs", json={"project_id": pid, "config": {"mode": "verishift"}})
    return start


def test_a_chained_sdk_error_never_leaks_through_the_background_task(api_run, caplog, capsys):
    caplog.set_level(logging.DEBUG)                          # every logger, every level
    with TestClient(app) as client:
        res = api_run(client)                                # BackgroundTasks run inside this call
        run_id = res.json()["run_id"]
        status = client.get(f"/api/runs/{run_id}").json()
        assert (status["status"], status["stage"]) == ("failed", "translating")
        (err,) = status["errors"]
        assert err["code"] == "RuntimeError" and err["details"]["message"] == "cannot write the stage detail"
        views = [client.get(u).text for u in (f"/api/runs/{run_id}", f"/api/runs/{run_id}/report?format=json",
                                              f"/api/runs/{run_id}/report?format=md")]
    (detail_file,) = [p for p in Path(settings.artifacts_dir).rglob("stage_error.json") if run_id in p.parts]
    out, errout = capsys.readouterr()
    for name, text in (("logs", caplog.text), ("stdout", out), ("stderr", errout),
                       ("stage_error.json", detail_file.read_text(encoding="utf-8")), ("API", "\n".join(views))):
        assert not leaked(text), f"the SDK error text leaked into {name}"
    chain_noted = "chained exceptions omitted: TranslationError <- FakeSDKError" in caplog.text
    assert chain_noted, "the sanitised log line for the unexpected failure is missing"   # the chain WAS there


def test_an_unrecordable_failure_reaches_the_asgi_server_without_the_original_chain(api_run, monkeypatch, caplog):
    """Recording the failure also fails (database down). The background task then raises; that exception is what
    Starlette/uvicorn log. It must carry neither __cause__ nor __context__ back to the sensitive errors."""
    caplog.set_level(logging.DEBUG)

    def db_down(*a, **k):
        raise RuntimeError(f"database unavailable while saving {CANARY}")   # the secondary error leaks too

    with TestClient(app) as client:
        with pytest.raises(orchestrator.RunExecutionError) as info:
            api_run(client, {"_mark_failed_if_active": db_down})   # TestClient re-raises the task's exception
        monkeypatch.undo()                                   # restore before the lifespan shutdown
    exc = info.value
    assert exc.__cause__ is None and exc.__context__ is None
    assert chain_of(exc) == [exc]
    assert "could not be recorded" in str(exc)
    # What the ASGI server prints: the full formatted chain, through the logging module, like uvicorn does.
    printed = "".join(traceback.format_exception(exc))
    logging.getLogger("uvicorn.error").error("Exception in ASGI application", exc_info=exc)
    assert not leaked(printed), "the original error leaked into the ASGI traceback"
    assert not leaked(caplog.text), "the original error leaked into the logs"
    logged = "could not record the unexpected failure" in caplog.text and "[REDACTED]" in caplog.text
    assert logged, "the sanitised secondary log line is missing"


def test_safe_traceback_omits_the_chain_and_redacts_the_configured_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", CANARY)
    try:
        try:
            raise FakeSDKError(f"echo {CANARY}")
        except FakeSDKError as sdk:
            raise translator.TranslationError("Gemini translation request failed") from sdk
    except translator.TranslationError:
        try:
            raise RuntimeError(f"handler broke; key was {CANARY}")
        except RuntimeError as exc:
            text = orchestrator.safe_traceback(exc)
    assert not leaked(text)
    assert "RuntimeError: handler broke; key was [REDACTED]" in text
    assert text.endswith("(chained exceptions omitted: TranslationError <- FakeSDKError)")
    assert "Gemini translation request failed" not in text  # not even the chained exceptions' own messages


@pytest.mark.parametrize("message, expected", [
    ("GET /v1/models?key=abc123secretvalue&alt=json", "GET /v1/models?key=[REDACTED]&alt=json"),
    ("Authorization: Bearer ya29.tok-en_value", "Authorization: Bearer [REDACTED]"),
    ('{"api_key": "s3cr3t-value"}', '{"api_key": "[REDACTED]"}'),
    ("found AIzaSyA1234567890abcdefghijklmnopqrs in output", "found [REDACTED] in output"),
    ("password=hunter2!", "password=[REDACTED]"),
])
def test_known_secret_patterns_are_redacted_without_a_configured_key(monkeypatch, message, expected):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert orchestrator.safe_error_text(RuntimeError(message)) == expected


def test_messages_are_capped_and_redacted_before_truncation(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", CANARY)
    limit = orchestrator.MAX_ERROR_MESSAGE_CHARS
    capped = orchestrator.safe_error_text(RuntimeError("x" * 10_000))
    assert capped == "x" * limit + "…[truncated]"
    straddling = orchestrator.safe_error_text(RuntimeError("y" * (limit - 10) + CANARY + "z" * 50))
    assert not leaked(straddling) and straddling.startswith("y" * (limit - 10) + "[REDACTED]")


def test_the_stored_message_of_an_unexpected_failure_is_capped_and_redacted(env, monkeypatch):
    db, root, mp, fake, _ = env
    monkeypatch.setenv("GEMINI_API_KEY", CANARY)

    def boom(session, project_id):
        raise RuntimeError(f"leaking {CANARY} " + "x" * 10_000)

    mp.setattr(orchestrator, "_load_cobol_source", boom)
    assert orchestrator.execute_run("run_t", db=db) == "failed"
    err = stage_error(root)
    assert not leaked(json.dumps(err))
    assert err["message"].startswith("leaking [REDACTED] x") and err["message"].endswith("…[truncated]")
    assert len(err["message"]) == orchestrator.MAX_ERROR_MESSAGE_CHARS + len("…[truncated]")


# ---------------------------------------------------------------- 5. startup recovery of an interrupted re-verification

class ProcessDied(BaseException):
    """Simulates the server process dying. A BaseException, not an Exception: no orchestrator handler catches it, so
    nothing records a failure and the run and attempt stay active, as after a real crash or shutdown."""


class DyingEngine(FakeEngine):
    """FakeEngine whose process 'dies' when the TC-001 Python execution starts: by then the COBOL and Python rows of
    TC-000 and the COBOL row of TC-001 are committed. Nothing is executed."""

    def __init__(self):
        super().__init__()
        self.died: list[str] = []

    def run_python_case(self, code_file, code_version, input_file, run_id, case_id, *, stdin=False):
        if case_id == "TC-001":
            self.died.append(case_id)
            raise ProcessDied(case_id)
        return super().run_python_case(code_file, code_version, input_file, run_id, case_id, stdin=stdin)


def _file_hashes(run_id):
    """SHA-256 of the stored COBOL source and of every stored test-case input file of the run."""
    with app_db.SessionLocal() as s:
        run = s.get(Run, run_id)
        paths = [f.path for f in s.query(ProjectFile).filter_by(project_id=run.project_id, role="cobol_source")]
        paths += [tc.input_path for tc in s.query(TestCaseRecord).filter_by(run_id=run_id)]
    return {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}


def _end_active_state(run_id):
    """Test cleanup: leave THIS run with no active (queued/running) attempt or run status, so a later test's startup
    recovery never finds it in the shared test database. Its rows cannot simply be deleted: the database refuses to
    delete a finished attempt's execution evidence. Conditional updates, scoped to this run only."""
    now = utc_now()
    with app_db.SessionLocal() as s:
        s.execute(update(VerificationAttempt)
                  .where(VerificationAttempt.run_id == run_id, VerificationAttempt.status.in_(("queued", "running")))
                  .values(status="interrupted", failure_kind="interrupted", ended_at=now))
        s.execute(update(Run)
                  .where(Run.id == run_id, Run.status.in_(("queued", "running")))
                  .values(status="awaiting_review", stage="verification_interrupted", ended_at=now))
        s.commit()


def test_an_interrupted_running_reverification_is_recovered_as_interrupted_and_is_retryable(monkeypatch,
                                                                                          no_host_processes,
                                                                                          request):
    app_db.init_db()
    with TestClient(app) as client:          # startup recovery runs here, before the run exists
        # v1 awaiting review (runnable seed); PUT v2 with the background task held, so its attempt stays queued.
        run_id = seed_awaiting_review_with_inputs()
        request.addfinalizer(lambda: _end_active_state(run_id))      # runs after the test, pass or fail
        real_task = routes._verify_in_background
        dispatched: list[str] = []
        monkeypatch.setattr(routes, "_verify_in_background", lambda attempt_id: dispatched.append(attempt_id))
        v2_source = b"print(2)\n"
        res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": v2_source.decode()})
        assert res.status_code == 200, res.text
        assert res.json() == {"version": 2, "verification_run_status": "queued"}
        (attempt_id,) = dispatched

        before = state_of(run_id)
        files_before = _file_hashes(run_id)
        assert len(files_before) == 3                                   # the COBOL source and two inputs
        v2_id, _, v2_path, v2_sha = before["versions"][2]
        assert hashlib.sha256(Path(v2_path).read_bytes()).hexdigest() == v2_sha == hashlib.sha256(v2_source).hexdigest()
        inputs = {case_id: sha for _, case_id, _, sha in before["test_cases"]}

        # The fake engine (installed through engine_factory, so no real engine can be reached) dies once.
        engine = DyingEngine()
        monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: engine)

        # The background task the PUT registered, run for real; the "process death" escapes it, as it would escape
        # the request's background task.
        with pytest.raises(ProcessDied):
            real_task(attempt_id)
        assert engine.died == ["TC-001"]
        assert [(c[0], c[1]) if c[0] != "compile" else ("compile",) for c in engine.calls] == [
            ("compile",), ("cobol", "TC-000"), ("python", "TC-000"), ("cobol", "TC-001")]

        # Left behind exactly as by a dead process: run and attempt still active, nothing recorded as a failure.
        with app_db.SessionLocal() as s:
            att = s.get(VerificationAttempt, attempt_id)
            assert (att.status, att.failure_kind, att.error_class, att.ended_at) == ("running", None, None, None)
            run = s.get(Run, run_id)
            assert (run.status, run.stage) == ("running", "verifying")

        # Startup recovery.
        recovered = orchestrator.recover_interrupted_runs()
        assert run_id in recovered

        with app_db.SessionLocal() as s:
            att = s.get(VerificationAttempt, attempt_id)
            assert (att.status, att.failure_kind, att.failed_check, att.error_class) == (
                "interrupted", "interrupted", None, "RunInterruptedError")
            assert (att.kind, att.attempt_no, att.code_version_id) == ("reverification", 1, v2_id)
            assert att.code_sha256 == v2_sha and att.cobol_compile_status == "ok"
            assert att.ended_at is not None
            candidate_path, error_path = Path(att.candidate_path), att.error_path

            run = s.get(Run, run_id)
            assert (run.status, run.stage) == ("awaiting_review", "verification_interrupted")
            assert run.ended_at is not None
            # Re-verification recovery adds no run-level failure record.
            assert s.query(StageAttempt).filter_by(run_id=run_id).count() == 0

            # The three executions committed before the process died are kept; nothing was compared.
            execs = s.query(ExecutionRecord).filter_by(verification_attempt_id=attempt_id).all()
            by_key = {(s.get(TestCaseRecord, e.test_case_id).case_id, e.impl): e for e in execs}
            assert sorted(by_key) == [("TC-000", "cobol"), ("TC-000", "python"), ("TC-001", "cobol")]
            runner_jsons = {}
            for (case_id, impl), e in by_key.items():
                assert e.status == "ok"
                assert e.code_version_id == (v2_id if impl == "python" else None)
                runner_jsons[(case_id, impl)] = Path(e.runner_json_path)
            assert s.query(ComparisonRecord).filter_by(verification_attempt_id=attempt_id).count() == 0

        for (case_id, impl), path in runner_jsons.items():
            stored = RunnerResult.model_validate_json(path.read_text(encoding="utf-8"))
            assert (stored.impl, stored.case_id, stored.status) == (impl, case_id, "ok")
            assert stored.code_version == (2 if impl == "python" else None)
            assert stored.input_sha256 == inputs[case_id]

        # The attempt's own folder keeps its snapshot (still v2's bytes) and manifest, plus the recovery detail.
        attempt_dir = candidate_path.parent
        assert attempt_dir.name == attempt_id and Path(error_path).parent == attempt_dir
        for name in ("attempt.json", "candidate.py", "stage_error.json"):
            assert (attempt_dir / name).is_file(), name
        manifest = json.loads((attempt_dir / "attempt.json").read_text(encoding="utf-8"))
        assert (manifest["attempt_id"], manifest["code_sha256"], manifest["code_version"]) == (attempt_id, v2_sha, 2)
        assert candidate_path.read_bytes() == v2_source
        err = json.loads(Path(error_path).read_text(encoding="utf-8"))
        assert (err["error_class"], err["stage"]) == ("RunInterruptedError", "verifying")
        assert (err["failure_kind"], err["attempt_id"]) == ("interrupted", attempt_id)
        assert err["message"] == ("The server stopped while code version 2 was being re-verified (attempt 1, "
                                  "running); no result was recorded. Retry the verification.")

        # v1 evidence, the cases, the version rows, the stored v2 source, the COBOL source and the inputs: unchanged.
        assert state_of(run_id) == before
        assert Path(v2_path).read_bytes() == v2_source
        assert _file_hashes(run_id) == files_before

        # GET /runs: the interrupted v2 attempt, no verdicts, a retry is offered.
        status = client.get(f"/api/runs/{run_id}").json()
        assert (status["status"], status["code_version"], status["verification_outcome"]) == (
            "awaiting_review", 2, "verification_failed")
        lv = status["latest_verification"]
        assert (lv["attempt_id"], lv["code_version"], lv["kind"], lv["status"]) == (
            attempt_id, 2, "reverification", "interrupted")
        assert (lv["failure_kind"], lv["failed_check"], lv["error_class"]) == (
            "interrupted", None, "RunInterruptedError")
        assert lv["failed_stage"] == "verifying" and "Retry the verification" in lv["message"]
        assert lv["executions_recorded"] == 3
        assert status["verdict_counts"] == {}
        assert status["verdict_counts_code_version"] is None
        assert status["acceptable"] is False
        assert status["acceptance_blockers"] == ["current_verification_interrupted"]
        assert status["retry_allowed"] is True
        assert status["retry_blocked_reason"] is None
        assert status["next_actions"] == ["retry", "edit", "reject"]
        assert any(e["code"] == "RunInterruptedError" and e["details"]["attempt_id"] == attempt_id
                   for e in status["errors"])

        # Acceptance is refused (before any retry) and writes no review.
        res = client.post(f"/api/runs/{run_id}/review",
                          json={"decision": "accept", "code_version": 2, "comment": ""})
        assert res.status_code == 422, res.text
        error = res.json()["error"]
        assert error["code"] == "verification_failed"
        assert (error["details"]["attempt_id"], error["details"]["failure_kind"]) == (attempt_id, "interrupted")
        with app_db.SessionLocal() as s:
            assert s.query(ReviewRecord).filter_by(run_id=run_id).count() == 0
            run = s.get(Run, run_id)
            assert (run.status, run.stage) == ("awaiting_review", "verification_interrupted")
        assert state_of(run_id) == before

        # POST /verify queues attempt 2 (held: the recorder captures it, nothing runs).
        res = client.post(f"/api/runs/{run_id}/verify", json={"code_version": 2})
        assert res.status_code == 202, res.text
        body = res.json()
        assert (body["code_version"], body["attempt_no"], body["status"], body["redispatched"]) == (
            2, 2, "queued", False)
        assert dispatched == [attempt_id, body["attempt_id"]]
        with app_db.SessionLocal() as s:
            attempts = {a.attempt_no: a for a in s.query(VerificationAttempt).filter_by(run_id=run_id)}
            assert sorted(attempts) == [1, 2]
            assert (attempts[1].id, attempts[1].status) == (attempt_id, "interrupted")
            assert (attempts[2].id, attempts[2].status, attempts[2].kind) == (body["attempt_id"], "queued",
                                                                              "reverification")
            assert s.get(Run, run_id).status == "queued"
        assert len(engine.calls) == 4                                   # attempt 2 did not execute

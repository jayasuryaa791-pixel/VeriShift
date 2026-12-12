"""H2: run-state transitions. FAKE translator, generator and runner engine; no Gemini, no Docker, no host execution.

Allowed:  queued -> running -> awaiting_review | failed            (orchestrator, conditional updates)
          awaiting_review -> awaiting_review (PUT /code adds vN)
          awaiting_review -> accepted | accepted_with_mismatches   (latest version, verification complete)
          awaiting_review | failed -> rejected
Terminal: accepted, accepted_with_mismatches, rejected (and failed, apart from a reject).

Concurrency tests call the route functions directly, each with its own session, from threads; one side is held
INSIDE its locked transaction by a patched function, to prove the other side waits for the SQLite write lock and
then sees the committed result.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, OperationalError

from app import db as app_db
from app.api import routes
from app.main import app
from app.models import CodeVersion, ComparisonRecord, Project, ProjectFile, ReviewRecord, Run, StageAttempt, \
    TestCaseRecord, VerificationAttempt, utc_now
from app.schemas.api import CodeUpdateRequest, ReviewCreateRequest
from app.schemas.test_cases import GeneratedTestCase
from app.services import ingest, orchestrator, runner_adapter

from fakes import FakeEngine, FakeTranslator

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "shipping_calculator.cob"
CANDIDATE = "import sys\nprint(sys.stdin.readline().strip())\n"     # stored only; never executed
STDINS = ["0999\n", "1000\n"]
NOT_EDITABLE = ["queued", "running", "failed", "accepted", "accepted_with_mismatches", "rejected"]


@pytest.fixture
def client():
    app_db.init_db()
    with TestClient(app) as c:
        yield c


def _id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def seed(status="awaiting_review", *, versions=1, compared_versions=(1,), cases=2):
    """A run in `status` with code versions 1..versions (real files) and `cases` test cases, each compared (MATCH)
    for every version in compared_versions."""
    with app_db.SessionLocal() as s:
        proj = Project(id=_id("proj"), name="h2", created_at=utc_now())
        run = Run(id=_id("run"), project_id=proj.id, status=status, stage=status, created_at=utc_now())
        s.add_all([proj, run])
        cvs = {}
        for v in range(1, versions + 1):
            path, sha, _ = ingest.persist_upload(proj.id, run.id, f"v{v}.py", f"print({v})\n".encode())
            cvs[v] = CodeVersion(id=_id("cv"), run_id=run.id, version=v, author="gemini" if v == 1 else "human",
                                 source_path=path, sha256=sha, mappings_json="[]", created_at=utc_now())
            s.add(cvs[v])
        for i in range(cases):
            tc = TestCaseRecord(id=_id("tc"), run_id=run.id, case_id=f"TC-{i:03d}", reason="boundary",
                                input_path="x", input_sha256="x")
            s.add(tc)
            for v in compared_versions:
                s.add(ComparisonRecord(id=_id("cmp"), test_case_id=tc.id, code_version_id=cvs[v].id, verdict="MATCH",
                                       created_at=utc_now()))
        s.commit()
        return run.id


def run_row(run_id):
    with app_db.SessionLocal() as s:
        r = s.get(Run, run_id)
        return r.status, r.stage


def versions(run_id):
    with app_db.SessionLocal() as s:
        return {cv.version: cv for cv in s.query(CodeVersion).filter_by(run_id=run_id)}


def reviews(run_id):
    with app_db.SessionLocal() as s:
        return s.query(ReviewRecord).filter_by(run_id=run_id).count()


_CODE_FILE = re.compile(r"^(v\d+)(?:-cv_[0-9a-f]+)?\.py$")


def code_files(run_id):
    """The code files on disk for a run, as version tags: 'v2.py' for both the legacy name (v2.py) and the
    per-attempt name PUT /code writes (v2-cv_<id>.py), so two files for one version show up as two entries."""
    names = [p.name for p in Path(app_db.settings.artifacts_dir).rglob("v*.py") if run_id in p.parts]
    tags = []
    for name in names:
        m = _CODE_FILE.match(name)
        assert m, f"unexpected code file name {name!r}"
        tags.append(f"{m.group(1)}.py")
    return sorted(tags)


def put(client, run_id, base=1, source="print('edited')\n"):
    return client.put(f"/api/runs/{run_id}/code", json={"base_version": base, "source": source})


def review(client, run_id, decision, version=1, comment="reason"):
    return client.post(f"/api/runs/{run_id}/review",
                       json={"decision": decision, "code_version": version, "comment": comment})


# ---------------------------------------------------------------- PUT /code status guard

@pytest.mark.parametrize("status", NOT_EDITABLE)
def test_put_code_is_refused_unless_the_run_is_awaiting_review(client, status):
    run_id = seed(status)
    res = put(client, run_id)
    assert res.status_code == 409
    err = res.json()["error"]
    assert (err["code"], err["details"]) == ("run_not_editable", {"status": status})
    assert run_row(run_id) == (status, status)                     # status and stage untouched
    assert list(versions(run_id)) == [1] and code_files(run_id) == ["v1.py"]   # no row, no file


def test_put_code_on_a_run_awaiting_review_adds_a_version_and_queues_its_reverification(client, monkeypatch):
    """H1 lifecycle: PUT /code stores vN, creates a queued re-verification attempt for it and moves the run
    awaiting_review -> queued, all in one transaction, then registers the background task.

    TestClient runs background tasks before the request returns, so the task is replaced by a recorder here:
    this test checks what PUT itself commits and dispatches, not the verification run (covered elsewhere)."""
    dispatched: list[str] = []
    monkeypatch.setattr(routes, "_verify_in_background", lambda attempt_id: dispatched.append(attempt_id))
    run_id = seed()                                   # v1, two cases, both compared MATCH for v1

    res = put(client, run_id, source="print('v2')\n")
    assert res.status_code == 200, res.text
    assert res.json() == {"version": 2, "verification_run_status": "queued"}

    # A new code version, stored with its recorded bytes.
    vs = versions(run_id)
    assert sorted(vs) == [1, 2]
    v2 = vs[2]
    assert v2.author == "human"
    assert hashlib.sha256(Path(v2.source_path).read_bytes()).hexdigest() == v2.sha256
    assert Path(v2.source_path).read_text() == "print('v2')\n"

    # The run is queued for re-verification of v2, and exactly that attempt was dispatched.
    assert run_row(run_id) == ("queued", "queued")
    with app_db.SessionLocal() as s:
        attempts = s.query(VerificationAttempt).filter_by(run_id=run_id).all()
        assert len(attempts) == 1
        att = attempts[0]
        assert (att.code_version_id, att.kind, att.status, att.attempt_no) == (v2.id, "reverification", "queued", 1)
        # v1's evidence is kept, untouched, and still belongs to v1 only.
        cmps = s.query(ComparisonRecord).join(TestCaseRecord).filter(TestCaseRecord.run_id == run_id).all()
        assert len(cmps) == 2 and {c.code_version_id for c in cmps} == {vs[1].id}
    assert dispatched == [att.id]

    # v1's MATCH results are never presented as the verification of v2.
    status = client.get(f"/api/runs/{run_id}").json()
    assert status["status"] == "queued"
    assert status["code_version"] == 2
    assert status["verdict_counts"] == {}
    assert status["verdict_counts_code_version"] is None
    assert status["verification_outcome"] == "not_verified"
    lv = status["latest_verification"]
    assert (lv["code_version"], lv["attempt_id"], lv["status"]) == (2, att.id, "queued")
    assert status["acceptable"] is False
    assert status["acceptance_blockers"] == ["verification_in_progress"]


def test_status_is_checked_before_the_base_version(client):
    assert put(client, seed("failed"), base=99).json()["error"]["code"] == "run_not_editable"
    res = put(client, seed(), base=99)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "stale_base_version")
    assert res.json()["error"]["details"] == {"expected_base_version": 1}


# ---------------------------------------------------------------- review guards

@pytest.mark.parametrize("status", ["queued", "running", "accepted", "accepted_with_mismatches", "rejected"])
def test_reject_is_refused_outside_awaiting_review_and_failed(client, status):
    run_id = seed(status)
    res = review(client, run_id, "reject")
    assert res.status_code == 409
    assert (res.json()["error"]["code"], res.json()["error"]["details"]) == ("run_not_reviewable", {"status": status})
    assert run_row(run_id)[0] == status and reviews(run_id) == 0


@pytest.mark.parametrize("status", ["awaiting_review", "failed"])
def test_reject_is_allowed_while_awaiting_review_or_after_a_failure(client, status):
    run_id = seed(status)
    res = review(client, run_id, "reject")
    assert (res.status_code, res.json()["status"]) == (201, "rejected")


def test_accepting_an_older_version_is_refused_when_a_newer_one_exists(client):
    run_id = seed(versions=2, compared_versions=(1,))                # v1 fully compared, v2 a later human edit
    res = review(client, run_id, "accept", version=1)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "not_latest_code_version"
    assert res.json()["error"]["details"] == {"code_version": 1, "latest_code_version": 2}
    assert run_row(run_id)[0] == "awaiting_review" and reviews(run_id) == 0


def test_accepting_the_latest_complete_version_still_works(client):
    run_id = seed(versions=2, compared_versions=(1, 2))
    res = review(client, run_id, "accept", version=2)
    assert (res.status_code, res.json()["status"]) == (201, "accepted")


def test_an_accepted_run_cannot_be_accepted_again(client):
    run_id = seed()
    assert review(client, run_id, "accept").status_code == 201
    res = review(client, run_id, "accept")
    assert (res.status_code, res.json()["error"]["code"]) == (422, "verification_incomplete")
    assert reviews(run_id) == 1


# ---------------------------------------------------------------- with the real orchestrator (held mid-run)

@pytest.fixture
def pipeline(monkeypatch, tmp_path, no_host_processes):
    """A queued run whose execution can be held inside a stage; patched fakes only."""
    cases = [GeneratedTestCase(case_id=f"TC-{i:03d}", stdin=s, stdin_sha256=hashlib.sha256(s.encode()).hexdigest(),
                               generation_reason="boundary") for i, s in enumerate(STDINS, start=1)]
    monkeypatch.setattr(orchestrator, "generate_tests", lambda src: cases)
    gate = {"stage": None, "release": threading.Event(), "reached": threading.Event()}
    real_translator = FakeTranslator(CANDIDATE)

    def translator(src, record=None):
        if gate["stage"] == "translating":
            gate["reached"].set()
            gate["release"].wait(10)
        return real_translator(src, record)

    def script(impl, idx, data):
        if gate["stage"] == "verifying" and impl == "python" and idx == 0:
            gate["reached"].set()
            gate["release"].wait(10)
        return "ok", 0, data.decode().splitlines()[0] + "\n"

    monkeypatch.setattr(orchestrator, "translate_source", translator)
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda workdir: FakeEngine(script=script))
    src = tmp_path / SAMPLE.name
    src.write_bytes(SAMPLE.read_bytes())
    app_db.init_db()
    with app_db.SessionLocal() as s:
        proj = Project(id=_id("proj"), name="pipe", created_at=utc_now())
        run = Run(id=_id("run"), project_id=proj.id, status="queued", stage="queued", created_at=utc_now())
        s.add_all([proj, run, ProjectFile(id=_id("file"), project_id=proj.id, role="cobol_source", filename=src.name,
                                          path=str(src), sha256=hashlib.sha256(src.read_bytes()).hexdigest(),
                                          size=1, created_at=utc_now())])
        s.commit()
        run_id = run.id

    class Pipeline:
        id = run_id
        thread = None

        def hold(self, stage):
            gate["stage"] = stage
            self.thread = threading.Thread(target=orchestrator.execute_run, args=(run_id,))
            self.thread.start()
            assert gate["reached"].wait(10), f"the run never reached {stage}"

        def release(self):
            gate["release"].set()
            self.thread.join(20)
            assert not self.thread.is_alive()

    p = Pipeline()
    yield p
    gate["release"].set()
    if p.thread is not None:
        p.thread.join(20)


def comparisons_per_version(run_id):
    with app_db.SessionLocal() as s:
        return {cv.version: s.query(ComparisonRecord).filter_by(code_version_id=cv.id).count()
                for cv in s.query(CodeVersion).filter_by(run_id=run_id)}


def test_a_queued_run_still_executes_after_a_refused_edit(client, pipeline):
    assert put(client, pipeline.id).json()["error"]["details"] == {"status": "queued"}
    assert orchestrator.execute_run(pipeline.id) == "awaiting_review"
    assert comparisons_per_version(pipeline.id) == {1: len(STDINS)}


def test_edits_and_reviews_are_refused_while_the_run_executes(client, pipeline):
    pipeline.hold("verifying")
    assert run_row(pipeline.id) == ("running", "verifying")
    assert put(client, pipeline.id).json()["error"]["code"] == "run_not_editable"
    assert review(client, pipeline.id, "reject").json()["error"]["code"] == "run_not_reviewable"
    assert review(client, pipeline.id, "accept").json()["error"]["code"] == "verification_incomplete"
    pipeline.release()
    assert run_row(pipeline.id) == ("awaiting_review", "awaiting_review")
    assert comparisons_per_version(pipeline.id) == {1: len(STDINS)} and reviews(pipeline.id) == 0


def test_an_edit_during_translation_is_refused(client, pipeline):
    pipeline.hold("translating")
    assert put(client, pipeline.id).json()["error"]["details"] == {"status": "running"}
    pipeline.release()
    assert list(versions(pipeline.id)) == [1] and run_row(pipeline.id)[0] == "awaiting_review"


def _set_status(run_id, status):
    with app_db.SessionLocal() as s:
        s.query(Run).filter(Run.id == run_id).update({Run.status: status})
        s.commit()


def test_the_final_step_never_overwrites_a_status_changed_mid_run(pipeline):
    """Defence in depth: no route can change a running run any more; if anything ever did, it is kept."""
    pipeline.hold("verifying")
    _set_status(pipeline.id, "rejected")
    pipeline.release()
    assert run_row(pipeline.id)[0] == "rejected"


def test_a_stage_failure_never_overwrites_a_status_changed_mid_run(pipeline, monkeypatch):
    pipeline.hold("verifying")
    _set_status(pipeline.id, "rejected")
    monkeypatch.setattr(orchestrator, "compare", lambda c, p: (_ for _ in ()).throw(RuntimeError("refused")))
    pipeline.release()
    assert run_row(pipeline.id)[0] == "rejected"
    with app_db.SessionLocal() as s:                                 # the failed attempt is still recorded
        assert [(a.stage, a.error_class) for a in
                s.query(StageAttempt).filter_by(run_id=pipeline.id, status="failed")] == [("comparing", "RuntimeError")]


def test_the_start_never_claims_a_run_that_is_no_longer_queued(pipeline):
    _set_status(pipeline.id, "rejected")
    with app_db.SessionLocal() as s:
        assert orchestrator._execute_stages(pipeline.id, s, {"stage": None}) == "rejected"
    with app_db.SessionLocal() as s:
        assert s.query(StageAttempt).filter_by(run_id=pipeline.id).count() == 0


# ---------------------------------------------------------------- concurrency (direct route calls, own sessions)

def call(fn, *args):
    """Call a route function with its own session; return ("ok", value) or (status_code, error_code)."""
    s = app_db.SessionLocal()
    try:
        return "ok", fn(*args, db=s)
    except HTTPException as e:
        return e.status_code, e.detail["code"]
    finally:
        s.close()


def hold_inside(monkeypatch, target, name):
    """Patch target.name so its first call blocks (inside the caller's locked transaction) until released."""
    real = getattr(target, name)
    entered, release = threading.Event(), threading.Event()

    def held(*a, **k):
        if not entered.is_set():
            entered.set()
            release.wait(10)
        return real(*a, **k)

    monkeypatch.setattr(target, name, held)
    return entered, release


def run_both(first, second, entered, release):
    out = {}
    t1 = threading.Thread(target=lambda: out.__setitem__("first", first()))
    t2 = threading.Thread(target=lambda: out.__setitem__("second", second()))
    t1.start()
    assert entered.wait(10)
    t2.start()
    time.sleep(0.5)                                  # the second request is now waiting for the write lock
    assert t2.is_alive(), "the second request did not wait for the first one's transaction"
    release.set()
    t1.join(20), t2.join(20)
    return out["first"], out["second"]


def queued_reverifications(run_id):
    with app_db.SessionLocal() as s:
        return [(a.code_version_id, a.kind, a.status)
                for a in s.query(VerificationAttempt).filter_by(run_id=run_id).all()]


def test_accept_waits_for_a_concurrent_edit_and_is_refused_while_v2_reverification_is_queued(client, monkeypatch):
    """H1: the edit commits v2 and moves the run awaiting_review -> queued in its locked transaction. The accept
    waits for that lock, then finds the run no longer acceptable (status check under the lock) and is refused.
    Accepting the older v1 once the run is back in review is refused by the not-latest check (tested above)."""
    run_id = seed()                                                   # v1 complete
    entered, release = hold_inside(monkeypatch, routes, "persist_upload")   # PUT holds the lock mid-write
    first, second = run_both(
        lambda: call(routes.update_run_code, run_id, CodeUpdateRequest(base_version=1, source="print(2)\n")),
        lambda: call(routes.create_review, run_id, ReviewCreateRequest(decision="accept", code_version=1)),
        entered, release)
    assert first[0] == "ok" and first[1].version == 2
    assert second == (422, "verification_incomplete")
    assert run_row(run_id) == ("queued", "queued")
    vs = versions(run_id)
    assert sorted(vs) == [1, 2]
    assert reviews(run_id) == 0
    assert queued_reverifications(run_id) == [(vs[2].id, "reverification", "queued")]


def test_an_edit_waits_for_a_concurrent_accept_and_then_is_refused(client, monkeypatch):
    run_id = seed()
    entered, release = hold_inside(monkeypatch, routes.verification, "summarise_version")  # accept holds the lock
    first, second = run_both(
        lambda: call(routes.create_review, run_id, ReviewCreateRequest(decision="accept", code_version=1)),
        lambda: call(routes.update_run_code, run_id, CodeUpdateRequest(base_version=1, source="print(2)\n")),
        entered, release)
    assert first[0] == "ok" and first[1].status == "accepted"
    assert second == (409, "run_not_editable")
    assert list(versions(run_id)) == [1] and code_files(run_id) == ["v1.py"]


def test_two_concurrent_edits_give_one_version_and_the_loser_is_refused_while_v2_reverification_is_queued(
        client, monkeypatch):
    """H1: the winning edit commits v2 and moves the run to queued in its locked transaction. The losing edit waits
    for that lock, then finds the run no longer editable (status is checked before the base version) and writes
    nothing. A stale base once the run is back in review is refused as stale_base_version (tested above)."""
    run_id = seed()
    entered, release = hold_inside(monkeypatch, routes, "persist_upload")
    first, second = run_both(
        lambda: call(routes.update_run_code, run_id, CodeUpdateRequest(base_version=1, source="print('A')\n")),
        lambda: call(routes.update_run_code, run_id, CodeUpdateRequest(base_version=1, source="print('B')\n")),
        entered, release)
    assert first[0] == "ok" and first[1].version == 2
    assert second == (409, "run_not_editable")
    v2 = versions(run_id)[2]
    assert Path(v2.source_path).read_text() == "print('A')\n"               # the loser wrote no file
    assert hashlib.sha256(Path(v2.source_path).read_bytes()).hexdigest() == v2.sha256
    assert code_files(run_id) == ["v1.py", "v2.py"]
    assert run_row(run_id) == ("queued", "queued")
    assert queued_reverifications(run_id) == [(v2.id, "reverification", "queued")]


def test_an_accept_and_a_reject_at_once_give_exactly_one_decision(client, monkeypatch):
    run_id = seed()
    entered, release = hold_inside(monkeypatch, routes.verification, "summarise_version")
    first, second = run_both(
        lambda: call(routes.create_review, run_id, ReviewCreateRequest(decision="accept", code_version=1)),
        lambda: call(routes.create_review, run_id,
                     ReviewCreateRequest(decision="reject", code_version=1, comment="no")),
        entered, release)
    assert first[0] == "ok" and second == (409, "run_not_reviewable")
    assert run_row(run_id)[0] == "accepted" and reviews(run_id) == 1


# ---------------------------------------------------------------- file / database consistency of PUT /code

def _failing_commit(monkeypatch, exc):
    real_session = app_db.SessionLocal

    def session_factory():
        s = real_session()
        s.commit = lambda: (_ for _ in ()).throw(exc)
        return s

    monkeypatch.setattr(app_db, "SessionLocal", session_factory)
    return session_factory


def test_a_failed_commit_removes_the_new_code_file(client, monkeypatch):
    run_id = seed()
    factory = _failing_commit(monkeypatch, OperationalError("COMMIT", {}, Exception("database is locked")))
    s = factory()
    with pytest.raises(HTTPException) as info:
        routes.update_run_code(run_id, CodeUpdateRequest(base_version=1, source="print(2)\n"), db=s)
    s.close()
    assert (info.value.status_code, info.value.detail["code"]) == (503, "database_busy")
    monkeypatch.undo()
    assert list(versions(run_id)) == [1] and code_files(run_id) == ["v1.py"]


def test_a_non_version_integrity_error_is_not_reported_as_a_stale_base(client, monkeypatch):
    run_id = seed()
    factory = _failing_commit(monkeypatch, IntegrityError(
        "COMMIT", {}, Exception("NOT NULL constraint failed: code_versions.sha256")))
    s = factory()
    with pytest.raises(HTTPException) as info:
        routes.update_run_code(run_id, CodeUpdateRequest(base_version=1, source="print(2)\n"), db=s)
    s.close()
    assert (info.value.status_code, info.value.detail["code"]) == (500, "code_version_not_saved")
    monkeypatch.undo()
    assert list(versions(run_id)) == [1] and code_files(run_id) == ["v1.py"]


def test_a_version_conflict_is_a_stale_base_and_never_touches_the_existing_file(client, monkeypatch):
    """Force the version re-read to be stale: the INSERT of v2 then hits the (run_id, version) constraint at
    flush, BEFORE any file is written, so the existing v2 file is left exactly as it was."""
    run_id = seed(versions=2)
    before = Path(versions(run_id)[2].source_path).read_bytes()
    monkeypatch.setattr(routes, "_latest_code_version", lambda db, rid: 1)
    s = app_db.SessionLocal()
    with pytest.raises(HTTPException) as info:
        routes.update_run_code(run_id, CodeUpdateRequest(base_version=1, source="print('x')\n"), db=s)
    s.close()
    assert (info.value.status_code, info.value.detail["code"]) == (409, "stale_base_version")
    v2 = versions(run_id)[2]
    assert Path(v2.source_path).read_bytes() == before and code_files(run_id) == ["v1.py", "v2.py"]


@pytest.mark.parametrize("message, conflict", [
    ("UNIQUE constraint failed: code_versions.run_id, code_versions.version", True),
    ('duplicate key value violates unique constraint "uq_run_code_version"', True),
    ("UNIQUE constraint failed: code_versions.id", False),
    ("NOT NULL constraint failed: code_versions.sha256", False),
    ("FOREIGN KEY constraint failed", False),
])
def test_only_the_run_version_constraint_counts_as_a_version_conflict(message, conflict):
    assert routes._is_code_version_conflict(IntegrityError("INSERT", {}, Exception(message))) is conflict


# ---------------------------------------------------------------- per-attempt code file names (cleanup race)

def test_put_code_writes_a_file_unique_to_the_attempt_and_legacy_files_stay_readable(client):
    """Versions stored under the legacy 'vN.py' name (seed) keep working next to the new per-attempt names."""
    run_id = seed(versions=2)                                        # v1.py, v2.py (legacy names)
    legacy = versions(run_id)[2]
    legacy_bytes = Path(legacy.source_path).read_bytes()
    assert Path(legacy.source_path).name == "v2.py"
    assert put(client, run_id, base=2, source="print('v3')\n").json()["version"] == 3
    v3 = versions(run_id)[3]
    assert Path(v3.source_path).name == f"v3-{v3.id}.py"
    assert client.get(f"/api/runs/{run_id}/code", params={"version": 2}).json()["source"] == "print(2)\n"
    body = client.get(f"/api/runs/{run_id}/code").json()
    assert (body["version"], body["source"], body["versions"]) == (3, "print('v3')\n", [1, 2, 3])
    assert Path(legacy.source_path).read_bytes() == legacy_bytes
    assert code_files(run_id) == ["v1.py", "v2.py", "v3.py"]


def test_a_failed_puts_cleanup_never_deletes_the_file_of_a_put_that_committed_meanwhile(client, monkeypatch):
    """The race: PUT A writes its v2 file, its COMMIT fails, rollback releases the write lock, and A's cleanup runs.
    PUT B (same base) takes the lock in that window and commits v2. Deterministic interleaving: A's cleanup is
    paused between its 'is this file referenced?' check and the unlink, and B runs to completion right there.
    With one shared 'v2.py' name, A's unlink deleted B's committed file; with per-attempt names it cannot."""
    run_id = seed()
    a_session = app_db.SessionLocal()
    a_session.commit = lambda: (_ for _ in ()).throw(OperationalError("COMMIT", {}, Exception("database is locked")))
    b_result = {}
    real_unlink = Path.unlink

    def unlink_after_b_commits(self, *args, **kwargs):
        if not b_result:                                   # A's cleanup: lock released, reference check done
            b_result["b"] = call(routes.update_run_code, run_id,
                                 CodeUpdateRequest(base_version=1, source="print('B')\n"))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink_after_b_commits)
    try:
        with pytest.raises(HTTPException) as info:
            routes.update_run_code(run_id, CodeUpdateRequest(base_version=1, source="print('A')\n"), db=a_session)
    finally:
        a_session.close()
        monkeypatch.undo()
    assert (info.value.status_code, info.value.detail["code"]) == (503, "database_busy")
    assert b_result["b"][0] == "ok" and b_result["b"][1].version == 2       # B ran inside A's cleanup window
    v2 = versions(run_id)[2]
    assert Path(v2.source_path).is_file(), "A's cleanup deleted B's committed code file"
    assert Path(v2.source_path).read_text() == "print('B')\n"
    assert hashlib.sha256(Path(v2.source_path).read_bytes()).hexdigest() == v2.sha256
    assert code_files(run_id) == ["v1.py", "v2.py"]                       # A's own file is gone


# ---------------------------------------------------------------- the latest-version read happens under the lock

def _write_lock_is_held_elsewhere() -> bool:
    """Probe the SQLite write lock from a separate connection without waiting: BEGIN IMMEDIATE fails at once
    (timeout=0) while another connection holds the RESERVED lock."""
    probe = sqlite3.connect(app_db.engine.url.database, timeout=0, isolation_level=None)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError as exc:
        assert "locked" in str(exc), exc
        return True
    finally:
        probe.close()


def test_put_code_reads_the_latest_version_while_holding_the_write_lock(client, monkeypatch):
    """No sleeps: every read of the latest version records whether the request's transaction already holds the
    SQLite write lock (probed from another connection) and whether the status guard ran first. Moving the read
    before _lock_run_if fails this test, although the (run_id, version) constraint would hide it behaviourally."""
    run_id = seed()
    assert not _write_lock_is_held_elsewhere()
    events = []
    real_lock, real_latest = routes._lock_run_if, routes._latest_code_version

    def lock(db, rid, statuses):
        events.append("lock")
        return real_lock(db, rid, statuses)

    def latest(db, rid):
        events.append(("latest", _write_lock_is_held_elsewhere()))
        return real_latest(db, rid)

    monkeypatch.setattr(routes, "_lock_run_if", lock)
    monkeypatch.setattr(routes, "_latest_code_version", latest)
    res = call(routes.update_run_code, run_id, CodeUpdateRequest(base_version=1, source="print(2)\n"))
    assert res[0] == "ok" and res[1].version == 2
    assert events == ["lock", ("latest", True)]
    assert not _write_lock_is_held_elsewhere()                           # released by the commit


def test_a_stale_put_also_reads_the_latest_version_under_the_lock(client, monkeypatch):
    run_id = seed(versions=2)
    seen = []
    real_latest = routes._latest_code_version
    monkeypatch.setattr(routes, "_latest_code_version",
                        lambda db, rid: (seen.append(_write_lock_is_held_elsewhere()), real_latest(db, rid))[1])
    assert call(routes.update_run_code, run_id, CodeUpdateRequest(base_version=1, source="x\n")) == \
        (409, "stale_base_version")
    assert seen == [True]
    assert not _write_lock_is_held_elsewhere()                           # released by the rollback

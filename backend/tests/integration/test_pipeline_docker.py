"""The backend pipeline against REAL Docker (INTEGRATION level). Translator: fake (fixed candidates, no Gemini).

Real here: the API, scanner, generator, orchestrator, RunnerEngine, `cobc` inside verishift-cobol:dev, Python inside
verishift-python:dev, the comparator, persistence and the report. Nothing runs on the host.
Not covered: Gemini (live level) and generated Python from a real model.

All tests SKIP without Docker and the images (see conftest.py). A skip is not evidence.
"""
from __future__ import annotations

import base64
import hashlib
import json
import uuid
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db as app_db
from app.config import settings
from app.main import app
from app.models import ComparisonRecord, ExecutionRecord, TestCaseRecord
from app.schemas.runner import RunnerResult
from app.services import orchestrator, runner_adapter
from app.services.comparator import compare
from app.services.runner_adapter import VerificationRunner

from fakes import FakeTranslator

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("docker_ready")]

ROOT = Path(__file__).resolve().parents[3]
DATA = Path(__file__).resolve().parents[1] / "data"
SHIPPING = ROOT / "samples" / "shipping_calculator.cob"
DISCOUNT = ROOT / "samples" / "discount_checker.cob"


def candidate(name: str) -> str:
    return (DATA / name).read_text(encoding="utf-8")


def shipping_expected(stdin: bytes) -> bytes:
    """What shipping_calculator.cob prints (WS-STATUS PIC X(16), WS-TOTAL PIC 9(4))."""
    amount = int(stdin.decode().splitlines()[0])
    status, fee = ("FREE SHIPPING", 0) if amount >= 1000 else ("SHIPPING CHARGED", 50)
    return f"{status.ljust(16)}\n{amount + fee:04d}\n".encode()


# ---------------------------------------------------------------- helpers

@pytest.fixture()
def api(monkeypatch):
    app_db.init_db()
    client = TestClient(app)
    monkeypatch.setattr(runner_adapter, "engine_factory", runner_adapter.default_engine_factory)  # the REAL engine

    def run(cobol: Path, candidate_source: str) -> str:
        monkeypatch.setattr(orchestrator, "translate_source", FakeTranslator(candidate_source))
        pid = client.post("/api/projects", json={"name": cobol.stem}).json()["id"]
        up = client.post(f"/api/projects/{pid}/files",
                         files={"file": (cobol.name, cobol.read_bytes(), "text/plain")}, data={"role": "cobol_source"})
        assert up.status_code == 201, up.text
        res = client.post("/api/runs", json={"project_id": pid, "config": {"mode": "verishift"}})
        assert res.status_code == 202, res.text
        return res.json()["run_id"]
    return client, run


def evidence(run_id: str) -> list[dict]:
    """Per case: the test case, both stored runner results, and the comparison."""
    out = []
    with app_db.SessionLocal() as s:
        for tc in s.query(TestCaseRecord).filter_by(run_id=run_id).order_by(TestCaseRecord.case_id):
            execs = {e.impl: RunnerResult.model_validate_json(Path(e.runner_json_path).read_text())
                     for e in s.query(ExecutionRecord).filter_by(test_case_id=tc.id)}
            cmp = s.query(ComparisonRecord).filter_by(test_case_id=tc.id).one_or_none()
            out.append({"case_id": tc.case_id, "stdin": Path(tc.input_path).read_bytes(),
                        "input_sha256": tc.input_sha256, "cobol": execs.get("cobol"), "python": execs.get("python"),
                        "verdict": cmp.verdict if cmp else None})
    return out


def raw_stdout(res: RunnerResult) -> bytes:
    return base64.b64decode(res.stdout_raw_b64) if res.stdout_raw_b64 is not None else res.stdout.encode()


def accept(client, run_id):
    return client.post(f"/api/runs/{run_id}/review", json={"decision": "accept", "code_version": 1, "comment": "it"})


# ---------------------------------------------------------------- byte-exact pipeline runs

def test_shipping_pipeline_matches_byte_for_byte_and_persists_real_evidence(api):
    client, run = api
    run_id = run(SHIPPING, candidate("shipping_calculator_candidate.py"))
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["verification_outcome"]) == ("awaiting_review", "no_differences_observed"), status

    cases = evidence(run_id)
    assert len(cases) == 5
    for c in cases:
        cob, py = c["cobol"], c["python"]
        assert cob.status == py.status == "ok" and cob.exit_code == py.exit_code == 0
        # Identical stdin bytes went to both containers, and they are the stored test input.
        assert cob.input_sha256 == py.input_sha256 == c["input_sha256"] == hashlib.sha256(c["stdin"]).hexdigest()
        # Byte-exact: the real COBOL output is what the program specifies, and the candidate's is identical.
        assert raw_stdout(cob) == shipping_expected(c["stdin"])
        assert raw_stdout(py) == raw_stdout(cob)
        assert cob.stdout_sha256 == py.stdout_sha256 == hashlib.sha256(raw_stdout(cob)).hexdigest()
        assert cob.image_digest.startswith("sha256:") and py.image_digest.startswith("sha256:")
        assert c["verdict"] == "MATCH"
    assert accept(client, run_id).json()["status"] == "accepted"


def test_threshold_bug_is_a_mismatch_only_at_the_boundary_and_acceptance_stays_distinct(api):
    client, run = api
    run_id = run(SHIPPING, candidate("shipping_calculator_threshold_bug.py"))
    cases = evidence(run_id)
    for c in cases:
        expected = "MISMATCH_OUTPUT" if c["stdin"] == b"1000\n" else "MATCH"
        assert c["verdict"] == expected, (c["stdin"], c["verdict"])
    assert any(c["verdict"] == "MISMATCH_OUTPUT" for c in cases)

    body = accept(client, run_id).json()
    assert body["status"] == "accepted_with_mismatches" and body["verification"]["all_match"] is False
    js = json.loads(client.get(f"/api/runs/{run_id}/report?format=json").text)
    assert js["verification"]["outcome"] == "differences_found"
    assert "not a successful verification" in js["review"]["statement"]


def test_missing_pic_x_padding_is_whitespace_only_never_match(api):
    client, run = api
    run_id = run(SHIPPING, candidate("shipping_calculator_unpadded.py"))
    for c in evidence(run_id):
        free = int(c["stdin"]) >= 1000
        assert c["verdict"] == ("MATCH_WHITESPACE_ONLY" if free else "MATCH"), (c["stdin"], c["verdict"])
    assert client.get(f"/api/runs/{run_id}").json()["verification_outcome"] == "differences_found"


def test_two_accepts_receive_identical_multi_line_stdin(api):
    client, run = api
    run_id = run(DISCOUNT, candidate("discount_checker_candidate.py"))
    cases = evidence(run_id)
    assert cases and all(c["stdin"].count(b"\n") == 2 for c in cases)
    for c in cases:
        assert c["cobol"].input_sha256 == c["python"].input_sha256 == c["input_sha256"]
        assert c["verdict"] == "MATCH", (c["stdin"], raw_stdout(c["cobol"]), raw_stdout(c["python"]))


# ---------------------------------------------------------------- numeric behaviour (direct runner: the scanner
# does not yet support V999 / ROUNDED, so this program cannot go through the generator)

TAX_INPUTS = ["00000\n", "00001\n", "00007\n", "10000\n", "10001\n", "99999\n"]


def tax_expected(stdin: str) -> bytes:
    amount = int(stdin)
    exact = Decimal(amount) * Decimal("0.075")
    rounded = exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    trunc = exact.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    band = "HIGH" if amount >= 10001 else "STANDARD"
    # GnuCOBOL 3.1.2 DISPLAYs an unsigned PIC 9(4)V99 as "0750.08" (point shown), per the real Docker run.
    return f"{band.ljust(8)}\n{rounded:07.2f}\n{trunc:07.2f}\n".encode()


def _direct(tmp_path, cobol: Path, candidates: dict[str, str], inputs: list[str]):
    """Compile once and run every input through COBOL and each candidate. Returns {name: [(stdin, cobol, py)]}."""
    run_id = f"run_direct_{uuid.uuid4().hex[:8]}"
    runner = VerificationRunner(run_id, Path(settings.artifacts_dir) / "direct" / run_id)
    comp = runner.compile(cobol)
    out: dict[str, list] = {name: [] for name in candidates}
    for i, stdin in enumerate(inputs):
        f = tmp_path / f"in{i}.txt"
        f.write_bytes(stdin.encode())
        sha = hashlib.sha256(stdin.encode()).hexdigest()
        cob = runner.run_cobol(f"TC-{i:03d}", f, sha)
        for name, src in candidates.items():
            code = tmp_path / f"{name}.py"
            code.write_text(src, encoding="utf-8")
            out[name].append((stdin, cob, runner.run_python(f"TC-{i:03d}", code, 1, f, sha)))
    return comp, out


def test_decimal_rounding_and_truncation_match_cobol_and_float_does_not(tmp_path):
    comp, out = _direct(tmp_path, DATA / "sales_tax.cob",
                        {"decimal": candidate("sales_tax_decimal.py"), "float": candidate("sales_tax_float.py")},
                        TAX_INPUTS)
    assert comp.status == "ok"
    for stdin, cob, py in out["decimal"]:
        assert raw_stdout(cob) == tax_expected(stdin), (stdin, raw_stdout(cob))   # confirms the DISPLAY assumption
        assert compare(cob, py).verdict == "MATCH", stdin
    float_verdicts = [compare(cob, py).verdict for _, cob, py in out["float"]]
    assert "MISMATCH_OUTPUT" in float_verdicts, float_verdicts


# ---------------------------------------------------------------- failure handling

def test_cobol_compile_error_is_reference_invalid(tmp_path):
    comp, out = _direct(tmp_path, DATA / "does_not_compile.cob", {"c": candidate("raises.py")}, ["1\n"])
    assert comp.status == "compile_error"
    (_, cob, py), = out["c"]
    assert compare(cob, py).verdict == "REFERENCE_INVALID"


@pytest.mark.parametrize("name, verdict", [("loops_forever.py", "PY_TIMEOUT"), ("raises.py", "PY_RUNTIME_ERROR")])
def test_candidate_faults_get_their_verdicts(tmp_path, name, verdict):
    comp, out = _direct(tmp_path, SHIPPING, {"c": candidate(name)}, ["0999\n"])
    (_, cob, py), = out["c"]
    assert cob.status == "ok" and compare(cob, py).verdict == verdict


def _assert_infra_failure(client, run_id, impl):
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["stage"], status["verification_outcome"]) == ("failed", "verifying", "failed")
    (err,) = status["errors"]
    assert err["code"] == "RunnerInfrastructureError" and err["details"]["impl"] == impl and err["details"]["detail"]
    with app_db.SessionLocal() as s:
        tcs = [t.id for t in s.query(TestCaseRecord).filter_by(run_id=run_id)]
        assert s.query(ComparisonRecord).filter(ComparisonRecord.test_case_id.in_(tcs)).count() == 0
    res = accept(client, run_id)
    assert res.status_code == 422 and res.json()["error"]["code"] == "verification_incomplete"


def test_missing_python_image_fails_the_run_and_is_never_a_match(api, monkeypatch):
    client, run = api
    rc = runner_adapter._load_run_case()
    monkeypatch.setattr(runner_adapter, "engine_factory", lambda wd: rc.RunnerEngine(
        rc.RunnerConfig(python_image="verishift-no-such-image:never"), Path(wd)))
    _assert_infra_failure(client, run(SHIPPING, candidate("shipping_calculator_candidate.py")), "python")


def test_unreachable_docker_daemon_fails_the_run_and_is_never_a_match(api, monkeypatch):
    client, run = api
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:9")   # nothing listens there: the real CLI cannot connect
    _assert_infra_failure(client, run(SHIPPING, candidate("shipping_calculator_candidate.py")), "cobol")


def test_unwritable_python_meta_folder_fails_the_run_and_is_never_a_match(api, monkeypatch):
    """The runner's readiness check, end to end: if the container cannot write its meta folder (as with Docker
    Desktop's deep-path EIO), the run fails at verifying with infra_error; nothing is compared or accepted."""
    client, run = api
    rc = runner_adapter._load_run_case()
    real = rc._mount
    monkeypatch.setattr(rc, "_mount", lambda source, target, readonly: real(source, target,
                                                                            readonly or target == "/work/meta"))
    run_id = run(SHIPPING, candidate("shipping_calculator_candidate.py"))
    _assert_infra_failure(client, run_id, "python")
    detail = client.get(f"/api/runs/{run_id}").json()["errors"][0]["details"]["detail"]
    assert "readiness marker is missing" in detail


# ---------------------------------------------------------------- H1: re-verification of a human edit (PUT /code)

def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _attempt_evidence(s, attempt_id: str) -> dict:
    """Every execution and comparison of one attempt, with the hash of each stored evidence file."""
    execs = s.query(ExecutionRecord).filter_by(verification_attempt_id=attempt_id).all()
    cmps = s.query(ComparisonRecord).filter_by(verification_attempt_id=attempt_id).all()
    return {
        "executions": sorted((e.id, e.test_case_id, e.impl, e.status, e.code_version_id, _sha(e.runner_json_path))
                             for e in execs),
        "comparisons": sorted((c.id, c.test_case_id, c.verdict, c.code_version_id, _sha(c.diff_path)) for c in cmps),
    }


def test_put_code_reverifies_the_edited_candidate_against_the_original_cobol_in_docker(api, monkeypatch):
    """The whole H1 re-verification lifecycle against REAL Docker.

    v1 (correct candidate) is verified by the initial pipeline: no differences. A human then PUTs v2, a candidate
    with a real boundary bug (`>` instead of `>=`). The background task (run by TestClient before the PUT returns)
    re-verifies v2 in fresh containers against the same compiled COBOL and the same stored inputs. v2 deliberately
    differs from v1, so v1's clean result can only be reported for v2 if the pipeline wrongly carries it over.

    Covers the happy path only: failed re-verification, retries and snapshot tampering are separate questions."""
    from app.models import CodeVersion, GeminiCall, ProjectFile, Run, VerificationAttempt

    client, run = api
    run_id = run(SHIPPING, candidate("shipping_calculator_candidate.py"))

    # ---- v1: the initial verification succeeded with no differences
    status = client.get(f"/api/runs/{run_id}").json()
    assert (status["status"], status["verification_outcome"], status["code_version"]) == (
        "awaiting_review", "no_differences_observed", 1), status
    with app_db.SessionLocal() as s:
        run_row = s.get(Run, run_id)
        cobol_file = s.query(ProjectFile).filter_by(project_id=run_row.project_id, role="cobol_source").one()
        cobol_path, cobol_sha = cobol_file.path, cobol_file.sha256
        v1 = s.query(CodeVersion).filter_by(run_id=run_id, version=1).one()
        (att1,) = s.query(VerificationAttempt).filter_by(run_id=run_id).all()
        assert (att1.kind, att1.status, att1.code_version_id) == ("initial", "succeeded", v1.id)
        v1_attempt = {k: getattr(att1, k) for k in ("id", "status", "code_sha256", "candidate_path",
                                                    "cobol_compile_status", "ended_at")}
        v1_evidence = _attempt_evidence(s, att1.id)
        cases = {tc.id: (tc.case_id, tc.input_path, tc.input_sha256)
                 for tc in s.query(TestCaseRecord).filter_by(run_id=run_id)}
        gemini_rows = s.query(GeminiCall).filter_by(run_id=run_id).count()
    assert len(cases) == 5
    assert len(v1_evidence["executions"]) == 10 and len(v1_evidence["comparisons"]) == 5
    assert {c[2] for c in v1_evidence["comparisons"]} == {"MATCH"}
    assert cobol_sha == _sha(cobol_path) == hashlib.sha256(SHIPPING.read_bytes()).hexdigest()
    input_bytes = {tc_id: Path(p).read_bytes() for tc_id, (_, p, _) in cases.items()}

    # ---- from here on, generating tests or translating would be a bug: either call fails the test
    forbidden: list[str] = []

    def forbid(name):
        def call(*a, **k):
            forbidden.append(name)
            raise AssertionError(f"{name} called during re-verification")
        return call
    monkeypatch.setattr(orchestrator, "generate_tests", forbid("generate_tests"))
    monkeypatch.setattr(orchestrator, "translate_source", forbid("translate_source"))

    # ---- PUT v2; TestClient runs the real background re-verification (Docker) before returning
    v2_source = candidate("shipping_calculator_threshold_bug.py")
    res = client.put(f"/api/runs/{run_id}/code", json={"base_version": 1, "source": v2_source})
    assert res.status_code == 200, res.text
    assert res.json() == {"version": 2, "verification_run_status": "queued"}
    assert forbidden == []

    with app_db.SessionLocal() as s:
        v2 = s.query(CodeVersion).filter_by(run_id=run_id, version=2).one()
        assert v2.author == "human"
        assert v2.sha256 == hashlib.sha256(v2_source.encode("utf-8")).hexdigest() == _sha(v2.source_path)

        # v2 has its own attempt, which succeeded (the run completed; differences are evidence, not a failure)
        attempts = s.query(VerificationAttempt).filter_by(run_id=run_id).all()
        assert len(attempts) == 2
        (att2,) = [a for a in attempts if a.id != att1.id]
        assert (att2.kind, att2.status, att2.code_version_id, att2.attempt_no) == (
            "reverification", "succeeded", v2.id, 1), (att2.status, att2.failure_kind, att2.failed_check)
        assert att2.cobol_compile_status == "ok"

        # the v2 snapshot: its own file, holding exactly v2's bytes, distinct from v1's snapshot
        assert att2.candidate_path != v1_attempt["candidate_path"]
        assert att2.id in Path(att2.candidate_path).parts
        assert att2.code_sha256 == v2.sha256 == _sha(att2.candidate_path)
        assert Path(att2.candidate_path).read_text(encoding="utf-8") == v2_source

        # v2's evidence: one COBOL and one Python execution per case and one comparison per case, all in att2
        ev2 = _attempt_evidence(s, att2.id)
        assert len(ev2["executions"]) == 10 and len(ev2["comparisons"]) == 5
        assert {e[0] for e in ev2["executions"]}.isdisjoint(e[0] for e in v1_evidence["executions"])
        assert {c[0] for c in ev2["comparisons"]}.isdisjoint(c[0] for c in v1_evidence["comparisons"])
        verdicts = {}
        for tc_id, (case_id, _, input_sha) in cases.items():
            rows = {e.impl: e for e in s.query(ExecutionRecord).filter_by(verification_attempt_id=att2.id,
                                                                            test_case_id=tc_id)}
            assert set(rows) == {"cobol", "python"}
            assert rows["cobol"].code_version_id is None and rows["python"].code_version_id == v2.id
            cob = RunnerResult.model_validate_json(Path(rows["cobol"].runner_json_path).read_text())
            py = RunnerResult.model_validate_json(Path(rows["python"].runner_json_path).read_text())
            # the ORIGINAL COBOL and the EDITED Python received the identical stored input bytes
            assert cob.input_sha256 == py.input_sha256 == input_sha == hashlib.sha256(input_bytes[tc_id]).hexdigest()
            assert (cob.case_id, py.case_id, py.code_version, cob.code_version) == (case_id, case_id, 2, None)
            assert cob.status == py.status == "ok"
            assert cob.image_digest.startswith("sha256:") and py.image_digest.startswith("sha256:")
            # real outputs: COBOL as specified; Python is the BUGGY v2 (it can only come from v2's snapshot)
            assert raw_stdout(cob) == shipping_expected(input_bytes[tc_id])
            (cmp,) = s.query(ComparisonRecord).filter_by(verification_attempt_id=att2.id, test_case_id=tc_id).all()
            assert cmp.code_version_id == v2.id
            verdicts[input_bytes[tc_id]] = cmp.verdict
        for stdin, verdict in verdicts.items():
            assert verdict == ("MISMATCH_OUTPUT" if stdin == b"1000\n" else "MATCH"), (stdin, verdict)
        assert b"1000\n" in verdicts

        # nothing about v1, the COBOL, the inputs or Gemini changed
        att1_after = s.get(VerificationAttempt, att1.id)
        assert {k: getattr(att1_after, k) for k in v1_attempt} == v1_attempt
        assert _attempt_evidence(s, att1.id) == v1_evidence
        assert {tc.id: (tc.case_id, tc.input_path, tc.input_sha256)
                for tc in s.query(TestCaseRecord).filter_by(run_id=run_id)} == cases
        assert {tc_id: Path(p).read_bytes() for tc_id, (_, p, _) in cases.items()} == input_bytes
        assert _sha(cobol_path) == cobol_sha
        assert s.query(GeminiCall).filter_by(run_id=run_id).count() == gemini_rows == 0

    # ---- the API and the report describe v2's own result, never v1's clean one
    status = client.get(f"/api/runs/{run_id}").json()
    assert status["status"] == "awaiting_review"
    assert status["code_version"] == status["verdict_counts_code_version"] == 2
    assert status["verification_outcome"] == "differences_found"
    assert status["verdict_counts"] == {"MATCH": 4, "MISMATCH_OUTPUT": 1}
    lv = status["latest_verification"]
    assert (lv["attempt_id"], lv["code_version"], lv["kind"], lv["status"]) == (att2.id, 2, "reverification",
                                                                               "succeeded")
    js = json.loads(client.get(f"/api/runs/{run_id}/report?format=json").text)
    assert js["latest_code_version"] == 2
    assert (js["verification"]["code_version"], js["verification"]["outcome"]) == (2, "differences_found")
    assert "for code version v2" in js["verification"]["statement"]
    assert "No differences observed" not in js["verification"]["statement"]
    md = client.get(f"/api/runs/{run_id}/report?format=md").text
    assert "No differences observed" not in md

    # v1, verified clean, can no longer be accepted: v2 supersedes it
    res = accept(client, run_id)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "not_latest_code_version")
    assert forbidden == []

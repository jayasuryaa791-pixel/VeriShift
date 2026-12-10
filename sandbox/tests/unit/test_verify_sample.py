"""MOCKED tests of the verification pipeline: a fake engine stands in for Docker, so these prove the pipeline's
logic (repeat/stability, mutant bookkeeping, exit codes, report content), NOT real container behaviour."""
import base64
import hashlib
import json
from pathlib import Path

import pytest

import run_case as rc
import verify_sample as vs
from app.schemas.runner import Limits, OutputFile, RunnerResult

DATA = Path(vs.DATA)


def flag(line, op):
    n = int(line.strip())
    return "Y" if op(n, 100000) else "N"


class FakeEngine:
    """cobol: >= ; candidates are chosen by file name."""

    def __init__(self, behaviours=None, flaky=None, compile_status="ok", outdir=None, file_fn=None, raw_fn=None,
                 legacy=False):
        """file_fn(impl, case_id, call_no) -> bytes | None: content of file 'o.txt' written to a per-case directory
        that is OVERWRITTEN by every call, like the real engine. raw_fn(impl, case_id, call_no) -> exact stdout bytes."""
        self.cfg = rc.RunnerConfig()
        self.outdir = outdir
        self.file_fn = file_fn
        self.raw_fn = raw_fn
        self.legacy = legacy        # build schema 1.0 results (no stdout hash)
        self.behaviours = behaviours or {}
        self.flaky = flaky          # (impl, case_id) whose stdout changes on every call
        self.compile_status = compile_status
        self.calls = {}

    def compile_cobol(self, src):
        return rc.CompileOutcome(self.compile_status, ["-x"], "log", "bin", "sha256:cobolimg",
                                 "docker down" if self.compile_status == "infra_error" else "")

    def _res(self, impl, status, stdout, input_file, case_id, code_version=None):
        n = self.calls[(impl, case_id)] = self.calls.get((impl, case_id), 0) + 1
        if self.flaky == (impl, case_id):
            stdout += f"#{n}"
        raw = self.raw_fn(impl, case_id, n) if self.raw_fn else None
        raw = stdout.encode() if raw is None else raw
        files = []
        content = self.file_fn(impl, case_id, n) if self.file_fn and status == "ok" else None
        if content is not None:
            d = Path(self.outdir) / impl / (case_id + (f"-v{code_version}" if code_version else ""))
            d.mkdir(parents=True, exist_ok=True)
            (d / "o.txt").write_bytes(content)          # same path every call: later calls overwrite earlier ones
            files = [OutputFile(name="o.txt", sha256=hashlib.sha256(content).hexdigest(), size=len(content),
                                path=str(d / "o.txt"))]
        extra = {} if self.legacy else dict(
            schema_version="1.1", stdout_sha256=hashlib.sha256(raw).hexdigest(),
            stdout_raw_b64=base64.b64encode(raw).decode() if raw != raw.decode("utf-8", "ignore").encode() else None)
        return RunnerResult(**extra,
                            run_id="r", case_id=case_id, impl=impl, code_version=code_version, status=status,
                            exit_code=0 if status == "ok" else None, stdout=raw.decode("utf-8", "replace"), stderr="",
                            stdout_truncated=False, stderr_truncated=False, output_files=files,
                            input_sha256=hashlib.sha256(Path(input_file).read_bytes()).hexdigest(), duration_ms=n,
                            image_digest="sha256:img-" + impl,
                            limits=Limits(timeout_s=10, memory_mb=256, cpus=1, pids=64))

    def run_cobol_case(self, comp, input_file, run_id, case_id):
        if comp.status != "ok":
            return self._res("cobol", comp.status, "", input_file, case_id)
        line = Path(input_file).read_text()
        return self._res("cobol", "ok", f"PREMIUM-FLAG={flag(line, lambda n, t: n >= t)}\n", input_file, case_id)

    def run_python_case(self, code, version, input_file, run_id, case_id):
        op = self.behaviours.get(Path(code).name, lambda n, t: n >= t)
        line = Path(input_file).read_text()
        return self._res("python", "ok", f"PREMIUM-FLAG={flag(line, op)}\n", input_file, case_id, version)


def mutants():
    return vs.load_mutants(DATA / "mutants" / "mutants.json")


def run(tmp_path, engine, **kw):
    kw.setdefault("mutants", mutants())
    kw.setdefault("repeat", 3)
    return vs.run_verification(engine, DATA / "premium.cbl", DATA / "premium_candidate.py",
                               vs.load_cases(DATA / "premium_cases.json"), tmp_path / "w", **kw)


GOOD = {
    "premium_candidate.py": lambda n, t: n >= t,
    "premium_gt.py": lambda n, t: n > t,                     # the >= -> > bug
    "premium_scale.py": lambda n, t: n * 10 >= t,            # wrong implied scale
    "premium_highdigit.py": lambda n, t: n % 10**8 >= t,     # leading digit dropped (PIC 9(6)V99)
    "premium_equiv.py": lambda n, t: n >= t,                 # equivalent mutant
}


def test_clean_baseline_detects_real_mutants_and_survivor_is_the_equivalent_one(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD))
    assert rep["ok"] and rep["baseline_all_match"] and rep["all_runs_stable"]
    assert [c["verdict"] for c in rep["baseline"]["cases"]] == ["MATCH"] * 6
    m = rep["mutation"]
    assert (m["total"], m["detected"]) == (4, 3)
    assert m["undetected_needing_triage"] == ["premium_equiv.py"] and m["unexpected"] == []
    gt = next(r for r in m["mutants"] if r["file"] == "premium_gt.py")
    assert gt["detected_by"] == ["BV-002"]                 # only the case exactly on the boundary (plan 6.6)
    assert next(c for c in gt["cases"] if c["case_id"] == "BV-002")["verdict"] == "MISMATCH_OUTPUT"


def test_mutant_that_should_be_detected_but_survives_fails_the_run(tmp_path):
    beh = dict(GOOD, **{"premium_gt.py": lambda n, t: n >= t})        # the "mutant" behaves like the original
    rep = run(tmp_path, FakeEngine(beh))
    assert rep["mutation"]["unexpected"] == ["premium_gt.py"] and rep["ok"] is False


def test_mutant_marked_equivalent_but_detected_is_flagged(tmp_path):
    beh = dict(GOOD, **{"premium_equiv.py": lambda n, t: n > t})
    rep = run(tmp_path, FakeEngine(beh))
    assert "premium_equiv.py" in rep["mutation"]["unexpected"] and rep["ok"] is False


def test_buggy_baseline_fails_the_run(tmp_path):
    rep = run(tmp_path, FakeEngine(dict(GOOD, **{"premium_candidate.py": lambda n, t: n > t})), mutants=[])
    assert rep["baseline_all_match"] is False and rep["ok"] is False
    assert rep["baseline"]["summary"]["non_match_cases"] == ["BV-002"]


@pytest.mark.parametrize("who", ["cobol", "python"])
def test_unstable_run_is_detected_on_either_side(tmp_path, who):
    rep = run(tmp_path, FakeEngine(GOOD, flaky=(who, "BV-001")), mutants=[])
    d = {c["case_id"]: c["determinism"] for c in rep["baseline"]["cases"]}["BV-001"]
    assert d[f"{who}_stable"] is False and rep["all_runs_stable"] is False and rep["ok"] is False


def test_repeat_one_cannot_detect_instability_and_says_so(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, flaky=("python", "BV-001")), mutants=[], repeat=1)
    assert rep["all_runs_stable"] is True and rep["repeat"] == 1     # honest: only 1 run was made


def test_repeat_counts_engine_calls(tmp_path):
    eng = FakeEngine(GOOD)
    run(tmp_path, eng, mutants=[], repeat=4)
    assert eng.calls[("cobol", "BV-001")] == 4 and eng.calls[("python", "BV-001")] == 4


def test_cobol_runs_once_per_case_regardless_of_candidates(tmp_path):
    eng = FakeEngine(GOOD)
    run(tmp_path, eng, repeat=2)
    assert eng.calls[("cobol", "BV-002")] == 2           # not 2 x 5 candidates
    assert eng.calls[("python", "BV-002")] == 10          # baseline + 4 mutants = 5 candidates x 2


def test_infra_error_on_compile_is_a_pipeline_fault(tmp_path):
    with pytest.raises(vs._Fault, match="infrastructure"):
        run(tmp_path, FakeEngine(GOOD, compile_status="infra_error"))


def test_compile_error_makes_every_case_reference_invalid_and_fails(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, compile_status="compile_error"), mutants=[])
    assert {c["verdict"] for c in rep["baseline"]["cases"]} == {"REFERENCE_INVALID"} and rep["ok"] is False


def test_input_files_are_written_byte_exact(tmp_path):
    run(tmp_path, FakeEngine(GOOD), mutants=[], repeat=1)
    assert (tmp_path / "w" / "inputs" / "BV-002.dat").read_bytes() == b"000100000\n"   # LF, no CRLF


def test_report_has_no_volatile_fields_and_verdict_hash_is_reproducible(tmp_path):
    a = run(tmp_path / "a", FakeEngine(GOOD))
    b = run(tmp_path / "b", FakeEngine(GOOD))
    text = json.dumps(a)
    assert "duration" not in text and str(tmp_path) not in text
    assert a["verdicts_sha256"] == b["verdicts_sha256"] and json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    c = run(tmp_path / "c", FakeEngine(dict(GOOD, **{"premium_gt.py": lambda n, t: n >= t})))
    assert c["verdicts_sha256"] != a["verdicts_sha256"]


def test_fingerprint_ignores_duration_run_id_and_paths_but_not_content(tmp_path):
    eng = FakeEngine(GOOD)
    f = tmp_path / "i.dat"
    f.write_bytes(b"000100000\n")
    a = eng.run_python_case("x.py", 1, f, "r", "c")
    b = eng.run_python_case("x.py", 1, f, "r", "c")
    assert a.duration_ms != b.duration_ms and vs.fingerprint(a) == vs.fingerprint(b)
    c = eng.run_python_case("x.py", 1, f, "r", "c")
    c.stdout_sha256 = hashlib.sha256(b"different bytes").hexdigest()      # the identity of stdout is its byte hash
    assert vs.fingerprint(a) != vs.fingerprint(c)


def test_cases_file_validation(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"cases": [{"case_id": "A", "input_text": "x"}, {"case_id": "A", "input_text": "y"}]}))
    with pytest.raises(ValueError, match="duplicate"):
        vs.load_cases(p)
    p.write_text(json.dumps({"cases": [{"case_id": "..", "input_text": "x"}]}))
    with pytest.raises(ValueError):
        vs.load_cases(p)


def test_shipped_mutant_files_really_differ_from_the_baseline():
    base = (DATA / "premium_candidate.py").read_text()
    for m in mutants():
        assert m.path.read_text() != base, m.path


def test_render_mentions_survivors_and_result(tmp_path):
    text = vs.render(run(tmp_path, FakeEngine(GOOD)))
    assert "mutants: 3/4 detected" in text and "premium_equiv.py" in text and "RESULT: OK" in text


# ================= review round: repeat runs must not corrupt evidence ===================================

def stable_file(impl, case_id, n):
    return b"A\nB\n"


def varying_file(impl, case_id, n):
    return f"run {n}\n".encode()


def only(side, fn):
    return lambda impl, case_id, n: fn(impl, case_id, n) if impl == side else stable_file(impl, case_id, n)


def case(rep, name="BV-001", cand="baseline"):
    r = rep["baseline"] if cand == "baseline" else next(m for m in rep["mutation"]["mutants"] if m["file"] == cand)
    return next(c for c in r["cases"] if c["case_id"] == name)


def test_stable_output_files_match_across_repeats(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, outdir=tmp_path / "e", file_fn=stable_file), mutants=[])
    assert rep["ok"] and case(rep)["verdict"] == "MATCH" and rep["unstable_runs"] == []


def test_unstable_cobol_output_file_is_reported_not_a_pipeline_fault(tmp_path):
    """REGRESSION: repeats overwrote the reference file, so compare() saw a changed hash and raised ComparatorError."""
    eng = FakeEngine(GOOD, outdir=tmp_path / "e", file_fn=only("cobol", varying_file))
    rep = run(tmp_path, eng, mutants=[])                       # must NOT raise
    d = case(rep)["determinism"]
    assert d["cobol_stable"] is False and d["python_stable"] is True
    assert d["cobol_unstable_fields"] == ["output_files:o.txt"]
    assert rep["all_runs_stable"] is False and rep["ok"] is False
    assert {"candidate": "premium_candidate.py", "case_id": "BV-001", "side": "cobol",
            "fields": ["output_files:o.txt"]} in rep["unstable_runs"]
    # the verdict comes from the FIRST run, whose files were preserved: cobol 'run 1' vs python's stable content
    assert case(rep)["verdict"] == "MISMATCH_FILE"


def test_unstable_python_output_file_is_reported_not_a_pipeline_fault(tmp_path):
    eng = FakeEngine(GOOD, outdir=tmp_path / "e", file_fn=only("python", varying_file))
    rep = run(tmp_path, eng, mutants=[])
    d = case(rep)["determinism"]
    assert d["python_stable"] is False and d["cobol_stable"] is True
    assert d["python_unstable_fields"] == ["output_files:o.txt"]
    assert rep["ok"] is False and any(u["side"] == "python" for u in rep["unstable_runs"])


def test_first_run_artifacts_are_preserved_after_repeats_overwrite_the_working_files(tmp_path):
    eng = FakeEngine(GOOD, outdir=tmp_path / "e", file_fn=varying_file)
    rep = run(tmp_path, eng, mutants=[], repeat=3)
    ref_copy = tmp_path / "w" / "artifacts" / "reference" / "BV-001" / "o.txt"
    assert ref_copy.read_bytes() == b"run 1\n"                                  # the first call's content
    assert (tmp_path / "e" / "cobol" / "BV-001" / "o.txt").read_bytes() == b"run 3\n"   # working file moved on
    py_copy = tmp_path / "w" / "artifacts" / "v1-premium_candidate" / "BV-001" / "o.txt"
    assert py_copy.read_bytes() == b"run 1\n"                                    # candidate evidence kept too
    assert case(rep)["verdict"] == "MATCH"                                       # run 1 vs run 1 (python also run 1)
    # every verdict is MATCH, yet the run fails ONLY because the repeats disagree
    assert rep["baseline_all_match"] is True and rep["all_runs_stable"] is False and rep["ok"] is False
    assert {(u["side"], u["case_id"]) for u in rep["unstable_runs"]} >= {("cobol", "BV-001"), ("python", "BV-001")}


def test_unstable_stdout_names_the_field(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, flaky=("python", "BV-001")), mutants=[])
    assert case(rep)["determinism"]["python_unstable_fields"] == ["stdout"]
    assert "UNSTABLE PYTHON run" in vs.render(rep)


def test_unstable_reference_is_visible_in_render_and_fails_the_run(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, flaky=("cobol", "BV-002")), mutants=[])
    text = vs.render(rep)
    assert "UNSTABLE COBOL run" in text and "RESULT: FAILED" in text


def test_different_invalid_utf8_stdout_between_implementations_is_a_mismatch_in_the_pipeline(tmp_path):
    raw = lambda impl, case_id, n: b"PREMIUM-FLAG=\xff\n" if impl == "cobol" else b"PREMIUM-FLAG=\xfe\n"
    rep = run(tmp_path, FakeEngine(GOOD, raw_fn=raw), mutants=[], repeat=1)
    assert {c["verdict"] for c in rep["baseline"]["cases"]} == {"MISMATCH_OUTPUT"} and rep["ok"] is False


def test_report_is_marked_provisional_and_lists_open_decisions(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD), mutants=[], repeat=1)
    assert rep["provisional"] is True and rep["verdict_schema_version"].endswith("draft")
    assert {d["id"] for d in rep["open_decisions"]} >= {"D1", "D2", "D6", "D7", "D8", "D9"}
    assert "PROVISIONAL" in vs.render(rep)


def test_preserve_artifacts_fault_when_file_changed_before_copy(tmp_path):
    f = tmp_path / "o.txt"
    f.write_bytes(b"A")
    r = FakeEngine(GOOD)._res("cobol", "ok", "x\n", tmp_path / "i.dat" if (tmp_path / "i.dat").write_bytes(b"i") else None, "c")
    r = r.model_copy(update={"output_files": [OutputFile(name="o.txt", sha256="0" * 64, size=1, path=str(f))]})
    with pytest.raises(vs._Fault, match="changed before"):
        vs.preserve_artifacts(r, tmp_path / "keep")


# ================= review round 3: determinism must use the exact stdout bytes ============================

SAME_TEXT_A, SAME_TEXT_B = b"PREMIUM-FLAG=\xff\n", b"PREMIUM-FLAG=\xfe\n"


def test_premise_the_two_sequences_decode_to_identical_text():
    assert SAME_TEXT_A.decode("utf-8", "replace") == SAME_TEXT_B.decode("utf-8", "replace")


def alternating(impl_name):
    """The named side emits \xff on the first call and \xfe on every later call; the other side is constant."""
    def fn(impl, case_id, n):
        if impl != impl_name:
            return SAME_TEXT_A
        return SAME_TEXT_A if n == 1 else SAME_TEXT_B
    return fn


@pytest.mark.parametrize("side", ["cobol", "python"])
def test_repeats_with_different_invalid_utf8_but_same_replacement_text_are_unstable(tmp_path, side):
    """REGRESSION: fingerprint() used the decoded text, so these runs looked identical."""
    rep = run(tmp_path, FakeEngine(GOOD, raw_fn=alternating(side)), mutants=[], repeat=3)
    d = case(rep, "BV-001")["determinism"]
    assert d[f"{side}_stable"] is False and d[f"{side}_unstable_fields"] == ["stdout"]
    assert rep["all_runs_stable"] is False and rep["ok"] is False
    assert {u["side"] for u in rep["unstable_runs"]} == {side}


def test_identical_invalid_utf8_across_repeats_is_stable(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, raw_fn=lambda i, c, n: SAME_TEXT_A), mutants=[], repeat=3)
    assert rep["all_runs_stable"] is True and rep["unstable_runs"] == []
    assert rep["byte_level_determinism_verified"] is True


def test_fingerprint_distinguishes_invalid_sequences_with_equal_text(tmp_path):
    eng = FakeEngine(GOOD, raw_fn=lambda i, c, n: SAME_TEXT_A if n == 1 else SAME_TEXT_B)
    f = tmp_path / "i.dat"
    f.write_bytes(b"000100000\n")
    a, b = eng.run_python_case("x.py", 1, f, "r", "c"), eng.run_python_case("x.py", 1, f, "r", "c")
    assert a.stdout == b.stdout                                  # the lossy text is identical...
    assert vs.fingerprint(a) != vs.fingerprint(b)                # ...the fingerprint is not
    assert vs.unstable_fields(a, [b]) == ["stdout"]


def test_summary_reports_the_hash_of_the_exact_bytes_for_schema_1_1(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, raw_fn=lambda i, c, n: SAME_TEXT_A), mutants=[], repeat=1)
    cobol = case(rep, "BV-001")["cobol"]
    assert cobol["stdout_sha256"] == hashlib.sha256(SAME_TEXT_A).hexdigest()          # NOT the hash of the lossy text
    assert cobol["stdout_sha256"] != hashlib.sha256(SAME_TEXT_A.decode("utf-8", "replace").encode()).hexdigest()
    assert cobol["stdout_byte_exact"] is True and "legacy_lossy_text_sha256" not in cobol


def test_two_invalid_sequences_have_different_summary_hashes(tmp_path):
    a = run(tmp_path / "a", FakeEngine(GOOD, raw_fn=lambda i, c, n: SAME_TEXT_A), mutants=[], repeat=1)
    b = run(tmp_path / "b", FakeEngine(GOOD, raw_fn=lambda i, c, n: SAME_TEXT_B), mutants=[], repeat=1)
    assert case(a, "BV-001")["cobol"]["stdout_sha256"] != case(b, "BV-001")["cobol"]["stdout_sha256"]


def test_legacy_1_0_results_are_labelled_and_byte_level_determinism_is_unverified(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD, legacy=True), mutants=[], repeat=2)
    c = case(rep, "BV-001")
    assert c["cobol"]["stdout_byte_exact"] is False and c["cobol"]["stdout_sha256"] is None
    assert c["cobol"]["legacy_lossy_text_sha256"] == hashlib.sha256(b"PREMIUM-FLAG=N\n").hexdigest()   # BV-001 -> N
    assert c["determinism"]["stdout_byte_exact"] is False
    assert rep["byte_level_determinism_verified"] is False
    assert "byte-level stdout determinism is NOT verified" in vs.render(rep)


def test_legacy_1_0_cannot_detect_the_invalid_utf8_difference_and_says_so(tmp_path):
    """Documents the limitation instead of hiding it: with 1.0 data the two sequences look identical."""
    rep = run(tmp_path, FakeEngine(GOOD, legacy=True, raw_fn=alternating("python")), mutants=[], repeat=3)
    assert case(rep, "BV-001")["determinism"]["python_stable"] is True        # undetectable from decoded text
    assert rep["byte_level_determinism_verified"] is False                    # ...and the report admits it


def test_1_1_results_show_no_byte_level_warning(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD), mutants=[], repeat=1)
    assert rep["byte_level_determinism_verified"] is True
    assert "NOT verified" not in vs.render(rep)


# ================= the fourth mutant: high-order digit dropped ===========================================

NON_EQUIVALENT = {"premium_gt.py", "premium_scale.py", "premium_highdigit.py"}


def test_manifest_classification_is_exactly_three_defects_and_one_equivalent():
    ms = {m.path.name: m for m in mutants()}
    assert {n for n, m in ms.items() if not m.expected_equivalent} == NON_EQUIVALENT
    assert {n for n, m in ms.items() if m.expected_equivalent} == {"premium_equiv.py"}


def test_highdigit_is_detected_only_by_the_added_high_digit_case(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD), repeat=1)
    r = next(x for x in rep["mutation"]["mutants"] if x["file"] == "premium_highdigit.py")
    assert r["detected"] and r["detected_by"] == ["ED-HIGH"] and not r["expected_equivalent"]
    assert next(c for c in r["cases"] if c["case_id"] == "ED-HIGH")["verdict"] == "MISMATCH_OUTPUT"


def test_without_the_added_case_the_mutant_survives_and_the_run_fails(tmp_path):
    """Why ED-HIGH exists: the original five cases cannot see this defect. A surviving non-equivalent mutant is
    'unexpected' and fails the run, so dropping the case (or mis-marking the mutant equivalent) cannot go unnoticed."""
    old_cases = [c for c in vs.load_cases(DATA / "premium_cases.json") if c.case_id != "ED-HIGH"]
    assert len(old_cases) == 5
    rep = vs.run_verification(FakeEngine(GOOD), DATA / "premium.cbl", DATA / "premium_candidate.py", old_cases,
                              tmp_path / "w", mutants=mutants(), repeat=1)
    r = next(x for x in rep["mutation"]["mutants"] if x["file"] == "premium_highdigit.py")
    assert r["detected"] is False
    assert "premium_highdigit.py" in rep["mutation"]["unexpected"] and rep["ok"] is False


def test_highdigit_mutant_that_behaves_like_the_original_is_not_accepted_as_a_detection(tmp_path):
    rep = run(tmp_path, FakeEngine(dict(GOOD, **{"premium_highdigit.py": lambda n, t: n >= t})))
    assert "premium_highdigit.py" in rep["mutation"]["unexpected"] and rep["ok"] is False


def test_equivalent_mutant_is_not_counted_as_a_detection(tmp_path):
    rep = run(tmp_path, FakeEngine(GOOD))
    detected = {r["file"] for r in rep["mutation"]["mutants"] if r["detected"]}
    assert detected == NON_EQUIVALENT and "premium_equiv.py" not in detected
    assert rep["mutation"]["undetected_needing_triage"] == ["premium_equiv.py"]


def test_marking_highdigit_equivalent_would_hide_nothing_it_is_flagged_as_unexpected(tmp_path):
    ms = [vs.Mutant(m.path, m.operator, m.description, True if m.path.name == "premium_highdigit.py" else m.expected_equivalent)
          for m in mutants()]
    rep = run(tmp_path, FakeEngine(GOOD), mutants=ms)
    assert "premium_highdigit.py" in rep["mutation"]["unexpected"]    # detected although declared equivalent
    assert rep["ok"] is False


def test_highdigit_file_differs_from_the_baseline_only_in_the_read_width():
    base = (DATA / "premium_candidate.py").read_text().splitlines()
    mut = (DATA / "mutants" / "premium_highdigit.py").read_text().splitlines()
    changed = [(a, b) for a, b in zip(base, mut) if a != b]
    assert len(base) == len(mut) and len(changed) == 1 and "line[1:]" in changed[0][1]


def test_added_case_is_the_single_high_digit_record():
    c = next(x for x in vs.load_cases(DATA / "premium_cases.json") if x.case_id == "ED-HIGH")
    assert c.data == b"100000000\n"

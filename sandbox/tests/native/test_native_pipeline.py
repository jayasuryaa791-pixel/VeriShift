"""NATIVE end-to-end of the verification pipeline: real `cobc`-built COBOL, real Python, real comparator.

NO container and NO isolation: a small test-only engine runs the programs as plain subprocesses with the same
environment variables the container commands use. It shows the pipeline logic works on REAL program output;
it says nothing about Docker. Skipped without cobc; POSIX only (it uses the same shell-free subprocess calls,
but is untested on Windows).
"""
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import run_case as rc
import verify_sample as vs
from app.schemas.runner import RunnerResult

pytestmark = [pytest.mark.native, pytest.mark.skipif(os.name != "posix", reason="POSIX only (untested elsewhere)")]
HARNESS = Path(rc.DEFAULT_HARNESS_DIR)


class NativeEngine:
    def __init__(self, work):
        self.cfg = rc.RunnerConfig()
        self.work = Path(work)

    def compile_cobol(self, src):
        out = self.work / "bin"
        out.mkdir(parents=True, exist_ok=True)
        cp = subprocess.run(["cobc", "-x", "-o", str(out / "prog"), str(src)], capture_output=True, text=True)
        return rc.CompileOutcome("ok" if cp.returncode == 0 else "compile_error", ["-x"], "", str(out),
                                 "native-cobc", cp.stderr)

    def _result(self, impl, cp, input_file, case_id, outdir, version=None, meta=None):
        o = rc.ContainerOutcome(exit_code=cp.returncode, stdout=cp.stdout, stderr=cp.stderr)
        status, code = rc.map_status(impl, o, rc.read_uncaught(meta) if meta else None)
        files = rc.list_output_files(outdir, 10_000_000)
        return RunnerResult(**rc.stdout_fields(cp.stdout), run_id="r", case_id=case_id, impl=impl,
                            code_version=version, status=status, exit_code=code,
                            stderr=cp.stderr.decode(), stdout_truncated=False,
                            stderr_truncated=False, output_files=files,
                            input_sha256=hashlib.sha256(Path(input_file).read_bytes()).hexdigest(), duration_ms=0,
                            image_digest="native", limits=self.cfg.limits())

    def run_cobol_case(self, comp, input_file, run_id, case_id):
        out = rc._fresh_dir(self.work / "cases" / case_id / "cobol")      # reused by every repeat, like the engine
        env = {"LANG": "C", "TZ": "UTC", "DD_INFILE": str(input_file)}
        cp = subprocess.run([str(Path(comp.bin_dir) / "prog")], env=env, cwd=out, capture_output=True)
        return self._result("cobol", cp, input_file, case_id, out)

    def run_python_case(self, code, version, input_file, run_id, case_id):
        base = self.work / "cases" / case_id / f"py{version}"
        out, meta = rc._fresh_dir(base / "out"), rc._fresh_dir(base / "meta")
        env = {"LANG": "C", "TZ": "UTC", "PYTHONPATH": str(HARNESS), "VERISHIFT_INPUT": str(input_file),
               "VERISHIFT_OUTPUT_DIR": str(out), "VERISHIFT_META_DIR": str(meta), "PATH": os.environ["PATH"]}
        cp = subprocess.run([sys.executable, "-B", str(HARNESS / "verishift_run.py"), str(code)], env=env, cwd=out,
                            capture_output=True)
        return self._result("python", cp, input_file, case_id, out, version, meta)


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    if not shutil.which("cobc"):
        pytest.skip("cobc missing")
    work = tmp_path_factory.mktemp("pipe")
    return vs.run_verification(NativeEngine(work), vs.DATA / "premium.cbl", vs.DATA / "premium_candidate.py",
                               vs.load_cases(vs.DATA / "premium_cases.json"), work,
                               mutants=vs.load_mutants(vs.DATA / "mutants" / "mutants.json"), repeat=3)


def test_baseline_matches_real_cobol_on_every_case(report):
    assert [c["verdict"] for c in report["baseline"]["cases"]] == ["MATCH"] * 6
    assert report["all_runs_stable"] is True and report["ok"] is True


def test_real_cobol_output_is_what_the_comparator_saw(report):
    c = {x["case_id"]: x for x in report["baseline"]["cases"]}
    assert c["BV-001"]["cobol"]["stdout_sha256"] == hashlib.sha256(b"PREMIUM-FLAG=N\n").hexdigest()
    assert c["BV-002"]["cobol"]["stdout_sha256"] == hashlib.sha256(b"PREMIUM-FLAG=Y\n").hexdigest()


def test_mutants_detected_as_expected_with_real_programs(report):
    m = report["mutation"]
    by = {r["file"]: r for r in m["mutants"]}
    assert by["premium_gt.py"]["detected_by"] == ["BV-002"]
    assert by["premium_scale.py"]["detected"] and not by["premium_equiv.py"]["detected"]
    assert by["premium_highdigit.py"]["detected_by"] == ["ED-HIGH"]
    assert m["unexpected"] == [] and (m["total"], m["detected"]) == (4, 3)
    assert {r["file"] for r in m["mutants"] if r["detected"]} == {"premium_gt.py", "premium_scale.py", "premium_highdigit.py"}


def test_field_level_diff_on_real_output(tmp_path):
    work = tmp_path
    rep = vs.run_verification(NativeEngine(work), vs.DATA / "premium.cbl", vs.DATA / "mutants" / "premium_gt.py",
                              vs.load_cases(vs.DATA / "premium_cases.json"), work, repeat=1,
                              layout=[vs.FieldSpec("PREMIUM-FLAG", 13, 1)])
    d = next(c for c in rep["baseline"]["cases"] if c["case_id"] == "BV-002")["differences"][0]
    assert [(f["field"], f["expected"], f["actual"]) for f in d["fields"]] == [("PREMIUM-FLAG", "Y", "N")]


# ---- review round: REAL programs, invalid UTF-8 and unstable files ----------------------------------------

BAD_COBOL = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. BADOUT.
       PROCEDURE DIVISION.
           DISPLAY "FLAG=" X"FF"
           STOP RUN.
"""


def _py(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body)
    return p


def _cases(tmp_path):
    return [vs.Case("C1", b"000100000\n", "any")]


def test_real_cobol_invalid_byte_vs_different_invalid_byte_from_python_is_a_mismatch(tmp_path):
    """REGRESSION against the lossy-text comparison: \xff and \xfe both decode to U+FFFD."""
    cbl = tmp_path / "bad.cbl"
    cbl.write_text(BAD_COBOL)
    same = _py(tmp_path, "same.py", "import sys\nsys.stdout.buffer.write(b'FLAG=\\xff\\n')\n")
    other = _py(tmp_path, "other.py", "import sys\nsys.stdout.buffer.write(b'FLAG=\\xfe\\n')\n")
    ok = vs.run_verification(NativeEngine(tmp_path / "a"), cbl, same, _cases(tmp_path), tmp_path / "a", repeat=2)
    bad = vs.run_verification(NativeEngine(tmp_path / "b"), cbl, other, _cases(tmp_path), tmp_path / "b", repeat=2)
    assert ok["baseline"]["cases"][0]["verdict"] == "MATCH"
    assert bad["baseline"]["cases"][0]["verdict"] == "MISMATCH_OUTPUT"
    assert ok["baseline"]["cases"][0]["cobol"]["stdout_sha256"] == bad["baseline"]["cases"][0]["cobol"]["stdout_sha256"]


def test_real_python_output_file_that_changes_between_runs_is_reported_unstable(tmp_path):
    cand = _py(tmp_path, "rnd.py", "import os, verishift_io\n"
               "with verishift_io.open_output('o.txt') as f:\n    f.write(os.urandom(8).hex() + '\\n')\n"
               "print('PREMIUM-FLAG=Y')\n")
    rep = vs.run_verification(NativeEngine(tmp_path / "w"), vs.DATA / "premium.cbl", cand, _cases(tmp_path),
                              tmp_path / "w", repeat=3)
    d = rep["baseline"]["cases"][0]["determinism"]
    assert d["python_stable"] is False and d["python_unstable_fields"] == ["output_files:o.txt"]
    assert d["cobol_stable"] is True and rep["ok"] is False
    assert rep["baseline"]["cases"][0]["verdict"] == "MISMATCH_FILE"      # python wrote a file COBOL did not


def test_real_python_that_alternates_invalid_bytes_between_runs_is_detected_as_unstable(tmp_path):
    """REGRESSION: \xff then \xfe decode to the same text, so a text-based fingerprint called this deterministic."""
    cbl = tmp_path / "bad.cbl"
    cbl.write_text(BAD_COBOL)
    counter = tmp_path / "counter"
    cand = _py(tmp_path, "alt.py",
               f"import sys\nfrom pathlib import Path\nc = Path({str(counter)!r})\n"
               "n = int(c.read_text()) if c.exists() else 0\nc.write_text(str(n + 1))\n"
               "sys.stdout.buffer.write(b'FLAG=\\xff\\n' if n == 0 else b'FLAG=\\xfe\\n')\n")
    rep = vs.run_verification(NativeEngine(tmp_path / "w"), cbl, cand, _cases(tmp_path), tmp_path / "w", repeat=3)
    c = rep["baseline"]["cases"][0]
    assert c["verdict"] == "MATCH"                                        # the first run really equals the COBOL output
    assert c["determinism"]["python_stable"] is False and c["determinism"]["python_unstable_fields"] == ["stdout"]
    assert c["determinism"]["cobol_stable"] is True and rep["ok"] is False
    assert c["python"]["stdout_sha256"] == c["cobol"]["stdout_sha256"]     # first run's exact bytes = the reference's


def test_real_programs_highdigit_mutant_survives_the_original_five_cases(tmp_path):
    """REAL cobc + real Python: the gap the added case closes. Without ED-HIGH the defect is invisible."""
    five = [c for c in vs.load_cases(vs.DATA / "premium_cases.json") if c.case_id != "ED-HIGH"]
    rep = vs.run_verification(NativeEngine(tmp_path), vs.DATA / "premium.cbl", vs.DATA / "premium_candidate.py", five,
                              tmp_path, mutants=vs.load_mutants(vs.DATA / "mutants" / "mutants.json"), repeat=1)
    r = next(x for x in rep["mutation"]["mutants"] if x["file"] == "premium_highdigit.py")
    assert r["detected"] is False and "premium_highdigit.py" in rep["mutation"]["unexpected"]


def test_real_programs_highdigit_field_level_evidence(tmp_path):
    rep = vs.run_verification(NativeEngine(tmp_path), vs.DATA / "premium.cbl", vs.DATA / "mutants" / "premium_highdigit.py",
                              vs.load_cases(vs.DATA / "premium_cases.json"), tmp_path, repeat=1,
                              layout=[vs.FieldSpec("PREMIUM-FLAG", 13, 1)])
    bad = [c for c in rep["baseline"]["cases"] if c["verdict"] != "MATCH"]
    assert [c["case_id"] for c in bad] == ["ED-HIGH"]
    f = bad[0]["differences"][0]["fields"][0]
    assert (f["field"], f["expected"], f["actual"]) == ("PREMIUM-FLAG", "Y", "N")

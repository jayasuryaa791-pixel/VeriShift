"""Unit tests of the comparator (pure logic; no Docker). Results are built by hand, so these prove the RULES of
plan 6.4 as implemented here, not the behaviour of real COBOL or Python runs."""
import base64
import hashlib
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.schemas.runner import Limits, OutputFile, RunnerResult  # noqa: E402
from app.schemas.verdict import Comparison  # noqa: E402
from app.services.comparator import ComparatorError, FieldSpec, compare, summarise  # noqa: E402

SHA = hashlib.sha256(b"input").hexdigest()


def result(impl, *, status="ok", exit_code=0, stdout="PREMIUM-FLAG=Y\n", stderr="", files=(), case="BV-002",
           input_sha=SHA, raw=None, legacy=False, run_id="r1", **kw):
    """Schema 1.1 by default. `raw` = exact stdout bytes (use for invalid UTF-8); `legacy=True` builds a 1.0 result."""
    extra = {}
    if not legacy:
        data = raw if raw is not None else stdout.encode("utf-8")
        stdout = data.decode("utf-8", errors="replace")
        extra = {"schema_version": "1.1", "stdout_sha256": hashlib.sha256(data).hexdigest(),
                 "stdout_raw_b64": base64.b64encode(data).decode() if raw is not None else None}
    return RunnerResult(
        run_id=run_id, case_id=case, impl=impl, code_version=None if impl == "cobol" else 1, status=status,
        exit_code=exit_code, stdout=stdout, stderr=stderr, stdout_truncated=False, stderr_truncated=False, **extra,
        output_files=list(files), input_sha256=input_sha, duration_ms=1, image_digest="sha256:x",
        limits=Limits(timeout_s=10, memory_mb=256, cpus=1, pids=64), **kw)


def cob(**kw):
    return result("cobol", **kw)


def py(**kw):
    return result("python", **kw)


def verdict(c, p, **kw):
    return compare(c, p, **kw).verdict


def checks(cmp):
    return {c.name: c.outcome for c in cmp.checks}


def write_file(tmp_path, name, data: bytes, sub):
    d = tmp_path / sub
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_bytes(data)
    return OutputFile(name=name, sha256=hashlib.sha256(data).hexdigest(), size=len(data), path=str(p))


# ---- the plan's worked example ---------------------------------------------------

@pytest.mark.parametrize("cobol_flag,py_flag,expected", [
    ("N", "N", "MATCH"),                 # BV-001 999.99
    ("Y", "N", "MISMATCH_OUTPUT"),       # BV-002 1000.00 with the >= -> > bug
    ("Y", "Y", "MATCH"),                 # BV-003 1000.01
])
def test_plan_6_6_worked_example(cobol_flag, py_flag, expected):
    assert verdict(cob(stdout=f"PREMIUM-FLAG={cobol_flag}\n"), py(stdout=f"PREMIUM-FLAG={py_flag}\n")) == expected


def test_field_level_diff_matches_plan_wording():
    layout = [FieldSpec("PREMIUM-FLAG", 13, 1)]
    c = compare(cob(stdout="PREMIUM-FLAG=Y\n"), py(stdout="PREMIUM-FLAG=N\n"), layout=layout)
    d = c.differences[0]
    assert (d.source, d.line, d.expected, d.actual) == ("stdout", 1, "PREMIUM-FLAG=Y", "PREMIUM-FLAG=N")
    assert [(f.field, f.expected, f.actual) for f in d.fields] == [("PREMIUM-FLAG", "Y", "N")]


def test_diff_without_layout_has_no_fields_but_has_line():
    d = compare(cob(stdout="a\nb\n"), py(stdout="a\nc\n")).differences[0]
    assert d.line == 2 and d.fields == []


# ---- rule order and each verdict ------------------------------------------------------

def test_exact_match_records_every_check():
    c = compare(cob(), py())
    assert c.verdict == "MATCH"
    assert checks(c) == {"input_hash": "pass", "infrastructure": "pass", "reference_validity": "pass",
                         "termination": "pass", "return_code": "pass", "stdout": "pass", "files": "pass",
                         "stderr": "pass"}
    Comparison.model_validate(c.model_dump())


@pytest.mark.parametrize("side", ["cobol", "python"])
def test_infra_error_on_either_side(side):
    c = {"cobol": cob(), "python": py()}
    c[side] = result(side, status="infra_error", exit_code=None)
    cmp = compare(c["cobol"], c["python"])
    assert cmp.verdict == "INFRA_ERROR" and checks(cmp)["return_code"] == "skipped"


def test_cobol_infra_error_is_infra_not_reference_invalid():
    assert verdict(cob(status="infra_error", exit_code=None), py()) == "INFRA_ERROR"


@pytest.mark.parametrize("status", ["compile_error", "runtime_error", "timeout", "output_limit"])
def test_unusable_reference(status):
    assert verdict(cob(status=status, exit_code=None), py()) == "REFERENCE_INVALID"


def test_reference_with_intended_nonzero_exit_is_valid():
    assert verdict(cob(exit_code=3), py(exit_code=3)) == "MATCH"


@pytest.mark.parametrize("pstatus,expected", [("timeout", "PY_TIMEOUT"), ("output_limit", "PY_OUTPUT_LIMIT"),
                                              ("runtime_error", "PY_RUNTIME_ERROR")])
def test_python_termination_failures(pstatus, expected):
    assert verdict(cob(), py(status=pstatus, exit_code=None)) == expected


def test_python_crash_with_same_exit_code_as_intended_cobol_exit_is_not_a_match():
    # The reason PY_RUNTIME_ERROR exists: COBOL exits 1 on purpose, Python raised (exit 1).
    cmp = compare(cob(exit_code=1, stdout=""), py(status="runtime_error", exit_code=1, stdout=""))
    assert cmp.verdict == "PY_RUNTIME_ERROR"


def test_reference_validity_beats_python_termination():
    assert verdict(cob(status="timeout", exit_code=None), py(status="timeout", exit_code=None)) == "REFERENCE_INVALID"


def test_exit_code_mismatch():
    assert verdict(cob(exit_code=0), py(exit_code=3)) == "MISMATCH_EXIT"


def test_exit_mismatch_still_records_output_evidence():
    c = compare(cob(exit_code=0, stdout="a\n"), py(exit_code=1, stdout="b\n"))
    assert c.verdict == "MISMATCH_EXIT"                       # first failure in plan order
    assert checks(c)["stdout"] == "fail" and c.differences    # but the output diff is still reported


def test_ok_result_without_exit_code_cannot_even_be_built():
    with pytest.raises(ValidationError, match="exit_code"):
        cob(exit_code=None)


# ---- stdout normalisation ------------------------------------------------------------

@pytest.mark.parametrize("a,b", [
    ("x\n", "x\r\n"), ("x\n", "x\r"), ("x  \n", "x\n"), ("a \nb\n", "a\nb \n"), ("x\r\ny\r\n", "x\ny\n"),
])
def test_whitespace_only_is_reported_separately(a, b):
    c = compare(cob(stdout=a), py(stdout=b))
    assert c.verdict == "MATCH_WHITESPACE_ONLY"
    assert checks(c)["stdout"] == "normalised_only" and c.differences[0].whitespace_only


@pytest.mark.parametrize("a,b", [
    ("x\n", "x"),            # missing final newline is NOT normalised
    ("x\n", "x\n\n"),
    (" x\n", "x\n"),         # leading spaces matter
    ("x\ty\n", "x y\n"),     # tabs are not spaces
    ("x\n", "X\n"),
    ("x \ny\n", "x\nz\n"),
])
def test_real_differences_are_not_normalised_away(a, b):
    assert verdict(cob(stdout=a), py(stdout=b)) == "MISMATCH_OUTPUT"


def test_prefix_output_reports_end_of_output():
    d = compare(cob(stdout="a\nb\n"), py(stdout="a\n")).differences[0]
    assert d.line == 2


def test_normalisation_rules_are_listed_in_the_result():
    assert any("trailing spaces" in r for r in compare(cob(), py()).normalisation)


# ---- output files -----------------------------------------------------------------------

def test_files_identical_hash_need_no_read(tmp_path):
    f = write_file(tmp_path, "o.txt", b"A\n", "c")
    g = write_file(tmp_path, "o.txt", b"A\n", "p")
    boom = lambda _f: (_ for _ in ()).throw(AssertionError("must not read"))
    assert compare(cob(files=[f]), py(files=[g]), read_file=boom).verdict == "MATCH"


def test_file_content_differs(tmp_path):
    f, g = write_file(tmp_path, "o.txt", b"A\nB\n", "c"), write_file(tmp_path, "o.txt", b"A\nX\n", "p")
    c = compare(cob(files=[f]), py(files=[g]))
    assert c.verdict == "MISMATCH_FILE" and c.differences[0].source == "file" and c.differences[0].line == 2


def test_file_whitespace_only(tmp_path):
    f, g = write_file(tmp_path, "o.txt", b"A\r\n", "c"), write_file(tmp_path, "o.txt", b"A \n", "p")
    assert compare(cob(files=[f]), py(files=[g])).verdict == "MATCH_WHITESPACE_ONLY"


def test_file_missing_on_python_side(tmp_path):
    f = write_file(tmp_path, "o.txt", b"A\n", "c")
    c = compare(cob(files=[f]), py())
    assert c.verdict == "MISMATCH_FILE" and "missing on python side" in c.checks[-2].detail


def test_extra_file_on_python_side_is_mismatch(tmp_path):
    g = write_file(tmp_path, "extra.txt", b"A\n", "p")
    c = compare(cob(), py(files=[g]))
    assert c.verdict == "MISMATCH_FILE" and "unexpected extra" in [x for x in c.checks if x.name == "files"][0].detail


def test_stdout_mismatch_outranks_file_mismatch(tmp_path):
    f = write_file(tmp_path, "o.txt", b"A\n", "c")
    assert verdict(cob(stdout="a\n", files=[f]), py(stdout="b\n")) == "MISMATCH_OUTPUT"


def test_file_changed_after_the_run_is_a_pipeline_fault_not_a_verdict(tmp_path):
    f, g = write_file(tmp_path, "o.txt", b"A\n", "c"), write_file(tmp_path, "o.txt", b"B\n", "p")
    Path(g.path).write_bytes(b"tampered\n")
    with pytest.raises(ComparatorError, match="no longer matches"):
        compare(cob(files=[f]), py(files=[g]))


def test_unreadable_file_is_a_pipeline_fault(tmp_path):
    f, g = write_file(tmp_path, "o.txt", b"A\n", "c"), write_file(tmp_path, "o.txt", b"B\n", "p")
    Path(g.path).unlink()
    with pytest.raises(ComparatorError, match="cannot read"):
        compare(cob(files=[f]), py(files=[g]))


# ---- stderr -----------------------------------------------------------------------------

def test_stderr_is_not_compared():
    assert verdict(cob(stderr="libcob: warning: x"), py(stderr="")) == "MATCH"


def test_python_stderr_on_passing_case_is_a_warning_only():
    c = compare(cob(), py(stderr="DeprecationWarning ..."))
    assert c.verdict == "MATCH" and c.warnings and checks(c)["stderr"] == "warning"


def test_python_stderr_on_failing_case_adds_no_warning():
    assert compare(cob(stdout="a\n"), py(stdout="b\n", stderr="x")).warnings == []


# ---- refusals (raise, never a verdict) -----------------------------------------------------

def test_refuses_different_input_hashes():
    with pytest.raises(ComparatorError, match="input_sha256"):
        compare(cob(), py(input_sha="f" * 64))


def test_refuses_swapped_or_mismatched_inputs():
    with pytest.raises(ComparatorError):
        compare(py(), cob())
    with pytest.raises(ComparatorError, match="case_id"):
        compare(cob(case="A"), py(case="B"))


def test_refuses_truncated_ok_result():
    bad = cob()
    bad.stdout_truncated = True
    with pytest.raises(ComparatorError, match="truncated"):
        compare(bad, py())


def test_refuses_python_compile_error():
    with pytest.raises(ComparatorError):
        compare(cob(), py(status="compile_error", exit_code=None))


# ---- summary -------------------------------------------------------------------------------

def test_summary_excludes_reference_invalid_and_keeps_whitespace_separate():
    cs = [compare(cob(), py()),
          compare(cob(stdout="a\n"), py(stdout="b\n")),
          compare(cob(stdout="a\n"), py(stdout="a \n")),
          compare(cob(case="X", status="timeout", exit_code=None), py(case="X")),
          compare(cob(), py(status="timeout", exit_code=None))]
    s = summarise(cs)
    assert s["verdict_counts"] == {"MATCH": 1, "MATCH_WHITESPACE_ONLY": 1, "MISMATCH_OUTPUT": 1,
                                   "PY_TIMEOUT": 1, "REFERENCE_INVALID": 1}
    assert (s["total"], s["valid_cases"], s["match"], s["match_whitespace_only"]) == (5, 4, 1, 1)
    assert s["pass_rate"] == 0.25 and s["reference_invalid_cases"] == ["X"]


def test_summary_empty_and_all_invalid_have_no_rate():
    assert summarise([])["pass_rate"] is None
    assert summarise([compare(cob(status="timeout", exit_code=None), py())])["pass_rate"] is None


def test_line_ending_difference_is_visible_in_the_diff():
    d = compare(cob(stdout="x\n"), py(stdout="x\r\n")).differences[0]
    assert d.whitespace_only and d.line == 1 and d.expected == "x" and d.actual == "x\\r"


# ================= review round: byte-exact stdout (schema 1.1) =================================

def test_different_invalid_utf8_sequences_are_not_equal():
    """REGRESSION. Both decode to the same text ('x\\ufffd'), so a text-based comparison called these MATCH."""
    a, b = b"x\xff\n", b"x\xfe\n"
    assert a.decode("utf-8", "replace") == b.decode("utf-8", "replace")
    c = compare(cob(raw=a), py(raw=b))
    assert c.verdict == "MISMATCH_OUTPUT" and checks(c)["stdout"] == "fail"
    d = c.differences[0]
    assert "\\xff" in d.expected and "\\xfe" in d.actual          # the difference stays visible


def test_identical_invalid_utf8_sequences_match():
    assert verdict(cob(raw=b"x\xff\n"), py(raw=b"x\xff\n")) == "MATCH"


def test_invalid_bytes_differing_only_in_trailing_space_are_whitespace_only():
    c = compare(cob(raw=b"x\xff\n"), py(raw=b"x\xff  \n"))
    assert c.verdict == "MATCH_WHITESPACE_ONLY"          # normalisation still works on the true bytes


def test_invalid_vs_valid_text_that_look_alike():
    assert verdict(cob(raw=b"caf\xc3\xa9\n"), py(raw=b"caf\xe9\n")) == "MISMATCH_OUTPUT"   # UTF-8 vs Latin-1 e-acute


def test_truncated_multibyte_char_difference_detected():
    assert verdict(cob(raw=b"ok\xe2\x82\n"), py(raw=b"ok\xe2\x83\n")) == "MISMATCH_OUTPUT"


def test_legacy_1_0_result_falls_back_to_text_and_warns():
    c = compare(cob(legacy=True), py(legacy=True))
    assert c.verdict == "MATCH" and any("schema 1.0" in w for w in c.warnings)
    assert "legacy" in [x for x in c.checks if x.name == "stdout"][0].detail


def test_mixed_legacy_and_1_1_warns():
    assert any("schema 1.0" in w for w in compare(cob(), py(legacy=True)).warnings)


def test_1_1_exact_match_does_not_warn():
    c = compare(cob(), py())
    assert not any("schema 1.0" in w for w in c.warnings) and [x for x in c.checks if x.name == "stdout"][0].detail == "byte-exact"


def test_stdout_modified_after_construction_is_refused():
    p = py()
    p.stdout = "PREMIUM-FLAG=N\n"          # attribute assignment is not re-validated by pydantic
    with pytest.raises(ComparatorError, match="stdout_sha256"):
        compare(cob(), p)


# ================= review round: invariants and refusals ==========================================

def test_status_ok_with_null_exit_code_refused_even_if_validation_was_bypassed():
    p = py()
    p.exit_code = None
    with pytest.raises(ComparatorError, match="exit_code null"):
        compare(cob(), p)
    c = cob()
    c.exit_code = None
    with pytest.raises(ComparatorError, match="exit_code null"):
        compare(c, py())


def test_duplicate_output_file_names_cannot_be_built(tmp_path):
    f = write_file(tmp_path, "o.txt", b"A\n", "c")
    with pytest.raises(ValidationError, match="duplicate"):
        cob(files=[f, f])


def test_duplicate_output_file_names_refused_even_if_validation_was_bypassed(tmp_path):
    f, g = write_file(tmp_path, "o.txt", b"A\n", "c"), write_file(tmp_path, "o.txt", b"A\n", "p")
    p = py(files=[g])
    p.output_files = [g, g]
    with pytest.raises(ComparatorError, match="duplicate"):
        compare(cob(files=[f]), p)


def test_different_run_ids_refused_by_default_and_allowed_explicitly():
    with pytest.raises(ComparatorError, match="run_id"):
        compare(cob(run_id="r1"), py(run_id="r2"))
    assert compare(cob(run_id="r1"), py(run_id="r2"), require_same_run=False).verdict == "MATCH"


def test_cobol_result_with_code_version_refused():
    c = cob()
    c.code_version = 3
    with pytest.raises(ComparatorError, match="code_version"):
        compare(c, py())


# ================= the plan 6.4 rules the review asked to keep visible =============================

def test_whitespace_only_is_never_counted_as_match_in_the_summary():
    s = summarise([compare(cob(stdout="a\n"), py(stdout="a \n"))])
    assert s["match"] == 0 and s["match_whitespace_only"] == 1 and s["pass_rate"] == 0.0


def test_reference_invalid_is_excluded_from_the_pass_rate_and_listed():
    s = summarise([compare(cob(), py()), compare(cob(case="Z", status="timeout", exit_code=None), py(case="Z"))])
    assert s["valid_cases"] == 1 and s["pass_rate"] == 1.0 and s["reference_invalid_cases"] == ["Z"]


def test_every_result_lists_the_normalisation_rules():
    c = compare(cob(), py())
    assert len(c.normalisation) == 3 and any("final newline" in r for r in c.normalisation)


def test_open_decisions_are_declared_next_to_the_schema():
    from app.schemas.verdict import OPEN_DECISIONS, VERDICT_SCHEMA_VERSION
    assert VERDICT_SCHEMA_VERSION.endswith("draft") and len(OPEN_DECISIONS) >= 9
    assert all(owner for _id, _text, owner in OPEN_DECISIONS)

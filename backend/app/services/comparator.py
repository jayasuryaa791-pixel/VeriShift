"""Differential comparator: COBOL reference result vs candidate Python result -> verdict.

Implements architecture plan Draft v0.1, Section 6.4, as a PURE function (the only I/O is reading output
files named in the runner results, and that reader can be replaced). Gemini never reaches this code; verdicts
come only from here.

Where the plan is silent, a decision was made and is marked "OPEN:" below and listed in
docs/comparator-status.md. Those need sign-off from M3/M4 before anything depends on them.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from app.schemas.runner import OutputFile, RunnerResult
from app.schemas.verdict import NOT_COUNTED, Check, Comparison, Difference, FieldDiff, Verdict

_EOL = re.compile(rb"\r\n|\r|\n")

NORMALISATION_RULES = (
    "line endings unified to LF (CRLF and CR -> LF)",
    "trailing spaces (0x20) stripped from every line",
    "a missing final newline is NOT normalised: it counts as a difference",
)
_END = "<end of output>"


class ComparatorError(Exception):
    """The inputs cannot be compared at all (contract violation or evidence mismatch). This is NOT a verdict:
    the orchestrator must record it as a pipeline fault. Raised, never returned, so it cannot be mistaken
    for MATCH."""


@dataclass(frozen=True)
class FieldSpec:
    """One field of a fixed-width output record (0-based start offset, length in characters)."""
    name: str
    start: int
    length: int


Reader = Callable[[OutputFile], bytes]


def default_reader(f: OutputFile) -> bytes:
    try:
        data = Path(f.path).read_bytes()
    except OSError as exc:
        raise ComparatorError(f"cannot read output file {f.name!r} at {f.path!r}: {exc}") from exc
    if hashlib.sha256(data).hexdigest() != f.sha256:
        raise ComparatorError(f"output file {f.name!r} no longer matches its recorded sha256 (changed after the run)")
    return data


# ---------------------------------------------------------------- text comparison

def normalise(data: bytes) -> list[bytes]:
    return [line.rstrip(b" ") for line in _EOL.split(data)]


def _classify(a: bytes, b: bytes) -> str:
    """'equal' (byte-exact) | 'normalised' (only normalisation makes them equal) | 'different'."""
    if a == b:
        return "equal"
    return "normalised" if normalise(a) == normalise(b) else "different"


def _txt(b: Optional[bytes], visible_cr: bool = False) -> str:
    if b is None:
        return _END
    t = b.decode("utf-8", errors="backslashreplace")   # invalid bytes stay visible (\xff), never collapse to U+FFFD
    return t.replace("\r", "\\r") if visible_cr else t


def _first_difference(a: bytes, b: bytes, source: str, name: str, whitespace_only: bool,
                      layout: Optional[Sequence[FieldSpec]]) -> Difference:
    # Locate the difference on normalised lines unless the whole point is the whitespace itself.
    # For a whitespace-only difference the raw lines are compared (split on LF only, so a CR stays visible).
    la = a.split(b"\n") if whitespace_only else normalise(a)
    lb = b.split(b"\n") if whitespace_only else normalise(b)
    for i in range(max(len(la), len(lb))):
        x = la[i] if i < len(la) else None
        y = lb[i] if i < len(lb) else None
        if x != y:
            fields: list[FieldDiff] = []
            if layout and x is not None and y is not None:
                xs, ys = _txt(x), _txt(y)
                for spec in layout:
                    ex = xs[spec.start:spec.start + spec.length]
                    ac = ys[spec.start:spec.start + spec.length]
                    if ex != ac:
                        fields.append(FieldDiff(field=spec.name, expected=ex, actual=ac))
            return Difference(source=source, name=name, line=i + 1, expected=_txt(x, whitespace_only),
                              actual=_txt(y, whitespace_only),
                              fields=fields, whitespace_only=whitespace_only)
    raise ComparatorError("internal: texts differ but no differing line found")  # unreachable if _classify is right


# ---------------------------------------------------------------- the comparator

def _validate(cobol: RunnerResult, python: RunnerResult, require_same_run: bool) -> None:
    """Refuse (raise) when the two results cannot be a fair pair. The runner model already enforces most of these
    on construction; they are re-checked here because pydantic does not re-validate attribute assignment or
    `model_construct`, and the comparator must never turn corrupt evidence into a verdict."""
    if cobol.impl != "cobol" or python.impl != "python":
        raise ComparatorError(f"expected (cobol, python) results, got ({cobol.impl}, {python.impl})")
    if cobol.code_version is not None:
        raise ComparatorError("cobol result must have code_version null")
    if cobol.case_id != python.case_id:
        raise ComparatorError(f"case_id differs: {cobol.case_id!r} vs {python.case_id!r}")
    # OPEN (D8): results from different runs are refused by default. Set require_same_run=False only if the
    # orchestrator deliberately reuses a reference result across runs.
    if require_same_run and cobol.run_id != python.run_id:
        raise ComparatorError(f"run_id differs: {cobol.run_id!r} vs {python.run_id!r}")
    if cobol.input_sha256 != python.input_sha256:
        # Plan 6.3: "the comparator refuses to compare results whose input hashes differ."
        raise ComparatorError("input_sha256 differs between the two results: the implementations did not "
                              "receive the same input bytes, so no verdict is possible")
    for r in (cobol, python):
        if r.status == "ok" and r.exit_code is None:
            raise ComparatorError(f"{r.impl} result has status 'ok' but exit_code null: runner contract violation")
        if r.status == "ok" and (r.stdout_truncated or r.stderr_truncated):
            raise ComparatorError(f"{r.impl} result has status 'ok' but truncated output: runner contract violation")
        names = [f.name for f in r.output_files]
        if len(set(names)) != len(names):
            raise ComparatorError(f"{r.impl} result lists duplicate output file names: "
                                  f"{sorted({n for n in names if names.count(n) > 1})}")
        if r.schema_version == "1.1":
            raw = r.stdout_bytes()
            if r.stdout_sha256 is None or raw is None or hashlib.sha256(raw).hexdigest() != r.stdout_sha256:
                raise ComparatorError(f"{r.impl} result: stdout does not match stdout_sha256 (modified after the run?)")
    if python.status == "compile_error":
        raise ComparatorError("python result has status 'compile_error', which the runner never produces for Python")


def compare(cobol: RunnerResult, python: RunnerResult, *, layout: Optional[Sequence[FieldSpec]] = None,
            read_file: Reader = default_reader, require_same_run: bool = True) -> Comparison:
    """Apply plan 6.4 and return the verdict with every check recorded.

    `cobol` is the reference, `python` the candidate. `layout` (optional) lets differences be reported per field.
    """
    _validate(cobol, python, require_same_run)
    checks: list[Check] = [Check(name="input_hash", outcome="pass", detail=cobol.input_sha256)]
    diffs: list[Difference] = []
    warnings: list[str] = []
    verdict: Optional[Verdict] = None

    def finish(v: Verdict, skip_from: Optional[str] = None) -> Comparison:
        order = ["infrastructure", "reference_validity", "termination", "return_code", "stdout", "files", "stderr"]
        if skip_from:
            have = {c.name for c in checks}
            checks.extend(Check(name=n, outcome="skipped") for n in order[order.index(skip_from):] if n not in have)
        return Comparison(run_id=python.run_id, case_id=python.case_id, code_version=python.code_version,
                          verdict=v, input_sha256=cobol.input_sha256, checks=checks, differences=diffs,
                          warnings=warnings, normalisation=list(NORMALISATION_RULES))

    # 1. Infrastructure. OPEN: the plan lists Reference validity first, but an infra failure on the COBOL side
    #    says nothing about the reference program, so labelling it REFERENCE_INVALID (excluded from the pass rate)
    #    would hide a Docker problem. Infrastructure is therefore checked first.
    if "infra_error" in (cobol.status, python.status):
        side = ", ".join(r.impl for r in (cobol, python) if r.status == "infra_error")
        checks.append(Check(name="infrastructure", outcome="fail", detail=f"infra_error on: {side}"))
        return finish("INFRA_ERROR", "reference_validity")
    checks.append(Check(name="infrastructure", outcome="pass"))

    # 2. Reference validity. A COBOL result that is not 'ok' (compile error, runtime error such as a libcob
    #    error, timeout, output limit) cannot be a reference. A nonzero exit that the program intends is 'ok'.
    if cobol.status != "ok":
        checks.append(Check(name="reference_validity", outcome="fail", detail=f"cobol status {cobol.status}"))
        return finish("REFERENCE_INVALID", "termination")
    checks.append(Check(name="reference_validity", outcome="pass"))

    # 3. Termination. OPEN: the plan names only PY_TIMEOUT and PY_OUTPUT_LIMIT. An uncaught Python exception
    #    (runner status runtime_error) needs its own verdict: without it, COBOL "exit 1 on purpose" and a Python
    #    crash with exit 1 would compare as equal exit codes and could even MATCH.
    term = {"timeout": "PY_TIMEOUT", "output_limit": "PY_OUTPUT_LIMIT", "runtime_error": "PY_RUNTIME_ERROR"}
    if python.status in term:
        checks.append(Check(name="termination", outcome="fail", detail=f"python status {python.status}"))
        return finish(term[python.status], "return_code")  # type: ignore[arg-type]
    checks.append(Check(name="termination", outcome="pass"))

    failing: list[Verdict] = []
    whitespace_only = False

    # 4. Return code.
    if cobol.exit_code != python.exit_code:
        checks.append(Check(name="return_code", outcome="fail",
                            detail=f"expected {cobol.exit_code}, got {python.exit_code}"))
        failing.append("MISMATCH_EXIT")
    else:
        checks.append(Check(name="return_code", outcome="pass", detail=str(cobol.exit_code)))

    # 5. Standard output, compared on the EXACT captured bytes (schema 1.1: stdout_bytes()). A legacy 1.0 result
    #    only has lossy decoded text, so byte-exactness cannot be guaranteed for it: we fall back to the text
    #    and say so (check detail + warning). Two different invalid byte sequences are therefore NOT equal for 1.1.
    ba, bb = cobol.stdout_bytes(), python.stdout_bytes()
    legacy = ba is None or bb is None
    a = cobol.stdout.encode("utf-8") if ba is None else ba
    b = python.stdout.encode("utf-8") if bb is None else bb
    if legacy:
        warnings.append("stdout compared as lossy decoded text: at least one result is schema 1.0, so byte-exactness "
                        "is not guaranteed")
    kind = _classify(a, b)
    if kind == "equal":
        checks.append(Check(name="stdout", outcome="pass",
                            detail="legacy schema 1.0 (text only)" if legacy else "byte-exact"))
    elif kind == "normalised":
        checks.append(Check(name="stdout", outcome="normalised_only", detail="equal after normalisation only"))
        diffs.append(_first_difference(a, b, "stdout", "stdout", True, layout))
        whitespace_only = True
    else:
        checks.append(Check(name="stdout", outcome="fail", detail="byte-exact and normalised comparison both differ"))
        diffs.append(_first_difference(a, b, "stdout", "stdout", False, layout))
        failing.append("MISMATCH_OUTPUT")

    # 6. Output files. Expected set = files the COBOL reference produced. OPEN: a file only Python produced is
    #    also MISMATCH_FILE (extra output is a behaviour difference); the plan only says "each expected file".
    ref = {f.name: f for f in cobol.output_files}
    cand = {f.name: f for f in python.output_files}
    file_problems: list[str] = []
    file_ws = False
    for name in sorted(ref):
        if name not in cand:
            file_problems.append(f"{name}: missing on python side")
            continue
        if ref[name].sha256 == cand[name].sha256:
            continue
        fa, fb = read_file(ref[name]), read_file(cand[name])
        k = _classify(fa, fb)
        if k == "normalised":
            file_ws = True
            diffs.append(_first_difference(fa, fb, "file", name, True, layout))
        elif k == "different":
            file_problems.append(f"{name}: content differs")
            diffs.append(_first_difference(fa, fb, "file", name, False, layout))
        # k == "equal" with different sha256 cannot happen (read_file verifies the hashes)
    for name in sorted(set(cand) - set(ref)):
        file_problems.append(f"{name}: unexpected extra file on python side")
    if file_problems:
        checks.append(Check(name="files", outcome="fail", detail="; ".join(file_problems)))
        failing.append("MISMATCH_FILE")
    elif file_ws:
        checks.append(Check(name="files", outcome="normalised_only", detail="equal after normalisation only"))
        whitespace_only = True
    else:
        checks.append(Check(name="files", outcome="pass", detail=f"{len(ref)} file(s)"))

    # Verdict = first failure in plan order (exit, stdout, files), else whitespace-only, else MATCH.
    if failing:
        verdict = failing[0]
    else:
        verdict = "MATCH_WHITESPACE_ONLY" if whitespace_only else "MATCH"

    # 7. Standard error: recorded, never compared. Non-empty Python stderr on a passing case is a warning.
    if python.stderr:
        if verdict in ("MATCH", "MATCH_WHITESPACE_ONLY"):
            checks.append(Check(name="stderr", outcome="warning", detail=f"python stderr is non-empty ({len(python.stderr)} chars)"))
            warnings.append("python wrote to stderr on a case that otherwise matches")
        else:
            checks.append(Check(name="stderr", outcome="pass", detail="not compared"))
    else:
        checks.append(Check(name="stderr", outcome="pass", detail="not compared"))
    return finish(verdict)


# ---------------------------------------------------------------- run summary

def summarise(comparisons: Sequence[Comparison]) -> dict:
    """Counts per verdict plus the pass rate.

    Plan 6.4/10: REFERENCE_INVALID cases are excluded from the pass rate and listed. MATCH_WHITESPACE_ONLY is
    reported separately and is NOT counted as MATCH. OPEN: INFRA_ERROR stays in the denominator (the plan
    says it is retried once and then reported, so a remaining one counts against the run).
    """
    counts: dict[str, int] = {}
    for c in comparisons:
        counts[c.verdict] = counts.get(c.verdict, 0) + 1
    valid = [c for c in comparisons if c.verdict not in NOT_COUNTED]
    matches = sum(1 for c in valid if c.verdict == "MATCH")
    return {
        "verdict_counts": dict(sorted(counts.items())),
        "total": len(comparisons),
        "valid_cases": len(valid),
        "match": matches,
        "match_whitespace_only": counts.get("MATCH_WHITESPACE_ONLY", 0),
        "pass_rate": (matches / len(valid)) if valid else None,
        "reference_invalid_cases": sorted(c.case_id for c in comparisons if c.verdict in NOT_COUNTED),
        "non_match_cases": sorted(c.case_id for c in comparisons if c.verdict not in ("MATCH",) + NOT_COUNTED),
    }

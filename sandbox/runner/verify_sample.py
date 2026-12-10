"""verify-sample: run the no-AI differential pipeline on a sample and print a verdict report.

  python sandbox/runner/verify_sample.py                      # built-in illustrative sample, 3 repeats
  python sandbox/runner/verify_sample.py --repeat 5 --workdir runs/vs
  make verify-sample                                          # same, where `make` exists (not on stock Windows)

Pipeline: compile COBOL once -> for every case: run COBOL (reference), run the baseline Python translation,
compare (plan 6.4) -> repeat runs and compare fingerprints (determinism) -> run each mutant and require that it
is detected (plan 6.7).

Exit code: 0 all good | 1 a verification failure (baseline not MATCH everywhere, unstable run, mutant
verdict not as expected) | 2 pipeline fault (compile infra error, comparator refused, cannot read files).

STATUS: the logic is unit-tested with a fake engine. A real run needs Docker and the two images. The sample is the
illustrative one from sandbox/tests/data, NOT the team's Phase 0 sample, and its cases are hand-written because the
boundary-test generator does not exist yet.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

import run_case as rc  # noqa: E402  (also puts backend/ on sys.path)
from app.schemas.runner import RunnerResult  # noqa: E402
from app.schemas.verdict import OPEN_DECISIONS, VERDICT_SCHEMA_VERSION  # noqa: E402
from app.services.comparator import NORMALISATION_RULES, ComparatorError, FieldSpec, compare, summarise  # noqa: E402

REPORT_VERSION = "0.1-draft"
DATA = rc.REPO_ROOT / "sandbox" / "tests" / "data"


@dataclass(frozen=True)
class Case:
    case_id: str
    data: bytes
    reason: str


@dataclass(frozen=True)
class Mutant:
    path: Path
    operator: str
    description: str
    expected_equivalent: bool


def load_cases(path: Path) -> list[Case]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = [Case(c["case_id"], c["input_text"].encode("utf-8"), c.get("reason", "")) for c in raw["cases"]]
    ids = [c.case_id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate case_id in cases file")
    for c in cases:
        rc._check_id(c.case_id, "case_id")
    return cases


def load_mutants(path: Path) -> list[Mutant]:
    base = Path(path).parent
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return [Mutant(base / m["file"], m["operator"], m["description"], bool(m["expected_equivalent"]))
            for m in raw["mutants"]]


def _stdout_identity(r: RunnerResult) -> tuple:
    """What identifies a run's stdout for determinism: the hash of the exact captured bytes (schema 1.1). A legacy
    1.0 result only has lossy decoded text, so it is tagged and can NOT prove byte-level determinism."""
    if r.schema_version == "1.1" and r.stdout_sha256 is not None:
        return ("sha256", r.stdout_sha256)
    return ("lossy-text (schema 1.0, byte-level determinism UNVERIFIABLE)", r.stdout)


def fingerprint(r: RunnerResult) -> dict:
    """Everything about a run that must be identical when the run is repeated. Excludes duration, run_id and
    host paths, which legitimately vary. stdout is identified by its exact-bytes hash, never by decoded text."""
    return {
        "impl": r.impl, "status": r.status, "exit_code": r.exit_code,
        "stdout": _stdout_identity(r), "stderr": r.stderr,
        "stdout_truncated": r.stdout_truncated, "stderr_truncated": r.stderr_truncated,
        "input_sha256": r.input_sha256, "image_digest": r.image_digest,
        "output_files": sorted((f.name, f.sha256, f.size) for f in r.output_files),
    }


def byte_exact(r: RunnerResult) -> bool:
    return _stdout_identity(r)[0] == "sha256"


def unstable_fields(first: RunnerResult, others: Sequence[RunnerResult]) -> list[str]:
    """Names of the fingerprint fields that differ between the first run and any repeat (empty = stable).
    Output files are reported per file name, e.g. 'output_files:o.txt'."""
    base = fingerprint(first)
    bad: set[str] = set()
    for o in others:
        fp = fingerprint(o)
        for k in base:
            if k == "output_files":
                a = {n: (h, z) for n, h, z in base[k]}
                b = {n: (h, z) for n, h, z in fp[k]}
                bad.update(f"output_files:{n}" for n in set(a) | set(b) if a.get(n) != b.get(n))
            elif base[k] != fp[k]:
                bad.add(k)
    return sorted(bad)


def preserve_artifacts(r: RunnerResult, dest: Path) -> RunnerResult:
    """Copy a result's output files into `dest` and return the result pointing at the copies.

    The runner reuses one output directory per case, so a repeat run overwrites the files of the run before it.
    Comparing against the preserved copies keeps the first run's evidence intact whatever the repeats do."""
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    kept = []
    for f in r.output_files:
        target = dest / f.name
        shutil.copyfile(f.path, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != f.sha256:
            raise _Fault(f"{r.impl} output file {f.name!r} of case {r.case_id!r} changed before it could be preserved")
        kept.append(f.model_copy(update={"path": str(target)}))
    return r.model_copy(update={"output_files": kept})


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _summary_of(r: RunnerResult) -> dict:
    out = {"status": r.status, "exit_code": r.exit_code, "stdout_byte_exact": byte_exact(r),
           "output_files": sorted((f.name, f.sha256) for f in r.output_files)}
    if byte_exact(r):
        out["stdout_sha256"] = r.stdout_sha256            # hash of the exact captured bytes
    else:
        out["stdout_sha256"] = None                        # not available for schema 1.0
        out["legacy_lossy_text_sha256"] = _sha(r.stdout.encode("utf-8"))   # hash of DECODED text, not of the bytes
    return out


class _Fault(Exception):
    """A pipeline fault (not a verdict)."""


def run_verification(engine, cobol_src: Path, baseline: Path, cases: Sequence[Case], workdir: Path, *,
                     mutants: Sequence[Mutant] = (), repeat: int = 1, run_id: str = "verify-sample",
                     layout: Optional[Sequence[FieldSpec]] = None) -> dict:
    """Run the pipeline and return the report (a plain dict, JSON-serialisable, with no timestamps, durations
    or host paths so that two machines can be diffed)."""
    if repeat < 1:
        raise ValueError("repeat must be >= 1")
    workdir = Path(workdir)
    inputs = workdir / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    comp = engine.compile_cobol(Path(cobol_src))
    if comp.status == "infra_error":
        raise _Fault(f"COBOL compile hit an infrastructure error: {comp.log_text[:500]}")

    files: dict[str, Path] = {}
    for c in cases:
        p = inputs / f"{c.case_id}.dat"
        p.write_bytes(c.data)  # exact bytes, no newline translation
        files[c.case_id] = p

    # Reference runs happen once per case (they do not depend on the candidate).
    ref: dict[str, RunnerResult] = {}
    ref_unstable: dict[str, list[str]] = {}
    for c in cases:
        first = engine.run_cobol_case(comp, files[c.case_id], run_id, c.case_id)
        # Preserve the first run's files BEFORE repeating: repeats overwrite the case output directory.
        ref[c.case_id] = preserve_artifacts(first, workdir / "artifacts" / "reference" / c.case_id)
        again = [engine.run_cobol_case(comp, files[c.case_id], run_id, c.case_id) for _ in range(repeat - 1)]
        ref_unstable[c.case_id] = unstable_fields(first, again)

    def evaluate(code: Path, version: int) -> dict:
        out_cases, comparisons = [], []
        for c in cases:
            raw_first = engine.run_python_case(code, version, files[c.case_id], run_id, c.case_id)
            first = preserve_artifacts(raw_first, workdir / "artifacts" / f"v{version}-{code.stem}" / c.case_id)
            comparison = compare(ref[c.case_id], first, layout=layout)
            again = [engine.run_python_case(code, version, files[c.case_id], run_id, c.case_id)
                     for _ in range(repeat - 1)]
            py_unstable = unstable_fields(raw_first, again)
            comparisons.append(comparison)
            out_cases.append({
                "case_id": c.case_id, "reason": c.reason, "input_sha256": comparison.input_sha256,
                "verdict": comparison.verdict,
                "checks": [x.model_dump() for x in comparison.checks],
                "differences": [d.model_dump() for d in comparison.differences],
                "warnings": comparison.warnings,
                "determinism": {"runs": repeat, "stdout_byte_exact": byte_exact(ref[c.case_id]) and byte_exact(first),
                                "cobol_stable": not ref_unstable[c.case_id],
                                "python_stable": not py_unstable,
                                "cobol_unstable_fields": ref_unstable[c.case_id], "python_unstable_fields": py_unstable},
                "cobol": _summary_of(ref[c.case_id]), "python": _summary_of(first),
            })
        return {"file": code.name, "sha256": _sha(code.read_bytes()), "cases": out_cases,
                "summary": summarise(comparisons)}

    try:
        base_report = evaluate(Path(baseline), 1)
        mut_reports = []
        for i, m in enumerate(mutants, start=2):
            r = evaluate(m.path, i)
            detected = any(c["verdict"] != "MATCH" for c in r["cases"])
            r.update({"operator": m.operator, "description": m.description,
                      "expected_equivalent": m.expected_equivalent, "detected": detected,
                      "detected_by": [c["case_id"] for c in r["cases"] if c["verdict"] != "MATCH"]})
            mut_reports.append(r)
    except ComparatorError as exc:
        raise _Fault(f"comparator refused: {exc}") from exc

    all_stable = all(c["determinism"]["cobol_stable"] and c["determinism"]["python_stable"]
                     for r in [base_report, *mut_reports] for c in r["cases"])
    # Explicit, not an opaque fault: which side of which case was unstable and in which fields (decision D6: the
    # verdict of the FIRST run is kept; no verdict class exists for non-determinism).
    unstable = [{"candidate": r["file"], "case_id": c["case_id"], "side": side,
                 "fields": c["determinism"][f"{side}_unstable_fields"]}
                for r in [base_report, *mut_reports] for c in r["cases"] for side in ("cobol", "python")
                if not c["determinism"][f"{side}_stable"]]
    baseline_clean = all(c["verdict"] == "MATCH" for c in base_report["cases"])
    bad_mutants = [r["file"] for r in mut_reports
                   if (not r["expected_equivalent"] and not r["detected"]) or (r["expected_equivalent"] and r["detected"])]
    triage_needed = [r["file"] for r in mut_reports if not r["detected"]]
    verdict_rows = [(r["file"], c["case_id"], c["verdict"]) for r in [base_report, *mut_reports] for c in r["cases"]]
    report = {
        "report_version": REPORT_VERSION, "verdict_schema_version": VERDICT_SCHEMA_VERSION, "run_id": run_id,
        "cobol": {"file": Path(cobol_src).name, "sha256": _sha(Path(cobol_src).read_bytes()),
                  "compile_status": comp.status, "cobc_flags": comp.flags, "image_id": comp.image_id},
        "limits": engine.cfg.limits().model_dump(), "repeat": repeat,
        "normalisation": list(NORMALISATION_RULES),
        "baseline": base_report,
        "mutation": {"total": len(mut_reports), "detected": sum(1 for r in mut_reports if r["detected"]),
                     "undetected_needing_triage": triage_needed, "unexpected": bad_mutants, "mutants": mut_reports},
        "all_runs_stable": all_stable, "unstable_runs": unstable,
        # False if any result was schema 1.0: "stable" then only means the decoded text agreed.
        "byte_level_determinism_verified": all(c["determinism"]["stdout_byte_exact"]
                                               for r in [base_report, *mut_reports] for c in r["cases"]), "baseline_all_match": baseline_clean,
        # Hash of (candidate, case, verdict) only: comparable across machines even when image IDs differ.
        "verdicts_sha256": _sha(json.dumps(verdict_rows, sort_keys=True).encode()),
        "provisional": True,
        "open_decisions": [{"id": i, "decision": t, "needs": o} for i, t, o in OPEN_DECISIONS],
        "ok": bool(all_stable and baseline_clean and not bad_mutants),
    }
    return report


def render(report: dict) -> str:
    b = report["baseline"]
    lines = [f"verify-sample  run_id={report['run_id']}  repeat={report['repeat']}",
             f"COBOL {report['cobol']['file']} ({report['cobol']['compile_status']}, flags {' '.join(report['cobol']['cobc_flags'])})",
             "", f"baseline candidate: {b['file']}"]
    for c in b["cases"]:
        s = "" if c["determinism"]["cobol_stable"] and c["determinism"]["python_stable"] else "  UNSTABLE"
        lines.append(f"  {c['case_id']:<10} {c['verdict']:<22}{s}")
        for d in c["differences"]:
            fld = "; ".join(f"field {f['field']}: expected {f['expected']!r}, got {f['actual']!r}" for f in d["fields"])
            lines.append(f"      {d['name']} line {d['line']}: expected {d['expected']!r}, got {d['actual']!r} {fld}".rstrip())
    sm = b["summary"]
    lines.append(f"  pass rate {sm['pass_rate']}  counts {sm['verdict_counts']}")
    m = report["mutation"]
    if m["mutants"]:
        lines += ["", f"mutants: {m['detected']}/{m['total']} detected"]
        for r in m["mutants"]:
            tag = "detected" if r["detected"] else "SURVIVED"
            eq = " (expected equivalent)" if r["expected_equivalent"] else ""
            lines.append(f"  {r['file']:<22} {tag}{eq}  by {r['detected_by'] or '-'}")
        if m["undetected_needing_triage"]:
            lines.append(f"  triage by hand: {m['undetected_needing_triage']}")
        if m["unexpected"]:
            lines.append(f"  UNEXPECTED: {m['unexpected']}")
    for u in report["unstable_runs"]:
        lines.append(f"UNSTABLE {u['side'].upper()} run: candidate {u['candidate']} case {u['case_id']} "
                     f"differs between repeats in {u['fields']}")
    if not report["byte_level_determinism_verified"]:
        lines.append("WARNING: legacy schema 1.0 results present: byte-level stdout determinism is NOT verified "
                     "(only decoded text was compared)")
    lines += ["", f"all runs stable: {report['all_runs_stable']}   verdicts_sha256: {report['verdicts_sha256']}",
              f"PROVISIONAL: verdict schema {report['verdict_schema_version']}; "
              f"{len(report['open_decisions'])} open decisions awaiting M3/M4 (docs/comparator-status.md)",
              f"RESULT: {'OK' if report['ok'] else 'FAILED'}"]
    return "\n".join(lines)


def _main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cobol", default=str(DATA / "premium.cbl"))
    ap.add_argument("--candidate", default=str(DATA / "premium_candidate.py"))
    ap.add_argument("--cases", default=str(DATA / "premium_cases.json"))
    ap.add_argument("--mutants", default=str(DATA / "mutants" / "mutants.json"), help="manifest, or '' for none")
    ap.add_argument("--layout-json", help="JSON list of {name,start,length} for field-level diffs")
    ap.add_argument("--workdir", default="runs/verify-sample")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--run-id", default="verify-sample")
    ap.add_argument("--timeout-s", type=float)
    a = ap.parse_args(argv)
    cfg = rc.RunnerConfig(**({"timeout_s": a.timeout_s} if a.timeout_s else {}))
    layout = [FieldSpec(**f) for f in json.loads(Path(a.layout_json).read_text())] if a.layout_json else None
    work = Path(a.workdir)
    work.mkdir(parents=True, exist_ok=True)
    eng = rc.RunnerEngine(cfg, work)
    try:
        report = run_verification(eng, Path(a.cobol), Path(a.candidate), load_cases(Path(a.cases)), work,
                                  mutants=load_mutants(Path(a.mutants)) if a.mutants else [], repeat=a.repeat,
                                  run_id=a.run_id, layout=layout)
    except _Fault as exc:
        print(f"[verify-sample] PIPELINE FAULT: {exc}", file=sys.stderr)
        return 2
    (work / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(render(report))
    print(f"\nfull report: {work / 'report.json'}")
    if eng.cleanup_failures:
        print("[verify-sample] WARNING: containers not confirmed removed: " + ", ".join(eng.cleanup_failures)
              + "  (run: python sandbox/runner/run_case.py cleanup)", file=sys.stderr)
        return 2
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(_main())

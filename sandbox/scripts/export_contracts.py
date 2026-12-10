"""Export the Member 1 contracts from their Pydantic models into docs/contracts/.

The Pydantic models in backend/app/schemas/ are authoritative (TEAM-HANDOFF.md). This script derives:

  docs/contracts/runner.schema.json            JSON Schema of RunnerResult (runner contract 1.0 and 1.1)
  docs/contracts/verdict.schema.json           JSON Schema of Comparison    (verdict schema 0.1-draft, PROVISIONAL)
  docs/contracts/fixtures/verdict_*.json       Comparison objects produced by the REAL comparator from the
                                               committed runner fixtures (nothing is hand-written)

Usage:
  python sandbox/scripts/export_contracts.py            # (re)write the files
  python sandbox/scripts/export_contracts.py --check    # exit 1 if any file differs from what the models produce

The verdict schema is NOT changed by this script: it only serialises what verdict.py defines. The decisions
D1-D9 in docs/comparator-status.md are still open; exporting a file does not settle them.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.schemas.runner import RunnerResult  # noqa: E402
from app.schemas.verdict import Comparison  # noqa: E402
from app.services.comparator import compare  # noqa: E402

CONTRACTS = ROOT / "docs" / "contracts"
FIXTURES = CONTRACTS / "fixtures"


def _dump(obj) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def _load(name: str) -> RunnerResult:
    return RunnerResult.model_validate_json((FIXTURES / name).read_text(encoding="utf-8"))


def build_outputs() -> dict[Path, str]:
    """Return {path: expected text}. Pure function of the models and the committed runner fixtures."""
    cobol = _load("runner_cobol_ok_v11.json")
    py = _load("runner_python_ok_v11.json")

    # MATCH: the candidate printed exactly what the reference printed (same bytes, so same hash).
    py_same = py.model_copy(update={"stdout": cobol.stdout, "stdout_sha256": cobol.stdout_sha256,
                                    "stdout_raw_b64": cobol.stdout_raw_b64})
    # PY_TIMEOUT: the committed timeout fixture is for another case id, so re-label it for this case.
    timeout = _load("runner_python_timeout.json").model_copy(update={"case_id": cobol.case_id})

    comparisons = {
        "verdict_match.json": compare(cobol, py_same),
        "verdict_mismatch_output.json": compare(cobol, py),
        "verdict_py_timeout.json": compare(cobol, timeout),
    }
    out: dict[Path, str] = {
        CONTRACTS / "runner.schema.json": _dump(RunnerResult.model_json_schema()),
        CONTRACTS / "verdict.schema.json": _dump(Comparison.model_json_schema()),
    }
    for name, comparison in comparisons.items():
        out[FIXTURES / name] = _dump(comparison.model_dump(mode="json"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="do not write; fail if any file is out of date")
    args = ap.parse_args(argv)
    stale = []
    for path, text in build_outputs().items():
        current = path.read_bytes().decode("utf-8") if path.exists() else None
        if current == text:
            continue
        if args.check:
            stale.append(path.relative_to(ROOT).as_posix())
        else:
            path.write_text(text, encoding="utf-8", newline="\n")
            print("wrote", path.relative_to(ROOT).as_posix())
    if stale:
        print("out of date (run: python sandbox/scripts/export_contracts.py):\n  " + "\n  ".join(stale), file=sys.stderr)
        return 1
    if args.check:
        print("contracts are in sync with the Pydantic models")
    return 0


if __name__ == "__main__":
    sys.exit(main())

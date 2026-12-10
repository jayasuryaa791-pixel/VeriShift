"""docs/contracts/ must match the Pydantic models, and the verdict fixtures must be real comparator output."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "sandbox" / "scripts"))
sys.path.insert(0, str(ROOT / "backend"))

import export_contracts as ec  # noqa: E402
from app.schemas.runner import RunnerResult  # noqa: E402
from app.schemas.verdict import Comparison, VERDICT_SCHEMA_VERSION  # noqa: E402


def test_exported_files_are_in_sync_with_models():
    stale = [p.relative_to(ROOT).as_posix() for p, text in ec.build_outputs().items()
             if not p.exists() or p.read_bytes().decode("utf-8") != text]
    assert stale == [], f"run `python sandbox/scripts/export_contracts.py`: {stale}"


def test_verdict_schema_version_is_still_the_provisional_draft():
    schema = json.loads((ec.CONTRACTS / "verdict.schema.json").read_text(encoding="utf-8"))
    assert VERDICT_SCHEMA_VERSION == "0.1-draft"
    assert schema["properties"]["schema_version"]["const"] == "0.1-draft"


def test_verdict_fixtures_validate_and_cover_distinct_verdicts():
    verdicts = {}
    for name in ("verdict_match.json", "verdict_mismatch_output.json", "verdict_py_timeout.json"):
        c = Comparison.model_validate_json((ec.FIXTURES / name).read_text(encoding="utf-8"))
        verdicts[name] = c.verdict
    assert verdicts == {"verdict_match.json": "MATCH", "verdict_mismatch_output.json": "MISMATCH_OUTPUT",
                        "verdict_py_timeout.json": "PY_TIMEOUT"}


def test_every_runner_fixture_still_validates():
    # Runner fixtures of both schema versions must keep validating; runner-result.json is a legacy Member 3
    # example with a different shape and is intentionally excluded (see docs/contracts/README.md).
    for p in sorted(ec.FIXTURES.glob("runner_*.json")):
        RunnerResult.model_validate_json(p.read_text(encoding="utf-8"))

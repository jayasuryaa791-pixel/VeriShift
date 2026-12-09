"""Validates the runner JSON fixtures against the Pydantic contract and
exports the JSON Schema to docs/contracts/runner.schema.json.

Run from the repo root:  python -m pytest backend/tests/test_runner_contract.py
Fixture values (hashes, durations, image digests) are PLACEHOLDERS, not measurements.
"""
import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.schemas.runner import RunnerResult  # noqa: E402

FIXTURES = ROOT / "docs" / "contracts" / "fixtures"
FIXTURE_FILES = sorted(FIXTURES.glob("runner_*.json"))


def test_fixtures_exist():
    assert len(FIXTURE_FILES) >= 3


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.name)
def test_fixture_validates(path):
    RunnerResult.model_validate_json(path.read_text())


def test_cobol_fixture_has_null_code_version():
    r = RunnerResult.model_validate_json((FIXTURES / "runner_cobol_ok.json").read_text())
    assert r.impl == "cobol" and r.code_version is None


def test_unknown_status_rejected():
    data = json.loads((FIXTURES / "runner_python_ok.json").read_text())
    data["status"] = "exploded"
    with pytest.raises(ValidationError):
        RunnerResult.model_validate(data)


def test_unknown_field_rejected():
    data = json.loads((FIXTURES / "runner_python_ok.json").read_text())
    data["surprise"] = 1
    with pytest.raises(ValidationError):
        RunnerResult.model_validate(data)


def test_missing_required_field_rejected():
    data = json.loads((FIXTURES / "runner_python_ok.json").read_text())
    del data["input_sha256"]
    with pytest.raises(ValidationError):
        RunnerResult.model_validate(data)


def test_export_json_schema():
    out = ROOT / "docs" / "contracts" / "runner.schema.json"
    out.write_text(json.dumps(RunnerResult.model_json_schema(), indent=2) + "\n")
    assert out.exists()

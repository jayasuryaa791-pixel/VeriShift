"""Validates the runner JSON fixtures against the Pydantic contract and checks that
docs/contracts/runner.schema.json equals the JSON Schema generated from the model (compares only; never writes it).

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
    # Compare, do not write: running the tests must not modify tracked files. Regenerate with
    # `python sandbox/scripts/export_contracts.py` when the model changes.
    out = ROOT / "docs" / "contracts" / "runner.schema.json"
    assert out.read_text(encoding="utf-8") == json.dumps(RunnerResult.model_json_schema(), indent=2, ensure_ascii=False) + "\n"


# ---- schema 1.1 (stdout_sha256 / stdout_raw_b64) and invariants -------------------------------

import base64  # noqa: E402
import hashlib  # noqa: E402


def load(name):
    return json.loads((FIXTURES / name).read_text())


def test_legacy_1_0_fixtures_still_validate_and_have_no_stdout_bytes():
    r = RunnerResult.model_validate(load("runner_python_ok.json"))
    assert r.schema_version == "1.0" and r.stdout_bytes() is None


def test_1_1_fixture_roundtrips_and_exposes_bytes():
    r = RunnerResult.model_validate(load("runner_python_ok_v11.json"))
    assert r.stdout_bytes() == b"PREMIUM-FLAG=N\n"


def test_1_1_invalid_utf8_fixture_keeps_exact_bytes():
    r = RunnerResult.model_validate(load("runner_python_ok_invalid_utf8_v11.json"))
    assert r.stdout_bytes() == b"PREMIUM-FLAG=\xff\n"
    assert r.stdout == "PREMIUM-FLAG=\uFFFD\n"


def test_two_different_invalid_sequences_have_equal_text_but_different_hashes():
    a, b = b"x\xff\n", b"x\xfe\n"
    assert a.decode("utf-8", "replace") == b.decode("utf-8", "replace")
    assert hashlib.sha256(a).hexdigest() != hashlib.sha256(b).hexdigest()


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(stdout_sha256=None),                                   # 1.1 requires the hash
    lambda d: d.update(stdout_sha256="ABC"),                                  # malformed
    lambda d: d.update(stdout="tampered\n"),                                  # hash no longer matches
    lambda d: d.update(stdout_raw_b64="!!!notbase64"),
    lambda d: d.update(stdout_raw_b64=base64.b64encode(b"other").decode()),   # raw disagrees with hash
])
def test_1_1_inconsistent_stdout_fields_rejected(mutate):
    d = load("runner_python_ok_v11.json")
    mutate(d)
    with pytest.raises(ValidationError):
        RunnerResult.model_validate(d)


def test_raw_bytes_must_match_lossy_text():
    d = load("runner_python_ok_invalid_utf8_v11.json")
    d["stdout"] = "something else\n"
    with pytest.raises(ValidationError):
        RunnerResult.model_validate(d)


def test_1_0_must_not_carry_1_1_fields():
    d = load("runner_python_ok.json")
    d["stdout_sha256"] = "0" * 64
    with pytest.raises(ValidationError):
        RunnerResult.model_validate(d)


@pytest.mark.parametrize("status", ["timeout", "output_limit", "infra_error", "runtime_error", "compile_error"])
def test_non_ok_status_may_have_null_exit_code(status):
    d = load("runner_python_ok.json")
    d.update(status=status, exit_code=None)
    assert RunnerResult.model_validate(d).exit_code is None


def test_ok_status_requires_exit_code():
    d = load("runner_python_ok.json")
    d["exit_code"] = None
    with pytest.raises(ValidationError, match="exit_code"):
        RunnerResult.model_validate(d)


def test_duplicate_output_file_names_rejected():
    d = load("runner_python_ok.json")
    f = {"name": "o.txt", "sha256": "a" * 64, "size": 1, "path": "/x/o.txt"}
    d["output_files"] = [f, dict(f, path="/y/o.txt")]
    with pytest.raises(ValidationError, match="duplicate"):
        RunnerResult.model_validate(d)

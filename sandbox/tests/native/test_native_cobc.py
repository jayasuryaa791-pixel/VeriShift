"""NATIVE tests: real GnuCOBOL (`cobc`) on the host, NO Docker and NO isolation.

They verify the sample COBOL compiles, how GnuCOBOL maps ASSIGN names to files, exit-code
behaviour and the 'libcob: error:' signature used by map_status. They say nothing about the
Docker images or sandbox controls. Skipped automatically when cobc is missing.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

import run_case as rc

pytestmark = pytest.mark.native

DATA = Path(__file__).resolve().parents[1] / "data"
HARNESS = Path(__file__).resolve().parents[2] / "harness"


def cobc(tmp_path, source: Path, exe="prog"):
    out = tmp_path / exe
    cp = subprocess.run(["cobc", "-x", "-o", str(out), str(source)], capture_output=True, text=True)
    assert cp.returncode == 0, cp.stderr
    return out


def run_exe(exe, env_extra, cwd):
    env = {"LANG": "C", "TZ": "UTC", **env_extra}  # deliberately minimal environment
    return subprocess.run([str(exe)], env=env, cwd=cwd, capture_output=True, text=True)


@pytest.fixture(scope="module")
def premium(tmp_path_factory):
    d = tmp_path_factory.mktemp("native")
    return d, cobc(d, DATA / "premium.cbl")


@pytest.mark.parametrize("record,expected", [("000099999", "N"), ("000100000", "Y"), ("000100001", "Y")])
def test_boundary_cases_on_reference(premium, tmp_path, record, expected):
    d, exe = premium
    inp = tmp_path / "in.dat"
    inp.write_text(record + "\n")
    cp = run_exe(exe, {"DD_INFILE": str(inp)}, tmp_path)
    assert cp.returncode == 0 and cp.stdout == f"PREMIUM-FLAG={expected}\n"


@pytest.mark.parametrize("var", ["DD_INFILE", "dd_INFILE", "INFILE"])
def test_assign_name_env_mapping_variants(premium, tmp_path, var):
    d, exe = premium
    inp = tmp_path / "in.dat"
    inp.write_text("000100000\n")
    assert run_exe(exe, {var: str(inp)}, tmp_path).stdout == "PREMIUM-FLAG=Y\n"


def test_missing_input_is_libcob_error_exit_1_and_maps_to_runtime_error(premium, tmp_path):
    d, exe = premium
    cp = run_exe(exe, {}, tmp_path)
    assert cp.returncode == 1 and "libcob: error:" in cp.stderr
    o = rc.ContainerOutcome(exit_code=cp.returncode, stdout=cp.stdout.encode(), stderr=cp.stderr.encode())
    assert rc.map_status("cobol", o) == ("runtime_error", 1)


def test_return_code_becomes_exit_code_and_stays_ok(tmp_path):
    src = tmp_path / "rc.cbl"
    src.write_text("       IDENTIFICATION DIVISION.\n       PROGRAM-ID. RC.\n       PROCEDURE DIVISION.\n"
                   "           MOVE 3 TO RETURN-CODE\n           STOP RUN.\n")
    exe = cobc(tmp_path, src, "rc")
    cp = run_exe(exe, {}, tmp_path)
    assert cp.returncode == 3
    o = rc.ContainerOutcome(exit_code=3, stdout=cp.stdout.encode(), stderr=cp.stderr.encode())
    assert rc.map_status("cobol", o) == ("ok", 3)


def test_compile_error_has_nonzero_exit(tmp_path):
    bad = tmp_path / "bad.cbl"
    bad.write_text("       IDENTIFICATION DIVISION.\n       PROGRAM-ID. BAD.\n       PROCEDURE DIVISION.\n"
                   "           THIS IS NOT COBOL.\n")
    cp = subprocess.run(["cobc", "-x", "-o", str(tmp_path / "bad"), str(bad)], capture_output=True, text=True)
    assert cp.returncode != 0 and "error" in cp.stderr


@pytest.mark.parametrize("record,expected", [("000099999", "N"), ("000100000", "Y"), ("000100001", "Y")])
def test_candidate_python_via_adapter_matches_reference_on_boundaries(tmp_path, record, expected):
    """Runs the candidate on the host (NOT isolated) to check the adapter env-var path."""
    inp = tmp_path / "in.dat"
    inp.write_text(record + "\n")
    env = {**os.environ, "PYTHONPATH": str(HARNESS), "VERISHIFT_INPUT": str(inp), "VERISHIFT_OUTPUT_DIR": str(tmp_path)}
    cp = subprocess.run([sys.executable, "-B", "-s", str(DATA / "premium_candidate.py")], env=env,
                        capture_output=True, text=True)
    assert cp.returncode == 0 and cp.stdout == f"PREMIUM-FLAG={expected}\n"

"""Runs the REAL "Install GnuCOBOL" step of .github/workflows/ci.yml against a fake `cobc`.

The step's shell text is taken unchanged from the workflow file; only `sudo` is stubbed (so no apt-get runs) and `cobc`
is a script that prints the version text under test. The result is the step's exit status, so this tests the
behaviour of the check, not the presence of a string. Needs a POSIX bash; PyYAML comes with uvicorn[standard].
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

pytestmark = pytest.mark.skipif(os.name != "posix" or shutil.which("bash") is None, reason="needs a POSIX bash")

TAIL = "Copyright (C) 2020 Free Software Foundation, Inc.\nWritten by Keisuke Nishida, Roger While\n"


def _step_script() -> str:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["tests"]["steps"]
    (step,) = [s for s in steps if s.get("name", "").startswith("Install GnuCOBOL")]
    return step["run"]


def _run_step(tmp_path: Path, cobc_output: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "version.txt").write_text(cobc_output, encoding="utf-8")
    (bin_dir / "sudo").write_text("#!/bin/sh\nexit 0\n")  # stands in for `sudo apt-get ...`
    (bin_dir / "cobc").write_text(f'#!/bin/sh\ncat "{tmp_path / "version.txt"}"\n')
    for name in ("sudo", "cobc"):
        (bin_dir / name).chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    return subprocess.run(["bash", "-eo", "pipefail", "-c", _step_script()], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("first_line", [
    "(GnuCOBOL) 3.1.2",
    "(GnuCOBOL) 3.1.2.0",
    "cobc (GnuCOBOL) 3.1.2",
    "cobc (GnuCOBOL) 3.1.2.0",
])
def test_accepts_3_1_2_and_3_1_2_0(tmp_path, first_line):
    cp = _run_step(tmp_path, first_line + "\n" + TAIL)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert first_line in cp.stdout


@pytest.mark.parametrize("first_line", [
    "(GnuCOBOL) 3.1.20",
    "(GnuCOBOL) 3.1.21",
    "(GnuCOBOL) 3.1.1.0",
    "cobc (GnuCOBOL) 3.1.20",
    "cobc (GnuCOBOL) 3.1.21",
    "cobc (GnuCOBOL) 3.1.1.0",
    "cobc (OpenCOBOL) 3.1.2",
    "cobc (OpenCOBOL) 3.1.2.0",
])
def test_rejects_other_versions_and_other_compilers(tmp_path, first_line):
    cp = _run_step(tmp_path, first_line + "\n" + TAIL)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert "::error::expected (GnuCOBOL) 3.1.2" in cp.stdout


@pytest.mark.parametrize("first_line", [
    "unexpected-prefix (GnuCOBOL) 3.1.2.0",
    "unexpected-prefix (GnuCOBOL) 3.1.2",
    "xcobc (GnuCOBOL) 3.1.2",
    "foo cobc (GnuCOBOL) 3.1.2.0",
    "cobc  (GnuCOBOL) 3.1.2",
    "cobc(GnuCOBOL) 3.1.2",
    " (GnuCOBOL) 3.1.2",
    " cobc (GnuCOBOL) 3.1.2.0",
])
def test_rejects_any_prefix_other_than_the_two_expected_ones(tmp_path, first_line):
    cp = _run_step(tmp_path, first_line + "\n" + TAIL)
    assert cp.returncode == 1, cp.stdout + cp.stderr
    assert "::error::expected (GnuCOBOL) 3.1.2" in cp.stdout


def test_only_the_first_line_counts(tmp_path):
    cp = _run_step(tmp_path, "cobc (GnuCOBOL) 3.2.0\n(GnuCOBOL) 3.1.2\n" + TAIL)
    assert cp.returncode == 1, cp.stdout + cp.stderr

"""INTEGRATION tests for stdin input and the no-pull policy: need a RUNNING Docker daemon. Skipped otherwise.

STATUS: written but NOT RUN by the author (no Docker daemon was running on the authoring machine).
Treat them as unverified until you run them. Images are built with the commands of
sandbox/scripts/build_images.py (digest-pinned bases), like test_docker_e2e.py.

Run (from repo root):   python -m pytest sandbox/tests/integration/test_docker_stdin.py -m integration -v
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

import run_case as rc
from app.services.comparator import compare

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
CFG = rc.RunnerConfig(timeout_s=20.0)

sys.path.insert(0, str(ROOT / "sandbox" / "scripts"))
import build_images as bi  # noqa: E402

# ACCEPT reads one line from standard input. PIC X(5) with a 5-character input gives an exact, unpadded DISPLAY.
ACCEPT_PROGRAM = (
    "       IDENTIFICATION DIVISION.\n"
    "       PROGRAM-ID. STDINPROBE.\n"
    "       DATA DIVISION.\n"
    "       WORKING-STORAGE SECTION.\n"
    "       01 WS-IN PIC X(5).\n"
    "       PROCEDURE DIVISION.\n"
    "           ACCEPT WS-IN.\n"
    "           DISPLAY \"GOT=\" WS-IN.\n"
    "           STOP RUN.\n"
)
GOOD_CANDIDATE = "import sys\nprint('GOT=' + sys.stdin.readline().rstrip('\\n')[:5].ljust(5))\n"
BROKEN_CANDIDATE = "import sys\nsys.stdin.readline()\nprint('GOT=WORLD')\n"


def docker(*args, **kw):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **kw)


@pytest.fixture(scope="module")
def images():
    cmds = bi.build_commands(json.loads(bi.LOCK.read_text()))
    for tag in (CFG.cobol_image, CFG.python_image):
        assert tag in cmds, f"RunnerConfig uses image {tag}, but images.lock.json does not build it"
        cp = docker(*cmds[tag][1:], timeout=1800)
        assert cp.returncode == 0, cp.stderr[-2000:]


@pytest.fixture
def setup(tmp_path, images):
    src = tmp_path / "stdinprobe.cbl"
    src.write_text(ACCEPT_PROGRAM)
    inp = tmp_path / "in.dat"
    inp.write_bytes(b"HELLO\n")
    eng = rc.RunnerEngine(CFG, tmp_path / "work")
    comp = eng.compile_cobol(src)
    assert comp.status == "ok", comp.log_text
    return eng, comp, inp, tmp_path


def candidate(tmp_path, body, name="cand.py"):
    p = tmp_path / name
    p.write_text(body)
    return p


def test_accept_reads_stdin_and_matching_candidate_matches(setup):
    eng, comp, inp, tmp = setup
    c = eng.run_cobol_case(comp, inp, "r1", "c1", stdin=True)
    p = eng.run_python_case(candidate(tmp, GOOD_CANDIDATE), 1, inp, "r1", "c1", stdin=True)
    assert (c.status, c.exit_code, c.stdout) == ("ok", 0, "GOT=HELLO\n"), c.stderr
    assert (p.status, p.exit_code, p.stdout) == ("ok", 0, "GOT=HELLO\n"), p.stderr
    assert c.input_sha256 == p.input_sha256
    assert compare(c, p).verdict == "MATCH"


def test_broken_candidate_is_not_a_match(setup):
    eng, comp, inp, tmp = setup
    c = eng.run_cobol_case(comp, inp, "r1", "c2", stdin=True)
    p = eng.run_python_case(candidate(tmp, BROKEN_CANDIDATE, "broken.py"), 2, inp, "r1", "c2", stdin=True)
    assert compare(c, p).verdict == "MISMATCH_OUTPUT"


def test_missing_image_is_infra_error_and_is_not_pulled(setup):
    eng, comp, inp, tmp = setup
    missing = rc.RunnerEngine(rc.RunnerConfig(timeout_s=20.0, python_image="verishift-no-such-image:never"),
                              tmp / "work2")
    r = missing.run_python_case(candidate(tmp, GOOD_CANDIDATE), 1, inp, "r1", "c3", stdin=True)
    assert r.status == "infra_error", (r.exit_code, r.stderr)
    assert "pulling" not in r.stderr.lower()

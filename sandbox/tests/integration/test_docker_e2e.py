"""INTEGRATION tests: need a RUNNING Docker daemon. Skipped automatically otherwise.

STATUS: written but NOT RUN by the author (the authoring sandbox had no Docker daemon).
Treat them as unverified until you run them. They build the two images, so the first run is slow.

Run (from repo root):   python -m pytest sandbox/tests/integration -m integration -v
"""
import subprocess
from pathlib import Path

import pytest

import run_case as rc

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "sandbox" / "tests" / "data"
CFG = rc.RunnerConfig(timeout_s=20.0)


def docker(*args, **kw):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **kw)


@pytest.fixture(scope="module")
def images():
    for tag, ctx in ((CFG.cobol_image, "sandbox/cobol"), (CFG.python_image, "sandbox/python")):
        cp = docker("build", "-t", tag, str(ROOT / ctx), timeout=1800)
        assert cp.returncode == 0, cp.stderr[-2000:]


@pytest.fixture
def engine(tmp_path, images):
    return rc.RunnerEngine(CFG, tmp_path / "work")


def input_file(tmp_path, text="000100000\n"):
    p = tmp_path / "in.dat"
    p.write_text(text)
    return p


def py_file(tmp_path, body):
    p = tmp_path / "cand.py"
    p.write_text(body)
    return p


def test_cobol_compile_and_boundary_cases(engine, tmp_path):
    comp = engine.compile_cobol(DATA / "premium.cbl")
    assert comp.status == "ok", comp.log_text
    for rec, flag in (("000099999", "N"), ("000100000", "Y"), ("000100001", "Y")):
        r = engine.run_cobol_case(comp, input_file(tmp_path, rec + "\n"), "r1", f"c-{rec}")
        assert (r.status, r.exit_code, r.stdout) == ("ok", 0, f"PREMIUM-FLAG={flag}\n")
        assert r.image_digest.startswith("sha256:")


def test_cobol_compile_error_is_reported(engine, tmp_path):
    bad = tmp_path / "bad.cbl"
    bad.write_text("       IDENTIFICATION DIVISION.\n       PROGRAM-ID. BAD.\n       PROCEDURE DIVISION.\n           THIS IS NOT COBOL.\n")
    comp = engine.compile_cobol(bad)
    assert comp.status == "compile_error"
    assert engine.run_cobol_case(comp, input_file(tmp_path), "r1", "c1").status == "compile_error"


def test_python_candidate_matches_reference_on_boundaries(engine, tmp_path):
    comp = engine.compile_cobol(DATA / "premium.cbl")
    for rec in ("000099999", "000100000", "000100001"):
        inp = input_file(tmp_path, rec + "\n")
        a = engine.run_cobol_case(comp, inp, "r1", f"c-{rec}")
        b = engine.run_python_case(DATA / "premium_candidate.py", 1, inp, "r1", f"c-{rec}")
        assert (a.status, b.status) == ("ok", "ok")
        assert a.stdout == b.stdout and a.input_sha256 == b.input_sha256


def test_python_infinite_loop_times_out_and_container_is_gone(engine, tmp_path):
    eng = rc.RunnerEngine(rc.RunnerConfig(timeout_s=3.0), engine.workdir)
    r = eng.run_python_case(py_file(tmp_path, "while True:\n    pass\n"), 1, input_file(tmp_path), "r1", "loop")
    assert (r.status, r.exit_code) == ("timeout", None)
    assert "verishift-py-" not in docker("ps", "-a", "--format", "{{.Names}}").stdout


def test_python_output_flood_is_limited(engine, tmp_path):
    cfg = rc.RunnerConfig(timeout_s=20.0, output_cap_bytes=10_000)
    eng = rc.RunnerEngine(cfg, engine.workdir)
    r = eng.run_python_case(py_file(tmp_path, "while True:\n    print('x' * 1000)\n"), 1, input_file(tmp_path), "r1", "flood")
    assert r.status == "output_limit" and r.stdout_truncated


def test_network_is_blocked(engine, tmp_path):
    code = ("import socket\ntry:\n    socket.create_connection(('1.1.1.1', 53), timeout=3)\n    print('CONNECTED')\n"
            "except OSError:\n    print('BLOCKED')\n")
    r = engine.run_python_case(py_file(tmp_path, code), 1, input_file(tmp_path), "r1", "net")
    assert r.stdout.strip() == "BLOCKED"


def test_root_filesystem_is_read_only_and_user_is_unprivileged(engine, tmp_path):
    code = ("import os\nprint(os.getuid())\ntry:\n    open('/etc/pwned', 'w')\n    print('WROTE')\n"
            "except OSError:\n    print('READONLY')\n")
    r = engine.run_python_case(py_file(tmp_path, code), 1, input_file(tmp_path), "r1", "ro")
    assert r.stdout.split() == ["10001", "READONLY"]


def test_python_can_write_declared_output_dir(engine, tmp_path):
    code = "import verishift_io\nwith verishift_io.open_output('o.txt') as f:\n    f.write('A\\n')\n"
    r = engine.run_python_case(py_file(tmp_path, code), 1, input_file(tmp_path), "r1", "outf")
    assert r.status == "ok" and [(f.name, f.size) for f in r.output_files] == [("o.txt", 2)]


def test_memory_limit_kills_process(engine, tmp_path):
    cfg = rc.RunnerConfig(timeout_s=20.0, memory_mb=64)
    eng = rc.RunnerEngine(cfg, engine.workdir)
    r = eng.run_python_case(py_file(tmp_path, "x = bytearray(512 * 1024 * 1024)\nprint(len(x))\n"), 1,
                            input_file(tmp_path), "r1", "oom")
    assert r.status == "runtime_error" and r.exit_code == 137


# ---- review-round integration tests (Findings 1-3). WRITTEN, NEVER RUN. ----------

def test_uncaught_exception_is_runtime_error(engine, tmp_path):
    r = engine.run_python_case(py_file(tmp_path, "raise ValueError('boom')\n"), 1, input_file(tmp_path), "r1", "exc")
    assert (r.status, r.exit_code) == ("runtime_error", 1) and "ValueError" in r.stderr


@pytest.mark.parametrize("n", [1, 3])
def test_intentional_exit_code_stays_ok(engine, tmp_path, n):
    r = engine.run_python_case(py_file(tmp_path, f"import sys\nsys.exit({n})\n"), 1, input_file(tmp_path), "r1", f"ex{n}")
    assert (r.status, r.exit_code) == ("ok", n)


def test_single_huge_file_is_stopped_by_fsize_ulimit(engine, tmp_path):
    cfg = rc.RunnerConfig(timeout_s=30.0, output_file_cap_bytes=1_000_000)
    eng = rc.RunnerEngine(cfg, engine.workdir)
    code = "with open('/work/out/big.bin','wb') as f:\n    f.write(b'z' * 200_000_000)\n"
    r = eng.run_python_case(py_file(tmp_path, code), 1, input_file(tmp_path), "r1", "fsize")
    assert r.status == "output_limit"
    out = engine.workdir / "cases" / "fsize" / "python" / "v1" / "out"
    assert sum(p.stat().st_size for p in out.iterdir()) <= 1_000_000 + 4096


def test_file_count_flood_is_stopped_by_watchdog(engine, tmp_path):
    cfg = rc.RunnerConfig(timeout_s=30.0, output_max_files=50)
    eng = rc.RunnerEngine(cfg, engine.workdir)
    code = "i = 0\nwhile True:\n    open(f'/work/out/f{i}', 'w').close()\n    i += 1\n"
    r = eng.run_python_case(py_file(tmp_path, code), 1, input_file(tmp_path), "r1", "files")
    assert r.status == "output_limit"
    assert "verishift-py-" not in docker("ps", "-a", "--format", "{{.Names}}").stdout


def test_many_medium_files_hit_total_cap(engine, tmp_path):
    cfg = rc.RunnerConfig(timeout_s=30.0, output_total_cap_bytes=5_000_000, output_file_cap_bytes=1_000_000)
    eng = rc.RunnerEngine(cfg, engine.workdir)
    code = "i = 0\nwhile True:\n    open(f'/work/out/f{i}', 'wb').write(b'z' * 900_000)\n    i += 1\n"
    assert eng.run_python_case(py_file(tmp_path, code), 1, input_file(tmp_path), "r1", "total").status == "output_limit"


def test_timeout_leaves_no_container_and_orphan_sweep_reports_clean(engine, tmp_path):
    eng = rc.RunnerEngine(rc.RunnerConfig(timeout_s=2.0), engine.workdir)
    for i in range(3):
        eng.run_python_case(py_file(tmp_path, "while True:\n    pass\n"), 1, input_file(tmp_path), "r1", f"t{i}")
    assert eng.cleanup_failures == []
    assert docker("ps", "-a", "-q", "--filter", f"label={rc.MANAGED_LABEL}").stdout.strip() == ""
    assert eng.sweep_orphans() == []

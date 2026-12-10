"""INTEGRATION tests: need a RUNNING Docker daemon. Skipped automatically otherwise.

STATUS: written but NOT RUN by the author (the authoring sandbox had no Docker daemon).
Treat them as unverified until you run them. They build the two images, so the first run is slow.
The images are built with the commands of sandbox/scripts/build_images.py (digest-pinned bases from
sandbox/images.lock.json), never with a plain `docker build`, which would overwrite them with floating-tag builds.

Run (from repo root):   python -m pytest sandbox/tests/integration -m integration -v
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

import run_case as rc

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "sandbox" / "tests" / "data"
CFG = rc.RunnerConfig(timeout_s=20.0)

sys.path.insert(0, str(ROOT / "sandbox" / "scripts"))
import build_images as bi  # noqa: E402


def docker(*args, **kw):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **kw)


@pytest.fixture(scope="module")
def images():
    # Same commands as `python sandbox/scripts/build_images.py`: digest-pinned bases when images.lock.json records
    # them (floating tag plus a warning from that script when it does not). Do NOT `docker build` the contexts
    # directly here: that uses the Dockerfiles' floating-tag defaults and retags the pinned images.
    cmds = bi.build_commands(json.loads(bi.LOCK.read_text()))
    for tag in (CFG.cobol_image, CFG.python_image):
        assert tag in cmds, f"RunnerConfig uses image {tag}, but images.lock.json does not build it"
        cp = docker(*cmds[tag][1:], timeout=1800)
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


# ---- verification pipeline on real containers (WRITTEN, NEVER RUN by the author) -----------

def _verify(engine, tmp_path, repeat, sub):
    import verify_sample as vs
    return vs.run_verification(engine, vs.DATA / "premium.cbl", vs.DATA / "premium_candidate.py",
                               vs.load_cases(vs.DATA / "premium_cases.json"), tmp_path / sub,
                               mutants=vs.load_mutants(vs.DATA / "mutants" / "mutants.json"), repeat=repeat)


def test_verify_sample_end_to_end_and_deterministic(engine, tmp_path):
    rep = _verify(engine, tmp_path, 5, "a")
    assert rep["all_runs_stable"] is True                      # 5 identical runs per case per implementation
    assert [c["verdict"] for c in rep["baseline"]["cases"]] == ["MATCH"] * 6
    assert (rep["mutation"]["total"], rep["mutation"]["detected"]) == (4, 3)
    assert rep["mutation"]["unexpected"] == [] and rep["mutation"]["undetected_needing_triage"] == ["premium_equiv.py"]
    assert rep["ok"] is True


def test_verdict_hash_is_reproducible_across_invocations(engine, tmp_path):
    assert _verify(engine, tmp_path, 1, "a")["verdicts_sha256"] == _verify(engine, tmp_path, 1, "b")["verdicts_sha256"]


def test_verify_sample_cli_exit_code(engine, tmp_path):
    cp = subprocess.run([__import__("sys").executable, str(ROOT / "sandbox" / "runner" / "verify_sample.py"),
                         "--workdir", str(tmp_path / "cli"), "--repeat", "2"], capture_output=True, text=True, timeout=1800)
    assert cp.returncode == 0, cp.stdout[-2000:] + cp.stderr[-2000:]
    assert "RESULT: OK" in cp.stdout and (tmp_path / "cli" / "report.json").exists()


# ---- review round: exact stdout bytes and unstable outputs in REAL containers (WRITTEN, NEVER RUN) --------

def test_invalid_utf8_stdout_is_captured_exactly_in_a_container(engine, tmp_path):
    code = "import sys\nsys.stdout.buffer.write(b'x\\xff\\n')\n"
    r = engine.run_python_case(py_file(tmp_path, code), 1, input_file(tmp_path), "r1", "bad-utf8")
    assert r.schema_version == "1.1" and r.stdout_bytes() == b"x\xff\n" and r.stdout_raw_b64 is not None


def test_different_invalid_bytes_are_a_mismatch_against_real_cobol(engine, tmp_path):
    import verify_sample as vs
    cbl = tmp_path / "bad.cbl"
    cbl.write_text('       IDENTIFICATION DIVISION.\n       PROGRAM-ID. BADOUT.\n       PROCEDURE DIVISION.\n'
                   '           DISPLAY "FLAG=" X"FF"\n           STOP RUN.\n')
    cases = [vs.Case("C1", b"000100000\n", "invalid utf-8")]
    same = py_file(tmp_path, "import sys\nsys.stdout.buffer.write(b'FLAG=\\xff\\n')\n")
    rep = vs.run_verification(engine, cbl, same, cases, tmp_path / "a", repeat=2)
    assert rep["baseline"]["cases"][0]["verdict"] == "MATCH"
    other = tmp_path / "other.py"
    other.write_text("import sys\nsys.stdout.buffer.write(b'FLAG=\\xfe\\n')\n")
    rep = vs.run_verification(engine, cbl, other, cases, tmp_path / "b", repeat=2)
    assert rep["baseline"]["cases"][0]["verdict"] == "MISMATCH_OUTPUT"


def test_unstable_candidate_output_file_is_reported_in_a_container(engine, tmp_path):
    import verify_sample as vs
    cand = py_file(tmp_path, "import os, verishift_io\nwith verishift_io.open_output('o.txt') as f:\n"
                             "    f.write(os.urandom(8).hex())\nprint('PREMIUM-FLAG=Y')\n")
    rep = vs.run_verification(engine, vs.DATA / "premium.cbl", cand, [vs.Case("C1", b"000100000\n", "x")],
                              tmp_path / "u", repeat=3)
    d = rep["baseline"]["cases"][0]["determinism"]
    assert d["python_unstable_fields"] == ["output_files:o.txt"] and rep["ok"] is False

"""INTEGRATION tests (REAL Docker): an unwritable output or meta folder must fail closed as infra_error.

Background: Docker Desktop on Windows was observed failing every container write into a bind mount whose host path
has 17 or more separators (EIO). Before the readiness check, that turned an uncaught exception into status 'ok'
with exit 1 (MISMATCH_EXIT instead of PY_RUNTIME_ERROR) and silently lost the candidate's output files.

Portable reproduction: the meta or output mount is made read-only (EROFS), which breaks writes as reliably as the
deep path does. The Windows-only test uses a real deep path. Needs the images from sandbox/scripts/build_images.py;
these tests do NOT build them. Skipped without a Docker daemon (sandbox/tests/conftest.py); a skip is not evidence.
"""
import os
import subprocess

import pytest

import run_case as rc

pytestmark = pytest.mark.integration

CFG = rc.RunnerConfig(timeout_s=30.0)
# Prints "CANDIDATE RAN" first (so a run that should have been refused is detectable in stdout), then writes an
# output file, then raises.
CANDIDATE = (
    "import os\n"
    "print('CANDIDATE RAN')\n"
    "open(os.path.join(os.environ['VERISHIFT_OUTPUT_DIR'], 'o.txt'), 'w').write('hi')\n"
    "raise ValueError('boom')\n"
)
GOOD = "import os\nopen(os.path.join(os.environ['VERISHIFT_OUTPUT_DIR'], 'o.txt'), 'w').write('hi')\nprint('done')\n"


@pytest.fixture(scope="module", autouse=True)
def images():
    cp = subprocess.run(["docker", "image", "inspect", CFG.python_image], capture_output=True, text=True)
    assert cp.returncode == 0, f"{CFG.python_image} is missing: run python sandbox/scripts/build_images.py"


def files(tmp_path, body):
    code = tmp_path / "cand.py"
    code.write_text(body)
    inp = tmp_path / "in.dat"
    inp.write_bytes(b"x\n")
    return code, inp


def readonly(target):
    """A patched _mount that makes the bind mount for `target` read-only (all other mounts unchanged)."""
    real = rc._mount

    def _mount(source, tgt, readonly):
        return real(source, tgt, readonly or tgt == target)
    return _mount


def assert_failed_closed(r):
    assert r.status == "infra_error", (r.status, r.exit_code, r.stderr[-500:])
    assert r.stderr.startswith(rc.NOT_READY_NOTE.decode())
    assert "CANDIDATE RAN" not in r.stdout          # the candidate never started
    assert r.output_files == []


@pytest.mark.parametrize("target", ["/work/meta", "/work/out"])
def test_unwritable_runner_folder_is_infra_error_and_the_candidate_never_runs(tmp_path, monkeypatch, target):
    monkeypatch.setattr(rc, "_mount", readonly(target))
    code, inp = files(tmp_path, CANDIDATE)
    r = rc.RunnerEngine(CFG, tmp_path / "work").run_python_case(code, 1, inp, "r1", "c1")
    assert_failed_closed(r)
    assert "readiness check failed" in r.stderr     # the launcher's own reason is kept after the runner's note


def test_unwritable_folder_in_stdin_mode_is_also_infra_error(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "_mount", readonly("/work/meta"))
    code, inp = files(tmp_path, CANDIDATE)
    assert_failed_closed(rc.RunnerEngine(CFG, tmp_path / "work").run_python_case(code, 1, inp, "r1", "c1", stdin=True))


def test_writable_folders_still_give_normal_results(tmp_path):
    eng = rc.RunnerEngine(CFG, tmp_path / "work")
    code, inp = files(tmp_path, GOOD)
    r = eng.run_python_case(code, 1, inp, "r1", "ok")
    assert (r.status, r.exit_code, r.stdout) == ("ok", 0, "done\n"), r.stderr
    assert [(f.name, f.size) for f in r.output_files] == [("o.txt", 2)]   # the write probe is never listed
    assert (tmp_path / "work" / "cases" / "ok" / "python" / "v1" / "meta" / rc.READY_FILE).is_file()
    code.write_text(CANDIDATE)                       # the first run is finished; reuse the file for the crash case
    r2 = eng.run_python_case(code, 1, inp, "r1", "boom")
    assert (r2.status, r2.exit_code) == ("runtime_error", 1), r2.stderr    # uncaught exception still detected
    assert [(f.name, f.size) for f in r2.output_files] == [("o.txt", 2)]


@pytest.mark.skipif(os.name != "nt", reason="the deep-path EIO was observed only with Docker Desktop on Windows")
def test_deep_windows_mount_path_never_reports_a_program_result(tmp_path):
    """Real deep path. Either the folders work (normal runtime_error, nothing lost) or the run fails closed;
    'ok' with a lost exception record or lost output files is never acceptable."""
    base_depth = str(tmp_path).count("\\")
    extra = max(1, 18 - base_depth - 5)            # the engine adds cases/<case>/python/v1/out (5 levels)
    workdir = tmp_path.joinpath(*["d"] * extra)
    code, inp = files(tmp_path, CANDIDATE)
    r = rc.RunnerEngine(CFG, workdir).run_python_case(code, 1, inp, "r1", "c1")
    out_dir = workdir / "cases" / "c1" / "python" / "v1" / "out"
    print(f"out-dir separators={str(out_dir).count(chr(92))} status={r.status}")
    if r.status == "infra_error":
        assert_failed_closed(r)
    else:
        assert (r.status, r.exit_code) == ("runtime_error", 1), r.stderr
        assert [(f.name, f.size) for f in r.output_files] == [("o.txt", 2)]

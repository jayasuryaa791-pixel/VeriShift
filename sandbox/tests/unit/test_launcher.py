"""Tests of verishift_run.py using REAL Python subprocesses (host, not a container).

They prove the launcher's exit-code and record semantics only; they say nothing about Docker.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[2] / "harness" / "verishift_run.py"


def run(tmp_path, body, meta=True, out=None):
    cand = tmp_path / "cand.py"
    cand.write_text(body)
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir(exist_ok=True)
    env = {"PATH": "", "PYTHONDONTWRITEBYTECODE": "1"}
    if meta:
        env["VERISHIFT_META_DIR"] = str(meta_dir)
    if out is not None:
        env["VERISHIFT_OUTPUT_DIR"] = str(out)
    cp = subprocess.run([sys.executable, "-B", str(LAUNCHER), str(cand)], env=env, capture_output=True, text=True)
    rec = meta_dir / "uncaught.json"
    return cp, (json.loads(rec.read_text()) if rec.exists() else None)


def test_normal_completion_exit_0_no_record(tmp_path):
    cp, rec = run(tmp_path, "print('hello')\n")
    assert (cp.returncode, cp.stdout, rec) == (0, "hello\n", None)


@pytest.mark.parametrize("code", [0, 1, 3, 42])
def test_intentional_sys_exit_codes_preserved_without_record(tmp_path, code):
    cp, rec = run(tmp_path, f"import sys\nsys.exit({code})\n")
    assert cp.returncode == code and rec is None


def test_intentional_exit_1_after_catching_own_exception_is_not_an_uncaught_exception(tmp_path):
    body = "import sys\ntry:\n    1/0\nexcept ZeroDivisionError:\n    sys.exit(1)\n"
    cp, rec = run(tmp_path, body)
    assert cp.returncode == 1 and rec is None and "Traceback" not in cp.stderr


def test_sys_exit_with_message_is_intentional_exit_1(tmp_path):
    cp, rec = run(tmp_path, "import sys\nsys.exit('bad input')\n")
    assert cp.returncode == 1 and rec is None and "bad input" in cp.stderr


def test_uncaught_exception_recorded_exit_1_traceback_on_stderr(tmp_path):
    cp, rec = run(tmp_path, "print('before')\nraise ValueError('boom')\n")
    assert cp.returncode == 1 and cp.stdout == "before\n"
    assert "Traceback" in cp.stderr and "ValueError: boom" in cp.stderr
    assert rec == {"type": "ValueError", "message": "boom", "errno": None}


def test_syntax_error_in_candidate_is_recorded(tmp_path):
    cp, rec = run(tmp_path, "def f(:\n")
    assert cp.returncode == 1 and rec["type"] == "SyntaxError"


def test_keyboard_interrupt_is_recorded(tmp_path):
    cp, rec = run(tmp_path, "raise KeyboardInterrupt\n")
    assert cp.returncode == 1 and rec["type"] == "KeyboardInterrupt"


def test_efbig_errno_captured_for_file_too_large(tmp_path):
    cp, rec = run(tmp_path, "import errno\nraise OSError(errno.EFBIG, 'File too large')\n")
    assert rec["errno"] == 27


def test_main_guard_runs_and_argv0_is_candidate(tmp_path):
    body = "import sys\nif __name__ == '__main__':\n    print(sys.argv[0].endswith('cand.py'))\n"
    cp, _ = run(tmp_path, body)
    assert cp.stdout == "True\n"


# ---- readiness check: the candidate runs only after the output and meta folders proved writable ----
# (Before this check, a missing or unwritable meta dir let the candidate run and lost its exception record.)

RAN = "import pathlib\npathlib.Path(__file__).with_name('ran.flag').write_text('1')\nraise RuntimeError('x')\n"


def test_without_meta_dir_the_candidate_is_not_run(tmp_path):
    cp, rec = run(tmp_path, RAN, meta=False)
    assert cp.returncode == 3 and rec is None and "readiness check failed" in cp.stderr
    assert not (tmp_path / "ran.flag").exists()


def test_unwritable_meta_dir_means_the_candidate_is_not_run(tmp_path):
    cand = tmp_path / "cand.py"
    cand.write_text(RAN)
    env = {"PATH": "", "VERISHIFT_META_DIR": str(tmp_path / "does-not-exist")}
    cp = subprocess.run([sys.executable, "-B", str(LAUNCHER), str(cand)], env=env, capture_output=True, text=True)
    assert cp.returncode == 3 and "readiness check failed" in cp.stderr and "Traceback" not in cp.stderr
    assert not (tmp_path / "ran.flag").exists()


def test_unwritable_output_dir_means_no_marker_and_the_candidate_is_not_run(tmp_path):
    cp, rec = run(tmp_path, RAN, out=tmp_path / "no-such-out")
    assert cp.returncode == 3 and rec is None and "not writable" in cp.stderr
    assert not (tmp_path / "meta" / "ready").exists()        # the host will report infra_error
    assert not (tmp_path / "ran.flag").exists()


def test_writable_folders_give_a_marker_and_leave_no_probe_file(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    cp, rec = run(tmp_path, "print('hello')\n", out=out)
    assert (cp.returncode, cp.stdout, rec) == (0, "hello\n", None)
    assert (tmp_path / "meta" / "ready").is_file()
    assert list(out.iterdir()) == []                          # the probe is never counted as program output


def test_marker_is_written_before_the_candidate_runs(tmp_path):
    body = "import os\nprint(os.path.isfile(os.path.join(os.environ['VERISHIFT_META_DIR'], 'ready')))\n"
    cp, _ = run(tmp_path, body)
    assert cp.stdout == "True\n"


def test_wrong_usage_exit_2(tmp_path):
    cp = subprocess.run([sys.executable, str(LAUNCHER)], capture_output=True, text=True)
    assert cp.returncode == 2

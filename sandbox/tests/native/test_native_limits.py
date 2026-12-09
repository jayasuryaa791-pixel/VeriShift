"""NATIVE tests (real processes on THIS machine, NO container): kernel RLIMIT_FSIZE behaviour that
`docker run --ulimit fsize=` relies on. Whether Docker applies the ulimit identically on Docker Desktop /
WSL2 is NOT tested here (needs the integration tests). POSIX only."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import run_case as rc

pytestmark = pytest.mark.skipif(os.name != "posix", reason="RLIMIT_FSIZE is POSIX")
LAUNCHER = Path(rc.DEFAULT_HARNESS_DIR) / "verishift_run.py"
LIMIT = 100_000


def limited():
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (LIMIT, LIMIT))


def run_launcher(tmp_path, body):
    cand = tmp_path / "cand.py"
    cand.write_text(body)
    meta = tmp_path / "meta"; meta.mkdir()
    env = dict(os.environ, VERISHIFT_META_DIR=str(meta))
    cp = subprocess.run([sys.executable, str(LAUNCHER), str(cand)], capture_output=True, env=env,
                        preexec_fn=limited, timeout=30, cwd=tmp_path)
    return cp, meta


def test_python_write_past_fsize_raises_efbig_and_is_classified_output_limit(tmp_path):
    cp, meta = run_launcher(tmp_path, "with open('big.bin','wb') as f:\n    f.write(b'z' * 1_000_000)\n")
    rec = rc.read_uncaught(meta)
    assert rec is not None and rec["errno"] == rc.EFBIG
    o = rc.ContainerOutcome(exit_code=cp.returncode, stderr=cp.stderr)
    assert rc.map_status("python", o, rec) == ("output_limit", 1)
    assert (tmp_path / "big.bin").stat().st_size <= LIMIT       # the kernel really capped the file


def test_python_swallowing_efbig_is_not_flagged_by_launcher_but_file_stays_capped(tmp_path):
    cp, meta = run_launcher(tmp_path, "try:\n    open('b','wb').write(b'z'*1_000_000)\nexcept OSError:\n    pass\n")
    assert cp.returncode == 0 and rc.read_uncaught(meta) is None
    assert (tmp_path / "b").stat().st_size <= LIMIT


def test_many_small_files_are_NOT_limited_by_fsize_only_by_watchdog(tmp_path):
    # documents the gap RLIMIT_FSIZE leaves: file COUNT and TOTAL size need the host watchdog
    cp, _ = run_launcher(tmp_path, "for i in range(50):\n    open(f'f{i}','wb').write(b'z'*90_000)\n")
    assert cp.returncode == 0 and len(list(tmp_path.glob("f*"))) == 50
    assert rc.OutputWatch(tmp_path, 1_000_000, 1000, 1_000_000).check() is not None   # total ~4.5 MB > 1 MB


@pytest.mark.native
def test_cobol_write_past_fsize_native(tmp_path):
    import shutil
    if not shutil.which("cobc"):
        pytest.skip("cobc missing")
    src = tmp_path / "w.cbl"
    src.write_text("""       IDENTIFICATION DIVISION.
       PROGRAM-ID. W.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT OUTF ASSIGN TO "big.dat" ORGANIZATION LINE SEQUENTIAL.
       DATA DIVISION.
       FILE SECTION.
       FD OUTF.
       01 REC PIC X(1000).
       PROCEDURE DIVISION.
           OPEN OUTPUT OUTF
           PERFORM 5000 TIMES
               MOVE ALL "A" TO REC
               WRITE REC
           END-PERFORM
           CLOSE OUTF
           STOP RUN.
""")
    exe = tmp_path / "w"
    assert subprocess.run(["cobc", "-x", "-o", str(exe), str(src)], capture_output=True).returncode == 0
    cp = subprocess.run([str(exe)], cwd=tmp_path, capture_output=True, preexec_fn=limited, timeout=30)
    # observed natively: the COBOL binary is killed by SIGXFSZ (Popen reports -25; a container reports 128+25 = 153)
    assert cp.returncode == -25
    assert (tmp_path / "big.dat").stat().st_size <= LIMIT
    docker_style = 128 + (-cp.returncode)
    assert rc.map_status("cobol", rc.ContainerOutcome(exit_code=docker_style)) == ("output_limit", None)

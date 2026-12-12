"""verishift_run - in-container launcher for candidate Python programs.

Usage (inside the container):  python verishift_run.py /work/code/candidate.py

Purpose: tell an UNCAUGHT EXCEPTION apart from an INTENTIONAL exit with the same exit code.
Python exits with status 1 for both an uncaught exception and `sys.exit(1)`, so the exit code
alone cannot separate them.

Behaviour
  * Normal completion                  -> exit 0, nothing recorded.
  * SystemExit (sys.exit(n), raise SystemExit) -> propagated unchanged: exit n. Intentional.
    (sys.exit("msg") prints msg and exits 1, as normal Python does; also treated as intentional.)
  * Any other exception (incl. SyntaxError in the candidate, KeyboardInterrupt, MemoryError):
    the traceback goes to stderr (as normal), a JSON record is written to
    $VERISHIFT_META_DIR/uncaught.json, and the process exits 1.

The host runner reads uncaught.json from a SEPARATE directory (not the output directory), so the
record is never mistaken for program output. LIMITATIONS: the candidate could forge or delete
the record; this is accepted because the threat model is accidents, not a hostile program
(plan 9.1).

Readiness check (fail closed). BEFORE the candidate runs, the launcher checks that its writable folders work:
  1. if $VERISHIFT_OUTPUT_DIR is set: create and delete a probe file there (the candidate's output folder);
  2. write $VERISHIFT_META_DIR/ready (only after step 1 succeeded).
If either step fails, a fixed note goes to stderr and the launcher exits READINESS_EXIT WITHOUT running the
candidate. The host runner treats a finished Python run with no 'ready' marker as infra_error, so an unwritable
folder can never be reported as a program result (observed: Docker Desktop on Windows fails writes into deep
bind-mount paths with EIO, which used to turn an uncaught exception into 'ok' with exit_code 1 and lose the
program's output files). If the candidate itself deletes the marker, the run also becomes infra_error: that
fails closed, which is acceptable.
"""
from __future__ import annotations

import json
import os
import runpy
import sys
import traceback

META_FILE = "uncaught.json"
READY_FILE = "ready"
PROBE_FILE = ".verishift_write_probe"
ENV_META_DIR = "VERISHIFT_META_DIR"
ENV_OUTPUT_DIR = "VERISHIFT_OUTPUT_DIR"
READINESS_EXIT = 3   # informational only: the host decides from the missing marker, not from this code


def _preflight() -> bool:
    """True if the output folder (when configured) and the meta folder are writable; writes the 'ready' marker."""
    out_dir = os.environ.get(ENV_OUTPUT_DIR)
    meta_dir = os.environ.get(ENV_META_DIR)
    if not meta_dir:
        sys.stderr.write("[verishift_run] readiness check failed: VERISHIFT_META_DIR not set; candidate NOT run\n")
        return False
    try:
        if out_dir:
            probe = os.path.join(out_dir, PROBE_FILE)
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("probe")
            os.remove(probe)
        with open(os.path.join(meta_dir, READY_FILE), "w", encoding="utf-8") as fh:
            fh.write("ready")
    except OSError as err:
        sys.stderr.write(f"[verishift_run] readiness check failed: runner folder not writable ({err}); "
                         "candidate NOT run\n")
        return False
    return True


def _record(exc: BaseException) -> None:
    meta_dir = os.environ.get(ENV_META_DIR)
    if not meta_dir:
        sys.stderr.write("[verishift_run] VERISHIFT_META_DIR not set: uncaught exception NOT recorded\n")
        return
    payload = {
        "type": type(exc).__name__,
        "message": str(exc)[:500],
        "errno": getattr(exc, "errno", None) if isinstance(exc, OSError) else None,
    }
    try:
        with open(os.path.join(meta_dir, META_FILE), "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
    except OSError as err:
        sys.stderr.write(f"[verishift_run] cannot record uncaught exception: {err}\n")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: verishift_run.py <candidate.py>\n")
        return 2
    if not _preflight():
        return READINESS_EXIT
    try:
        runpy.run_path(argv[1], run_name="__main__")
    except SystemExit:
        raise  # intentional exit: keep Python's own semantics and exit code
    except BaseException as exc:  # noqa: BLE001 - everything else is an uncaught exception
        traceback.print_exception(type(exc), exc, exc.__traceback__)
        _record(exc)
        sys.stdout.flush()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

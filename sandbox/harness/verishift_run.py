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
(plan 9.1). If the meta dir is unset or unwritable the exception cannot be recorded; the process
still exits 1 and the runner will then report 'ok' with exit_code 1 (a stderr note is printed).
"""
from __future__ import annotations

import json
import os
import runpy
import sys
import traceback

META_FILE = "uncaught.json"
ENV_META_DIR = "VERISHIFT_META_DIR"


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

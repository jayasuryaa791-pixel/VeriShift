"""verishift_io - controlled batch adapter for generated Python (runs INSIDE the container).

Generated programs must call open_input() / open_output() instead of open().

PROPOSED mechanism (NOT in the architecture plan, which only says the adapter exists):
the runner passes two environment variables into the container.
  VERISHIFT_INPUT       absolute path of the single read-only input file
  VERISHIFT_OUTPUT_DIR  absolute path of the writable per-case output directory
Stdout is used directly for DISPLAY-style output (print).

This module only uses the standard library.
"""
from __future__ import annotations

import os
import re
from typing import TextIO

ENV_INPUT = "VERISHIFT_INPUT"
ENV_OUTPUT_DIR = "VERISHIFT_OUTPUT_DIR"

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class AdapterError(RuntimeError):
    """Raised for misuse of the adapter (missing env var, unsafe file name)."""


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise AdapterError(f"{name} is not set; run this program through the VeriShift runner")
    return value


def open_input() -> TextIO:
    """Open the single input file for reading (text, '\\n' line endings)."""
    return open(_env(ENV_INPUT), "r", encoding="utf-8", newline="")


def open_output(name: str = "output.dat") -> TextIO:
    """Open an output file for writing inside the per-case output directory.

    `name` must be a plain file name (no directories, no leading dot).
    Lines are written with '\\n' (no newline translation).
    """
    if not _SAFE_NAME.match(name) or ".." in name:
        raise AdapterError(f"unsafe output file name: {name!r}")
    return open(os.path.join(_env(ENV_OUTPUT_DIR), name), "w", encoding="utf-8", newline="\n")

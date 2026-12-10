"""Runner JSON contract (Member 1 -> Members 3 and 4).

Source: VeriShift architecture plan Draft v0.1, Section 12.2.
One object per test case per implementation, written by sandbox/runner/run_case.py.

Field names, nullability and enum values follow the plan exactly.
Anything the plan does NOT specify is marked "OPEN" below and must be settled by
Member 1 with consumers (M3, M4) in a contract PR. Do not treat OPEN items as decided.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCHEMA_VERSION = "1.0"          # legacy: stdout is lossy decoded text only; this is still the model default
SCHEMA_VERSION_BYTES = "1.1"    # adds stdout_sha256 / stdout_raw_b64 so byte-exactness is verifiable (see below)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

Impl = Literal["cobol", "python"]
RunnerStatus = Literal[
    "ok", "compile_error", "runtime_error", "timeout", "output_limit", "infra_error"
]


class OutputFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    sha256: str
    size: int
    path: str


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_s: float
    memory_mb: int
    cpus: float
    pids: int


class CompileInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    flags: list[str]
    log_path: str


class RunnerResult(BaseModel):
    """One runner result: one test case, one implementation."""

    # extra="forbid": unknown fields are rejected so contract drift is caught early.
    model_config = ConfigDict(extra="forbid")

    # "1.0" = original contract. "1.1" = same fields plus stdout_sha256 (+ stdout_raw_b64 when stdout is not valid
    # UTF-8). The runner now emits "1.1". The default stays "1.0" so existing producers/fixtures keep validating.
    schema_version: Literal["1.0", "1.1"] = SCHEMA_VERSION
    run_id: str
    case_id: str
    impl: Impl
    # Plan: "integer | null (null for cobol)".
    code_version: Optional[int] = None
    status: RunnerStatus
    # Plan: "integer | null". OPEN: when is it null? (e.g. timeout, infra_error) - confirm.
    exit_code: Optional[int] = None
    stdout: str  # utf-8 text decoded with errors="replace", possibly truncated: LOSSY if the program wrote non-UTF-8
    stderr: str  # possibly truncated
    stdout_truncated: bool
    stderr_truncated: bool
    output_files: list[OutputFile] = Field(default_factory=list)
    input_sha256: str
    duration_ms: int
    image_digest: str
    limits: Limits
    # OPEN: plan shows "compile" for every result; it is only meaningful for the
    # COBOL compile step. Treated as optional here (None for python). Confirm with M3/M4.
    compile: Optional[CompileInfo] = None

    # --- added in schema 1.1 (both None in 1.0) ---
    # SHA-256 (lowercase hex) of the exact captured stdout bytes (after any truncation).
    stdout_sha256: Optional[str] = None
    # Base64 of the exact captured stdout bytes. Present ONLY when those bytes are not valid UTF-8 (otherwise
    # `stdout` already carries them losslessly); lets consumers compare and normalise the true bytes.
    stdout_raw_b64: Optional[str] = None

    @model_validator(mode="after")
    def _check_invariants(self) -> "RunnerResult":
        # status "ok" means the process ended by itself, so there is an exit code.
        if self.status == "ok" and self.exit_code is None:
            raise ValueError("status 'ok' requires a non-null exit_code")
        names = [f.name for f in self.output_files]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"duplicate output file names: {dup}")
        if self.schema_version == "1.0":
            if self.stdout_sha256 is not None or self.stdout_raw_b64 is not None:
                raise ValueError("stdout_sha256 / stdout_raw_b64 require schema_version '1.1'")
            return self
        if self.stdout_sha256 is None or not _HEX64.match(self.stdout_sha256):
            raise ValueError("schema_version '1.1' requires stdout_sha256 as 64 lowercase hex characters")
        if self.stdout_raw_b64 is None:
            raw = self.stdout.encode("utf-8")
        else:
            try:
                raw = base64.b64decode(self.stdout_raw_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("stdout_raw_b64 is not valid base64") from exc
        if hashlib.sha256(raw).hexdigest() != self.stdout_sha256:
            raise ValueError("stdout_sha256 does not match the stdout bytes (stdout or stdout_raw_b64 is inconsistent)")
        if self.stdout_raw_b64 is not None and raw.decode("utf-8", errors="replace") != self.stdout:
            raise ValueError("stdout is not the lossy UTF-8 decoding of stdout_raw_b64")
        return self

    def stdout_bytes(self) -> Optional[bytes]:
        """The exact captured stdout bytes, or None for a legacy 1.0 result (not recoverable)."""
        if self.schema_version == "1.0":
            return None
        return base64.b64decode(self.stdout_raw_b64) if self.stdout_raw_b64 is not None else self.stdout.encode("utf-8")

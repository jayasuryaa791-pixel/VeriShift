"""Runner JSON contract (Member 1 -> Members 3 and 4).

Source: VeriShift architecture plan Draft v0.1, Section 12.2.
One object per test case per implementation, written by sandbox/runner/run_case.py.

Field names, nullability and enum values follow the plan exactly.
Anything the plan does NOT specify is marked "OPEN" below and must be settled by
Member 1 with consumers (M3, M4) in a contract PR. Do not treat OPEN items as decided.
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1.0"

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

    schema_version: Literal["1.0"] = SCHEMA_VERSION
    run_id: str
    case_id: str
    impl: Impl
    # Plan: "integer | null (null for cobol)".
    code_version: Optional[int] = None
    status: RunnerStatus
    # Plan: "integer | null". OPEN: when is it null? (e.g. timeout, infra_error) - confirm.
    exit_code: Optional[int] = None
    stdout: str  # utf-8, possibly truncated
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

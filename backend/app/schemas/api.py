from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorEnvelope(BaseModel):
    error: ErrorDetail


class ProjectCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None


class ProjectResponse(BaseModel):
    id: str
    name: str
    description: str | None = None
    created_at: datetime


class FileValidationReport(BaseModel):
    valid: bool = True
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class FileUploadResponse(BaseModel):
    file_id: str
    role: Literal["cobol_source", "input_data", "expected_output"]
    filename: str
    sha256: str
    size: int
    validation: FileValidationReport


class RunConfig(BaseModel):
    seed: int = 42
    case_budget: int = Field(default=50, ge=1)
    model_id: str = "gemini-2.5-flash"
    prompt_version: str = "v1"
    normalisation: dict[str, Any] = Field(default_factory=dict)
    mode: Literal["verishift", "baseline"] = "verishift"


class RunCreateRequest(BaseModel):
    project_id: str
    config: RunConfig = Field(default_factory=RunConfig)


class RunQueuedResponse(BaseModel):
    run_id: str
    status: str = "queued"


class RunStatusResponse(BaseModel):
    run_id: str
    project_id: str
    mode: Literal["verishift", "baseline"]
    status: str
    stage: str | None = None
    started_at: datetime | None = None
    verdict_counts: dict[str, int] = Field(default_factory=dict)
    # The code version verdict_counts belong to: the reviewed one, else the LATEST one. None (and no counts) when
    # that version has no current verification result (not run yet, in progress, failed or interrupted).
    verdict_counts_code_version: int | None = None
    # failed | not_verified | verification_failed | no_differences_observed | differences_found. What the
    # executions showed; independent of any review decision (an accepted run with mismatches stays
    # "differences_found").
    verification_outcome: str | None = None
    code_version: int | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)
    # H1: the CURRENT verification attempt of the reported version (never an older, successful one).
    latest_verification: dict[str, Any] | None = None
    # Pre-H1 evidence of a version that has no attempt: {legacy, reference_invalid_cases, infra_error_cases}.
    legacy_verification: dict[str, Any] | None = None
    acceptable: bool = False
    acceptance_blockers: list[str] = Field(default_factory=list)
    retry_allowed: bool = False
    retry_blocked_reason: str | None = None
    next_actions: list[str] = Field(default_factory=list)


class RuleItem(BaseModel):
    id: str
    description: str
    cobol_lines: list[list[int]] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


class CodeUpdateRequest(BaseModel):
    base_version: int = Field(ge=1)
    source: str
    mappings: list[dict[str, Any]] | None = None


class CodeUpdateResponse(BaseModel):
    version: int
    verification_run_status: str


class VerifyRequest(BaseModel):
    code_version: int = Field(ge=1)


class VerifyResponse(BaseModel):
    code_version: int
    attempt_id: str
    attempt_no: int
    status: str
    redispatched: bool = False
    verification_run_status: str


class ReviewCreateRequest(BaseModel):
    decision: Literal["accept", "reject"]
    code_version: int = Field(ge=1)
    comment: str = ""
    acknowledged_flags: list[str] = Field(default_factory=list)


class ReviewVerification(BaseModel):
    """What the reviewed code version's verification actually showed, returned with every review decision so an
    acceptance can never be read as a successful verification when cases did not MATCH."""

    code_version: int
    test_cases: int
    compared: int
    all_match: bool  # True only when every test case was compared and every verdict is exactly MATCH
    verdict_counts: dict[str, int] = Field(default_factory=dict)
    non_match_cases: list[str] = Field(default_factory=list)


class ReviewCreateResponse(BaseModel):
    review_id: str
    # "accepted" only when all_match; "accepted_with_mismatches" when accepted despite candidate differences
    # (MISMATCH_*, PY_*, MATCH_WHITESPACE_ONLY); "rejected". REFERENCE_INVALID / INFRA_ERROR are never accepted.
    status: str
    verification: ReviewVerification | None = None
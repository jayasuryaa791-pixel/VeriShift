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
    code_version: int | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)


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


class ReviewCreateRequest(BaseModel):
    decision: Literal["accept", "reject"]
    code_version: int = Field(ge=1)
    comment: str = ""
    acknowledged_flags: list[str] = Field(default_factory=list)


class ReviewCreateResponse(BaseModel):
    review_id: str
    status: str
"""Shared schema for deterministic COBOL scan results."""
from typing import Literal
from pydantic import BaseModel, Field
from app.schemas.common import ScanFinding


class CobolDataItem(BaseModel):
    level: int = Field(ge=1, le=88)
    name: str
    pic: str
    line: int = Field(ge=1)
    usage: str = "DISPLAY"
    signed: bool = False
    integer_digits: int = Field(ge=0)
    scale: int = Field(ge=0)
    storage_length: int | None = Field(default=None, ge=0)


class CobolCondition(BaseModel):
    condition_id: str
    line: int = Field(ge=1)
    expression: str
    variables: list[str] = Field(default_factory=list)
    operators: list[str] = Field(default_factory=list)
    literals: list[str] = Field(default_factory=list)


class ScanReport(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    source_sha256: str
    source_format: Literal["fixed", "free", "unknown"] = "unknown"
    overall_status: Literal["SUPPORTED", "UNSUPPORTED", "UNKNOWN"]
    data_items: list[CobolDataItem] = Field(default_factory=list)
    conditions: list[CobolCondition] = Field(default_factory=list)
    findings: list[ScanFinding] = Field(default_factory=list)
    executable_lines: list[int] = Field(default_factory=list)
    unsupported_constructs: list[ScanFinding] = Field(default_factory=list)
    uncertain_constructs: list[ScanFinding] = Field(default_factory=list)

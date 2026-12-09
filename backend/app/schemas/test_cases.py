"""Shared contract for deterministic generated stdin test cases."""
from typing import Literal
from pydantic import BaseModel, Field


class GeneratedTestCase(BaseModel):
    case_id: str
    stdin: str
    stdin_encoding: Literal["ascii"] = "ascii"
    stdin_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    generation_reason: str
    target_condition: str | None = None
    seed: int | None = None

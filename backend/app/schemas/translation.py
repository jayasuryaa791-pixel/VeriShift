"""Validated Gemini translation response contract.

Gemini output is untrusted candidate output. Validation here checks structure,
not semantic correctness or behavioural equivalence.
"""
from typing import Literal
from pydantic import BaseModel, Field


class LineRange(BaseModel):
    start: int = Field(ge=1)
    end: int = Field(ge=1)

    def model_post_init(self, __context) -> None:
        if self.end < self.start:
            raise ValueError("Line range end must be >= start")


class BusinessRule(BaseModel):
    id: str
    description: str
    cobol_lines: list[LineRange] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


class SourceMapping(BaseModel):
    python_lines: tuple[int, int]
    cobol_lines: list[LineRange] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)
    note: str = ""

    def model_post_init(self, __context) -> None:
        if self.python_lines[0] < 1 or self.python_lines[1] < self.python_lines[0]:
            raise ValueError("Python line range must be 1-based and inclusive")


class VariableMapping(BaseModel):
    cobol_name: str
    python_name: str
    pic: str
    int_digits: int = Field(ge=0)
    scale: int = Field(ge=0)
    signed: bool


class TranslationIssue(BaseModel):
    source_construct: str = Field(
        validation_alias="construct",
        serialization_alias="construct",
    )
    reason: str
    cobol_lines: list[LineRange] = Field(default_factory=list)
    severity: Literal["unsupported", "uncertain"]


class TranslationResult(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    python_source: str
    rules: list[BusinessRule] = Field(default_factory=list)
    mappings: list[SourceMapping] = Field(default_factory=list)
    variables: list[VariableMapping] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    unsupported: list[TranslationIssue] = Field(default_factory=list)
    uncertain: list[TranslationIssue] = Field(default_factory=list)

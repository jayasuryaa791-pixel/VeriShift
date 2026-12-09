"""Comparator verdict schema (DRAFT, proposed by Member 1; NOT yet agreed with M3/M4).

Source for the verdict classes: architecture plan Draft v0.1, Section 6.4.
Everything marked OPEN below is a decision this module had to make that the plan does not state.
The plan says the verdict schema is fixed before other members build on it (Appendix / Section 15):
treat this file as a proposal until M3 and M4 have signed off.
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

VERDICT_SCHEMA_VERSION = "0.1-draft"

# Verdict classes from plan 6.4, in the order the comparator applies them.
#   PY_RUNTIME_ERROR is NOT in the plan: OPEN, added by Member 1 (see comparator.py, "Termination").
Verdict = Literal[
    "INFRA_ERROR",
    "REFERENCE_INVALID",
    "PY_TIMEOUT",
    "PY_OUTPUT_LIMIT",
    "PY_RUNTIME_ERROR",
    "MISMATCH_EXIT",
    "MISMATCH_OUTPUT",
    "MISMATCH_FILE",
    "MATCH_WHITESPACE_ONLY",
    "MATCH",
]

# Verdicts that are not failures of the translation and so never count against it.
NOT_COUNTED = ("REFERENCE_INVALID",)


class Check(BaseModel):
    """One rule of plan 6.4 and whether it passed. All checks are recorded, not just the first failure."""
    model_config = ConfigDict(extra="forbid")
    name: Literal["input_hash", "infrastructure", "reference_validity", "termination", "return_code",
                  "stdout", "files", "stderr"]
    outcome: Literal["pass", "fail", "normalised_only", "skipped", "warning"]
    detail: str = ""


class FieldDiff(BaseModel):
    """One differing field inside one differing record line (only when a record layout is supplied)."""
    model_config = ConfigDict(extra="forbid")
    field: str
    expected: str
    actual: str


class Difference(BaseModel):
    """The first differing line of stdout or of one output file (COBOL = expected, Python = actual)."""
    model_config = ConfigDict(extra="forbid")
    source: Literal["stdout", "file"]
    name: str                      # "stdout" or the output file name
    line: int                      # 1-based; first differing line after the comparison that decided the verdict
    expected: str
    actual: str
    fields: list[FieldDiff] = Field(default_factory=list)
    # True when the byte-exact comparison failed but the normalised one passed.
    whitespace_only: bool = False


class Comparison(BaseModel):
    """Comparator output for one test case and one code version."""
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["0.1-draft"] = VERDICT_SCHEMA_VERSION
    run_id: str
    case_id: str
    code_version: Optional[int] = None
    verdict: Verdict
    input_sha256: str
    checks: list[Check]
    differences: list[Difference] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # Normalisation rules in force (plan: they are part of the run configuration and appear in the report).
    normalisation: list[str] = Field(default_factory=list)


# Decisions this implementation had to make that the plan does not state. EVERY one needs a yes/no/changed from
# the named owners before any consumer treats the verdict schema as fixed. Details: docs/comparator-status.md.
OPEN_DECISIONS = (
    ("D1", "Infrastructure is checked before reference validity (plan lists reference validity first)", "M3"),
    ("D2", "New verdict PY_RUNTIME_ERROR for an uncaught Python exception (not in plan 6.4)", "M3, M4"),
    ("D3", "A file produced only by Python is MISMATCH_FILE", "M3"),
    ("D4", "A missing final newline is not normalised away", "team"),
    ("D5", "INFRA_ERROR stays in the pass-rate denominator", "M3"),
    ("D6", "Unstable reference / candidate runs are reported as determinism failures, with the verdict of the first run kept (no new verdict)", "M3, M4"),
    ("D7", "Runner contract 1.1 (stdout_sha256, stdout_raw_b64) and stricter invariants", "M3, M4"),
    ("D8", "Results from different run_ids are refused by default", "M3"),
    ("D9", "Comparator raises ComparatorError instead of returning a verdict for corrupt or mismatched evidence", "M3"),
)

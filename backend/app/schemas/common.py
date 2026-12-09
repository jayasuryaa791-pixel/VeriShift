from pydantic import BaseModel, Field
from typing import Literal
class JobAccepted(BaseModel):
    job_id: str
    status: Literal["accepted","running","completed","failed"]
    message: str
class ScanFinding(BaseModel):
    line: int = Field(ge=1)
    statement: str
    status: Literal["SUPPORTED","UNSUPPORTED","UNKNOWN"]
    reason: str
class TestCase(BaseModel):
    case_id: str
    stdin: str
class RunResult(BaseModel):
    implementation: Literal["cobol","python"]
    status: Literal["ok","compile_error","runtime_error","timeout","output_limit","infra_error"]
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    input_sha256: str
    duration_ms: int
class ComparisonResult(BaseModel):
    case_id: str
    verdict: Literal["MATCH","MISMATCH","INCONCLUSIVE"]
    cobol: RunResult
    python: RunResult
    differences: list[str] = []

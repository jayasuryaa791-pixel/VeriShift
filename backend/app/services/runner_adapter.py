"""Bridge between the orchestrator and Member 1's RunnerEngine (sandbox/runner/run_case.py).

Every COBOL compile, COBOL run and Python run goes through RunnerEngine, i.e. inside the hardened Docker
containers. Nothing here executes uploaded or generated code on the host, and nothing here ever builds,
copies or fakes a RunnerResult: results are returned exactly as RunnerEngine produced them.

RunnerEngine methods called (unchanged Member 1 API, plus the keyword added in step 1):
    RunnerEngine(cfg: RunnerConfig, workdir: Path)
    RunnerEngine.compile_cobol(source: Path) -> CompileOutcome
    RunnerEngine.run_cobol_case(comp, input_file: Path, run_id: str, case_id: str, *, stdin: bool) -> RunnerResult
    RunnerEngine.run_python_case(code_file: Path, code_version: int, input_file: Path, run_id: str,
                                 case_id: str, *, stdin: bool) -> RunnerResult

Failure policy (agreed in the milestone plan):
    * compile_cobol status "infra_error"  -> RunnerInfrastructureError (the run must fail; nothing is compared)
    * any RunnerResult status "infra_error" -> RunnerInfrastructureError
    * the runner hashed different input bytes than the test case recorded -> InputIntegrityError
    * compile_error / runtime_error / timeout / output_limit are NOT raised: they are evidence, and the
      comparator turns them into verdicts (REFERENCE_INVALID, PY_TIMEOUT, ...).
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from app.schemas.runner import RunnerResult

SANDBOX_RUNNER_DIR = Path(__file__).resolve().parents[3] / "sandbox" / "runner"


class RunnerInfrastructureError(RuntimeError):
    """Docker / image / runner infrastructure failed. The run fails and no comparison is written."""

    def __init__(self, message: str, *, impl: Optional[str] = None, case_id: Optional[str] = None,
                 detail: str = "") -> None:
        super().__init__(message)
        self.impl = impl
        self.case_id = case_id
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        return {"error_class": type(self).__name__, "message": str(self), "impl": self.impl,
                "case_id": self.case_id, "detail": self.detail}


class InputIntegrityError(RuntimeError):
    """The bytes the runner sent are not the bytes the test case recorded. A pipeline fault, never a verdict."""


class EngineLike(Protocol):
    """The subset of RunnerEngine the orchestrator needs. Tests substitute a fake with the same methods."""

    cleanup_failures: list[str]

    def compile_cobol(self, source: Path) -> Any: ...

    def run_cobol_case(self, comp: Any, input_file: Path, run_id: str, case_id: str, *,
                       stdin: bool = False) -> RunnerResult: ...

    def run_python_case(self, code_file: Path, code_version: int, input_file: Path, run_id: str, case_id: str, *,
                        stdin: bool = False) -> RunnerResult: ...


EngineFactory = Callable[[Path], EngineLike]


def _load_run_case():
    """Import sandbox/runner/run_case.py (not a package; see docs/member1-integration.md)."""
    if str(SANDBOX_RUNNER_DIR) not in sys.path:
        sys.path.insert(0, str(SANDBOX_RUNNER_DIR))
    try:
        return importlib.import_module("run_case")
    except Exception as exc:  # noqa: BLE001 - any import failure means the runner is unavailable
        raise RunnerInfrastructureError("cannot load the runner (sandbox/runner/run_case.py)",
                                        detail=f"{type(exc).__name__}: {exc}") from exc


def default_engine_factory(workdir: Path) -> EngineLike:
    rc = _load_run_case()
    return rc.RunnerEngine(rc.RunnerConfig(), Path(workdir))


# The orchestrator calls this; tests replace it (monkeypatch) with a factory returning a fake engine.
engine_factory: EngineFactory = default_engine_factory

_DETAIL_CAP = 4000


class VerificationRunner:
    """One per run. Compile once with compile(), then run_cobol()/run_python() per case."""

    def __init__(self, run_id: str, workdir: Path, factory: Optional[EngineFactory] = None) -> None:
        self.run_id = run_id
        self.workdir = Path(workdir)
        self.engine: EngineLike = (factory or engine_factory)(self.workdir)
        self._compiled: Any = None

    # -- compile (exactly once per run) -------------------------------------------------
    def compile(self, cobol_source: Path) -> Any:
        if self._compiled is not None:
            raise RuntimeError("COBOL already compiled for this run; compile() must be called once")
        comp = self.engine.compile_cobol(Path(cobol_source))
        if comp.status == "infra_error":
            raise RunnerInfrastructureError("COBOL compile could not run: runner infrastructure error",
                                            impl="cobol", detail=(comp.log_text or "")[:_DETAIL_CAP])
        self._compiled = comp      # 'ok' or 'compile_error' (the latter becomes REFERENCE_INVALID per case)
        return comp

    @property
    def compile_status(self) -> Optional[str]:
        return None if self._compiled is None else self._compiled.status

    # -- per case -------------------------------------------------------------------------
    def run_cobol(self, case_id: str, input_file: Path, expected_input_sha256: str) -> RunnerResult:
        if self._compiled is None:
            raise RuntimeError("compile() must be called before running cases")
        res = self.engine.run_cobol_case(self._compiled, Path(input_file), self.run_id, case_id, stdin=True)
        self._check_input(res, expected_input_sha256)
        return res

    def run_python(self, case_id: str, code_file: Path, code_version: int, input_file: Path,
                   expected_input_sha256: str) -> RunnerResult:
        res = self.engine.run_python_case(Path(code_file), int(code_version), Path(input_file), self.run_id,
                                          case_id, stdin=True)
        self._check_input(res, expected_input_sha256)
        return res

    @staticmethod
    def _check_input(res: RunnerResult, expected: str) -> None:
        if res.input_sha256 != expected:
            raise InputIntegrityError(
                f"{res.impl} result for {res.case_id}: runner input_sha256 {res.input_sha256} != test case "
                f"input_sha256 {expected}")

    @staticmethod
    def raise_if_infra(res: RunnerResult) -> None:
        """Call AFTER the result has been persisted as evidence."""
        if res.status == "infra_error":
            raise RunnerInfrastructureError(
                f"{res.impl} run for case {res.case_id} could not execute: runner infrastructure error",
                impl=res.impl, case_id=res.case_id, detail=(res.stderr or "")[:_DETAIL_CAP])

    @property
    def cleanup_failures(self) -> list[str]:
        return list(getattr(self.engine, "cleanup_failures", []))

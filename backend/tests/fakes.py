"""Shared test doubles for the backend tests (UNIT level: no Docker, no Gemini, no host execution).

FakeEngine has RunnerEngine's three methods with the same signatures. It hashes the real input file bytes it is
handed (as RunnerEngine does), records every call, and returns results scripted per test. It never runs the COBOL
or the candidate. Anything proven with it is about the orchestrator, not about real containers.

make_translation() builds a real TranslationResult, so the orchestrator's translation handling is exercised with
the same schema Gemini's output is validated against.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from app.schemas.runner import CompileInfo, Limits, RunnerResult
from app.schemas.translation import TranslationResult


@dataclass
class FakeCompile:
    status: str
    log_text: str = ""
    flags: tuple = ("-x",)
    log_path: str = "compile.log"
    image_id: str = "sha256:fake-cobol"


def runner_result(impl, run_id, case_id, code_version, input_sha, status="ok", exit_code=0, stdout="", stderr=""):
    return RunnerResult(
        schema_version="1.1", run_id=run_id, case_id=case_id, impl=impl, code_version=code_version,
        status=status, exit_code=exit_code, stdout=stdout, stderr=stderr,
        stdout_truncated=False, stderr_truncated=False, input_sha256=input_sha, duration_ms=5,
        image_digest=f"sha256:fake-{impl}", limits=Limits(timeout_s=10, memory_mb=256, cpus=1, pids=64),
        compile=CompileInfo(flags=["-x"], log_path="compile.log") if impl == "cobol" else None,
        stdout_sha256=hashlib.sha256(stdout.encode("utf-8")).hexdigest(),
    )


Script = Callable[[str, int, bytes], tuple]


def echo_first_line(impl: str, case_index: int, data: bytes) -> tuple:
    """Default script: both sides print the first stdin line, so they MATCH."""
    return "ok", 0, data.decode().splitlines()[0] + "\n"


class FakeEngine:
    """`script(impl, case_index, stdin_bytes)` returns (status, exit_code, stdout).

    expected_candidate: when given, run_python_case asserts the stored candidate file has exactly this text (it
    proves the orchestrator passes the stored v1 file, not some other string). It is read, never executed."""

    def __init__(self, compile_status: str = "ok", script: Optional[Script] = None,
                 wrong_hash_for: Optional[tuple] = None, expected_candidate: Optional[str] = None):
        self.compile_status = compile_status
        self.script = script or echo_first_line
        self.wrong_hash_for = wrong_hash_for
        self.expected_candidate = expected_candidate
        self.calls: list[tuple] = []
        self.cleanup_failures: list[str] = []
        self._cases: dict[str, int] = {}

    def compile_cobol(self, source: Path):
        self.calls.append(("compile", Path(source).name))
        log = "failed to connect to the docker API" if self.compile_status == "infra_error" else ""
        return FakeCompile(self.compile_status, log_text=log)

    def _run(self, impl, input_file, run_id, case_id, code_version, stdin, comp=None):
        data = Path(input_file).read_bytes()            # the bytes RunnerEngine would write to stdin
        self.calls.append((impl, case_id, data, stdin))
        sha = hashlib.sha256(data).hexdigest()
        if self.wrong_hash_for == (impl, case_id):
            sha = "0" * 64
        if comp is not None and comp.status != "ok":     # RunnerEngine: failed compile -> no container
            return runner_result(impl, run_id, case_id, None, sha, status=comp.status, exit_code=None,
                                 stderr="cobc: syntax error")
        idx = self._cases.setdefault(case_id, len(self._cases))
        status, code, out = self.script(impl, idx, data)
        stderr = "docker: Error response from daemon: No such image" if status == "infra_error" else ""
        return runner_result(impl, run_id, case_id, code_version, sha, status=status, exit_code=code, stdout=out,
                             stderr=stderr)

    def run_cobol_case(self, comp, input_file, run_id, case_id, *, stdin=False):
        return self._run("cobol", input_file, run_id, case_id, None, stdin, comp=comp)

    def run_python_case(self, code_file, code_version, input_file, run_id, case_id, *, stdin=False):
        if self.expected_candidate is not None:
            assert Path(code_file).read_text(encoding="utf-8") == self.expected_candidate
        return self._run("python", input_file, run_id, case_id, code_version, stdin)


def make_translation(python_source: str) -> TranslationResult:
    return TranslationResult(python_source=python_source)


class FakeTranslator:
    """Stands in for translator.translate_source: records the COBOL it was given, returns a fixed result."""

    def __init__(self, python_source: str):
        self.result = make_translation(python_source)
        self.sources: list[str] = []

    def __call__(self, source: str, record: Optional[dict] = None) -> TranslationResult:
        # Same signature as translator.translate_source. No request is made, so `record` stays empty and the
        # orchestrator writes no GeminiCall row.
        self.sources.append(source)
        return self.result

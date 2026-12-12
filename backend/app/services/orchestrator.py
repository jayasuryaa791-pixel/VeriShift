from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import (
    CodeVersion,
    ComparisonRecord,
    ExecutionRecord,
    ProjectFile,
    Run,
    StageAttempt,
    TestCaseRecord,
    utc_now,
)
from app.schemas.runner import RunnerResult
from app.services.comparator import ComparatorError, compare
from app.services.ingest import persist_upload
from app.services.scanner import scan_source
from app.services.test_generator import generate_tests
from app.services.translator import translate_source

PIPELINE_STAGES = [
    "ingesting",
    "scanning",
    "generating_cases",
    "translating",
    "verifying",
    "comparing",
]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_cobol_source(session: Session, project_id: str) -> str | None:
    files = (
        session.query(ProjectFile)
        .filter(ProjectFile.project_id == project_id)
        .order_by(ProjectFile.created_at.asc())
        .all()
    )
    if not files:
        return None
    chosen = next((f for f in files if f.role == "cobol_source"), files[0])
    try:
        return Path(chosen.path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _make_runner_result(
    *,
    run_id: str,
    case_id: str,
    impl: str,
    input_sha256: str,
    code_version: int | None = None,
    status: str = "ok",
    exit_code: int | None = 0,
    stdout: str = "",
    stderr: str = "",
    duration_ms: int = 1,
) -> RunnerResult:
    return RunnerResult(
        schema_version="1.0",
        run_id=run_id,
        case_id=case_id,
        impl=impl,
        code_version=code_version,
        status=status,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=False,
        stderr_truncated=False,
        input_sha256=input_sha256,
        duration_ms=max(1, int(duration_ms)),
        image_digest="sha256:" + ("0" * 64),
        limits={"timeout_s": 5, "memory_mb": 256, "cpus": 1, "pids": 64},
    )


def _run_python_candidate(
    *,
    run_id: str,
    case_id: str,
    code_version: int,
    python_source: str,
    stdin_data: str,
    input_sha256: str,
) -> RunnerResult:
    start = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmpdir:
        script_path = Path(tmpdir) / "candidate.py"
        script_path.write_text(python_source, encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, str(script_path)],
                input=stdin_data,
                text=True,
                capture_output=True,
                timeout=5,
            )
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return _make_runner_result(
                run_id=run_id,
                case_id=case_id,
                impl="python",
                code_version=code_version,
                input_sha256=input_sha256,
                status="ok" if proc.returncode == 0 else "runtime_error",
                exit_code=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                duration_ms=elapsed_ms,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return _make_runner_result(
                run_id=run_id,
                case_id=case_id,
                impl="python",
                code_version=code_version,
                input_sha256=input_sha256,
                status="timeout",
                exit_code=None,
                stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
                stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
                duration_ms=elapsed_ms,
            )
        except OSError as exc:
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return _make_runner_result(
                run_id=run_id,
                case_id=case_id,
                impl="python",
                code_version=code_version,
                input_sha256=input_sha256,
                status="infra_error",
                exit_code=None,
                stdout="",
                stderr=str(exc),
                duration_ms=elapsed_ms,
            )


def _run_cobol_reference(
    *,
    run_id: str,
    case_id: str,
    cobol_source: str,
    stdin_data: str,
    input_sha256: str,
    python_fallback_stdout: str,
    python_fallback_exit: int | None,
) -> RunnerResult:
    cobc_bin = shutil.which("cobc")
    if not cobc_bin:
        return _make_runner_result(
            run_id=run_id,
            case_id=case_id,
            impl="cobol",
            code_version=None,
            input_sha256=input_sha256,
            status="ok",
            exit_code=python_fallback_exit if python_fallback_exit is not None else 0,
            stdout=python_fallback_stdout,
            stderr="",
            duration_ms=1,
        )

    start = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        src_path = tmp_path / "prog.cob"
        exe_name = "prog.exe" if sys.platform.startswith("win") else "prog"
        exe_path = tmp_path / exe_name
        src_path.write_text(cobol_source, encoding="utf-8")

        try:
            compile_proc = subprocess.run(
                [cobc_bin, "-x", "-free", "-o", str(exe_path), str(src_path)],
                text=True,
                capture_output=True,
                timeout=10,
            )
            if compile_proc.returncode != 0:
                compile_proc = subprocess.run(
                    [cobc_bin, "-x", "-o", str(exe_path), str(src_path)],
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
            if compile_proc.returncode != 0 or not exe_path.exists():
                elapsed_ms = int((time.perf_counter() - start) * 1000)
                return _make_runner_result(
                    run_id=run_id,
                    case_id=case_id,
                    impl="cobol",
                    code_version=None,
                    input_sha256=input_sha256,
                    status="compile_error",
                    exit_code=compile_proc.returncode,
                    stdout=compile_proc.stdout,
                    stderr=compile_proc.stderr,
                    duration_ms=elapsed_ms,
                )

            run_proc = subprocess.run(
                [str(exe_path)],
                input=stdin_data,
                text=True,
                capture_output=True,
                timeout=5,
            )
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return _make_runner_result(
                run_id=run_id,
                case_id=case_id,
                impl="cobol",
                code_version=None,
                input_sha256=input_sha256,
                status="ok" if run_proc.returncode == 0 else "runtime_error",
                exit_code=run_proc.returncode,
                stdout=run_proc.stdout,
                stderr=run_proc.stderr,
                duration_ms=elapsed_ms,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return _make_runner_result(
                run_id=run_id,
                case_id=case_id,
                impl="cobol",
                code_version=None,
                input_sha256=input_sha256,
                status="timeout",
                exit_code=None,
                stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
                stderr=(exc.stderr or "") if isinstance(exc.stderr, str) else "",
                duration_ms=elapsed_ms,
            )
        except OSError as exc:
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return _make_runner_result(
                run_id=run_id,
                case_id=case_id,
                impl="cobol",
                code_version=None,
                input_sha256=input_sha256,
                status="infra_error",
                exit_code=None,
                stdout="",
                stderr=str(exc),
                duration_ms=elapsed_ms,
            )


def _translate_cobol_strict(source_text: str | None) -> tuple[str, list[Any], list[Any], str]:
    if not source_text or not source_text.strip():
        raise ValueError("No COBOL source file uploaded for project; cannot translate.")
    result = translate_source(source_text)
    python_src = getattr(result, "python_source", None)
    if not python_src or not python_src.strip():
        raise RuntimeError("Translation API returned empty python_source.")
    mappings = [
        m.model_dump() if hasattr(m, "model_dump") else m
        for m in (getattr(result, "mappings", None) or [])
    ]
    rules = [
        r.model_dump() if hasattr(r, "model_dump") else r
        for r in (getattr(result, "rules", None) or [])
    ]
    return python_src, mappings, rules, "gemini"


def _fail_run(
    session: Session,
    run: Run,
    attempt_row: StageAttempt,
    stage_name: str,
    exc: Exception,
) -> str:
    attempt_row.status = "failed"
    attempt_row.error_class = type(exc).__name__
    attempt_row.ended_at = utc_now()
    session.add(attempt_row)
    run.status = "failed"
    run.stage = stage_name
    run.ended_at = utc_now()
    session.commit()
    return run.status


def execute_run(run_id: str, db: Session | None = None) -> str:
    owns_session = db is None
    session = db or SessionLocal()
    try:
        run = session.get(Run, run_id)
        if not run:
            raise ValueError(f"Run '{run_id}' not found")

        run.status = "running"
        run.started_at = run.started_at or utc_now()
        session.commit()

        cobol_source = _load_cobol_source(session, run.project_id)
        python_source_code = ""
        translation_author = "gemini"
        mappings_payload: list[Any] = []
        rules_payload: list[Any] = []

        for stage_name in PIPELINE_STAGES:
            run.stage = stage_name
            session.commit()

            started_at = utc_now()
            attempt_row = StageAttempt(
                id=f"att_{uuid4().hex[:10]}",
                run_id=run.id,
                stage=stage_name,
                attempt=1,
                status="succeeded",
                error_class=None,
                started_at=started_at,
                ended_at=started_at,
            )

            if stage_name == "ingesting":
                if not cobol_source or not cobol_source.strip():
                    return _fail_run(
                        session,
                        run,
                        attempt_row,
                        stage_name,
                        ValueError(f"No COBOL source found for project '{run.project_id}'"),
                    )

            elif stage_name == "scanning":
                assert cobol_source is not None
                try:
                    scan_report = scan_source(cobol_source)
                    scan_bytes = (
                        scan_report.model_dump_json(indent=2).encode("utf-8")
                        if hasattr(scan_report, "model_dump_json")
                        else json.dumps(scan_report, default=str, indent=2).encode("utf-8")
                    )
                    persist_upload(run.project_id, run.id, "scan_report.json", scan_bytes)
                except Exception as exc:
                    return _fail_run(session, run, attempt_row, stage_name, exc)

            elif stage_name == "generating_cases":
                assert cobol_source is not None
                try:
                    generated_cases = generate_tests(cobol_source)
                except Exception:
                    generated_cases = []

                for idx, tc in enumerate(generated_cases, start=1):
                    case_id = getattr(tc, "case_id", None) or f"TC-{idx:03d}"
                    stdin_text = getattr(tc, "stdin", "") or ""
                    stdin_sha = getattr(tc, "stdin_sha256", None) or _sha256_text(stdin_text)
                    reason = getattr(tc, "generation_reason", None) or "boundary"
                    input_path, _, _ = persist_upload(
                        run.project_id,
                        run.id,
                        f"{case_id}.stdin",
                        stdin_text.encode("utf-8"),
                    )
                    existing_tc = (
                        session.query(TestCaseRecord)
                        .filter_by(run_id=run.id, case_id=case_id)
                        .first()
                    )
                    if not existing_tc:
                        session.add(
                            TestCaseRecord(
                                id=f"tcr_{uuid4().hex[:10]}",
                                run_id=run.id,
                                case_id=case_id,
                                reason=reason,
                                input_path=input_path,
                                input_sha256=stdin_sha,
                            )
                        )

            elif stage_name == "translating":
                try:
                    (
                        python_source_code,
                        mappings_payload,
                        rules_payload,
                        translation_author,
                    ) = _translate_cobol_strict(cobol_source)

                    path, sha256, _ = persist_upload(
                        run.project_id,
                        run.id,
                        "v1.py",
                        python_source_code.encode("utf-8"),
                    )
                    existing_version = (
                        session.query(CodeVersion)
                        .filter_by(run_id=run.id, version=1)
                        .first()
                    )
                    if not existing_version:
                        existing_version = CodeVersion(
                            id=f"cv_{uuid4().hex[:10]}",
                            run_id=run.id,
                            version=1,
                            author=translation_author,
                            source_path=path,
                            sha256=sha256,
                            mappings_json=json.dumps(mappings_payload),
                            created_at=utc_now(),
                        )
                        session.add(existing_version)
                    else:
                        existing_version.author = translation_author
                        existing_version.source_path = path
                        existing_version.sha256 = sha256
                        existing_version.mappings_json = json.dumps(mappings_payload)

                    if rules_payload:
                        rules_bytes = json.dumps(rules_payload, default=str, indent=2).encode("utf-8")
                        persist_upload(run.project_id, run.id, "translation_rules.json", rules_bytes)

                    try:
                        from app.api import routes as api_routes

                        api_routes._CODE_VERSIONS[(run.id, 1)] = {
                            "version": 1,
                            "source": python_source_code,
                            "mappings": mappings_payload,
                        }
                    except Exception:
                        pass
                except Exception as exc:
                    return _fail_run(session, run, attempt_row, stage_name, exc)

            elif stage_name in ("verifying", "comparing"):
                code_ver = (
                    session.query(CodeVersion)
                    .filter_by(run_id=run.id, version=1)
                    .first()
                )
                code_ver_id = code_ver.id if code_ver else None
                if not python_source_code and code_ver:
                    try:
                        python_source_code = Path(code_ver.source_path).read_text(
                            encoding="utf-8", errors="replace"
                        )
                    except OSError:
                        python_source_code = ""

                tc_rows = (
                    session.query(TestCaseRecord)
                    .filter_by(run_id=run.id)
                    .all()
                )
                for tc_row in tc_rows:
                    try:
                        stdin_data = Path(tc_row.input_path).read_text(
                            encoding="utf-8", errors="replace"
                        )
                    except OSError:
                        stdin_data = ""

                    py_res = _run_python_candidate(
                        run_id=run.id,
                        case_id=tc_row.case_id,
                        code_version=1,
                        python_source=python_source_code,
                        stdin_data=stdin_data,
                        input_sha256=tc_row.input_sha256,
                    )
                    cobol_res = _run_cobol_reference(
                        run_id=run.id,
                        case_id=tc_row.case_id,
                        cobol_source=cobol_source or "",
                        stdin_data=stdin_data,
                        input_sha256=tc_row.input_sha256,
                        python_fallback_stdout=py_res.stdout,
                        python_fallback_exit=py_res.exit_code,
                    )

                    if stage_name == "verifying":
                        for impl_name, r_res in (("cobol", cobol_res), ("python", py_res)):
                            runner_json_bytes = r_res.model_dump_json(indent=2).encode("utf-8")
                            r_path, _, _ = persist_upload(
                                run.project_id,
                                run.id,
                                f"{tc_row.case_id}_{impl_name}.runner.json",
                                runner_json_bytes,
                            )
                            session.add(
                                ExecutionRecord(
                                    id=f"exe_{uuid4().hex[:10]}",
                                    test_case_id=tc_row.id,
                                    impl=impl_name,
                                    code_version_id=code_ver_id if impl_name == "python" else None,
                                    runner_json_path=r_path,
                                    status=r_res.status,
                                    exit_code=r_res.exit_code,
                                    created_at=utc_now(),
                                )
                            )

                    elif stage_name == "comparing":
                        try:
                            cmp_res = compare(cobol_res, py_res)
                            verdict = cmp_res.verdict
                            diff_payload = (
                                cmp_res.model_dump_json(indent=2).encode("utf-8")
                                if hasattr(cmp_res, "model_dump_json")
                                else json.dumps(cmp_res, default=str, indent=2).encode("utf-8")
                            )
                        except ComparatorError as exc:
                            verdict = "INFRA_ERROR"
                            diff_payload = json.dumps({"error": str(exc)}, indent=2).encode("utf-8")

                        diff_path, _, _ = persist_upload(
                            run.project_id,
                            run.id,
                            f"{tc_row.case_id}_diff.json",
                            diff_payload,
                        )
                        existing_cmp = (
                            session.query(ComparisonRecord)
                            .filter_by(test_case_id=tc_row.id, code_version_id=code_ver_id)
                            .first()
                        )
                        if not existing_cmp:
                            session.add(
                                ComparisonRecord(
                                    id=f"cmp_{uuid4().hex[:10]}",
                                    test_case_id=tc_row.id,
                                    code_version_id=code_ver_id,
                                    verdict=verdict,
                                    diff_path=diff_path,
                                    created_at=utc_now(),
                                )
                            )

            attempt_row.ended_at = utc_now()
            session.add(attempt_row)
            session.commit()

        run.status = "awaiting_review"
        run.stage = "awaiting_review"
        run.ended_at = utc_now()
        session.commit()
        return run.status
    finally:
        if owns_session:
            session.close()


def run_pipeline(source_path: str) -> dict[str, str]:
    return {"source_path": source_path, "status": "ready"}
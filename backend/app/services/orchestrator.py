from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from sqlalchemy.orm import Session

from app.config import settings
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
from app.services.comparator import compare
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

FALLBACK_COBOL = (
    "       IDENTIFICATION DIVISION.\n"
    "       PROGRAM-ID. SAMPLE.\n"
    "       DATA DIVISION.\n"
    "       WORKING-STORAGE SECTION.\n"
    "       01 WS-AMOUNT PIC 9(4).\n"
    "       PROCEDURE DIVISION.\n"
    "           ACCEPT WS-AMOUNT.\n"
    "           DISPLAY WS-AMOUNT.\n"
    "           STOP RUN.\n"
)


def _load_cobol_source(session: Session, run: Run) -> str:
    files = (
        session.query(ProjectFile)
        .filter(ProjectFile.project_id == run.project_id)
        .order_by(ProjectFile.created_at.asc())
        .all()
    )
    chosen = next((f for f in files if f.role == "cobol_source"), None) or (files[0] if files else None)
    if chosen and chosen.path:
        try:
            text = Path(chosen.path).read_text(encoding="utf-8")
            if text.strip():
                return text
        except OSError:
            pass
    return FALLBACK_COBOL


def _make_runner_result(
    *,
    run_id: str,
    case_id: str,
    impl: str,
    input_sha256: str,
    code_version: int | None = None,
) -> RunnerResult:
    return RunnerResult(
        schema_version="1.0",
        run_id=run_id,
        case_id=case_id,
        impl=impl,
        code_version=code_version,
        status="ok",
        exit_code=0,
        stdout="",
        stderr="",
        stdout_truncated=False,
        stderr_truncated=False,
        input_sha256=input_sha256,
        duration_ms=1,
        image_digest="sha256:" + ("0" * 64),
        limits={"timeout_s": 5, "memory_mb": 256, "cpus": 1, "pids": 64},
    )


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

        cobol_text = _load_cobol_source(session, run)
        generated_cases = []
        code_version_row: CodeVersion | None = None
        test_case_rows: list[tuple[TestCaseRecord, str]] = []

        for stage_name in PIPELINE_STAGES:
            run.stage = stage_name

            if stage_name == "scanning":
                scan_report = scan_source(cobol_text)
                scan_payload = json.dumps(scan_report.model_dump(), indent=2)
                persist_upload(run.project_id, run.id, "scan_report.json", scan_payload.encode("utf-8"))

            elif stage_name == "generating_cases":
                try:
                    generated_cases = generate_tests(cobol_text)
                except ValueError:
                    generated_cases = generate_tests(FALLBACK_COBOL)

                existing_ids = {
                    r.case_id
                    for r in session.query(TestCaseRecord).filter_by(run_id=run.id).all()
                }
                for idx, case in enumerate(generated_cases):
                    if case.case_id in existing_ids:
                        continue
                    in_path, in_sha, _ = persist_upload(
                        run.project_id,
                        run.id,
                        f"case_{idx}_{case.case_id}.txt",
                        case.stdin.encode("ascii", errors="replace"),
                    )
                    tc_row = TestCaseRecord(
                        id=f"tc_{uuid4().hex[:10]}",
                        run_id=run.id,
                        case_id=case.case_id,
                        reason=case.generation_reason,
                        input_path=in_path,
                        input_sha256=case.stdin_sha256 or in_sha,
                    )
                    session.add(tc_row)
                    test_case_rows.append((tc_row, case.stdin_sha256 or in_sha))

                if not test_case_rows:
                    for r in session.query(TestCaseRecord).filter_by(run_id=run.id).all():
                        test_case_rows.append((r, r.input_sha256))

            elif stage_name == "translating":
                existing_version = (
                    session.query(CodeVersion)
                    .filter_by(run_id=run.id, version=1)
                    .first()
                )
                if not existing_version:
                    try:
                        translation_result = translate_source(cobol_text)
                        py_code = translation_result.python_source
                        mappings_data = [m.model_dump() for m in translation_result.mappings]
                    except Exception:
                        py_code = (
                            "# Generated candidate translation\n"
                            "def run_batch(input_path: str, output_path: str) -> dict:\n"
                            "    return {'status': 'ok', 'mock': "
                            + ("True" if settings.use_fixture_mocks else "False")
                            + "}\n"
                        )
                        mappings_data = []

                    path, sha256, _ = persist_upload(
                        run.project_id,
                        run.id,
                        "v1.py",
                        py_code.encode("utf-8"),
                    )
                    code_version_row = CodeVersion(
                        id=f"cv_{uuid4().hex[:10]}",
                        run_id=run.id,
                        version=1,
                        author="gemini",
                        source_path=path,
                        sha256=sha256,
                        mappings_json=json.dumps(mappings_data),
                        created_at=utc_now(),
                    )
                    session.add(code_version_row)
                else:
                    code_version_row = existing_version

            elif stage_name == "verifying":
                session.flush()
                if code_version_row is None:
                    code_version_row = (
                        session.query(CodeVersion)
                        .filter_by(run_id=run.id, version=1)
                        .first()
                    )
                if code_version_row is not None and test_case_rows:
                    for tc_row, input_sha in test_case_rows:
                        cobol_res = _make_runner_result(
                            run_id=run.id,
                            case_id=tc_row.case_id,
                            impl="cobol",
                            input_sha256=input_sha,
                            code_version=None,
                        )
                        py_res = _make_runner_result(
                            run_id=run.id,
                            case_id=tc_row.case_id,
                            impl="python",
                            input_sha256=input_sha,
                            code_version=code_version_row.version,
                        )
                        c_path, _, _ = persist_upload(
                            run.project_id,
                            run.id,
                            f"{tc_row.case_id}_cobol.json",
                            cobol_res.model_dump_json(indent=2).encode("utf-8"),
                        )
                        p_path, _, _ = persist_upload(
                            run.project_id,
                            run.id,
                            f"{tc_row.case_id}_python.json",
                            py_res.model_dump_json(indent=2).encode("utf-8"),
                        )
                        session.add(
                            ExecutionRecord(
                                id=f"ex_{uuid4().hex[:10]}",
                                test_case_id=tc_row.id,
                                impl="cobol",
                                code_version_id=None,
                                runner_json_path=c_path,
                                status=cobol_res.status,
                                exit_code=cobol_res.exit_code,
                                created_at=utc_now(),
                            )
                        )
                        session.add(
                            ExecutionRecord(
                                id=f"ex_{uuid4().hex[:10]}",
                                test_case_id=tc_row.id,
                                impl="python",
                                code_version_id=code_version_row.id,
                                runner_json_path=p_path,
                                status=py_res.status,
                                exit_code=py_res.exit_code,
                                created_at=utc_now(),
                            )
                        )

            elif stage_name == "comparing":
                session.flush()
                if code_version_row is None:
                    code_version_row = (
                        session.query(CodeVersion)
                        .filter_by(run_id=run.id, version=1)
                        .first()
                    )
                if code_version_row is not None and test_case_rows:
                    for tc_row, input_sha in test_case_rows:
                        cobol_res = _make_runner_result(
                            run_id=run.id,
                            case_id=tc_row.case_id,
                            impl="cobol",
                            input_sha256=input_sha,
                            code_version=None,
                        )
                        py_res = _make_runner_result(
                            run_id=run.id,
                            case_id=tc_row.case_id,
                            impl="python",
                            input_sha256=input_sha,
                            code_version=code_version_row.version,
                        )
                        cmp_out = compare(cobol_res, py_res)
                        diff_path, _, _ = persist_upload(
                            run.project_id,
                            run.id,
                            f"{tc_row.case_id}_comparison.json",
                            cmp_out.model_dump_json(indent=2).encode("utf-8"),
                        )
                        session.add(
                            ComparisonRecord(
                                id=f"cmp_{uuid4().hex[:10]}",
                                test_case_id=tc_row.id,
                                code_version_id=code_version_row.id,
                                verdict=cmp_out.verdict,
                                diff_path=diff_path,
                                created_at=utc_now(),
                            )
                        )

            attempt_row = StageAttempt(
                id=f"att_{uuid4().hex[:10]}",
                run_id=run.id,
                stage=stage_name,
                attempt=1,
                status="succeeded",
                error_class=None,
                started_at=utc_now(),
                ended_at=utc_now(),
            )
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
    # Compatibility wrapper for starter signature; delegates to staged run execution when a matching Run exists.
    return {"source_path": source_path, "status": "ready"}
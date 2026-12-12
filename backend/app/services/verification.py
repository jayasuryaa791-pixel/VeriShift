"""What a run's verification actually showed: one place, used by the API (get_run, review, results) and the report.

Vocabulary, kept deliberately separate:
- verification OUTCOME: what the executions showed for one code version (failed / not_verified /
  verification_failed / no_differences_observed / differences_found). Evidence on the generated test cases only.
- review DECISION: what a human decided (accept / reject). Accepting is never a verification result:
  a run accepted despite non-MATCH verdicts has status "accepted_with_mismatches" and outcome "differences_found".

H1: evidence belongs to a VERIFICATION ATTEMPT of one code version. The CURRENT attempt of a version is its highest
attempt_no, whatever its status; verdicts are read only from the current attempt, and only when it succeeded. An
earlier successful attempt is history, never current evidence. A version with no attempt at all is LEGACY
(pre-H1 data): its comparisons without an attempt id are read as before.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    CodeVersion, ComparisonRecord, ExecutionRecord, ReviewRecord, Run, StageAttempt, TestCaseRecord,
    VerificationAttempt,
)
from app.schemas.api import ReviewVerification
from app.services.ingest import stored_file_path

STAGE_ERROR_FILE = "stage_error.json"
STAGE_ERROR_DETAIL_KEYS = ("message", "impl", "case_id", "detail")

OUTCOME_LABELS = {
    "failed": "Run failed: no verification result",
    "not_verified": "Not verified: not every test case was compared",
    "verification_failed": "Verification failed: no verification result for this code version",
    "no_differences_observed": "No differences observed on the generated test cases (not a proof of equivalence)",
    "differences_found": "Differences found: at least one test case did not MATCH",
}

# Verdicts that can never be accepted: the reference was invalid, or the run could not execute.
REFERENCE_INVALID = "REFERENCE_INVALID"
INFRA_ERROR = "INFRA_ERROR"

ACTIVE_RUN_STATUSES = ("queued", "running")


# ---------------------------------------------------------------- stage errors (run level)

def read_error_file(path: Optional[str | Path]) -> Optional[dict[str, Any]]:
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_stage_error(run: Run) -> Optional[dict[str, Any]]:
    """The orchestrator's run-level stage_error.json, or None when missing, unreadable or not a JSON object."""
    return read_error_file(stored_file_path(run.project_id, run.id, STAGE_ERROR_FILE))


def failure_details(db: Session, run: Run) -> list[dict[str, Any]]:
    """One entry per failed stage attempt of the run's own pipeline (re-verifications record no StageAttempt; their
    failure is reported from their VerificationAttempt): stage and error class, plus the stage_error.json fields
    when that file belongs to the same stage and error class."""
    attempts = (
        db.query(StageAttempt)
        .filter(StageAttempt.run_id == run.id, StageAttempt.status == "failed")
        .order_by(StageAttempt.started_at)
        .all()
    )
    stage_error = read_stage_error(run)
    out = []
    for att in attempts:
        details: dict[str, Any] = {"stage": att.stage, "error_class": att.error_class}
        if (
            stage_error is not None
            and stage_error.get("stage") == att.stage
            and stage_error.get("error_class") == att.error_class
        ):
            details.update({k: stage_error.get(k) for k in STAGE_ERROR_DETAIL_KEYS})
        out.append(details)
    return out


# ---------------------------------------------------------------- versions and attempts

def latest_review(db: Session, run: Run) -> Optional[ReviewRecord]:
    return (
        db.query(ReviewRecord)
        .filter(ReviewRecord.run_id == run.id)
        .order_by(ReviewRecord.created_at.desc(), ReviewRecord.id.desc())
        .first()
    )


def latest_code_version(db: Session, run: Run) -> Optional[CodeVersion]:
    return (
        db.query(CodeVersion)
        .filter(CodeVersion.run_id == run.id)
        .order_by(CodeVersion.version.desc())
        .first()
    )


def reported_code_version(db: Session, run: Run) -> Optional[CodeVersion]:
    """The code version whose verification is reported: the one the latest review was about, else the LATEST
    version (verified or not). Never an older version because it happens to have evidence."""
    review = latest_review(db, run)
    if review is not None:
        return db.get(CodeVersion, review.code_version_id)
    return latest_code_version(db, run)


def attempts_of(db: Session, code_ver: CodeVersion) -> list[VerificationAttempt]:
    return (
        db.query(VerificationAttempt)
        .filter(VerificationAttempt.code_version_id == code_ver.id)
        .order_by(VerificationAttempt.attempt_no)
        .all()
    )


def current_attempt(db: Session, code_ver: CodeVersion) -> Optional[VerificationAttempt]:
    return (
        db.query(VerificationAttempt)
        .filter(VerificationAttempt.code_version_id == code_ver.id)
        .order_by(VerificationAttempt.attempt_no.desc())
        .first()
    )


def next_attempt_no(db: Session, code_ver_id: str) -> int:
    top = db.query(func.max(VerificationAttempt.attempt_no)).filter(
        VerificationAttempt.code_version_id == code_ver_id).scalar()
    return (top or 0) + 1


def active_attempt(db: Session, run_id: str) -> Optional[VerificationAttempt]:
    return (
        db.query(VerificationAttempt)
        .filter(VerificationAttempt.run_id == run_id, VerificationAttempt.status.in_(("queued", "running")))
        .first()
    )


# ---------------------------------------------------------------- verdicts

def _cases(db: Session, run: Run) -> list[TestCaseRecord]:
    return db.query(TestCaseRecord).filter(TestCaseRecord.run_id == run.id).order_by(TestCaseRecord.case_id).all()


def attempt_comparisons(db: Session, attempt: VerificationAttempt) -> dict[str, ComparisonRecord]:
    """test_case_id -> the attempt's comparison (at most one per case: unique index)."""
    rows = db.query(ComparisonRecord).filter(ComparisonRecord.verification_attempt_id == attempt.id).all()
    return {c.test_case_id: c for c in rows}


def legacy_comparisons(db: Session, run: Run, code_ver: CodeVersion) -> dict[str, ComparisonRecord]:
    """test_case_id -> the latest comparison WITHOUT an attempt id for code_ver (pre-H1 evidence)."""
    out: dict[str, ComparisonRecord] = {}
    for tc in _cases(db, run):
        latest = (
            db.query(ComparisonRecord)
            .filter(ComparisonRecord.test_case_id == tc.id, ComparisonRecord.code_version_id == code_ver.id,
                    ComparisonRecord.verification_attempt_id.is_(None))
            .order_by(ComparisonRecord.created_at.desc(), ComparisonRecord.id.desc())
            .first()
        )
        if latest is not None:
            out[tc.id] = latest
    return out


def evidence_comparisons(db: Session, run: Run, code_ver: CodeVersion,
                         attempt: Optional[VerificationAttempt] = None) -> dict[str, ComparisonRecord]:
    """The comparisons that count for code_ver: those of `attempt` (default: the CURRENT attempt) when it succeeded,
    none when it did not; legacy comparisons only when the version has no attempt at all."""
    att = attempt if attempt is not None else current_attempt(db, code_ver)
    if att is not None:
        return attempt_comparisons(db, att) if att.status == "succeeded" else {}
    return legacy_comparisons(db, run, code_ver)


def case_verdicts(db: Session, run: Run, code_ver: CodeVersion,
                  attempt: Optional[VerificationAttempt] = None) -> list[dict[str, Any]]:
    """Every test case of the run, in case_id order, with its verdict in the counted evidence (None if none)."""
    cmps = evidence_comparisons(db, run, code_ver, attempt)
    return [{"case_id": tc.case_id, "reason": tc.reason,
             "verdict": cmps[tc.id].verdict if tc.id in cmps else None} for tc in _cases(db, run)]


def summarise_version(db: Session, run: Run, code_ver: CodeVersion,
                      attempt: Optional[VerificationAttempt] = None) -> ReviewVerification:
    """all_match requires every test case to be compared and every verdict to be exactly MATCH."""
    rows = case_verdicts(db, run, code_ver, attempt)
    compared = [r for r in rows if r["verdict"] is not None]
    counts: dict[str, int] = {}
    for r in compared:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    non_match = sorted(r["case_id"] for r in compared if r["verdict"] != "MATCH")
    return ReviewVerification(
        code_version=code_ver.version,
        test_cases=len(rows),
        compared=len(compared),
        all_match=bool(rows) and len(compared) == len(rows) and not non_match,
        verdict_counts=dict(sorted(counts.items())),
        non_match_cases=non_match,
    )


# ---------------------------------------------------------------- the state of one version, for API and report

NON_RETRYABLE_FAILURES = {
    "reference_invalid": "reference_invalid",
    "input_integrity": "stored_inputs_corrupted",
    "comparator": "evidence_not_comparable",
}
CORRUPT_SOURCE_CHECKS = ("source_hash_mismatch", "source_missing")
# The stored original COBOL reference is gone or changed: retrying re-reads the same file and cannot help.
CORRUPT_REFERENCE_CHECKS = ("reference_hash_mismatch", "reference_missing")
# Retrying or editing cannot help: the COBOL reference and the stored inputs are not editable.
NOT_EDITABLE_REASONS = ("reference_invalid", "stored_inputs_corrupted", "stored_reference_corrupted")


@dataclass
class VersionState:
    code_version: CodeVersion
    mode: str                                       # attempt | legacy | none
    attempt: Optional[VerificationAttempt]          # the CURRENT attempt (attempt mode)
    summary: ReviewVerification                     # from the counted evidence only
    legacy_reference_invalid_cases: list[str] = field(default_factory=list)
    legacy_infra_error_cases: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.summary.test_cases > 0 and self.summary.compared == self.summary.test_cases

    @property
    def evidence_is_current_result(self) -> bool:
        """True when summary verdicts may be shown as THE verification result of this version."""
        if self.mode == "attempt":
            return self.attempt is not None and self.attempt.status == "succeeded"
        if self.mode == "legacy":
            return not (self.legacy_reference_invalid_cases or self.legacy_infra_error_cases)
        return False


def version_state(db: Session, run: Run, code_ver: CodeVersion) -> VersionState:
    att = current_attempt(db, code_ver)
    if att is not None:
        return VersionState(code_ver, "attempt", att, summarise_version(db, run, code_ver, att))
    legacy = legacy_comparisons(db, run, code_ver)
    case_ids = {tc.id: tc.case_id for tc in _cases(db, run)}
    ref = sorted(case_ids[t] for t, c in legacy.items() if c.verdict == REFERENCE_INVALID)
    infra = sorted(case_ids[t] for t, c in legacy.items() if c.verdict == INFRA_ERROR)
    return VersionState(code_ver, "legacy" if legacy else "none", None, summarise_version(db, run, code_ver),
                        legacy_reference_invalid_cases=ref, legacy_infra_error_cases=infra)


def outcome(run: Run, state: Optional[VersionState]) -> str:
    """The verification outcome of the reported version. Independent of any review decision."""
    if run.status == "failed":
        return "failed"
    if state is None:
        return "not_verified"
    if state.mode == "attempt":
        status = state.attempt.status
        if status in ("failed", "interrupted"):
            return "verification_failed"
        if status != "succeeded" or not state.complete:
            return "not_verified"
    elif state.mode == "legacy":
        if state.legacy_reference_invalid_cases or state.legacy_infra_error_cases:
            return "verification_failed"
        if not state.complete:
            return "not_verified"
    else:
        return "not_verified"
    return "no_differences_observed" if state.summary.all_match else "differences_found"


def acceptance_blockers(run: Run, state: Optional[VersionState]) -> list[str]:
    if run.status in ACTIVE_RUN_STATUSES:
        return ["verification_in_progress"]
    if run.status != "awaiting_review":
        return ["run_not_awaiting_review"]
    if state is None or state.mode == "none":
        return ["not_verified"]
    if state.mode == "attempt":
        att = state.attempt
        if att.status in ("queued", "running"):
            return ["verification_in_progress"]
        if att.status == "interrupted":
            return ["current_verification_interrupted"]
        if att.status == "failed":
            if att.failure_kind == "reference_invalid":
                return ["reference_invalid"]
            if att.failure_kind == "reference_integrity":
                return ["reference_integrity"]
            if att.failure_kind == "infrastructure":
                return ["infrastructure_error"]
            return ["current_verification_failed"]
        return [] if state.complete else ["not_verified"]
    if state.legacy_reference_invalid_cases:
        return ["reference_invalid"]
    if state.legacy_infra_error_cases:
        return ["infrastructure_error"]
    return [] if state.complete else ["not_verified"]


def retry_rule(run: Run, state: Optional[VersionState]) -> tuple[bool, Optional[str]]:
    """(retry_allowed, retry_blocked_reason) for re-verifying the reported (latest) version."""
    if run.status in ACTIVE_RUN_STATUSES:
        return False, "verification_in_progress"
    if run.status != "awaiting_review":
        return False, "run_not_awaiting_review"
    if state is None or state.mode == "none":
        return True, None
    if state.mode == "attempt":
        att = state.attempt
        if att.status in ("queued", "running"):
            return False, "verification_in_progress"
        if att.status == "succeeded":
            return False, "already_verified"
        if att.status == "interrupted":
            return True, None
        if att.failure_kind in NON_RETRYABLE_FAILURES:
            return False, NON_RETRYABLE_FAILURES[att.failure_kind]
        if att.failure_kind == "candidate_integrity" and att.failed_check in CORRUPT_SOURCE_CHECKS:
            return False, "stored_candidate_corrupted"
        if att.failure_kind == "reference_integrity" and att.failed_check in CORRUPT_REFERENCE_CHECKS:
            return False, "stored_reference_corrupted"
        return True, None       # infrastructure, internal, evidence_integrity, candidate_integrity/snapshot_*
    if state.legacy_reference_invalid_cases:
        return False, "reference_invalid"
    if state.legacy_infra_error_cases or not state.complete:
        return True, None
    return False, "already_verified"


def next_actions(run: Run, acceptable: bool, retry_allowed: bool, retry_reason: Optional[str]) -> list[str]:
    if run.status == "failed":
        return ["reject"]
    if run.status != "awaiting_review":
        return []
    actions = []
    if retry_allowed:
        actions.append("retry")
    if retry_reason not in NOT_EDITABLE_REASONS:
        actions.append("edit")
    actions.append("reject")
    if acceptable:
        actions.append("accept")
    return actions


def attempt_error(attempt: VerificationAttempt) -> dict[str, Any]:
    return read_error_file(attempt.error_path) or {}


def describe_attempt(db: Session, attempt: VerificationAttempt, code_ver: CodeVersion, *, current: bool,
                     summary: Optional[ReviewVerification] = None) -> dict[str, Any]:
    err = attempt_error(attempt) if attempt.status in ("failed", "interrupted") else {}
    executions = db.query(func.count(ExecutionRecord.id)).filter(
        ExecutionRecord.verification_attempt_id == attempt.id).scalar() or 0
    return {
        "current": current,
        "code_version": code_ver.version,
        "attempt_id": attempt.id,
        "attempt_no": attempt.attempt_no,
        "kind": attempt.kind,
        "status": attempt.status,
        "failure_kind": attempt.failure_kind,
        "failed_check": attempt.failed_check,
        "error_class": attempt.error_class,
        "message": err.get("message"),
        "failed_stage": err.get("stage"),
        "case_id": err.get("case_id"),
        "impl": err.get("impl"),
        "test_cases": summary.test_cases if summary is not None else None,
        "compared": summary.compared if summary is not None else None,
        "executions_recorded": executions,
        "code_sha256": attempt.code_sha256,
        "reference_file_id": attempt.reference_file_id,
        "reference_sha256": attempt.reference_sha256,
        "started_at": attempt.started_at.isoformat() if attempt.started_at else None,
        "ended_at": attempt.ended_at.isoformat() if attempt.ended_at else None,
    }


def attempt_failure_error(attempt: VerificationAttempt, code_ver: CodeVersion) -> dict[str, Any]:
    """The `errors` entry for a failed or interrupted CURRENT re-verification attempt."""
    err = attempt_error(attempt)
    if attempt.failure_kind == "reference_invalid":
        code = "reference_invalid"
        message = (f"Re-verification of code version {code_ver.version} (attempt {attempt.attempt_no}) failed: the "
                   f"COBOL reference is invalid ({attempt.failed_check}); code version {code_ver.version} is NOT "
                   "verified and cannot be accepted")
    elif attempt.status == "interrupted":
        code = attempt.error_class or "RunInterruptedError"
        message = (f"Re-verification of code version {code_ver.version} (attempt {attempt.attempt_no}) was "
                   f"interrupted; code version {code_ver.version} is NOT verified")
    else:
        code = attempt.error_class or "verification_failed"
        message = (f"Re-verification of code version {code_ver.version} (attempt {attempt.attempt_no}) failed at "
                   f"stage '{err.get('stage') or 'verifying'}' ({attempt.error_class or 'Error'}); code version "
                   f"{code_ver.version} is NOT verified")
    return {"code": code, "message": message,
            "details": {"attempt_id": attempt.id, "failure_kind": attempt.failure_kind,
                        "failed_check": attempt.failed_check, "case_id": err.get("case_id"),
                        "impl": err.get("impl"), "message": err.get("message")}}


def verification_view(db: Session, run: Run) -> dict[str, Any]:
    """Everything GET /run and the report say about the reported version's verification, from ONE state."""
    reported = reported_code_version(db, run)
    state = version_state(db, run, reported) if reported is not None else None
    blockers = acceptance_blockers(run, state)
    retry_allowed, retry_reason = retry_rule(run, state)
    acceptable = not blockers
    show = state is not None and state.evidence_is_current_result
    errors = [
        {"code": d["error_class"] or "stage_failed",
         "message": f"Stage '{d['stage']}' failed ({d['error_class'] or 'Error'})",
         "details": d}
        for d in failure_details(db, run)
    ]
    latest = None
    legacy = None
    if state is not None and state.mode == "attempt":
        latest = describe_attempt(db, state.attempt, reported, current=True, summary=state.summary)
        if state.attempt.kind == "reverification" and state.attempt.status in ("failed", "interrupted"):
            errors.append(attempt_failure_error(state.attempt, reported))
    elif state is not None and state.mode == "legacy":
        legacy = {"legacy": True, "reference_invalid_cases": state.legacy_reference_invalid_cases,
                  "infra_error_cases": state.legacy_infra_error_cases}
    return {
        "reported": reported,
        "state": state,
        "outcome": outcome(run, state),
        "verdict_counts": state.summary.verdict_counts if show else {},
        "verdict_counts_code_version": reported.version if show else None,
        "latest_verification": latest,
        "legacy_verification": legacy,
        "acceptable": acceptable,
        "acceptance_blockers": blockers,
        "retry_allowed": retry_allowed,
        "retry_blocked_reason": retry_reason,
        "next_actions": next_actions(run, acceptable, retry_allowed, retry_reason),
        "errors": errors,
    }

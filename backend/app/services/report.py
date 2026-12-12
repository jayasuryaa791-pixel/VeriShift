"""Run report (md / html / json).

The report states three things separately and never lets one stand in for another:
1. the verification OUTCOME for one code version (what the executions showed, on the generated cases only);
2. the review DECISION (what a person decided);
3. the run STATUS.
"accepted_with_mismatches" is reported as an acceptance DESPITE differences, never as a successful verification.
"""
from __future__ import annotations

import html
import json
from typing import Any, Optional

from sqlalchemy.orm import Session, object_session

from app.models import CodeVersion, Run
from app.services import verification


def _statement(run: Run, outcome: str, summary, failures: list[dict[str, Any]],
               latest: Optional[dict[str, Any]] = None, legacy: Optional[dict[str, Any]] = None) -> str:
    if outcome == "verification_failed":
        if latest is not None:
            v = f"code version v{latest['code_version']}"
            if latest["failure_kind"] == "reference_invalid":
                return (f"The current verification of {v} (attempt {latest['attempt_no']}) failed: the COBOL "
                        f"reference is invalid ({latest['failed_check']}). {v} is NOT verified and cannot be accepted.")
            what = "was interrupted" if latest["status"] == "interrupted" else (
                f"failed ({latest['failure_kind']}, {latest['error_class'] or 'Error'})")
            return (f"The current verification of {v} (attempt {latest['attempt_no']}) {what}. {v} is NOT verified; "
                    "no verdict is reported.")
        if legacy is not None and legacy["reference_invalid_cases"]:
            return (f"Not verified: the COBOL reference is invalid for {', '.join(legacy['reference_invalid_cases'])}"
                    " (legacy evidence).")
        if legacy is not None:
            return (f"Not verified: {', '.join(legacy['infra_error_cases'])} could not execute (infrastructure; "
                    "legacy evidence).")
        return "Not verified: the verification failed."
    if outcome == "failed":
        f = failures[-1] if failures else {}
        msg = f.get("message") or "see errors"
        return (f"Run failed at stage '{f.get('stage', run.stage)}' ({f.get('error_class') or 'Error'}): {msg}. "
                "There is no verification result.")
    if summary is None:
        return "Not verified: no test case has been compared."
    v = f"code version v{summary.code_version}"
    if outcome == "not_verified":
        return f"Not verified: {summary.compared} of {summary.test_cases} test cases were compared for {v}."
    if outcome == "no_differences_observed":
        return (f"No differences observed on all {summary.test_cases} generated test cases for {v}. "
                "This is evidence on the tested cases only, not a proof of equivalence.")
    bad = len(summary.non_match_cases)
    return (f"Differences found: {bad} of {summary.test_cases} test cases did not MATCH for {v} "
            f"({', '.join(summary.non_match_cases)}).")


def _review_statement(run: Run, review, summary) -> Optional[str]:
    if review is None:
        return None
    if run.status == "accepted_with_mismatches":
        bad = len(summary.non_match_cases) if summary else 0
        return (f"Accepted by the reviewer DESPITE {bad} non-matching test case(s). "
                "This acceptance is a review decision, not a successful verification.")
    if run.status == "accepted":
        return "Accepted by the reviewer; every generated test case matched."
    if review.decision == "reject":
        return "Rejected by the reviewer."
    return f"Review decision: {review.decision}."


def _history(db: Session, reported: Optional[CodeVersion], current_id: Optional[str]) -> list[dict[str, Any]]:
    """Every attempt of the reported version except the current one: HISTORY, never current evidence."""
    if reported is None:
        return []
    out = []
    for att in verification.attempts_of(db, reported):
        if att.id == current_id:
            continue
        out.append({"attempt_no": att.attempt_no, "attempt_id": att.id, "kind": att.kind, "status": att.status,
                    "failure_kind": att.failure_kind, "failed_check": att.failed_check, "current": False})
    return out


def build_report_payload(run: Run, db: Session) -> dict[str, Any]:
    latest_version = max((v.version for v in run.code_versions), default=1)
    view = verification.verification_view(db, run)
    reported: Optional[CodeVersion] = view["reported"]
    state = view["state"]
    # Verdicts only from the counted evidence (the current attempt when it succeeded, or valid legacy evidence).
    summary = state.summary if state is not None and state.evidence_is_current_result else None
    outcome = view["outcome"]
    failures = verification.failure_details(db, run)
    review = verification.latest_review(db, run)
    review_version: Optional[CodeVersion] = db.get(CodeVersion, review.code_version_id) if review else None
    latest = view["latest_verification"]

    return {
        "run_id": run.id,
        "project_id": run.project_id,
        "mode": run.mode,
        "status": run.status,
        "stage": run.stage,
        "latest_code_version": latest_version,
        "verification": {
            "outcome": outcome,
            "outcome_label": verification.OUTCOME_LABELS[outcome],
            "statement": _statement(run, outcome, summary, failures, latest, view["legacy_verification"]),
            "code_version": summary.code_version if summary else None,
            "test_cases": summary.test_cases if summary else 0,
            "compared": summary.compared if summary else 0,
            "all_match": summary.all_match if summary else False,
            "verdict_counts": summary.verdict_counts if summary else {},
            "non_match_cases": summary.non_match_cases if summary else [],
            "cases": verification.case_verdicts(db, run, reported) if reported is not None else [],
            "current_attempt": latest,
            "legacy": view["legacy_verification"],
            "acceptable": view["acceptable"],
            "acceptance_blockers": view["acceptance_blockers"],
            "retry_allowed": view["retry_allowed"],
            "retry_blocked_reason": view["retry_blocked_reason"],
            "next_actions": view["next_actions"],
            "history": _history(db, reported, latest["attempt_id"] if latest else None),
        },
        "review": (
            {
                "id": review.id,
                "decision": review.decision,
                "code_version": review_version.version if review_version else None,
                "comment": review.comment,
                "statement": _review_statement(run, review, summary),
            }
            if review
            else None
        ),
        "failures": failures,
        "errors": view["errors"],
    }


def _md(p: dict[str, Any]) -> str:
    v, r = p["verification"], p["review"]
    lines = [
        f"# VeriShift Report: {p['run_id']}",
        "",
        f"- **Project ID:** `{p['project_id']}`",
        f"- **Mode:** `{p['mode']}`",
        f"- **Run status:** `{p['status']}`",
        f"- **Latest code version:** `v{p['latest_code_version']}`",
        "",
        "## Verification outcome",
        "",
        f"**{v['outcome_label']}**",
        "",
        v["statement"],
    ]
    if v["verdict_counts"]:
        counts = ", ".join(f"{k}: {n}" for k, n in v["verdict_counts"].items())
        lines += ["", f"- **Verdicts (v{v['code_version']}):** {counts}"]
    if v["current_attempt"]:
        a = v["current_attempt"]
        lines += ["", f"- **Current verification attempt:** v{a['code_version']} attempt {a['attempt_no']} "
                      f"({a['kind']}): `{a['status']}`" + (f", {a['failure_kind']}" if a["failure_kind"] else "")]
    lines += [f"- **Acceptable:** {'yes' if v['acceptable'] else 'no'}"
              + (f" (blocked: {', '.join(v['acceptance_blockers'])})" if v["acceptance_blockers"] else "")]
    if v["cases"]:
        lines += ["", "| Case | Reason | Verdict |", "|---|---|---|"]
        lines += [f"| `{c['case_id']}` | {c['reason']} | {c['verdict'] or 'not compared'} |" for c in v["cases"]]
    if v["history"]:
        lines += ["", "## Historical attempts, not current evidence", ""]
        lines += [f"- attempt {h['attempt_no']} ({h['kind']}): `{h['status']}`"
                  + (f", {h['failure_kind']}" if h["failure_kind"] else "") for h in v["history"]]
    lines += ["", "## Review", ""]
    if r:
        lines += [f"- **Decision:** `{r['decision']}` on code version `v{r['code_version']}`",
                  f"- {r['statement']}"]
        if r["comment"]:
            lines.append(f"- **Comment:** {r['comment']}")
    else:
        lines.append("No review yet.")
    if p["failures"]:
        lines += ["", "## Failures", ""]
        for f in p["failures"]:
            line = f"- Stage `{f['stage']}` ({f.get('error_class') or 'Error'})"
            if f.get("message"):
                line += f": {f['message']}"
            if f.get("impl") or f.get("case_id"):
                line += f" [impl={f.get('impl')}, case={f.get('case_id')}]"
            lines.append(line)
    return "\n".join(lines) + "\n"


def _html(p: dict[str, Any]) -> str:
    e = html.escape
    v, r = p["verification"], p["review"]
    parts = [
        f"<html><body><h1>VeriShift Report - {e(p['run_id'])}</h1>",
        f"<p><strong>Run status:</strong> {e(p['status'])}</p>",
        f"<p><strong>Mode:</strong> {e(p['mode'])}</p>",
        f"<h2>Verification outcome</h2><p><strong>{e(v['outcome_label'])}</strong></p>",
        f"<p>{e(v['statement'])}</p>",
        f"<p><strong>Acceptable:</strong> {'yes' if v['acceptable'] else 'no'}"
        f"{' (blocked: ' + e(', '.join(v['acceptance_blockers'])) + ')' if v['acceptance_blockers'] else ''}</p>",
    ]
    if v["cases"]:
        parts.append("<table><tr><th>Case</th><th>Reason</th><th>Verdict</th></tr>")
        parts += [
            f"<tr><td>{e(c['case_id'])}</td><td>{e(c['reason'])}</td><td>{e(c['verdict'] or 'not compared')}</td></tr>"
            for c in v["cases"]
        ]
        parts.append("</table>")
    if v["history"]:
        parts.append("<h2>Historical attempts, not current evidence</h2><ul>")
        parts += [f"<li>attempt {h['attempt_no']} ({e(h['kind'])}): {e(h['status'])}</li>" for h in v["history"]]
        parts.append("</ul>")
    parts.append("<h2>Review</h2>")
    if r:
        parts.append(f"<p><strong>Decision:</strong> {e(r['decision'])} on code version v{e(str(r['code_version']))}</p>")
        parts.append(f"<p>{e(r['statement'] or '')}</p>")
        if r["comment"]:
            parts.append(f"<p><strong>Comment:</strong> {e(r['comment'])}</p>")
    else:
        parts.append("<p>No review yet.</p>")
    if p["failures"]:
        parts.append("<h2>Failures</h2><ul>")
        parts += [f"<li>{e(f['stage'])} ({e(f.get('error_class') or 'Error')}): {e(f.get('message') or '')}</li>"
                  for f in p["failures"]]
        parts.append("</ul>")
    parts.append("</body></html>")
    return "".join(parts)


def build_run_report(run: Run, fmt: str = "md", db: Optional[Session] = None) -> tuple[str, str]:
    session = db if db is not None else object_session(run)
    if session is None:
        raise ValueError("build_run_report needs a database session (pass db, or a Run attached to a session)")
    payload = build_report_payload(run, session)
    if fmt == "json":
        return json.dumps(payload, indent=2), "application/json"
    if fmt == "html":
        return _html(payload), "text/html"
    return _md(payload), "text/markdown"

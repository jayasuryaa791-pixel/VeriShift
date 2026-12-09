from __future__ import annotations

import html
import json
from typing import Any

from app.models import Run


def build_run_report(run: Run, fmt: str = "md", verdict_counts: dict[str, int] | None = None) -> tuple[str, str]:
    counts = verdict_counts if verdict_counts is not None else {}
    total_cases = sum(counts.values())
    latest_version = max((v.version for v in run.code_versions), default=1)
    latest_review = run.reviews[-1] if run.reviews else None

    disclaimer = (
        f"No differences observed on {total_cases} cases (no verification run executed yet)."
        if total_cases == 0
        else f"Summary across {total_cases} evaluated cases on code version v{latest_version}."
    )

    payload: dict[str, Any] = {
        "run_id": run.id,
        "project_id": run.project_id,
        "mode": run.mode,
        "status": run.status,
        "stage": run.stage,
        "code_version": latest_version,
        "verdict_counts": counts,
        "review": (
            {
                "id": latest_review.id,
                "decision": latest_review.decision,
                "comment": latest_review.comment,
            }
            if latest_review
            else None
        ),
        "disclaimer": disclaimer,
    }

    if fmt == "json":
        return json.dumps(payload, indent=2), "application/json"

    if fmt == "html":
        safe_id = html.escape(run.id)
        safe_status = html.escape(run.status)
        safe_disclaimer = html.escape(disclaimer)
        body = (
            f"<html><body><h1>VeriShift Report - {safe_id}</h1>"
            f"<p><strong>Status:</strong> {safe_status}</p>"
            f"<p><strong>Mode:</strong> {html.escape(run.mode)}</p>"
            f"<p>{safe_disclaimer}</p></body></html>"
        )
        return body, "text/html"

    lines = [
        f"# VeriShift Report: {run.id}",
        "",
        f"- **Project ID:** `{run.project_id}`",
        f"- **Mode:** `{run.mode}`",
        f"- **Status:** `{run.status}`",
        f"- **Code Version:** `v{latest_version}`",
        f"- **Note:** {disclaimer}",
    ]
    if latest_review:
        lines.append(f"- **Latest Review:** `{latest_review.decision}` — {latest_review.comment}")
    return "\n".join(lines) + "\n", "text/markdown"
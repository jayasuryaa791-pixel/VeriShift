import { useState } from "react";
import { allowedActions, currentFailure, retryReasonText } from "../lib/verdicts";
import type { RunStatusResponse } from "../types";

interface Props {
  run: RunStatusResponse;
  busy: boolean;
  onRetry: () => void;
  onEdit: () => void;
}

/** The current attempt's (or the run's) failure in plain text, with the one next step the backend allows. */
export function FailurePanel({ run, busy, onRetry, onEdit }: Props) {
  const [showTech, setShowTech] = useState(false);
  const failure = currentFailure(run);
  if (!failure) return null;
  const actions = allowedActions(run);
  const blocked = run.retry_blocked_reason && run.retry_blocked_reason !== "run_not_awaiting_review"
    ? retryReasonText(run.retry_blocked_reason) : "";

  return (
    <section className="failure" role="alert" aria-labelledby="failure-title">
      <div className="failure-body">
        <h2 id="failure-title">{failure.title}</h2>
        <p>{failure.message}</p>
        <div className="chips">
          {failure.kind && <span className="chip">{failure.kind.replace(/_/g, " ")}</span>}
          {failure.check && <span className="chip mono">{failure.check}</span>}
          {failure.caseId && <span className="chip mono">{failure.caseId}</span>}
          {failure.impl && <span className="chip">{failure.impl}</span>}
        </div>
        <p className="muted small">
          {run.status === "failed"
            ? "This run cannot be verified further. Start a new run to try again."
            : actions.canRetry
              ? "No verdict was recorded for this version. You can retry the verification."
              : blocked
                ? `Retrying cannot help: ${blocked}.`
                : "No verdict was recorded for this version."}
        </p>
        {failure.technical && (
          <>
            <button className="link" onClick={() => setShowTech((v) => !v)} aria-expanded={showTech}>
              {showTech ? "Hide technical details" : "Show technical details"}
            </button>
            {showTech && <pre className="tech">{failure.technical}</pre>}
          </>
        )}
      </div>
      <div className="failure-actions">
        {actions.canRetry && (
          <button className="btn primary" onClick={onRetry} disabled={busy}>Retry verification</button>
        )}
        {actions.canEdit && <button className="btn" onClick={onEdit}>Edit Python</button>}
      </div>
    </section>
  );
}

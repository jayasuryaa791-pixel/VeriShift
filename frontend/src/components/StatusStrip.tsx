import {
  attemptProgress,
  attemptStatusText,
  isActive,
  outcomeText,
  outcomeTone,
  runStatusText,
  stageText,
  type VerdictTally,
} from "../lib/verdicts";
import type { RunStatusResponse } from "../types";

interface Props {
  run: RunStatusResponse | null;
  /** Tally of the CURRENT attempt's results, or null when no current results are loaded. */
  tally: VerdictTally | null;
  onOpenReview: () => void;
}

function attemptTone(status: string): string {
  if (status === "succeeded") return "match";
  if (status === "failed" || status === "interrupted") return "invalid";
  if (status === "queued" || status === "running") return "active";
  return "not_compared";
}

export function StatusStrip({ run, tally, onOpenReview }: Props) {
  if (!run) {
    return (
      <div className="status-strip" aria-busy="true">
        <span className="muted">Loading run…</span>
      </div>
    );
  }
  const a = run.latest_verification;
  const progress = attemptProgress(a);
  const active = isActive(run);
  const outcome = active ? null : run.verification_outcome;
  const announce = [
    `Run ${runStatusText(run.status)}`,
    a ? `version ${a.code_version}, attempt ${a.attempt_no} ${attemptStatusText(a.status)}` : "",
    active && run.stage ? stageText(run.stage) : outcomeText(outcome),
  ].filter(Boolean).join(". ");

  return (
    <div className="status-strip">
      <p className="visually-hidden" aria-live="polite">{announce}</p>

      <div className="status-item">
        <span className="status-label">Version</span>
        <span className="chip mono">v{a?.code_version ?? run.code_version ?? "–"}</span>
      </div>

      <div className="status-item">
        <span className="status-label">Attempt</span>
        {a ? (
          <span className={`badge tone-${attemptTone(a.status)}`}>
            <span className="dot" aria-hidden="true" />
            #{a.attempt_no} {a.kind === "reverification" ? "re-verification" : "initial"} · {attemptStatusText(a.status)}
          </span>
        ) : (
          <span className="muted">{active ? stageText(run.stage) || "Queued" : "None"}</span>
        )}
      </div>

      {active && (
        <div className="status-item status-progress">
          <span className="status-label">{stageText(run.stage) || "Working"}</span>
          {progress ? (
            <span className="progress" role="progressbar" aria-valuemin={0} aria-valuemax={progress.total}
              aria-valuenow={progress.done} aria-label="Executions recorded">
              <span className="progress-track"><span className="progress-fill" style={{ width: `${progress.fraction * 100}%` }} /></span>
              <span className="mono small">{progress.done}/{progress.total} executions</span>
            </span>
          ) : (
            <span className="progress indeterminate" aria-label="In progress">
              <span className="progress-track"><span className="progress-fill" /></span>
            </span>
          )}
        </div>
      )}

      {!active && (
        <div className="status-item status-outcome">
          <span className="status-label">Outcome</span>
          <span className={`outcome tone-${outcomeTone(outcome)}`}>{outcomeText(outcome)}</span>
        </div>
      )}

      <div className="status-item">
        <span className="status-label">Cases</span>
        {tally && tally.total > 0 ? (
          <span className="counts mono small">
            <span className="tone-text-match">{tally.match} match</span>
            {tally.nonMatch > 0 && <span className="tone-text-mismatch"> · {tally.nonMatch} differ</span>}
            {tally.notCompared > 0 && <span className="muted"> · {tally.notCompared} not compared</span>}
            <span className="muted"> / {tally.total}</span>
          </span>
        ) : (
          <span className="muted">–</span>
        )}
      </div>

      {!active && a && (
        <div className="status-item">
          <span className="status-label">Executions</span>
          <span className="mono small">{a.executions_recorded}</span>
        </div>
      )}

      <div className="status-item status-run">
        <span className="status-label">Run</span>
        <span className={`badge run-${run.status}`}>{runStatusText(run.status)}</span>
      </div>

      <button className="btn subtle review-toggle" onClick={onOpenReview}>Review</button>
    </div>
  );
}

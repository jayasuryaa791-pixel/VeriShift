import { useEffect, useRef, useState } from "react";
import { getReportUrl } from "../api";
import { allowedActions, blockerText, isFinalStatus, runStatusText, type VerdictTally } from "../lib/verdicts";
import type { RunStatusResponse } from "../types";
import type { Busy } from "../useRunSession";

interface Props {
  run: RunStatusResponse | null;
  tally: VerdictTally | null;
  busy: Busy;
  open: boolean;
  onClose: () => void;
  onReview: (decision: "accept" | "reject", comment: string) => Promise<boolean>;
}

function finalTone(status: string): string {
  if (status === "accepted") return "match";
  if (status === "accepted_with_mismatches") return "warning";
  return "invalid";
}

const FOCUSABLE = 'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function ReviewPanel({ run, tally, busy, open, onClose, onReview }: Props) {
  const [comment, setComment] = useState("");
  const asideRef = useRef<HTMLElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  // Drawer mode only (narrow layouts, where the panel is position: fixed): move focus in on open, keep Tab inside,
  // close on Escape, and give focus back to whatever opened it (the Review button) on close.
  useEffect(() => {
    const aside = asideRef.current;
    if (!open || !aside || getComputedStyle(aside).position !== "fixed") return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const focusables = () => [...aside.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((el) => el.offsetParent !== null);
    const timer = window.setTimeout(() => (aside.querySelector<HTMLElement>(".review-close") ?? focusables()[0])?.focus(), 0);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current();
        return;
      }
      if (e.key !== "Tab") return;
      const items = focusables();
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      const inside = aside.contains(document.activeElement);
      if (e.shiftKey && (document.activeElement === first || !inside)) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && (document.activeElement === last || !inside)) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("keydown", onKey);
      if (opener && document.contains(opener)) opener.focus();
    };
  }, [open]);

  if (!run) return <aside ref={asideRef} className={`review${open ? " open" : ""}`} aria-label="Review" />;

  const actions = allowedActions(run);
  const final = isFinalStatus(run.status);
  const withMismatches = run.verification_outcome === "differences_found";
  const v = run.code_version;

  async function decide(decision: "accept" | "reject") {
    if (decision === "reject" && !comment.trim()) return;
    if (decision === "accept" && withMismatches && !window.confirm(
      `Some cases did not match. Accepting records v${v} as "accepted with mismatches", not as verified. Continue?`)) return;
    if (await onReview(decision, comment.trim())) setComment("");
  }

  return (
    <aside ref={asideRef} className={`review${open ? " open" : ""}`} aria-labelledby="review-title">
      <header className="review-header">
        <h2 id="review-title">Review</h2>
        <button className="btn subtle review-close" onClick={onClose} aria-label="Close review panel">Close</button>
      </header>

      {final ? (
        <div className={`eligibility tone-${finalTone(run.status)}`}>
          <strong>{runStatusText(run.status)}</strong>
          <span className="small">
            {run.status === "failed"
              ? "The run failed before a verification result was recorded."
              : `Decision recorded for v${v}. No further review actions are available.`}
          </span>
        </div>
      ) : actions.canAccept ? (
        <div className={`eligibility tone-${withMismatches ? "warning" : "match"}`}>
          <strong>{withMismatches ? "Can be accepted with mismatches" : "Eligible to accept"}</strong>
          <span className="small">
            {withMismatches
              ? `${tally?.nonMatch ?? "Some"} case(s) differ. Accepting records the run as accepted with mismatches.`
              : `All ${tally?.total ?? ""} cases of v${v} match. This is not a proof of equivalence.`}
          </span>
        </div>
      ) : (
        <div className="eligibility tone-not_compared">
          <strong>Not eligible to accept</strong>
          <ul className="blockers small">
            {run.acceptance_blockers.length
              ? run.acceptance_blockers.map((b) => <li key={b}>{blockerText(b)}</li>)
              : <li>The backend does not offer acceptance for this run.</li>}
          </ul>
        </div>
      )}

      {!final && (
        <>
          <label className="field">
            <span className="field-label">Reviewer comment <span className="muted">(required to reject)</span></span>
            <textarea rows={4} value={comment} onChange={(e) => setComment(e.target.value)}
              disabled={!actions.canAccept && !actions.canReject} placeholder="Rationale, rounding notes, known differences…" />
          </label>
          <div className="review-actions">
            <button className="btn primary" onClick={() => void decide("accept")}
              disabled={!actions.canAccept || busy !== null}>
              {busy === "accept" ? "Accepting…" : `Accept v${v ?? ""}`}
            </button>
            <button className="btn danger" onClick={() => void decide("reject")}
              disabled={!actions.canReject || !comment.trim() || busy !== null}
              title={actions.canReject && !comment.trim() ? "Enter a comment to reject" : undefined}>
              {busy === "reject" ? "Rejecting…" : "Reject"}
            </button>
          </div>
        </>
      )}

      <div className="report-links small">
        <span className="muted">Report</span>
        <a href={getReportUrl(run.run_id, "html")} target="_blank" rel="noreferrer">HTML</a>
        <a href={getReportUrl(run.run_id, "md")} target="_blank" rel="noreferrer">Markdown</a>
        <a href={getReportUrl(run.run_id, "json")} target="_blank" rel="noreferrer">JSON</a>
      </div>
    </aside>
  );
}

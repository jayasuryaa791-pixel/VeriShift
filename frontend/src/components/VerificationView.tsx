import { useEffect, useState } from "react";
import { attemptStatusText, describeDifference, isActive, verdictTone } from "../lib/verdicts";
import type { ResultCase, ResultsResponse, RunStatusResponse } from "../types";
import { VerdictBadge } from "./VerdictBadge";

interface Props {
  run: RunStatusResponse | null;
  /** Results of the run's CURRENT attempt only; null when none are loaded or they belong to another attempt. */
  results: ResultsResponse | null;
}

function preview(stdin: string): string {
  const flat = stdin.replace(/\r?\n$/, "").replace(/\r?\n/g, " ⏎ ");
  return flat.length > 48 ? `${flat.slice(0, 47)}…` : flat || "(empty)";
}

function CaseDetail({ c }: { c: ResultCase }) {
  const tone = verdictTone(c.verdict);
  return (
    <div className="case-detail">
      <header className="case-detail-header">
        <h3 className="mono">{c.case_id}</h3>
        <VerdictBadge verdict={c.verdict} />
      </header>
      <p className="muted small">{c.reason}</p>

      <h4>Input (stdin)</h4>
      <pre className="evidence">{c.stdin || "(empty)"}</pre>

      {tone === "not_compared" && (
        <p className="muted">This case has no comparison in the current attempt.</p>
      )}
      {tone === "match" && (
        <p className="muted">
          COBOL and Python produced the same output for this input. The API reports differences only, so the full
          output text is not shown.
        </p>
      )}
      {tone !== "match" && tone !== "not_compared" && c.differences.length === 0 && (
        <p className="muted">
          No line-level difference was recorded for this verdict (for example an exit-code difference or a Python
          error). The API does not return the full output text.
        </p>
      )}

      {c.differences.map((d, i) => (
        <div className="diff" key={i}>
          <h4>{describeDifference(d)}</h4>
          <div className="diff-grid">
            <div>
              <span className="diff-label">Expected · COBOL</span>
              <pre className="evidence expected">{d.expected === "" ? "(empty line)" : d.expected}</pre>
            </div>
            <div>
              <span className="diff-label">Actual · Python</span>
              <pre className="evidence actual">{d.actual === "" ? "(empty line)" : d.actual}</pre>
            </div>
          </div>
          {d.fields && d.fields.length > 0 && (
            <table className="table compact">
              <thead><tr><th>Field</th><th>Expected</th><th>Actual</th></tr></thead>
              <tbody>
                {d.fields.map((f) => (
                  <tr key={f.field}><td className="mono">{f.field}</td><td className="mono">{f.expected}</td><td className="mono">{f.actual}</td></tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      ))}
    </div>
  );
}

export function VerificationView({ run, results }: Props) {
  const [selected, setSelected] = useState<string | null>(null);
  const cases = results?.cases ?? [];
  const attempt = results?.current_attempt ?? null;

  // Keep the selection valid when the evidence changes (e.g. a new attempt).
  useEffect(() => {
    if (!cases.length) setSelected(null);
    else if (!selected || !cases.some((c) => c.case_id === selected)) setSelected(cases[0].case_id);
  }, [cases, selected]);

  if (!run) return null;
  if (!results || !attempt) {
    const a = run.latest_verification;
    return (
      <div className="empty">
        {a
          ? `Waiting for the results of v${a.code_version}, attempt ${a.attempt_no}…`
          : isActive(run) ? "Test cases appear once they are generated and verification starts." : "This run has no verification results."}
      </div>
    );
  }

  const current = cases.find((c) => c.case_id === selected) ?? null;
  const move = (delta: number) => {
    const i = cases.findIndex((c) => c.case_id === selected);
    const next = cases[Math.min(cases.length - 1, Math.max(0, i + delta))];
    if (next) setSelected(next.case_id);
  };

  return (
    <div className="verification">
      <div className="evidence-header">
        <span>
          Results for <span className="chip mono">v{results.code_version}</span> · attempt #{attempt.attempt_no}{" "}
          ({attempt.kind === "reverification" ? "re-verification" : "initial"}) · {attemptStatusText(attempt.status)}
        </span>
        {attempt.status !== "succeeded" && (
          <span className="muted small">
            {attempt.status === "queued" || attempt.status === "running"
              ? "Verdicts appear when this attempt finishes."
              : "This attempt recorded no verdicts."}
          </span>
        )}
      </div>

      <div className="verification-body">
        <div className="table-wrap">
          <table className="table cases" aria-label="Test cases">
            <thead>
              <tr><th scope="col">Case</th><th scope="col">Reason</th><th scope="col" className="col-input">Input</th><th scope="col">Verdict</th></tr>
            </thead>
            <tbody
              tabIndex={0}
              aria-label="Use the up and down arrow keys to select a case"
              onKeyDown={(e) => {
                if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
                if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
              }}
            >
              {cases.map((c) => (
                <tr key={c.case_id} className={c.case_id === selected ? "selected" : ""} aria-selected={c.case_id === selected}
                  onClick={() => setSelected(c.case_id)}>
                  <td className="mono nowrap">{c.case_id}</td>
                  <td className="reason">{c.reason}</td>
                  <td className="mono col-input">{preview(c.stdin)}</td>
                  <td><VerdictBadge verdict={c.verdict} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <aside className="detail-pane" aria-label="Case details">
          {current ? <CaseDetail c={current} /> : <div className="empty">Select a case.</div>}
        </aside>
      </div>
    </div>
  );
}

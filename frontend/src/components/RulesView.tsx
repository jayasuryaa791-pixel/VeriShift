import type { RuleItem } from "../types";

function lineRanges(ranges: number[][]): string {
  return ranges
    .map((r) => (r.length >= 2 && r[0] !== r[1] ? `${r[0]}–${r[1]}` : `${r[0]}`))
    .join(", ");
}

/** Exactly the rules GET /runs/{id}/rules returns (the endpoint provides no scan findings). */
export function RulesView({ rules }: { rules: RuleItem[] }) {
  if (!rules.length) {
    return <div className="empty">No rules were extracted for this run.</div>;
  }
  return (
    <ul className="rules">
      {rules.map((r) => (
        <li key={r.id} className="rule">
          <div className="rule-head">
            <span className="chip mono">{r.id}</span>
            {r.cobol_lines.length > 0 && <span className="muted small">COBOL lines {lineRanges(r.cobol_lines)}</span>}
          </div>
          <p>{r.description}</p>
          {r.assumptions.length > 0 && (
            <ul className="assumptions small muted">
              {r.assumptions.map((a, i) => <li key={i}>{a}</li>)}
            </ul>
          )}
        </li>
      ))}
    </ul>
  );
}

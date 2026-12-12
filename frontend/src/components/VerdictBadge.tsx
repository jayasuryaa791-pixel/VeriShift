import { verdictLabel, verdictTone } from "../lib/verdicts";

/** Verdict label: always text plus a tone (never colour alone). */
export function VerdictBadge({ verdict }: { verdict: string | null }) {
  const tone = verdictTone(verdict);
  return (
    <span className={`badge tone-${tone}`} title={verdict ?? "No comparison in this attempt"}>
      <span className="dot" aria-hidden="true" />
      {verdictLabel(verdict)}
    </span>
  );
}

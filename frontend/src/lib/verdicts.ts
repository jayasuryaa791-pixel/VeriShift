// Pure verification logic for the UI: classification, eligibility, staleness and wording. No React, no fetch,
// so it can be checked on its own. Every decision here is DERIVED from backend data; the UI never decides
// eligibility itself (the backend stays authoritative and still refuses invalid requests).
import type { AttemptInfo, Difference, ResultCase, ResultsResponse, RunStatusResponse } from "../types";

// ---------------------------------------------------------------- verdicts

export type VerdictTone = "match" | "warning" | "mismatch" | "invalid" | "not_compared";

const VERDICT_LABELS: Record<string, string> = {
  MATCH: "Match",
  MATCH_WHITESPACE_ONLY: "Whitespace only",
  MISMATCH_EXIT: "Exit code differs",
  MISMATCH_OUTPUT: "Output differs",
  MISMATCH_FILE: "Output file differs",
  PY_RUNTIME_ERROR: "Python error",
  PY_TIMEOUT: "Python timeout",
  PY_OUTPUT_LIMIT: "Output limit",
  REFERENCE_INVALID: "COBOL reference invalid",
  INFRA_ERROR: "Infrastructure error",
};

/** null (no comparison in the selected attempt) is NOT a mismatch. Only exactly "MATCH" is a match. */
export function verdictTone(verdict: string | null | undefined): VerdictTone {
  if (verdict === null || verdict === undefined || verdict === "") return "not_compared";
  if (verdict === "MATCH") return "match";
  if (verdict === "MATCH_WHITESPACE_ONLY") return "warning";
  if (verdict === "REFERENCE_INVALID" || verdict === "INFRA_ERROR") return "invalid";
  return "mismatch";
}

export function verdictLabel(verdict: string | null | undefined): string {
  if (verdictTone(verdict) === "not_compared") return "Not compared";
  return VERDICT_LABELS[verdict as string] ?? (verdict as string);
}

export interface VerdictTally {
  total: number;
  match: number;
  /** Compared, not MATCH (includes whitespace-only, Python faults, invalid reference, infra). */
  nonMatch: number;
  notCompared: number;
}

export function tallyCases(cases: ResultCase[]): VerdictTally {
  const t: VerdictTally = { total: cases.length, match: 0, nonMatch: 0, notCompared: 0 };
  for (const c of cases) {
    const tone = verdictTone(c.verdict);
    if (tone === "match") t.match += 1;
    else if (tone === "not_compared") t.notCompared += 1;
    else t.nonMatch += 1;
  }
  return t;
}

/** One line of text for a structured Difference (never render the object itself). */
export function describeDifference(d: Difference): string {
  const where = d.source === "file" ? `file ${d.name}` : "stdout";
  return `${where}, line ${d.line}${d.whitespace_only ? " (whitespace only)" : ""}`;
}

// ---------------------------------------------------------------- run / attempt state

const ACTIVE_RUN = new Set(["queued", "running"]);
const ACTIVE_ATTEMPT = new Set(["queued", "running"]);

/** Poll only while something can still change: the run or its current attempt is queued/running. */
export function isActive(run: RunStatusResponse | null): boolean {
  if (!run) return true; // nothing loaded yet
  if (ACTIVE_RUN.has(run.status)) return true;
  return !!run.latest_verification && ACTIVE_ATTEMPT.has(run.latest_verification.status);
}

export function isFinalStatus(status: string): boolean {
  return status === "accepted" || status === "accepted_with_mismatches" || status === "rejected" || status === "failed";
}

/**
 * Changes whenever the evidence the UI shows could have changed: stage, run status, latest version, current attempt
 * and its status. Code and results are refetched only when this key changes, never on every poll.
 */
export function evidenceKey(run: RunStatusResponse): string {
  const a = run.latest_verification;
  return [run.status, run.stage ?? "", run.code_version ?? "", a?.attempt_id ?? "", a?.status ?? ""].join("|");
}

/** Refetch code only when the stage or latest version changes (translation rewrites v1 in place). */
export function codeKey(run: RunStatusResponse): string {
  return `${run.code_version ?? ""}|${ACTIVE_RUN.has(run.status) ? run.stage ?? "" : "settled"}`;
}

/**
 * Results may be shown as evidence ONLY for the attempt the run currently reports: same code version and same
 * attempt. Anything else (a v1 result while v2 is current, an older attempt) is stale and must not be displayed.
 */
export function resultsAreCurrent(results: ResultsResponse | null, run: RunStatusResponse | null): boolean {
  if (!results || !run) return false;
  const a = run.latest_verification;
  if (!a) return false;
  if (!results.current_attempt) return false;
  return results.code_version === a.code_version && results.current_attempt.attempt_id === a.attempt_id;
}

export interface Progress {
  done: number;
  total: number;
  fraction: number;
}

/** Executions are committed per case (one COBOL + one Python each), so this is real progress. */
export function attemptProgress(a: AttemptInfo | null): Progress | null {
  if (!a || !a.test_cases) return null;
  const total = a.test_cases * 2;
  const done = Math.min(a.executions_recorded, total);
  return { done, total, fraction: total ? done / total : 0 };
}

// ---------------------------------------------------------------- eligibility (from next_actions only)

export interface Actions {
  canEdit: boolean;
  canRetry: boolean;
  canAccept: boolean;
  canReject: boolean;
}

export function allowedActions(run: RunStatusResponse | null): Actions {
  const next = new Set(run?.next_actions ?? []);
  return {
    canEdit: next.has("edit"),
    canRetry: !!run?.retry_allowed && next.has("retry"),
    canAccept: !!run?.acceptable && next.has("accept"),
    canReject: next.has("reject"),
  };
}

// ---------------------------------------------------------------- wording

const OUTCOME_TEXT: Record<string, string> = {
  failed: "Run failed: no verification result",
  not_verified: "Not verified yet",
  verification_failed: "Verification failed: no result for this version",
  no_differences_observed: "No differences observed on the generated test cases",
  differences_found: "Differences found",
};

export function outcomeText(outcome: string | null | undefined): string {
  return (outcome && OUTCOME_TEXT[outcome]) || "Not verified yet";
}

export function outcomeTone(outcome: string | null | undefined): VerdictTone {
  if (outcome === "no_differences_observed") return "match";
  if (outcome === "differences_found") return "mismatch";
  if (outcome === "failed" || outcome === "verification_failed") return "invalid";
  return "not_compared";
}

const STATUS_TEXT: Record<string, string> = {
  queued: "Queued",
  running: "Running",
  awaiting_review: "Awaiting review",
  accepted: "Accepted",
  accepted_with_mismatches: "Accepted with mismatches",
  rejected: "Rejected",
  failed: "Failed",
};

export function runStatusText(status: string): string {
  return STATUS_TEXT[status] ?? status;
}

export function attemptStatusText(status: string): string {
  return ({ queued: "Queued", running: "Running", succeeded: "Succeeded", failed: "Failed",
    interrupted: "Interrupted" } as Record<string, string>)[status] ?? status;
}

const STAGE_TEXT: Record<string, string> = {
  queued: "Queued",
  ingesting: "Reading source",
  scanning: "Scanning COBOL",
  generating_cases: "Generating test cases",
  translating: "Translating to Python",
  verifying: "Running COBOL and Python",
  comparing: "Comparing outputs",
  finalizing: "Recording results",
  awaiting_review: "Ready for review",
  verification_failed: "Verification failed",
  verification_interrupted: "Verification interrupted",
};

export function stageText(stage: string | null | undefined): string {
  return (stage && STAGE_TEXT[stage]) || stage || "";
}

const BLOCKER_TEXT: Record<string, string> = {
  verification_in_progress: "Verification is still running.",
  run_not_awaiting_review: "The run is not awaiting review.",
  not_verified: "Not every test case has been compared.",
  current_verification_interrupted: "The current verification was interrupted.",
  current_verification_failed: "The current verification failed.",
  reference_invalid: "The COBOL reference is invalid (it did not compile or run).",
  reference_integrity: "The stored COBOL reference is missing or changed.",
  infrastructure_error: "An execution could not run (infrastructure).",
};

export function blockerText(code: string): string {
  return BLOCKER_TEXT[code] ?? code.replace(/_/g, " ");
}

const RETRY_REASON_TEXT: Record<string, string> = {
  verification_in_progress: "a verification is already running",
  run_not_awaiting_review: "the run is not awaiting review",
  already_verified: "this version is already verified",
  reference_invalid: "the COBOL reference is invalid",
  stored_inputs_corrupted: "the stored test inputs are corrupted",
  evidence_not_comparable: "the outputs cannot be compared",
  stored_candidate_corrupted: "the stored Python version is corrupted",
  stored_reference_corrupted: "the stored COBOL reference is missing or changed",
};

export function retryReasonText(code: string | null | undefined): string {
  return code ? RETRY_REASON_TEXT[code] ?? code.replace(/_/g, " ") : "";
}

export interface FailureInfo {
  title: string;
  message: string;
  kind: string | null;
  check: string | null;
  caseId: string | null;
  impl: string | null;
  technical: string | null;
}

/** The failure to show for the current state, in plain text (raw details only as optional technical text). */
export function currentFailure(run: RunStatusResponse | null): FailureInfo | null {
  if (!run) return null;
  const a = run.latest_verification;
  if (a && (a.status === "failed" || a.status === "interrupted")) {
    const what = a.kind === "reverification" ? `Re-verification of v${a.code_version}` : `Verification of v${a.code_version}`;
    const err = run.errors.find((e) => e.details && (e.details as Record<string, unknown>).attempt_id === a.attempt_id)
      ?? run.errors[run.errors.length - 1];
    const detail = err?.details && typeof err.details.detail === "string" ? (err.details.detail as string) : null;
    return {
      title: `${what} ${a.status === "interrupted" ? "was interrupted" : "failed"}`,
      message: a.message || err?.message || "No verification result was recorded.",
      kind: a.failure_kind,
      check: a.failed_check,
      caseId: a.case_id,
      impl: a.impl,
      technical: detail,
    };
  }
  if (run.status === "failed") {
    const err = run.errors[run.errors.length - 1];
    const d = (err?.details ?? {}) as Record<string, unknown>;
    return {
      title: d.stage ? `Run failed at: ${stageText(String(d.stage))}` : "Run failed",
      message: (typeof d.message === "string" && d.message) || err?.message || "The run failed.",
      kind: typeof d.failure_kind === "string" ? d.failure_kind : null,
      check: typeof d.failed_check === "string" ? d.failed_check : null,
      caseId: typeof d.case_id === "string" ? d.case_id : null,
      impl: typeof d.impl === "string" ? d.impl : null,
      technical: typeof d.detail === "string" ? d.detail : null,
    };
  }
  return null;
}

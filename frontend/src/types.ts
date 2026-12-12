// Response shapes of the VeriShift backend (backend/app/schemas/api.py, backend/app/api/routes.py,
// backend/app/services/verification.py). Keep these in step with the backend; never guess fields.

export interface ProjectResponse {
  id: string;
  name: string;
  description?: string | null;
  created_at: string;
}

export interface FileUploadResponse {
  file_id: string;
  role: "cobol_source" | "input_data" | "expected_output";
  sha256: string;
  size: number;
  validation: { valid: boolean; errors: unknown[]; warnings?: unknown[] };
}

/** POST /runs answers 202 with only these two fields. */
export interface RunQueuedResponse {
  run_id: string;
  status: string;
}

/** verification.describe_attempt: the CURRENT attempt of the reported code version. */
export interface AttemptInfo {
  current: boolean;
  code_version: number;
  attempt_id: string;
  attempt_no: number;
  kind: string; // "initial" | "reverification"
  status: string; // "queued" | "running" | "succeeded" | "failed" | "interrupted"
  failure_kind: string | null;
  failed_check: string | null;
  error_class: string | null;
  message: string | null;
  failed_stage: string | null;
  case_id: string | null;
  impl: string | null;
  test_cases: number | null;
  compared: number | null;
  executions_recorded: number;
  code_sha256: string | null;
  reference_file_id?: string | null;
  reference_sha256?: string | null;
  started_at: string | null;
  ended_at: string | null;
}

export interface RunError {
  code: string;
  message: string;
  details?: Record<string, unknown>;
}

export interface RunStatusResponse {
  run_id: string;
  project_id: string;
  mode: "verishift" | "baseline";
  status: string;
  stage?: string | null;
  started_at?: string | null;
  verdict_counts: Record<string, number>;
  /** The version verdict_counts belong to; null when that version has no current result. */
  verdict_counts_code_version: number | null;
  /** failed | not_verified | verification_failed | no_differences_observed | differences_found */
  verification_outcome: string | null;
  /** The LATEST code version of the run. */
  code_version: number | null;
  errors: RunError[];
  latest_verification: AttemptInfo | null;
  legacy_verification: Record<string, unknown> | null;
  acceptable: boolean;
  acceptance_blockers: string[];
  retry_allowed: boolean;
  retry_blocked_reason: string | null;
  next_actions: string[];
}

export interface RuleItem {
  id: string;
  description: string;
  cobol_lines: number[][];
  assumptions: string[];
}

export interface CodeVersionResponse {
  version: number;
  source: string;
  mappings: Array<Record<string, unknown>>;
  versions: number[];
}

export interface CodeUpdateResponse {
  version: number;
  verification_run_status: string;
}

export interface VerifyResponse {
  code_version: number;
  attempt_id: string;
  attempt_no: number;
  status: string;
  redispatched: boolean;
  verification_run_status: string;
}

export interface FieldDiff {
  field: string;
  expected: string;
  actual: string;
}

/** The first differing line of stdout or of one output file (COBOL = expected, Python = actual). */
export interface Difference {
  source: "stdout" | "file";
  name: string;
  line: number;
  expected: string;
  actual: string;
  fields?: FieldDiff[];
  whitespace_only?: boolean;
}

export interface ResultCase {
  case_id: string;
  reason: string;
  stdin: string;
  /** One of backend/app/schemas/verdict.py Verdict, or null: no comparison in the selected attempt. */
  verdict: string | null;
  diff_path: string | null;
  differences: Difference[];
}

export interface ResultsResponse {
  summary: { total_cases: number; verdict_counts: Record<string, number> };
  cases: ResultCase[];
  code_version: number | null;
  current: boolean;
  current_attempt: AttemptInfo | null;
  filter: { verdict: string | null; version: number | null; attempt: number | null };
}

export interface ReviewVerification {
  code_version: number;
  test_cases: number;
  compared: number;
  all_match: boolean;
  verdict_counts: Record<string, number>;
  non_match_cases: string[];
}

export interface ReviewResponse {
  review_id: string;
  status: string;
  verification: ReviewVerification | null;
}

export interface ProjectResponse {
id: string;
name: string;
description?: string | null;
created_at: string;
}

export interface FileUploadResponse {
file_id: string;
role: "cobol_source" | "input_data" | "expected_output";
filename: string;
sha256: string;
size: number;
validation: {
valid: boolean;
errors: string[];
warnings: string[];
};
}

export interface RunStatusResponse {
run_id: string;
project_id: string;
mode: "verishift" | "baseline";
status: string;
stage?: string | null;
started_at?: string | null;
verdict_counts: Record<string, number>;
code_version?: number | null;
errors: Array<{ code?: string; message?: string; details?: Record<string, unknown> }>;
}

export interface ScanFindingItem {
line: number;
statement: string;
status: "SUPPORTED" | "UNSUPPORTED" | "UNKNOWN";
reason: string;
}

export interface RuleItem {
id: string;
description: string;
cobol_lines: number[][];
assumptions: string[];
mappings?: Array<{ cobol_ref?: string; python_ref?: string; note?: string }>;
}

export interface CodeVersionResponse {
version: number;
source: string;
mappings?: Array<Record<string, unknown>>;
}

export interface TestComparisonItem {
case_id: string;
stdin: string;
verdict: "MATCH" | "MISMATCH" | "INCONCLUSIVE" | string;
differences: string[];
cobol?: {
status: string;
exit_code?: number | null;
stdout: string;
stderr: string;
duration_ms?: number;
};
python?: {
status: string;
exit_code?: number | null;
stdout: string;
stderr: string;
duration_ms?: number;
};
}

export interface ReviewResponse {
review_id: string;
status: string;
}

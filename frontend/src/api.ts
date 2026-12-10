import type {
  CodeVersionResponse,
  FileUploadResponse,
  ProjectResponse,
  ReviewResponse,
  RuleItem,
  RunStatusResponse,
  ScanFindingItem,
  TestComparisonItem,
} from "./types";


const API_BASE = "http://localhost:8000/api";

export class ApiError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown>;

  constructor(
    status: number,
    code: string,
    message: string,
    details: Record<string, unknown> = {}
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export const DEMO_FIXTURES = {
  cobolSource: `       IDENTIFICATION DIVISION.
       PROGRAM-ID. PAYROLL-CALC.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01 GROSS-PAY    PIC 9(5)V99 VALUE 01250.50.
       01 TAX-RATE     PIC V999    VALUE .085.
       01 NET-PAY      PIC 9(5)V99 VALUE ZERO.
       PROCEDURE DIVISION.
       MAIN-PARA.
           COMPUTE NET-PAY ROUNDED = GROSS-PAY - (GROSS-PAY * TAX-RATE).
           DISPLAY "NET=" NET-PAY.
           STOP RUN.`,
  pythonSource: `from decimal import Decimal, ROUND_HALF_UP

def main() -> None:
    gross_pay = Decimal("1250.50")
    tax_rate = Decimal("0.085")
    net_pay = (gross_pay - (gross_pay * tax_rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    print(f"NET={net_pay}")

if __name__ == "__main__":
    main()`,
  findings: [
    {
      line: 6,
      statement: "01 GROSS-PAY PIC 9(5)V99 VALUE 01250.50.",
      status: "SUPPORTED",
      reason: "Fixed-point decimal maps cleanly to Python Decimal with 2 fractional digits.",
    },
    {
      line: 7,
      statement: "01 TAX-RATE PIC V999 VALUE .085.",
      status: "SUPPORTED",
      reason: "Implicit leading decimal point with 3 fractional places maps to Decimal.",
    },
    {
      line: 10,
      statement: "COMPUTE NET-PAY ROUNDED = GROSS-PAY - (GROSS-PAY * TAX-RATE).",
      status: "UNKNOWN",
      reason: "Verify COBOL ROUNDED mode against Python quantize rounding policy on boundary inputs.",
    },
  ] as ScanFindingItem[],
  rules: [
    {
      id: "RULE-01",
      description: "Subtract tax liability from gross pay using fixed-point precision.",
      cobol_lines: [[10, 10]],
      assumptions: ["Input amounts stay within PIC 9(5)V99 range."],
      mappings: [
        { cobol_ref: "NET-PAY", python_ref: "net_pay", note: "Quantized to 0.01" },
      ],
    },
  ] as RuleItem[],
  tests: [
    {
      case_id: "case-1",
      stdin: "1250.50\n0.085\n",
      verdict: "MATCH",
      differences: [],
      cobol: {
        status: "ok",
        exit_code: 0,
        stdout: "NET=01144.21\n",
        stderr: "",
        duration_ms: 12,
      },
      python: {
        status: "ok",
        exit_code: 0,
        stdout: "NET=01144.21\n",
        stderr: "",
        duration_ms: 4,
      },
    },
    {
      case_id: "case-2",
      stdin: "99999.99\n0.085\n",
      verdict: "MISMATCH",
      differences: [
        "stdout differs on trailing formatting: COBOL 'NET=91499.99' vs Python 'NET=91499.9915'",
      ],
      cobol: {
        status: "ok",
        exit_code: 0,
        stdout: "NET=91499.99\n",
        stderr: "",
        duration_ms: 11,
      },
      python: {
        status: "ok",
        exit_code: 0,
        stdout: "NET=91499.9915\n",
        stderr: "",
        duration_ms: 5,
      },
    },
  ] as TestComparisonItem[],
};

async function parseError(res: Response): Promise<never> {
  let code = `http_${res.status}`;
  let message = res.statusText || "Request failed";
  let details: Record<string, unknown> = {};
  try {
    const data = await res.json();
    if (data && typeof data === "object" && "error" in data && data.error) {
      const errObj = data.error as Record<string, unknown>;
      code = typeof errObj.code === "string" ? errObj.code : code;
      message = typeof errObj.message === "string" ? errObj.message : message;
      if (errObj.details && typeof errObj.details === "object") {
        details = errObj.details as Record<string, unknown>;
      }
    }
  } catch {
    // Ignore non-JSON error responses
  }
  throw new ApiError(res.status, code, message, details);
}

export async function createProject(name: string): Promise<ProjectResponse> {
  const res = await fetch(`${API_BASE}/projects`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) await parseError(res);
  return res.json();
}

export async function uploadFile(
  projectId: string,
  role: FileUploadResponse["role"],
  file: File
): Promise<FileUploadResponse> {
  const body = new FormData();
  body.append("role", role);
  body.append("file", file);
  const res = await fetch(`${API_BASE}/projects/${projectId}/files`, {
    method: "POST",
    body,
  });
  if (!res.ok) await parseError(res);
  return res.json();
}

export async function startRun(
  projectId: string,
  mode: "verishift" | "baseline" = "verishift"
): Promise<RunStatusResponse> {
  const res = await fetch(`${API_BASE}/runs`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ project_id: projectId, config: { mode } }),
  });
  if (!res.ok) await parseError(res);
  return res.json();
}

export async function getRun(runId: string): Promise<RunStatusResponse> {
  const res = await fetch(`${API_BASE}/runs/${runId}`);
  if (!res.ok) await parseError(res);
  return res.json();
}

export function subscribeRunEvents(
  runId: string,
  onEvent: (stage: string, payload: Record<string, unknown>) => void
): () => void {
  const es = new EventSource(`${API_BASE}/runs/${runId}/events`);
  const handle = (evt: MessageEvent) => {
    try {
      const parsed = JSON.parse(String(evt.data || "{}"));
      const stage =
        typeof parsed.stage === "string"
          ? parsed.stage
          : evt.type || "update";
      onEvent(stage, parsed);
    } catch {
      onEvent(evt.type || "update", { raw: evt.data });
    }
  };
  es.addEventListener("stage", handle as EventListener);
  es.onmessage = handle;
  es.onerror = () => {
    es.close();
  };
  return () => es.close();
}

export async function getRules(
  runId: string
): Promise<{ findings: ScanFindingItem[]; rules: RuleItem[] }> {
  const res = await fetch(`${API_BASE}/runs/${runId}/rules`);
  if (!res.ok) await parseError(res);
  return res.json();
}

export async function getCode(runId: string): Promise<CodeVersionResponse> {
  const res = await fetch(`${API_BASE}/runs/${runId}/code`);
  if (!res.ok) await parseError(res);
  return res.json();
}

export async function updateCode(
  runId: string,
  baseVersion: number,
  source: string
): Promise<{ version: number; verification_run_status: string }> {
  const res = await fetch(`${API_BASE}/runs/${runId}/code`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ base_version: baseVersion, source }),
  });
  if (!res.ok) await parseError(res);
  return res.json();
}

export async function getResults(runId: string): Promise<TestComparisonItem[]> {
  const res = await fetch(`${API_BASE}/runs/${runId}/results`);
  if (!res.ok) await parseError(res);
  return res.json();
}

export async function submitReview(
  runId: string,
  payload: {
    decision: "accept" | "reject";
    code_version: number;
    comment: string;
    acknowledged_flags: string[];
  }
): Promise<ReviewResponse> {
  const res = await fetch(`${API_BASE}/runs/${runId}/review`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) await parseError(res);
  return res.json();
}

export function getReportUrl(
  runId: string,
  format: "md" | "html" | "json"
): string {
  return `${API_BASE}/runs/${runId}/report?format=${format}`;
}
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

async function parseError(res: Response): Promise<never> {
  let code = `http_${res.status}`;
  let message = res.statusText || "Request failed";
  let details: Record<string, unknown> = {};
  try {
    const data = await res.json();
    if (data && typeof data === "object") {
      if ("error" in data && data.error && typeof data.error === "object") {
        const errObj = data.error as Record<string, unknown>;
        code = typeof errObj.code === "string" ? errObj.code : code;
        message = typeof errObj.message === "string" ? errObj.message : message;
        if (errObj.details && typeof errObj.details === "object") {
          details = errObj.details as Record<string, unknown>;
        }
      } else if ("detail" in data && typeof data.detail === "string") {
        message = data.detail;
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
  const data = await res.json();
  if (Array.isArray(data)) {
    return { findings: [], rules: data as RuleItem[] };
  }
  return {
    findings: Array.isArray(data?.findings)
      ? (data.findings as ScanFindingItem[])
      : [],
    rules: Array.isArray(data?.rules) ? (data.rules as RuleItem[]) : [],
  };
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
  const data = await res.json();
  if (Array.isArray(data)) {
    return data as TestComparisonItem[];
  }
  if (data && Array.isArray(data.cases)) {
    return data.cases as TestComparisonItem[];
  }
  return [];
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
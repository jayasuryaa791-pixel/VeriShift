import type {
  CodeUpdateResponse,
  CodeVersionResponse,
  FileUploadResponse,
  ProjectResponse,
  ResultsResponse,
  ReviewResponse,
  RuleItem,
  RunQueuedResponse,
  RunStatusResponse,
  VerifyResponse,
} from "./types";

// Same-origin "/api" by default: the Vite dev server proxies it to the backend (vite.config.ts), and a hosted
// deployment serves the frontend and the API from one origin. Set VITE_API_BASE to point elsewhere.
const API_BASE = (import.meta.env.VITE_API_BASE || "/api").replace(/\/+$/, "");

export class ApiError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown>;

  constructor(status: number, code: string, message: string, details: Record<string, unknown> = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/** The backend's error envelope: {"error": {"code", "message", "details"}}. */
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
    // non-JSON error body: keep the HTTP status text
  }
  throw new ApiError(res.status, code, message, details);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, init);
  } catch {
    throw new ApiError(0, "network_error", "The VeriShift API could not be reached. Is the backend running?");
  }
  if (!res.ok) await parseError(res);
  return res.json() as Promise<T>;
}

function json(method: string, body: unknown): RequestInit {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

export function createProject(name: string): Promise<ProjectResponse> {
  return request("/projects", json("POST", { name }));
}

export function uploadFile(
  projectId: string,
  role: FileUploadResponse["role"],
  file: File
): Promise<FileUploadResponse> {
  const body = new FormData();
  body.append("role", role);
  body.append("file", file);
  return request(`/projects/${encodeURIComponent(projectId)}/files`, { method: "POST", body });
}

export function startRun(projectId: string): Promise<RunQueuedResponse> {
  return request("/runs", json("POST", { project_id: projectId, config: { mode: "verishift" } }));
}

export function getRun(runId: string): Promise<RunStatusResponse> {
  return request(`/runs/${encodeURIComponent(runId)}`);
}

export function getRules(runId: string): Promise<RuleItem[]> {
  return request<RuleItem[]>(`/runs/${encodeURIComponent(runId)}/rules`).then((d) => (Array.isArray(d) ? d : []));
}

/** The latest code version (no `version`) or a specific one. */
export function getCode(runId: string, version?: number): Promise<CodeVersionResponse> {
  const q = version === undefined ? "" : `?version=${version}`;
  return request(`/runs/${encodeURIComponent(runId)}/code${q}`);
}

/** Saves a new version on top of `baseVersion`; the backend queues its re-verification. */
export function updateCode(runId: string, baseVersion: number, source: string): Promise<CodeUpdateResponse> {
  return request(`/runs/${encodeURIComponent(runId)}/code`, json("PUT", { base_version: baseVersion, source }));
}

/** Retry: queues a new verification attempt of `codeVersion` (only when the backend reports retry_allowed). */
export function verifyCodeVersion(runId: string, codeVersion: number): Promise<VerifyResponse> {
  return request(`/runs/${encodeURIComponent(runId)}/verify`, json("POST", { code_version: codeVersion }));
}

/** Per-case results of the reported code version's CURRENT attempt (verdict null = not compared). */
export function getResults(runId: string): Promise<ResultsResponse> {
  return request(`/runs/${encodeURIComponent(runId)}/results`);
}

export function submitReview(
  runId: string,
  payload: { decision: "accept" | "reject"; code_version: number; comment: string }
): Promise<ReviewResponse> {
  return request(`/runs/${encodeURIComponent(runId)}/review`, json("POST", { ...payload, acknowledged_flags: [] }));
}

export function getReportUrl(runId: string, format: "md" | "html" | "json"): string {
  return `${API_BASE}/runs/${encodeURIComponent(runId)}/report?format=${format}`;
}

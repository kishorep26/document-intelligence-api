export type JobStatus = "queued" | "processing" | "needs_review" | "completed" | "failed";
export type DocType = "invoice" | "receipt" | "id_card" | "bank_statement" | "generic_form";

export const DOC_TYPES: DocType[] = [
  "invoice",
  "receipt",
  "id_card",
  "bank_statement",
  "generic_form",
];

export interface ValidationIssue {
  rule: string;
  severity: "error" | "warning";
  message: string;
  field: string | null;
}

export interface ConfidenceReport {
  score: number;
  components: Record<string, number>;
  needs_review: boolean;
  reasons: string[];
}

export interface JobResult {
  doc_type: DocType;
  data: Record<string, unknown>;
  uncertain_fields: string[];
  notes: string | null;
  classification: { confidence: number; reason: string };
  confidence: ConfidenceReport;
  timings_ms: Record<string, number>;
}

export interface Job {
  id: string;
  status: JobStatus;
  doc_type: DocType | null;
  confidence: number | null;
  result: JobResult | null;
  validation: ValidationIssue[] | null;
  usage: Record<string, unknown> | null;
  error: string | null;
  attempts: number;
  document: { id: string; filename: string; content_type: string; size_bytes: number };
  reviews: { id: string; decision: string; reviewer: string; created_at: string }[];
  created_at: string;
}

export interface Connection {
  baseUrl: string;
  apiKey: string;
}

export const TERMINAL: JobStatus[] = ["completed", "failed", "needs_review"];

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(conn: Connection, path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${conn.baseUrl.replace(/\/$/, "")}${path}`, {
    ...init,
    headers: { Authorization: `Bearer ${conn.apiKey}`, ...init.headers },
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body: unknown = await res.json();
      if (body && typeof body === "object" && "detail" in body) {
        detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
      }
    } catch {
      // non-JSON error body
    }
    throw new ApiError(res.status, `${res.status}: ${detail}`);
  }
  return (await res.json()) as T;
}

export function submitDocument(conn: Connection, file: File, docType: DocType | "") {
  const form = new FormData();
  form.append("file", file);
  if (docType) form.append("doc_type", docType);
  return request<Job>(conn, "/v1/documents", {
    method: "POST",
    body: form,
    headers: { "Idempotency-Key": crypto.randomUUID() },
  });
}

export const getJob = (conn: Connection, id: string) => request<Job>(conn, `/v1/jobs/${id}`);

export const listJobs = (conn: Connection) =>
  request<{ items: Job[] }>(conn, "/v1/jobs?limit=20").then((r) => r.items);

export const reviewQueue = (conn: Connection) =>
  request<{ items: Job[] }>(conn, "/v1/review").then((r) => r.items);

export function submitReview(
  conn: Connection,
  id: string,
  body: { decision: "approve" | "correct" | "reject"; reviewer: string; corrected_data?: unknown },
) {
  return request<Job>(conn, `/v1/review/${id}`, {
    method: "POST",
    body: JSON.stringify(body),
    headers: { "Content-Type": "application/json" },
  });
}

export async function fetchDocumentBlob(conn: Connection, id: string): Promise<Blob> {
  const res = await fetch(`${conn.baseUrl.replace(/\/$/, "")}/v1/jobs/${id}/document`, {
    headers: { Authorization: `Bearer ${conn.apiKey}` },
  });
  if (!res.ok) throw new ApiError(res.status, `document download failed (${res.status})`);
  return res.blob();
}

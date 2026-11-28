import { readFile } from "node:fs/promises";
import path from "node:path";
import type { NextRequest } from "next/server";
import { SAMPLES } from "@/lib/samples";
import { currentSession, saveSession } from "@/lib/server/session";
import { clientIp, demoFetch, jsonError, relay } from "@/lib/server/upstream";

export const runtime = "nodejs";

const DOC_TYPES = new Set(["invoice", "receipt", "id_card", "bank_statement", "generic_form"]);
// Vercel Functions accept request bodies up to 4.5 MB; keep uploads below that.
const MAX_BYTES = Number(process.env.DOCAI_DEMO_MAX_UPLOAD_BYTES ?? 4 * 1024 * 1024);

/** Upload a file (or pick a sample) for the current visitor. No webhooks, no options beyond
 * an optional document type. The new job id is added to the visitor's signed cookie. */
export async function POST(request: NextRequest): Promise<Response> {
  let form: FormData;
  try {
    form = await request.formData();
  } catch {
    return jsonError(400, "expected multipart/form-data");
  }
  const docType = form.get("doc_type");
  if (docType !== null && (typeof docType !== "string" || !DOC_TYPES.has(docType))) {
    return jsonError(422, "unknown doc_type");
  }

  let blob: Blob;
  let filename: string;
  let sample: string | undefined;
  const sampleId = form.get("sample");
  if (typeof sampleId === "string" && sampleId) {
    const entry = SAMPLES.find((s) => s.id === sampleId);
    if (!entry) return jsonError(404, "unknown sample");
    const bytes = await readFile(path.join(process.cwd(), "public", "samples", entry.file));
    blob = new Blob([new Uint8Array(bytes)]);
    filename = entry.file;
    sample = entry.id;
  } else {
    const file = form.get("file");
    if (!(file instanceof File)) return jsonError(400, "file is required");
    if (file.size > MAX_BYTES) {
      return jsonError(413, `file is larger than ${Math.floor(MAX_BYTES / 1024 / 1024)} MB`);
    }
    blob = file;
    filename = file.name || "upload";
  }

  const session = await currentSession();
  const upstreamForm = new FormData();
  upstreamForm.append("file", blob, filename);
  if (typeof docType === "string") upstreamForm.append("doc_type", docType);
  const upstream = await demoFetch("/v1/documents", session.visitor, {
    method: "POST",
    body: upstreamForm,
    clientIp: clientIp(request),
    sample,
  });
  if (upstream.ok) {
    const job = (await upstream.clone().json()) as { id: string };
    await saveSession({ ...session, jobs: [...session.jobs.filter((j) => j !== job.id), job.id] });
  }
  return relay(upstream);
}

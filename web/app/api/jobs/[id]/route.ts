import type { NextRequest } from "next/server";
import { ownsJob, saveSession } from "@/lib/server/session";
import { UUID_RE, demoFetch, jsonError, operatorFetch, operatorKey, relay } from "@/lib/server/upstream";

export const runtime = "nodejs";

type Params = { params: Promise<{ id: string }> };

export async function GET(_request: NextRequest, { params }: Params): Promise<Response> {
  const { id } = await params;
  if (!UUID_RE.test(id)) return jsonError(404, "job not found");
  const session = await ownsJob(id);
  if (session) return relay(await demoFetch(`/v1/jobs/${id}`, session.visitor));
  if (operatorKey()) return relay(await operatorFetch(`/v1/jobs/${id}`));
  return jsonError(404, "job not found");
}

export async function DELETE(_request: NextRequest, { params }: Params): Promise<Response> {
  const { id } = await params;
  const session = UUID_RE.test(id) ? await ownsJob(id) : null;
  if (!session) return jsonError(404, "job not found");
  const upstream = await demoFetch(`/v1/jobs/${id}`, session.visitor, { method: "DELETE" });
  if (upstream.ok || upstream.status === 404) {
    await saveSession({ ...session, jobs: session.jobs.filter((j) => j !== id) });
  }
  return upstream.status === 204 ? new Response(null, { status: 204 }) : relay(upstream);
}

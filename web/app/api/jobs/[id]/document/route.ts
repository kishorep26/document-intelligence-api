import type { NextRequest } from "next/server";
import { ownsJob } from "@/lib/server/session";
import { UUID_RE, demoFetch, jsonError, operatorFetch, operatorKey, relay } from "@/lib/server/upstream";

export const runtime = "nodejs";

export async function GET(
  _request: NextRequest,
  { params }: { params: Promise<{ id: string }> },
): Promise<Response> {
  const { id } = await params;
  if (!UUID_RE.test(id)) return jsonError(404, "job not found");
  const session = await ownsJob(id);
  const path = `/v1/jobs/${id}/document`;
  if (session) return relay(await demoFetch(path, session.visitor));
  if (operatorKey()) return relay(await operatorFetch(path));
  return jsonError(404, "job not found");
}

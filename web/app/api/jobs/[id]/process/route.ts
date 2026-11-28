import type { NextRequest } from "next/server";
import { ownsJob } from "@/lib/server/session";
import { UUID_RE, demoFetch, jsonError, relay } from "@/lib/server/upstream";

export const runtime = "nodejs";
// Processing runs inside the API request; this handler waits for it (mostly idle I/O).
export const maxDuration = 300;

export async function POST(
  _request: NextRequest,
  { params }: { params: Promise<{ id: string }> },
): Promise<Response> {
  const { id } = await params;
  const session = UUID_RE.test(id) ? await ownsJob(id) : null;
  if (!session) return jsonError(404, "job not found");
  return relay(await demoFetch(`/v1/jobs/${id}/process`, session.visitor, { method: "POST" }));
}

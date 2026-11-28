import type { NextRequest } from "next/server";
import { UUID_RE, jsonError, operatorFetch, operatorKey, relay } from "@/lib/server/upstream";

export const runtime = "nodejs";

export async function POST(
  request: NextRequest,
  { params }: { params: Promise<{ id: string }> },
): Promise<Response> {
  const { id } = await params;
  if (!operatorKey() || !UUID_RE.test(id)) return jsonError(404, "not found");
  return relay(
    await operatorFetch(`/v1/review/${id}`, {
      method: "POST",
      body: await request.text(),
      headers: { "Content-Type": "application/json" },
    }),
  );
}

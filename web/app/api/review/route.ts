import { jsonError, operatorFetch, operatorKey, relay } from "@/lib/server/upstream";

export const runtime = "nodejs";

/** Review queue: operator mode only (DOCAI_OPERATOR_API_KEY set, e.g. local development). */
export async function GET(): Promise<Response> {
  if (!operatorKey()) return jsonError(404, "not found");
  return relay(await operatorFetch("/v1/review"));
}

import { readSession } from "@/lib/server/session";

export const runtime = "nodejs";

/** The job ids this browser created (newest last). */
export async function GET(): Promise<Response> {
  const session = await readSession();
  return Response.json({ jobs: session?.jobs ?? [] });
}

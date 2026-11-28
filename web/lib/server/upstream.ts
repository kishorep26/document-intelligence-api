import "server-only";

import type { NextRequest } from "next/server";

/**
 * Server-side calls to the DocAI API. The demo key lives only in server environment
 * variables (never NEXT_PUBLIC_*), so the browser never sees a credential.
 */

export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function apiBase(): string {
  const base = process.env.DOCAI_API_URL;
  if (!base) throw new Error("DOCAI_API_URL is not set");
  return base.replace(/\/$/, "");
}

/** The visitor's IP as seen by Vercel's proxy (x-real-ip / first x-forwarded-for hop). */
export function clientIp(request: NextRequest): string {
  const real = request.headers.get("x-real-ip");
  if (real) return real.trim();
  const forwarded = request.headers.get("x-forwarded-for");
  return forwarded?.split(",")[0]?.trim() || "unknown";
}

export async function demoFetch(
  path: string,
  visitor: string,
  init: RequestInit & { clientIp?: string; sample?: string } = {},
): Promise<Response> {
  const key = process.env.DOCAI_DEMO_API_KEY;
  if (!key) throw new Error("DOCAI_DEMO_API_KEY is not set");
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${key}`);
  headers.set("X-DocAI-Visitor", visitor);
  if (init.clientIp) headers.set("X-DocAI-Client-IP", init.clientIp);
  if (init.sample) headers.set("X-DocAI-Sample", init.sample);
  return fetch(`${apiBase()}${path}`, { ...init, headers, cache: "no-store" });
}

/** Operator mode (local / internal deployments only): a standard key for the review queue. */
export function operatorKey(): string | null {
  return process.env.DOCAI_OPERATOR_API_KEY || null;
}

export async function operatorFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const key = operatorKey();
  if (!key) throw new Error("operator mode is disabled");
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${key}`);
  return fetch(`${apiBase()}${path}`, { ...init, headers, cache: "no-store" });
}

/** Pass an upstream response through, keeping only safe headers. */
export async function relay(upstream: Response): Promise<Response> {
  const headers = new Headers();
  for (const name of ["content-type", "retry-after", "cache-control"]) {
    const value = upstream.headers.get(name);
    if (value) headers.set(name, value);
  }
  headers.set("x-content-type-options", "nosniff");
  return new Response(upstream.body, { status: upstream.status, headers });
}

export function jsonError(status: number, detail: string): Response {
  return Response.json({ detail }, { status });
}

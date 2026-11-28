import "server-only";

import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { cookies } from "next/headers";

/**
 * Visitor session in a signed (HMAC-SHA256), httpOnly cookie.
 *
 * It holds an opaque visitor id and the ids of the jobs this browser created. Route handlers
 * only proxy requests for job ids found here, so one visitor can never read another's
 * documents. (The API enforces the same rule again using the visitor id.)
 */

const COOKIE = "docai_session";
const MAX_JOBS = 20;
const MAX_AGE_S = 60 * 60 * 24;

export interface Session {
  visitor: string;
  jobs: string[];
}

function secret(): string {
  const value = process.env.DOCAI_COOKIE_SECRET;
  if (!value || value.length < 32) {
    throw new Error("DOCAI_COOKIE_SECRET must be set (at least 32 characters)");
  }
  return value;
}

function sign(payload: string): string {
  return createHmac("sha256", secret()).update(payload).digest("base64url");
}

function encode(session: Session): string {
  const payload = Buffer.from(JSON.stringify(session)).toString("base64url");
  return `${payload}.${sign(payload)}`;
}

function decode(raw: string | undefined): Session | null {
  if (!raw) return null;
  const [payload, mac] = raw.split(".");
  if (!payload || !mac) return null;
  const expected = Buffer.from(sign(payload));
  const given = Buffer.from(mac);
  if (expected.length !== given.length || !timingSafeEqual(expected, given)) return null;
  try {
    const parsed = JSON.parse(Buffer.from(payload, "base64url").toString()) as Session;
    if (typeof parsed.visitor !== "string" || !Array.isArray(parsed.jobs)) return null;
    return { visitor: parsed.visitor, jobs: parsed.jobs.filter((j) => typeof j === "string") };
  } catch {
    return null;
  }
}

export async function readSession(): Promise<Session | null> {
  return decode((await cookies()).get(COOKIE)?.value);
}

/** Existing session, or a fresh one (not persisted until saveSession). */
export async function currentSession(): Promise<Session> {
  return (await readSession()) ?? { visitor: randomBytes(16).toString("base64url"), jobs: [] };
}

export async function saveSession(session: Session): Promise<void> {
  (await cookies()).set(COOKIE, encode({ ...session, jobs: session.jobs.slice(-MAX_JOBS) }), {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: MAX_AGE_S,
  });
}

export async function ownsJob(jobId: string): Promise<Session | null> {
  const session = await readSession();
  return session && session.jobs.includes(jobId) ? session : null;
}

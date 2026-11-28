"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  DOC_TYPES,
  TERMINAL,
  deleteJob,
  getJob,
  myJobIds,
  processJob,
  submitDocument,
  type DocType,
  type Job,
} from "@/lib/api";
import { SAMPLES } from "@/lib/samples";
import { JobView } from "./JobView";
import { StatusBadge } from "./StatusBadge";

const FIRST_POLL_MS = 2000;
const MAX_POLL_MS = 6000;
// While a job is still queued/processing, ask the server to (re)claim it at most this often.
// The server only reclaims when no live lease exists, so repeats are cheap and safe.
const REPROCESS_EVERY_MS = 20_000;

export function Playground() {
  const [file, setFile] = useState<File | null>(null);
  const [docType, setDocType] = useState<DocType | "">("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [recent, setRecent] = useState<Job[]>([]);
  const processing = useRef<{ id: string; at: number; inFlight: boolean } | null>(null);

  const refresh = useCallback(async () => {
    try {
      const ids = (await myJobIds()).slice(-8).reverse();
      const jobs = await Promise.all(ids.map((id) => getJob(id).catch(() => null)));
      setRecent(jobs.filter((j): j is Job => j !== null));
    } catch (e) {
      setError(String(e));
    }
  }, []);

  useEffect(() => {
    // Initial load of this browser's recent jobs (async; state is set after the fetch).
    void (async () => {
      await refresh();
    })();
  }, [refresh]);

  const kickProcessing = useCallback((id: string, retryAt?: string | null) => {
    const p = processing.current;
    const retryDue = retryAt ? Date.parse(retryAt) : null;
    if (retryDue !== null && Date.now() < retryDue) return; // deferred by a rate limit
    // A rate-limit wait that has just ended re-triggers at once; otherwise throttle.
    const freshRetry = retryDue !== null && p !== null && p.at < retryDue;
    if (p && p.id === id && (p.inFlight || (!freshRetry && Date.now() - p.at < REPROCESS_EVERY_MS)))
      return;
    processing.current = { id, at: Date.now(), inFlight: true };
    processJob(id)
      .then((j) => setJob((cur) => (cur && cur.id === j.id ? j : cur)))
      .catch((e: unknown) => setError(String(e)))
      .finally(() => {
        if (processing.current?.id === id) processing.current.inFlight = false;
      });
  }, []);

  // Poll the selected job with backoff until it reaches a terminal state.
  const jobId = job?.id;
  const pending = job ? !TERMINAL.includes(job.status) : false;
  useEffect(() => {
    if (!jobId || !pending) return;
    let delay = FIRST_POLL_MS;
    let timer: ReturnType<typeof setTimeout>;
    let stopped = false;
    const tick = async () => {
      try {
        const j = await getJob(jobId);
        if (stopped) return;
        setJob(j);
        if (TERMINAL.includes(j.status)) {
          void refresh();
          return;
        }
        kickProcessing(jobId, j.next_attempt_at);
      } catch (e) {
        setError(String(e));
      }
      delay = Math.min(Math.round(delay * 1.4), MAX_POLL_MS);
      timer = setTimeout(tick, delay);
    };
    timer = setTimeout(tick, delay);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [jobId, pending, kickProcessing, refresh]);

  async function start(source: { file: File } | { sample: string }) {
    setBusy(true);
    setError(null);
    try {
      const created = await submitDocument(source, docType);
      setJob(created);
      if (!TERMINAL.includes(created.status)) kickProcessing(created.id, created.next_attempt_at);
      void refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  async function remove(id: string) {
    try {
      await deleteJob(id);
      if (job?.id === id) setJob(null);
      void refresh();
    } catch (e) {
      setError(String(e));
    }
  }

  return (
    <div className="space-y-8">
      <section className="space-y-3 rounded-lg border border-slate-200 p-4 dark:border-slate-700">
        <h2 className="text-sm font-semibold">Try a sample (synthetic, results are cached)</h2>
        <div className="flex flex-wrap gap-2">
          {SAMPLES.map((s) => (
            <button
              key={s.id}
              type="button"
              disabled={busy}
              onClick={() => start({ sample: s.id })}
              className="rounded border border-slate-300 px-3 py-1.5 text-sm hover:bg-slate-50 disabled:opacity-50 dark:border-slate-600 dark:hover:bg-slate-900"
            >
              {s.label}
            </button>
          ))}
        </div>
      </section>

      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (file) void start({ file });
        }}
        className="flex flex-wrap items-end gap-4 rounded-lg border border-slate-200 p-4 dark:border-slate-700"
      >
        <label className="flex flex-col gap-1 text-sm">
          Or upload your own (PDF or image, up to 4 MB)
          <input
            type="file"
            accept="application/pdf,image/*"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            className="text-sm file:mr-3 file:rounded file:border-0 file:bg-slate-200 file:px-3 file:py-1.5 dark:file:bg-slate-700"
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Type
          <select
            value={docType}
            onChange={(e) => setDocType(e.target.value as DocType | "")}
            className="rounded border border-slate-300 bg-transparent px-2 py-1.5 dark:border-slate-600"
          >
            <option value="">auto-detect</option>
            {DOC_TYPES.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </label>
        <button
          type="submit"
          disabled={!file || busy}
          className="rounded bg-indigo-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
        >
          {busy ? "Uploading..." : "Extract"}
        </button>
      </form>

      {error && (
        <p role="alert" className="text-sm text-rose-600">
          {error}
        </p>
      )}

      {job && <JobView job={job} />}

      <section>
        <h2 className="mb-2 text-sm font-semibold">Your recent documents (this browser only)</h2>
        <ul className="divide-y divide-slate-200 rounded border border-slate-200 text-sm dark:divide-slate-700 dark:border-slate-700">
          {recent.length === 0 && <li className="p-3 text-slate-500">Nothing yet.</li>}
          {recent.map((j) => (
            <li key={j.id} className="flex items-center gap-3 p-3">
              <button
                type="button"
                onClick={() => setJob(j)}
                className="flex min-w-0 flex-1 items-center gap-3 text-left hover:underline"
              >
                <StatusBadge status={j.status} />
                <span className="truncate">{j.document.filename}</span>
                <span className="ml-auto shrink-0 text-slate-500">{j.doc_type ?? "-"}</span>
              </button>
              <button
                type="button"
                onClick={() => remove(j.id)}
                className="shrink-0 text-xs text-rose-600 hover:underline"
              >
                Delete
              </button>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}

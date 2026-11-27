"use client";

import { useCallback, useEffect, useState } from "react";
import {
  DOC_TYPES,
  TERMINAL,
  getJob,
  listJobs,
  submitDocument,
  type Connection,
  type DocType,
  type Job,
} from "@/lib/api";
import { JobView } from "./JobView";
import { StatusBadge } from "./StatusBadge";

export function Playground({ conn }: { conn: Connection }) {
  const [file, setFile] = useState<File | null>(null);
  const [docType, setDocType] = useState<DocType | "">("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [recent, setRecent] = useState<Job[]>([]);

  const refresh = useCallback(() => {
    listJobs(conn).then(setRecent, (e: unknown) => setError(String(e)));
  }, [conn]);

  useEffect(() => {
    if (conn.apiKey) refresh();
  }, [conn.apiKey, refresh]);

  // Poll the selected job until it reaches a terminal state.
  const jobId = job?.id;
  const pending = job ? !TERMINAL.includes(job.status) : false;
  useEffect(() => {
    if (!jobId || !pending) return;
    const timer = setInterval(() => {
      getJob(conn, jobId).then(
        (j) => {
          setJob(j);
          if (TERMINAL.includes(j.status)) refresh();
        },
        (e: unknown) => setError(String(e)),
      );
    }, 1000);
    return () => clearInterval(timer);
  }, [conn, jobId, pending, refresh]);

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!file) return;
    setBusy(true);
    setError(null);
    try {
      setJob(await submitDocument(conn, file, docType));
      refresh();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-8">
      <form
        onSubmit={onSubmit}
        className="flex flex-wrap items-end gap-4 rounded-lg border border-slate-200 p-4 dark:border-slate-700"
      >
        <label className="flex flex-col gap-1 text-sm">
          Document (PDF or image)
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
          disabled={!file || busy || !conn.apiKey}
          className="rounded bg-indigo-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
        >
          {busy ? "Uploading..." : "Extract"}
        </button>
        {!conn.apiKey && <p className="text-sm text-amber-700">Set an API key above first.</p>}
      </form>

      {error && <p className="text-sm text-rose-600">{error}</p>}

      {job && <JobView conn={conn} job={job} />}

      <section>
        <h2 className="mb-2 text-sm font-semibold">Recent jobs</h2>
        <ul className="divide-y divide-slate-200 rounded border border-slate-200 text-sm dark:divide-slate-700 dark:border-slate-700">
          {recent.length === 0 && <li className="p-3 text-slate-500">No jobs yet.</li>}
          {recent.map((j) => (
            <li key={j.id}>
              <button
                type="button"
                onClick={() => setJob(j)}
                className="flex w-full items-center gap-3 p-3 text-left hover:bg-slate-50 dark:hover:bg-slate-900"
              >
                <StatusBadge status={j.status} />
                <span className="truncate">{j.document.filename}</span>
                <span className="ml-auto shrink-0 text-slate-500">{j.doc_type ?? "-"}</span>
              </button>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}

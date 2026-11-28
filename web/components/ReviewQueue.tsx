"use client";

import { useCallback, useEffect, useState } from "react";
import { reviewQueue, submitReview, type Job } from "@/lib/api";
import { JobView } from "./JobView";

/** Operator-only view (enabled when the server has DOCAI_OPERATOR_API_KEY). */
export function ReviewQueue() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [selected, setSelected] = useState<Job | null>(null);
  const [draft, setDraft] = useState("");
  const [reviewer, setReviewer] = useState("reviewer@example.com");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(() => {
    reviewQueue().then(setJobs, (e: unknown) => setError(String(e)));
  }, []);

  useEffect(() => {
    void (async () => {
      load();
    })();
  }, [load]);

  function select(job: Job) {
    setSelected(job);
    setDraft(JSON.stringify(job.result?.data ?? {}, null, 2));
    setError(null);
    setNotice(null);
  }

  async function decide(decision: "approve" | "correct" | "reject") {
    if (!selected) return;
    setError(null);
    try {
      const body: Parameters<typeof submitReview>[1] = { decision, reviewer };
      if (decision === "correct") body.corrected_data = JSON.parse(draft) as unknown;
      const updated = await submitReview(selected.id, body);
      setNotice(`${updated.document.filename}: ${decision} -> ${updated.status}`);
      setSelected(null);
      load();
    } catch (e) {
      setError(e instanceof SyntaxError ? `Invalid JSON: ${e.message}` : String(e));
    }
  }

  return (
    <div className="space-y-6">
      {notice && <p className="text-sm text-emerald-700 dark:text-emerald-400">{notice}</p>}
      {error && <p className="text-sm text-rose-600">{error}</p>}
      <ul className="divide-y divide-slate-200 rounded border border-slate-200 text-sm dark:divide-slate-700 dark:border-slate-700">
        {jobs.length === 0 && <li className="p-3 text-slate-500">The review queue is empty.</li>}
        {jobs.map((j) => (
          <li key={j.id}>
            <button
              type="button"
              onClick={() => select(j)}
              className={`flex w-full items-center gap-3 p-3 text-left hover:bg-slate-50 dark:hover:bg-slate-900 ${
                selected?.id === j.id ? "bg-slate-50 dark:bg-slate-900" : ""
              }`}
            >
              <span className="font-mono text-xs text-slate-500">
                {Math.round((j.confidence ?? 0) * 100)}%
              </span>
              <span className="truncate">{j.document.filename}</span>
              <span className="ml-auto shrink-0 text-slate-500">
                {j.result?.confidence.reasons[0] ?? j.doc_type}
              </span>
            </button>
          </li>
        ))}
      </ul>

      {selected && (
        <JobView job={selected}>
          <div className="space-y-3 rounded-lg border border-slate-200 p-4 dark:border-slate-700">
            <h3 className="text-sm font-semibold">Review</h3>
            <label className="flex flex-col gap-1 text-sm">
              Corrected data (JSON, used by &quot;Save correction&quot;)
              <textarea
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                rows={14}
                spellCheck={false}
                className="rounded border border-slate-300 bg-transparent p-2 font-mono text-xs dark:border-slate-600"
              />
            </label>
            <label className="flex flex-col gap-1 text-sm">
              Reviewer
              <input
                value={reviewer}
                onChange={(e) => setReviewer(e.target.value)}
                className="rounded border border-slate-300 bg-transparent px-2 py-1 dark:border-slate-600"
              />
            </label>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => decide("approve")}
                className="rounded bg-emerald-600 px-3 py-1.5 text-sm text-white"
              >
                Approve as is
              </button>
              <button
                type="button"
                onClick={() => decide("correct")}
                className="rounded bg-indigo-600 px-3 py-1.5 text-sm text-white"
              >
                Save correction
              </button>
              <button
                type="button"
                onClick={() => decide("reject")}
                className="rounded bg-rose-600 px-3 py-1.5 text-sm text-white"
              >
                Reject
              </button>
            </div>
          </div>
        </JobView>
      )}
    </div>
  );
}

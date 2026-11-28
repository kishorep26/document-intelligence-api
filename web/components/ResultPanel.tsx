import type { Job } from "@/lib/api";
import { RetryNotice } from "./RetryNotice";
import { StatusBadge } from "./StatusBadge";

function pct(n: number | null | undefined) {
  return n == null ? "-" : `${Math.round(n * 100)}%`;
}

interface Usage {
  latency_ms?: number;
  cost_usd?: number | null;
  model?: string;
}

export function ResultPanel({ job }: { job: Job }) {
  const r = job.result;
  const usage = job.usage as Usage | null;
  return (
    <div className="space-y-4 text-sm">
      <div className="flex flex-wrap items-center gap-3">
        <StatusBadge status={job.status} />
        <span className="font-medium">{job.doc_type ?? "unclassified"}</span>
        <span className="text-slate-500">confidence {pct(job.confidence)}</span>
        {job.cached && (
          <span className="text-slate-500">cached sample result (no LLM call)</span>
        )}
        {usage?.latency_ms != null && (
          <span className="text-slate-500">
            {usage.model} | {Math.round(usage.latency_ms)} ms
            {usage.cost_usd != null && ` | $${usage.cost_usd.toFixed(4)}`}
          </span>
        )}
      </div>

      {job.status === "queued" && job.next_attempt_at ? (
        <RetryNotice at={job.next_attempt_at} />
      ) : (
        job.error &&
        job.status === "failed" && (
          <p className="rounded bg-rose-50 p-2 text-rose-800 dark:bg-rose-950 dark:text-rose-200">
            {job.error}
          </p>
        )
      )}

      {r && (
        <>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {Object.entries(r.confidence.components).map(([k, v]) => (
              <div key={k} className="rounded border border-slate-200 p-2 dark:border-slate-700">
                <div className="text-xs text-slate-500">{k}</div>
                <div className="font-mono">{pct(v)}</div>
              </div>
            ))}
          </div>
          {r.confidence.reasons.length > 0 && (
            <ul className="list-inside list-disc text-amber-800 dark:text-amber-300">
              {r.confidence.reasons.map((x) => (
                <li key={x}>{x}</li>
              ))}
            </ul>
          )}
        </>
      )}

      {job.validation && job.validation.length > 0 && (
        <div>
          <h3 className="mb-1 font-semibold">Validation</h3>
          <ul className="space-y-1">
            {job.validation.map((i, n) => (
              <li
                key={`${i.rule}-${n}`}
                className={
                  i.severity === "error"
                    ? "text-rose-700 dark:text-rose-400"
                    : "text-amber-700 dark:text-amber-400"
                }
              >
                <span className="font-mono">{i.rule}</span> {i.field && `(${i.field})`}: {i.message}
              </li>
            ))}
          </ul>
        </div>
      )}

      {r && (
        <div>
          <h3 className="mb-1 font-semibold">Extracted data</h3>
          <pre className="max-h-[50vh] overflow-auto rounded bg-slate-950 p-3 text-xs text-slate-100">
            {JSON.stringify(r.data, null, 2)}
          </pre>
          {r.uncertain_fields.length > 0 && (
            <p className="mt-1 text-xs text-slate-500">Uncertain: {r.uncertain_fields.join(", ")}</p>
          )}
        </div>
      )}
    </div>
  );
}

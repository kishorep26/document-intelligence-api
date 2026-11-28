"use client";

import { useState } from "react";
import { Playground } from "./Playground";
import { ReviewQueue } from "./ReviewQueue";

type Tab = "playground" | "review";

export function App({ operator, retentionHours }: { operator: boolean; retentionHours: number }) {
  const [tab, setTab] = useState<Tab>("playground");
  return (
    <main className="mx-auto max-w-7xl space-y-6 px-4 py-6">
      <header className="space-y-1">
        <h1 className="text-xl font-semibold">DocAI Playground</h1>
        <p className="text-sm text-slate-500">
          Upload a document and get validated, structured JSON back, side by side with the
          source.
        </p>
      </header>

      <div
        role="note"
        className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200"
      >
        <strong>Demo only. Don&apos;t upload real ID cards or personal documents.</strong> Files
        are sent to a third-party LLM provider for extraction and are deleted after{" "}
        {retentionHours} hours. Use the synthetic samples below to try it.
      </div>

      {operator && (
        <nav className="flex gap-1 border-b border-slate-200 dark:border-slate-700" aria-label="Views">
          {(["playground", "review"] as const).map((t) => (
            <button
              key={t}
              type="button"
              onClick={() => setTab(t)}
              aria-current={tab === t ? "page" : undefined}
              className={`-mb-px border-b-2 px-3 py-2 text-sm ${
                tab === t
                  ? "border-indigo-600 font-medium"
                  : "border-transparent text-slate-500 hover:text-slate-800 dark:hover:text-slate-200"
              }`}
            >
              {t === "playground" ? "Playground" : "Review queue (operator)"}
            </button>
          ))}
        </nav>
      )}

      {tab === "review" && operator ? <ReviewQueue /> : <Playground />}
    </main>
  );
}

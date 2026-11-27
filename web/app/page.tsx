"use client";

import { useState } from "react";
import { Playground } from "@/components/Playground";
import { ReviewQueue } from "@/components/ReviewQueue";
import { useConnection } from "@/lib/useConnection";

type Tab = "playground" | "review";

export default function Home() {
  const [conn, setConn] = useConnection();
  const [tab, setTab] = useState<Tab>("playground");

  return (
    <main className="mx-auto max-w-7xl space-y-6 px-4 py-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold">DocAI Playground</h1>
          <p className="text-sm text-slate-500">
            Upload a document, watch the job, compare extracted JSON with the source.
          </p>
        </div>
        <div className="flex flex-wrap gap-2 text-sm">
          <label className="flex flex-col gap-1">
            API URL
            <input
              value={conn.baseUrl}
              onChange={(e) => setConn({ ...conn, baseUrl: e.target.value })}
              className="w-56 rounded border border-slate-300 bg-transparent px-2 py-1 dark:border-slate-600"
            />
          </label>
          <label className="flex flex-col gap-1">
            API key
            <input
              type="password"
              value={conn.apiKey}
              onChange={(e) => setConn({ ...conn, apiKey: e.target.value })}
              placeholder="dai_..."
              className="w-56 rounded border border-slate-300 bg-transparent px-2 py-1 dark:border-slate-600"
            />
          </label>
        </div>
      </header>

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
            {t === "playground" ? "Playground" : "Review queue"}
          </button>
        ))}
      </nav>

      {tab === "playground" ? <Playground conn={conn} /> : <ReviewQueue conn={conn} />}
    </main>
  );
}

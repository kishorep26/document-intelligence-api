"use client";

import type { ReactNode } from "react";
import type { Connection, Job } from "@/lib/api";
import { DocumentPreview } from "./DocumentPreview";
import { ResultPanel } from "./ResultPanel";

export function JobView({
  conn,
  job,
  children,
}: {
  conn: Connection;
  job: Job;
  children?: ReactNode;
}) {
  return (
    <div className="grid gap-6 lg:grid-cols-2">
      <section aria-label="Document" className="min-w-0">
        <h2 className="mb-2 truncate text-sm font-semibold">{job.document.filename}</h2>
        <DocumentPreview conn={conn} job={job} />
      </section>
      <section aria-label="Result" className="min-w-0 space-y-4">
        <ResultPanel job={job} />
        {children}
      </section>
    </div>
  );
}

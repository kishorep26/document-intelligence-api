import type { ReactNode } from "react";
import type { Job } from "@/lib/api";
import { DocumentPreview } from "./DocumentPreview";
import { ResultPanel } from "./ResultPanel";

export function JobView({ job, children }: { job: Job; children?: ReactNode }) {
  return (
    <div className="grid gap-6 lg:grid-cols-2">
      <section aria-label="Document" className="min-w-0">
        <h2 className="mb-2 truncate text-sm font-semibold">{job.document.filename}</h2>
        <DocumentPreview job={job} />
      </section>
      <section aria-label="Result" className="min-w-0 space-y-4">
        <ResultPanel job={job} />
        {children}
      </section>
    </div>
  );
}

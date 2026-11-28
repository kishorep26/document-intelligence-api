import { documentUrl, type Job } from "@/lib/api";

/** The original file, served by this app's own route handler (cookie-authorised). */
export function DocumentPreview({ job }: { job: Job }) {
  const src = documentUrl(job.id);
  if (job.document.content_type === "application/pdf") {
    return (
      <iframe
        title={job.document.filename}
        src={src}
        className="h-[70vh] w-full rounded border border-slate-200 dark:border-slate-700"
      />
    );
  }
  return (
    // eslint-disable-next-line @next/next/no-img-element -- private, per-visitor image
    <img
      src={src}
      alt={job.document.filename}
      className="max-h-[70vh] w-full rounded border border-slate-200 object-contain dark:border-slate-700"
    />
  );
}

"use client";

import { useEffect, useState } from "react";
import { fetchDocumentBlob, type Connection, type Job } from "@/lib/api";

export function DocumentPreview({ conn, job }: { conn: Connection; job: Job }) {
  const [state, setState] = useState<{ id: string; url?: string; error?: string } | null>(null);

  useEffect(() => {
    let url: string | undefined;
    let cancelled = false;
    fetchDocumentBlob(conn, job.id)
      .then((blob) => {
        url = URL.createObjectURL(blob);
        if (!cancelled) setState({ id: job.id, url });
      })
      .catch((e: unknown) => {
        if (!cancelled) setState({ id: job.id, error: String(e) });
      });
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [conn, job.id]);

  const current = state?.id === job.id ? state : null;
  if (current?.error) return <p className="text-sm text-rose-600">{current.error}</p>;
  if (!current?.url) return <p className="text-sm text-slate-500">Loading document...</p>;
  if (job.document.content_type === "application/pdf") {
    return (
      <iframe
        title={job.document.filename}
        src={current.url}
        className="h-[70vh] w-full rounded border border-slate-200 dark:border-slate-700"
      />
    );
  }
  return (
    // eslint-disable-next-line @next/next/no-img-element -- blob URL, nothing to optimise
    <img
      src={current.url}
      alt={job.document.filename}
      className="max-h-[70vh] w-full rounded border border-slate-200 object-contain dark:border-slate-700"
    />
  );
}

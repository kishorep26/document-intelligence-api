"use client";

import { useEffect, useState } from "react";

/** "Busy, retrying in Ns" countdown for a job deferred by a provider rate limit. */
export function RetryNotice({ at }: { at: string }) {
  const target = Date.parse(at);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const seconds = Math.max(0, Math.ceil((target - now) / 1000));
  return (
    <p role="status" className="rounded bg-sky-50 p-2 text-sky-900 dark:bg-sky-950 dark:text-sky-200">
      The model provider is busy (rate limited).{" "}
      {seconds > 0 ? `Retrying automatically in ${seconds}s.` : "Retrying now..."}
    </p>
  );
}

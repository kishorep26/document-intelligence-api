import { App } from "@/components/App";

// Rendered per request so server-only settings (operator mode, retention) are read at runtime.
export const dynamic = "force-dynamic";

export default function Home() {
  const hours = Number(process.env.DOCAI_RETENTION_HOURS ?? 6);
  return <App operator={Boolean(process.env.DOCAI_OPERATOR_API_KEY)} retentionHours={hours} />;
}

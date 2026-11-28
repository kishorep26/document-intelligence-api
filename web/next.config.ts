import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // The Docker image sets NEXT_OUTPUT=standalone for a minimal runtime; `next start` locally
  // and on Vercel use the default output.
  output: process.env.NEXT_OUTPUT === "standalone" ? "standalone" : undefined,
  poweredByHeader: false,
  // Sample documents are read from disk by the upload route handler, so they must be
  // bundled with that function (public/ files are otherwise only served by the CDN).
  outputFileTracingIncludes: {
    "/api/documents": ["./public/samples/**"],
  },
};

export default nextConfig;

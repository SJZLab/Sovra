/* global process */
import { PHASE_DEVELOPMENT_SERVER } from "next/constants.js";

import { contentSecurityPolicy } from "./csp.mjs";

// FTF-H027-P3c-1b: every response of the built app (`next start` and server/https.mjs alike)
// carries the Content-Security-Policy from csp.mjs. `next dev` is not a shipped mode and carries
// no policy (its tooling needs eval, which the policy never allows).
/** @type {(phase: string) => import('next').NextConfig} */
const nextConfig = (phase) => ({
  reactStrictMode: true,
  async headers() {
    if (phase === PHASE_DEVELOPMENT_SERVER) return [];
    return [
      {
        source: "/:path*",
        headers: [{ key: "Content-Security-Policy", value: contentSecurityPolicy(process.env) }],
      },
    ];
  },
});
export default nextConfig;

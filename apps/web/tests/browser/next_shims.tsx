// FTF-H029-P0: stand-ins for next/router and next/head, used ONLY by the in-memory browser bundle of
// ftf_h029_p0_browser.spec.ts (vite alias). The router's query is set by the spec before mounting.
import type { ReactNode } from "react";

type Query = Record<string, string | string[] | undefined>;
export function useRouter(): { isReady: boolean; query: Query } {
  const w = window as unknown as { __router?: { isReady: boolean; query: Query } };
  return w.__router ?? { isReady: true, query: {} };
}
export default function Head({ children }: { children?: ReactNode }) {
  void children;
  return null;
}

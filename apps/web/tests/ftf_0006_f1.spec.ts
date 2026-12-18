// FTF-0006-F1 -- the browser's W3C trace context (apps/web/lib/trace_context.ts): each request to
// the API origin carries a fresh, well-formed `traceparent`; a request to any other origin carries
// none; a caller's own headers (and its own traceparent) are kept; pages/_app.tsx installs it.
import { readFileSync } from "node:fs";

import { expect, test, vi } from "vitest";

import { newTraceparent, withTraceContext } from "../lib/trace_context";

const API = "https://api.corp.internal:8443";
const PAGE = "https://ui.corp.internal";
const SHAPE = /^00-([0-9a-f]{32})-([0-9a-f]{16})-01$/;

function recorder(): { fetch: typeof fetch; calls: { url: string; headers: Headers }[] } {
  const calls: { url: string; headers: Headers }[] = [];
  const impl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = input instanceof Request ? input.url : String(input);
    calls.push({ url, headers: new Headers(init?.headers) });
    return new Response("{}", { status: 200 });
  });
  return { fetch: impl as unknown as typeof fetch, calls };
}

test("a request to the API origin carries a fresh, well-formed traceparent", async () => {
  const r = recorder();
  const traced = withTraceContext(r.fetch, `${API}/`, PAGE);
  await traced(`${API}/api/v1/organizations/o/projects`);
  await traced(new URL(`${API}/api/v1/x`), { method: "POST", headers: { "X-CSRF-Token": "t" } });
  await traced(new Request(`${API}/api/v1/y`, { headers: { "Content-Type": "application/json" } }));
  const values = r.calls.map((call) => call.headers.get("traceparent") ?? "");
  for (const value of values) expect(value).toMatch(SHAPE);
  // One trace per request: no id repeats.
  expect(new Set(values.map((v) => v.split("-")[1])).size).toBe(3);
  expect(r.calls[1]?.headers.get("X-CSRF-Token")).toBe("t");
  expect(r.calls[2]?.headers.get("Content-Type")).toBe("application/json");
});

test("no traceparent leaves for another origin", async () => {
  const r = recorder();
  const traced = withTraceContext(r.fetch, API, PAGE);
  await traced("https://uploads.corp.internal/bucket/part?X-Amz-Signature=s");
  await traced("https://api.corp.internal:9443/api/v1/x"); // same host, other port: other origin
  await traced("/local"); // the web app's own origin
  for (const call of r.calls) expect(call.headers.has("traceparent")).toBe(false);
});

test("a caller's own traceparent is kept", async () => {
  const r = recorder();
  const own = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";
  await withTraceContext(r.fetch, API, PAGE)(`${API}/x`, { headers: { traceparent: own } });
  expect(r.calls[0]?.headers.get("traceparent")).toBe(own);
});

test("an unset API base leaves fetch unchanged", () => {
  const r = recorder();
  expect(withTraceContext(r.fetch, undefined, PAGE)).toBe(r.fetch);
  expect(withTraceContext(r.fetch, "", PAGE)).toBe(r.fetch);
});

test("ids are never all zero", () => {
  let first = true;
  const zeroThenOnes = (array: Uint8Array): Uint8Array => {
    array.fill(first ? 0 : 1);
    first = false;
    return array;
  };
  const value = newTraceparent(zeroThenOnes);
  expect(value).toMatch(SHAPE);
  expect(value.split("-")[1]).not.toMatch(/^0+$/);
});

test("pages/_app.tsx installs it with the build's API base", () => {
  const source = readFileSync(new URL("../pages/_app.tsx", import.meta.url), "utf8");
  expect(source).toContain('import { installTraceContext } from "../lib/trace_context";');
  expect(source).toContain("installTraceContext(process.env.NEXT_PUBLIC_API_BASE_URL);");
});

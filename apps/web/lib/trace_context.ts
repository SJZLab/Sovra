// FTF-0006-F1 -- W3C trace context from the browser to the API.
//
// Every request the browser sends to the API origin (NEXT_PUBLIC_API_BASE_URL) carries a fresh
// `traceparent` (version 00, a random 16-byte trace id and 8-byte parent id, sampled), so the API's
// server span joins the same trace and one request can be followed from the web app into the API.
// A request to any other origin (the upload store, or anything else) gets no header: trace ids are
// not handed to third parties. The browser exports nothing itself (no browser reports, FTF-H027 C14
// ruling); the header is only for correlation, and the API never treats it as identity.
//
// The API's CORS policy allows the `traceparent` request header (apps/api/app/main.py).

function randomHex(bytes: number, random: (array: Uint8Array) => Uint8Array): string {
  for (;;) {
    const buffer = random(new Uint8Array(bytes));
    let out = "";
    let zero = true;
    for (const byte of buffer) {
      out += byte.toString(16).padStart(2, "0");
      if (byte !== 0) zero = false;
    }
    // An all-zero id is invalid in W3C trace context.
    if (!zero) return out;
  }
}

/** A fresh `traceparent` header value: 00-<32 hex>-<16 hex>-01. */
export function newTraceparent(
  random: (array: Uint8Array) => Uint8Array = (array) => globalThis.crypto.getRandomValues(array),
): string {
  return `00-${randomHex(16, random)}-${randomHex(8, random)}-01`;
}

function requestUrl(input: RequestInfo | URL, base: string): URL | null {
  try {
    if (input instanceof URL) return input;
    if (typeof input === "string") return new URL(input, base);
    return new URL(input.url, base);
  } catch {
    return null;
  }
}

/**
 * Wrap `fetch` so each request to `apiBaseUrl`'s origin carries a fresh `traceparent`. A request
 * that already names one keeps it. Unset or unusable API base: `fetch` is returned unchanged.
 */
export function withTraceContext(
  fetchImpl: typeof fetch,
  apiBaseUrl: string | undefined,
  pageOrigin: string,
): typeof fetch {
  let apiOrigin: string;
  try {
    apiOrigin = new URL(apiBaseUrl ?? "", pageOrigin).origin;
  } catch {
    return fetchImpl;
  }
  if (!apiBaseUrl || apiOrigin === "null") return fetchImpl;
  const traced = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = requestUrl(input, pageOrigin);
    if (url === null || url.origin !== apiOrigin) return fetchImpl(input, init);
    const headers = new Headers(
      init?.headers ??
        (typeof Request !== "undefined" && input instanceof Request ? input.headers : undefined),
    );
    if (!headers.has("traceparent")) headers.set("traceparent", newTraceparent());
    return fetchImpl(input, { ...init, headers });
  };
  return traced as typeof fetch;
}

let installed = false;

/** Install the wrapper on `window.fetch` once (browser only). */
export function installTraceContext(apiBaseUrl: string | undefined): void {
  if (installed || typeof window === "undefined" || typeof window.fetch !== "function") return;
  installed = true;
  window.fetch = withTraceContext(window.fetch.bind(window), apiBaseUrl, window.location.origin);
}

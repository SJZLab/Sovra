// FTF-H027-P3c-1b: the web app's Content-Security-Policy (apps/web/csp.mjs, next.config.mjs).
// The exact header value is pinned for every combination of the two build settings, and every
// value that is not usable stops the build. The served header, the absence of inline scripts in
// the built pages and the journeys under the policy are the live-build suite (HTTP and HTTPS).
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

import { describe, expect, test } from "vitest";

type Env = Record<string, string | undefined>;
interface HeaderRule {
  source: string;
  headers: { key: string; value: string }[];
}
// Loaded by path: the two modules are plain .mjs outside the TypeScript project.
const load = (file: string) =>
  import(/* @vite-ignore */ pathToFileURL(resolve(__dirname, "..", file)).href);
const { contentSecurityPolicy, uploadOrigin } = (await load("csp.mjs")) as {
  contentSecurityPolicy: (env: Env) => string;
  uploadOrigin: (env: Env) => string;
};
const nextConfig = (
  (await load("next.config.mjs")) as {
    default: (phase: string) => { headers: () => Promise<HeaderRule[]> };
  }
).default;

const policy = (connect: string) =>
  "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; " +
  `font-src 'self'; connect-src ${connect}; frame-ancestors 'none'; base-uri 'self'; ` +
  "object-src 'none'; form-action 'self'";

const API = "https://api.corp.internal:8443";
const STORE = "https://store.corp.internal";

describe("[FTF-H027-P3C1B-POLICY] the exact policy", () => {
  test("no setting: the web app's own origin only", () => {
    expect(contentSecurityPolicy({})).toBe(policy("'self'"));
    expect(
      contentSecurityPolicy({ NEXT_PUBLIC_API_BASE_URL: "", NEXT_PUBLIC_UPLOAD_ORIGIN: "" }),
    ).toBe(policy("'self'"));
  });
  test("the API base adds exactly its origin (a path is dropped)", () => {
    expect(contentSecurityPolicy({ NEXT_PUBLIC_API_BASE_URL: API })).toBe(policy(`'self' ${API}`));
    expect(contentSecurityPolicy({ NEXT_PUBLIC_API_BASE_URL: `${API}/base/` })).toBe(
      policy(`'self' ${API}`),
    );
    expect(contentSecurityPolicy({ NEXT_PUBLIC_API_BASE_URL: "http://127.0.0.1:8080" })).toBe(
      policy("'self' http://127.0.0.1:8080"),
    );
  });
  test("the upload origin is added after the API origin, once", () => {
    expect(
      contentSecurityPolicy({ NEXT_PUBLIC_API_BASE_URL: API, NEXT_PUBLIC_UPLOAD_ORIGIN: STORE }),
    ).toBe(policy(`'self' ${API} ${STORE}`));
    expect(
      contentSecurityPolicy({ NEXT_PUBLIC_API_BASE_URL: API, NEXT_PUBLIC_UPLOAD_ORIGIN: API }),
    ).toBe(policy(`'self' ${API}`));
    expect(contentSecurityPolicy({ NEXT_PUBLIC_UPLOAD_ORIGIN: STORE })).toBe(
      policy(`'self' ${STORE}`),
    );
  });
  test("scripts never get 'unsafe-inline', 'unsafe-eval', a wildcard or another origin", () => {
    const value = contentSecurityPolicy({
      NEXT_PUBLIC_API_BASE_URL: API,
      NEXT_PUBLIC_UPLOAD_ORIGIN: STORE,
    });
    const directives = Object.fromEntries(
      value.split("; ").map((d) => [d.split(" ")[0], d.split(" ").slice(1)]),
    );
    expect(directives["script-src"]).toEqual(["'self'"]);
    expect(directives["default-src"]).toEqual(["'self'"]);
    expect(directives["img-src"]).toEqual(["'self'"]);
    expect(directives["font-src"]).toEqual(["'self'"]);
    expect(directives["style-src"]).toEqual(["'self'", "'unsafe-inline'"]);
    expect(directives["frame-ancestors"]).toEqual(["'none'"]);
    expect(directives["object-src"]).toEqual(["'none'"]);
    expect(directives["base-uri"]).toEqual(["'self'"]);
    expect(directives["form-action"]).toEqual(["'self'"]);
    expect(value).not.toContain("*");
    expect(value).not.toContain("unsafe-eval");
    expect(value).not.toContain("data:");
  });
});

describe("[FTF-H027-P3C1B-REFUSE] a value that is not usable stops the build", () => {
  test.each([
    ["a path", `${STORE}/bucket`],
    ["a trailing slash", `${STORE}/`],
    ["a query", `${STORE}?x=1`],
    ["a fragment", `${STORE}#x`],
    ["a wildcard host", "https://*.corp.internal"],
    ["an encoded wildcard host", "https://%2A"],
    ["a bare wildcard", "*"],
    ["credentials", "https://user:pw@store.corp.internal"],
    ["a user name", "https://user@store.corp.internal"],
    ["a default port written out", "https://store.corp.internal:443"],
    ["upper case", "https://Store.corp.internal"],
    ["another scheme", "ftp://store.corp.internal"],
    ["a websocket scheme", "wss://store.corp.internal"],
    ["no scheme", "store.corp.internal"],
    ["two origins", `${STORE} https://b.corp.internal`],
    ["two origins with a comma", `${STORE},https://b.corp.internal`],
    ["a leading space", ` ${STORE}`],
    ["a policy keyword", "'unsafe-inline'"],
    ["a directive smuggled in", `${STORE}; script-src *`],
  ])("NEXT_PUBLIC_UPLOAD_ORIGIN with %s is refused", (_label, value) => {
    expect(() => uploadOrigin({ NEXT_PUBLIC_UPLOAD_ORIGIN: value })).toThrow(
      /NEXT_PUBLIC_UPLOAD_ORIGIN/,
    );
    expect(() => contentSecurityPolicy({ NEXT_PUBLIC_UPLOAD_ORIGIN: value })).toThrow();
  });
  test.each([
    ["not a URL", "api.corp.internal"],
    ["a relative path", "/api"],
    ["another scheme", "ftp://api.corp.internal"],
    ["a wildcard host", "https://*.corp.internal"],
    ["credentials", "https://user:pw@api.corp.internal"],
    ["an encoded wildcard host", "https://%2A"],
    ["an encoded wildcard label", "https://%2a.corp.internal"],
    ["an encoded semicolon", "https://api.corp.internal%3Bsandbox"],
    ["an encoded comma", "https://api.corp.internal%2Chttps://b.corp.internal"],
  ])("NEXT_PUBLIC_API_BASE_URL with %s is refused", (_label, value) => {
    expect(() => contentSecurityPolicy({ NEXT_PUBLIC_API_BASE_URL: value })).toThrow(
      /NEXT_PUBLIC_API_BASE_URL/,
    );
  });
  test("a refusal never repeats the value (it may carry a credential)", () => {
    const secret = `https://user:${"p".repeat(12)}@store.corp.internal`;
    let message = "";
    try {
      uploadOrigin({ NEXT_PUBLIC_UPLOAD_ORIGIN: secret });
    } catch (e) {
      message = (e as Error).message;
    }
    expect(message).not.toBe("");
    expect(message).not.toContain("p".repeat(12));
  });
});

describe("[FTF-H027-P3C1B-CONFIG] next.config.mjs sends it on every path of a built app", () => {
  test("a build: one header rule for every path, with the policy of the build's environment", async () => {
    const config = nextConfig("phase-production-build");
    const rules = await config.headers();
    expect(rules).toEqual([
      {
        source: "/:path*",
        headers: [{ key: "Content-Security-Policy", value: contentSecurityPolicy(process.env) }],
      },
    ]);
    expect((await nextConfig("phase-production-server").headers()).length).toBe(1);
  });
  test("`next dev` is not a shipped mode and carries no policy (and no eval is ever allowed)", async () => {
    expect(await nextConfig("phase-development-server").headers()).toEqual([]);
  });
});

// FTF-H027-P3c-1b -- the web app's Content-Security-Policy, built once at `next build`.
//
// The browser may load scripts, styles, images and fonts only from the web app's own origin, and
// may connect only to that origin, to the API origin (NEXT_PUBLIC_API_BASE_URL) and, when declared,
// to the one origin dataset parts are uploaded to (NEXT_PUBLIC_UPLOAD_ORIGIN: the origin of the
// object store the API signs part URLs for). Unset, the upload origin is not in the policy and the
// browser refuses a direct upload to another origin.
//
// script-src has no 'unsafe-inline' and no 'unsafe-eval': the built pages carry no inline
// executable script (only the `__NEXT_DATA__` JSON block, which a browser never runs).
// style-src needs 'unsafe-inline' for two things in the build: server-rendered `style="..."`
// attributes from React inline style props, and the inline <style> of Next's built-in 404 and 500
// pages.
//
// Both settings are build-time, like the client bundle that reads the API base. A value that is not
// usable stops the build; nothing is guessed.
/* global URL */

/** The origin of an absolute http(s) URL, or an Error naming the setting (never a guess). */
function originOf(name, value) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`${name} is not an absolute URL`);
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error(`${name} must be an http or https URL`);
  }
  // The API base is compiled into the client bundle as written, so credentials in it would ship
  // to every browser; the parsed origin drops them, so this is the only check that sees them.
  if (url.username || url.password || value.includes("@")) {
    throw new Error(`${name} must not carry credentials`);
  }
  // FTF-H027-P3c-3c: a fully qualified name with its trailing dot is another origin to a browser
  // (`https://api.corp.` is not `https://api.corp`); one host has one spelling here.
  if (url.hostname.endsWith(".")) {
    throw new Error(`${name} must name its host without a trailing dot`);
  }
  // The parsed origin is what is written into the header, so it is the parsed origin that must be
  // a plain host: a percent-encoded `*`, `;` or `,` in the value decodes into the host.
  if (!/^https?:\/\/[a-z0-9.:[\]-]+$/.test(url.origin)) {
    throw new Error(`${name} must name one plain host (no wildcard, no encoded character)`);
  }
  return url.origin;
}

/** The API origin from NEXT_PUBLIC_API_BASE_URL (a URL, a path allowed), or "" when unset. */
export function apiOrigin(env) {
  const value = env.NEXT_PUBLIC_API_BASE_URL ?? "";
  return value === "" ? "" : originOf("NEXT_PUBLIC_API_BASE_URL", value);
}

/**
 * NEXT_PUBLIC_UPLOAD_ORIGIN as one bare origin, or "" when unset. It must be written exactly as a
 * browser serialises an origin: scheme, host and port only (a default port left out), lower case,
 * no path and no trailing slash.
 */
export function uploadOrigin(env) {
  const value = env.NEXT_PUBLIC_UPLOAD_ORIGIN ?? "";
  if (value === "") return "";
  const origin = originOf("NEXT_PUBLIC_UPLOAD_ORIGIN", value);
  // FTF-H027-P3c-3c: the browser sends dataset parts there under a presigned URL. With an https API
  // base the upload origin must be https too: the app is then served over TLS, and every shipped
  // placement's upload store serves TLS only (compact: seaweedfs-upload; chart: the provided store).
  // The build cannot tell which placement it is for, so the rule follows the API base: only an
  // all-plain-http build (a local or test build with no TLS anywhere, such as the live-build proof's
  // http run) may name an http upload origin. An http upload from an https page would be mixed
  // content, which a browser blocks anyway.
  if (apiOrigin(env).startsWith("https://") && !origin.startsWith("https://")) {
    throw new Error("NEXT_PUBLIC_UPLOAD_ORIGIN must be https when the API base is https");
  }
  if (origin !== value) {
    throw new Error(
      "NEXT_PUBLIC_UPLOAD_ORIGIN must be one bare origin (scheme, host and port; no path, no " +
        "trailing slash, no default port, lower case)",
    );
  }
  return origin;
}

/** The exact Content-Security-Policy header value for a build with this environment. */
export function contentSecurityPolicy(env) {
  const connect = ["'self'"];
  for (const origin of [apiOrigin(env), uploadOrigin(env)]) {
    if (origin !== "" && !connect.includes(origin)) connect.push(origin);
  }
  return [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self'",
    "font-src 'self'",
    `connect-src ${connect.join(" ")}`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
    "form-action 'self'",
  ].join("; ");
}

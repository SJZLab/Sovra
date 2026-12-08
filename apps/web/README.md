# apps/web — Unified Factory UI

Browser front end for Sovra (Model Factory): project setup, target-repository
connection, dataset/model selection, training/evaluation monitoring, and
approval/adoption flows. See `docs/architecture/ARCHITECTURE.md` section 1
for where this sits in the control path (`Unified Factory UI → Factory API
and policy → ...`).

No implementation yet — this directory is scaffolding from FTF-0001
(Initialize monorepo). Long-running work is driven from Temporal workflows
via the API, never from an open browser tab (ARCHITECTURE.md section 1).

## Content-Security-Policy (FTF-H027-P3c-1b)

`csp.mjs` builds the policy and `next.config.mjs` sends it on every response of a built app
(`next start` and `server/https.mjs`). It is fixed at `next build` from two settings:

- `NEXT_PUBLIC_API_BASE_URL`: its origin is the only other origin the browser may connect to.
- `NEXT_PUBLIC_UPLOAD_ORIGIN` (optional): the one origin dataset parts are uploaded to, exactly
  the origin of the object store the API signs part URLs for. One bare origin, no wildcard; any
  other value stops the build. Unset, a direct upload to another origin is refused by the browser
  with a `connect-src` violation.

Scripts: `'self'` only, no `'unsafe-inline'`, no `'unsafe-eval'`; do not add an inline script or an
inline event handler (the live-build suite fails on one). Styles keep `'unsafe-inline'` for two
reasons: server-rendered `style` attributes from React inline style props, and the inline `<style>`
of Next.js's built-in 404 and 500 pages. `next dev` is not a shipped mode and carries no policy.

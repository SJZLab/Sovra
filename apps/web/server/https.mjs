// FTF-R008-P2a (Control-plane ruling D1): the web front door with TLS at the pod, for the
// INTERNAL_PRODUCTION placement. `next start` cannot serve TLS, so this is Next's own production
// request handler behind node's https.createServer -- the same handler `next start` uses, with no
// new dependency. The compact placement keeps `next start`.
//
// It refuses to start without a certificate and a key: there is no plaintext fallback. Settings:
//   SOVRA_WEB_TLS_CERT_FILE, SOVRA_WEB_TLS_KEY_FILE  PEM files (required)
//   PORT (default 3443), HOSTNAME (default 0.0.0.0)
import { readFileSync } from "node:fs";
import { createServer } from "node:https";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import next from "next";

/** The PEM at `path`, or a reason it cannot be used (never its content). */
function readPem(name, path) {
  if (!path) return { error: `${name} is not set` };
  try {
    const pem = readFileSync(path, "utf8");
    if (!pem.includes("-----BEGIN ")) return { error: `${name} (${path}) is not a PEM file` };
    return { pem };
  } catch (err) {
    return { error: `${name} (${path}) cannot be read: ${err.code ?? err.message}` };
  }
}

export function tlsOptions(env) {
  const cert = readPem("SOVRA_WEB_TLS_CERT_FILE", env.SOVRA_WEB_TLS_CERT_FILE);
  const key = readPem("SOVRA_WEB_TLS_KEY_FILE", env.SOVRA_WEB_TLS_KEY_FILE);
  const errors = [cert.error, key.error].filter(Boolean);
  if (errors.length) return { errors };
  return { options: { cert: cert.pem, key: key.pem, minVersion: "TLSv1.2" } };
}

async function main() {
  const tls = tlsOptions(process.env);
  if (tls.errors) {
    for (const e of tls.errors) console.error(`web front door: ${e}`);
    console.error("web front door: refusing to start without TLS (no plaintext fallback)");
    process.exit(1);
  }
  const port = Number(process.env.PORT ?? 3443);
  const hostname = process.env.HOSTNAME ?? "0.0.0.0";
  const dir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
  const app = next({ dev: false, dir, hostname, port });
  const handle = app.getRequestHandler();
  await app.prepare();
  const server = createServer(tls.options, (req, res) => handle(req, res));
  server.listen(port, hostname, () => {
    console.log(`web front door: https://${hostname}:${port}`);
  });
  for (const signal of ["SIGTERM", "SIGINT"]) {
    process.on(signal, () => server.close(() => process.exit(0)));
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error(`web front door: ${err?.message ?? err}`);
    process.exit(1);
  });
}

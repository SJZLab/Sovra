// FTF-R008-P2a (Control-plane ruling D1): the production web front door, apps/web/server/https.mjs,
// serves only over TLS. Without a usable certificate and key it refuses to start -- no plaintext
// fallback, no listener -- and names what is missing without printing any PEM content. The
// served behaviour itself (same pages, styles and journeys as `next start`) is the live-build suite
// run with LIVE_BUILD_SERVER=https.
import { spawnSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

import { describe, expect, test } from "vitest";

const SERVER = resolve(__dirname, "../server/https.mjs");
const KEY_TEXT =
  "-----BEGIN PRIVATE KEY-----\nsecret-material-never-printed\n-----END PRIVATE KEY-----\n";
const CERT_TEXT = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n";

function files(): { dir: string; cert: string; key: string; notPem: string } {
  const dir = mkdtempSync(join(tmpdir(), "https-front-door-"));
  const cert = join(dir, "cert.pem");
  const key = join(dir, "key.pem");
  const notPem = join(dir, "plain.txt");
  writeFileSync(cert, CERT_TEXT);
  writeFileSync(key, KEY_TEXT);
  writeFileSync(notPem, "not a certificate");
  return { dir, cert, key, notPem };
}

function start(env: Record<string, string>) {
  const childEnv: NodeJS.ProcessEnv = { ...process.env, PORT: "0", HOSTNAME: "127.0.0.1" };
  for (const k of Object.keys(childEnv)) if (k.startsWith("SOVRA_WEB_TLS_")) delete childEnv[k];
  Object.assign(childEnv, env);
  return spawnSync(process.execPath, [SERVER], {
    env: childEnv,
    encoding: "utf8",
    timeout: 30_000,
  });
}

describe("the HTTPS web front door refuses to start without TLS", () => {
  const f = files();
  const cases: [string, Record<string, string>, RegExp][] = [
    [
      "no certificate and no key",
      {},
      /SOVRA_WEB_TLS_CERT_FILE is not set[\s\S]*SOVRA_WEB_TLS_KEY_FILE is not set/,
    ],
    [
      "a certificate but no key",
      { SOVRA_WEB_TLS_CERT_FILE: f.cert },
      /SOVRA_WEB_TLS_KEY_FILE is not set/,
    ],
    [
      "a key but no certificate",
      { SOVRA_WEB_TLS_KEY_FILE: f.key },
      /SOVRA_WEB_TLS_CERT_FILE is not set/,
    ],
    [
      "a certificate file that does not exist",
      { SOVRA_WEB_TLS_CERT_FILE: join(f.dir, "missing.pem"), SOVRA_WEB_TLS_KEY_FILE: f.key },
      /SOVRA_WEB_TLS_CERT_FILE .* cannot be read: ENOENT/,
    ],
    [
      "a key file that is not PEM",
      { SOVRA_WEB_TLS_CERT_FILE: f.cert, SOVRA_WEB_TLS_KEY_FILE: f.notPem },
      /SOVRA_WEB_TLS_KEY_FILE .* is not a PEM file/,
    ],
  ];
  for (const [label, env, reason] of cases) {
    test(label, () => {
      const run = start(env);
      expect(run.status).toBe(1);
      expect(run.stderr).toMatch(reason);
      expect(run.stderr).toMatch(/refusing to start without TLS \(no plaintext fallback\)/);
      expect(run.stdout).not.toMatch(/https:\/\//);
      expect(run.stderr + run.stdout).not.toContain("secret-material-never-printed");
    });
  }
});

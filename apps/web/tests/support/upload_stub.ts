// FTF-0501-F3: a small in-memory upload backend for the real-build stub API, so the live build can
// drive a whole upload (create -> parts listing -> part URLs -> PUT the bytes -> finalize) and the
// screen's focus and announcements are measured on the real build. Only sessions created for
// FLOW_CONNECTION take this path; any other connection keeps the stub's own routes.
// FTF-H027-P3c-1b: part URLs point at the object store's own origin (`storageBase`), as a real
// deployment's presigned URLs do, never at the API's.
import type { IncomingMessage, ServerResponse } from "node:http";

import { ORG, PROJECT } from "./ftf_0520_fixtures";

export const FLOW_CONNECTION = "12121212-1212-4121-8121-121212121212";
const SESSION = "13131313-1313-4131-8131-131313131313";
const CREATED = "14141414-1414-4141-8141-141414141414";
const PART_SIZE = 4;
/** Each part's PUT takes this long, so the progress steps render and can be observed. */
export const PART_DELAY_MS = 150;

const SESSIONS = `/api/v1/organizations/${ORG}/projects/${PROJECT}/upload-sessions`;

interface Session {
  id: string;
  project_id: string;
  dataset_source_connection_id: string;
  purpose: string;
  status: "open" | "verified";
  declared_size_bytes: number;
  declared_sha256: string;
  declared_content_type: string;
  rejection_reason: null;
  created_at: string;
  expires_at: string;
  finalized_at: string | null;
  part_size_bytes: number;
  part_count: number;
}

let session: Session | null = null;
/** FTF-H027-P3c-1b: when set, part URLs point at this origin instead of the caller's. */
let partOrigin: string | null = null;
export function setPartOrigin(origin: string | null): void {
  partOrigin = origin;
}
const uploaded = new Set<number>();

function readBody(req: IncomingMessage): Promise<Buffer> {
  return new Promise((ok) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => ok(Buffer.concat(chunks)));
  });
}

function json(res: ServerResponse, status: number, body: unknown) {
  res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(body));
}

const partSize = (s: Session, n: number) =>
  n === s.part_count ? s.declared_size_bytes - (n - 1) * s.part_size_bytes : s.part_size_bytes;

/** Answers an upload request if it belongs to the flow; returns false to let the stub carry on. */
export async function handleUpload(
  req: IncomingMessage,
  res: ServerResponse,
  storageBase: string,
): Promise<boolean> {
  const url = req.url ?? "";
  if (req.method === "PUT" && url.startsWith("/storage/")) {
    await readBody(req);
    uploaded.add(Number(url.split("/").pop()));
    setTimeout(() => res.writeHead(200).end(), PART_DELAY_MS);
    return true;
  }
  if (req.method === "POST" && url === SESSIONS) {
    const raw = await readBody(req);
    const sent = JSON.parse(raw.toString() || "{}") as Record<string, unknown>;
    if (sent.dataset_source_connection_id !== FLOW_CONNECTION) {
      // Not ours: the caller answers from its own route table.
      (req as unknown as { __body: Buffer }).__body = raw;
      return false;
    }
    const size = Number(sent.declared_size_bytes);
    uploaded.clear();
    session = {
      id: SESSION,
      project_id: PROJECT,
      dataset_source_connection_id: FLOW_CONNECTION,
      purpose: String(sent.purpose),
      status: "open",
      declared_size_bytes: size,
      declared_sha256: String(sent.declared_sha256),
      declared_content_type: String(sent.declared_content_type),
      rejection_reason: null,
      created_at: "2026-12-01T00:00:00+00:00",
      expires_at: "2026-12-31T00:00:00+00:00",
      finalized_at: null,
      part_size_bytes: PART_SIZE,
      part_count: Math.ceil(size / PART_SIZE),
    };
    json(res, 201, session);
    return true;
  }
  if (!session || !url.startsWith(`${SESSIONS}/${SESSION}`)) return false;
  const rest = url.slice(`${SESSIONS}/${SESSION}`.length);
  const s = session;
  if (req.method === "GET" && rest === "") {
    json(res, 200, s);
    return true;
  }
  if (req.method === "GET" && rest === "/parts") {
    json(res, 200, {
      part_size_bytes: s.part_size_bytes,
      part_count: s.part_count,
      parts: [...uploaded].sort().map((n) => ({ part_number: n, size_bytes: partSize(s, n) })),
    });
    return true;
  }
  if (req.method === "POST" && rest === "/part-urls") {
    const { part_numbers } = JSON.parse((await readBody(req)).toString()) as {
      part_numbers: number[];
    };
    json(res, 200, {
      parts: part_numbers.map((n) => ({
        part_number: n,
        method: "PUT",
        url: `${partOrigin ?? storageBase}/storage/${n}`,
        content_length: partSize(s, n),
        expires_at: "2026-12-31T00:00:00+00:00",
      })),
    });
    return true;
  }
  if (req.method === "POST" && rest === "/finalize") {
    const { dataset_name } = JSON.parse((await readBody(req)).toString()) as {
      dataset_name: string;
    };
    await new Promise((ok) => setTimeout(ok, PART_DELAY_MS * 2));
    // Two names script the failure paths: "retry" is a 5xx (nothing known to have changed),
    // "malformed" is an unreadable 201 after which the session reads as verified.
    if (dataset_name === "retry") {
      json(res, 500, {});
      return true;
    }
    s.status = "verified";
    s.finalized_at = "2026-12-01T00:01:00+00:00";
    if (dataset_name === "malformed") {
      json(res, 201, {});
      return true;
    }
    json(res, 201, {
      id: CREATED,
      organization_id: ORG,
      project_id: PROJECT,
      name: dataset_name,
      version: 1,
      purpose: s.purpose,
      upload_session_id: s.id,
      verified_sha256: s.declared_sha256,
      verified_size_bytes: s.declared_size_bytes,
      created_by: "user-1",
      created_at: "2026-12-01T00:01:00+00:00",
    });
    return true;
  }
  return false;
}

export const CREATED_DATASET = CREATED;

/**
 * Shared fetch helpers of the FTF-0520 review and export screens: one place that turns a reply
 * into ok / refused (with its code and whether it is a setup "blocked" refusal), so both screens
 * classify the same answer the same way.
 */
import { BLOCKING_CODES } from "./strings_0520_review";

const isRec = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";

export interface Reply {
  status: number;
  ok: boolean;
  body: unknown;
}

export async function send(url: string, init: RequestInit = {}): Promise<Reply> {
  const response = await fetch(url, { credentials: "include", ...init });
  if (response.ok) return { status: response.status, ok: true, body: await response.json() };
  let body: unknown = undefined;
  try {
    body = await response.json();
  } catch {
    body = undefined;
  }
  return { status: response.status, ok: false, body };
}

export const detailOf = (body: unknown): string | null =>
  isRec(body) && isStr(body.detail) ? body.detail : null;

export type Refusal = { code: string | null; status: number; blocking: boolean };

export function refusalOf(reply: Reply): Refusal {
  const code = detailOf(reply.body);
  return { code, status: reply.status, blocking: code !== null && BLOCKING_CODES.has(code) };
}

export class Refused extends Error {
  constructor(readonly refusal: Refusal) {
    super(refusal.code ?? `HTTP ${refusal.status}`);
  }
}
export class Malformed extends Error {}

export async function must(url: string): Promise<unknown> {
  const reply = await send(url);
  if (!reply.ok) throw new Refused(refusalOf(reply));
  return reply.body;
}

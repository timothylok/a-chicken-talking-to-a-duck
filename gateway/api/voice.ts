import { createHash, timingSafeEqual } from "node:crypto";

// Vercel's own body limit is ~4.5 MB; reject earlier with a clear error.
const MAX_BODY_BYTES = 4 * 1024 * 1024;
const UPSTREAM_TIMEOUT_MS = 55_000;
// JSON text commands can run long on the box (GENERATE_IMAGE: CPU diffusion,
// ~60-100 s); audio keeps the short timeout — a phone caller is waiting.
const TEXT_COMMAND_TIMEOUT_MS = 240_000;
const TUNNEL_RETRIES = 2;
const TUNNEL_RETRY_DELAY_MS = 3_000;

// Best-effort per-instance rate limit (no shared store on Vercel functions).
// Protects the Win11 box from a leaked key or a looping Shortcut: ASR
// inference is serialized locally, so anything past this is a DoS, not use.
const RATE_LIMIT_MAX = 10;
const RATE_LIMIT_WINDOW_MS = 60_000;
const recentRequests: number[] = [];

function rateLimited(): boolean {
  const now = Date.now();
  while (recentRequests.length > 0 && now - recentRequests[0] > RATE_LIMIT_WINDOW_MS) {
    recentRequests.shift();
  }
  if (recentRequests.length >= RATE_LIMIT_MAX) return true;
  recentRequests.push(now);
  return false;
}

function keyMatches(header: string | null): boolean {
  const expected = process.env.VOICE_GATEWAY_KEY;
  if (!expected || !header?.startsWith("Bearer ")) return false;
  // Hash both sides to equal length so timingSafeEqual never throws.
  const a = createHash("sha256").update(header.slice(7)).digest();
  const b = createHash("sha256").update(expected).digest();
  return timingSafeEqual(a, b);
}

// Replay bound: the Shortcut sends X-Timestamp (ISO 8601); a captured request
// stops working once it is older than this window.
const REPLAY_WINDOW_MS = 5 * 60_000;

function timestampFresh(header: string | null): boolean {
  if (!header) return false;
  const ts = Date.parse(header);
  if (Number.isNaN(ts)) return false;
  return Math.abs(Date.now() - ts) <= REPLAY_WINDOW_MS;
}

// Idempotency: identical body bytes within the window = a network-level
// retry or double-send, never a new recording (each recording differs).
// Per-instance like the rate limit — best effort, no shared store.
const IDEMPOTENCY_WINDOW_MS = 60_000;
const seenBodies = new Map<string, number>();

function duplicateBody(body: ArrayBuffer): boolean {
  const now = Date.now();
  for (const [hash, ts] of seenBodies) {
    if (now - ts > IDEMPOTENCY_WINDOW_MS) seenBodies.delete(hash);
  }
  const hash = createHash("sha256").update(new Uint8Array(body)).digest("hex");
  if (seenBodies.has(hash)) return true;
  seenBodies.set(hash, now);
  return false;
}

// Every non-2xx other than 502 (which logs its own reason below) is logged too:
// a 401 / 409 / 429 reaches the phone as an error but used to leave nothing in
// Vercel, so the 2026-12-08 10:00 briefing error could not be traced. Only the
// status and the error string are logged — never audio, transcript or body.
export async function POST(request: Request): Promise<Response> {
  const response = await handle(request);
  if (!response.ok && response.status !== 502) {
    const error = await response.clone().json().then((b) => b?.error).catch(() => undefined);
    console.warn("gateway reject", JSON.stringify({ status: response.status, error }));
  }
  return response;
}

async function handle(request: Request): Promise<Response> {
  if (!keyMatches(request.headers.get("authorization"))) {
    return Response.json({ error: "unauthorized" }, { status: 401 });
  }

  if (!timestampFresh(request.headers.get("x-timestamp"))) {
    return Response.json(
      { error: "missing or stale X-Timestamp header (ISO 8601, within 5 minutes)" },
      { status: 401 },
    );
  }

  // After auth so unauthenticated noise can't lock out the real user.
  if (rateLimited()) {
    return Response.json({ error: "too many requests, wait a minute" }, { status: 429 });
  }

  const asrUrl = process.env.ASR_URL;
  if (!asrUrl) {
    return Response.json({ error: "gateway misconfigured: ASR_URL not set" }, { status: 500 });
  }
  const isCommand = new URL(request.url).searchParams.get("mode") === "command";
  const targetUrl = isCommand ? asrUrl.replace(/\/inference$/, "/command") : asrUrl;

  const contentType = request.headers.get("content-type") ?? "";
  // Text path (Shortcut automations): JSON {"text": "早晨"} skips ASR on the
  // command endpoint; the transcription endpoint is audio-only.
  const isText = contentType.startsWith("application/json");
  if (isText && !isCommand) {
    return Response.json(
      { error: "json text body requires ?mode=command" },
      { status: 415 },
    );
  }
  if (!isText && !contentType.startsWith("multipart/form-data") && !contentType.startsWith("audio/")) {
    return Response.json(
      { error: "expected multipart/form-data, audio/*, or json text body" },
      { status: 415 },
    );
  }

  const body = await request.arrayBuffer();
  if (body.byteLength === 0) {
    return Response.json({ error: "empty body" }, { status: 400 });
  }
  if (body.byteLength > MAX_BODY_BYTES) {
    return Response.json(
      { error: `body exceeds ${MAX_BODY_BYTES} bytes; send compressed audio (AAC/Opus)` },
      { status: 413 },
    );
  }
  if (duplicateBody(body)) {
    return Response.json({ error: "duplicate request ignored" }, { status: 409 });
  }

  const headers: Record<string, string> = { "content-type": contentType };
  const cfId = process.env.CF_ACCESS_CLIENT_ID;
  const cfSecret = process.env.CF_ACCESS_CLIENT_SECRET;
  if (cfId && cfSecret) {
    headers["CF-Access-Client-Id"] = cfId;
    headers["CF-Access-Client-Secret"] = cfSecret;
  }

  // 502s are logged (no audio, transcript or body) so a failed phone request
  // can be told apart afterwards: timeout vs network vs Cloudflare/ASR refusal.
  const started = Date.now();
  const fail = (reason: string, extra: Record<string, unknown> = {}) =>
    console.error("upstream 502", JSON.stringify({ reason, ms: Date.now() - started, ...extra }));

  let upstream: Response;
  try {
    const send = () =>
      fetch(targetUrl, {
        method: "POST",
        headers,
        body,
        signal: AbortSignal.timeout(isText ? TEXT_COMMAND_TIMEOUT_MS : UPSTREAM_TIMEOUT_MS),
      });
    upstream = await send();
    // Cloudflare 530 = the tunnel had no live connection, so the request never
    // reached the box (safe to resend — no double-run). cloudflared re-registers
    // within ~5 s of a network blip (2026-12-07), so ride it out instead of
    // surfacing an error on the phone.
    for (let retry = 1; upstream.status === 530 && retry <= TUNNEL_RETRIES; retry++) {
      console.warn("upstream 530, retrying", JSON.stringify({ retry, ms: Date.now() - started }));
      await new Promise((resolve) => setTimeout(resolve, TUNNEL_RETRY_DELAY_MS));
      upstream = await send();
    }
  } catch (err) {
    const e = err as Error & { cause?: { code?: string } };
    fail("unreachable", { name: e?.name, message: e?.message, cause: e?.cause?.code });
    return Response.json({ error: "asr service unreachable" }, { status: 502 });
  }

  if (!upstream.ok) {
    const detail = await upstream
      .json()
      .then((body) => body?.detail)
      .catch(() => undefined);
    fail("upstream status", {
      status: upstream.status,
      contentType: upstream.headers.get("content-type"),
      cfRay: upstream.headers.get("cf-ray"),
      detail: typeof detail === "string" ? detail : undefined,
    });
    return Response.json(
      {
        error: typeof detail === "string" ? detail : "asr service error",
        upstreamStatus: upstream.status,
      },
      { status: 502 },
    );
  }

  const result = await upstream.json().catch(() => null);
  if (!result || typeof result.text !== "string") {
    fail("invalid response", { contentType: upstream.headers.get("content-type") });
    return Response.json({ error: "invalid asr response" }, { status: 502 });
  }

  if (isCommand) {
    // Command responses carry router fields (command, status, reply) — pass through.
    return Response.json(result);
  }

  return Response.json({
    text: result.text,
    language: typeof result.language === "string" ? result.language : "yue",
    segments: Array.isArray(result.segments) ? result.segments : [],
  });
}

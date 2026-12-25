/**
 * Oziel Blind E2EE Relay + Encrypted Cloud Blob Store (Cloudflare Worker + DO + R2)
 *
 * Security invariants:
 * - Never holds plaintext audio, transcripts, screenshots, or encryption keys.
 * - Durable Object (OzielRoom) routes opaque ciphertext between one Windows host
 *   and its paired browser/mobile clients using the WebSocket Hibernation API.
 * - R2 blob endpoints require a fresh Ed25519 signature whose SHA-256 public key
 *   prefix matches :hostId — zero email, zero passwords, zero central user table.
 */
import { DurableObject } from "cloudflare:workers";

export interface Env {
  ROOM_DO: DurableObjectNamespace<OzielRoom>;
  BLOBS?: R2Bucket;
  ALLOWED_ORIGIN: string;
}

const HOST_ID_RE = /^[a-f0-9]{16}$/;
const BLOB_NAME_RE = /^[A-Za-z0-9._-]{1,64}$/;
const MAX_BLOB_BYTES = 10 * 1024 * 1024; // 10 MB per encrypted snapshot
const MAX_SIG_SKEW_SEC = 60;
const EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";

function b64uDecode(input: string): Uint8Array {
  const pad = "=".repeat((4 - (input.length % 4)) % 4);
  const std = (input + pad).replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(std);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function sha256Hex(bytes: ArrayBuffer | Uint8Array): Promise<string> {
  const buf = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const digest = await crypto.subtle.digest("SHA-256", buf);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function timingSafeHexEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  const enc = new TextEncoder();
  return crypto.subtle.timingSafeEqual(enc.encode(a), enc.encode(b));
}

function corsHeaders(request: Request, env: Env): Record<string, string> {
  const origin = request.headers.get("Origin") ?? "";
  const allowed = env.ALLOWED_ORIGIN || "https://oziel.vercel.app";
  const allow = origin === allowed || origin === "http://localhost:3000" ? origin : allowed;
  return {
    "Access-Control-Allow-Origin": allow,
    "Access-Control-Allow-Methods": "GET, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers":
      "Content-Type, x-oziel-pub, x-oziel-ts, x-oziel-sig, x-oziel-sha256",
    "Access-Control-Max-Age": "600",
    Vary: "Origin",
  };
}

function jsonResponse(
  data: unknown,
  status: number,
  headers: Record<string, string> = {}
): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

async function verifyHostSignature(
  request: Request,
  hostId: string,
  path: string,
  bodySha256: string
): Promise<string | null> {
  const pubB64 = request.headers.get("x-oziel-pub") ?? "";
  const tsStr = request.headers.get("x-oziel-ts") ?? "";
  const sigB64 = request.headers.get("x-oziel-sig") ?? "";
  if (!pubB64 || !tsStr || !sigB64) return "missing signature headers";

  const ts = Number(tsStr);
  if (!Number.isFinite(ts)) return "invalid timestamp";
  const nowSec = Math.floor(Date.now() / 1000);
  if (Math.abs(nowSec - ts) > MAX_SIG_SKEW_SEC) return "signature expired";

  let pubBytes: Uint8Array;
  let sigBytes: Uint8Array;
  try {
    pubBytes = b64uDecode(pubB64);
    sigBytes = b64uDecode(sigB64);
  } catch {
    return "malformed base64url header";
  }
  if (pubBytes.length !== 32 || sigBytes.length !== 64) {
    return "invalid key or signature length";
  }

  const fp = (await sha256Hex(pubBytes)).slice(0, 16);
  if (!timingSafeHexEqual(fp, hostId)) {
    return "public key does not match hostId";
  }

  const key = await crypto.subtle.importKey(
    "raw",
    pubBytes,
    { name: "Ed25519" },
    false,
    ["verify"]
  );
  const canonical = new TextEncoder().encode(
    `${request.method.toUpperCase()}\n${path}\n${tsStr}\n${bodySha256}`
  );
  const ok = await crypto.subtle.verify("Ed25519", key, sigBytes, canonical);
  return ok ? null : "invalid Ed25519 signature";
}

export class OzielRoom extends DurableObject<Env> {
  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
  }

  async fetch(request: Request): Promise<Response> {
    if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket") {
      return jsonResponse({ ok: false, error: "expected websocket upgrade" }, 426);
    }
    const url = new URL(request.url);
    const role = url.searchParams.get("role") === "host" ? "host" : "client";

    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];

    // Tag sockets by role so hibernation wakes preserve routing metadata.
    this.ctx.acceptWebSocket(server, [role]);

    const hostOnline = this.ctx.getWebSockets("host").length > 0;
    server.send(
      JSON.stringify({
        type: "relay.status",
        role,
        host_online: hostOnline,
        clients: this.ctx.getWebSockets("client").length,
      })
    );

    if (role === "host") {
      this.broadcast("client", JSON.stringify({ type: "relay.host_online", host_online: true }));
    }

    return new Response(null, { status: 101, webSocket: client });
  }

  private broadcast(targetRole: "host" | "client", message: string | ArrayBuffer): void {
    for (const sock of this.ctx.getWebSockets(targetRole)) {
      try {
        sock.send(message);
      } catch {
        // Closed sockets are cleaned up by the runtime.
      }
    }
  }

  async webSocketMessage(ws: WebSocket, message: string | ArrayBuffer): Promise<void> {
    const tags = this.ctx.getTags(ws);
    const role = tags.includes("host") ? "host" : "client";

    // Lightweight relay ping (never inspects encrypted payloads)
    if (typeof message === "string" && message === "relay:ping") {
      ws.send("relay:pong");
      return;
    }
    this.broadcast(role === "host" ? "client" : "host", message);
  }

  async webSocketClose(ws: WebSocket): Promise<void> {
    const tags = this.ctx.getTags(ws);
    if (tags.includes("host") && this.ctx.getWebSockets("host").length <= 1) {
      this.broadcast("client", JSON.stringify({ type: "relay.host_online", host_online: false }));
    }
  }

  async webSocketError(ws: WebSocket): Promise<void> {
    try {
      ws.close(1011, "relay socket error");
    } catch {
      // Ignore already-closed sockets.
    }
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const cors = corsHeaders(request, env);
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: cors });
    }

    const url = new URL(request.url);
    const path = url.pathname;

    if (path === "/health") {
      return jsonResponse({ ok: true, service: "oziel-relay" }, 200, cors);
    }

    // WebSocket tunnel: /v1/ws/:hostId?role=host|client
    const wsMatch = path.match(/^\/v1\/ws\/([a-f0-9]{16})$/);
    if (wsMatch) {
      const hostId = wsMatch[1];
      const stub = env.ROOM_DO.getByName(hostId);
      return stub.fetch(request);
    }

    // Encrypted R2 blob list: GET /v1/blob/:hostId
    const listMatch = path.match(/^\/v1\/blob\/([a-f0-9]{16})$/);
    if (listMatch && request.method === "GET") {
      if (!env.BLOBS) {
        return jsonResponse({ ok: false, error: "R2 storage not enabled yet on this relay" }, 503, cors);
      }
      const hostId = listMatch[1];
      const err = await verifyHostSignature(request, hostId, path, EMPTY_SHA256);
      if (err) return jsonResponse({ ok: false, error: err }, 401, cors);
      const listed = await env.BLOBS.list({ prefix: `${hostId}/`, limit: 100 });
      const blobs = listed.objects.map((o) => ({
        name: o.key.slice(hostId.length + 1),
        size: o.size,
        uploaded: o.uploaded.toISOString(),
      }));
      return jsonResponse({ ok: true, blobs }, 200, cors);
    }

    // Encrypted R2 blob CRUD: /v1/blob/:hostId/:blobName
    const blobMatch = path.match(/^\/v1\/blob\/([a-f0-9]{16})\/([A-Za-z0-9._-]{1,64})$/);
    if (blobMatch) {
      const hostId = blobMatch[1];
      const blobName = blobMatch[2];
      if (!env.BLOBS) {
        return jsonResponse({ ok: false, error: "R2 storage not enabled yet on this relay" }, 503, cors);
      }
      if (!HOST_ID_RE.test(hostId) || !BLOB_NAME_RE.test(blobName)) {
        return jsonResponse({ ok: false, error: "invalid blob path" }, 400, cors);
      }
      const key = `${hostId}/${blobName}`;

      if (request.method === "PUT") {
        const lenHeader = Number(request.headers.get("Content-Length") ?? "0");
        if (lenHeader > MAX_BLOB_BYTES) {
          return jsonResponse({ ok: false, error: "blob exceeds 10 MB limit" }, 413, cors);
        }
        const bodyBuf = await request.arrayBuffer();
        if (bodyBuf.byteLength === 0 || bodyBuf.byteLength > MAX_BLOB_BYTES) {
          return jsonResponse({ ok: false, error: "invalid blob size" }, 400, cors);
        }
        const digest = await sha256Hex(bodyBuf);
        const err = await verifyHostSignature(request, hostId, path, digest);
        if (err) return jsonResponse({ ok: false, error: err }, 401, cors);
        await env.BLOBS.put(key, bodyBuf, {
          httpMetadata: { contentType: "application/octet-stream" },
          customMetadata: { sha256: digest },
        });
        return jsonResponse({ ok: true, name: blobName, size: bodyBuf.byteLength, sha256: digest }, 200, cors);
      }

      if (request.method === "GET") {
        const err = await verifyHostSignature(request, hostId, path, EMPTY_SHA256);
        if (err) return jsonResponse({ ok: false, error: err }, 401, cors);
        const obj = await env.BLOBS.get(key);
        if (!obj) return jsonResponse({ ok: false, error: "blob not found" }, 404, cors);
        return new Response(obj.body, {
          status: 200,
          headers: {
            ...cors,
            "Content-Type": "application/octet-stream",
            "x-oziel-sha256": obj.customMetadata?.sha256 ?? "",
            "Cache-Control": "no-store",
          },
        });
      }

      if (request.method === "DELETE") {
        const err = await verifyHostSignature(request, hostId, path, EMPTY_SHA256);
        if (err) return jsonResponse({ ok: false, error: err }, 401, cors);
        await env.BLOBS.delete(key);
        return jsonResponse({ ok: true, deleted: blobName }, 200, cors);
      }
    }

    return jsonResponse({ ok: false, error: "not found" }, 404, cors);
  },
} satisfies ExportedHandler<Env>;

#!/usr/bin/env node
/**
 * Rustudio MCP Relay — versi Railway (single user).
 *
 * Port dari mcp-relay/ di repo Rustudio-Android (GPL-3.0), disederhanakan
 * untuk satu pengguna: penyimpanan in-memory (aplikasi mendaftar ulang
 * setiap MCP dinyalakan), tanpa Turso/Upstash, tanpa bridge ChatGPT.
 *
 * Endpoint:
 *   POST   /api/register     { key, tunnelUrl, token? } -> simpan mapping (TTL 24 jam)
 *   DELETE /api/register     { key } -> hapus mapping
 *   POST|GET|DELETE /api/mcp/<key> -> proxy Streamable HTTP MCP ke tunnelUrl
 *   GET    /api/health       -> status relay
 *
 * Zero dependencies, Node >= 18.
 */
import http from "node:http";

const PORT = Number(process.env.PORT || 8080);
const TTL_MS = 24 * 60 * 60 * 1000;
const UPSTREAM_TIMEOUT_MS = 10 * 60 * 1000; // tool call lama (screenshot/build) boleh lama
const MAX_BODY = 32 * 1024 * 1024;

/** @type {Map<string, {tunnelUrl: string, token?: string, updatedAt: number}>} */
const tunnels = new Map();

function setCors(res) {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS");
  res.setHeader(
    "Access-Control-Allow-Headers",
    "Content-Type, Authorization, Accept, Mcp-Session-Id, Last-Event-ID, MCP-Protocol-Version"
  );
  res.setHeader(
    "Access-Control-Expose-Headers",
    "Mcp-Session-Id, Content-Type, MCP-Protocol-Version"
  );
}

function sendJson(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(body);
}

function validateKey(key) {
  if (typeof key !== "string") return { ok: false, error: "key must be a string." };
  const trimmed = key.trim();
  if (!/^[A-Za-z0-9_-]{32,128}$/.test(trimmed)) {
    return { ok: false, error: "key must be 32-128 URL-safe characters." };
  }
  return { ok: true, key: trimmed };
}

function isPrivateHost(hostname) {
  const host = hostname.toLowerCase();
  if (host === "localhost" || host.endsWith(".local") || host.endsWith(".internal")) return true;
  const v4 = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4) {
    const [a, b] = [Number(v4[1]), Number(v4[2])];
    if (a === 10 || a === 127 || a === 0) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 169 && b === 254) return true;
    if (a >= 224) return true;
  }
  if (host === "::1" || host.startsWith("fe80:") || host.startsWith("fc") || host.startsWith("fd")) return true;
  return false;
}

function validateTunnelUrl(raw) {
  if (typeof raw !== "string" || !raw.trim()) {
    return { ok: false, error: "tunnelUrl must be a non-empty string." };
  }
  let url;
  try {
    url = new URL(raw.trim());
  } catch {
    return { ok: false, error: "tunnelUrl is not a valid URL." };
  }
  if (url.protocol !== "https:") return { ok: false, error: "tunnelUrl must use https." };
  if (url.username || url.password) return { ok: false, error: "tunnelUrl must not contain credentials." };
  if (isPrivateHost(url.hostname)) return { ok: false, error: "tunnelUrl host is not allowed." };
  return { ok: true, tunnelUrl: url.toString() };
}

function getRecord(key) {
  const rec = tunnels.get(key);
  if (!rec) return null;
  if (Date.now() - rec.updatedAt > TTL_MS) {
    tunnels.delete(key);
    return null;
  }
  return rec;
}

async function readBody(req) {
  const chunks = [];
  let total = 0;
  for await (const chunk of req) {
    total += chunk.length;
    if (total > MAX_BODY) throw new Error("Body too large.");
    chunks.push(chunk);
  }
  return chunks.length ? Buffer.concat(chunks) : undefined;
}

function baseUrl(req) {
  const proto = req.headers["x-forwarded-proto"] || "https";
  const host = req.headers["x-forwarded-host"] || req.headers.host || "localhost";
  return `${proto}://${host}`;
}

async function handleRegister(req, res) {
  const raw = await readBody(req);
  let body = {};
  try {
    body = raw ? JSON.parse(raw.toString("utf8")) : {};
  } catch {
    return sendJson(res, 400, { ok: false, error: "Invalid JSON body." });
  }

  if (req.method === "POST") {
    const keyCheck = validateKey(body.key);
    if (!keyCheck.ok) return sendJson(res, 400, { ok: false, error: keyCheck.error });
    const urlCheck = validateTunnelUrl(body.tunnelUrl);
    if (!urlCheck.ok) return sendJson(res, 400, { ok: false, error: urlCheck.error });

    let token;
    if (body.token !== undefined && body.token !== null && body.token !== "") {
      if (typeof body.token !== "string" || body.token.trim().length > 512) {
        return sendJson(res, 400, { ok: false, error: "token must be a string up to 512 characters." });
      }
      token = body.token.trim();
    }

    tunnels.set(keyCheck.key, { tunnelUrl: urlCheck.tunnelUrl, token, updatedAt: Date.now() });
    const base = baseUrl(req);
    return sendJson(res, 200, {
      ok: true,
      permanentMcpUrl: `${base}/api/mcp/${keyCheck.key}`,
      gptEndpoint: `${base}/api/gpt/call`,
      gptOpenApiUrl: `${base}/api/gpt/openapi.json`,
      storage: "memory",
      ttlSeconds: TTL_MS / 1000,
    });
  }

  if (req.method === "DELETE") {
    const keyCheck = validateKey(body.key);
    if (!keyCheck.ok) return sendJson(res, 400, { ok: false, error: keyCheck.error });
    const deleted = tunnels.delete(keyCheck.key);
    return sendJson(res, 200, { ok: true, deleted });
  }

  return sendJson(res, 405, { ok: false, error: "Method not allowed. Use POST or DELETE." });
}

async function handleMcp(req, res, key) {
  const keyCheck = validateKey(key);
  const rawBody = req.method === "GET" || req.method === "HEAD" ? undefined : await readBody(req);
  let rpcId = null;
  try {
    const parsed = rawBody ? JSON.parse(rawBody.toString("utf8")) : null;
    if (typeof parsed?.id === "string" || typeof parsed?.id === "number") rpcId = parsed.id;
  } catch {}

  if (!keyCheck.ok) {
    return sendJson(res, 400, {
      jsonrpc: "2.0", id: rpcId,
      error: { code: -32602, message: `Invalid MCP key: ${keyCheck.error} (received length ${typeof key === "string" ? key.length : 0})` },
    });
  }

  const record = getRecord(keyCheck.key);
  if (!record) {
    return sendJson(res, 503, {
      jsonrpc: "2.0", id: rpcId,
      error: {
        code: -32001,
        message: "Rustudio is offline. Open Rustudio on your Android device and toggle MCP ON to reconnect.",
      },
    });
  }

  const upstream = new URL(record.tunnelUrl);
  const incoming = new URL(req.url, "http://localhost");
  incoming.searchParams.forEach((value, param) => {
    if (param !== "key") upstream.searchParams.append(param, value);
  });

  const headers = new Headers();
  headers.set("bypass-tunnel-reminder", "true");
  for (const name of ["content-type", "accept", "mcp-session-id", "last-event-id", "mcp-protocol-version"]) {
    const val = req.headers[name];
    if (val) headers.set(name, Array.isArray(val) ? val.join(", ") : val);
  }
  if (req.headers.authorization) {
    headers.set("authorization", req.headers.authorization);
  } else if (record.token) {
    headers.set("authorization", `Bearer ${record.token}`);
  }

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), UPSTREAM_TIMEOUT_MS);
  res.on("close", () => {
    if (!res.writableEnded) controller.abort();
  });

  try {
    const upstreamRes = await fetch(upstream.toString(), {
      method: req.method,
      headers,
      body: rawBody,
      redirect: "follow",
      signal: controller.signal,
    });

    const outHeaders = {};
    for (const name of ["content-type", "mcp-session-id", "mcp-protocol-version", "cache-control"]) {
      const val = upstreamRes.headers.get(name);
      if (val) outHeaders[name] = val;
    }
    res.writeHead(upstreamRes.status, outHeaders);
    if (upstreamRes.body) {
      for await (const chunk of upstreamRes.body) {
        res.write(chunk);
      }
    }
    res.end();
  } catch (err) {
    if (!res.headersSent) {
      sendJson(res, 502, {
        jsonrpc: "2.0", id: rpcId,
        error: { code: -32002, message: `MCP relay upstream error: ${err instanceof Error ? err.message : String(err)}` },
      });
    } else {
      res.end();
    }
  } finally {
    clearTimeout(timeout);
  }
}

const server = http.createServer(async (req, res) => {
  setCors(res);
  try {
    if (req.method === "OPTIONS") {
      res.writeHead(204);
      return res.end();
    }
    const url = new URL(req.url, "http://localhost");
    const path = url.pathname;

    if (path === "/api/health" || path === "/health") {
      return sendJson(res, 200, { ok: true, storage: "memory", sessions: tunnels.size });
    }
    if (path === "/api/register") {
      return await handleRegister(req, res);
    }
    const mcpMatch = path.match(/^\/(?:api\/)?mcp\/(.+)\/?$/) || (path === "/api/mcp" || path === "/mcp" ? [null, req.headers["x-relay-key"] || ""] : null);
    if (mcpMatch) {
      if (!["POST", "GET", "DELETE"].includes(req.method)) {
        return sendJson(res, 405, {
          jsonrpc: "2.0", id: null,
          error: { code: -32600, message: "Method not allowed. MCP endpoint accepts POST, GET, DELETE, or OPTIONS." },
        });
      }
      return await handleMcp(req, res, mcpMatch[1]);
    }
    if (path === "/") {
      res.writeHead(200, { "Content-Type": "text/plain" });
      return res.end("Rustudio MCP Relay (Railway) — OK. POST /api/register, proxy at /api/mcp/<key>.\n");
    }
    return sendJson(res, 404, { ok: false, error: "Not found." });
  } catch (err) {
    if (!res.headersSent) {
      sendJson(res, 500, { ok: false, error: err instanceof Error ? err.message : "Internal error." });
    } else {
      res.end();
    }
  }
});

server.listen(PORT, "0.0.0.0", () => {
  console.log(`[rustudio-mcp-relay] listening on 0.0.0.0:${PORT}`);
});

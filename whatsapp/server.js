// Wueh! WhatsApp notification sender (Baileys).
//
// Adapted from the Baileys WhatsApp bot in /home/spidey/projects/faceswap
// (wa-stickify), but here messages go to individual users rather than groups.
// The process keeps a linked WhatsApp Web session and exposes a local-only
// HTTP send endpoint for the Python notification cron.
//
// Env:
//   WA_NOTIFY_HOST       bind host (default 127.0.0.1)
//   WA_NOTIFY_PORT       bind port (default 3010)
//   WA_SESSION           auth session name (default wueh-notify)
//   WA_AUTH_ROOT         auth directory root (default ../data/whatsapp_auth)
//   WHATSAPP_SEND_TOKEN  optional shared bearer token for POST /send
//   WA_QR_FILE           optional file path for the current pairing QR (ASCII)
"use strict";

const fs = require("fs");
const http = require("http");
const path = require("path");
const pino = require("pino");
const qrcode = require("qrcode-terminal");
const {
  default: makeWASocket,
  useMultiFileAuthState,
  fetchLatestBaileysVersion,
  DisconnectReason,
} = require("@whiskeysockets/baileys");

const HOST = process.env.WA_NOTIFY_HOST || "127.0.0.1";
const PORT = parseInt(process.env.WA_NOTIFY_PORT || "3010", 10) || 3010;
const SESSION = process.env.WA_SESSION || "wueh-notify";
const AUTH_ROOT =
  process.env.WA_AUTH_ROOT || path.join(__dirname, "..", "data", "whatsapp_auth");
const AUTH_DIR = path.join(AUTH_ROOT, SESSION);
const TOKEN = process.env.WHATSAPP_SEND_TOKEN || "";
const QR_FILE =
  process.env.WA_QR_FILE || path.join(__dirname, "..", "data", "whatsapp_qr.txt");

let sock = null;
let connected = false;
let me = null;
let lastQr = null;
let lastQrAscii = "";
let lastQrAt = 0;
let lastError = "";
let starting = false;
let stopped = false;
let reconnectTimer = null;
let qrRefreshTimer = null;
let reconnectAttempts = 0;

function log(...args) {
  console.log(new Date().toISOString(), ...args);
}

function writeQrFile(ascii) {
  if (!QR_FILE) return;
  try {
    fs.mkdirSync(path.dirname(QR_FILE), { recursive: true });
    fs.writeFileSync(QR_FILE, (ascii || "") + "\n", "utf8");
  } catch (e) {
    log("[whatsapp] could not write QR file:", (e && e.message) || e);
  }
}

function clearQrFile() {
  if (!QR_FILE) return;
  try {
    fs.unlinkSync(QR_FILE);
  } catch (_) {}
}

function scheduleReconnect(reason) {
  if (stopped || reconnectTimer) return;
  const delay = Math.min(30000, 3000 + reconnectAttempts * 2000);
  reconnectAttempts += 1;
  log(
    "[whatsapp] reconnecting in",
    Math.ceil(delay / 1000),
    "s",
    reason ? `(${reason})` : ""
  );
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connect();
  }, delay);
}

async function connect() {
  if (starting || stopped) return;
  starting = true;
  try {
    fs.mkdirSync(AUTH_DIR, { recursive: true });
    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
    const { version } = await fetchLatestBaileysVersion();
    const s = makeWASocket({
      version,
      auth: state,
      logger: pino({ level: "silent" }),
      browser: ["Wueh", "Chrome", "1.0"],
      printQRInTerminal: false,
    });
    sock = s;
    connected = false;
    s.ev.on("creds.update", saveCreds);
    s.ev.on("connection.update", ({ connection, lastDisconnect, qr }) => {
      if (qr) {
        lastQr = qr;
        lastQrAt = Date.now();
        lastError = "";
        qrcode.generate(qr, { small: true }, (ascii) => {
          lastQrAscii = ascii || "";
          writeQrFile(lastQrAscii);
          log(
            "[whatsapp] Scan this QR with WhatsApp > Linked devices:\n" +
              lastQrAscii
          );
        });
        // Baileys does not always emit a replacement QR once the first code
        // times out; refresh the socket so /qr and logs always show a live code.
        if (qrRefreshTimer) clearTimeout(qrRefreshTimer);
        qrRefreshTimer = setTimeout(() => {
          if (connected || stopped) return;
          log("[whatsapp] QR expired — reconnecting for a fresh code");
          try {
            if (sock && typeof sock.end === "function") {
              sock.end(new Error("qr refresh"));
            }
          } catch (_) {}
          scheduleReconnect("qr refresh");
        }, 30000);
      }
      if (connection === "open") {
        if (qrRefreshTimer) {
          clearTimeout(qrRefreshTimer);
          qrRefreshTimer = null;
        }
        connected = true;
        me = s.user || null;
        lastQr = null;
        lastQrAscii = "";
        lastError = "";
        reconnectAttempts = 0;
        clearQrFile();
        log("[whatsapp] connected as", (me && me.id) || "unknown");
      }
      if (connection === "close") {
        if (qrRefreshTimer) {
          clearTimeout(qrRefreshTimer);
          qrRefreshTimer = null;
        }
        connected = false;
        const code =
          lastDisconnect &&
          lastDisconnect.error &&
          lastDisconnect.error.output &&
          lastDisconnect.error.output.statusCode;
        const message =
          (lastDisconnect && lastDisconnect.error && lastDisconnect.error.message) ||
          "";
        lastError = message || `connection closed (${code || "unknown"})`;
        if (code === DisconnectReason.loggedOut) {
          log(
            "[whatsapp] logged out — remove",
            AUTH_DIR,
            "and rescan the QR to relink this sender."
          );
        } else {
          log("[whatsapp] connection closed", code || "", message);
          scheduleReconnect(code || message);
        }
      }
    });
  } catch (e) {
    lastError = String((e && e.message) || e);
    log("[whatsapp] connect error:", lastError);
    scheduleReconnect(lastError);
  } finally {
    starting = false;
  }
}

function normalizeRecipient(phone) {
  let digits = String(phone || "").replace(/\D/g, "");
  if (!digits) throw new Error("missing recipient phone number");
  if (digits.startsWith("0") && digits.length >= 10) {
    digits = "254" + digits.slice(1);
  }
  if (digits.length < 9 || digits.length > 15) {
    throw new Error("invalid recipient phone number");
  }
  return digits + "@s.whatsapp.net";
}

async function sendText(phone, text) {
  if (!connected || !sock) {
    const err = new Error("WhatsApp sender is not connected; scan the QR first");
    err.statusCode = 503;
    throw err;
  }
  const body = String(text == null ? "" : text).trim();
  if (!body) {
    const err = new Error("message text is required");
    err.statusCode = 400;
    throw err;
  }
  const jid = normalizeRecipient(phone);
  const result = await sock.sendMessage(jid, { text: body });
  return {
    id: (result && result.key && result.key.id) || "",
    to: jid,
  };
}

function json(res, status, payload) {
  const data = JSON.stringify(payload);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(data),
    "Cache-Control": "no-store",
  });
  res.end(data);
}

function readJson(req, maxBytes = 128 * 1024) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on("data", (chunk) => {
      size += chunk.length;
      if (size > maxBytes) {
        reject(new Error("request body too large"));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      try {
        const raw = Buffer.concat(chunks).toString("utf8").trim();
        resolve(raw ? JSON.parse(raw) : {});
      } catch (_) {
        reject(new Error("invalid JSON body"));
      }
    });
    req.on("error", reject);
  });
}

function authorized(req) {
  if (!TOKEN) return true;
  const header = req.headers.authorization || "";
  return header === `Bearer ${TOKEN}`;
}

const server = http.createServer(async (req, res) => {
  let pathname = "/";
  try {
    pathname = new URL(req.url, `http://${HOST}:${PORT}`).pathname;
  } catch (_) {}

  if (req.method === "GET" && pathname === "/health") {
    return json(res, 200, {
      ok: true,
      connected,
      me: (me && me.id) || null,
      needs_qr: !connected && !!lastQr,
      qr_updated_at: lastQrAt ? new Date(lastQrAt).toISOString() : null,
      session: SESSION,
      error: lastError,
    });
  }

  if (req.method === "GET" && pathname === "/qr") {
    if (!lastQrAscii) {
      res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("QR not available (already connected or not requested yet)\n");
      return;
    }
    res.writeHead(200, {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
    });
    res.end(lastQrAscii + "\n");
    return;
  }

  if (req.method === "POST" && pathname === "/send") {
    if (!authorized(req)) return json(res, 401, { ok: false, error: "unauthorized" });
    let body;
    try {
      body = await readJson(req);
    } catch (e) {
      return json(res, 400, { ok: false, error: (e && e.message) || "bad request" });
    }
    const to = body.to || body.phone || "";
    const text = body.text || body.message || "";
    try {
      const result = await sendText(to, text);
      return json(res, 200, { ok: true, id: result.id, to: result.to });
    } catch (e) {
      const status = e && e.statusCode ? e.statusCode : 500;
      return json(res, status, { ok: false, error: (e && e.message) || "send failed" });
    }
  }

  return json(res, 404, { ok: false, error: "not found" });
});

server.listen(PORT, HOST, () => {
  log(`[whatsapp] listening on http://${HOST}:${PORT} (session=${SESSION})`);
  connect();
});

function shutdown(signal) {
  log("[whatsapp] stopping:", signal);
  stopped = true;
  if (reconnectTimer) clearTimeout(reconnectTimer);
  if (qrRefreshTimer) clearTimeout(qrRefreshTimer);
  try {
    server.close();
  } catch (_) {}
  try {
    if (sock && typeof sock.end === "function") sock.end(new Error("shutdown"));
  } catch (_) {}
  process.exit(0);
}

process.on("SIGINT", () => shutdown("SIGINT"));
process.on("SIGTERM", () => shutdown("SIGTERM"));

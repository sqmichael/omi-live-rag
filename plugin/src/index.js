/**
 * Omi Live RAG Plugin for OpenClaw
 *
 * Registers an HTTP route to receive Omi real-time transcript webhooks.
 * On each webhook:
 *   1. Extract segment texts
 *   2. POST to local Python RAG sidecar
 *   3. If match found, send silent Telegram message
 */

const SIDECAR_URL = process.env.OMI_SIDECAR_URL || "http://127.0.0.1:8042";
const TELEGRAM_CHAT_ID = process.env.OMI_TELEGRAM_CHAT_ID || "";
const TELEGRAM_BOT_TOKEN = process.env.OMI_TELEGRAM_BOT_TOKEN || "";
const WEBHOOK_PATH = "/omi/transcript";

/**
 * Send a silent Telegram message via Bot API directly.
 */
async function sendTelegramDirect(chatId, text, botToken) {
  const resp = await fetch(`https://api.telegram.org/bot${botToken}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: chatId,
      text: text,
      disable_notification: true,
    }),
    signal: AbortSignal.timeout(5000),
  });
  if (!resp.ok) {
    const body = await resp.text();
    throw new Error(`Telegram API ${resp.status}: ${body}`);
  }
  return resp.json();
}

export default function register(api) {
  const { logger } = api;

  logger.info(`[omi-rag] Registering webhook at ${WEBHOOK_PATH}`);

  if (!TELEGRAM_CHAT_ID || !TELEGRAM_BOT_TOKEN) {
    logger.warn("[omi-rag] OMI_TELEGRAM_CHAT_ID or OMI_TELEGRAM_BOT_TOKEN not set — messages will not be delivered");
  }

  api.registerHttpRoute({
    path: WEBHOOK_PATH,
    auth: "plugin", // we handle auth ourselves (Omi doesn't use OpenClaw tokens)
    match: "exact",
    handler: async (req, res) => {
      // Only accept POST
      if (req.method !== "POST") {
        res.writeHead(405, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ error: "Method not allowed" }));
        return true;
      }

      const t0 = Date.now();

      try {
        // Read body
        const body = await readBody(req);
        const payload = JSON.parse(body);

        // Extract text from Omi segments
        const segments = payload.segments || [];
        if (segments.length === 0) {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", skipped: "no_segments" }));
          return true;
        }

        const text = segments.map((s) => s.text).filter(Boolean).join(" ");
        if (!text.trim()) {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", skipped: "empty_text" }));
          return true;
        }

        logger.info(`[omi-rag] Received ${segments.length} segments, ${text.length} chars`);

        // Call sidecar
        const sidecarResult = await callSidecar(text);

        if (sidecarResult && sidecarResult.match) {
          // Send silent Telegram message
          if (TELEGRAM_CHAT_ID && TELEGRAM_BOT_TOKEN) {
            try {
              await sendTelegramDirect(TELEGRAM_CHAT_ID, sidecarResult.match, TELEGRAM_BOT_TOKEN);
              logger.info(
                `[omi-rag] Sent match (score=${sidecarResult.score}) in ${Date.now() - t0}ms`
              );
            } catch (tgErr) {
              logger.error(`[omi-rag] Telegram send failed: ${tgErr.message}`);
            }
          }
        } else {
          logger.info(`[omi-rag] No match (${Date.now() - t0}ms)`);
        }

        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            status: "ok",
            match: sidecarResult?.match || null,
            e2e_ms: Date.now() - t0,
          })
        );
      } catch (err) {
        logger.error(`[omi-rag] Webhook error: ${err.message}`);
        res.writeHead(200, { "Content-Type": "application/json" }); // 200 to Omi so it doesn't retry
        res.end(JSON.stringify({ status: "error", error: err.message }));
      }

      return true;
    },
  });

  logger.info("[omi-rag] Plugin registered");
}

/**
 * Call the Python RAG sidecar /match endpoint.
 */
async function callSidecar(text) {
  const url = `${SIDECAR_URL}/match`;
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, top_k: 1 }),
    signal: AbortSignal.timeout(5000),
  });

  if (!resp.ok) {
    throw new Error(`Sidecar returned ${resp.status}`);
  }

  return resp.json();
}

/**
 * Read the full request body as a string.
 */
const MAX_BODY_BYTES = 1024 * 256; // 256KB — Omi segments are small

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on("data", (chunk) => {
      total += chunk.length;
      if (total > MAX_BODY_BYTES) {
        req.destroy();
        reject(new Error(`Body exceeds ${MAX_BODY_BYTES} bytes`));
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => resolve(Buffer.concat(chunks).toString("utf-8")));
    req.on("error", reject);
  });
}

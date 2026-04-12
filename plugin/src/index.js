/**
 * Omi Live RAG Plugin for OpenClaw
 *
 * Dumb-pipe forwarder. Each Omi webhook is exploded into per-segment POSTs
 * against the sidecar's /segment endpoint. The sidecar owns all trigger
 * detection, listening windows, distillation, matching, and Telegram
 * delivery. This plugin does not call /match, does not hold any state,
 * and does not send Telegram messages.
 *
 * See docs/planning/build-plan.md §Session 1 and US-003 in
 * docs/planning/backlog-triggers.md for the architecture split.
 */

const SIDECAR_URL = process.env.OMI_SIDECAR_URL || "http://127.0.0.1:8042";
const WEBHOOK_PATH = "/omi/transcript";
const SEGMENT_FORWARD_TIMEOUT_MS = 3000;

export default function register(api) {
  const { logger } = api;

  logger.info(`[omi-rag] Registering webhook at ${WEBHOOK_PATH}`);
  logger.info(`[omi-rag] Forwarding segments to ${SIDECAR_URL}/segment`);

  api.registerHttpRoute({
    path: WEBHOOK_PATH,
    auth: "plugin", // we handle auth ourselves (Omi doesn't use OpenClaw tokens)
    match: "exact",
    handler: async (req, res) => {
      if (req.method !== "POST") {
        res.writeHead(405, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ error: "Method not allowed" }));
        return true;
      }

      const t0 = Date.now();

      try {
        const body = await readBody(req);
        const payload = JSON.parse(body);

        const segments = payload.segments || [];
        if (segments.length === 0) {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ status: "ok", skipped: "no_segments" }));
          return true;
        }

        // Forward each segment individually so the sidecar rolling buffer
        // sees per-segment granularity (with speaker + is_user flags intact).
        // We do NOT batch-join the text here — diarization happens sidecar-side.
        let forwarded = 0;
        let failed = 0;
        for (const seg of segments) {
          if (!seg || typeof seg.text !== "string" || !seg.text.trim()) continue;
          try {
            const resp = await fetch(`${SIDECAR_URL}/segment`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                timestamp: typeof seg.start === "number" ? seg.start : null,
                text: seg.text,
                is_user: seg.is_user === true,
                speaker: typeof seg.speaker === "string" ? seg.speaker : null,
              }),
              signal: AbortSignal.timeout(SEGMENT_FORWARD_TIMEOUT_MS),
            });
            if (resp.ok) {
              forwarded++;
            } else {
              failed++;
              logger.warn(`[omi-rag] Sidecar /segment returned ${resp.status}`);
            }
          } catch (segErr) {
            // Keep forwarding remaining segments — don't let one sidecar hiccup
            // drop the whole batch.
            failed++;
            logger.error(`[omi-rag] Sidecar /segment failed: ${segErr.message}`);
          }
        }

        logger.info(
          `[omi-rag] Forwarded ${forwarded}/${segments.length} segments (${failed} failed) in ${Date.now() - t0}ms`
        );

        // Always 200 to Omi so it doesn't retry the webhook. Sidecar failures
        // are the sidecar's problem to surface in its own logs.
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            status: "ok",
            forwarded,
            failed,
            total: segments.length,
            e2e_ms: Date.now() - t0,
          })
        );
      } catch (err) {
        logger.error(`[omi-rag] Webhook error: ${err.message}`);
        // Even on parse/body errors, respond 200 so Omi does not retry with
        // the same bad payload. The sidecar is unaffected.
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "error", error: err.message }));
      }

      return true;
    },
  });

  logger.info("[omi-rag] Plugin registered (dumb-pipe forwarder, no Telegram, no /match)");
}

/**
 * Read the full request body as a string. Caps at 256KB — Omi segments are
 * small, but the safety net keeps a pathological client from eating memory.
 */
const MAX_BODY_BYTES = 1024 * 256;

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

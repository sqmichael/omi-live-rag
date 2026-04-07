# Omi Live RAG — Setup Guide

Last updated: 2026-04-06

## Prerequisites

- Home server with NVIDIA GPU (5090) and CUDA
- OpenClaw running via systemd (`openclaw-gateway.service`)
- Tailscale with Funnel enabled
- Omi device paired with Omi mobile app
- Python 3.11+

## 1. Python Sidecar Setup

```bash
cd ~/omi-live-rag/sidecar

# Create venv and install deps
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# If faiss-gpu fails, try faiss-cpu:
# pip install faiss-cpu
```

## 2. Build the FAISS Index

```bash
cd ~/omi-live-rag/sidecar
source .venv/bin/activate
python indexer.py
```

This embeds ~357 sq-co markdown docs + 297 reference hub entries. Takes 1-3 minutes on a 5090.

Verify:
```bash
ls -la ~/omi-live-rag/data/
# Should see faiss.index and metadata.json
```

## 3. Start the Sidecar

```bash
# Test manually first:
cd ~/omi-live-rag/sidecar
source .venv/bin/activate
uvicorn main:app --host 127.0.0.1 --port 8042

# Verify:
curl http://localhost:8042/health
# Should return: {"status":"ready","index_size":...,"device":"cuda",...}

# Test a match:
curl -X POST http://localhost:8042/match \
  -H "Content-Type: application/json" \
  -d '{"text": "residency program in singapore"}'
```

### Install as systemd service:

```bash
cp ~/omi-live-rag/sidecar/omi-rag-sidecar.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable omi-rag-sidecar
systemctl --user start omi-rag-sidecar
systemctl --user status omi-rag-sidecar
```

## 4. Install OpenClaw Plugin

```bash
# Symlink plugin into OpenClaw extensions
ln -s ~/omi-live-rag/plugin ~/.openclaw/extensions/omi-live-rag
```

Add to `~/.openclaw/openclaw.json` under `plugins`:

```json
{
  "plugins": {
    "allow": ["telegram", "whatsapp", "omi-live-rag"],
    "load": {
      "paths": [
        "/home/michael/.openclaw/extensions/openclaw-mcp-plugin",
        "/home/michael/.openclaw/extensions/omi-live-rag"
      ]
    }
  }
}
```

Set environment variables in `openclaw.json` under `env`:

```json
{
  "env": {
    "OMI_TELEGRAM_CHAT_ID": "<your-telegram-chat-id>",
    "OMI_SIDECAR_URL": "http://127.0.0.1:8042"
  }
}
```

Restart OpenClaw:
```bash
systemctl --user restart openclaw-gateway
```

## 5. Expose Webhook via Tailscale Funnel

```bash
# Funnel exposes a specific port publicly
# OpenClaw's HTTP server port needs to be funneled
tailscale funnel 443
```

Your webhook URL will be: `https://<your-tailscale-hostname>/omi/transcript`

## 6. Configure Omi

1. Open Omi app on your phone
2. Go to **Settings > Developer Mode**
3. Enable **Real-time Transcript Webhook**
4. Set webhook URL: `https://<your-tailscale-hostname>/omi/transcript`
5. Save

## 7. Verify End-to-End

1. Start speaking near your Omi device
2. Check OpenClaw logs: `journalctl --user -u openclaw-gateway -f`
3. Check sidecar logs: `journalctl --user -u omi-rag-sidecar -f`
4. Check Telegram — silent messages should appear

## Latency Check

```bash
# View latency log
tail -f ~/omi-live-rag/logs/latency.jsonl | python3 -m json.tool
```

## Troubleshooting

| Symptom | Check |
|---------|-------|
| No webhooks arriving | Tailscale Funnel status, Omi webhook URL correct? |
| Sidecar 503 | Is FAISS index built? Check `~/omi-live-rag/data/` |
| No Telegram messages | `OMI_TELEGRAM_CHAT_ID` set? OpenClaw Telegram bot running? |
| High latency | Check `latency.jsonl` — is embed_ms high? GPU loaded? |
| GPU not detected | `nvidia-smi` works? CUDA toolkit installed? Try `faiss-cpu` |

#!/bin/bash
# Check all services are running
# Usage: ./scripts/health.sh

echo "=== Omi Live RAG Health ==="

# Sidecar
echo -n "Sidecar:    "
ssh media-server-ubuntu 'curl -s http://127.0.0.1:8042/health 2>/dev/null' | python3 -c "
import sys,json
try:
    d=json.loads(sys.stdin.read())
    print(f\"{d['status']} | {d.get('device','?')} | {d.get('index_size',0)} vectors\")
except:
    print('DOWN')
"

# OpenClaw
echo -n "OpenClaw:   "
ssh media-server-ubuntu 'pgrep -af openclaw-gateway | grep -v grep > /dev/null && echo "running" || echo "DOWN"'

# Cloudflared
echo -n "Tunnel:     "
ssh media-server-ubuntu 'pgrep -f cloudflared > /dev/null && echo "running" || echo "DOWN"'
echo -n "URL:        "
ssh media-server-ubuntu 'grep -o "https://.*trycloudflare.com" /tmp/cloudflared.log 2>/dev/null | tail -1 || echo "unknown"'

# Telegram test
echo -n "Telegram:   "
curl -s "https://api.telegram.org/bot8528011193:AAGbe7KwDDIFiRI4E8Alez7ZnHv_5sW_0m8/getMe" | python3 -c "
import sys,json
d=json.loads(sys.stdin.read())
print(f\"@{d['result']['username']}\" if d.get('ok') else 'ERROR')
"

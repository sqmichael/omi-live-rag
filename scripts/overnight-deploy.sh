#!/bin/bash
# Overnight deploy script — runs on media-server after people index build completes
# Queues: wait for index → install deps → copy credentials → sync code → restart sidecar → test
set -e

LOG="/tmp/overnight-deploy.log"
exec > >(tee -a "$LOG") 2>&1
echo "=== Overnight deploy started at $(date) ==="

# Step 1: Wait for people index to finish
echo "Waiting for people index build to finish..."
while kill -0 $(cat /tmp/people-index-pid 2>/dev/null) 2>/dev/null; do
    sleep 30
    tail -1 /tmp/people-index.log 2>/dev/null
done
echo "People index build finished."

# Verify index was created
if [ ! -f ~/omi-live-rag/data/faiss_people.index ]; then
    echo "ERROR: faiss_people.index not found. Check /tmp/people-index.log"
    exit 1
fi
echo "People index verified: $(python3 -c "import faiss; idx=faiss.read_index('$HOME/omi-live-rag/data/faiss_people.index'); print(f'{idx.ntotal} vectors')")"

# Step 2: Install pymilvus if not already installed
echo "Installing pymilvus..."
cd ~/omi-live-rag/sidecar
source .venv/bin/activate
pip install pymilvus 2>&1 | tail -3

# Step 3: Restart sidecar with new code
echo "Restarting sidecar..."
systemctl --user restart omi-rag-sidecar
sleep 8

# Step 4: Health check
echo "Health check..."
HEALTH=$(curl -s http://127.0.0.1:8042/health)
echo "$HEALTH" | python3 -m json.tool

# Step 5: Test queries
echo "=== Test queries ==="

echo "--- Document query ---"
curl -s -X POST http://127.0.0.1:8042/match -H "Content-Type: application/json" \
  -d '{"text": "how should we price the residency rooms", "top_k": 1}' | python3 -m json.tool

echo "--- People query ---"
curl -s -X POST http://127.0.0.1:8042/match -H "Content-Type: application/json" \
  -d '{"text": "looking for someone who can build AI chatbots", "top_k": 3}' | python3 -m json.tool

echo "--- People query 2 ---"
curl -s -X POST http://127.0.0.1:8042/match -H "Content-Type: application/json" \
  -d '{"text": "who invests in deep tech startups", "top_k": 3}' | python3 -m json.tool

echo "=== Overnight deploy completed at $(date) ==="

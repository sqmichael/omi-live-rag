#!/bin/bash
# Watch live matches as they come in
# Usage: ./scripts/tail-live.sh

echo "Watching Omi Live RAG matches..."
echo "---"
ssh media-server-ubuntu 'tail -f ~/omi-live-rag/logs/latency.jsonl' | python3 -c "
import sys, json
for line in sys.stdin:
    try:
        d = json.loads(line.strip())
        score = d.get('match_score', 0)
        ms = d.get('total_sidecar_ms', 0)
        src = d.get('match_source', '?').split('/')[-1]
        q = d.get('query_preview', '')
        icon = '✓' if score > 0.5 else '·'
        print(f'{icon} [{score:.2f}] {ms:6.1f}ms | {q[:50]}')
        print(f'  → {src}')
    except:
        pass
"

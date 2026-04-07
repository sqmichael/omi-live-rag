#!/bin/bash
# Quick stats on latency and match quality
# Usage: ./scripts/stats.sh

echo "=== Omi Live RAG Stats ==="
ssh media-server-ubuntu 'cat ~/omi-live-rag/logs/latency.jsonl 2>/dev/null' | python3 -c "
import sys, json

entries = []
for line in sys.stdin:
    try:
        entries.append(json.loads(line.strip()))
    except:
        pass

if not entries:
    print('No data yet.')
    sys.exit()

scores = [e['match_score'] for e in entries]
latencies = [e['total_sidecar_ms'] for e in entries]
sources = {}
for e in entries:
    src = e.get('match_source', 'unknown').split('/')[0]
    sources[src] = sources.get(src, 0) + 1

print(f'Total requests:    {len(entries)}')
print(f'Score  avg/min/max: {sum(scores)/len(scores):.3f} / {min(scores):.3f} / {max(scores):.3f}')
print(f'Latency avg/p95:   {sum(latencies)/len(latencies):.1f}ms / {sorted(latencies)[int(len(latencies)*0.95)]:.1f}ms')
print(f'Above threshold:   {sum(1 for s in scores if s >= 0.5)}/{len(scores)}')
print()
print('Sources:')
for src, count in sorted(sources.items(), key=lambda x: -x[1]):
    print(f'  {src}: {count}')
"

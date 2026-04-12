#!/bin/bash
# Send a test query through the full pipeline
# Usage: ./scripts/test-query.sh "your test phrase here"

TEXT="${1:-builders village residency program}"

echo "Query: $TEXT"
echo "---"
ssh media-server-ubuntu "curl -s -X POST http://127.0.0.1:8042/match -H 'Content-Type: application/json' -d '{\"text\": \"$TEXT\"}'" | python3 -c "
import sys,json
d=json.loads(sys.stdin.read())
if d.get('match'):
    print(f\"Match:   {d['match']}\")
    print(f\"Source:  {d.get('source','?')}\")
    print(f\"Score:   {d.get('score','?')}\")
    print(f\"Latency: {d.get('latency_ms','?')}ms\")
else:
    print('No match (below threshold)')
    print(f\"Latency: {d.get('latency_ms','?')}ms\")
"

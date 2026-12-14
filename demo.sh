#!/usr/bin/env bash
# Exercise the deployed API from a terminal.
# Usage: ./scripts/demo.sh https://abc123.execute-api.us-east-1.amazonaws.com you@example.com
set -euo pipefail

APP_URL="${1:?Pass the AppUrl output from sam deploy}"
TO="${2:-test@example.com}"
APP_URL="${APP_URL%/}"

SEND_AT=$(python3 -c "from datetime import datetime,timedelta,timezone;print((datetime.now(timezone.utc)+timedelta(minutes=2)).strftime('%Y-%m-%dT%H:%M:%SZ'))")

echo "== Health"
curl -s "$APP_URL/health"; echo

echo "== Schedule an email for $SEND_AT"
CREATED=$(curl -s -X POST "$APP_URL/emails" -H "Content-Type: application/json" \
  -d "{\"to\":\"$TO\",\"subject\":\"Demo from AWS\",\"body\":\"Sent by EventBridge Scheduler + Lambda\",\"sendAt\":\"$SEND_AT\"}")
echo "$CREATED"
ID=$(echo "$CREATED" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")

echo "== Waiting for it to be sent (about 2 minutes)"
for _ in $(seq 1 20); do
  STATUS=$(curl -s "$APP_URL/emails/$ID" | python3 -c "import sys,json;print(json.load(sys.stdin)['status'])")
  echo "$(date +%H:%M:%S)  $STATUS"
  [ "$STATUS" = "SENT" ] || [ "$STATUS" = "FAILED" ] && break
  sleep 10
done

curl -s "$APP_URL/emails/$ID"; echo

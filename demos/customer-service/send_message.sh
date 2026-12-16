#!/usr/bin/env bash
# Sends a customer message to the demo's webhook and prints the run's link.
#   ./send_message.sh damaged-gripper          # a message of data/messages.json, by key
#   ./send_message.sh --list
#   ./send_message.sh custom me@example.com "Subject" "Message text"
set -euo pipefail
cd "$(dirname "$0")"
if [[ "${1:-}" == "--list" ]]; then
  python3 -c 'import json; [print(m["key"].ljust(18), m["from"].ljust(38), m["subject"]) for m in json.load(open("data/messages.json"))]'
  exit
fi
[[ -f flowforge/.webhook ]] || { echo "no flowforge/.webhook: run flowforge/setup_flowforge.py first" >&2; exit 1; }
if [[ "${1:-}" == "custom" ]]; then
  body=$(python3 -c 'import json,sys; print(json.dumps({"from": sys.argv[1], "subject": sys.argv[2], "message": sys.argv[3]}))' "$2" "$3" "$4")
else
  body=$(python3 -c 'import json,sys
m = next((m for m in json.load(open("data/messages.json")) if m["key"] == sys.argv[1]), None)
if m is None: sys.exit(f"no message {sys.argv[1]!r}: see --list")
print(json.dumps({k: m[k] for k in ("from", "subject", "message")}))' "${1:?give a message key, see --list}")
fi
curl -sS --fail-with-body -X POST "$(cat flowforge/.webhook)" -H 'Content-Type: application/json' -d "$body" |
  python3 -c 'import json,sys; r=json.load(sys.stdin); print("run", r.get("run_id") or r, "started: see Flowforge (Runs); approvals arrive in the bell")'

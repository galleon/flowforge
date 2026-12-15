#!/usr/bin/env sh
# Sends an invoice to the demo workflow's webhook and prints the run's outcome.
#   ./send_invoice.sh invoices/invoice-acme-INV-2026-1187.pdf [webhook-url]
# The webhook URL defaults to flowforge/.webhook (written by flowforge/setup_flowforge.py).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
file=${1:?usage: send_invoice.sh <invoice.pdf> [webhook-url]}
url=${2:-$(cat "$here/flowforge/.webhook" 2>/dev/null || true)}
[ -n "$url" ] || { echo "no webhook URL: run flowforge/setup_flowforge.py first, or pass it" >&2; exit 1; }
case "$file" in /*) ;; *) [ -f "$file" ] || file="$here/$file" ;; esac
echo "sending $(basename "$file") ..." >&2
curl -sS --fail-with-body -X POST "$url?wait=300" -F "invoice=@$file;type=application/pdf" |
  python3 -c '
import json, sys
r = json.load(sys.stdin)
out = r.get("outputs") or {}
print("run %s: %s" % (r["run_id"], r["status"]))
if r.get("error"):
    print("error:", r["error"].get("message"))
for k in ("outcome", "vendor", "invoice_number", "total", "currency", "bill_id", "bill_url"):
    if out.get(k) is not None:
        print(f"  {k}: {out[k]}")
if out.get("alert"):
    print("\n--- alert for Finance ---\n" + out["alert"])
'

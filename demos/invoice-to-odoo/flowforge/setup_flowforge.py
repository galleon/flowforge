#!/usr/bin/env python3
"""Sets up the invoice demo in Flowforge: services, Odoo tools (MCP), workflow, instance, webhook.

    python3 setup_flowforge.py --mcp-url http://<laptop>:8070/mcp
        [--api http://localhost:8000] [--email admin@… --password …] [--mcp-token …] [--chat-model gemma4]

Defaults come from Flowforge's .env (admin sign-in) and ../odoo/.env (MCP token) when they are
next to this demo. Safe to run again: it reuses what exists, points the Odoo tools at the given
MCP URL, publishes a new workflow version only when the graph changed, and makes a new webhook
URL (the previous one stops working) unless --keep-webhook is given.

The workflow (invoice-to-odoo):

    read ─▶ vendor ─┬─▶ dup ─▶ bill ─▶ note     happy path: approved supplier, not booked yet:
    (extract) (search │  (same    (create   (chatter  a draft vendor bill with its lines
             approved)│   ref?)   account   note)    (a re-sent invoice is not booked twice)
                      │           .move)
                      └─▶ known ─▶ alert           exception: an LLM drafts an alert for Finance
                          (search any) (llm)

Standard library only.
"""
import argparse
import json
import pathlib
import sys
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
DEMO = HERE.parent
REPO = DEMO.parent.parent
WORKFLOW = "invoice-to-odoo"
INSTANCE = "demo"
ODOO_TOOLS = ["search_records", "create_record", "post_message"]


def read_env(path: pathlib.Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.split(" #")[0].strip().strip("'\"")
    return env


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/") + "/api"
        self.token = None

    def __call__(self, method: str, path: str, body=None, ok=(200, 201, 204)):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        except urllib.error.URLError as e:
            sys.exit(f"cannot reach Flowforge at {self.base}: {e.reason}")
        if status not in ok:
            sys.exit(f"{method} {path}: HTTP {status}: {raw.decode(errors='replace')[:800]}")
        return json.loads(raw) if raw else None


def graph(ids: dict, schema: dict, chat_model: str) -> dict:
    data = "nodes.read.outputs.data"
    found = "nodes.vendor.outputs.total > `0`"
    return {
        "params_schema": {
            "type": "object",
            "properties": {"invoice": {"type": "object", "format": "artifact", "title": "Invoice",
                                       "description": "The supplier invoice (PDF, image or Office file)"}},
            "required": ["invoice"],
        },
        "nodes": [
            {"id": "read", "service_id": ids["extract"], "position": {"x": 0, "y": 150},
             "inputs": {"file": "params.invoice"},
             "config": {"chat_model": chat_model, "output_schema": schema, "retries": 2, "max_tokens": 6000}},
            {"id": "vendor", "service_id": ids["odoo.search_records"], "position": {"x": 300, "y": 150},
             "inputs": {
                 "model": "'res.partner'",
                 "domain": f"[['category_id.name', '=', 'Approved Supplier'], '|', "
                           f"['vat', '=', {data}.vendor.vat || 'none'], ['name', 'ilike', {data}.vendor.name]]",
                 "fields": "['name', 'vat', 'email']",
                 "limit": "`1`"}},
            {"id": "dup", "service_id": ids["odoo.search_records"], "position": {"x": 620, "y": 0}, "when": found,
             "inputs": {
                 "model": "'account.move'",
                 "domain": "[['move_type', '=', 'in_invoice'], ['state', '!=', 'cancel'], "
                           f"['partner_id', '=', nodes.vendor.outputs.records[0].id], ['ref', '=', {data}.invoice_number]]",
                 "fields": "['name', 'state', 'amount_total']",
                 "limit": "`1`"}},
            {"id": "bill", "service_id": ids["odoo.create_record"], "position": {"x": 940, "y": 0},
             "when": "nodes.dup.outputs.total == `0`",
             "retries": 0,
             "inputs": {
                 "model": "'account.move'",
                 "values": "{move_type: 'in_invoice', partner_id: nodes.vendor.outputs.records[0].id, "
                           f"ref: {data}.invoice_number, invoice_date: {data}.invoice_date, "
                           f"invoice_date_due: {data}.due_date || {data}.invoice_date, "
                           f"invoice_origin: {data}.purchase_order || '', "
                           f"invoice_line_ids: {data}.lines[*].[`0`, `0`, "
                           "{name: join(' ', [product_code || '', description]), quantity: quantity, "
                           "price_unit: unit_price}]}"}},
            {"id": "note", "service_id": ids["odoo.post_message"], "position": {"x": 1260, "y": 0},
             "inputs": {"model": "'account.move'", "record_id": "nodes.bill.outputs.record.id"},
             "templates": {"body": "Draft created by Flowforge from the supplier's invoice: "
                                   "{{ nodes.read.outputs.data.vendor.name }}, invoice "
                                   "{{ nodes.read.outputs.data.invoice_number }}, "
                                   "{{ nodes.read.outputs.data.lines | length }} line(s), total "
                                   "{{ nodes.read.outputs.data.total }} {{ nodes.read.outputs.data.currency }} "
                                   "incl. VAT as printed. Check the amounts, then confirm."}},
            {"id": "known", "service_id": ids["odoo.search_records"], "position": {"x": 620, "y": 330},
             "when": f"!({found})",
             "inputs": {
                 "model": "'res.partner'",
                 "domain": f"['|', ['vat', '=', {data}.vendor.vat || 'none'], ['name', 'ilike', {data}.vendor.name]]",
                 "fields": "['name', 'vat', 'email', 'category_id']",
                 "limit": "`3`"}},
            {"id": "alert", "service_id": ids["llm"], "position": {"x": 940, "y": 330},
             "config": {"chat_model": chat_model, "max_tokens": 4000},
             "templates": {
                 "system": "You are the accounts-payable assistant of {{ nodes.read.outputs.data.customer_name }}. "
                           "You write short, precise exception alerts for the Finance team: plain text, no "
                           "Markdown tables, under 220 words. Start with a one-line subject (\"Subject: ...\"). "
                           "Say what was received, why it was stopped, the risk, and the concrete next steps. "
                           "Never tell Finance to pay. Quote amounts with their currency.",
                 "prompt": "An incoming supplier invoice was stopped: its vendor is not an approved supplier in "
                           "the ERP, so no vendor bill was created.\n\n"
                           "The invoice, as read from the document:\n"
                           "{{ nodes.read.outputs.data | tojson(indent=2) }}\n\n"
                           "Vendors in the ERP matching that name or VAT number (with their tag ids):\n"
                           "{{ nodes.known.outputs.records | tojson(indent=2) }}\n"
                           "(Empty: the vendor is unknown to the ERP. The tag 'Approved Supplier' is missing on "
                           "every match.)\n\nWrite the alert for the Finance team."}},
        ],
        "edges": [{"source": "read", "target": "vendor"}, {"source": "vendor", "target": "dup"},
                  {"source": "dup", "target": "bill"},
                  {"source": "bill", "target": "note"}, {"source": "vendor", "target": "known"},
                  {"source": "known", "target": "alert"}],
        "outputs": {
            "outcome": f"!({found}) && 'exception_raised' || "
                       "(nodes.dup.outputs.total > `0` && 'duplicate_ignored' || 'draft_bill_created')",
            "vendor": f"{data}.vendor.name",
            "invoice_number": f"{data}.invoice_number",
            "total": f"{data}.total",
            "currency": f"{data}.currency",
            "bill_id": "nodes.bill.outputs.record.id || nodes.dup.outputs.records[0].id",
            "bill_url": "nodes.bill.outputs.url",
            "alert": "nodes.alert.outputs.text",
        },
    }


def ensure_native(api: Api, services: list, name: str, url: str) -> str:
    mine = [s for s in services if s["name"] == name]
    if mine:
        return mine[0]["id"]
    s = api("POST", "/services/import", {"base_url": url})
    print(f"registered {name}@{s['version']} from {url}")
    return s["id"]


def ensure_odoo_tools(api: Api, mcp_url: str, token: str | None) -> dict:
    src = {"url": mcp_url, "prefix": "odoo", "auth_token": token}
    preview = api("POST", "/services/mcp/preview", src)
    tools = {t["tool"]: t for t in preview["tools"]}
    missing = [t for t in ODOO_TOOLS if t not in tools]
    if missing:
        sys.exit(f"the MCP server at {mcp_url} has no tool {missing}: is it mcp-server-odoo in YOLO mode?")
    new = [t for t in ODOO_TOOLS if not tools[t]["registered"]]
    if new:
        r = api("POST", "/services/mcp/import", {**src, "tools": new})
        if r["skipped"]:
            sys.exit(f"could not register {r['skipped']}")
        for s in r["created"]:
            tools[s["adapter_config"]["tool"]]["registered"] = s["id"]
        print(f"imported Odoo tools {new} from {mcp_url}")
    ids = {}
    for t in ODOO_TOOLS:
        sid = tools[t]["registered"]
        svc = api("GET", f"/services/{sid}")
        cfg = {**svc["adapter_config"], "url": mcp_url}
        if svc["adapter_config"].get("url") != mcp_url or token:
            api("PATCH", f"/services/{sid}", {"adapter_config": cfg, **({"auth_token": token} if token else {})})
        ids[f"odoo.{t}"] = sid
    return ids


def main() -> None:
    ff_env = read_env(REPO / ".env")
    odoo_env = read_env(DEMO / "odoo" / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://localhost:8000", help="Flowforge API root")
    ap.add_argument("--public-url", default=None, help="Base URL senders use to reach Flowforge (for the webhook URL "
                                                         "printed); default: --api")
    ap.add_argument("--email", default=ff_env.get("FLOWFORGE_ADMIN_EMAIL"))
    ap.add_argument("--password", default=ff_env.get("FLOWFORGE_ADMIN_PASSWORD"))
    ap.add_argument("--mcp-url", required=True, help="Odoo MCP endpoint as Flowforge reaches it, "
                                                     "e.g. http://p14s.lan:8070/mcp")
    ap.add_argument("--mcp-token", default=odoo_env.get("MCP_TOKEN"), help="Bearer token of the MCP gateway")
    ap.add_argument("--chat-model", default="gemma4", help="Declared chat model for extraction and the alert")
    ap.add_argument("--extract-url", default="http://extract:8000")
    ap.add_argument("--llm-url", default="http://llm:8000")
    ap.add_argument("--keep-webhook", action="store_true", help="keep the current webhook URL (it is not shown)")
    a = ap.parse_args()
    if not a.email or not a.password:
        sys.exit("give --email and --password (Flowforge sign-in)")

    api = Api(a.api)
    api.token = api("POST", "/auth/login", {"email": a.email, "password": a.password})["access_token"]

    models = {m["name"]: m for m in api("GET", "/models")}
    if a.chat_model not in models:
        sys.exit(f"no model named {a.chat_model!r} on the Models page: declare it first (preset gemma4)")
    if models[a.chat_model].get("last_health") != "ok":
        print(f"warning: model {a.chat_model} is {models[a.chat_model].get('last_health')}: runs will wait for it")

    services = api("GET", "/services")
    ids = {"extract": ensure_native(api, services, "extract", a.extract_url),
           "llm": ensure_native(api, services, "llm", a.llm_url)}
    ids |= ensure_odoo_tools(api, a.mcp_url, a.mcp_token)

    schema = json.loads((HERE / "invoice_schema.json").read_text())
    g = graph(ids, schema, a.chat_model)
    wf = next((w for w in api("GET", "/workflows") if w["name"] == WORKFLOW), None)
    if wf is None:
        wf = api("POST", "/workflows", {"name": WORKFLOW, "title": "Supplier invoice to Odoo",
                                        "description": "Reads a supplier invoice, checks the vendor is an approved "
                                                       "supplier in Odoo, then drafts the vendor bill or alerts Finance."})
        print(f"created workflow {WORKFLOW}")
    draft = api("PUT", f"/workflows/{wf['id']}/draft", g)
    errors = [i for i in draft["issues"] if i["level"] == "error"]
    for i in draft["issues"]:
        print(f"  {i['level']}: {i.get('node_id') or ''} {i.get('field') or ''}: {i['message']}")
    if errors:
        sys.exit("the workflow has errors: not published")
    wf = api("GET", f"/workflows/{wf['id']}")
    if wf.get("draft_changed", True) or not wf.get("latest_version"):
        v = api("POST", f"/workflows/{wf['id']}/versions", {"comment": "set up by setup_flowforge.py"})
        print(f"published {WORKFLOW} v{v['version']}")
    else:
        print(f"{WORKFLOW} unchanged (v{wf['latest_version']})")

    inst = next((i for i in api("GET", f"/instances?workflow_id={wf['id']}") if i["name"] == INSTANCE), None)
    if inst is None:
        inst = api("POST", f"/workflows/{wf['id']}/instances", {"name": INSTANCE, "description": "Invoice inbox (webhook)"})
        print(f"created instance {INSTANCE}")
    for i in inst["issues"]:
        print(f"  instance {i['level']}: {i['message']}")

    public = (a.public_url or a.api).rstrip("/")
    if a.keep_webhook and inst.get("webhook"):
        print("webhook kept (URL unchanged)")
        return
    hook = api("POST", f"/instances/{inst['id']}/webhook", {})
    url = public + hook["path"]
    (HERE / ".webhook").write_text(url + "\n")
    (HERE / ".webhook").chmod(0o600)
    print(f"\nwebhook (saved in flowforge/.webhook, keep it secret):\n  {url}\n"
          f"send an invoice (from the demo folder):\n  ./send_invoice.sh invoices/{json.loads((DEMO / 'data' / 'demo.json').read_text())['invoices'][0]['file']}")


if __name__ == "__main__":
    main()

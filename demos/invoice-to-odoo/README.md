# Demo: supplier invoice to Odoo

A supplier invoice (PDF) is POSTed to a Flowforge webhook. Flowforge reads it, checks in Odoo that the
vendor is an approved supplier, then:

- **happy path**: creates a **draft vendor bill** in Odoo with every line (description, quantity,
  unit price; 20 % VAT from the account defaults) and posts a note in its chatter;
- **exception path**: an LLM drafts a clear **alert for the Finance team** (why it was stopped, the risk,
  next steps). No bill is created.

A re-sent invoice (same vendor and reference) is recognised and not booked twice.

```
            ┌──────────── Flowforge (DGX) ─────────────────────────────────────────────┐
 invoice ──▶│ webhook ─▶ read ─▶ vendor ─┬─▶ dup ─▶ bill ─▶ note                       │
  (PDF)     │          (extract:  (approved?) │  (already   (create    (chatter)          │
            │           Docling +             │   booked?)   draft bill)                  │
            │           gemma4,               └─▶ known ─▶ alert (gemma4) ─▶ run outputs  │
            │           schema)                                                           │
            └──────────────────────────────┬──────────────────────────────────────────────┘
                                           │ MCP over HTTP (Bearer token)
                         ┌─────────────────▼── Linux laptop (P14s) ─┐
                         │ mcp-gateway ─▶ odoo-mcp ─▶ Odoo 19 ─▶ db │
                         └──────────────────────────────────────────┘
```

| Step | Flowforge piece (generic, reusable) | Configured here as |
|---|---|---|
| receive | **webhook trigger** on an instance | `multipart` POST, field `invoice` |
| read | **`extract` service**: Docling + declared chat model, JSON Schema enforced and validated | [`flowforge/invoice_schema.json`](flowforge/invoice_schema.json), `gemma4` |
| check, book | **`mcp` adapter**: any MCP server's tools become services | `odoo.search_records`, `odoo.create_record`, `odoo.post_message` from [mcp-server-odoo](https://github.com/ivnvxd/mcp-server-odoo) |
| branch | `when` conditions on nodes | approved supplier found? already booked? |
| alert | `llm` service on a declared chat model | `gemma4`, prompt in the workflow |

## Contents

| Path | What |
|---|---|
| `odoo/docker-compose.yml` | Odoo 19 + Postgres + MCP server + Caddy gateway (bearer token), for the laptop |
| `odoo/.env.example` | Passwords, MCP token, public Odoo URL |
| `seed/seed_odoo.py` | Creates the database and the demo data on a fresh Odoo (idempotent, stdlib only) |
| `data/demo.json` | The demo data: company, vendors (3 approved, 1 pending review), products, invoices |
| `invoices/*.pdf` | The 2 invoices: Acme (approved, happy path), QuickParts (pending review, bank-change red flag) |
| `invoices/make_invoices.py` | Regenerates the PDFs from `data/demo.json` (needs `reportlab`) |
| `flowforge/setup_flowforge.py` | Registers the services, imports the Odoo tools, publishes the workflow, makes the webhook |
| `send_invoice.sh` | Sends an invoice to the webhook and prints the outcome |

## 1. Odoo on the laptop (P14s)

Docker with the Compose plugin; x86-64 or ARM64. Odoo must be reachable from the DGX (same LAN).

```bash
cd demos/invoice-to-odoo/odoo
cp .env.example .env
# edit .env: every password, MCP_TOKEN, and ODOO_PUBLIC_URL=http://<laptop-name-or-ip>:8069
docker compose up -d
python3 ../seed/seed_odoo.py           # ~1 min: database, Invoicing + French accounting, demo data
docker compose restart odoo-mcp        # the MCP server connects to the database created just now
```

Check: open `http://<laptop>:8069` (login `admin` / `ODOO_ADMIN_PASSWORD`): **Contacts** shows the
four vendors with their tags, **Invoicing → Vendors → Bills** is empty. From the DGX:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://<laptop>:8070/mcp    # 401: the gateway wants the token
```

To start over: `python3 ../seed/seed_odoo.py --reset` (drops and re-creates the database), then
`docker compose restart odoo-mcp`.

Security: the MCP server runs in **YOLO mode** (full read/write through Odoo's XML-RPC API as the
admin user, no Odoo module needed); only the Caddy gateway is published, and it lets through requests
carrying `Authorization: Bearer <MCP_TOKEN>`. Fine on a demo LAN; for anything else, install the Odoo
`mcp_server` module, use a dedicated Odoo user, and TLS.

## 2. Flowforge on the DGX

Needs the stack running with the `docling` and `gemma4` profiles and the `gemma4` model declared on
the Models page (see [the admin guide](../../docs/admin-guide.md)):

```bash
docker compose --profile docling --profile gemma4 up -d
python3 demos/invoice-to-odoo/flowforge/setup_flowforge.py --mcp-url http://<laptop>:8070/mcp \
    --public-url http://<dgx>:3000
```

It reads the Flowforge admin sign-in from the repository's `.env` and the MCP token from
`demos/invoice-to-odoo/odoo/.env` (copy that file to the DGX, or pass `--mcp-token`). It prints the
webhook URL and saves it in `flowforge/.webhook`. Re-run it whenever the laptop's address changes:
it re-points the Odoo tools and makes a new webhook URL (`--keep-webhook` keeps the current one).

Odoo on the same machine as Flowforge works too: the two stay separate compose projects (no shared
network, database or volume), and Flowforge reaches the gateway through the host, as
`--mcp-url http://host.docker.internal:8070/mcp` (set `ODOO_PUBLIC_URL` to the machine's LAN address
so the bill links open in a browser).

## 3. Run the demo

```bash
cd demos/invoice-to-odoo
./send_invoice.sh invoices/invoice-acme-INV-2026-1187.pdf
#   outcome: draft_bill_created, bill_url: http://<laptop>:8069/odoo/account.move/<id>
./send_invoice.sh invoices/invoice-quickparts-QP-55021.pdf
#   outcome: exception_raised, then the alert for Finance
./send_invoice.sh invoices/invoice-acme-INV-2026-1187.pdf
#   outcome: duplicate_ignored (already booked)
```

Each takes about 20 s (Docling plus gemma4). What to show:

- **Flowforge** (`http://<dgx>:3000`): Runs → the run graph, each node's inputs and outputs: the
  Markdown Docling read, the extracted JSON, the Odoo search result, the skipped branch.
- **Odoo**: Invoicing → Vendors → Bills → the draft bill from Acme: 4 lines, 1 134.00 € excl. VAT,
  226.80 € VAT, 1 360.80 € total, as on the PDF; the Flowforge note in its chatter.
- **The alert**: QuickParts exists in Odoo but is tagged *Supplier - Pending Review*; the invoice asks
  to pay a new (Lithuanian) IBAN within 7 days. The model flags the payment-redirection risk.

Variations that make the point that nothing is hard-coded: tag QuickParts *Approved Supplier* in Odoo
and send its invoice again (it gets booked); edit `data/demo.json` (another vendor, more lines) and
re-run `invoices/make_invoices.py`; add a field to `flowforge/invoice_schema.json` and re-run
`setup_flowforge.py`: the editor types it for downstream nodes at once.

## Notes

- Matching: the vendor is found by VAT number **or** name (`ilike`), among partners tagged
  *Approved Supplier*. Bill lines carry the vendor's reference and description, not an Odoo product.
- Totals: Odoo recomputes VAT from the account's default tax (set by the seed); the extracted total
  is in the run outputs and in the chatter note to compare.
- Without the `gemma4` profile, any declared chat model works: `--chat-model <name>`.

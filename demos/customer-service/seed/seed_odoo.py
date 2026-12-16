#!/usr/bin/env python3
"""Seeds the customer-service demo into the Odoo of the invoice demo (same database, same company).

    python3 seed_odoo.py                      # uses ../../invoice-to-odoo/odoo/.env
    python3 seed_odoo.py --url http://p14s:8069
    python3 seed_odoo.py --reset              # undoes what the assistant did (returns, credit notes, To-Dos, dates)

Installs Sales and Inventory (`sale_management`, `stock`; `sale_stock` follows), then creates, from
../data/demo.json, products with stock, five customers, and their orders in every state the
assistant meets: delivered and invoiced (10, 5, 7 and 45 days ago), confirmed with a delivery to come,
and a quotation. Run seed/seed_odoo.py of the invoice demo first (it creates the database).

Safe to run again: customers and products are updated, an order is created only when no order with
the customer's reference (or its demo tag) exists. Standard library only (XML-RPC).
"""
import argparse
import json
import pathlib
import sys
import time
import xmlrpc.client
from datetime import datetime, timedelta, timezone

HERE = pathlib.Path(__file__).resolve().parent
DATA = json.loads((HERE.parent / "data" / "demo.json").read_text())
ODOO_ENV = HERE.parent.parent / "invoice-to-odoo" / "odoo" / ".env"
TAG = "Flowforge CS demo"  # on every order this script creates (origin), to find them again


def read_env(path: pathlib.Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'\"")
    return env


class Odoo:
    def __init__(self, url: str, db: str, login: str, password: str):
        self.url, self.db, self.password = url.rstrip("/"), db, password
        common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common", allow_none=True)
        try:
            print(f"Odoo {common.version()['server_version']} at {self.url}")
        except OSError as e:
            sys.exit(f"Odoo is not answering at {self.url}: {e}")
        self.uid = common.authenticate(db, login, password, {})
        if not self.uid:
            sys.exit(f"cannot log in to {db!r} as {login!r}: run the invoice demo's seed first, check the password")
        self.models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object", allow_none=True)

    def call(self, model: str, method: str, *args, **kw):
        try:
            return self.models.execute_kw(self.db, self.uid, self.password, model, method, list(args), kw)
        except xmlrpc.client.Fault as e:
            if "cannot marshal None" in e.faultString:  # done; it returned nothing, which XML-RPC cannot say
                return None
            raise

    def upsert(self, model: str, domain: list, values: dict) -> int:
        ids = self.call(model, "search", domain, limit=1)
        if ids:
            self.call(model, "write", ids, values)
            return ids[0]
        return self.call(model, "create", values)


def install(o: Odoo, names: list[str]) -> None:
    mods = o.call("ir.module.module", "search_read", [["name", "in", names]], fields=["name", "state"])
    todo = [m for m in mods if m["state"] != "installed"]
    for m in todo:
        print(f"installing {m['name']} (a few minutes the first time)")
        o.call("ir.module.module", "button_immediate_install", [m["id"]])
    if not todo:
        print("modules already installed: " + ", ".join(names))


def dt(days: float) -> str:
    """Odoo datetime string (UTC), `days` from now (negative: in the past)."""
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def seed_products(o: Odoo) -> dict:
    ids = {}
    warehouse = o.call("stock.warehouse", "search_read", [], fields=["lot_stock_id"], limit=1)[0]
    for p in DATA["products"]:
        pid = o.upsert("product.product", [["default_code", "=", p["default_code"]]], {
            "name": p["name"], "default_code": p["default_code"], "list_price": p["list_price"],
            "sale_ok": True, "purchase_ok": True, "type": "consu", "is_storable": True, "invoice_policy": "delivery"})
        ids[p["default_code"]] = pid
        have = o.call("stock.quant", "search_read", [["product_id", "=", pid], ["location_id", "=", warehouse["lot_stock_id"][0]]],
                      fields=["quantity"])
        if sum(q["quantity"] for q in have) < p["stock"]:
            q = o.call("stock.quant", "create", {"product_id": pid, "location_id": warehouse["lot_stock_id"][0],
                                                  "inventory_quantity": p["stock"]})
            o.call("stock.quant", "action_apply_inventory", [q])
    print(f"products: {len(ids)}, in stock")
    return ids


def seed_customers(o: Odoo) -> dict:
    fr = o.call("res.country", "search", [["code", "=", "FR"]], limit=1)[0]
    ids = {}
    for c in DATA["customers"]:
        ids[c["key"]] = o.upsert("res.partner", [["email", "=ilike", c["email"]]], {
            "name": c["name"], "is_company": c["is_company"], "email": c["email"], "phone": c["phone"],
            "street": c["street"], "zip": c["zip"], "city": c["city"], "country_id": fr, "customer_rank": 1})
    print(f"customers: {', '.join(c['name'] for c in DATA['customers'])}")
    return ids


def deliver(o: Odoo, order_id: int, when: str) -> None:
    picks = o.call("sale.order", "read", [order_id], fields=["picking_ids"])[0]["picking_ids"]
    for p in o.call("stock.picking", "read", picks, fields=["state", "move_ids"]):
        if p["state"] in ("done", "cancel"):
            continue
        o.call("stock.picking", "action_assign", [p["id"]])
        for m in o.call("stock.move", "read", p["move_ids"], fields=["product_uom_qty"]):
            o.call("stock.move", "write", [m["id"]], {"quantity": m["product_uom_qty"], "picked": True})
        res = o.call("stock.picking", "button_validate", [p["id"]], context={"skip_sms": True, "skip_backorder": True})
        if isinstance(res, dict) and res.get("res_model"):
            sys.exit(f"delivery {p['id']}: Odoo asks {res['res_model']}: not handled")
        o.call("stock.picking", "write", [p["id"]], {"date_done": when, "scheduled_date": when})


def invoice(o: Odoo, order_id: int, when: str) -> None:
    if o.call("account.move", "search", [["invoice_line_ids.sale_line_ids.order_id", "=", order_id], ["state", "=", "posted"]]):
        return
    wiz = o.call("sale.advance.payment.inv", "create", {"sale_order_ids": [(6, 0, [order_id])],
                                                        "advance_payment_method": "delivered"})
    o.call("sale.advance.payment.inv", "create_invoices", [wiz])
    inv = o.call("account.move", "search", [["invoice_line_ids.sale_line_ids.order_id", "=", order_id],
                                            ["state", "=", "draft"]])
    o.call("account.move", "write", inv, {"invoice_date": when[:10]})
    o.call("account.move", "action_post", inv)


def seed_orders(o: Odoo, products: dict, customers: dict) -> None:
    for spec in DATA["orders"]:
        partner = customers[spec["customer"]]
        origin = f"{TAG}: {spec['key']}"
        found = o.call("sale.order", "search_read", [["origin", "=", origin], ["state", "!=", "cancel"]], fields=["state"])
        when = dt(-spec["days_ago"])
        if found:  # (finish what an interrupted run left)
            so = found[0]["id"]
        else:
            so = o.call("sale.order", "create", {
                "partner_id": partner, "client_order_ref": spec["ref"] or False, "origin": origin,
                "order_line": [(0, 0, {"product_id": products[code], "product_uom_qty": qty}) for code, qty in spec["lines"]]})
        if spec["state"] != "quotation" and (not found or found[0]["state"] in ("draft", "sent")):
            o.call("sale.order", "action_confirm", [so])
        o.call("sale.order", "write", [so], {"date_order": when})
        if spec["state"] == "invoiced":
            deliver(o, so, dt(-spec["days_ago"] + 1))
            invoice(o, so, dt(-spec["days_ago"] + 1))
        elif spec.get("delivery_in_days"):
            picks = o.call("sale.order", "read", [so], fields=["picking_ids"])[0]["picking_ids"]
            picks = [p["id"] for p in o.call("stock.picking", "read", picks, fields=["state"]) if p["state"] not in ("done", "cancel")]
            o.call("stock.picking", "write", picks, {"scheduled_date": dt(spec["delivery_in_days"])})
        name = o.call("sale.order", "read", [so], fields=["name"])[0]["name"]
        print(f"order {name} ({spec['key']}): {spec['state']}")


def reset(o: Odoo) -> None:
    """Undo what the assistant did on this demo's orders: open returns cancelled, draft credit notes deleted,
    complaint To-Dos removed; delivery dates are set again by seed_orders. (Chatter notes stay, as history.)"""
    orders = o.call("sale.order", "search_read", [["origin", "=like", f"{TAG}: %"]], fields=["name", "picking_ids"])
    if not orders:
        return
    picks = [p["id"] for p in o.call("stock.picking", "read", [i for so in orders for i in so["picking_ids"]],
                                    fields=["picking_type_code", "state"])
             if p["picking_type_code"] == "incoming" and p["state"] not in ("done", "cancel")]
    if picks:
        o.call("stock.picking", "action_cancel", picks)
    refunds = o.call("account.move", "search", [["move_type", "=", "out_refund"], ["state", "=", "draft"],
                                                ["invoice_origin", "in", [so["name"] for so in orders]]])
    if refunds:
        o.call("account.move", "unlink", refunds)
    todos = o.call("mail.activity", "search", [["res_model", "=", "sale.order"], ["res_id", "in", [so["id"] for so in orders]]])
    if todos:
        o.call("mail.activity", "unlink", todos)
    print(f"reset: {len(picks)} open returns cancelled, {len(refunds)} draft credit notes and {len(todos)} To-Dos removed")


def main() -> None:
    env = read_env(ODOO_ENV)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=env.get("ODOO_PUBLIC_URL") if "odoo:" not in env.get("ODOO_PUBLIC_URL", "odoo:")
                    else f"http://localhost:{env.get('ODOO_PORT', '8069')}")
    ap.add_argument("--db", default=env.get("ODOO_DB", "northwind"))
    ap.add_argument("--login", default=env.get("ODOO_ADMIN_LOGIN", "admin"))
    ap.add_argument("--password", default=env.get("ODOO_ADMIN_PASSWORD"))
    ap.add_argument("--reset", action="store_true", help="undo what the assistant did on the demo orders first")
    a = ap.parse_args()
    if not a.password:
        sys.exit(f"set ODOO_ADMIN_PASSWORD (in {ODOO_ENV} or with --password)")
    o = Odoo(a.url, a.db, a.login, a.password)
    install(o, ["sale_management", "stock", "sale_stock"])
    if a.reset:
        reset(o)
    products = seed_products(o)
    customers = seed_customers(o)
    seed_orders(o, products, customers)
    print(f"\ndone: {a.url} → Sales → Orders")


if __name__ == "__main__":
    t = time.time()
    main()
    print(f"({time.time() - t:.0f} s)")

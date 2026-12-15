#!/usr/bin/env python3
"""Seeds a fresh Odoo 19 for the invoice demo, from ../data/demo.json.

    python3 seed_odoo.py                     # uses ../odoo/.env and http://localhost:8069
    python3 seed_odoo.py --url http://p14s:8069
    python3 seed_odoo.py --reset             # drops the demo database first (needs the master password)

Creates the database (French company, EUR, no demo data), installs Invoicing (`account`, which
brings the French chart of accounts and 20 % VAT) and Contacts, then sets up:

- the company (Northwind Robotics SAS, the invoices' "Bill to");
- vendor tags "Approved Supplier" and "Supplier - Pending Review";
- four vendors: three approved, one pending review (QuickParts, the exception invoice);
- the products on the invoices.

Safe to run again: records are found by VAT number, code or name and updated, not duplicated.
Standard library only (XML-RPC).
"""
import argparse
import json
import pathlib
import sys
import time
import xmlrpc.client

HERE = pathlib.Path(__file__).resolve().parent
DATA = json.loads((HERE.parent / "data" / "demo.json").read_text())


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
        self.url, self.db, self.login, self.password = url.rstrip("/"), db, login, password
        self.common = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common", allow_none=True)
        self.dbs = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/db", allow_none=True)
        self.uid = None

    def wait(self, timeout: int = 300) -> str:
        deadline = time.time() + timeout
        while True:
            try:
                return self.common.version()["server_version"]
            except (OSError, xmlrpc.client.Error) as e:
                if time.time() > deadline:
                    sys.exit(f"Odoo is not answering at {self.url}: {e}")
                time.sleep(3)

    def connect(self) -> None:
        self.uid = self.common.authenticate(self.db, self.login, self.password, {})
        if not self.uid:
            sys.exit(f"cannot log in to database {self.db!r} as {self.login!r}: check ODOO_ADMIN_PASSWORD")
        self.models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object", allow_none=True)

    def call(self, model: str, method: str, *args, **kw):
        return self.models.execute_kw(self.db, self.uid, self.password, model, method, list(args), kw)

    def upsert(self, model: str, domain: list, values: dict) -> int:
        ids = self.call(model, "search", domain, limit=1)
        if ids:
            self.call(model, "write", ids, values)
            return ids[0]
        return self.call(model, "create", values)

    def ref_id(self, model: str, domain: list) -> int:
        ids = self.call(model, "search", domain, limit=1)
        if not ids:
            sys.exit(f"{model} {domain}: not found")
        return ids[0]


def create_database(o: Odoo, master: str, company: dict, reset: bool) -> bool:
    existing = o.dbs.list()
    if o.db in existing and reset:
        print(f"dropping database {o.db}")
        o.dbs.drop(master, o.db)
        existing = o.dbs.list()
    if o.db in existing:
        print(f"database {o.db} exists: updating its data")
        return False
    print(f"creating database {o.db} (French company, no demo data): about a minute")
    o.dbs.create_database(master, o.db, False, "en_US", o.password, o.login, company["country_code"], company["phone"])
    return True


def install(o: Odoo, names: list[str]) -> None:
    mods = o.call("ir.module.module", "search_read", [["name", "in", names]], fields=["name", "state"])
    todo = [m for m in mods if m["state"] != "installed"]
    for m in todo:
        print(f"installing {m['name']} (a few minutes the first time)")
        o.call("ir.module.module", "button_immediate_install", [m["id"]])
    if not todo:
        print("modules already installed: " + ", ".join(names))


def seed(o: Odoo) -> None:
    c = DATA["company"]
    fr = o.ref_id("res.country", [["code", "=", "FR"]])
    eur = o.ref_id("res.currency", [["name", "=", "EUR"]])
    company_id = o.call("res.users", "read", [o.uid], fields=["company_id"])[0]["company_id"][0]
    o.call("res.company", "write", [company_id], {
        "name": c["name"], "vat": c["vat"], "street": c["street"], "zip": c["zip"], "city": c["city"],
        "country_id": fr, "email": c["email"], "phone": c["phone"], "currency_id": eur})
    print(f"company: {c['name']}")

    approved = o.upsert("res.partner.category", [["name", "=", DATA["approved_tag"]]], {"name": DATA["approved_tag"], "color": 10})
    pending = o.upsert("res.partner.category", [["name", "=", DATA["pending_tag"]]], {"name": DATA["pending_tag"], "color": 3})

    for v in DATA["vendors"]:
        values = {"name": v["name"], "is_company": True, "vat": v["vat"], "street": v["street"], "zip": v["zip"],
                  "city": v["city"], "country_id": fr, "email": v["email"], "phone": v["phone"], "supplier_rank": 1,
                  "category_id": [(6, 0, [approved if v["approved"] else pending])]}
        pid = o.upsert("res.partner", ["|", ["vat", "=", v["vat"]], ["name", "=", v["name"]]], values)
        print(f"vendor #{pid}: {v['name']} ({'approved' if v['approved'] else 'pending review'})")

    for p in DATA["products"]:
        o.upsert("product.product", [["default_code", "=", p["default_code"]]], {
            "name": p["name"], "default_code": p["default_code"], "standard_price": p["standard_price"],
            "purchase_ok": True, "sale_ok": False, "type": "consu"})
    print(f"products: {len(DATA['products'])}")

    # Bill lines without a product take the default taxes of their account (the purchases journal's
    # expense account): give it the company's default purchase VAT, as a real setup would.
    journal = o.call("account.journal", "search_read", [["type", "=", "purchase"]], fields=["name", "default_account_id"],
                     limit=1)
    tax = o.call("res.company", "read", [company_id], fields=["account_purchase_tax_id"])[0]["account_purchase_tax_id"]
    if not journal or not journal[0]["default_account_id"] or not tax:
        sys.exit("no purchases journal or default purchase tax: is the French chart of accounts installed?")
    account = journal[0]["default_account_id"]
    o.call("account.account", "write", [account[0]], {"tax_ids": [(6, 0, [tax[0]])]})
    print(f"purchase journal: {journal[0]['name']}; expense account {account[1]} defaults to tax {tax[1]}")


def main() -> None:
    env = read_env(HERE.parent / "odoo" / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=f"http://localhost:{env.get('ODOO_PORT', '8069')}")
    ap.add_argument("--db", default=env.get("ODOO_DB", "northwind"))
    ap.add_argument("--login", default=env.get("ODOO_ADMIN_LOGIN", "admin"))
    ap.add_argument("--password", default=env.get("ODOO_ADMIN_PASSWORD"))
    ap.add_argument("--master", default=env.get("ODOO_MASTER_PASSWORD"), help="Odoo master password")
    ap.add_argument("--reset", action="store_true", help="drop the demo database first")
    a = ap.parse_args()
    if not a.password or not a.master:
        sys.exit("set ODOO_ADMIN_PASSWORD and ODOO_MASTER_PASSWORD (in ../odoo/.env or with --password/--master)")

    o = Odoo(a.url, a.db, a.login, a.password)
    print(f"Odoo {o.wait()} at {a.url}")
    create_database(o, a.master, DATA["company"], a.reset)
    o.connect()
    install(o, ["account", "contacts"])
    seed(o)
    print(f"\ndone: open {a.url} and log in as {a.login}. Invoices to send: "
          + ", ".join(f"invoices/{i['file']}" for i in DATA["invoices"]))
    print("If the MCP server started before the database existed: docker compose restart odoo-mcp")


if __name__ == "__main__":
    main()

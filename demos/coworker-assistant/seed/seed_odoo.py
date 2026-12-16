#!/usr/bin/env python3
"""Seeds the coworker-assistant demo into the Odoo of the invoice demo (same database).

    python3 seed/seed_odoo.py                 # uses ../../invoice-to-odoo/odoo/.env
    python3 seed/seed_odoo.py --url http://p14s:8069
    python3 seed/seed_odoo.py --reset         # removes the time-off requests the assistant made

Installs Employees, Time Off and Expenses (`hr`, `hr_holidays`, `hr_expense`), then creates from
../data/demo.json: departments, two offices (Lyon, and Riyadh with a Sunday-Thursday week), eight
employees with their managers (the managers get Odoo users: they approve time off and expenses),
this year's and next year's Paid Time Off allocations, compensatory days, and leaves taken or waiting
for approval this year. Safe to run again. Standard library only (XML-RPC).
"""
import argparse
import json
import pathlib
import sys
import xmlrpc.client
from datetime import date

HERE = pathlib.Path(__file__).resolve().parent
DATA = json.loads((HERE.parent / "data" / "demo.json").read_text())
ODOO_ENV = HERE.parent.parent / "invoice-to-odoo" / "odoo" / ".env"
MARK = "(via Flowforge)"  # in the description of the requests the assistant makes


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
            if "cannot marshal None" in e.faultString:
                return None
            raise

    def upsert(self, model: str, domain: list, values: dict) -> int:
        ids = self.call(model, "search", domain, limit=1, context={"active_test": False})
        if ids:
            self.call(model, "write", ids, values)
            return ids[0]
        return self.call(model, "create", values)

    def first(self, model: str, domain: list) -> int | None:
        ids = self.call(model, "search", domain, limit=1)
        return ids[0] if ids else None


def install(o: Odoo, names: list[str]) -> None:
    for m in o.call("ir.module.module", "search_read", [["name", "in", names]], fields=["name", "state"]):
        if m["state"] != "installed":
            print(f"installing {m['name']} (a minute or two)")
            o.call("ir.module.module", "button_immediate_install", [m["id"]])


def riyadh_calendar(o: Odoo) -> int:
    """Sunday to Thursday, 8:00-17:00 with a lunch hour."""
    cal = o.first("resource.calendar", [["name", "=", "Riyadh (Sun-Thu)"]])
    if cal:
        return cal
    lines = []
    for day in ("6", "0", "1", "2", "3"):  # Sunday, Monday... Thursday
        lines += [(0, 0, {"name": "Morning", "dayofweek": day, "hour_from": 8, "hour_to": 12, "day_period": "morning"}),
                  (0, 0, {"name": "Afternoon", "dayofweek": day, "hour_from": 13, "hour_to": 17, "day_period": "afternoon"})]
    cal = o.call("resource.calendar", "create", {"name": "Riyadh (Sun-Thu)", "tz": "Asia/Riyadh", "hours_per_day": 8})
    o.call("resource.calendar", "write", [cal], {"attendance_ids": [(5, 0, 0)] + lines})
    print("calendar Riyadh (Sun-Thu)")
    return cal


def approve(o: Odoo, model: str, rid: int) -> None:
    for method in ("action_approve", "action_validate"):
        try:
            o.call(model, method, [rid])
        except xmlrpc.client.Fault as e:
            if "does not exist" in e.faultString or "has no attribute" in e.faultString:
                continue
            raise
        state = o.call(model, "read", [rid], fields=["state"])[0]["state"]
        if state == "validate1":  # a second approval
            continue
        if state == "validate":
            return
    raise RuntimeError(f"could not approve {model} {rid}")


def seed(o: Odoo) -> None:
    install(o, ["hr", "hr_holidays", "hr_expense"])
    company = o.call("res.company", "search", [], limit=1)[0]
    lyon_cal = o.call("res.company", "read", [company], fields=["resource_calendar_id"])[0]["resource_calendar_id"][0]
    calendars = {"Lyon": lyon_cal, "Riyadh": riyadh_calendar(o)}
    offices = {"Lyon": o.upsert("hr.work.location", [["name", "=", "Lyon office"]],
                                {"name": "Lyon office", "location_type": "office",
                                 "address_id": o.call("res.company", "read", [company], fields=["partner_id"])[0]["partner_id"][0]}),
               "Riyadh": o.upsert("hr.work.location", [["name", "=", "Riyadh office"]],
                                  {"name": "Riyadh office", "location_type": "office",
                                   "address_id": o.call("res.company", "read", [company], fields=["partner_id"])[0]["partner_id"][0]})}
    depts = {d: o.upsert("hr.department", [["name", "=", d]], {"name": d}) for d in DATA["departments"]}

    emps, users = {}, {}
    for e in DATA["employees"]:  # managers first in the file
        if e.get("user"):
            users[e["key"]] = o.upsert("res.users", [["login", "=", e["email"]]],
                                       {"name": e["name"], "login": e["email"], "email": e["email"]})
        values = {"name": e["name"], "work_email": e["email"], "job_title": e["job"],
                  "department_id": depts[e["department"]], "work_location_id": offices[e["office"]],
                  "resource_calendar_id": calendars[e["office"]], "contract_date_start": e["start"],
                  "parent_id": emps.get(e["manager"]) if e["manager"] else False}
        if e["key"] in users:
            values["user_id"] = users[e["key"]]
        emps[e["key"]] = o.upsert("hr.employee", [["work_email", "=", e["email"]]], values)
    for e in DATA["employees"]:
        boss = e["manager"]
        approver = users.get(boss) if boss else users.get("sophie")  # heads: HR approves their time off
        expense = users.get(boss) if boss else users.get("omar")
        o.call("hr.employee", "write", [emps[e["key"]]], {"leave_manager_id": approver or False,
                                                          "expense_manager_id": expense or False})
    for d, head in (("Engineering", "marc"), ("Sales Middle East", "khalid"), ("Human Resources", "sophie"),
                    ("Finance", "omar")):
        o.call("hr.department", "write", [depts[d]], {"manager_id": emps[head]})
    print(f"{len(emps)} employees, {len(depts)} departments")

    types = {t["name"]: t["id"] for t in o.call("hr.leave.type", "search_read", [], fields=["name"])}
    if "l10n_fr_reference_leave_type" in o.call("res.company", "fields_get", attributes=["type"]):
        o.call("res.company", "write", [company], {"l10n_fr_reference_leave_type": types["Paid Time Off"]})  # (French rules)
    year = date.today().year
    for y in (year, year + 1):
        for e in DATA["employees"]:
            office = e["office"]
            days = DATA["allocations"]["Paid Time Off"][office]
            if office == "Riyadh" and y - int(e["start"][:4]) >= 6:
                days = DATA["allocations"]["Paid Time Off"]["Riyadh_6y"]
            allocate(o, emps[e["key"]], types["Paid Time Off"], f"Paid Time Off {y}", days, f"{y}-01-01", f"{y}-12-31")
    for key, days in DATA["allocations"]["Compensatory Days"].items():
        allocate(o, emps[key], types["Compensatory Days"], f"Compensatory days {year} (trade fair)", days,
                 f"{year}-01-01", f"{year}-12-31")
    print("allocations done")

    for lv in DATA["leaves"]:
        start, end = f"{year}-{lv['from']}", f"{year}-{lv['to']}"
        emp, typ = emps[lv["employee"]], types[lv["type"]]
        done = o.first("hr.leave", [["employee_id", "=", emp], ["request_date_from", "=", start], ["state", "!=", "cancel"]])
        if done:
            o.call("hr.leave", "write", [done], {"name": lv["description"]})
            continue
        rid = o.call("hr.leave", "create", {"employee_id": emp, "holiday_status_id": typ, "request_date_from": start,
                                            "request_date_to": end, "name": lv["description"]})
        if lv["state"] == "validate":
            approve(o, "hr.leave", rid)
    print(f"{len(DATA['leaves'])} leaves")


def allocate(o: Odoo, emp: int, typ: int, name: str, days: float, start: str, end: str) -> None:
    if o.first("hr.leave.allocation", [["employee_id", "=", emp], ["holiday_status_id", "=", typ], ["name", "=", name]]):
        return
    rid = o.call("hr.leave.allocation", "create", {"employee_id": emp, "holiday_status_id": typ, "name": name,
                                                   "number_of_days": days, "allocation_type": "regular",
                                                   "date_from": start, "date_to": end})
    approve(o, "hr.leave.allocation", rid)


def reset(o: Odoo) -> None:
    ids = o.call("hr.leave", "search", [["name", "ilike", MARK]])
    for rid in ids:
        state = o.call("hr.leave", "read", [rid], fields=["state"])[0]["state"]
        if state in ("validate", "validate1"):
            o.call("hr.leave", "action_refuse", [rid])
        try:
            o.call("hr.leave", "unlink", [rid])
        except xmlrpc.client.Fault:
            o.call("hr.leave", "write", [rid], {"active": False})
    print(f"removed {len(ids)} time-off requests made by the assistant")


def main() -> None:
    env = read_env(ODOO_ENV)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=env.get("ODOO_URL") or env.get("ODOO_PUBLIC_URL") or "http://localhost:8069")
    ap.add_argument("--db", default=env.get("ODOO_DB", "northwind"))
    ap.add_argument("--login", default=env.get("ODOO_ADMIN_LOGIN", "admin"))
    ap.add_argument("--password", default=env.get("ODOO_ADMIN_PASSWORD"))
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    if not a.password:
        sys.exit(f"give --password (Odoo admin), or set ODOO_ADMIN_PASSWORD in {ODOO_ENV}")
    o = Odoo(a.url, a.db, a.login, a.password)
    if a.reset:
        reset(o)
    else:
        seed(o)
        print(f"done: {a.url} → Employees, Time Off")


if __name__ == "__main__":
    main()

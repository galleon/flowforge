"""Customer-service tools on Odoo: what the agent reads and the actions it proposes.

One process, five services, each mounted under its own path (register each by its URL):

    /orders      cs.customer_orders    a customer's orders, deliveries and invoices (by e-mail)   read
    /return      cs.create_return      a return of delivered items (a receipt waiting for the goods) write
    /refund      cs.credit_note        a draft credit note against the order's invoice              write
    /reschedule  cs.reschedule_delivery  move a delivery that has not left yet                      write
    /complaint   cs.log_complaint      a To-Do for the team on the order, with the details           write

Every write checks that the order belongs to the customer named by `customer_email`, refuses what
the order cannot allow (more than delivered or invoiced, a delivery already gone), and leaves a
note in the order's chatter. Nothing is posted or validated: a person does that in Odoo.
"""
import os
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, Field

from flowforge_sdk import Context, Service, ServiceError
from odoo import Odoo, OdooError

odoo = Odoo()
TOKEN = os.getenv("SERVICE_TOKEN") or None
TAGS = ["odoo", "customer-service", "demo"]
RETURN_DAYS = 30  # (the policy: returns within 30 days of delivery)


def fail(message: str, code: str = "refused") -> ServiceError:
    return ServiceError(message, code=code)


def today() -> date:
    return datetime.now(timezone.utc).date()


def days_since(odoo_dt: str | bool) -> int | None:
    return (today() - date.fromisoformat(str(odoo_dt)[:10])).days if odoo_dt else None


def customer(email: str) -> dict:
    found = odoo.call("res.partner", "search_read", [["email", "=ilike", email.strip()]],
                      fields=["name", "email", "commercial_partner_id"], limit=1)
    if not found:
        raise fail(f"no customer with the e-mail {email}", "unknown_customer")
    return found[0]


def order_of(email: str, order: str) -> dict:
    """The order (by number, e.g. S00001, or the customer's reference), if it is this customer's."""
    c = customer(email)
    rows = odoo.call("sale.order", "search_read",
                     [["partner_id", "child_of", c["commercial_partner_id"][0]], "|", ["name", "=", order.strip()],
                      ["client_order_ref", "=", order.strip()]],
                     fields=["name", "state", "partner_id", "picking_ids", "invoice_ids", "order_line", "client_order_ref"],
                     limit=1)
    if not rows:
        raise fail(f"{c['name']} has no order {order}", "unknown_order")
    return rows[0]


def lines_by_code(o: dict) -> dict:
    lines = odoo.read("sale.order.line", o["order_line"],
                      ["product_id", "name", "product_uom_qty", "qty_delivered", "qty_invoiced", "price_unit", "tax_ids"])
    codes = {p["id"]: p["default_code"] for p in odoo.read("product.product", list({l["product_id"][0] for l in lines if l["product_id"]}),
                                                         ["default_code"])}
    return {codes[l["product_id"][0]]: l for l in lines if l["product_id"]}


class Item(BaseModel):
    product_code: str = Field(description="The product's code, e.g. NR-GRIP-2")
    quantity: float = Field(gt=0)


# ----------------------------------------------------------------------------------------- orders
class OrdersIn(BaseModel):
    email: str = Field(description="The customer's e-mail address, as on their message")


class OrderLine(BaseModel):
    product_code: str | None
    description: str
    ordered: float
    delivered: float
    invoiced: float
    unit_price: float


class Delivery(BaseModel):
    name: str
    kind: Literal["delivery", "return"]
    state: str = Field(description="draft, waiting, confirmed, assigned (ready), done, cancel")
    scheduled: str | None
    done: str | None
    days_since_done: int | None


class Invoice(BaseModel):
    name: str
    kind: Literal["invoice", "credit note"]
    state: str
    date: str | None
    total: float
    payment: str


class Order(BaseModel):
    id: int
    number: str
    status: str = Field(description="Where the order stands and what is still possible, in words")
    customer_reference: str | None
    state: str = Field(description="draft/sent: a quotation; sale: confirmed; cancel")
    ordered_on: str
    total: float
    currency: str
    lines: list[OrderLine]
    deliveries: list[Delivery]
    invoices: list[Invoice]
    url: str


class OrdersOut(BaseModel):
    found: bool
    customer: dict | None = Field(None, description="id, name, email")
    today: str
    orders: list[Order] = []


orders_svc = Service(name="cs.customer_orders", version="1.0.0", mode="sync", inputs=OrdersIn, outputs=OrdersOut,
                     title="Customer orders", tags=TAGS, token=TOKEN,
                     description="A customer's orders (newest first), found by e-mail: lines with quantities delivered "
                                 "and invoiced, deliveries and returns with their dates, invoices and credit notes.")


@orders_svc.handler
def customer_orders(inputs: OrdersIn, config: dict, ctx: Context) -> OrdersOut:
    try:
        try:
            c = customer(inputs.email)
        except ServiceError:
            return OrdersOut(found=False, today=today().isoformat())
        rows = odoo.call("sale.order", "search_read", [["partner_id", "child_of", c["commercial_partner_id"][0]]],
                         fields=["name", "client_order_ref", "state", "date_order", "amount_total", "currency_id",
                                 "order_line", "picking_ids", "invoice_ids"], order="date_order desc", limit=20)
        out = []
        for o in rows:
            lines = list(lines_by_code(o).items())
            other = [l for l in odoo.read("sale.order.line", o["order_line"], ["product_id", "name", "product_uom_qty",
                     "qty_delivered", "qty_invoiced", "price_unit"]) if not l["product_id"]]
            picks = odoo.read("stock.picking", o["picking_ids"], ["name", "picking_type_code", "state", "scheduled_date", "date_done"])
            invs = odoo.read("account.move", o["invoice_ids"], ["name", "move_type", "state", "invoice_date", "amount_total",
                                                                 "payment_state"])
            out.append(Order(
                id=o["id"], number=o["name"], status=status_of(o["state"], picks, invs), customer_reference=o["client_order_ref"] or None, state=o["state"],
                ordered_on=o["date_order"][:10], total=o["amount_total"], currency=o["currency_id"][1],
                lines=[OrderLine(product_code=code, description=l["name"], ordered=l["product_uom_qty"],
                                 delivered=l["qty_delivered"], invoiced=l["qty_invoiced"], unit_price=l["price_unit"])
                       for code, l in lines] +
                      [OrderLine(product_code=None, description=l["name"], ordered=l["product_uom_qty"], delivered=l["qty_delivered"],
                                 invoiced=l["qty_invoiced"], unit_price=l["price_unit"]) for l in other],
                deliveries=[Delivery(name=p["name"], kind="return" if p["picking_type_code"] == "incoming" else "delivery",
                                     state=p["state"], scheduled=(p["scheduled_date"] or "")[:10] or None,
                                     done=(p["date_done"] or "")[:10] or None, days_since_done=days_since(p["date_done"]))
                            for p in picks],
                invoices=[Invoice(name=i["name"] or f"draft #{i['id']}", kind="credit note" if i["move_type"] == "out_refund" else "invoice",
                                  state=i["state"], date=i["invoice_date"] or None, total=i["amount_total"],
                                  payment=i["payment_state"]) for i in invs],
                url=odoo.link("sale.order", o["id"])))
        return OrdersOut(found=True, customer={"id": c["id"], "name": c["name"], "email": c["email"]},
                         today=today().isoformat(), orders=out)
    except OdooError as e:
        raise ServiceError(str(e), code="odoo_error", retryable=True)


def status_of(state: str, picks: list[dict], invs: list[dict]) -> str:
    """One plain sentence per fact, with what the policy still allows: small models follow it better than dates."""
    if state in ("draft", "sent"):
        return "A quotation, not confirmed: nothing was delivered or invoiced."
    if state == "cancel":
        return "Cancelled."
    out = []
    for p in picks:
        if p["picking_type_code"] == "incoming":
            out.append(f"Return {p['name']}: {'received' if p['state'] == 'done' else 'waiting for the goods'}.")
        elif p["state"] == "done":
            d = days_since(p["date_done"])
            until = date.fromisoformat(p["date_done"][:10]) + timedelta(days=RETURN_DAYS)
            out.append(f"Delivered on {p['date_done'][:10]} ({d} days ago): the delivery date cannot be changed. " +
                       (f"Returns possible until {until.isoformat()}." if d <= RETURN_DAYS else
                        f"Return period over since {until.isoformat()}: no return possible."))
        elif p["state"] != "cancel":
            out.append(f"Not delivered yet: delivery {p['name']} planned on {(p['scheduled_date'] or '?')[:10]}, "
                       "can still be moved to a later date. Nothing to return yet.")
    for i in invs:
        kind = "Credit note" if i["move_type"] == "out_refund" else "Invoice"
        out.append(f"{kind} {i['name'] or '(draft)'}: {i['state']}, {i['amount_total']:.2f}, payment {i['payment_state']}.")
    if not invs:
        out.append("Not invoiced yet.")
    return " ".join(out)


# ----------------------------------------------------------------------------------------- return
class ReturnIn(BaseModel):
    customer_email: str = Field(description="The customer's e-mail address: the order must be theirs")
    order: str = Field(description="Order number (e.g. S00001) or the customer's reference")
    items: list[Item] = Field(min_length=1, description="What comes back, from the order's delivered items")
    reason: str = Field(min_length=3, description="Why, in a sentence (goes on the return)")


class ActionOut(BaseModel):
    done: str = Field(description="What was done, in a sentence")
    record: str = Field(description="The Odoo record made or changed")
    url: str


return_svc = Service(name="cs.create_return", version="1.0.0", mode="sync", inputs=ReturnIn, outputs=ActionOut,
                     title="Create a return", tags=TAGS, token=TOKEN,
                     description="Creates a return of delivered items on a customer's order: a receipt in Odoo that "
                                 "the warehouse validates when the goods arrive.")


@return_svc.handler
def create_return(inputs: ReturnIn, config: dict, ctx: Context) -> ActionOut:
    try:
        o = order_of(inputs.customer_email, inputs.order)
        lines = lines_by_code(o)
        picks = [p for p in odoo.read("stock.picking", o["picking_ids"], ["picking_type_code", "state", "name", "date_done"])
                 if p["picking_type_code"] == "outgoing" and p["state"] == "done"]
        if not picks:
            raise fail(f"order {o['name']} has nothing delivered yet: nothing to return")
        if days_since(picks[-1]["date_done"]) > RETURN_DAYS:
            raise fail(f"order {o['name']} was delivered on {picks[-1]['date_done'][:10]}: the {RETURN_DAYS}-day return "
                       "period is over")
        for it in inputs.items:
            line = lines.get(it.product_code)
            if line is None:
                raise fail(f"order {o['name']} has no product {it.product_code}")
            if it.quantity > line["qty_delivered"]:
                raise fail(f"only {line['qty_delivered']:g} × {it.product_code} were delivered on {o['name']}")
        wiz = odoo.call("stock.return.picking", "create", {"picking_id": picks[-1]["id"]})
        want = {it.product_code: it.quantity for it in inputs.items}
        rlines = odoo.read("stock.return.picking.line",
                           odoo.read("stock.return.picking", [wiz], ["product_return_moves"])[0]["product_return_moves"],
                           ["product_id"])
        codes = {p["id"]: p["default_code"] for p in odoo.read("product.product", [l["product_id"][0] for l in rlines], ["default_code"])}
        for l in rlines:
            odoo.call("stock.return.picking.line", "write", [l["id"]], {"quantity": want.get(codes[l["product_id"][0]], 0)})
        action = odoo.call("stock.return.picking", "action_create_returns", [wiz])
        rid = action["res_id"]
        ret = odoo.read("stock.picking", [rid], ["name"])[0]
        what = ", ".join(f"{it.quantity:g} × {it.product_code}" for it in inputs.items)
        odoo.note("stock.picking", rid, f"Return requested by the customer: {inputs.reason}")
        odoo.note("sale.order", o["id"], f"Return {ret['name']} created ({what}): {inputs.reason}")
        return ActionOut(done=f"Return {ret['name']} created for {what} on {o['name']}: the warehouse receives it",
                         record=ret["name"], url=odoo.link("stock.picking", rid))
    except OdooError as e:
        raise ServiceError(str(e), code="odoo_error")


# ----------------------------------------------------------------------------------------- refund
class RefundIn(BaseModel):
    customer_email: str = Field(description="The customer's e-mail address: the order must be theirs")
    order: str = Field(description="Order number (e.g. S00001) or the customer's reference")
    items: list[Item] = Field(min_length=1, description="What to credit, from the order's invoiced items (at the "
                                                        "invoiced price, VAT included as invoiced)")
    reason: str = Field(min_length=3, description="Why, in a sentence (goes on the credit note)")


refund_svc = Service(name="cs.credit_note", version="1.0.0", mode="sync", inputs=RefundIn, outputs=ActionOut,
                     title="Draft a credit note", tags=TAGS, token=TOKEN,
                     description="Drafts a credit note (refund) against the invoice of a customer's order, for some of "
                                 "its items. Accounting checks and posts it in Odoo.")


@refund_svc.handler
def credit_note(inputs: RefundIn, config: dict, ctx: Context) -> ActionOut:
    try:
        o = order_of(inputs.customer_email, inputs.order)
        lines = lines_by_code(o)
        invs = [i for i in odoo.read("account.move", o["invoice_ids"], ["name", "move_type", "state", "partner_id"])
                if i["move_type"] == "out_invoice" and i["state"] == "posted"]
        if not invs:
            raise fail(f"order {o['name']} has no posted invoice: nothing to credit")
        values = []
        for it in inputs.items:
            line = lines.get(it.product_code)
            if line is None:
                raise fail(f"order {o['name']} has no product {it.product_code}")
            if it.quantity > line["qty_invoiced"]:
                raise fail(f"only {line['qty_invoiced']:g} × {it.product_code} were invoiced on {o['name']}")
            values.append((0, 0, {"product_id": line["product_id"][0], "name": line["name"], "quantity": it.quantity,
                                  "price_unit": line["price_unit"], "tax_ids": [(6, 0, line["tax_ids"])],
                                  "sale_line_ids": [(6, 0, [line["id"]])]}))
        inv = invs[-1]
        mid = odoo.call("account.move", "create", {
            "move_type": "out_refund", "partner_id": inv["partner_id"][0], "reversed_entry_id": inv["id"],
            "invoice_origin": o["name"], "ref": f"Reversal of {inv['name']}: {inputs.reason}"[:200],
            "invoice_line_ids": values})
        total = odoo.read("account.move", [mid], ["amount_total"])[0]["amount_total"]
        what = ", ".join(f"{it.quantity:g} × {it.product_code}" for it in inputs.items)
        odoo.note("sale.order", o["id"], f"Draft credit note for {what} ({total:.2f} incl. VAT) against "
                                         f"{inv['name']}: {inputs.reason}")
        return ActionOut(done=f"Draft credit note of {total:.2f} incl. VAT against {inv['name']} for {what}: "
                              "accounting posts it", record=f"credit note (draft) #{mid}", url=odoo.link("account.move", mid))
    except OdooError as e:
        raise ServiceError(str(e), code="odoo_error")


# ------------------------------------------------------------------------------------- reschedule
class RescheduleIn(BaseModel):
    customer_email: str = Field(description="The customer's e-mail address: the order must be theirs")
    order: str = Field(description="Order number (e.g. S00002) or the customer's reference")
    new_date: date = Field(description="The new delivery date (YYYY-MM-DD), from tomorrow on")
    reason: str = Field(min_length=3, description="Why, in a sentence")


reschedule_svc = Service(name="cs.reschedule_delivery", version="1.0.0", mode="sync", inputs=RescheduleIn,
                         outputs=ActionOut, title="Reschedule a delivery", tags=TAGS, token=TOKEN,
                         description="Moves the planned date of a customer's delivery that has not left the warehouse yet.")


@reschedule_svc.handler
def reschedule(inputs: RescheduleIn, config: dict, ctx: Context) -> ActionOut:
    if inputs.new_date <= today():
        raise fail(f"the new date must be after today ({today().isoformat()})")
    if inputs.new_date > today() + timedelta(days=60):
        raise fail("a delivery can be moved by 60 days at most")
    try:
        o = order_of(inputs.customer_email, inputs.order)
        picks = [p for p in odoo.read("stock.picking", o["picking_ids"], ["picking_type_code", "state", "name", "scheduled_date"])
                 if p["picking_type_code"] == "outgoing" and p["state"] not in ("done", "cancel")]
        if not picks:
            raise fail(f"order {o['name']} has no delivery still to leave the warehouse")
        p = picks[0]
        when = f"{inputs.new_date.isoformat()} 08:00:00"
        odoo.call("stock.picking", "write", [p["id"]], {"scheduled_date": when})
        was = (p["scheduled_date"] or "")[:10]
        odoo.note("stock.picking", p["id"], f"Moved from {was} to {inputs.new_date.isoformat()} at the customer's "
                                            f"request: {inputs.reason}")
        odoo.note("sale.order", o["id"], f"Delivery {p['name']} moved from {was} to {inputs.new_date.isoformat()}: "
                                         f"{inputs.reason}")
        return ActionOut(done=f"Delivery {p['name']} of {o['name']} moved from {was} to {inputs.new_date.isoformat()}",
                         record=p["name"], url=odoo.link("stock.picking", p["id"]))
    except OdooError as e:
        raise ServiceError(str(e), code="odoo_error")


# -------------------------------------------------------------------------------------- complaint
class ComplaintIn(BaseModel):
    customer_email: str = Field(description="The customer's e-mail address: the order must be theirs")
    order: str = Field(description="Order number (e.g. S00005) or the customer's reference")
    category: Literal["missing_parts", "damaged", "late", "quality", "other"]
    summary: str = Field(min_length=3, max_length=120, description="One line, for the team's to-do list")
    details: str = Field(description="What the customer reported and what they ask for")


complaint_svc = Service(name="cs.log_complaint", version="1.0.0", mode="sync", inputs=ComplaintIn, outputs=ActionOut,
                        title="Log a complaint", tags=TAGS, token=TOKEN,
                        description="Records a customer's complaint on their order: a To-Do for the sales team (due in "
                                    "2 working days) and a note with the details.")


@complaint_svc.handler
def log_complaint(inputs: ComplaintIn, config: dict, ctx: Context) -> ActionOut:
    try:
        o = order_of(inputs.customer_email, inputs.order)
        model = odoo.call("ir.model", "search", [["model", "=", "sale.order"]], limit=1)[0]
        todo = odoo.call("ir.model.data", "search_read", [["module", "=", "mail"], ["name", "=", "mail_activity_data_todo"]],
                         fields=["res_id"], limit=1)
        user = odoo.read("sale.order", [o["id"]], ["user_id"])[0]["user_id"]
        due = today() + timedelta(days=2)
        while due.weekday() >= 5:
            due += timedelta(days=1)
        aid = odoo.call("mail.activity", "create", {
            "res_model_id": model, "res_id": o["id"], "activity_type_id": todo[0]["res_id"] if todo else False,
            "summary": f"Complaint ({inputs.category.replace('_', ' ')}): {inputs.summary}"[:120],
            "note": inputs.details, "date_deadline": due.isoformat(),
            **({"user_id": user[0]} if user else {})})
        odoo.note("sale.order", o["id"], f"Complaint ({inputs.category.replace('_', ' ')}): {inputs.summary}. {inputs.details}")
        return ActionOut(done=f"Complaint logged on {o['name']}: a To-Do for the team, due {due.isoformat()}",
                         record=f"activity #{aid}", url=odoo.link("sale.order", o["id"]))
    except OdooError as e:
        raise ServiceError(str(e), code="odoo_error")


SERVICES = {"orders": orders_svc, "return": return_svc, "refund": refund_svc, "reschedule": reschedule_svc,
            "complaint": complaint_svc}

app = FastAPI(title="Customer-service tools on Odoo")


@app.get("/health")
def health():
    return {"status": "ok", "services": {path: s.name for path, s in SERVICES.items()}}


for path, s in SERVICES.items():
    app.mount(f"/{path}", s.app)

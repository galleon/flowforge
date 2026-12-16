"""HR tools on Odoo for the coworker assistant: the asking employee's own records, and the directory.

One process, four services, each mounted under its own path (register each by its URL):

    /profile    hr.my_profile         the employee's job, department, office, manager, approvers   read
    /time-off   hr.my_time_off        their balances and requests, this year and next                read
    /request    hr.request_time_off   a time-off request, sent to their approver in Odoo             write
    /directory  hr.colleagues         colleagues by name, job, department or office                  read

The first three take `employee_email`: the workflow binds it to the signed-in user (the agent node's
tool_arguments), so the model neither sees it nor can change it: an employee only ever reaches their
own records. A request is created "To Approve": their approver decides in Odoo, as usual.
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
TAGS = ["odoo", "hr", "demo"]
MARK = "(via Flowforge)"  # in the description of the requests made here (seed --reset removes them)
STATES = {"confirm": "waiting for approval", "validate1": "waiting for second approval", "validate": "approved",
          "refuse": "refused", "cancel": "cancelled"}
LEAVE_TYPES = ["Paid Time Off", "Compensatory Days", "Unpaid", "Sick Time Off"]


def today() -> date:
    return datetime.now(timezone.utc).date()


def employee(email: str, fields: list[str]) -> dict:
    rows = odoo.call("hr.employee", "search_read", [["work_email", "=ilike", (email or "").strip()]], fields=fields, limit=1)
    if not rows:
        raise ServiceError(f"no employee with the work e-mail {email!r} in Odoo: the person asking is not an employee",
                           code="unknown_employee")
    return rows[0]


def name(m2o) -> str | None:
    return m2o[1] if m2o else None


def odoo_errors(fn):
    def wrapped(*a, **kw):
        try:
            return fn(*a, **kw)
        except OdooError as e:
            raise ServiceError(str(e), code="odoo_error")
    wrapped.__name__ = fn.__name__
    return wrapped


class Me(BaseModel):
    employee_email: str = Field(description="The employee's work e-mail address")


class Person(BaseModel):
    name: str
    email: str | None = None


# ---------------------------------------------------------------------------------------- profile
class Profile(BaseModel):
    today: str
    name: str
    job: str | None
    department: str | None
    office: str | None
    manager: Person | None
    time_off_approver: str | None = Field(description="Who approves their time off in Odoo")
    expense_approver: str | None = Field(description="Who approves their expense claims in Odoo")
    started_on: str | None
    years_of_service: int | None


profile_svc = Service(name="hr.my_profile", version="1.0.0", mode="sync", inputs=Me, outputs=Profile,
                      title="My employee profile", tags=TAGS, token=TOKEN,
                      description="The asking employee's record in Odoo: job, department, office (Lyon or Riyadh: "
                                  "policies differ), manager, who approves their time off and expenses, start date "
                                  "and years of service. Also today's date.")


@profile_svc.handler
@odoo_errors
def my_profile(inputs: Me, config: dict, ctx: Context) -> Profile:
    e = employee(inputs.employee_email, ["name", "job_title", "department_id", "work_location_id", "parent_id",
                                         "leave_manager_id", "expense_manager_id", "contract_date_start", "date_start"])
    boss = odoo.read("hr.employee", [e["parent_id"][0]], ["name", "work_email"])[0] if e["parent_id"] else None
    start = e["contract_date_start"] or e["date_start"] or None
    years = None
    if start:
        s = date.fromisoformat(start)
        years = today().year - s.year - ((today().month, today().day) < (s.month, s.day))
    return Profile(today=today().isoformat(), name=e["name"], job=e["job_title"] or None,
                   department=name(e["department_id"]), office=(name(e["work_location_id"]) or "").replace(" office", "") or None,
                   manager=Person(name=boss["name"], email=boss["work_email"] or None) if boss else None,
                   time_off_approver=name(e["leave_manager_id"]), expense_approver=name(e["expense_manager_id"]),
                   started_on=start, years_of_service=years)


# --------------------------------------------------------------------------------------- time off
class Balance(BaseModel):
    type: str
    year: int
    allocated: float
    taken_or_planned: float = Field(description="Approved time off in that year (past or to come)")
    waiting_approval: float
    remaining: float = Field(description="allocated - taken_or_planned - waiting_approval")


class Request(BaseModel):
    type: str
    date_from: str
    date_to: str
    days: float
    status: str
    description: str | None


class TimeOff(BaseModel):
    today: str
    balances: list[Balance] = Field(description="Per type of time off that needs an allocation, this year and next")
    requests: list[Request] = Field(description="This year's and next year's time off, by date")
    no_allocation_needed: list[str] = Field(description="Types taken without a balance (sick, unpaid...)")


timeoff_svc = Service(name="hr.my_time_off", version="1.0.0", mode="sync", inputs=Me, outputs=TimeOff,
                      title="My time off", tags=TAGS, token=TOKEN,
                      description="The asking employee's time off in Odoo: days allocated, taken, waiting for approval "
                                  "and remaining per type and year, and their requests (dates, days, status).")


@timeoff_svc.handler
@odoo_errors
def my_time_off(inputs: Me, config: dict, ctx: Context) -> TimeOff:
    e = employee(inputs.employee_email, ["name"])
    years = (today().year, today().year + 1)
    types = odoo.call("hr.leave.type", "search_read", [], fields=["name", "requires_allocation"])
    allocs = odoo.call("hr.leave.allocation", "search_read", [["employee_id", "=", e["id"]], ["state", "=", "validate"]],
                       fields=["holiday_status_id", "number_of_days", "date_from", "date_to"])
    leaves = odoo.call("hr.leave", "search_read", [["employee_id", "=", e["id"]],
                                                   ["request_date_from", ">=", f"{years[0]}-01-01"],
                                                   ["request_date_from", "<=", f"{years[1]}-12-31"]],
                       fields=["holiday_status_id", "request_date_from", "request_date_to", "number_of_days", "state", "name"],
                       order="request_date_from")
    balances = []
    for t in (t for t in types if t["requires_allocation"]):
        for y in years:
            got = sum(a["number_of_days"] for a in allocs if a["holiday_status_id"][0] == t["id"] and a["date_from"][:4] <= str(y)
                      and (not a["date_to"] or a["date_to"][:4] >= str(y)))
            mine = [lv for lv in leaves if lv["holiday_status_id"][0] == t["id"] and lv["request_date_from"][:4] == str(y)]
            taken = sum(lv["number_of_days"] for lv in mine if lv["state"] == "validate")
            waiting = sum(lv["number_of_days"] for lv in mine if lv["state"] in ("confirm", "validate1"))
            if got or taken or waiting:
                balances.append(Balance(type=t["name"], year=y, allocated=got, taken_or_planned=taken,
                                        waiting_approval=waiting, remaining=got - taken - waiting))
    return TimeOff(today=today().isoformat(), balances=balances,
                   requests=[Request(type=lv["holiday_status_id"][1], date_from=lv["request_date_from"],
                                     date_to=lv["request_date_to"], days=lv["number_of_days"],
                                     status=STATES.get(lv["state"], lv["state"]),
                                     description=(lv["name"] or "").replace(MARK, "").strip() or None)
                             for lv in leaves if lv["state"] != "cancel"],
                   no_allocation_needed=[t["name"] for t in types if not t["requires_allocation"]])


# ------------------------------------------------------------------------------------- request
class RequestIn(Me):
    leave_type: Literal["Paid Time Off", "Compensatory Days", "Unpaid", "Sick Time Off"] = Field(
        description="Paid Time Off (annual leave), Compensatory Days, Unpaid, or Sick Time Off")
    date_from: date = Field(description="First day off (YYYY-MM-DD)")
    date_to: date = Field(description="Last day off (YYYY-MM-DD), the same as date_from for one day")
    reason: str = Field("", max_length=200, description="A few words for the approver (optional)")
    confirmed: bool = Field(False, description="false: only check the request and describe it (dates with their "
                                               "weekdays, working days), to show the employee; true, once they "
                                               "agreed: create it")


class RequestOut(BaseModel):
    done: str = Field(description="What was done (or would be, when not confirmed), in a sentence")
    created: bool = Field(description="false: a preview, nothing was created")
    first_day: str = Field(description="e.g. Monday 4 January 2027")
    last_day: str
    days: float = Field(description="Working days (weekends and the office's days off excluded)")
    status: str
    approver: str | None
    url: str | None


request_svc = Service(name="hr.request_time_off", version="1.0.0", mode="sync", inputs=RequestIn, outputs=RequestOut,
                      title="Request time off", tags=TAGS, token=TOKEN,
                      description="A time-off request for the asking employee in Odoo. First call it with "
                                  "confirmed=false: it checks the request and describes it (weekdays, working days, "
                                  "approver) without creating it; once the employee agreed, call it again with "
                                  "confirmed=true to create it. It then waits for their approver's decision in Odoo. "
                                  "Odoo refuses it if the balance is too low or it overlaps another request.")


def working_days(calendar_id: int | None, start: date, end: date) -> int:
    """Days of the employee's working week between the dates (public holidays not counted out)."""
    week = {0, 1, 2, 3, 4}
    if calendar_id:
        att = odoo.call("resource.calendar.attendance", "search_read", [["calendar_id", "=", calendar_id]], fields=["dayofweek"])
        week = {int(a["dayofweek"]) for a in att} or week
    return sum(1 for i in range((end - start).days + 1) if (start + timedelta(days=i)).weekday() in week)


def long_date(d: date) -> str:
    return d.strftime("%A %-d %B %Y")


@request_svc.handler
@odoo_errors
def request_time_off(inputs: RequestIn, config: dict, ctx: Context) -> RequestOut:
    e = employee(inputs.employee_email, ["name", "leave_manager_id", "resource_calendar_id"])
    if inputs.date_to < inputs.date_from:
        raise ServiceError("date_to is before date_from", code="invalid_dates")
    if inputs.date_from < today() and inputs.leave_type != "Sick Time Off":
        raise ServiceError(f"{inputs.date_from} is in the past (today is {today()})", code="invalid_dates")
    typ = odoo.call("hr.leave.type", "search", [["name", "=", inputs.leave_type]], limit=1)
    if not typ:
        raise ServiceError(f"no time-off type {inputs.leave_type!r} in Odoo", code="unknown_type")
    approver = name(e["leave_manager_id"])
    period = long_date(inputs.date_from) + ("" if inputs.date_to == inputs.date_from else f" to {long_date(inputs.date_to)}")
    if not inputs.confirmed:
        days = working_days(e["resource_calendar_id"][0] if e["resource_calendar_id"] else None, inputs.date_from, inputs.date_to)
        return RequestOut(done=f"Not created yet: {inputs.leave_type} from {period}, {days} working days, to be "
                               f"approved by {approver or 'their approver'}. Ask the employee to confirm, then call "
                               "again with confirmed=true.", created=False, first_day=long_date(inputs.date_from),
                          last_day=long_date(inputs.date_to), days=days, status="not created", approver=approver, url=None)
    desc = f"{inputs.reason.strip() or inputs.leave_type} {MARK}"
    try:
        rid = odoo.call("hr.leave", "create", {"employee_id": e["id"], "holiday_status_id": typ[0], "name": desc,
                                               "request_date_from": inputs.date_from.isoformat(),
                                               "request_date_to": inputs.date_to.isoformat()})
    except OdooError as err:
        raise ServiceError(f"Odoo refused the request: {err}", code="refused")
    lv = odoo.read("hr.leave", [rid], ["number_of_days", "state"])[0]
    return RequestOut(done=f"{inputs.leave_type} requested for {period} ({lv['number_of_days']:g} days), "
                           f"{STATES.get(lv['state'], lv['state'])}" + (f" by {approver}" if approver else ""),
                      created=True, first_day=long_date(inputs.date_from), last_day=long_date(inputs.date_to),
                      days=lv["number_of_days"], status=STATES.get(lv["state"], lv["state"]), approver=approver,
                      url=odoo.link("hr.leave", rid))


# ------------------------------------------------------------------------------------ directory
class DirectoryIn(BaseModel):
    query: str = Field(min_length=2, description="A name, job title, department or office (Lyon, Riyadh)")


class Colleague(BaseModel):
    name: str
    job: str | None
    department: str | None
    office: str | None
    email: str | None
    manager: str | None


class DirectoryOut(BaseModel):
    colleagues: list[Colleague]


directory_svc = Service(name="hr.colleagues", version="1.0.0", mode="sync", inputs=DirectoryIn, outputs=DirectoryOut,
                        title="Company directory", tags=TAGS, token=TOKEN,
                        description="Finds colleagues by name, job title, department or office: their job, department, "
                                    "office, work e-mail and manager (no personal data).")


@directory_svc.handler
@odoo_errors
def colleagues(inputs: DirectoryIn, config: dict, ctx: Context) -> DirectoryOut:
    q = inputs.query.strip()
    rows = odoo.call("hr.employee", "search_read",
                     ["|", "|", "|", ["name", "ilike", q], ["job_title", "ilike", q], ["department_id.name", "ilike", q],
                      ["work_location_id.name", "ilike", q]],
                     fields=["name", "job_title", "department_id", "work_location_id", "work_email", "parent_id"],
                     limit=20, order="name")
    return DirectoryOut(colleagues=[Colleague(name=r["name"], job=r["job_title"] or None, department=name(r["department_id"]),
                                              office=(name(r["work_location_id"]) or "").replace(" office", "") or None,
                                              email=r["work_email"] or None, manager=name(r["parent_id"]))
                                    for r in rows if r["work_email"]])


SERVICES = {"profile": profile_svc, "time-off": timeoff_svc, "request": request_svc, "directory": directory_svc}

app = FastAPI(title="HR tools on Odoo")


@app.get("/health")
def health():
    return {"status": "ok", "services": {path: s.name for path, s in SERVICES.items()}}


for path, s in SERVICES.items():
    app.mount(f"/{path}", s.app)

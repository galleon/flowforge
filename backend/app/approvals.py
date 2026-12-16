"""Human approval: a built-in node that waits for a person's decision.

The node is a platform-owned service (adapter `builtin`), so the editor, validation and mappings
treat it like any other. The engine runs it itself: `approval_open` records a pending approval,
the workflow waits for the `flowforge.decided` signal (sent when someone decides) or for the
expiry timer, and `approval_close` records the outcome. The `approvals` row is the source of
truth: a decision and an expiry that race are settled by whichever updates the row first.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Approval, Role, Service, User

log = logging.getLogger(__name__)

APPROVAL = "approval"
DECISIONS = ("approved", "rejected", "expired")

MANIFEST: dict[str, Any] = {
    "contract_version": "1",
    "name": APPROVAL,
    "version": "1.0.0",
    "title": "Approval",
    "description": (
        "Waits for a person to approve or reject before the workflow goes on: the run pauses, the request "
        "appears in Approvals (and on the run page), and the decision becomes this node's outputs. "
        "Rejected: the nodes after it are skipped (or see on_reject)."
    ),
    "mode": "async",
    "tags": ["built-in", "human"],
    "input_schema": {
        "type": "object",
        "required": ["title"],
        "properties": {
            "title": {"type": "string", "title": "Title", "description": "What to approve, in one line (often a template)"},
            "details": {"type": ["string", "null"], "title": "Details",
                        "description": "More context for the reviewer, shown as written"},
            "data": {"title": "Data",
                     "description": "Data to review (any JSON), shown to the reviewer and returned as outputs.data"},
        },
    },
    "output_schema": {
        "type": "object",
        "required": ["approved", "decision"],
        "properties": {
            "approved": {"type": "boolean"},
            "decision": {"type": "string", "enum": list(DECISIONS)},
            "by": {"type": ["string", "null"], "description": "Who decided (e-mail); null when it expired"},
            "comment": {"type": ["string", "null"]},
            "decided_at": {"type": ["string", "null"], "format": "date-time"},
            "data": {"description": "The data as approved: edited by the reviewer when the node allows it"},
        },
    },
    "config_schema": {
        "type": "object",
        "properties": {
            "approvers": {"type": "array", "items": {"type": "string"}, "default": [], "title": "Approvers",
                          "description": "E-mail addresses of the editors or admins who may decide. Empty: any editor or "
                                         "admin"},
            "expires_after_h": {"type": "number", "minimum": 0, "default": 72, "title": "Expires after (hours)",
                                "description": "Then the request expires and on_expiry applies. 0: never"},
            "on_expiry": {"type": "string", "enum": ["reject", "approve"], "default": "reject", "title": "On expiry",
                          "description": "What an expired request counts as"},
            "on_reject": {"type": "string", "enum": ["skip", "continue", "fail"], "default": "skip", "title": "On reject",
                          "description": "skip: the nodes after this one are skipped, the run succeeds; continue: they "
                                         "run, and read outputs.approved; fail: the run fails"},
            "editable": {"type": "boolean", "default": False, "title": "Editable",
                         "description": "The reviewer may edit the data before approving"},
            "notify_url": {"type": ["string", "null"], "title": "Notify URL", "x-secret": True,
                           "description": "Posted {text, approval} when a request opens: a Slack or Teams incoming "
                                          "webhook, or your own endpoint"},
        },
    },
}

BUILTINS: dict[str, dict] = {APPROVAL: MANIFEST}


async def ensure_builtin_services(db: AsyncSession) -> None:
    """Register the built-in services (idempotent; updates their manifest to this code's)."""
    for name, manifest in BUILTINS.items():
        s = (await db.execute(select(Service).where(Service.name == name, Service.version == manifest["version"]))
             ).scalar_one_or_none()
        if s is None:
            s = Service(name=name, version=manifest["version"], owner_id=None, adapter="builtin")
            db.add(s)
        s.title, s.description, s.mode = manifest["title"], manifest["description"], manifest["mode"]
        s.tags, s.manifest, s.adapter = manifest["tags"], manifest, "builtin"
        s.adapter_config = {"name": name}
        s.last_health, s.last_checked_at = "ok", datetime.now(timezone.utc)
    await db.commit()


def settings(config: dict | None) -> dict:
    """The node's config with the defaults filled in."""
    props = MANIFEST["config_schema"]["properties"]
    out = {k: v.get("default") for k, v in props.items()}
    out.update({k: v for k, v in (config or {}).items() if k in props and v is not None})
    out["approvers"] = [a.strip().lower() for a in out.get("approvers") or [] if isinstance(a, str) and a.strip()]
    return out


def may_decide(user: User, a: Approval) -> bool:
    if user.role == Role.admin.value:
        return True
    if user.role != Role.editor.value:
        return False
    return not a.approvers or user.email.lower() in a.approvers


def outputs(a: Approval, on_expiry: str = "reject") -> dict:
    return {
        "approved": a.status == "approved" or (a.status == "expired" and on_expiry == "approve"),
        "decision": a.status if a.status in DECISIONS else "expired",
        "by": a.decided_by if a.status != "expired" else None,
        "comment": a.comment,
        "decided_at": a.decided_at.isoformat() if a.decided_at else None,
        "data": a.result_data if a.status == "approved" and a.editable else a.data,
    }


async def decide(db: AsyncSession, a: Approval, user: User | None, approve: bool, comment: str | None,
                 data: Any = None, *, data_given: bool = False) -> bool:
    """Record a decision if the request is still pending; True if this call decided it."""
    now = datetime.now(timezone.utc)
    values: dict[str, Any] = {"status": "approved" if approve else "rejected", "decided_at": now,
                              "decided_by_id": user.id if user else None, "decided_by": user.email if user else None,
                              "comment": (comment or "").strip() or None}
    if approve:
        values["result_data"] = data if (data_given and a.editable) else a.data
    res = await db.execute(update(Approval).where(Approval.id == a.id, Approval.status == "pending").values(**values))
    return res.rowcount == 1


async def expire(db: AsyncSession, approval_id: uuid.UUID, on_expiry: str) -> None:
    """The timer ran out: an expired request counts as approved or rejected (on_expiry); `status` says expired
    either way, `approved` follows on_expiry."""
    now = datetime.now(timezone.utc)
    await db.execute(update(Approval).where(Approval.id == approval_id, Approval.status == "pending").values(
        status="expired", decided_at=now, decided_by="expiry",
        comment="approved on expiry" if on_expiry == "approve" else None))

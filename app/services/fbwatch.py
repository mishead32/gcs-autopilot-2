"""Client feedback escalations, read from the feedback system's sheet.

The feedback system (Google Form -> "Form responses 1" -> the dashboard on
Vercel) raises a ticket for every complaint and keeps every ticket on the
sheet's "FB Tickets" tab, with its status:

    Escalated / Re-escalated            open, waiting for a resolution
    Resolved – Awaiting Parent/Client   a resolution was entered
    Closed – Satisfied / No Response    finished
    Not a Complaint / Duplicate         not an escalation at all

Every few minutes this reads that tab (read-only Google permission; nothing
here ever writes to the sheet) and:

  * records each escalated ticket once per level, so the Escalation report
    can count it, whatever its age;
  * for a ticket escalated after the watch was switched on and still open,
    makes a delegation task for the person it is escalated to (Santosh
    Ma'am), due within the resolution time, with the link that opens the
    ticket's resolution form in the feedback dashboard;
  * when the sheet shows the ticket resolved or closed, closes that task, so
    nobody is chased for work already done;
  * a ticket the client sent back as Not Satisfied comes back re-escalated
    at the next level, and gets a new task.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..models import (Branch, FeedbackTicket, FeedbackWatch, Priority, Task,
                      TaskComment, TaskSource, TaskStatus, User)
from . import mail, notify, sheets

READONLY = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
APP_URL = os.getenv("FEEDBACK_APP_URL",
                    "https://bips-feedback-escalation.vercel.app").rstrip("/")

# The Spa Kora feedback sheet and who its own emails go to today.
DEFAULTS = [  # label, dashboard company id, sheet, company name, emailed to
    ("Spa Kora", "spakora", "1i15JFAufvWbJajwXQSdjfpWlr7CSbapmsFRPRN9TyjM",
     "SPA KORA", "Amit Kumar, Deepmala"),
]

OPEN, RESOLVED, CLOSED, SKIP = "open", "resolved", "closed", "skip"

HEARTBEAT: dict = {"at": None, "made": 0, "closed": 0, "error": None, "passes": 0}


def status_kind(text: str) -> str:
    s = (text or "").strip().lower()
    if s.startswith("escalated") or s.startswith("re-escalated"):
        return OPEN
    if s.startswith("resolved"):
        return RESOLVED
    if s.startswith("closed"):
        return CLOSED
    return SKIP            # Not a Complaint, Duplicate, blank


# ------------------------------------------------------------------ setup ---
def ensure_watches(db: Session, org_id: int) -> list[FeedbackWatch]:
    have = list(db.scalars(select(FeedbackWatch).where(
        FeedbackWatch.org_id == org_id).order_by(FeedbackWatch.id)).all())
    if have:
        return have
    for label, code, sid, company, names in DEFAULTS:
        branch = db.scalar(select(Branch).where(
            Branch.org_id == org_id, Branch.name.ilike(company)))
        santosh = db.scalar(select(User).where(
            User.org_id == org_id, User.active.is_(True),
            User.name.ilike("santosh%")))
        have.append(FeedbackWatch(
            org_id=org_id, label=label, code=code, sheet_id=sid,
            branch_id=branch.id if branch else None,
            escalate_to_id=santosh.id if santosh else None,
            sheet_names=names, active=False))
    db.add_all(have)
    db.commit()
    return have


# ---------------------------------------------------------------- reading ---
def fetch(sheet_id: str, tab: str) -> list[list]:
    """The tab's cells, dates as Google's serial numbers. Replaced in tests."""
    import gspread
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_info(
        json.loads(sheets.SERVICE_ACCOUNT), scopes=READONLY)
    client = gspread.authorize(creds)
    ws = client.open_by_key(sheet_id).worksheet(tab)
    return ws.get_all_values(value_render_option="UNFORMATTED_VALUE")


def _when(v) -> datetime | None:
    """A serial number (the sheet's own time, IST), or dd/mm/yyyy text."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        if f > 1e11:                                   # epoch milliseconds
            return datetime.utcfromtimestamp(f / 1000) + timedelta(hours=5, minutes=30)
        return datetime(1899, 12, 30) + timedelta(days=f)
    s = str(v).strip()
    try:
        return _when(float(s))
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def parse(values: list[list]) -> list[dict]:
    """One record per ticket row, by header name, so a moved column is fine."""
    if not values:
        return []
    head = [str(h).strip().lower() for h in values[0]]

    def ix(*names):
        for n in names:
            if n in head:
                return head.index(n)
        return -1

    cols = {k: ix(*v) for k, v in {
        "id": ("ticket id",), "received": ("received on",),
        "name": ("parent name", "client name", "name"), "mobile": ("mobile",),
        "overall": ("overall",), "r2": ("teaching & learning",),
        "r3": ("environment & safety",), "improve": ("improvement feedback",),
        "suggest": ("suggestions",), "trigger": ("trigger",),
        "status": ("status",), "level": ("level",),
        "escalated": ("escalated on",), "token": ("token",),
        "resolution": ("resolution",), "resolved_by": ("resolved by",),
        "resolved": ("resolved on",), "closed": ("closed on",),
    }.items()}
    out = []
    for row in values[1:]:
        def g(k):
            i = cols[k]
            return row[i] if 0 <= i < len(row) else ""
        tid = str(g("id")).strip()
        if not tid:
            continue
        out.append({
            "ticket_id": tid,
            "received_on": _when(g("received")),
            "client": str(g("name")).strip()[:160],
            "mobile": str(g("mobile")).strip()[:40],
            "overall": _int(g("overall")),
            "r2": _int(g("r2")), "r3": _int(g("r3")),
            "improve": str(g("improve")).strip(),
            "suggest": str(g("suggest")).strip(),
            "trigger": str(g("trigger")).strip()[:160],
            "status": str(g("status")).strip()[:60],
            "level": _int(g("level")) or 1,
            "escalated_on": _when(g("escalated")),
            "token": str(g("token")).strip(),
            "resolution": str(g("resolution")).strip(),
            "resolved_by": str(g("resolved_by")).strip()[:160],
            "resolved_on": _when(g("resolved")),
            "closed_on": _when(g("closed")),
        })
    return out


# ------------------------------------------------------------------ tasks ---
def resolve_link(w: FeedbackWatch, r: dict) -> str:
    if not r.get("token"):
        return f"{APP_URL}/"
    return (f"{APP_URL}/resolve.html?c={quote(w.code)}&t={quote(r['ticket_id'])}"
            f"&k={quote(r['token'])}")


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _details(w: FeedbackWatch, r: dict, level: int) -> str:
    lines = [
        f"{w.label} client feedback escalated to you"
        + (f" again (level {level}: the client was not satisfied with the "
           f"earlier resolution)" if level > 1 else "") + ".",
        "",
        f"Ticket: {r['ticket_id']}",
        f"Client: {r['client'] or '—'}   Mobile: {r['mobile'] or '—'}",
        f"Feedback received: {r['received_on']:%d/%m/%Y %I:%M %p}" if r["received_on"] else "",
        f"Ratings: Overall {r['overall'] if r['overall'] is not None else '—'}/5"
        + (f", Therapist {r['r2']}/5" if r["r2"] is not None else "")
        + (f", Ambience & Hygiene {r['r3']}/5" if r["r3"] is not None else ""),
        f"Why escalated: {r['trigger'] or '—'}",
        "",
        "What the client said:",
        r["improve"] or "—",
    ]
    if r["suggest"]:
        lines += ["", "Suggestion:", r["suggest"]]
    lines += ["",
              "How to close this: enter the resolution in the feedback dashboard "
              "with this link. The task closes by itself when the dashboard "
              "shows the ticket resolved:",
              resolve_link(w, r)]
    return "\n".join(x for x in lines if x is not None)


def _make_task(db: Session, w: FeedbackWatch, r: dict, level: int,
               escalated: datetime) -> Task | None:
    doer = w.escalate_to
    if doer is None or not doer.active:
        return None
    boss = w.assigner or doer
    due = escalated + timedelta(hours=w.hours or 24)
    if due < clock.now():
        due = clock.now() + timedelta(hours=w.hours or 24)
    title = _clip(f"{w.label} feedback {r['ticket_id']}"
                  + (f" (L{level})" if level > 1 else "")
                  + f": {r['client'] or 'client'}"
                  + (f", Overall {r['overall']}/5" if r["overall"] is not None else "")
                  + f" — {r['improve'] or r['trigger']}", 250)
    high = (r["overall"] is not None and r["overall"] <= 2) or level > 1
    t = Task(org_id=w.org_id, branch_id=w.branch_id or doer.branch_id,
             title=title, details=_details(w, r, level),
             assigner_id=boss.id, doer_id=doer.id,
             priority=Priority.HIGH if high else Priority.MEDIUM,
             source=TaskSource.DELEGATION, due_at=due,
             requires_audit=False, requires_attachment=False)
    db.add(t)
    db.flush()
    db.add(TaskComment(task_id=t.id, author_id=boss.id, body=(
        f"Raised automatically from the {w.label} feedback dashboard "
        f"(ticket {r['ticket_id']}, level {level}).")))
    notify.queue_task_assigned(db, t)
    return t


def _email(w: FeedbackWatch, t: Task, r: dict, level: int) -> str:
    """Tell the person by email that a feedback task is theirs. Never raises."""
    doer = t.doer or w.escalate_to
    to = (doer.email or "").strip() if doer else ""
    if not mail.valid(to):
        return "not sent: no valid email address"
    first = doer.name.split()[0] if doer and doer.name else ""
    subject = (f"[{'Re-escalated' if level > 1 else 'Escalation'}] {w.label} client feedback "
               f"{r['ticket_id']} - {r['client'] or 'client'}"
               + (f", Overall {r['overall']}/5" if r["overall"] is not None else ""))
    body = (f"Dear {first} Ma'am,\n\n" if first.lower().startswith("santosh") else f"Dear {first},\n\n") \
        + t.details + (f"\n\nAutopilot task: {t.ref or t.id}, due {t.due_at:%d/%m/%Y %I:%M %p}."
                       "\n\nThanks & Regards,\nMIS Team.")
    ok, why = mail.send([to], subject, body)
    return "sent" if ok else f"not sent: {why}"[:300]


def _close_task(db: Session, w: FeedbackWatch, t: Task, r: dict, now: datetime):
    if t.status in (TaskStatus.COMPLETED, TaskStatus.SUBMITTED, TaskStatus.CANCELLED):
        return False
    by = r["resolved_by"] or "the feedback team"
    when = r["resolved_on"] or r["closed_on"] or now
    t.status = TaskStatus.COMPLETED
    t.submitted_at = t.submitted_at or now
    t.closed_at = now
    t.completion_note = _clip(
        f"Resolved in the feedback dashboard by {by} on {when:%d/%m/%Y %I:%M %p}: "
        f"{r['resolution'] or '(no text)'}", 2000)
    db.add(TaskComment(task_id=t.id, author_id=(w.assigner_id or t.assigner_id),
                       body="Closed automatically: the feedback dashboard shows "
                            f"this ticket as “{r['status']}”."))
    return True


def sync(db: Session, w: FeedbackWatch, records: list[dict],
         now: datetime | None = None) -> dict:
    """Bring the recorded tickets in line with the sheet. Commits."""
    now = now or clock.now()
    have = {(x.ticket_id, x.level): x for x in db.scalars(
        select(FeedbackTicket).where(FeedbackTicket.watch_id == w.id)).all()}
    made = closed = recorded = 0
    for r in records:
        kind = status_kind(r["status"])
        if kind == SKIP:
            continue
        level = max(1, r["level"])
        escalated = r["escalated_on"] or r["received_on"] or now
        row = have.get((r["ticket_id"], level))
        if row is None:
            # A level reached before we ever saw the ticket (e.g. level 2
            # on the first read) still counts its earlier levels as given a
            # resolution — a re-escalation only follows one.
            row = FeedbackTicket(
                org_id=w.org_id, watch_id=w.id, ticket_id=r["ticket_id"],
                level=level, escalated_on=escalated)
            db.add(row)
            have[(r["ticket_id"], level)] = row
            recorded += 1
        want = (w.active and w.start_from is not None
                and escalated >= w.start_from and kind == OPEN)
        if want and row.task_id is None:
            t = _make_task(db, w, r, level, escalated)
            if t is not None:
                row.task_id = t.id
                row.task = t
                row.to_name = w.escalate_to.name if w.escalate_to else None
                if w.email_on:
                    row.mail_status = _email(w, t, r, level)
                made += 1
        if not row.to_name:
            row.to_name = w.sheet_names or None
        row.client, row.mobile = r["client"] or row.client, r["mobile"] or row.mobile
        row.overall, row.trigger = r["overall"], r["trigger"] or row.trigger
        row.received_on = r["received_on"] or row.received_on
        row.sheet_status = r["status"]
        row.updated_at = now
        if kind in (RESOLVED, CLOSED):
            row.resolved_on = row.resolved_on or r["resolved_on"] or r["closed_on"] or now
            row.resolved_by = r["resolved_by"] or row.resolved_by
            if kind == CLOSED:
                row.closed_on = r["closed_on"] or row.closed_on or now
            if row.task is not None and _close_task(db, w, row.task, r, now):
                closed += 1
        # Lower levels of a re-escalated ticket were given a resolution.
        for (tid, lv), older in have.items():
            if tid == r["ticket_id"] and lv < level and older.resolved_on is None:
                older.resolved_on = escalated
                older.sheet_status = older.sheet_status or "Resolved"
                if older.task is not None:
                    _close_task(db, w, older.task, {**r, "status": "Resolved, then re-escalated",
                                                     "resolved_on": escalated}, now)
    w.last_read_at, w.last_error = now, None
    w.last_note = (f"{len(records)} ticket row(s) read; {recorded} new, "
                   f"{made} task(s) made, {closed} task(s) closed")[:300]
    db.commit()
    return {"ok": True, "read": len(records), "recorded": recorded,
            "made": made, "closed": closed}


def read_watch(db: Session, w: FeedbackWatch, now: datetime | None = None) -> dict:
    now = now or clock.now()
    if not w.sheet_id:
        return {"ok": False, "why": "No sheet is set."}
    if not sheets.SERVICE_ACCOUNT:
        return {"ok": False, "why": "No Google credential is set on the server."}
    try:
        values = fetch(w.sheet_id, w.tab or "FB Tickets")
    except Exception as exc:                          # noqa: BLE001
        why = f"{type(exc).__name__}: {exc}"[:300]
        if "403" in why or "PERMISSION" in why.upper():
            why = ("Google refused: share the sheet (Viewer) with the address "
                   "shown on this page. " + why)
        w.last_error, w.last_read_at = why, now
        db.commit()
        return {"ok": False, "why": why}
    return sync(db, w, parse(values), now)


def run_all(db: Session, now: datetime | None = None) -> dict:
    """Every switched-on watch that is due. Called by the background loop."""
    now = now or clock.now()
    tot = {"made": 0, "closed": 0}
    for w in db.scalars(select(FeedbackWatch).where(
            FeedbackWatch.active.is_(True))).all():
        if w.last_read_at and now - w.last_read_at < timedelta(minutes=w.every_min or 10):
            continue
        got = read_watch(db, w, now)
        if got.get("ok"):
            tot["made"] += got["made"]
            tot["closed"] += got["closed"]
    return tot

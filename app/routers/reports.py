"""Reports — one place management can pull any figure from.

Six reports, every one of them filtered the same way (from date, to date,
branch, employee, priority), so nobody has to learn a different set of
controls for each:

  1. Delegation — pending and completed
  2. Checklist  — pending and completed
  3. FMS        — pending and completed
  4. Follow-ups — pending and completed, across all three
  5. Audit      — pending and completed, across all three
  6. EM score   — person-wise and branch-wise

Two rules run through all of them:

  * A pending task is filtered on its PLANNED date, a completed one on the
    date it was CLOSED. Filtering both on one column is the usual way this
    kind of report ends up quietly wrong.
  * Nobody sees a row they could not already see on the task list. The same
    visibility rules apply here as everywhere else.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import select, or_, func
from sqlalchemy.orm import Session, selectinload

from .. import clock
from .. import search
from ..db import get_db
from ..deps import current_user, require_right
from ..models import (
    Task, TaskStatus, TaskSource, User, Role, Right, Branch, Followup,
    AuditState, AUDIT_LABELS, Priority, PRIORITY_ORDER, PARKED_STATES,
    Flow, FlowInstance,
)
from ..services import mail, scoring, xlsx
from ..templating import templates

router = APIRouter()

OPEN_STATES = (TaskStatus.PENDING, TaskStatus.IN_PROGRESS,
               TaskStatus.REJECTED, TaskStatus.REOPENED)

# Finished by the doer — closed outright, or submitted and waiting on an
# auditor. Both belong under "completed" in a report about how much work got
# done; the audit columns beside it say how much of it has been checked.
FINISHED_STATES = (TaskStatus.SUBMITTED, TaskStatus.COMPLETED)

# The three kinds of work, in the order they appear everywhere else.
SOURCES = {
    "delegation": {"src": TaskSource.DELEGATION, "label": "Delegation",
                   "blurb": "One-off tasks somebody assigned"},
    "checklist": {"src": TaskSource.RECURRING, "label": "Checklist",
                  "blurb": "Repeating tasks from a checklist rule"},
    "fms": {"src": TaskSource.FLOW, "label": "FMS",
            "blurb": "Steps inside a flow"},
}
SOURCE_OF = {v["src"]: k for k, v in SOURCES.items()}

# Which desk chases which sources — same split as the Follow-ups page.
DESKS = {
    "ea": {"label": "EA — Delegation", "short": "EA",
           "right": Right.FOLLOWUP_DELEGATION,
           "sources": (TaskSource.DELEGATION,)},
    "pc": {"label": "PC — Checklist & FMS", "short": "PC",
           "right": Right.FOLLOWUP_CHECKLIST_FMS,
           "sources": (TaskSource.RECURRING, TaskSource.FLOW)},
}

MAX_DAYS = 92          # one page of day rows stays readable


# ------------------------------------------------------------- filters ----
def _day(raw: str) -> date | None:
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date() if raw.strip() else None
    except ValueError:
        return None


# The three dates a report window can mean. Same words as the task list, so
# "planned date" is one idea in this software rather than two.
BASIS_CHOICES = [
    ("due_at", "Planned date"),
    ("finished_at", "Completion date"),
    ("created_at", "Assigned date"),
]
BASIS_LABELS = dict(BASIS_CHOICES)


def _basis_col(name: str):
    """A task waiting on an auditor has no closed_at yet, only submitted_at.
    Both are finished as far as the doer is concerned, so "completion date"
    means whichever of the two exists."""
    if name == "finished_at":
        return func.coalesce(Task.closed_at, Task.submitted_at)
    return getattr(Task, name)


@dataclass
class Filters:
    """Everything the filter bar collects, already validated."""
    date_from: date | None = None
    date_to: date | None = None
    branch_id: int | None = None
    doer_id: int | None = None
    priority: str = ""
    state: str = ""
    q: str = ""            # free-text search over the task and its details
    # Which date the window applies to. Planned by default: "show me
    # October" nearly always means the work October was promised, and the
    # report quietly answering a different question is worse than making
    # somebody pick.
    basis: str = "due_at"
    # A report with its own set of dates (the escalation report) names them
    # here; None means the usual planned / completion / assigned.
    labels: dict | None = None

    branches: list = field(default_factory=list)
    doers: list = field(default_factory=list)
    path: str = "/reports"
    hidden: dict = field(default_factory=dict)
    # Values a report's own extra controls carry (inside the filter form,
    # so not written as hidden inputs), kept on every link the page makes.
    extra: dict = field(default_factory=dict)

    # --- what the template needs ---------------------------------------
    @property
    def f_from(self) -> str:
        return self.date_from.isoformat() if self.date_from else ""

    @property
    def f_to(self) -> str:
        return self.date_to.isoformat() if self.date_to else ""

    @property
    def active(self) -> bool:
        return bool(self.date_from or self.date_to or self.branch_id
                    or self.doer_id or self.priority or self.q or self.extra)

    @property
    def clear_url(self) -> str:
        qs = urlencode(self.hidden)
        return f"{self.path}?{qs}" if qs else self.path

    def url(self, **over) -> str:
        """This page's URL with a few filter values changed.

        path= points the same filters at a DIFFERENT report, which is how
        the EM score links through to the tasks behind one of its figures
        without the dates or the employee being retyped.
        """
        path = over.pop("path", None) or self.path
        q = dict(self.hidden)
        q.update(self.extra)
        q.update({"date_from": self.f_from, "date_to": self.f_to,
                  "branch": self.branch_id or "", "doer": self.doer_id or "",
                  "priority": self.priority, "state": self.state,
                  "q": self.q, "basis": self.basis})
        q.update(over)
        q = {k: v for k, v in q.items() if v not in ("", None)}
        return f"{path}?{urlencode(q)}"

    @property
    def presets(self) -> list[tuple[str, str, bool]]:
        """Quick ranges. Every one sets BOTH ends — there is no single-day
        filter anywhere in the reports."""
        today = clock.today()
        out = []
        for label, back in (("Today", 0), ("Last 7 days", 6),
                            ("Last 30 days", 29), ("Last 90 days", 89)):
            start = today - timedelta(days=back)
            on = self.date_from == start and self.date_to == today
            out.append((label, self.url(date_from=start.isoformat(),
                                        date_to=today.isoformat()), on))
        return out

    @property
    def summary(self) -> str:
        bits = []
        if self.date_from and self.date_to:
            bits.append(f"{self.date_from:%d/%m/%Y} to {self.date_to:%d/%m/%Y}")
        elif self.date_from:
            bits.append(f"from {self.date_from:%d/%m/%Y}")
        elif self.date_to:
            bits.append(f"up to {self.date_to:%d/%m/%Y}")
        else:
            bits.append("all dates")
        if self.branch_id:
            b = next((b for b in self.branches if b.id == self.branch_id), None)
            if b:
                bits.append(b.name)
        if self.doer_id:
            d = next((d for d in self.doers if d.id == self.doer_id), None)
            if d:
                bits.append(d.name)
        if self.priority:
            bits.append(f"{self.priority} priority")
        if self.q:
            bits.append(f'matching "{self.q}"')
        if self.date_from or self.date_to:
            bits.append(f"on {(self.labels or BASIS_LABELS).get(self.basis, 'planned date').lower()}")
        return " · ".join(bits)


def build_filters(db: Session, user: User, path: str, date_from: str, date_to: str,
                  branch: str, doer: str, priority: str = "", state: str = "",
                  hidden: dict | None = None, default_days: int | None = None,
                  q: str = "", basis: str = "") -> Filters:
    """Validate the query string once, for every report.

    A branch the viewer cannot see, or an employee who is not in the branch
    they picked, is dropped rather than refused — the filter bar is a
    convenience, not a security boundary, and the queries below are scoped
    separately.
    """
    branches = scoring.visible_branches(db, user)
    allowed = {b.id for b in branches}

    branch_id = int(branch) if branch.strip().isdigit() else None
    if branch_id is not None and branch_id not in allowed:
        branch_id = None
    if branch_id is None and len(branches) == 1:
        branch_id = branches[0].id          # one visible branch — pin to it

    doers = scoring.selectable_doers(db, user, branch_id)
    doer_id = int(doer) if doer.strip().isdigit() else None
    # Checked against everybody the viewer may see, not only the chosen
    # company's list: a person's score does not depend on the company
    # picked beside it, so picking both must not quietly drop the person.
    if doer_id is not None and doer_id not in {
            d.id for d in scoring.selectable_doers(db, user, None)}:
        doer_id = None

    start, end = _day(date_from), _day(date_to)
    if start and end and start > end:
        start, end = end, start             # typed the wrong way round
    if start is None and end is None and default_days:
        end = clock.today()
        start = end - timedelta(days=default_days - 1)

    pr = priority.strip().lower()
    if pr not in ("high", "medium", "low"):
        pr = ""

    return Filters(date_from=start, date_to=end, branch_id=branch_id,
                   doer_id=doer_id, priority=pr, state=state.strip().lower(),
                   q=search.clean(q),
                   basis=basis if basis in BASIS_LABELS else "due_at",
                   branches=branches, doers=doers, path=path,
                   hidden=hidden or {})


# ---------------------------------------------------------- task queries ---
def _scoped(user: User, q):
    """Who sees which rows in a report.

    The default for an ordinary doer is their OWN work and nothing else —
    the reports are open to everybody precisely because they are scoped. The
    'See everyone's reports' right is what widens that to the company; until
    it is ticked, a doer opening the Delegation report sees only their own
    delegation tasks.
    """
    q = q.where(Task.org_id == user.org_id)
    if user.has(Right.VIEW_ALL_REPORTS):
        return q
    if user.role in (Role.OWNER, Role.ADMIN) or user.has(Right.VIEW_ALL_BRANCHES):
        return q
    if user.role == Role.MANAGER:
        return q.where(or_(Task.branch_id == user.branch_id,
                           Task.doer_id == user.id,
                           Task.assigner_id == user.id))
    return q.where(or_(Task.doer_id == user.id, Task.assigner_id == user.id))


def _apply_common(q, f: Filters):
    if f.branch_id:
        q = q.where(Task.branch_id == f.branch_id)
    if f.doer_id:
        q = q.where(Task.doer_id == f.doer_id)
    if f.priority:
        q = q.where(Task.priority == Priority(f.priority))
    if f.q:
        # The same search as the task list: the reference exactly, or the
        # words anywhere in the task's name or its details.
        q = q.where(or_(func.upper(Task.ref) == f.q.upper().replace(" ", ""),
                        search.clause([Task.title, Task.details], f.q)))
    return q


def _between(q, col, f: Filters):
    if f.date_from:
        q = q.where(col >= datetime.combine(f.date_from, datetime.min.time()))
    if f.date_to:
        # the whole end day, not up to midnight of it
        q = q.where(col <= datetime.combine(f.date_to, datetime.max.time()))
    if f.date_from or f.date_to:
        q = q.where(col.is_not(None))
    return q


def _finished_at(t: Task):
    """When the doer finished it — closed if it is closed, otherwise sent."""
    return t.closed_at or t.submitted_at


def _sorted(rows: list[Task], by_close: bool = False) -> list[Task]:
    if by_close:
        return sorted(rows, key=lambda t: _finished_at(t) or t.due_at, reverse=True)
    return sorted(rows, key=lambda t: (PRIORITY_ORDER.get(t.priority, 9), t.due_at))


def _weight(rows) -> int:
    return sum(t.weight for t in rows)


# ================================================================ index ====
REPORT_CARDS = [
    {"key": "delegation", "url": "/reports/tasks?source=delegation",
     "title": "1 · Delegation", "desc": "Pending and completed delegation tasks."},
    {"key": "checklist", "url": "/reports/tasks?source=checklist",
     "title": "2 · Checklist", "desc": "Pending and completed checklist tasks."},
    {"key": "fms", "url": "/reports/tasks?source=fms",
     "title": "3 · FMS", "desc": "Pending and completed FMS steps."},
    {"key": "followups", "url": "/reports/followups", "desk": True,
     "title": "4 · Follow-ups", "desc": "Follow-up pending and completed — FMS, Checklist, Delegation."},
    {"key": "audit", "url": "/reports/audit",
     "title": "5 · Audit", "desc": "Audit pending and completed — FMS, Checklist, Delegation."},
    {"key": "score", "url": "/reports/score", "all_reports": True,
     "title": "6 · EM score", "desc": "Person-wise and branch-wise, with the full breakdown."},
    # The odd one out, and listed here because this is where people look
    # for it. Every report above counts work that exists; this one counts
    # work that does not — a flow whose start form nobody has filled in.
    # Behind the same right as the ladder, because it is read by the people
    # the ladder is read by and names no individual doer at all.
    {"key": "quiet", "url": "/reports/fms-entries", "manage_user": True,
     "title": "7 · FMS working status",
     "desc": "Which FMS are not working: no first entry for some days and "
             "steps overdue but not marked — the report emailed each morning."},
    {"key": "escalations", "url": "/reports/escalations",
     "title": "8 · Escalations",
     "desc": "Every escalation — overdue tasks, client feedback and pending "
             "calls — how many were escalated and how many resolved, by date, "
             "escalated to, escalated for, company and employee."},
]


@router.get("/reports", response_class=HTMLResponse)
def index(request: Request, user: User = Depends(current_user)):
    cards = [c for c in REPORT_CARDS
             if (not c.get("all_reports") or user.can_see_all_reports)
             and (not c.get("manage_user") or user.has(Right.MANAGE_USER))
             and (not c.get("desk")
                  or user.can_see_all_reports or user.can_follow_up)]
    return templates.TemplateResponse(request, "reports_index.html",
                                      {"user": user, "cards": cards})


# ============================================ 7 · FMS nobody is starting ===
# The odd one out, and the reason it sits here rather than with the
# escalation settings it was first built beside: every other report on
# this menu counts work that EXISTS, and people looked for this one here.
# It counts work that does not — a flow whose start form nobody has
# filled in, which raises no overdue task because no task was created.

@router.get("/reports/fms-entries", response_class=HTMLResponse)
def fms_entries(request: Request, on: str = "", gap: str = "",
                company: str = "", by: str = "company", export: str = "",
                show: str = "",
                user: User = Depends(require_right(Right.MANAGE_USER)),
                db: Session = Depends(get_db)):
    """Flows with no new entry — as at today, or as at any past day.

    The date is the point of having it as a report rather than only as
    an email. The email says what this morning looks like and is gone;
    this answers "what did it look like on the 4th", which is the
    question asked in a meeting a week later. Runs started after that
    day are ignored and a flow that did not exist yet is left out, so
    the page gives the answer the report WOULD have given, not today's
    answer with an old date written at the top.
    """
    from ..services import quietflows
    from ..models import Organization

    org = db.scalar(select(Organization).where(Organization.id == user.org_id))
    today = clock.today()
    try:
        day = date.fromisoformat(on) if on else today
    except ValueError:
        day = today
    # Not into the future: there is nothing to say about a day that has
    # not happened, and a date typed with the wrong year reads as a bug.
    day = min(day, today)
    try:
        threshold = max(1, min(90, int(str(gap).strip()))) if gap else None
    except ValueError:
        threshold = None
    limit = org.quiet_gap if threshold is None else threshold

    show = quietflows.clean_show(show)
    rows = quietflows.gaps(db, org, day, limit, show)
    pick = (company or "").strip()
    if pick.isdigit():
        rows = [g for g in rows if g.branch and g.branch.id == int(pick)]
    else:
        pick = ""

    if xlsx.wants(export):
        # One tab per company, with everything together on the first.
        #
        # The point of the file is that it gets forwarded: the person who
        # runs one office should be sent their own tab, not a list of
        # eighty-six lines of which four are theirs. The first tab stays
        # whole so the group picture is not lost.
        note = (f"As at {day:%d/%m/%Y} · {quietflows.SHOWS[show]} · "
                f"{limit} working day(s). One row per flow and company; "
                "working days for that company, so its own Sundays and "
                "holidays are not counted.")
        cols = [
            ("Sno", lambda r: r[0]),
            ("FMS name", lambda r: r[1].flow.name),
            ("Company", lambda r: r[1].company),
            ("No. of days first entry not made", lambda r: r[1].days),
            ("No. of steps overdue but not marked", lambda r: r[1].overdue),
        ]
        number = lambda lines: list(enumerate(lines, 1))
        every = sorted(rows, key=lambda g: (g.company.lower(), -g.days,
                                            (g.flow.name or "").lower()))
        sheets = [("All companies", cols, number(every), note)]
        for name, lines in quietflows.by_company(rows):
            # The company is the tab's name, so repeating it in every row
            # of that tab is a column of the same word eighty times.
            sheets.append((name, [c for c in cols if c[0] != "Company"],
                           number(lines),
                           f"{name} — {len(lines)} FMS line(s). "
                           + note))
        name = ("fms-working-status" if day == today
                else f"fms-working-status-as-at-{day:%d-%m-%Y}")
        return xlsx.book(name, sheets)

    branches = db.scalars(
        select(Branch).where(Branch.org_id == user.org_id)
        .order_by(Branch.name)).all()
    # The email text is only built for today. On a past day there is
    # nothing to send — an email about the 4th would arrive claiming to
    # be this morning's — so building it would cost a second pass over
    # every flow to produce something the page then hides.
    subject = body = body_html = ""
    if day == today:
        subject, body, body_html = quietflows.compose(
            db, org, day, threshold=limit, show=show)[1:]
    to, cc = quietflows.recipients(org)
    grouped = "flow" if by == "flow" else "company"
    return templates.TemplateResponse(request, "report_fms_entries.html", {
        "user": user, "org": org, "rows": rows, "by": grouped,
        "groups": (quietflows.by_flow(rows) if grouped == "flow"
                   else quietflows.by_company(rows)),
        "subject": subject, "body": body, "body_html": body_html,
        "to": to, "cc": cc, "today": today, "day": day, "on": day.isoformat(),
        "is_today": day == today, "threshold": limit,
        "show": show, "shows": quietflows.SHOWS,
        "branches": branches, "company": pick,
        "covered": len(quietflows.covered(db, user.org_id)),
        "mail_on": mail.enabled(), "mail_status": mail.status(),
    })


# ================================================= 1-3 · tasks by source ===
@router.get("/reports/tasks", response_class=HTMLResponse)
def task_report(request: Request, source: str = "delegation",
                date_from: str = "", date_to: str = "", branch: str = "",
                doer: str = "", priority: str = "", state: str = "pending",
                q: str = "", basis: str = "", export: str = "",
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    if source not in SOURCES:
        raise HTTPException(404, "Unknown report. Pick one from the Reports page.")
    cfg = SOURCES[source]
    src = cfg["src"]

    f = build_filters(db, user, "/reports/tasks", date_from, date_to, branch,
                      doer, priority, state, hidden={"source": source},
                      q=q, basis=basis)
    if f.state not in ("pending", "completed", "overdue", "today", "upcoming",
                       "with_auditor", "audit_pending", "audit_done", "false",
                       "all"):
        f.state = "pending"

    # Every row prints its doer, its branch and — for an FMS step — the
    # name of the flow it belongs to and how many steps that flow has.
    # Fetched here in four queries; left to the template it was two per
    # row, which on the FMS report with a few hundred steps was 218
    # questions to draw one page.
    base = _apply_common(
        _scoped(user, select(Task)).where(Task.source == src)
        .options(selectinload(Task.doer), selectinload(Task.branch),
                 selectinload(Task.flow_step),
                 selectinload(Task.flow_instance)
                 .selectinload(FlowInstance.flow)
                 .selectinload(Flow.steps)),
        f)

    # Both halves are filtered on the SAME date — whichever the person chose,
    # planned by default. It used to filter pending work on its planned date
    # and finished work on the date it was finished, which meant one report
    # answered two different questions at once and the totals could not be
    # reconciled with anything.
    col = _basis_col(f.basis)
    pending = list(db.scalars(
        _between(base.where(Task.status.in_(OPEN_STATES)), col, f)).all())
    completed = list(db.scalars(
        _between(base.where(Task.status.in_(FINISHED_STATES)), col, f)).all())

    now = clock.now()
    today = clock.today()
    # Pending work, split the way anybody actually reads a list of it: what
    # is already late, what is for today, and what is still ahead. One
    # number for all three says how much there is and nothing about whether
    # anybody is behind.
    #
    # is_overdue rather than a bare date comparison, so this is the same
    # rule that turns a row red everywhere else — and so an FMS step whose
    # turn has not come round is never called late for a date that is only
    # a plan.
    overdue = [t for t in pending if t.is_overdue]
    due_today = [t for t in pending if not t.is_overdue
                 and t.due_at.date() == today]
    # The REMAINDER, deliberately, rather than "planned for a later day".
    #
    # An FMS step whose turn has not come is never overdue however old
    # its planned date is — the date is a plan, and a slow run can leave
    # it weeks in the past while nobody has been asked for anything. Ask
    # for "a later day" and that step is in none of the three buckets:
    # the page then says 185 pending and shows 3 + 14 + 163, and a total
    # that does not add up is a page people stop trusting.
    upcoming = [t for t in pending if not t.is_overdue
                and t.due_at.date() != today]
    on_time = [t for t in completed if t.was_on_time]

    # The audit picture, over everything in the window rather than only the
    # finished half: a task can be flagged for audit before it is closed, and
    # a false mark sends the task back to the doer, so it is open again.
    everything = pending + completed
    audit_pending = [t for t in everything if t.audit_state == AuditState.PENDING]
    audit_done = [t for t in everything if t.audit_state == AuditState.COMPLETED]
    false_marks = [t for t in everything if t.false_marked]
    # Finished by the doer, not yet checked by anybody.
    #
    # It counts as completed — the doer did their part, and holding their
    # score hostage to an audit queue would be measuring the auditor. But
    # with no bucket of its own it was invisible: three flows plainly mid-
    # run, and a report saying nothing was pending, because every live step
    # happened to be sitting with an auditor.
    with_auditor = [t for t in completed if t.status == TaskStatus.SUBMITTED]

    rows = {"pending": _sorted(pending), "overdue": _sorted(overdue),
            "today": _sorted(due_today), "upcoming": _sorted(upcoming),
            "with_auditor": _sorted(with_auditor, by_close=True),
            "completed": _sorted(completed, by_close=True),
            "audit_pending": _sorted(audit_pending),
            "audit_done": _sorted(audit_done, by_close=True),
            "false": _sorted(false_marks),
            "all": _sorted(pending) + _sorted(completed, by_close=True)}[f.state]

    total = len(pending) + len(completed)

    # The Excel version of whichever tab is open, filtered exactly as the
    # page is. A second tab carries the figures above it, so the file can be
    # sent on without the numbers having to be retyped into the covering mail.
    if xlsx.wants(export):
        summary = [
            ("Pending", len(pending), f"{_weight(pending)} score weight"),
            ("Overdue", len(overdue), "of the pending tasks"),
            ("Due today", len(due_today), "of the pending tasks"),
            ("Upcoming", len(upcoming), "of the pending tasks"),
            ("With the auditor", len(with_auditor),
             "finished by the doer, not yet checked"),
            ("Completed", len(completed), f"{_weight(completed)} score weight"),
            ("Completion rate", f"{round(len(completed) / total * 100, 1) if total else 0.0}%",
             f"{round(len(on_time) / len(completed) * 100, 1) if completed else 0.0}% on time"),
            ("Audit pending", len(audit_pending),
             f"{len(with_auditor)} of them finished and waiting"),
            ("Audit completed", len(audit_done), "checked and signed off"),
            ("False marking", len(false_marks), "-10 each on the doer's score"),
        ]
        return xlsx.book(f"{source}-report-{f.state}", [
            (f"{cfg['label']} — {f.state.replace('_', ' ')}",
             xlsx.task_columns(), rows, f.summary),
            ("Summary", [("Figure", lambda r: r[0]), ("Value", lambda r: r[1]),
                         ("Note", lambda r: r[2])], summary, f.summary),
        ])

    return templates.TemplateResponse(request, "report_tasks.html", {
        "user": user, "f": f, "cfg": cfg, "source": source, "rows": rows,
        "counts": {"pending": len(pending), "completed": len(completed),
                   "overdue": len(overdue), "today": len(due_today),
                   "upcoming": len(upcoming),
                   "with_auditor": len(with_auditor), "all": total,
                   "audit_pending": len(audit_pending),
                   "audit_done": len(audit_done),
                   "false": len(false_marks)},
        "with_auditor": len(with_auditor),
        "weights": {"pending": _weight(pending), "completed": _weight(completed)},
        "rate": round(len(completed) / total * 100, 1) if total else 0.0,
        "on_time_rate": round(len(on_time) / len(completed) * 100, 1) if completed else 0.0,
    })


# ==================================================== 4 · follow-up report ==
def _followup_rows(db: Session, user: User, f: Filters) -> dict:
    """Day-by-day: how many tasks were open, how many were chased.

    'Open on that day' rather than 'open right now', so last week's figures
    do not shrink as work gets closed today. Everything is fetched in two
    queries and split up in Python — a query per day would be 180 of them.
    """
    end = f.date_to or clock.today()
    start = f.date_from or (end - timedelta(days=6))
    if (end - start).days > MAX_DAYS:
        start = end - timedelta(days=MAX_DAYS)

    span_end = datetime.combine(end, datetime.max.time())
    q = _apply_common(_scoped(user, select(Task)).where(
        Task.due_at <= span_end,
        Task.status.not_in(PARKED_STATES)), f)
    tasks = list(db.scalars(q).all())
    by_id = {t.id: t for t in tasks}

    ticks = list(db.scalars(select(Followup).where(
        Followup.org_id == user.org_id,
        Followup.day >= start, Followup.day <= end)).all())
    ticked: dict[date, set[int]] = {}
    who: dict[date, set[str]] = {}
    for t in ticks:
        if t.task_id not in by_id:
            continue
        ticked.setdefault(t.day, set()).add(t.task_id)
        if t.by:
            who.setdefault(t.day, set()).add(t.by.name.split()[0])

    days, d = [], end
    while d >= start:
        day_end = datetime.combine(d, datetime.max.time())
        open_today = [t for t in tasks
                      if t.due_at <= day_end
                      and (t.closed_at is None or t.closed_at > day_end)]
        row = {"day": d, "desks": {}, "who": ", ".join(sorted(who.get(d, ())))}
        for key, cfg in DESKS.items():
            mine = [t for t in open_today if t.source in cfg["sources"]]
            done = len([t for t in mine if t.id in ticked.get(d, ())])
            row["desks"][key] = {"due": len(mine), "done": done,
                                 "missed": len(mine) - done}
        days.append(row)
        d -= timedelta(days=1)

    totals = {k: {"due": 0, "done": 0, "missed": 0} for k in DESKS}
    for row in days:
        for k, v in row["desks"].items():
            for fld in ("due", "done", "missed"):
                totals[k][fld] += v[fld]
    grand = {fld: sum(totals[k][fld] for k in DESKS)
             for fld in ("due", "done", "missed")}
    grand["rate"] = round(grand["done"] / grand["due"] * 100, 1) if grand["due"] else 0.0
    for k in DESKS:
        t = totals[k]
        t["rate"] = round(t["done"] / t["due"] * 100, 1) if t["due"] else 0.0

    return {"days": days, "totals": totals, "grand": grand,
            "start": start, "end": end}


@router.get("/reports/followups", response_class=HTMLResponse)
def followup_report(request: Request, date_from: str = "", date_to: str = "",
                    branch: str = "", doer: str = "", priority: str = "",
                    export: str = "",
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    # This one is about how well OTHER people chased the work, so it is for
    # management and for the two people who do the chasing — not for every
    # doer. The other reports only ever show a person their own work.
    if not (user.can_see_all_reports or user.can_follow_up):
        raise HTTPException(
            403, "The follow-up report is about how other people are being "
                 "chased, so it needs the \u201cSee everyone\u2019s reports\u201d right "
                 "(or the PC / EA right). Ask an admin to tick it on your user. "
                 "Your own tasks are on the Dashboard and under My Tasks.")

    f = build_filters(db, user, "/reports/followups", date_from, date_to,
                      branch, doer, priority, default_days=7)
    data = _followup_rows(db, user, f)

    if xlsx.wants(export):
        # One row per day, the two desks side by side — the same shape as the
        # table on screen, because that is the shape people already read.
        cols = [("Date", lambda r: r["day"])]
        for key, cfg in DESKS.items():
            cols += [
                (f"{cfg['short']} due", lambda r, k=key: r["desks"][k]["due"]),
                (f"{cfg['short']} chased", lambda r, k=key: r["desks"][k]["done"]),
                (f"{cfg['short']} missed", lambda r, k=key: r["desks"][k]["missed"]),
            ]
        cols += [
            ("Total due", lambda r: sum(d["due"] for d in r["desks"].values())),
            ("Total chased", lambda r: sum(d["done"] for d in r["desks"].values())),
            ("Total missed", lambda r: sum(d["missed"] for d in r["desks"].values())),
            ("Chased by", lambda r: r["who"]),
        ]
        return xlsx.one("followup-report", "Follow-ups", cols, data["days"],
                        f.summary)

    staff = db.scalars(select(User).where(User.org_id == user.org_id,
                                          User.active.is_(True))).all()
    # Only people the right was explicitly ticked for. Owners and admins hold
    # every right implicitly, and listing them all as "the PC" says nothing.
    desk_people = {
        k: [u.name for u in staff
            if cfg["right"].value in u.right_set
            and u.role not in (Role.OWNER, Role.ADMIN)]
        for k, cfg in DESKS.items()
    }
    return templates.TemplateResponse(request, "report_followups.html", {
        "user": user, "f": f, "desks": DESKS, "desk_people": desk_people, **data,
    })


# ======================================================== 5 · audit report ==
@router.get("/reports/audit", response_class=HTMLResponse)
def audit_report(request: Request, date_from: str = "", date_to: str = "",
                 branch: str = "", doer: str = "", priority: str = "",
                 state: str = "pending", q: str = "", basis: str = "",
                 export: str = "",
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    f = build_filters(db, user, "/reports/audit", date_from, date_to, branch,
                      doer, priority, state, q=q, basis=basis)
    if f.state not in ("pending", "completed", "waiting", "not_required", "all"):
        f.state = "pending"

    base = _between(_apply_common(_scoped(user, select(Task)), f),
                    _basis_col(f.basis), f)
    tasks = list(db.scalars(base).all())

    # source key -> {pending, completed, waiting, not_required, total}
    # "waiting" is work that needs an audit but the employee has not finished
    # it yet, so nobody can audit it. It is counted, never called pending.
    AUDIT_FIELDS = ("pending", "completed", "waiting", "not_required", "total")
    grid = {k: {fld: 0 for fld in AUDIT_FIELDS} for k in SOURCES}
    for t in tasks:
        key = SOURCE_OF.get(t.source)
        if key is None:
            continue
        bucket = t.audit_state.value
        if bucket in grid[key]:
            grid[key][bucket] += 1
        grid[key]["total"] += 1
    grand = {fld: sum(grid[k][fld] for k in SOURCES) for fld in AUDIT_FIELDS}
    checked = grand["completed"] + grand["pending"]
    grand["rate"] = round(grand["completed"] / checked * 100, 1) if checked else 0.0

    if f.state == "all":
        rows = _sorted(tasks)
    else:
        rows = _sorted([t for t in tasks if t.audit_state.value == f.state])

    if xlsx.wants(export):
        breakdown = [(SOURCES[k]["label"], grid[k]) for k in SOURCES]
        breakdown.append(("All three", grand))
        return xlsx.book(f"audit-report-{f.state}", [
            (f"Audit — {AUDIT_LABELS.get(AuditState(f.state), 'All') if f.state != 'all' else 'All'}",
             xlsx.task_columns(), rows, f.summary),
            ("By work type", [
                ("Work type", lambda r: r[0]),
                ("Audit pending", lambda r: r[1]["pending"]),
                ("Audit completed", lambda r: r[1]["completed"]),
                ("Not finished yet", lambda r: r[1]["waiting"]),
                ("Not required", lambda r: r[1]["not_required"]),
                ("Total", lambda r: r[1]["total"]),
            ], breakdown, f.summary),
        ])

    return templates.TemplateResponse(request, "report_audit.html", {
        "user": user, "f": f, "rows": rows, "grid": grid, "grand": grand,
        "sources": SOURCES, "labels": AUDIT_LABELS,
    })


# ==================================================== 6 · EM score report ===
@router.get("/reports/score", response_class=HTMLResponse)
def score_report(request: Request, date_from: str = "", date_to: str = "",
                 branch: str = "", doer: str = "", view: str = "person",
                 export: str = "",
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    # This one shows other people's scores, so it is the strictest of the six.
    if not user.can_see_all_reports:
        raise HTTPException(
            403, "The EM score report shows everybody\u2019s scores, so it needs "
                 "the \u201cSee everyone\u2019s reports\u201d right. Ask an admin to tick "
                 "it on your user. Your own score is on your Dashboard.")

    f = build_filters(db, user, "/reports/score", date_from, date_to, branch,
                      doer, hidden={"view": view} if view == "branch" else {},
                      default_days=30)
    start = datetime.combine(f.date_from, datetime.min.time())
    end = datetime.combine(f.date_to, datetime.max.time())

    board = scoring.scoreboard(db, user.org_id, start, end, f.branch_id, f.doer_id)

    # Picking a branch narrows the employee list to that branch's people —
    # both in the dropdown (handled in build_filters) and in the table below.
    # The company filter was applied inside scoreboard(), which lists the
    # right people with their whole score. Filtering again here by home
    # company would drop anybody who covers it without being based there.
    people = board["people"]

    scores = [r["card"].score for r in people]
    avg = round(sum(scores) / len(scores), 1) if scores else 0.0

    if xlsx.wants(export):
        return xlsx.book("em-score-report", [
            ("Person-wise", _score_columns(board, "Employee"), people, f.summary),
            ("Branch-wise", _score_columns(board, "Branch"),
             board["branches"], f.summary),
        ])

    return templates.TemplateResponse(request, "report_score.html", {
        "user": user, "f": f, "board": board, "people": people,
        "units": board["branches"], "view": view if view == "branch" else "person",
        "avg": avg, "headcount": len(people),
        "best": people[0] if people else None,
        "worst": people[-1] if people else None,
    })


@router.get("/reports/score/behind", response_class=HTMLResponse)
def score_behind(request: Request, doer: int, source: str = "delegation",
                 kind: str = "not_done", date_from: str = "", date_to: str = "",
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    """The tasks behind one figure on the EM score.

    Written because the figure could not be checked. The score said four
    weight of delegation was not done; the Delegation report for the same
    dates said nothing was pending and everything was complete. Both were
    right — they answer different questions — but there was no way to see
    WHICH tasks the score meant, so the only way to reconcile them was to
    read every row by eye.

    This lists them, and says of each one exactly why it counted.
    """
    if not user.can_see_all_reports:
        raise HTTPException(
            403, "This shows somebody else\u2019s scored work, so it needs the "
                 "\u201cSee everyone\u2019s reports\u201d right.")
    if source not in SOURCES:
        raise HTTPException(404, "Unknown work type.")
    if kind not in ("not_done", "late"):
        kind = "not_done"
    target = db.get(User, doer)
    if not target or target.org_id != user.org_id:
        raise HTTPException(404, "Employee not found.")

    f = build_filters(db, user, "/reports/score/behind", date_from, date_to,
                      "", str(doer), hidden={"source": source, "kind": kind},
                      default_days=30)
    start = datetime.combine(f.date_from, datetime.min.time())
    end = datetime.combine(f.date_to, datetime.max.time())

    rows = db.scalars(_scoped(user, select(Task))
                      .where(Task.doer_id == doer,
                             Task.source == SOURCES[source]["src"])).all()
    owed, closed = scoring.window_tasks(rows, start, end)
    shut = {t.id for t in closed}

    if kind == "late":
        picked = [t for t in owed if t.id in shut and t.was_on_time is False]
    else:
        picked = [t for t in owed if t.id not in shut]
    picked = sorted(picked, key=lambda t: t.due_at)

    def why(t: Task) -> str:
        """One sentence per task, so nothing has to be worked out by hand."""
        handed = scoring.handed_in(t)
        if kind == "late":
            return (f"Handed in {handed.strftime('%d/%m/%Y %I:%M %p')} \u2014 after "
                    f"its planned {t.due_at.strftime('%d/%m/%Y %I:%M %p')}")
        if handed is None:
            if t.due_at < start:
                return ("Still not handed in. It was due before these dates and "
                        "was still open when they began, so it is carried in.")
            return "Still not handed in."
        if handed > end:
            return (f"Handed in {handed.strftime('%d/%m/%Y %I:%M %p')} \u2014 "
                    f"AFTER these dates. Done now, but not inside this window.")
        return "Counted elsewhere."

    carried = [t for t in picked if t.due_at < start]
    later = [t for t in picked
             if scoring.handed_in(t) is not None and scoring.handed_in(t) > end]
    still = [t for t in picked if scoring.handed_in(t) is None]

    return templates.TemplateResponse(request, "report_behind.html", {
        "user": user, "f": f, "target": target, "source": source,
        "cfg": SOURCES[source], "kind": kind, "rows": picked,
        "why": why, "weight": _weight(picked),
        "owed_weight": _weight([t for t in owed]),
        "carried": len(carried), "later": len(later), "still": len(still),
        "start": start, "end": end,
    })


def _score_columns(board, who: str):
    """A score row, with the whole bifurcation spread across columns.

    The screen shows the split stacked inside one cell per work type because
    the table has to fit; a spreadsheet has no such limit, so each part of
    the arithmetic gets a column of its own and the total can be checked.
    """
    def name(r):
        u = r.get("user") or r.get("branch")
        return u.name if u else "Unassigned"

    cols = [
        (who, name),
        ("Branch", lambda r: (r["user"].branch.name
                              if r.get("user") and r["user"].branch else "")),
        ("Score", lambda r: r["card"].score),
        ("Scored by software", lambda r: r["card"].scored_by_system),
        ("Judged by hand", lambda r: r["card"].scored_by_hand),
        ("Gap", lambda r: r["card"].gap),
        ("False marking penalty", lambda r: r["card"].false_penalty),
        ("Self-initiative penalty", lambda r: (r["card"].init_penalty
                                              if r["card"].init_live else "")),
        ("Work completed %", lambda r: r["card"].completion_rate),
        ("On time %", lambda r: r["card"].on_time_rate),
    ]
    for i, s in enumerate(board["overall"].source_list):
        cols += [
            (f"{s.label} benchmark",
             lambda r, i=i: r["card"].source_list[i].benchmark),
            (f"{s.label} penalty",
             lambda r, i=i: r["card"].source_list[i].subtotal),
            (f"{s.label} not done",
             lambda r, i=i: r["card"].source_list[i].not_done_penalty),
            (f"{s.label} late",
             lambda r, i=i: r["card"].source_list[i].late_penalty),
            (f"{s.label} weight planned",
             lambda r, i=i: r["card"].source_list[i].planned),
            (f"{s.label} weight closed",
             lambda r, i=i: r["card"].source_list[i].completed),
        ]
    return cols


# ======================================= 8 · escalations created / resolved ===
# Every kind of escalation Autopilot raises, on one page, counted the same
# way: how many were escalated, and how many of them have since been
# resolved.
#
#   Overdue task     — the HOD → EA → CMD ladder. One row per task, however
#                      many rungs it climbed. Resolved = the task has since
#                      been completed (or submitted for audit).
#   Client feedback  — a complaint ticket from the feedback dashboard (Spa
#                      Kora). One row per ticket per level. Resolved = the
#                      task made for it was completed, OR the dashboard shows
#                      a resolution given / the ticket closed.
#   Pending calls    — the CRM pending-calls alerts. They are counts sent
#                      every half hour, not items with an end, so they are
#                      shown as alerts sent (one row per company, day and
#                      person) and are left out of the resolved figures.
#
# The window: an overdue task can be filtered on its planned date, its
# assigned date or the day it was first escalated. Feedback and pending
# calls always go by the day they were escalated.
ESC_BASIS = [
    ("escalated_on", "Escalation date"),
    ("due_at", "Planned date (tasks)"),
    ("created_at", "Assigned date (tasks)"),
]
ESC_LABELS = dict(ESC_BASIS)
ESC_KINDS = [
    ("task", "Overdue task"),
    ("feedback", "Client feedback"),
    ("calls", "Pending calls"),
]
ESC_KIND_LABELS = dict(ESC_KINDS)


@dataclass
class EscRow:
    kind: str
    ref: str
    link: str | None
    title: str
    company: str
    about: str                 # whose work: the doer, or "—"
    to: list[str]
    first: date                # first escalated
    last: date
    top_level: int
    messages: int
    state: str                 # Resolved / Still open / Cancelled / Alert only
    finished_at: datetime | None
    planned: datetime | None = None
    assigned: datetime | None = None
    task: Task | None = None
    branch_id: int | None = None
    doer_id: int | None = None
    peak: int = 0              # pending calls: most inquiries in one alert

    @property
    def kind_label(self) -> str:
        return ESC_KIND_LABELS.get(self.kind, self.kind)

    @property
    def tracked(self) -> bool:
        return self.kind != "calls"

    @property
    def resolved(self) -> bool:
        return self.state == "Resolved"

    @property
    def cancelled(self) -> bool:
        return self.state == "Cancelled"

    @property
    def to_text(self) -> str:
        return ", ".join(self.to) or "—"

    @property
    def days_to_resolve(self) -> int | None:
        if not (self.resolved and self.finished_at):
            return None
        return max(0, (self.finished_at.date() - self.first).days)


def _task_state(t: Task) -> str:
    if t.status in FINISHED_STATES:
        return "Resolved"
    if t.status == TaskStatus.CANCELLED:
        return "Cancelled"
    return "Still open"


def _sees_everything(user: User) -> bool:
    return (user.has(Right.VIEW_ALL_REPORTS) or user.role in (Role.OWNER, Role.ADMIN)
            or user.has(Right.VIEW_ALL_BRANCHES))


def _task_escalations(db: Session, user: User, f: Filters) -> list[EscRow]:
    from ..models import Escalation

    q = _apply_common(_scoped(user, select(Task)), f)
    ids_q = q.join(Escalation, Escalation.task_id == Task.id).where(
        Escalation.level >= 1).with_only_columns(Task.id).distinct()
    ids = set(db.scalars(ids_q).all())
    if not ids:
        return []
    tasks = {t.id: t for t in db.scalars(
        select(Task).where(Task.id.in_(ids))
        .options(selectinload(Task.doer), selectinload(Task.branch))).all()}
    by_task: dict[int, list] = {}
    for e in db.scalars(select(Escalation).where(
            Escalation.task_id.in_(ids), Escalation.level >= 1)
            .order_by(Escalation.level, Escalation.repeat_n)).all():
        by_task.setdefault(e.task_id, []).append(e)
    out = []
    for tid, t in tasks.items():
        es = by_task.get(tid, [])
        if not es:
            continue
        names = []
        for e in es:
            n = (e.to_name or "").strip()
            if n and n not in names:
                names.append(n)
        out.append(EscRow(
            kind="task", ref=t.ref or str(t.id), link=f"/tasks/{t.id}",
            title=t.title, company=t.branch.name if t.branch else "—",
            about=t.doer.name, to=names,
            first=min(e.day for e in es), last=max(e.day for e in es),
            top_level=max(e.level for e in es), messages=len(es),
            state=_task_state(t), finished_at=t.closed_at or t.submitted_at,
            planned=t.due_at, assigned=t.created_at, task=t,
            branch_id=t.branch_id, doer_id=t.doer_id))
    return out


def _feedback_escalations(db: Session, user: User, f: Filters) -> list[EscRow]:
    from ..models import FeedbackTicket, FeedbackWatch

    q = (select(FeedbackTicket).where(FeedbackTicket.org_id == user.org_id)
         .options(selectinload(FeedbackTicket.task).selectinload(Task.doer),
                  selectinload(FeedbackTicket.watch).selectinload(FeedbackWatch.branch)))
    everything = _sees_everything(user)
    out = []
    for x in db.scalars(q).all():
        t = x.task
        if not everything and not (t is not None and user.id in (t.doer_id, t.assigner_id)):
            continue
        w = x.watch
        bid = (t.branch_id if t is not None else None) or w.branch_id
        if f.branch_id and bid != f.branch_id:
            continue
        if f.doer_id and (t is None or t.doer_id != f.doer_id):
            continue
        if f.priority and (t is None or t.priority != Priority(f.priority)):
            continue
        if f.q:
            hay = f"{x.ticket_id} {x.client or ''} {x.trigger or ''} {t.title if t else ''}".lower()
            if f.q.lower() not in hay and (t is None or (t.ref or "").upper() != f.q.upper()):
                continue
        task_done = t is not None and t.status in FINISHED_STATES
        sheet_done = x.resolved_on is not None
        if task_done or sheet_done:
            state = "Resolved"
            ends = [d for d in ((t.closed_at or t.submitted_at) if task_done else None,
                                x.resolved_on) if d]
            fin = min(ends) if ends else None
        elif t is not None and t.status == TaskStatus.CANCELLED:
            state, fin = "Cancelled", None
        else:
            state, fin = "Still open", None
        day = x.escalated_on.date()
        out.append(EscRow(
            kind="feedback", ref=x.ticket_id + (f" · L{x.level}" if x.level > 1 else ""),
            link=f"/tasks/{t.id}" if t is not None else None,
            title=(f"{w.label} client {x.client or '—'}"
                   + (f", Overall {x.overall}/5" if x.overall is not None else "")
                   + (f" — {x.trigger}" if x.trigger else "")),
            company=(w.branch.name if w.branch else w.label),
            about=(t.doer.name if t is not None else "—"),
            to=[n.strip() for n in (x.to_name or "").split(",") if n.strip()],
            first=day, last=day, top_level=x.level, messages=1,
            state=state, finished_at=fin,
            planned=(t.due_at if t is not None else None),
            assigned=x.escalated_on, task=t, branch_id=bid,
            doer_id=t.doer_id if t is not None else None))
    return out


def _calls_escalations(db: Session, user: User, f: Filters) -> list[EscRow]:
    """Pending-calls alerts, one row per company, day and person."""
    from ..models import CrmSend, CrmWatch

    if not _sees_everything(user) or f.doer_id or f.priority or f.q:
        return []
    labels = {w.id: w.label for w in db.scalars(
        select(CrmWatch).where(CrmWatch.org_id == user.org_id)).all()}

    def key(s):
        return "".join(ch for ch in (s or "").lower() if ch.isalnum())
    bmap = {key(b.name): b for b in f.branches}
    q = select(CrmSend).where(CrmSend.org_id == user.org_id, CrmSend.level >= 1,
                              CrmSend.channel != "read")
    if f.date_from:
        q = q.where(CrmSend.created_at >= datetime.combine(f.date_from, datetime.min.time()))
    if f.date_to:
        q = q.where(CrmSend.created_at <= datetime.combine(f.date_to, datetime.max.time()))
    groups: dict[tuple, dict] = {}
    for s in db.scalars(q).all():
        day = s.created_at.date()
        k = (s.watch_id, day, s.to_name or "—")
        g = groups.setdefault(k, {"slots": set(), "peak": 0, "level": 0, "chan": set()})
        g["slots"].add(s.slot)
        g["chan"].add(s.channel)
        g["peak"] = max(g["peak"], s.pending or 0)
        g["level"] = max(g["level"], s.level)
    out = []
    for (wid, day, to), g in groups.items():
        label = labels.get(wid, "CRM")
        b = bmap.get(key(label))
        if f.branch_id and (b is None or b.id != f.branch_id):
            continue
        out.append(EscRow(
            kind="calls", ref=f"{day:%d/%m/%Y}", link="/pending-calls",
            title=f"{label}: uncalled inquiries, up to {g['peak']} at one time",
            company=b.name if b else label, about="—", to=[to],
            first=day, last=day, top_level=g["level"], messages=len(g["slots"]),
            state="Alert only", finished_at=None, branch_id=b.id if b else None,
            peak=g["peak"]))
    return out


def _in_window(r: EscRow, f: Filters) -> bool:
    if not (f.date_from or f.date_to):
        return True
    if r.kind == "task" and f.basis in ("due_at", "created_at"):
        when = r.planned if f.basis == "due_at" else r.assigned
    else:
        when = datetime.combine(r.first, datetime.min.time())
    if when is None:
        return False
    if f.date_from and when < datetime.combine(f.date_from, datetime.min.time()):
        return False
    if f.date_to and when > datetime.combine(f.date_to, datetime.max.time()):
        return False
    return True


def escalation_rows(db: Session, user: User, f: Filters, kind: str = "",
                    to: str = "") -> tuple[list[EscRow], list[str]]:
    """Every escalation the viewer may see inside the window, and the names
    escalated to (for the dropdown, before the name filter is applied)."""
    rows: list[EscRow] = []
    if kind in ("", "task"):
        rows += _task_escalations(db, user, f)
    if kind in ("", "feedback"):
        rows += _feedback_escalations(db, user, f)
    if kind in ("", "calls"):
        rows += _calls_escalations(db, user, f)
    rows = [r for r in rows if _in_window(r, f)]
    names = sorted({n for r in rows for n in r.to}, key=str.lower)
    if to:
        rows = [r for r in rows if to in r.to]
    rows.sort(key=lambda r: (r.first, r.ref), reverse=True)
    return rows, names


def esc_summary(rows: list[EscRow], key) -> list[tuple]:
    """(name, escalated, resolved, still open, cancelled, rate, alerts) per
    group. The first five count overdue tasks and feedback; pending-calls
    alerts are counted on their own in the last column."""
    groups: dict[str, list[EscRow]] = {}
    for r in rows:
        ks = key(r)
        for k in (ks if isinstance(ks, list) else [ks]) or ["—"]:
            groups.setdefault(k, []).append(r)
    out = []
    for name, lines in groups.items():
        tr = [r for r in lines if r.tracked]
        n = len(tr)
        res = sum(1 for r in tr if r.resolved)
        can = sum(1 for r in tr if r.cancelled)
        alerts = sum(r.messages for r in lines if not r.tracked)
        out.append((name, n, res, n - res - can, can,
                    round(res / n * 100, 1) if n else 0.0, alerts))
    return sorted(out, key=lambda g: (-g[1], -g[6], g[0].lower()))


def escalation_totals(db: Session, user: User, start, end,
                      branch_id: int | None = None) -> dict:
    """The escalation figures for a window, for the Dashboard and the CMD
    board: how many were created, how many of those are resolved.

    Worked out by escalation_rows() — the same function the report page
    uses — on the day each one was first escalated, so the box on a
    dashboard and the report it links to cannot disagree. Overdue tasks and
    client-feedback tickets are counted; pending-calls alerts are not items
    with an end and are left out, exactly as on the report.
    """
    start = start.date() if isinstance(start, datetime) else start
    end = end.date() if isinstance(end, datetime) else end
    end = min(end, clock.today())
    # Built directly rather than through build_filters(): that also loads
    # the branch and employee dropdowns, which a box on a dashboard has no
    # use for, and the CMD board is held to a handful of queries. Pending-
    # calls alerts are not read at all, for the same reason.
    f = Filters(date_from=start, date_to=end, branch_id=branch_id,
                basis="escalated_on", labels=ESC_LABELS,
                path="/reports/escalations")
    rows = _task_escalations(db, user, f) + _feedback_escalations(db, user, f)
    tracked = [r for r in rows if _in_window(r, f)]

    def _count(lines):
        n = len(lines)
        res = sum(1 for r in lines if r.resolved)
        can = sum(1 for r in lines if r.cancelled)
        return {"created": n, "resolved": res, "cancelled": can,
                "open": n - res - can,
                "rate": round(res / n * 100, 1) if n else 0.0}

    out = _count(tracked)
    groups: dict[tuple, list] = {}
    for r in tracked:
        groups.setdefault((r.company, r.branch_id), []).append(r)
    out["companies"] = sorted(
        ({"name": name, "branch_id": bid, **_count(lines)}
         for (name, bid), lines in groups.items()),
        key=lambda c: (-c["created"], c["name"].lower()))
    out["from"], out["to"] = start.isoformat(), end.isoformat()
    out["url"] = ("/reports/escalations?date_from=" + out["from"]
                  + "&date_to=" + out["to"])
    return out


@router.get("/reports/escalations", response_class=HTMLResponse)
def escalation_report(request: Request, date_from: str = "", date_to: str = "",
                      branch: str = "", doer: str = "", basis: str = "",
                      kind: str = "", to: str = "", export: str = "",
                      user: User = Depends(current_user),
                      db: Session = Depends(get_db)):
    kind = kind if kind in ESC_KIND_LABELS else ""
    to = to.strip()[:160]
    f = build_filters(db, user, "/reports/escalations", date_from, date_to,
                      branch, doer)
    f.extra = {k: v for k, v in (("kind", kind), ("to", to)) if v}
    f.basis = basis if basis in ESC_LABELS else "escalated_on"
    f.labels = ESC_LABELS
    rows, names = escalation_rows(db, user, f, kind, to)

    tracked = [r for r in rows if r.tracked]
    n = len(tracked)
    resolved = sum(1 for r in tracked if r.resolved)
    cancelled = sum(1 for r in tracked if r.cancelled)
    still_open = n - resolved - cancelled
    rate = round(resolved / n * 100, 1) if n else 0.0
    done_days = [r.days_to_resolve for r in tracked if r.days_to_resolve is not None]
    avg_days = round(sum(done_days) / len(done_days), 1) if done_days else None
    messages = sum(r.messages for r in tracked)
    alerts = sum(r.messages for r in rows if not r.tracked)
    by_kind = esc_summary(rows, lambda r: r.kind_label)
    by_to = esc_summary(rows, lambda r: r.to or ["—"])
    by_company = esc_summary(rows, lambda r: r.company)
    by_doer = esc_summary([r for r in rows if r.kind != "calls"], lambda r: r.about)

    if xlsx.wants(export):
        cols = [
            ("Escalated for", lambda r: r.kind_label),
            ("ID", lambda r: r.ref),
            ("What", lambda r: r.title),
            ("Company", lambda r: r.company),
            ("Employee", lambda r: r.about),
            ("Escalated to", lambda r: r.to_text),
            ("First escalated on", lambda r: r.first),
            ("Highest level", lambda r: f"L{r.top_level}"),
            ("Messages / alerts", lambda r: r.messages),
            ("Status", lambda r: r.state),
            ("Resolved on", lambda r: r.finished_at.date()
                if r.resolved and r.finished_at else None),
            ("Days from escalation to resolution", lambda r: r.days_to_resolve),
        ]
        grp = [("Name", lambda g: g[0]), ("Escalated", lambda g: g[1]),
               ("Resolved", lambda g: g[2]), ("Still open", lambda g: g[3]),
               ("Cancelled", lambda g: g[4]), ("Resolved %", lambda g: g[5]),
               ("Pending-calls alerts", lambda g: g[6])]
        note = (f.summary + " · date basis: " + ESC_LABELS[f.basis]
                + (f" · escalated for: {ESC_KIND_LABELS[kind]}" if kind else "")
                + (f" · escalated to: {to}" if to else ""))
        total = [("Escalated (tasks + feedback)", n), ("Resolved", resolved),
                 ("Still open", still_open), ("Cancelled", cancelled),
                 ("Resolved %", f"{rate}%"),
                 ("Escalation messages sent", messages),
                 ("Pending-calls alerts sent", alerts)]
        return xlsx.book("escalation-report", [
            ("Escalations", cols, rows, note),
            ("By type", grp, by_kind, note),
            ("By escalated to", grp, by_to, note),
            ("By company", grp, by_company, note),
            ("By employee", grp, by_doer, note),
            ("Totals", [("Figure", lambda r: r[0]), ("Value", lambda r: r[1])],
             total, note),
        ])

    return templates.TemplateResponse(request, "report_escalations.html", {
        "user": user, "f": f, "rows": rows, "n": n, "resolved": resolved,
        "still_open": still_open, "cancelled": cancelled, "rate": rate,
        "avg_days": avg_days, "messages": messages, "alerts": alerts,
        "by_kind": by_kind, "by_to": by_to,
        "by_company": by_company, "by_doer": by_doer,
        "basis_choices": ESC_BASIS, "kinds": ESC_KINDS, "kind": kind,
        "to": to, "to_names": names,
    })

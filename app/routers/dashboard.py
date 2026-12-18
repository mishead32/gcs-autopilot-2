from datetime import date, datetime

from fastapi import APIRouter, Depends, Request, Form, HTTPException
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from .. import clock
from .. import flash
from .. import lastview
from .. import search
from ..db import get_db
from ..deps import current_user, manager_up, admin_up
from ..models import (
    Task, TaskStatus, TaskSource, User, Role, RecurringRule, Recurrence,
    Priority, Branch, OutboundMessage, FlowInstance, FREQ_ORDER, FREQ_LABELS,
)
from ..services import scoring, recurring, xlsx, bulk
from ..templating import templates

router = APIRouter()
OPEN = (TaskStatus.PENDING, TaskStatus.IN_PROGRESS,
        TaskStatus.REJECTED, TaskStatus.REOPENED)


SOURCE_TABS = [
    (TaskSource.DELEGATION, "Delegation"),
    (TaskSource.RECURRING, "Checklist"),
    (TaskSource.FLOW, "FMS"),
]


@router.get("/", response_class=HTMLResponse)
def home(request: Request, period: str = "days30",
         date_from: str = "", date_to: str = "",
         user: User = Depends(current_user), db: Session = Depends(get_db)):
    """The dashboard, in three clear parts.

      1. My work        — what is on my plate, split by urgency and by type
      2. My score       — the average and the bifurcation behind it
      3. My team        — only for managers and above: the same two, org-wide

    Everything deeper than a glance lives under Reports; this page is meant
    to answer "what do I do next" without scrolling.
    """
    from ..models import PRIORITY_ORDER
    mine = db.scalars(
        select(Task).where(Task.doer_id == user.id, Task.status.in_(OPEN))
    ).all()
    # High priority to the top, then by deadline. Done in Python because the
    # buckets below re-split the same list anyway.
    mine.sort(key=lambda t: (PRIORITY_ORDER.get(t.priority, 9), t.due_at))
    submitted = db.scalars(
        select(Task).where(Task.doer_id == user.id, Task.status == TaskStatus.SUBMITTED)
    ).all()

    now = clock.now()
    # is_overdue, not a bare date comparison — the same rule the CMD
    # board, the task list and the row colour use. A doer's own first
    # screen told them they were late for an FMS step whose turn had not
    # come, which is the worst place of all to be wrong about it.
    #
    # "Upcoming" is the remainder rather than "dated later", so a step
    # with an old plan on a slow run lands in a bucket instead of
    # falling between all three and leaving the totals short.
    buckets = {
        "overdue": [t for t in mine if t.is_overdue],
        "today": [t for t in mine
                  if not t.is_overdue and t.due_at.date() == now.date()],
        "upcoming": [t for t in mine
                     if not t.is_overdue and t.due_at.date() != now.date()],
    }
    # The same open work, cut the other way: by kind of work rather than by
    # how soon it is due. Both cuts of one list, so the totals always agree.
    by_source = [{
        "key": src.value, "label": label,
        "open": [t for t in mine if t.source == src],
        "overdue": [t for t in buckets["overdue"] if t.source == src],
        # Straight to the doer's own open list for that kind of work —
        # this is an action list, not a report.
        "report": f"/tasks?scope=mine&status=open&source={key}",
    } for (src, label), key in zip(SOURCE_TABS, ("delegation", "checklist", "fms"))]

    # The score, in whichever window the person picked. "Overall" needs to
    # know how far back their own work goes, so the window starts at their
    # first task rather than at an invented date.
    if period not in scoring.PERIOD_LABELS:
        period = "days30"
    earliest = db.scalar(
        select(func.min(Task.due_at)).where(Task.doer_id == user.id))
    s_start, s_end, s_label, s_note = scoring.named_window(
        period, date_from, date_to,
        earliest.date() if earliest else None)
    card = scoring.user_scorecard(db, user, start=s_start, end=s_end)

    team = None
    if user.role in (Role.OWNER, Role.ADMIN, Role.MANAGER):
        team = _team_block(db, user)

    return templates.TemplateResponse(request, "dashboard.html", {
        "user": user,
        "buckets": buckets,
        "by_source": by_source,
        # The admin account assigns work; it is never given any. Sections
        # about "my work" and "my score" are then four zeroes and a chart of
        # nothing, sitting above the numbers they actually opened the page
        # for. Driven by whether they have EVER been a doer rather than by
        # the role alone, so a manager who does carry work still sees theirs.
        "has_own_work": user.receives_work,
        # Work still sitting on an account that is not supposed to have any.
        # The sections are gone, but the number is not swallowed.
        "stray_own": 0 if user.receives_work else len(mine),
        "open_total": len(mine),
        "submitted": submitted,
        "card": card,
        "period": period, "periods": scoring.PERIODS,
        "period_label": s_label, "period_note": s_note,
        "score_from": s_start.date().isoformat(),
        "score_to": s_end.date().isoformat(),
        "team": team,
    })


def _team_block(db: Session, user: User) -> dict:
    """The manager half of the dashboard: headline numbers, nothing more.

    Deliberately one window (30 days) with no filters — a dashboard that
    needs configuring before it says anything is not a dashboard. Every
    figure here links to the report that can be filtered.
    """
    from ..models import PRIORITY_ORDER, AuditState
    from datetime import date, timedelta

    start, end = scoring.resolve_window(None, None, 30)
    board = scoring.scoreboard(db, user.org_id, start, end,
                               None if user.role != Role.MANAGER else user.branch_id)
    people = board["people"]
    scores = [r["card"].score for r in people]
    avg = round(sum(scores) / len(scores), 1) if scores else 0.0

    q = select(Task).where(Task.org_id == user.org_id,
                           Task.status == TaskStatus.SUBMITTED)
    if user.role == Role.MANAGER:
        q = q.where(Task.branch_id == user.branch_id)
    awaiting = list(db.scalars(q.order_by(Task.submitted_at)).all())
    awaiting.sort(key=lambda t: (PRIORITY_ORDER.get(t.priority, 9),
                                 t.submitted_at or t.due_at))

    aq = select(Task).where(Task.org_id == user.org_id,
                            Task.audit_state == AuditState.PENDING)
    if user.role == Role.MANAGER:
        aq = aq.where(Task.branch_id == user.branch_id)
    audit_pending = len(list(db.scalars(aq).all()))

    # Today's follow-up standing, both desks together.
    from .followups import DESKS, _open_tasks, _ticks
    today = clock.today()
    fu_due = fu_done = 0
    for cfg in DESKS.values():
        rows = _open_tasks(db, user, cfg["sources"], today, cfg["right"])
        fu_due += len(rows)
        fu_done += len(_ticks(db, [t.id for t in rows], today))

    # Escalations raised in the same 30 days, and how many are resolved.
    # Counted by the escalation report itself, so the box and the report
    # it opens always agree. A manager sees their own company's only.
    from .reports import escalation_totals
    esc = escalation_totals(db, user, start, end,
                            user.branch_id if user.role == Role.MANAGER else None)

    return {
        "esc": esc,
        "avg": avg,
        "band": "good" if avg >= 85 else "warn" if avg >= 60 else "bad",
        "headcount": len(people),
        "overall": board["overall"],
        "top": people[:5],
        "bottom": list(reversed(people[-3:])) if len(people) > 5 else [],
        "branches": board["branches"],
        "awaiting_audit": awaiting[:25],
        "awaiting_total": len(awaiting),
        "audit_pending": audit_pending,
        "fu_due": fu_due, "fu_done": fu_done, "fu_missed": fu_due - fu_done,
        "window": f"{start:%d/%m/%Y} – {end:%d/%m/%Y}",
    }


def _resolve_filters(db: Session, user: User, branch: str, doer: str):
    """Shared by the page and its live API so both agree on what is allowed."""
    branches = scoring.visible_branches(db, user)
    allowed = {b.id for b in branches}

    branch_id = int(branch) if branch else None
    if branch_id and branch_id not in allowed:
        branch_id = None
    # a manager with only one visible company is pinned to it
    if branch_id is None and len(branches) == 1:
        branch_id = branches[0].id

    doers = scoring.selectable_doers(db, user, branch_id)
    doer_id = int(doer) if doer else None
    # Against everybody visible, not just the chosen company: a person's
    # score is the same whichever company is picked beside it.
    if doer_id and doer_id not in {
            d.id for d in scoring.selectable_doers(db, user, None)}:
        doer_id = None

    return branches, branch_id, doers, doer_id


def _pack(c):
    return {
        "score": c.score, "gap": c.gap, "band": c.band,
        "planned": c.planned, "completed": c.completed, "not_done": c.not_done,
        "on_time": c.on_time, "late": c.late, "false_marks": c.false_marks,
        "closed_in_window": c.closed_in_window, "overdue_now": c.overdue_now,
        "not_done_penalty": c.not_done_penalty, "late_penalty": c.late_penalty,
        "false_penalty": c.false_penalty, "init_penalty": c.init_penalty,
        "init_live": c.init_live, "total_penalty": c.total_penalty,
        "completion_rate": c.completion_rate, "on_time_rate": c.on_time_rate,
        "sources": [{
            "key": s.key, "label": s.label, "benchmark": s.benchmark,
            "raw_not_done": s.raw_not_done, "raw_late": s.raw_late,
            "planned": s.planned,
            "completed": s.completed, "not_done": s.not_done, "late": s.late,
            "not_done_penalty": s.not_done_penalty, "late_penalty": s.late_penalty,
            "subtotal": s.subtotal,
        } for s in c.source_list],
    }


@router.get("/stats", response_class=HTMLResponse)
def stats(request: Request, date_from: str = "", date_to: str = "",
          branch: str = "", doer: str = "", days: int = 7, export: str = "",
          user: User = Depends(manager_up), db: Session = Depends(get_db)):
    branches, branch_id, doers, doer_id = _resolve_filters(db, user, branch, doer)
    start, end = scoring.resolve_window(date_from or None, date_to or None, days)
    board = scoring.scoreboard(db, user.org_id, start, end, branch_id, doer_id)

    if xlsx.wants(export):
        from .reports import _score_columns
        return xlsx.book("performance", [
            ("Person-wise", _score_columns(board, "Employee"),
             board["people"], f"{start:%d/%m/%Y} to {end:%d/%m/%Y}"),
            ("Branch-wise", _score_columns(board, "Branch"),
             board["branches"], f"{start:%d/%m/%Y} to {end:%d/%m/%Y}"),
        ])

    all_doers = scoring.selectable_doers(db, user, None)
    return templates.TemplateResponse(request, "stats.html", {
        "user": user, "board": board, "branches": branches,
        "branch_id": branch_id, "doers": doers, "all_doers": all_doers,
        "doer_id": doer_id, "days": days,
        "date_from": start.strftime("%Y-%m-%d"),
        "date_to": end.strftime("%Y-%m-%d"),
        "pinned": len(branches) == 1,
    })


@router.get("/api/stats")
def stats_api(date_from: str = "", date_to: str = "", branch: str = "",
              doer: str = "", days: int = 7,
              user: User = Depends(manager_up), db: Session = Depends(get_db)):
    """Polled by the Performance page so the live scores refresh in place."""
    _, branch_id, _, doer_id = _resolve_filters(db, user, branch, doer)
    start, end = scoring.resolve_window(date_from or None, date_to or None, days)
    board = scoring.scoreboard(db, user.org_id, start, end, branch_id, doer_id)

    return {
        "overall": _pack(board["overall"]),
        "people": [{"id": r["user"].id, "name": r["user"].name,
                    "branch": r["user"].branch.name if r["user"].branch else "—",
                    **_pack(r["card"])} for r in board["people"]],
        "branches": [{"name": r["branch"].name if r["branch"] else "Unassigned",
                      **_pack(r["card"])} for r in board["branches"]],
    }


@router.get("/api/my-score")
def my_score_api(days: int = 30, period: str = "", date_from: str = "",
                 date_to: str = "", user: User = Depends(current_user),
                 db: Session = Depends(get_db)):
    """Live refresh for the doer's own score panel."""
    if period:
        earliest = db.scalar(
            select(func.min(Task.due_at)).where(Task.doer_id == user.id))
        start, end, _, _ = scoring.named_window(
            period, date_from, date_to, earliest.date() if earliest else None)
        return _pack(scoring.user_scorecard(db, user, start=start, end=end))
    return _pack(scoring.user_scorecard(db, user, days=days))


# ------------------------------------------------------- recurring rules ---
def _duplicate_rules(db: Session, org_id: int) -> list[list[RecurringRule]]:
    """Groups of switched-on rules that are the same job twice.

    Matched on the title and the person, ignoring case and spacing, because
    that is what a second import produces and what a doer sees twice in a
    day. Only switched-on rules: one of a pair that has already been turned
    off is the problem already solved, and a page that keeps shouting about
    it gets ignored.
    """
    groups: dict[tuple, list[RecurringRule]] = {}
    for r in db.scalars(select(RecurringRule).where(
            RecurringRule.org_id == org_id,
            RecurringRule.active.is_(True)).order_by(RecurringRule.id)).all():
        key = (" ".join((r.title or "").lower().split()), r.doer_id)
        groups.setdefault(key, []).append(r)
    return [g for g in groups.values() if len(g) > 1]


@router.get("/recurring", response_class=HTMLResponse)
def recurring_list(request: Request, export: str = "", q: str = "",
                   doer: str = "", branch: str = "", state: str = "",
                   user: User = Depends(manager_up), db: Session = Depends(get_db)):
    text_q = search.clean(q)
    doer_id = int(doer) if doer.strip().isdigit() else None
    branch_id = int(branch) if branch.strip().isdigit() else None

    q_sel = select(RecurringRule).where(RecurringRule.org_id == user.org_id)
    if doer_id:
        q_sel = q_sel.where(RecurringRule.doer_id == doer_id)
    if branch_id:
        q_sel = q_sel.where(RecurringRule.branch_id == branch_id)
    if state == "on":
        q_sel = q_sel.where(RecurringRule.active.is_(True))
    elif state == "off":
        q_sel = q_sel.where(RecurringRule.active.is_(False))
    rules = db.scalars(
        search.apply(q_sel, [RecurringRule.title, RecurringRule.details], text_q)
        .order_by(RecurringRule.title)
    ).all()

    # Rules that look like the same job entered twice — same title, same
    # person. A bulk import run twice is the usual cause, and the result is
    # two tasks a day that are genuinely two tasks as far as the software is
    # concerned, so nothing else can catch it. Counted across the whole
    # company, not just the filtered page, or filtering would hide it.
    dupes = _duplicate_rules(db, user.org_id)
    doers = db.scalars(
        select(User).where(User.org_id == user.org_id, User.active.is_(True)).order_by(User.name)
    ).all()
    branches = db.scalars(select(Branch).where(Branch.org_id == user.org_id)).all()
    if xlsx.wants(export):
        return xlsx.one("checklist-rules", "Checklist rules", [
            ("Task", lambda r: r.title),
            ("Details", lambda r: r.details or ""),
            ("Doer", lambda r: r.doer.name if r.doer else ""),
            ("Branch", lambda r: r.branch.name if r.branch else "All branches"),
            ("Repeats", lambda r: r.frequency.value.title()),
            ("On", lambda r: r.day_of or ""),
            ("Due time", lambda r: r.due_time or ""),
            ("Priority", lambda r: r.priority.value.title()),
            ("Needs audit", lambda r: "Yes" if r.requires_audit else ""),
            ("Proof required", lambda r: "Yes" if r.requires_attachment else ""),
            ("Switched on", lambda r: "Yes" if r.active else "No"),
        ], rules, "The rules that create checklist tasks each day.")

    return templates.TemplateResponse(request, "recurring.html", {
        "q": text_q, "doer_id": doer_id, "branch_id": branch_id,
        "state": state if state in ("on", "off") else "",
        "dupes": dupes,
        "user": user, "rules": rules, "doers": doers, "branches": branches,
        "frequencies": FREQ_ORDER, "FREQ_LABELS": FREQ_LABELS,
        "today_iso": clock.today().isoformat(),
        "priorities": list(Priority),
    })


@router.post("/recurring")
async def create_rule(
    request: Request,
    title: str = Form(...), details: str = Form(""),
    branch_id: str = Form(""), frequency: str = Form("daily"),
    due_time: str = Form("23:59"), priority: str = Form("medium"),
    requires_audit: str = Form(""),
    user: User = Depends(manager_up), db: Session = Depends(get_db),
):
    """Add a checklist item — for one person, or for several at once.

    Several people means one RULE each, not one rule with several names.
    That keeps everything downstream honest: each person's checklist item
    makes its own task each day, carries its own score, and can be switched
    off, retimed or deleted without touching anybody else's. It also leaves
    the one-task-per-rule-per-day guarantee exactly as it is, which is what
    stopped checklist tasks appearing twice.
    """
    # see the note in tasks.create_task
    form = await request.form()
    _proof = form.getlist("requires_attachment")
    proof_required = True if not _proof else ("1" in _proof)

    seen, doer_ids = set(), []
    for raw in form.getlist("doer_id"):
        if not str(raw).strip().isdigit():
            continue
        did = int(raw)
        if did not in seen:
            seen.add(did)
            doer_ids.append(did)
    if not doer_ids:
        raise HTTPException(400, "Choose at least one person for this checklist item.")

    try:
        sched = recurring.read_schedule(frequency, form)
    except ValueError as e:
        raise HTTPException(400, str(e))

    for did in doer_ids:
        doer = db.get(User, did)
        if not doer or doer.org_id != user.org_id:
            raise HTTPException(400, "Unknown doer")
        db.add(RecurringRule(
            org_id=user.org_id,
            branch_id=int(branch_id) if branch_id else doer.branch_id,
            title=title.strip(), details=details.strip() or None,
            doer_id=did, assigner_id=user.id,
            priority=Priority(priority),
            due_time=due_time, requires_audit=bool(requires_audit),
            requires_attachment=proof_required,
            **sched,
        ))
    db.commit()
    return RedirectResponse("/recurring", status_code=303)


def _rule_or_404(db: Session, user: User, rule_id: int) -> RecurringRule:
    rule = db.get(RecurringRule, rule_id)
    if not rule or rule.org_id != user.org_id:
        raise HTTPException(404, "No such checklist item")
    return rule


def _prefill(rule: RecurringRule) -> dict:
    """The two schedule boxes that are not stored the way the form asks for
    them: quarterly wants a date, yearly wants DD/MM."""
    quarter_start, year_day = "", ""
    if rule.frequency == Recurrence.QUARTERLY and rule.start_month:
        day = (rule.month_day_list or [1])[0]
        year = clock.today().year
        try:
            quarter_start = date(year, rule.start_month, day).isoformat()
        except ValueError:
            quarter_start = ""
    if rule.frequency == Recurrence.YEARLY and rule.day_of:
        mmdd = f"{int(rule.day_of):04d}"
        year_day = f"{mmdd[2:]}/{mmdd[:2]}"
    return {"quarter_start": quarter_start, "year_day": year_day}


@router.get("/recurring/{rule_id}", response_class=HTMLResponse)
def edit_rule_form(rule_id: int, request: Request,
                   user: User = Depends(manager_up),
                   db: Session = Depends(get_db)):
    rule = _rule_or_404(db, user, rule_id)
    doers = db.scalars(
        select(User).where(User.org_id == user.org_id, User.active.is_(True))
        .order_by(User.name)).all()
    branches = db.scalars(select(Branch).where(Branch.org_id == user.org_id)).all()
    made = db.scalars(
        select(Task).where(Task.rule_id == rule.id)
        .order_by(Task.due_at.desc()).limit(8)).all()
    spawned = db.scalar(select(func.count()).select_from(Task)
                        .where(Task.rule_id == rule.id)) or 0
    return templates.TemplateResponse(request, "rule_edit.html", {
        "user": user, "r": rule, "doers": doers, "branches": branches,
        "frequencies": FREQ_ORDER, "FREQ_LABELS": FREQ_LABELS,
        "today_iso": clock.today().isoformat(),
        "priorities": list(Priority),
        "recent": made, "spawned": spawned,
        "today_made": rule.last_spawned_on == clock.today(),
        **_prefill(rule),
    })


@router.post("/recurring/{rule_id}/toggle")
def toggle_rule(rule_id: int, user: User = Depends(manager_up), db: Session = Depends(get_db)):
    rule = db.get(RecurringRule, rule_id)
    if rule and rule.org_id == user.org_id:
        rule.active = not rule.active
        db.commit()
    return RedirectResponse("/recurring", status_code=303)


@router.post("/recurring/run")
def run_recurring(user: User = Depends(manager_up), db: Session = Depends(get_db)):
    recurring.run_spawn(db)
    return RedirectResponse("/recurring", status_code=303)


@router.post("/recurring/{rule_id}")
async def edit_rule(rule_id: int, request: Request,
                    title: str = Form(...), details: str = Form(""),
                    doer_id: int = Form(...), branch_id: str = Form(""),
                    frequency: str = Form("daily"),
                    due_time: str = Form("23:59"),
                    priority: str = Form("medium"),
                    requires_audit: str = Form(""),
                    user: User = Depends(manager_up),
                    db: Session = Depends(get_db)):
    """Change a checklist rule, for the tasks it makes from here on.

    Nothing in this function touches the tasks table. That is the whole
    point: a rule describes what to create NEXT time, and the tasks it has
    already created are finished business — somebody has been given them,
    some are done, and they carry the deadline and the priority their score
    was worked out from. Rewriting those because a rule was edited would
    move people's scores retrospectively, which is the one thing a scoring
    system must never do.
    """
    rule = _rule_or_404(db, user, rule_id)
    form = await request.form()
    _proof = form.getlist("requires_attachment")
    proof_required = True if not _proof else ("1" in _proof)
    doer = db.get(User, doer_id)
    if not doer or doer.org_id != user.org_id:
        raise HTTPException(400, "Unknown doer")
    try:
        sched = recurring.read_schedule(frequency, form)
    except ValueError as e:
        raise HTTPException(400, str(e))

    rule.title = title.strip()
    rule.details = details.strip() or None
    rule.doer_id = doer.id
    rule.branch_id = int(branch_id) if branch_id else (doer.branch_id or rule.branch_id)
    rule.priority = Priority(priority)
    rule.due_time = due_time
    rule.requires_audit = bool(requires_audit)
    rule.requires_attachment = proof_required
    for field, value in sched.items():
        setattr(rule, field, value)
    db.commit()
    flash.set(request, "saved", f"{rule.title} — from the next one on")
    return RedirectResponse(lastview.url(request, "/recurring"), status_code=303)


# ------------------------------------------------------- google sheet -----
@router.get("/sheet", response_class=HTMLResponse)
def sheet_page(request: Request, user: User = Depends(admin_up),
               db: Session = Depends(get_db)):
    from ..services import sheets
    return templates.TemplateResponse(request, "sheet.html", {
        "user": user, "enabled": sheets.enabled(), "url": sheets.sheet_url(),
        "tabs": [t[0] for t in sheets.TABS], "result": None,
    })


@router.post("/sheet/sync", response_class=HTMLResponse)
def sheet_sync(request: Request, user: User = Depends(admin_up),
               db: Session = Depends(get_db)):
    from ..services import sheets
    result = sheets.sync(db, user.org_id) if sheets.enabled() else {
        "ok": False, "error": "Google Sheet is not configured on this server."}
    return templates.TemplateResponse(request, "sheet.html", {
        "user": user, "enabled": sheets.enabled(), "url": sheets.sheet_url(),
        "tabs": [t[0] for t in sheets.TABS], "result": result,
    })


# ------------------------------------------------------- message outbox ----
@router.get("/outbox", response_class=HTMLResponse)
def outbox(request: Request, export: str = "", user: User = Depends(manager_up),
           db: Session = Depends(get_db)):
    q = (select(OutboundMessage).where(OutboundMessage.org_id == user.org_id)
         .order_by(OutboundMessage.created_at.desc()))
    if xlsx.wants(export):
        # The whole trail, not the hundred rows the page shows — the reason
        # to download it is usually "what did we send this person, ever".
        return xlsx.one("outbox", "Outbox", [
            ("Queued", lambda m: m.created_at),
            ("Number", lambda m: m.to_phone or ""),
            ("Message type", lambda m: (m.template or "").replace("_", " ").title()),
            ("Status", lambda m: (m.status or "").title()),
            ("Sent", lambda m: m.sent_at),
            ("Message", lambda m: m.body or ""),
        ], list(db.scalars(q).all()))
    msgs = db.scalars(q.limit(100)).all()
    return templates.TemplateResponse(request, "outbox.html", {"user": user, "msgs": msgs})

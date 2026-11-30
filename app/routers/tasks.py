import json
import uuid
from datetime import datetime, timedelta

from fastapi import (APIRouter, BackgroundTasks, Depends, Request, Form,
                     UploadFile, File, HTTPException)
from fastapi.responses import (RedirectResponse, HTMLResponse, FileResponse,
                               JSONResponse)
from sqlalchemy import (select, or_, not_, update, case, func,
                        delete as sa_delete)
from sqlalchemy.orm import Session, selectinload

from ..config import UPLOAD_DIR
from .. import flash
from .. import lastview
from .. import search
from .. import clock
from ..db import get_db
from ..deps import current_user, manager_up, can_view_task, require_right
from ..models import (
    Task, TaskStatus, TaskSource, TaskComment, Attachment, User, Role, Priority,
    Branch, Department, Right, OutboundMessage, AuditState, AUDIT_LABELS, AUDIT_SETTABLE,
    HelpTicket, HelpStatus, REF_PREFIX, VoiceNote,
    Followup, Escalation, Flow, FlowInstance, overdue_clause
)
from ..services import (attach, notify, flows as flow_svc, storage, holidays,
                        xlsx, detective, shrink, voice)
from ..templating import templates

router = APIRouter()

OPEN_STATES = (TaskStatus.PENDING, TaskStatus.IN_PROGRESS,
               TaskStatus.REJECTED, TaskStatus.REOPENED)

# What "Completed" means on a task list: the person doing it has finished it.
#
# It used to mean only CLOSED, which left anything waiting on an auditor in a
# limbo of its own — the doer had done the work, the tab said nothing was
# there, and the only place it appeared was Audit pending. From where they
# sit the job IS done; whether the auditor has looked at it yet is the
# auditor's business, and the Audit column says so on every row.
#
# The score is deliberately not changed by this. A task still earns its marks
# when the audit closes, because an audit can send it back.
FINISHED_STATES = (TaskStatus.SUBMITTED, TaskStatus.COMPLETED)


def _visible_tasks_query(user: User):
    q = select(Task).where(Task.org_id == user.org_id)
    if user.role == Role.DOER:
        q = q.where(or_(Task.doer_id == user.id, Task.assigner_id == user.id))
    elif user.role == Role.MANAGER:
        q = q.where(or_(
            Task.branch_id == user.branch_id,
            Task.doer_id == user.id,
            Task.assigner_id == user.id,
        ))
    return q


# ---------------------------------------------------------------- list -----
# Which date column a view is really about. Asking "what did we finish last
# week" means the date it was CLOSED; asking "what is open in this period"
# means the date it was PLANNED for. Filtering both on the same column is the
# usual way these reports end up quietly wrong.
# Which date the From/To boxes filter on. The person CHOOSES, because the
# question "show me October's work" has three honest answers — what was
# planned for October, what was finished in October, and what was handed out
# in October — and the software guessing from the tab it was opened on is
# how somebody ends up reading a list that quietly answers a different
# question from the one they asked.
BASIS_CHOICES = [
    ("due_at", "Planned date"),
    ("finished_at", "Completion date"),
    ("created_at", "Assigned date"),
]
BASIS_LABELS = dict(BASIS_CHOICES)
DEFAULT_BASIS = "due_at"

# What each tab FILTERS on when nobody has chosen. Planned date everywhere,
# because that is the date the work was promised for, and a window that
# silently changes meaning from tab to tab cannot be reconciled with
# anything.
DATE_BASIS = {k: ("due_at", "Planned date") for k in
              ("done", "audit_pending", "audit_done", "false_mark",
               "pending", "overdue", "upcoming", "all")}

# What each tab SORTS on, which is a different question. On False marking
# the useful order is most-recently-flagged first, whatever date the window
# was drawn on. Filtering and ordering were one setting before, so choosing
# a date range quietly re-ordered the page as well.
SORT_BASIS = {
    "done": "finished_at",
    "audit_pending": "submitted_at",
    "audit_done": "audited_at",
    "false_mark": "false_marked_at",
}


def _basis_col(name: str):
    """The date column a view is filtered and sorted on.

    "finished_at" is not a column. A task closed outright has closed_at; one
    sitting with the auditor has only submitted_at. Both are finished as far
    as the doer is concerned, so the Completed view filters on whichever of
    the two exists — otherwise picking a date range would silently drop every
    task still awaiting audit.
    """
    if name == "finished_at":
        return func.coalesce(Task.closed_at, Task.submitted_at)
    return getattr(Task, name)


# High first, then medium, then low. The database stores the name, so an
# ordinary sort would give HIGH, LOW, MEDIUM alphabetically — hence the
# explicit ranking.
#
# Written as separate comparisons rather than case({...}, value=Task.priority):
# that shorter form leaves the enum values untyped, every row falls through to
# the else, and the list quietly sorts by date alone. It looks right until you
# check, which is exactly the kind of bug worth pinning down in a test.
PRIORITY_RANK = case(
    (Task.priority == Priority.HIGH, 0),
    (Task.priority == Priority.MEDIUM, 1),
    else_=2,
)

# The three kinds of work a person can be given. Everyone has some of each,
# and "what do I owe on the checklist today" is a different question from
# "what has somebody delegated to me", so the list has to separate them.
SOURCE_TABS = {
    "delegation": {"src": TaskSource.DELEGATION, "label": "Delegation",
                   "blurb": "one-off work somebody assigned you"},
    "helpdesk": {"src": TaskSource.DELEGATION, "label": "Help desk",
                 "help": True,
                 "blurb": "work that started as a Help Desk request — "
                          "delegation, and scored as delegation, but raised "
                          "by whoever needed the help rather than by a manager"},
    "checklist": {"src": TaskSource.RECURRING, "label": "Checklist",
                  "blurb": "your repeating daily and weekly jobs"},
    "fms": {"src": TaskSource.FLOW, "label": "FMS",
            "blurb": "steps inside a running flow"},
}
# Only the three real sources map back from a stored value. Help desk is a
# slice of Delegation, not a fourth kind, because the score has to keep
# counting it as delegation — a person who gets asked for help all day is
# still doing delegated work.
SOURCE_KEY = {TaskSource.DELEGATION: "delegation",
              TaskSource.RECURRING: "checklist",
              TaskSource.FLOW: "fms"}


def _help_desk_ids():
    """Every task that exists because somebody raised a Help Desk request."""
    return select(HelpTicket.task_id).where(HelpTicket.task_id.is_not(None))

# The tabs, in the order they are shown, and what each one is called.
#
# There used to be nine, two pairs of which returned the same rows under
# different names — "Open" and "Pending", "With auditor" and "Audit pending".
# Somebody choosing between two tabs that give the same answer is being made
# to wonder which one is lying. These seven each answer a different question:
#
#   pending   everything still owed, whenever it is due
#   overdue   the half of that which is already late
#   upcoming  the half that is not
#   done      the doer has finished it, audited or not
#   audit_pending   finished, and waiting on an auditor
#   audit_done      checked and signed off
#   false_mark      closed without the work being done
#
STATUS_TABS = [
    ("pending", "Pending"),
    ("overdue", "Overdue"),
    ("upcoming", "Coming up"),
    ("done", "Completed"),
    ("audit_pending", "Audit pending"),
    ("audit_done", "Audit completed"),
    ("false_mark", "False marking"),
    ("all", "All"),
]
STATUS_LABELS = dict(STATUS_TABS)
# "open" was the old name for pending, and "audit" for audit_pending. Old
# links and bookmarks keep working rather than landing on an empty list.
STATUS_ALIASES = {"open": "pending", "audit": "audit_pending"}

# One plain sentence per tab, so nobody has to guess what a tab counts.
# "Pending" is deliberately spelled out as overdue + still to come, because
# that is the number people quote in a meeting.
def visible_status_tabs(user) -> list[tuple[str, str]]:
    """The state tabs this person should be offered.

    Audit pending is an auditor's queue — a list of other people's work
    waiting on a decision they are not allowed to make. Showing it to a doer
    gives them a tab that is either empty or full of things they can only
    look at. What a doer does need is the other side of the audit: what came
    back approved, and what was flagged as false marking, both of which carry
    the auditor's remark.
    """
    if user.has(Right.AUDIT_TASK):
        return list(STATUS_TABS)
    return [(k, lbl) for k, lbl in STATUS_TABS if k != "audit_pending"]


def visible_scopes(user) -> list[tuple[str, str]]:
    """Whose work this person can look at.

    "Assigned to me" is dropped for an admin or owner. There is one assigner
    in this company and it is the admin account; nobody hands work to it, so
    that tab is permanently empty, and an empty tab in the first position is
    the first thing they see every morning.

    If such an account does still hold work — left over from before, or a
    checklist rule pointed at it — the tab is still gone, but the page says
    so and links to it, because silently hiding somebody's own overdue work
    would be worse than the empty tab this removes.
    """
    tabs = []
    if user.receives_work:
        tabs.append(("mine", "Assigned to me"))
    tabs.append(("assigned", "Delegation I gave out"))
    if user.can_manage:
        tabs.append(("all", "Everyone"))
    return tabs


STATUS_NOTES = {
    "pending": "Everything still to be done — overdue work and work still "
               "coming up, together.",
    "overdue": "Past its planned date and still not finished.",
    "upcoming": "Not due yet.",
    "done": "Everything the employee has marked complete — including work "
            "still sitting with an auditor.",
    "audit_pending": "Marked complete by the employee and now waiting on an "
                     "auditor. Work that is not finished yet cannot be "
                     "audited, so it does not appear here.",
    "audit_done": "Checked by an auditor and signed off.",
    "false_mark": "Marked complete by the employee, but the auditor found the "
                  "work had not actually been done.",
    "all": "Every task, whatever state it is in.",
}


def _parse_day(raw: str):
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date() if raw.strip() else None
    except ValueError:
        return None


@router.get("/tasks", response_class=HTMLResponse)
def task_list(request: Request, status: str = "pending", scope: str = "mine",
              date_from: str = "", date_to: str = "", source: str = "",
              doer: str = "", branch: str = "", dept: str = "", fms: str = "",
              q: str = "", ref: str = "", basis: str = "", export: str = "",
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    # Read the search text first: `q` is reused below as the query being
    # built, and reading it afterwards would find a SELECT statement rather
    # than what the person typed. `ref` is the old name for this box and is
    # still accepted, so existing links and bookmarks keep working.
    text_q = search.clean(q or ref)
    q = _visible_tasks_query(user)
    now = clock.now()
    status = STATUS_ALIASES.get(status, status)
    if status not in STATUS_LABELS:
        status = "pending"

    status_tabs = visible_status_tabs(user)
    if status not in dict(status_tabs):
        # A tab this person is not offered — an auditor's queue reached from
        # an old link or a bookmark. Send them to the nearest thing they can
        # actually use rather than showing a list they cannot act on.
        status = "done" if status == "audit_pending" else "pending"

    scopes = visible_scopes(user)
    if scope not in dict(scopes):
        scope = scopes[0][0]
    # Left-over work on an account that is not supposed to have any. Counted
    # only for those accounts, so nobody else pays for the query.
    own_open = 0 if user.receives_work else (db.scalar(
        select(func.count()).select_from(Task)
        .where(Task.org_id == user.org_id, Task.doer_id == user.id,
               Task.status.in_(OPEN_STATES))) or 0)

    if scope == "mine":
        q = q.where(Task.doer_id == user.id)
    elif scope == "assigned":
        q = q.where(Task.assigner_id == user.id)

    # --- who, where, which department ------------------------------------
    # Three plain pickers rather than one clever search box. A manager asking
    # "what is outstanding for Accounts at Head Office" should not have to
    # learn a query language to ask it.
    doer_id = int(doer) if doer.strip().isdigit() else None
    branch_id = int(branch) if branch.strip().isdigit() else None
    dept_id = int(dept) if dept.strip().isdigit() else None
    # One FMS (the whole flow, every step of every run) picked by name.
    fms_id = int(fms) if fms.strip().isdigit() else None
    if fms_id:
        q = q.where(Task.flow_instance_id.in_(
            select(FlowInstance.id).where(FlowInstance.org_id == user.org_id,
                                          FlowInstance.flow_id == fms_id)))
    if doer_id:
        q = q.where(Task.doer_id == doer_id)
    if branch_id:
        q = q.where(Task.branch_id == branch_id)
    if dept_id:
        # A task has no department of its own — it belongs to whoever is
        # doing it, so filtering by department means filtering by the people
        # in it. Stated here because it is the kind of thing that looks like
        # a bug the first time somebody moves between departments.
        q = q.where(Task.doer_id.in_(
            select(User.id).where(User.department_id == dept_id)))

    # One box for both ways of looking something up: the reference people
    # quote to each other ("DEL-14", or just "14" on the Delegation tab) and
    # the words they actually remember from the task itself.
    #
    # A search overrides the status tab, because somebody looking for a task
    # wants to find it whichever state it turned out to be in — being told
    # "no results" when it is sitting one tab away is the opposite of a
    # search.
    if text_q:
        looked_up = text_q.upper().replace(" ", "")
        if looked_up.isdigit() and source in SOURCE_TABS:
            looked_up = f"{REF_PREFIX[SOURCE_TABS[source]['src']]}-{int(looked_up):02d}"
        # The reference matches exactly; the words match anywhere inside the
        # title or the details.
        q = q.where(or_(
            func.upper(Task.ref) == looked_up,
            search.clause([Task.title, Task.details], text_q),
        ))
        status = "all"

    if status == "pending":
        q = q.where(Task.status.in_(OPEN_STATES))
    elif status == "overdue":
        # The same rule the CMD board, the row colour and the escalation
        # ladder use — see models.overdue_clause. Asked crudely here, the
        # list counted work already handed in and FMS steps whose turn
        # had not come, so a board figure of 20 opened a list of 41.
        q = q.where(overdue_clause())
    elif status == "upcoming":
        # The REMAINDER of what is owed, not "dated later". A step whose
        # turn has not come is never overdue however old its plan is, so
        # asking for a future date leaves it in neither tab and the two
        # no longer add up to Pending.
        q = q.where(Task.status.in_(OPEN_STATES), not_(overdue_clause()))
    elif status == "audit_pending":
        q = q.where(Task.audit_state == AuditState.PENDING)
    elif status == "audit_done":
        q = q.where(Task.audit_state == AuditState.COMPLETED)
    elif status == "false_mark":
        q = q.where(Task.false_marked.is_(True))
    elif status == "done":
        q = q.where(Task.status.in_(FINISHED_STATES))

    col_name = basis if basis in BASIS_LABELS else DATE_BASIS.get(
        status, (DEFAULT_BASIS, ""))[0]
    basis_label = BASIS_LABELS[col_name]
    col = _basis_col(col_name)
    start, end = _parse_day(date_from), _parse_day(date_to)
    if start and end and start > end:
        start, end = end, start          # someone typed them the wrong way round
    if start:
        q = q.where(col >= datetime.combine(start, datetime.min.time()))
    if end:
        # inclusive of the whole end day, not up to midnight of it
        q = q.where(col <= datetime.combine(end, datetime.max.time()))
    if start or end:
        q = q.where(col.is_not(None))

    # Count each kind of work BEFORE narrowing to one, so the tabs can show
    # how much is waiting under each — otherwise you have to click all three
    # to find out where your day has gone.
    counts = {k: 0 for k in SOURCE_TABS}
    _sub = q.subquery()
    counts["helpdesk"] = db.scalar(
        select(func.count()).select_from(_sub)
        .where(_sub.c.id.in_(_help_desk_ids()))) or 0
    for src, n in db.execute(select(_sub.c.source, func.count())
                             .select_from(_sub).group_by(_sub.c.source)).all():
        # A subquery column hands back the raw stored value on some backends
        # and the enum on others, so accept either rather than silently
        # counting nothing.
        key = SOURCE_KEY.get(src) or SOURCE_KEY.get(
            next((m for m in TaskSource if m.value == str(src).lower()
                  or m.name == str(src).upper()), None))
        if key:
            counts[key] = n
    # Help desk tasks are already inside the delegation count, so adding them
    # again would show a total larger than the list it heads.
    counts["all"] = sum(counts[k] for k in SOURCE_TABS if k != "helpdesk")

    # Which kind of work. A doer's three kinds land in one list, and until now
    # the only way to tell them apart was to read the Source column row by row.
    source = source if source in SOURCE_TABS else ""
    if source:
        q = q.where(Task.source == SOURCE_TABS[source]["src"])
        if SOURCE_TABS[source].get("help"):
            q = q.where(Task.id.in_(_help_desk_ids()))

    sort_on = SORT_BASIS.get(status)
    if sort_on:
        order = (_basis_col(sort_on).desc(),)     # newest first
        sort_label = {"finished_at": "Most recently completed first",
                      "submitted_at": "Most recently submitted first",
                      "audited_at": "Most recently audited first",
                      "false_marked_at": "Most recently flagged first"}[sort_on]
    else:
        order = (PRIORITY_RANK, Task.due_at.asc())
        sort_label = "High priority first, then by deadline"
    # The Excel version of this exact page. Built after every filter above has
    # been applied, from the same query object, so the file can never show a
    # different set of rows from the screen it was downloaded off.
    if xlsx.wants(export):
        rows = db.scalars(q.order_by(*order)).all()     # no 500-row screen cap
        tabs = {"mine": "assigned to me", "assigned": "delegation I gave out",
                "all": "everyone"}
        note = (f"{tabs.get(scope, scope)} · "
                f"{STATUS_LABELS.get(status, status)} · "
                f"{SOURCE_TABS[source]['label'] if source else 'all work types'}"
                + (f" · {basis_label.lower()} "
                   + (f"{date_from} to {date_to}" if date_from and date_to
                      else f"from {date_from}" if date_from
                      else f"up to {date_to}")
                   if (date_from or date_to) else ""))
        return xlsx.one(f"tasks-{source or 'all'}-{status}", "Tasks",
                        xlsx.task_columns(), rows, note)

    # Everything a row prints, fetched with the rows. Each one of these
    # left lazy is a separate trip to the database PER ROW, and the
    # database is not on the same machine as the website: on a 500-row
    # screen that is the difference between one page load and a wait.
    # The flow and its steps are here because an FMS row names the FMS
    # it belongs to and says which step of how many it is.
    # The TRUE size of what was asked for, before the screen cap below.
    #
    # The heading used to count the rows it had been handed, so a filter
    # matching 2,495 tasks printed "500 task(s)" — and the CMD board
    # figure that linked here printed 2,495. Two numbers for one
    # question again, and this time the smaller one was the wrong one.
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0

    tasks = db.scalars(
        q.order_by(*order).limit(500).options(
            selectinload(Task.doer), selectinload(Task.branch),
            selectinload(Task.flow_step),
            selectinload(Task.flow_instance)
            .selectinload(FlowInstance.flow)
            .selectinload(Flow.steps))).unique().all()
    people = db.scalars(
        select(User).where(User.org_id == user.org_id, User.active.is_(True))
        .order_by(User.name)).all()
    branches = db.scalars(
        select(Branch).where(Branch.org_id == user.org_id)
        .order_by(Branch.name)).all()
    depts = db.scalars(
        select(Department).where(Department.org_id == user.org_id)
        .order_by(Department.name)).all()
    flows = db.scalars(
        select(Flow).where(Flow.org_id == user.org_id)
        .options(selectinload(Flow.branch) if hasattr(Flow, "branch") else
                 selectinload(Flow.steps))
        .order_by(Flow.name)).all()
    bname = {b.id: b.name for b in branches}
    fms_choices = sorted(
        ((f.id, f.name + (f" — {bname[f.branch_id]}" if f.branch_id in bname else ""))
         for f in flows), key=lambda x: x[1].lower())

    return templates.TemplateResponse(request, "tasks.html", {
        "fms_choices": fms_choices, "fms_id": fms_id,
        "user": user, "tasks": tasks, "total": total,
        "capped": total > len(tasks),
        "status": status, "scope": scope,
        "source": source, "source_tabs": SOURCE_TABS, "counts": counts,
        "ref_q": text_q, "q": text_q,
        "status_tabs": status_tabs, "scopes": scopes, "own_open": own_open,
        "status_labels": STATUS_LABELS,
        "status_note": STATUS_NOTES.get(status, ""),
        "sort_label": sort_label,
        "people": people, "branches": branches, "depts": depts,
        "doer_id": doer_id, "branch_id": branch_id, "dept_id": dept_id,
        "date_from": start.isoformat() if start else "",
        "date_to": end.isoformat() if end else "",
        "basis_label": basis_label, "basis": col_name,
        "basis_choices": BASIS_CHOICES,
        "filtered": bool(start or end),
    })


# ------------------------------------------------------------ delegate -----
@router.get("/tasks/new", response_class=HTMLResponse)
def new_task_form(request: Request,
                  user: User = Depends(require_right(Right.CREATE_TASK)),
                  db: Session = Depends(get_db)):
    doers = db.scalars(
        select(User).where(User.org_id == user.org_id, User.active.is_(True))
        .order_by(User.name)
    ).all()
    branches = db.scalars(select(Branch).where(Branch.org_id == user.org_id)).all()
    return templates.TemplateResponse(request, "task_new.html", {
        "user": user, "doers": doers, "branches": branches,
        "priorities": list(Priority),
        # Dictation. Off until a key is set, and the card is not drawn at
        # all when it is off — an offered button that cannot work is worse
        # than no button.
        "voice_on": voice.enabled(),
        "voice_status": voice.status(),
        "voice_languages": voice.LANGUAGES,
        "voice_accept": storage.AUDIO_ACCEPT_ATTR,
        "voice_max_mb": storage.MAX_VOICE_MB,
        # End of tomorrow by default. Most delegated work is "by end of day",
        # and making people type a time every single time invites 12:00.
        "default_due": (clock.now() + timedelta(days=1))
                       .strftime("%Y-%m-%dT23:59"),
    })


@router.post("/tasks/voice")
async def transcribe_voice(
    request: Request,
    audio: UploadFile = File(...),
    language: str = Form(""),
    seconds: str = Form("0"),
    user: User = Depends(require_right(Right.CREATE_TASK)),
    db: Session = Depends(get_db),
):
    """A recording in; the words, a name to confirm and a date to tap, out.

    Answers with JSON rather than a page, because the form it feeds is
    still open and half filled in — reloading it to show a transcript
    would throw away whatever had been typed so far.

    It never fails with a status code the browser has to interpret. A
    provider that is down, a key that is wrong, an empty recording: all
    of them come back as 200 with a sentence in `problem`, because the
    one thing this must not do is leave somebody staring at a spinner.
    """
    data = await audio.read()
    ctype = (audio.content_type or "").split(";")[0].strip()
    name = (audio.filename or "voice-note").strip()
    if "." not in name[-6:]:
        name += storage.audio_ext(ctype)

    problem = storage.check_audio(name, ctype, len(data))
    if problem:
        return JSONResponse({"ok": False, "problem": problem})
    if not voice.enabled():
        return JSONResponse({"ok": False, "problem": voice.status()})

    # The same people the picker on the form offers. Filtered in Python
    # because `receives_work` is a rule about the role, not a column —
    # and it is a list of twenty, not twenty thousand.
    staff = [p for p in db.scalars(
        select(User).where(User.org_id == user.org_id, User.active.is_(True))
        .order_by(User.name)).all() if p.receives_work]

    said, problem = voice.transcribe(
        data, name, ctype, language if language in ("en", "hi") else "",
        [p.name for p in staff])

    # Stored either way. A recording that could not be transcribed is
    # still the thing somebody said, and attaching it to the task is more
    # use than losing it because a provider had a bad minute.
    note = VoiceNote(
        org_id=user.org_id, token=uuid.uuid4().hex, made_by_id=user.id,
        filename=name[:250], content_type=ctype, data=data, size=len(data),
        seconds=max(0, min(36000, int(str(seconds).strip() or 0)
                           if str(seconds).strip().isdigit() else 0)),
        text=said or None, error=problem or None, language=language or None)
    db.add(note)
    db.commit()

    # Applied or offered. One unmistakable answer is filled in — a single
    # name heard almost exactly, a single date, a priority said in so many
    # words — because being made to click a chip that says the one thing
    # the recording plainly said reads as the software not having listened.
    #
    # Anything less certain stays a suggestion. The line between them is
    # "could this be a second person, or a second date": if it could, a
    # human decides, because a task quietly assigned to the wrong Rohit is
    # found three days later when nothing has been done.
    #
    # Everything applied is shown as applied, and can be undone with the
    # same click that would have set it.
    people = voice.find_people(said, staff)
    whens = voice.when_from(said)
    urgent = voice.urgency_from(said)
    one_name = len(people) == 1 and people[0].sure
    one_date = len(whens) == 1

    return JSONResponse({
        "ok": bool(said),
        "problem": problem,
        "token": note.token,
        "text": said,
        "title": voice.title_from(said),
        "people": [{"id": g.user_id, "name": g.name, "heard": g.heard,
                    "score": g.score, "sure": g.sure, "apply": one_name}
                   for g in people],
        "whens": [{"label": w.label, "value": w.value, "phrase": w.phrase,
                   "apply": one_date} for w in whens],
        "urgency": ({"value": urgent.value, "label": urgent.label,
                     "phrase": urgent.phrase, "apply": True}
                    if urgent else None),
    })


@router.post("/tasks/new")
async def create_task(
    request: Request,
    title: str = Form(...),
    details: str = Form(""),
    branch_id: str = Form(""),
    priority: str = Form("medium"),
    due_at: str = Form(...),
    requires_audit: str = Form(""),
    files: list[UploadFile] = File(default=[]),
    user: User = Depends(require_right(Right.CREATE_TASK)),
    db: Session = Depends(get_db),
):
    """Hand work out — to one person, or to several at once.

    Several people means one task EACH, not one task with several names on
    it. That is the whole design: every person attaches their own proof,
    gets their own audit, and is scored on their own work, and nobody is
    marked late because a colleague was. A shared task would have made the
    scoring a lie, and the scoring is the point of the system.

    doer_id is read as a list so a single-select form, a bulk import and an
    API call that each post exactly one value keep working untouched.
    """
    form = await request.form()
    wanted = [int(v) for v in form.getlist("doer_id")
              if str(v).strip().isdigit()]
    # Same person ticked twice — through a duplicated field or a resubmitted
    # form — must not produce two identical tasks.
    seen, doer_ids = set(), []
    for d in wanted:
        if d not in seen:
            seen.add(d)
            doer_ids.append(d)
    if not doer_ids:
        raise HTTPException(400, "Choose at least one person to do this.")

    doers = []
    for did in doer_ids:
        d = db.get(User, did)
        if not d or d.org_id != user.org_id or not d.active:
            raise HTTPException(400, "Unknown doer")
        doers.append(d)
    doer = doers[0]

    # Proof is required unless the form explicitly says otherwise. The form
    # pairs the checkbox with a hidden "0", so an unticked box still posts a
    # value; a task created any other way (bulk import, API) sends nothing at
    # all and gets the safe default.
    _proof = form.getlist("requires_attachment")
    proof_required = True if not _proof else ("1" in _proof)

    # A deadline on a closed day would mark the doer late for a day nobody
    # was in, so it moves BACK to the working day before and the task says
    # why — in before the office shuts, rather than late the day after.
    # Read once, not once per person: an UploadFile can only be read to the
    # end a single time, so reading it inside the loop would give the first
    # person the file and everybody else an empty one.
    #
    # Saved through `attach.save`, which knows where this install keeps
    # files. It used to be guarded by `if storage.mode() == "local"`, which
    # is false on the live site — where files live in the database — so
    # every briefing document anybody attached while handing out work was
    # read, checked, and then silently dropped.
    briefing = []
    if storage.uploads_available():
        for f in files or []:
            if not f.filename:
                continue
            data = await f.read()
            data, ctype, fname = shrink.shrink(data, f.content_type or "", f.filename)
            if storage.check(fname, ctype, len(data)):
                continue
            briefing.append((fname, ctype, data))

    # A task dictated rather than typed. The recording was uploaded and
    # transcribed while the form was still being filled in, so all that
    # arrives here is its token — and it is matched on the person as well,
    # so a token that leaked is still not usable by anybody else.
    note = None
    token = (form.get("voice_token") or "").strip()
    if token:
        note = db.scalar(select(VoiceNote).where(
            VoiceNote.token == token, VoiceNote.org_id == user.org_id,
            VoiceNote.made_by_id == user.id, VoiceNote.used_at.is_(None)))

    made = []
    for person in doers:
        # Each copy gets its deadline worked out for ITS OWN doer's branch:
        # two people in two companies can have different holidays, and the
        # one whose office is shut should not be the only one marked late.
        branch_for_holiday = int(branch_id) if branch_id else person.branch_id
        due_dt, moved_from = holidays.shift_due(
            db, user.org_id, datetime.fromisoformat(due_at), branch_for_holiday)

        task = Task(
            org_id=user.org_id,
            branch_id=int(branch_id) if branch_id else person.branch_id,
            title=title.strip(),
            details=details.strip() or None,
            assigner_id=user.id,
            doer_id=person.id,
            priority=Priority(priority),
            source=TaskSource.DELEGATION,
            due_at=due_dt,
            requires_audit=bool(requires_audit),
            requires_attachment=proof_required,
        )
        db.add(task)
        db.flush()
        made.append(task)

        for fname, ctype, data in briefing:
            # `briefing=True`: handed to the doer with the work, not
            # produced by them as proof of it. Without that a doer could
            # submit on the strength of the document they were given.
            attach.save(db, task.id, user.id, fname, ctype, data,
                        briefing=True)

        if note is not None:
            attach.save(db, task.id, user.id, note.filename,
                        note.content_type, note.data, briefing=True)
            if note.text:
                db.add(TaskComment(
                    task_id=task.id, author_id=user.id,
                    body="Dictated. What the recording was heard to say, "
                         "before anybody edited it:\n\n" + note.text))

        if moved_from:
            # closed_reason gives either a holiday's name or "a Sunday", so
            # the sentence has to read correctly for both.
            why = (moved_from if moved_from.startswith("a ")
                   else f"it is {moved_from}")
            db.add(TaskComment(
                task_id=task.id, author_id=user.id,
                body=f"Brought forward to {due_dt:%d/%m/%Y %I:%M %p} — nobody "
                     f"is in on the day you picked ({why}), so it is due the "
                     "working day before rather than being late the day after."))

        notify.queue_task_assigned(db, task)

    if note is not None:
        note.used_at = clock.now()
    db.commit()
    if len(made) == 1:
        flash.set(request, "assigned",
                  f"{doers[0].name} — due {made[0].due_at:%d/%m/%Y %I:%M %p}")
        return RedirectResponse(f"/tasks/{made[0].id}", status_code=303)

    # Several people: there is no single task to land on, so the assigner is
    # shown the list of what they just handed out rather than one arbitrary
    # copy of it.
    names = ", ".join(d.name for d in doers[:3])
    if len(doers) > 3:
        names += f" and {len(doers) - 3} more"
    flash.set(request, "assigned",
              f"{len(made)} tasks — one each for {names}")
    return RedirectResponse(
        "/tasks?scope=assigned&status=pending&source=delegation", status_code=303)


# ------------------------------------------------------------- detail ------
@router.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_detail(task_id: int, request: Request,
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id or not can_view_task(user, task):
        raise HTTPException(404, "Task not found")

    capture_fields = []
    if task.flow_step and task.flow_step.capture_fields:
        capture_fields = [f.strip() for f in task.flow_step.capture_fields.split(",") if f.strip()]

    doers = []
    if user.has(Right.EDIT_TASK):
        doers = db.scalars(
            select(User).where(User.org_id == user.org_id, User.active.is_(True))
            .order_by(User.name)
        ).all()

    # Files answered on the FMS start form belong to the whole run, so every
    # step's doer sees them — the bill the run is about should not have to be
    # forwarded from step to step.
    run_files = []
    if task.flow_instance_id:
        run_files = db.scalars(
            select(Attachment)
            .where(Attachment.flow_instance_id == task.flow_instance_id)
            .order_by(Attachment.id)).all()
    return templates.TemplateResponse(request, "task_detail.html", {
        "user": user, "task": task, "run_files": run_files, "capture_fields": capture_fields,
        "captured": json.loads(task.captured_data or "{}"),
        "is_doer": task.doer_id == user.id,
        "doers": doers,
        "priorities": list(Priority),
        "can_audit": user.has(Right.AUDIT_TASK) and task.status == TaskStatus.SUBMITTED,
        "can_edit": user.has(Right.EDIT_TASK),
        "can_delete": user.has(Right.DELETE_TASK),
        "can_move_due": user.has(Right.CHANGE_DUE_DATE),
        # A decision step shows the doer two buttons rather than one.
        "decision_step": task.flow_step
                         if (task.flow_step and task.flow_step.is_decision) else None,
        "can_reopen": user.has(Right.REOPEN_TASK)
                      and task.status == TaskStatus.COMPLETED,
        "can_set_audit": user.has(Right.AUDIT_TASK),
        # The AI's reading of this task, if it has one. Advisory: the page
        # shows it, and nothing in the software acts on it.
        "ai": detective.latest_for(db, task.id),
        "ai_on": detective.available(),
        # Nothing can be moved onto — or off — an auditor's list until the
        # person doing the work has said it is done. Turning the audit
        # requirement off is the one thing still allowed, because that is a
        # decision about the task, not a verdict on the work.
        "audit_states": AUDIT_SETTABLE if task.doer_finished
                        else [AuditState.NOT_REQUIRED],
        "audit_labels": AUDIT_LABELS,
        "can_false_mark": user.has(Right.FALSE_MARK)
                          and task.status in (TaskStatus.SUBMITTED, TaskStatus.COMPLETED)
                          and not task.false_marked,
        # Who has already been told this is late. Shown to everybody who can
        # see the task, the doer included: being escalated over somebody's
        # head without their knowing is how the ladder stops being a
        # management tool and becomes a grievance.
        "escalations": db.scalars(
            select(Escalation).where(Escalation.task_id == task.id)
            .order_by(Escalation.level, Escalation.repeat_n)).all(),
    })


# ------------------------------------------------- mark complete inline ----
# Most people close a task the moment they finish it, standing in front of
# the list of what they owe. Making them open the task page first, scroll to
# the bottom, submit, and then find their way back to the list was four
# actions for one. This serves the same submit form as a fragment, so a
# pop-up on the list can show it in place.
#
# It deliberately does not extend base.html: it is a piece of a page.
@router.get("/tasks/{task_id}/mark", response_class=HTMLResponse)
def mark_box(task_id: int, request: Request,
             user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id or not can_view_task(user, task):
        raise HTTPException(404, "Task not found")
    # Only the doer closes their own work, and only while it is still open —
    # the same two rules the submit route enforces. Checking them here as
    # well means the button never opens a box that cannot be submitted.
    if task.doer_id != user.id:
        raise HTTPException(403, "Only the person doing this task can close it")
    if task.status not in OPEN_STATES:
        raise HTTPException(400, "This task is not open")

    capture_fields = []
    if task.flow_step and task.flow_step.capture_fields:
        capture_fields = [f.strip() for f in task.flow_step.capture_fields.split(",")
                          if f.strip()]

    return templates.TemplateResponse(request, "_markbox.html", {
        "user": user, "task": task, "capture_fields": capture_fields,
        "captured": json.loads(task.captured_data or "{}"),
        "decision_step": task.flow_step
                         if (task.flow_step and task.flow_step.is_decision) else None,
    })


def _safe_return(raw: str, fallback: str) -> str:
    """Where to land after submitting — but only somewhere on this site.

    A redirect target that arrives in a form field is a classic way to bounce
    someone onto another site from a link that looks like ours, so anything
    that is not a plain path on this app is thrown away rather than trusted.
    """
    dest = (raw or "").strip()
    if not dest.startswith("/"):
        return fallback
    if dest.startswith("//") or dest.startswith("/\\"):
        return fallback              # "//evil.com" is a full URL to a browser
    if "\n" in dest or "\r" in dest:
        return fallback              # header splitting
    return dest


# ------------------------------------------------------- edit / delete -----
@router.post("/tasks/{task_id}/due")
def move_due(task_id: int, request: Request, due_at: str = Form(...),
             return_to: str = Form(""),
             user: User = Depends(require_right(Right.CHANGE_DUE_DATE)),
             db: Session = Depends(get_db)):
    """Move one deadline, from wherever the person is standing.

    Opening a task, scrolling to Manage, changing one field and saving is
    four steps for a thing that is done twenty times a morning. This is the
    same change from the row itself.

    It is its own route rather than a flag on the edit form because moving a
    deadline decides whether work counts as late — half of that person's
    score for that kind of work — so it needs its own right, its own note in
    the task's history, and no way to arrive by accident while editing a
    title.
    """
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id or not can_view_task(user, task):
        raise HTTPException(404, "Task not found")
    try:
        new_due = datetime.fromisoformat(due_at)
    except ValueError:
        raise HTTPException(400, "That is not a date and time the software can read.")

    was = task.due_at
    if was != new_due:
        task.due_at = new_due
        db.add(TaskComment(
            task_id=task.id, author_id=user.id,
            body=f"Planned date moved: {was:%d/%m/%Y %I:%M %p} → "
                 f"{new_due:%d/%m/%Y %I:%M %p}."))
        db.commit()
        flash.set(request, "saved",
                  f"{task.ref or task.title} — now due {new_due:%d/%m/%Y %I:%M %p}")
    return RedirectResponse(
        _safe_return(return_to, lastview.url(request, f"/tasks/{task_id}")),
        status_code=303)


@router.post("/tasks/{task_id}/edit")
def edit_task(task_id: int, title: str = Form(...), details: str = Form(""),
              doer_id: int = Form(...), priority: str = Form("medium"),
              due_at: str = Form(""),
              user: User = Depends(require_right(Right.EDIT_TASK)),
              db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id or not can_view_task(user, task):
        raise HTTPException(404, "Task not found")

    new_doer = db.get(User, doer_id)
    if not new_doer or new_doer.org_id != user.org_id:
        raise HTTPException(400, "Unknown doer")

    changes = []
    if task.title != title.strip():
        changes.append(f"title → {title.strip()}")
    if task.doer_id != new_doer.id:
        changes.append(f"doer → {new_doer.name}")
        task.branch_id = new_doer.branch_id or task.branch_id
    # Moving a deadline decides whether the work counts as late, which is
    # half of the doer's score for that source. So the form's value is only
    # honoured for someone holding the right; for everybody else the field is
    # disabled in the page AND ignored here, because a disabled field is a
    # courtesy, not a control.
    may_move = user.has(Right.CHANGE_DUE_DATE)
    new_due = datetime.fromisoformat(due_at) if (due_at and may_move) else task.due_at
    if may_move and task.due_at != new_due:
        changes.append(f"due → {new_due.strftime('%d/%m/%Y %I:%M %p')}")
    if task.priority != Priority(priority):
        changes.append(f"priority → {priority}")

    task.title = title.strip()
    task.details = details.strip() or None
    task.doer_id = new_doer.id
    task.priority = Priority(priority)
    task.due_at = new_due

    if changes:
        db.add(TaskComment(task_id=task.id, author_id=user.id,
                           body="Edited: " + "; ".join(changes)))
    db.commit()
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/delete")
def delete_task(task_id: int, request: Request,
                user: User = Depends(require_right(Right.DELETE_TASK)),
                db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id:
        raise HTTPException(404, "Task not found")
    if task.flow_instance_id:
        # Pointing somewhere is the whole job of this message. It used to say
        # "cancel the flow run instead" when nothing in the software could do
        # that, which left people staring at a dead end.
        raise HTTPException(
            400, "This task is one step inside an FMS run, so deleting it on "
                 "its own would break the chain. Open the run itself — "
                 f"/flows/instance/{task.flow_instance_id} — and either hold "
                 "it, if you are waiting on something, or stop it for good.")
    # Everything that points at this task has to be dealt with first, or the
    # database refuses the delete and the person gets a 500 with no idea why.
    #
    # There are five such tables, and each one gets the treatment that suits
    # what it is. Notes and attachments belong to the task and go with it
    # (the model cascades those). The three below do not:

    # The notification log is a record of what we SENT. It outlives the thing
    # it was about, so the link is unhooked rather than the row destroyed.
    db.execute(update(OutboundMessage)
               .where(OutboundMessage.task_id == task.id)
               .values(task_id=None))

    # A help ticket is only a record of somebody asking for this task to
    # exist. With the task gone it refers to nothing, so it goes too.
    db.execute(sa_delete(HelpTicket).where(HelpTicket.task_id == task.id))

    # A follow-up tick says "the EA chased this task on Tuesday". It cannot
    # outlive the task either — and it is not optional, the column will not
    # take a null. This was the missing one: any task the follow-up desk had
    # ever ticked refused to delete, with nothing on screen but "Internal
    # Server Error".
    db.execute(sa_delete(Followup).where(Followup.task_id == task.id))

    db.delete(task)
    db.commit()
    # Back to the list they were working through, filters and all. It used to
    # be a hard-coded /tasks?scope=assigned&status=open, which threw away
    # whatever they had filtered to and sent a doer to somebody else's list.
    return RedirectResponse(lastview.url(request, "/tasks"), status_code=303)


# ------------------------------------------------------------- reopen ------
@router.post("/tasks/{task_id}/reopen")
def reopen_task(task_id: int, request: Request, reason: str = Form(""),
                user: User = Depends(require_right(Right.REOPEN_TASK)),
                db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id:
        raise HTTPException(404, "Task not found")
    if task.status != TaskStatus.COMPLETED:
        raise HTTPException(400, "Only a completed task can be reopened")

    task.status = TaskStatus.REOPENED
    task.closed_at = None
    task.submitted_at = None
    task.reopen_count += 1
    task.reopened_by_id = user.id
    task.reopened_at = clock.now()
    # It has to be checked again once it comes back — but it is the doer's
    # problem now, not the auditor's, so the audit waits rather than sitting
    # on a list as though it were ready.
    task.requires_audit = True
    task.audit_state = AuditState.WAITING

    db.add(TaskComment(task_id=task.id, author_id=user.id,
                       body="Reopened by auditor." + (f" Reason: {reason.strip()}"
                                                      if reason.strip() else "")))
    flash.set(request, "reopened", task.title)
    notify.queue(db, task.doer, "task_rejected", task,
                 title=task.title, remark=reason.strip() or "Reopened for rework")
    db.commit()
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


# -------------------------------------------------------- false marking ----
@router.post("/tasks/{task_id}/false-mark")
def false_mark(task_id: int, request: Request, reason: str = Form(""),
               confirm: str = Form(""),
               user: User = Depends(require_right(Right.FALSE_MARK)),
               db: Session = Depends(get_db)):
    """Auditor asserts the doer closed this without actually doing it: −10."""
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id:
        raise HTTPException(404, "Task not found")
    if confirm != "yes":
        raise HTTPException(400, "False marking must be confirmed")
    if task.false_marked:
        raise HTTPException(400, "Already flagged as false marking")
    if task.status not in (TaskStatus.SUBMITTED, TaskStatus.COMPLETED):
        raise HTTPException(400, "Only a submitted or completed task can be flagged")

    task.false_marked = True
    task.false_marked_by_id = user.id
    task.false_marked_at = clock.now()
    task.false_mark_reason = reason.strip() or None

    # a false mark always sends the work back
    task.status = TaskStatus.REOPENED
    task.closed_at = None
    task.submitted_at = None
    task.reopen_count += 1
    task.reopened_by_id = user.id
    task.reopened_at = task.false_marked_at
    task.requires_audit = True
    task.audit_state = AuditState.WAITING

    db.add(TaskComment(
        task_id=task.id, author_id=user.id,
        body="⚠ Flagged as FALSE MARKING (−10 to score)."
             + (f" Reason: {reason.strip()}" if reason.strip() else "")))
    notify.queue(db, task.doer, "task_rejected", task, title=task.title,
                 remark="Flagged as false marking (−10). "
                        + (reason.strip() or "Please redo and resubmit."))
    db.commit()
    flash.set(request, "flagged", f"{task.doer.name} — −10 to their score")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/start")
def start_task(task_id: int, user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    """Kept only for tasks created before work started automatically.

    New tasks are already in progress the moment they are assigned, so this
    does nothing for them.
    """
    task = db.get(Task, task_id)
    if not task or task.doer_id != user.id:
        raise HTTPException(403, "Only the doer can start this task")
    if task.status == TaskStatus.PENDING:
        task.status = TaskStatus.IN_PROGRESS
        task.started_at = clock.now()
        db.commit()
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/submit")
async def submit_task(task_id: int, request: Request,
                      background: BackgroundTasks,
                      user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.doer_id != user.id:
        raise HTTPException(403, "Only the doer can submit this task")
    if task.status == TaskStatus.ON_HOLD:
        raise HTTPException(
            400, "This step's FMS run is on hold, so it cannot be submitted "
                 "yet. Whoever paused the run has to resume it first.")
    if task.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
        raise HTTPException(400, "Task is already closed")

    if task.requires_attachment and not task.proof_files:
        raise HTTPException(
            400,
            "This task needs proof attached before it can be submitted. "
            "Attach a photo, screenshot or file above — you can paste a "
            "screenshot with Ctrl+V — then submit again.")

    form = await request.form()
    note = (form.get("completion_note") or "").strip()
    # A task worth attaching proof to is worth a line saying what was done.
    # The proof on its own is a picture with no claim attached: the auditor
    # has to work out what it is meant to show, and the AI check has nothing
    # to compare the picture against. One sentence is enough, and people
    # were typing "done" anyway — this only stops the blank ones.
    if task.requires_attachment and not note:
        raise HTTPException(
            400,
            "Write a short note saying what you did before submitting. "
            "One line is enough — the person checking this needs to know "
            "what the attachment is meant to show.")
    task.completion_note = note or None

    # A decision step ends in one of two outcomes and the doer picks which.
    # Anything else is recorded as a pass, so an ordinary step routes the
    # only way it can.
    step = task.flow_step
    if step is not None and step.is_decision:
        choice = (form.get("decision") or "").strip().lower()
        if choice not in ("pass", "fail"):
            raise HTTPException(
                400, f"Choose an outcome: {step.yes_label} or {step.no_label}.")
        task.decision = choice
        label = step.yes_label if choice == "pass" else step.no_label
        db.add(TaskComment(task_id=task.id, author_id=user.id,
                           body=f"Decision: {label}."))

    captured = {k[6:]: v for k, v in form.items() if k.startswith("field_") and v}
    if captured:
        task.captured_data = json.dumps(captured)

    task.submitted_at = clock.now()
    if task.requires_audit:
        # Now, and only now, is it the auditor's to look at.
        task.status = TaskStatus.SUBMITTED
        task.audit_state = AuditState.PENDING
        db.commit()
        # And the flow moves on, WITHOUT waiting for the audit. The doer has
        # finished their part; whether anybody has checked it yet is a
        # question about the auditor, and a flow that waits on an audit
        # queue is a flow where one slow approval stops four people working.
        # The audit carries on alongside, and if it ends in a rejection the
        # work comes back to this doer on this same task.
        if task.flow_instance_id:
            flow_svc.advance_flow(db, task)
    else:
        task.status = TaskStatus.COMPLETED
        task.closed_at = task.submitted_at
        close_help_ticket(db, task)
        db.commit()
        if task.flow_instance_id:
            flow_svc.advance_flow(db, task)
    # Hand the finished work to the detective — AFTER the commit, and in the
    # background. It opens its own session and swallows its own failures, so
    # a slow or dead AI service can never be the reason a doer's submission
    # appears to fail. The worst case is no remark, which is where this
    # software was last week.
    if detective.available() and detective.watches(task):
        background.add_task(detective.review_quietly, task.id)

    flash.set(request, "submitted" if task.requires_audit else "completed",
              task.title)
    # Submitted from the pop-up on a list: go back to that list, on the same
    # tab and filter the person was reading, rather than dumping them on the
    # task page they were trying to avoid opening.
    return RedirectResponse(
        _safe_return(form.get("return_to"),
                     lastview.url(request, f"/tasks/{task_id}")),
        status_code=303)


def close_help_ticket(db: Session, task: Task) -> None:
    """A help request is finished the moment its delegation task is."""
    ticket = db.scalar(select(HelpTicket).where(HelpTicket.task_id == task.id,
                                                HelpTicket.status == HelpStatus.OPEN))
    if ticket:
        ticket.status = HelpStatus.CLOSED
        ticket.closed_at = clock.now()


# --------------------------------------------------------- audit status ----
@router.post("/tasks/{task_id}/audit-state")
def set_audit_state(task_id: int, request: Request, state: str = Form(...),
                    remark: str = Form(""),
                    user: User = Depends(require_right(Right.AUDIT_TASK)),
                    db: Session = Depends(get_db)):
    """Set Audit pending / completed / not required on any task, with a remark.

    Separate from the approve-or-send-back flow above: that one decides the
    *task*, this one records the *audit* — including on tasks that were never
    flagged for audit when they were created.
    """
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id or not can_view_task(user, task):
        raise HTTPException(404, "Task not found")
    try:
        new_state = AuditState(state)
    except ValueError:
        raise HTTPException(400, "Unknown audit status")

    if new_state == AuditState.COMPLETED and not remark.strip():
        raise HTTPException(400, "An audit remark is required to mark the audit complete.")
    if new_state in (AuditState.PENDING, AuditState.COMPLETED) \
            and not task.doer_finished:
        raise HTTPException(
            400, f"{task.doer.name} has not finished this task yet, so there "
                 "is nothing to audit. It will move to Audit pending by "
                 "itself the moment they mark it complete.")

    was = task.audit_state
    task.audit_state = new_state
    task.requires_audit = new_state != AuditState.NOT_REQUIRED

    if remark.strip():
        task.audit_remark = remark.strip()
    closed_now = False
    if new_state == AuditState.COMPLETED:
        task.auditor_id = user.id
        task.audited_at = clock.now()
    elif new_state == AuditState.NOT_REQUIRED:
        task.auditor_id = None
        task.audited_at = None
        if task.status == TaskStatus.SUBMITTED:
            # The doer finished it and it turns out nothing needed checking.
            # Close it the same way submitting an unaudited task would, or it
            # sits in "submitted" for ever — never audited, because no audit
            # is wanted, and never counted as done in anybody's score.
            task.status = TaskStatus.COMPLETED
            task.closed_at = task.submitted_at or clock.now()
            close_help_ticket(db, task)
            closed_now = True

    if was != new_state or remark.strip():
        db.add(TaskComment(
            task_id=task.id, author_id=user.id,
            body=f"Audit: {AUDIT_LABELS[was]} → {AUDIT_LABELS[new_state]}."
                 + (f" Remark: {remark.strip()}" if remark.strip() else "")))
    db.commit()
    if closed_now and task.flow_instance_id:
        # A flow step that closes has to let the next step start, exactly as
        # it would have done if it had never been flagged for audit.
        flow_svc.advance_flow(db, task)
    flash.set(request, "audited", AUDIT_LABELS[new_state])
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/audit")
def audit_task(task_id: int, request: Request, decision: str = Form(...),
               score: float = Form(8.0), remark: str = Form(""),
               user: User = Depends(require_right(Right.AUDIT_TASK)),
               db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.org_id != user.org_id:
        raise HTTPException(404, "Task not found")
    if task.status != TaskStatus.SUBMITTED:
        raise HTTPException(400, "Task is not awaiting audit")

    task.auditor_id = user.id
    task.audit_remark = remark.strip() or None
    task.audited_at = clock.now()

    if decision == "approve":
        task.audit_score = max(0.0, min(10.0, score))
        task.status = TaskStatus.COMPLETED
        task.audit_state = AuditState.COMPLETED
        task.closed_at = task.audited_at
        close_help_ticket(db, task)
        db.commit()
        flash.set(request, "audited", f"Approved — {task.title}")
        if task.flow_instance_id:
            flow_svc.advance_flow(db, task)
    else:
        task.status = TaskStatus.REJECTED
        # It WILL need auditing again — but not yet. The work is back with the
        # doer, so it waits rather than sitting on the auditor's list as
        # though it were ready to be looked at.
        task.audit_state = AuditState.WAITING
        task.submitted_at = None
        notify.queue(db, task.doer, "task_rejected", task,
                     title=task.title, remark=task.audit_remark or "—")
        db.commit()
        flash.set(request, "reopened", f"Sent back to {task.doer.name}")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.post("/tasks/{task_id}/comment")
def add_comment(task_id: int, body: str = Form(...),
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or not can_view_task(user, task):
        raise HTTPException(404, "Task not found")
    if body.strip():
        db.add(TaskComment(task_id=task.id, author_id=user.id, body=body.strip()))
        db.commit()
    return RedirectResponse(f"/tasks/{task_id}#notes", status_code=303)



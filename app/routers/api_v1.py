"""The programmatic interface: /api/v1, used with an API key.

Every call is `Authorization: Bearer <key>` (or `X-API-Key`). A key carries
permissions, and acts as one person: tasks it creates are assigned by that
person and need that person's right to create tasks.

Answers are JSON. Proof files go up as a multipart upload; a start question that wants a
file cannot be answered through it.
"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import (ApiKey, AuditState, Attachment, Branch, LINK_STORAGE, read_link, Flow, Priority, Right, Task, TaskComment,
                      TaskSource, TaskStatus, User, CONTEXT_PEOPLE)
from .. import clock
from ..services import apikeys, attach, flowform, holidays, notify, scoring, shrink, storage
from ..services import flows as flow_svc

router = APIRouter(prefix="/api/v1")


def key_for(*needed: str):
    """The caller's key, checked: real, not revoked, not over the limit, and
    allowed to do at least one of `needed` (no argument = any key)."""
    def _dep(request: Request, db: Session = Depends(get_db)) -> ApiKey:
        raw = ""
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            raw = auth[7:].strip()
        raw = raw or (request.headers.get("x-api-key") or "").strip()
        row = apikeys.lookup(db, raw)
        if row is None:
            raise HTTPException(401, "Missing, wrong or revoked API key.")
        if apikeys.too_many(row.id):
            raise HTTPException(429, "Too many requests — at most "
                                     f"{apikeys.LIMIT_PER_MINUTE} a minute per key.")
        if needed and not (apikeys.scopes_of(row) & set(needed)):
            raise HTTPException(403, "This key may not do that. It needs: "
                                     + " or ".join(needed) + ".")
        apikeys.touch(db, row)
        return row
    return _dep


def _iso(d):
    return d.isoformat(timespec="seconds") if d else None


def _person(u: User | None):
    return {"id": u.id, "name": u.name, "email": u.email} if u else None


def _task(t: Task) -> dict:
    return {
        "id": t.id, "ref": t.ref, "title": t.title, "details": t.details,
        "status": t.status.value, "priority": t.priority.value,
        "source": t.source.value, "due_at": _iso(t.due_at),
        "created_at": _iso(t.created_at), "started_at": _iso(t.started_at),
        "submitted_at": _iso(t.submitted_at), "closed_at": _iso(t.closed_at),
        "doer": _person(t.doer), "assigner": _person(t.assigner),
        "branch": ({"id": t.branch.id, "name": t.branch.name} if t.branch else None),
        "flow_run_id": t.flow_instance_id, "requires_audit": t.requires_audit,
        "false_marked": t.false_marked, "completion_note": t.completion_note,
    }


# --------------------------------------------------------------- who ------
@router.get("/me")
def me(key: ApiKey = Depends(key_for())):
    return {"key": key.name, "scopes": sorted(apikeys.scopes_of(key)),
            "acts_as": _person(key.acting_user)}


@router.get("/users")
def users(key: ApiKey = Depends(key_for()), db: Session = Depends(get_db)):
    rows = db.scalars(select(User).where(User.org_id == key.org_id,
                                         User.active.is_(True)).order_by(User.name)).all()
    return {"users": [{"id": u.id, "name": u.name, "email": u.email,
                       "role": u.role.value,
                       "branch": ({"id": u.branch.id, "name": u.branch.name}
                                  if u.branch else None)} for u in rows]}


@router.get("/branches")
def branches(key: ApiKey = Depends(key_for()), db: Session = Depends(get_db)):
    rows = db.scalars(select(Branch).where(Branch.org_id == key.org_id)
                      .order_by(Branch.name)).all()
    return {"branches": [{"id": b.id, "name": b.name} for b in rows]}


# ------------------------------------------------------------- scores -----
@router.get("/scores")
def scores(date_from: str = "", date_to: str = "", days: int = 7,
           branch_id: int | None = None, doer_id: int | None = None,
           key: ApiKey = Depends(key_for("scores")), db: Session = Depends(get_db)):
    """The EM score for a period: everyone, one company, or one person."""
    from .dashboard import _pack
    try:
        start, end = scoring.resolve_window(date_from or None, date_to or None, days)
    except ValueError:
        raise HTTPException(400, "Dates are YYYY-MM-DD.")
    board = scoring.scoreboard(db, key.org_id, start, end, branch_id, doer_id)
    return {
        "from": start.date().isoformat(), "to": end.date().isoformat(),
        "overall": _pack(board["overall"]),
        "people": [{"id": r["user"].id, "name": r["user"].name,
                    "email": r["user"].email,
                    "branch": r["user"].branch.name if r["user"].branch else None,
                    **_pack(r["card"])} for r in board["people"]],
        "branches": [{"id": r["branch"].id if r["branch"] else None,
                      "name": r["branch"].name if r["branch"] else "Unassigned",
                      **_pack(r["card"])} for r in board["branches"]],
    }


# -------------------------------------------------------------- tasks -----
@router.get("/tasks")
def tasks(status: str = "", doer_id: int | None = None, branch_id: int | None = None,
          source: str = "", due_from: str = "", due_to: str = "",
          limit: int = 100, offset: int = 0,
          key: ApiKey = Depends(key_for("tasks_read")), db: Session = Depends(get_db)):
    q = select(Task).where(Task.org_id == key.org_id)
    try:
        if status:
            q = q.where(Task.status == TaskStatus(status))
        if source:
            q = q.where(Task.source == TaskSource(source))
        if due_from:
            q = q.where(Task.due_at >= datetime.fromisoformat(due_from))
        if due_to:
            q = q.where(Task.due_at <= datetime.fromisoformat(due_to))
    except ValueError:
        raise HTTPException(400, "A filter value is not valid (status, source or date).")
    if doer_id:
        q = q.where(Task.doer_id == doer_id)
    if branch_id:
        q = q.where(Task.branch_id == branch_id)
    limit = max(1, min(limit, 500))
    rows = db.scalars(q.order_by(Task.due_at.desc(), Task.id.desc())
                      .limit(limit).offset(max(0, offset))).all()
    return {"count": len(rows), "limit": limit, "offset": max(0, offset),
            "tasks": [_task(t) for t in rows]}


@router.get("/tasks/{task_id}")
def task_one(task_id: int, key: ApiKey = Depends(key_for("tasks_read")),
             db: Session = Depends(get_db)):
    t = db.get(Task, task_id)
    if not t or t.org_id != key.org_id:
        raise HTTPException(404, "No such task.")
    out = _task(t)
    out["comments"] = [{"by": c.author.name, "at": _iso(c.created_at), "body": c.body}
                       for c in t.comments]
    return out


class NewTask(BaseModel):
    title: str = Field(min_length=1, max_length=250)
    details: str = ""
    doer_ids: list[int] = []
    doer_emails: list[str] = []
    due_at: str
    priority: str = "medium"
    branch_id: int | None = None
    requires_audit: bool = False
    requires_attachment: bool = True


@router.post("/tasks", status_code=201)
def task_create(body: NewTask, key: ApiKey = Depends(key_for("tasks_write")),
                db: Session = Depends(get_db)):
    """One task per person, assigned by the key's person."""
    boss = key.acting_user
    if not boss.has(Right.CREATE_TASK):
        raise HTTPException(403, f"{boss.name}, whom this key acts as, may not "
                                 "create tasks.")
    try:
        prio = Priority(body.priority)
        due = datetime.fromisoformat(body.due_at)
    except ValueError:
        raise HTTPException(400, "priority is low, medium or high; due_at is "
                                 "like 2026-11-30T18:00:00.")
    doers, seen = [], set()
    for did in body.doer_ids:
        u = db.get(User, did)
        if not u or u.org_id != key.org_id or not u.active:
            raise HTTPException(400, f"Unknown doer id {did}.")
        if u.id not in seen:
            seen.add(u.id); doers.append(u)
    for mail in body.doer_emails:
        u = db.scalar(select(User).where(User.org_id == key.org_id,
                                         User.email == mail.strip().lower(),
                                         User.active.is_(True)))
        if not u:
            raise HTTPException(400, f"No active person with the email {mail}.")
        if u.id not in seen:
            seen.add(u.id); doers.append(u)
    if not doers:
        raise HTTPException(400, "Give doer_ids or doer_emails — who is to do it.")
    if len(doers) > 50:
        raise HTTPException(400, "At most 50 people in one call.")
    if body.branch_id:
        b = db.get(Branch, body.branch_id)
        if not b or b.org_id != key.org_id:
            raise HTTPException(400, "That is not one of your companies.")

    made = []
    for person in doers:
        due_dt, moved = holidays.shift_due(
            db, key.org_id, due, body.branch_id or person.branch_id)
        t = Task(org_id=key.org_id, branch_id=body.branch_id or person.branch_id,
                 title=body.title.strip(), details=body.details.strip() or None,
                 assigner_id=boss.id, doer_id=person.id, priority=prio,
                 source=TaskSource.DELEGATION, due_at=due_dt,
                 requires_audit=body.requires_audit,
                 requires_attachment=body.requires_attachment)
        db.add(t)
        db.flush()
        db.add(TaskComment(task_id=t.id, author_id=boss.id,
                           body=f"Created through the API key “{key.name}”."
                           + (f" Due date moved to {due_dt:%d/%m/%Y %I:%M %p} — "
                              f"closed day ({moved})." if moved else "")))
        notify.queue_task_assigned(db, t)
        made.append(t)
    db.commit()
    return {"created": [_task(t) for t in made]}


# ------------------------------------------- notes, proof, mark done ------
def _task_to_act_on(db: Session, key: ApiKey, task_id: int, *, doer_only=False) -> Task:
    """The task, if the person this key acts as may work on it.

    Same people as the website: the doer, and anybody who may edit tasks
    (owners and admins always). Adding a note or proof also lets the assigner."""
    t = db.get(Task, task_id)
    if not t or t.org_id != key.org_id:
        raise HTTPException(404, "No such task.")
    u = key.acting_user
    ok = (t.doer_id == u.id or u.has(Right.EDIT_TASK)
          or (not doer_only and t.assigner_id == u.id))
    if not ok:
        raise HTTPException(403, f"{u.name}, whom this key acts as, may not "
                                 "work on this task.")
    return t


def _not_closed(t: Task):
    if t.status == TaskStatus.CANCELLED:
        raise HTTPException(400, "This task is cancelled.")
    if t.status == TaskStatus.ON_HOLD:
        raise HTTPException(400, "This step's FMS run is on hold — resume it first.")


class NoteIn(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


@router.post("/tasks/{task_id}/notes", status_code=201)
def task_note(task_id: int, body: NoteIn,
              key: ApiKey = Depends(key_for("tasks_update")),
              db: Session = Depends(get_db)):
    t = _task_to_act_on(db, key, task_id)
    c = TaskComment(task_id=t.id, author_id=key.acting_user_id,
                    body=body.body.strip())
    db.add(c)
    db.commit()
    return {"ok": True, "task_id": t.id, "note_id": c.id}


@router.post("/tasks/{task_id}/proof", status_code=201)
async def task_proof(task_id: int, file: UploadFile = File(...),
                     key: ApiKey = Depends(key_for("tasks_update")),
                     db: Session = Depends(get_db)):
    """Attach one file (photo, screenshot, PDF…) as proof. Multipart upload,
    field name `file`. Same size and type limits as the website."""
    t = _task_to_act_on(db, key, task_id)
    _not_closed(t)
    if storage.mode() not in ("local", "db"):
        raise HTTPException(400, "File uploads are not available on this server.")
    data = await file.read()
    name = (file.filename or "proof.png").strip()
    data, ctype, name = shrink.shrink(data, file.content_type or "", name)
    err = storage.check(name, ctype, len(data))
    if err:
        raise HTTPException(400, err)
    row = attach.save(db, t.id, key.acting_user_id, name, ctype, data)
    db.commit()
    return {"ok": True, "task_id": t.id, "attachment_id": row.id,
            "filename": row.filename, "size": row.size}


class ProofLink(BaseModel):
    url: str
    name: str = ""


@router.post("/tasks/{task_id}/proof-link", status_code=201)
def task_proof_link(task_id: int, body: ProofLink,
                    key: ApiKey = Depends(key_for("tasks_update")),
                    db: Session = Depends(get_db)):
    """Attach proof that lives elsewhere (a Drive link, say)."""
    t = _task_to_act_on(db, key, task_id)
    _not_closed(t)
    link, problem = read_link(body.url)
    if problem or not link:
        raise HTTPException(400, problem or "Give a url starting with http:// or https://.")
    row = Attachment(task_id=t.id, uploaded_by_id=key.acting_user_id,
                     filename=(body.name.strip() or "Link")[:250],
                     stored_name=link, size=0, content_type="",
                     storage=LINK_STORAGE)
    db.add(row)
    db.commit()
    return {"ok": True, "task_id": t.id, "attachment_id": row.id}


class DoneIn(BaseModel):
    note: str = ""
    decision: str = ""        # only for an FMS decision step: pass or fail


@router.post("/tasks/{task_id}/complete")
def task_complete(task_id: int, body: DoneIn,
                  key: ApiKey = Depends(key_for("tasks_update")),
                  db: Session = Depends(get_db)):
    """Mark a task done — the same as the doer pressing Submit.

    A task that needs proof is refused until proof is attached (use /proof
    first) and a note is given. A task that needs an audit goes to the
    auditor as "submitted" rather than "completed"."""
    from .tasks import close_help_ticket     # here: tasks.py is a heavy import
    t = _task_to_act_on(db, key, task_id, doer_only=True)
    _not_closed(t)
    if t.status in (TaskStatus.COMPLETED,):
        raise HTTPException(400, "Task is already closed.")
    note = (body.note or "").strip()
    if t.requires_attachment and not t.proof_files:
        raise HTTPException(400, "This task needs proof first — attach it with "
                                 "POST /tasks/{id}/proof or /proof-link, then complete it.")
    if t.requires_attachment and not note:
        raise HTTPException(400, "Give a short note saying what was done.")
    t.completion_note = note or None
    boss = key.acting_user
    step = t.flow_step
    if step is not None and step.is_decision:
        choice = (body.decision or "").strip().lower()
        if choice not in ("pass", "fail"):
            raise HTTPException(400, f"Send decision: pass ({step.yes_label}) "
                                     f"or fail ({step.no_label}).")
        t.decision = choice
        label = step.yes_label if choice == "pass" else step.no_label
        db.add(TaskComment(task_id=t.id, author_id=boss.id, body=f"Decision: {label}."))
    if t.doer_id != boss.id:
        db.add(TaskComment(task_id=t.id, author_id=boss.id,
                           body=f"Marked done through the API key “{key.name}”."))
    t.submitted_at = clock.now()
    if t.requires_audit:
        t.status = TaskStatus.SUBMITTED
        t.audit_state = AuditState.PENDING
        db.commit()
    else:
        t.status = TaskStatus.COMPLETED
        t.closed_at = t.submitted_at
        close_help_ticket(db, t)
        db.commit()
    if t.flow_instance_id:
        flow_svc.advance_flow(db, t)
    db.refresh(t)
    return {"ok": True, "task": _task(t)}


# --------------------------------------------------------------- flows ----
@router.get("/flows")
def flows(key: ApiKey = Depends(key_for("flows_write", "tasks_read")),
          db: Session = Depends(get_db)):
    rows = db.scalars(select(Flow).where(Flow.org_id == key.org_id,
                                         Flow.active.is_(True)).order_by(Flow.name)).all()
    return {"flows": [{
        "id": f.id, "name": f.name, "branch_id": f.branch_id,
        "needs_company": any(s.doer_dept for s in f.steps) and f.branch_id is None,
        "questions": [{"label": q["label"], "type": q["type"],
                       "options": q["options"], "required": q["required"]}
                      for q in f.start_form_fields]} for f in rows]}


class StartRun(BaseModel):
    answers: dict[str, str] = {}
    branch_id: int | None = None
    reference: str = ""


@router.post("/flows/{flow_id}/start", status_code=201)
def flow_start(flow_id: int, body: StartRun,
               key: ApiKey = Depends(key_for("flows_write")),
               db: Session = Depends(get_db)):
    """Start an FMS run, answering its start form by question label."""
    boss = key.acting_user
    flow = db.get(Flow, flow_id)
    if not flow or flow.org_id != key.org_id:
        raise HTTPException(404, "No such flow.")
    if not flow.active:
        raise HTTPException(400, f"“{flow.name}” is switched off.")
    branch = body.branch_id or flow.branch_id
    if branch is not None:
        b = db.get(Branch, branch)
        if not b or b.org_id != key.org_id:
            raise HTTPException(400, "That is not one of your companies.")
    if any(s.doer_dept for s in flow.steps) and branch is None:
        raise HTTPException(400, "This flow needs branch_id — which company the run is for.")
    blocked = flow_svc.start_blockers(db, flow, branch)
    if blocked:
        raise HTTPException(400, " ".join(blocked))

    known = {f["label"] for f in flow.start_form_fields}
    extra = [k for k in body.answers if k not in known]
    if extra:
        raise HTTPException(400, "Not questions of this flow: " + ", ".join(extra)
                            + ". Questions are: " + ", ".join(sorted(known)) + ".")
    context = {}
    for field in flow.start_form_fields:
        if field["type"] == "file":
            if field["required"]:
                raise HTTPException(
                    400, f"'{field['label']}' needs a file, which cannot be sent "
                         "through the API. Start this flow from the website.")
            continue
        value, person, problem = flowform.check_answer(
            db, flow.org_id, field, body.answers.get(field["label"]))
        if problem:
            raise HTTPException(400, problem)
        if not value:
            continue
        context[field["label"]] = value
        if person is not None:
            context.setdefault(CONTEXT_PEOPLE, {})[field["label"]] = person.id
    try:
        inst = flow_svc.start_flow(db, flow, body.reference, boss, {}, context,
                                   branch_id=branch)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"run_id": inst.id, "ref": inst.ref, "reference": inst.reference,
            "steps_opened": [_task(t) for t in inst.tasks if t.flow_step
                             and t.flow_step.position == inst.current_position]}


# ------------------------------------------------------- productivity -----
# One call for the Google Sheet "GCS HO productivity report": the follow-up
# and audit figures for a date window, worked out by the SAME code as
# Reports -> 4 Follow-ups and Reports -> 5 Audit, so the sheet and the
# screen can never show two different numbers. Scores come from /scores.
@router.get("/productivity")
def productivity(date_from: str, date_to: str,
                 key: ApiKey = Depends(key_for("scores")),
                 db: Session = Depends(get_db)):
    from .reports import (build_filters, _followup_rows, _scoped, _apply_common,
                          _between, _basis_col, SOURCES, SOURCE_OF, DESKS)
    from ..models import Followup
    viewer = key.acting_user
    if not (viewer.can_see_all_reports or viewer.can_follow_up):
        raise HTTPException(403, f"{viewer.name}, whom this key acts as, needs the "
                                 "\u201cSee everyone\u2019s reports\u201d right.")
    try:
        datetime.strptime(date_from, "%Y-%m-%d")
        datetime.strptime(date_to, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Dates are YYYY-MM-DD.")

    # ---- follow-ups: exactly the Follow-ups report ----
    f = build_filters(db, viewer, "/reports/followups", date_from, date_to, "", "")
    fu = _followup_rows(db, viewer, f)
    ticks = db.scalars(select(Followup).where(
        Followup.org_id == key.org_id,
        Followup.day >= fu["start"], Followup.day <= fu["end"])).all()
    chased_by: dict[str, int] = {}
    for t in ticks:
        if t.by:
            chased_by[t.by.name] = chased_by.get(t.by.name, 0) + 1

    # ---- audits: exactly the Audit report (planned date basis) ----
    fa = build_filters(db, viewer, "/reports/audit", date_from, date_to, "", "")
    base = _between(_apply_common(_scoped(viewer, select(Task)), fa),
                    _basis_col(fa.basis), fa)
    fields = ("pending", "completed", "waiting", "not_required", "total")
    grid = {k: {x: 0 for x in fields} for k in SOURCES}
    for t in db.scalars(base).all():
        k = SOURCE_OF.get(t.source)
        if k is None:
            continue
        if t.audit_state.value in grid[k]:
            grid[k][t.audit_state.value] += 1
        grid[k]["total"] += 1
    grand = {x: sum(grid[k][x] for k in SOURCES) for x in fields}

    audited = db.scalars(select(Task).where(
        Task.org_id == key.org_id, Task.audit_state == AuditState.COMPLETED,
        Task.audited_at >= datetime.combine(fa.date_from, datetime.min.time()),
        Task.audited_at <= datetime.combine(fa.date_to, datetime.max.time()))).all()
    audited_by: dict[str, int] = {}
    for t in audited:
        who = t.auditor.name if getattr(t, "auditor", None) else "Unknown"
        audited_by[who] = audited_by.get(who, 0) + 1

    return {
        "from": fu["start"].isoformat(), "to": fu["end"].isoformat(),
        "followups": {
            "desks": {k: {"label": DESKS[k]["label"], **v}
                      for k, v in fu["totals"].items()},
            "total": fu["grand"],
            "chased_by": chased_by,
        },
        "audit": {
            "basis": "planned date",
            "by_type": {SOURCES[k]["label"]: v for k, v in grid.items()},
            "total": grand,
            "audited_in_window_by": audited_by,
        },
    }

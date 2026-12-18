"""Client feedback escalation: settings, a read-now, and the tickets seen."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .. import clock, flash
from ..db import get_db
from ..deps import manager_up, require_right
from ..models import Branch, FeedbackTicket, FeedbackWatch, Right, User
from ..services import approvals, fbwatch
from ..templating import templates

router = APIRouter()


def _watch(db: Session, user: User, wid: int) -> FeedbackWatch:
    w = db.get(FeedbackWatch, wid)
    if not w or w.org_id != user.org_id:
        raise HTTPException(404, "No such feedback sheet.")
    return w


def _date(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


@router.get("/feedback-escalation", response_class=HTMLResponse)
def page(request: Request, user: User = Depends(manager_up),
         db: Session = Depends(get_db)):
    watches = fbwatch.ensure_watches(db, user.org_id)
    people = list(db.scalars(select(User).where(
        User.org_id == user.org_id, User.active.is_(True)).order_by(User.name)).all())
    branches = list(db.scalars(select(Branch).where(
        Branch.org_id == user.org_id).order_by(Branch.name)).all())
    tickets = list(db.scalars(
        select(FeedbackTicket).where(FeedbackTicket.org_id == user.org_id)
        .options(selectinload(FeedbackTicket.task))
        .order_by(FeedbackTicket.escalated_on.desc(), FeedbackTicket.id.desc())
        .limit(60)).all())
    return templates.TemplateResponse(request, "feedback_escalation.html", {
        "user": user, "watches": watches, "people": people,
        "branches": branches, "tickets": tickets,
        "robot": approvals.robot(), "google": approvals.enabled(),
        "can_set": user.has(Right.MANAGE_USER), "beat": fbwatch.HEARTBEAT,
        "app_url": fbwatch.APP_URL,
    })


@router.post("/feedback-escalation/{wid}")
def save(wid: int, request: Request, sheet: str = Form(""), tab: str = Form(""),
         to_id: int = Form(0), branch_id: int = Form(0), hours: int = Form(24),
         start_from: str = Form(""), sheet_names: str = Form(""),
         active: str = Form(""), email_on: str = Form(""),
         user: User = Depends(require_right(Right.MANAGE_USER)),
         db: Session = Depends(get_db)):
    w = _watch(db, user, wid)
    sid = approvals.sheet_id_from(sheet) if sheet.strip() else (w.sheet_id or "")
    if sheet.strip() and not sid:
        raise HTTPException(400, "That does not look like a Google Sheet link.")
    person = db.get(User, to_id) if to_id else None
    if to_id and (not person or person.org_id != user.org_id):
        raise HTTPException(400, "Pick the person from the list.")
    branch = db.get(Branch, branch_id) if branch_id else None
    if branch_id and (not branch or branch.org_id != user.org_id):
        raise HTTPException(400, "Pick the company from the list.")
    if not 1 <= hours <= 240:
        raise HTTPException(400, "Resolution time: between 1 and 240 hours.")
    switching_on = bool(active) and not w.active
    if bool(active) and person is None:
        raise HTTPException(400, "Choose who the escalation goes to before switching it on.")
    w.sheet_id, w.tab = sid or None, (tab.strip() or "FB Tickets")
    w.escalate_to_id = person.id if person else None
    w.branch_id = branch.id if branch else None
    w.hours = hours
    w.sheet_names = sheet_names.strip()[:160] or None
    picked = _date(start_from)
    if picked is not None:
        w.start_from = picked
    elif switching_on and w.start_from is None:
        # "Latest feedback" means from now on: older tickets are only counted.
        w.start_from = clock.now()
    if switching_on:
        w.assigner_id = user.id
    w.active = bool(active)
    w.email_on = bool(email_on)
    db.commit()
    got = fbwatch.read_watch(db, w)
    flash.set(request, "saved" if got["ok"] else "error",
              f"{w.label}: saved. {w.last_note}" if got["ok"]
              else f"{w.label}: saved, but reading the sheet failed. {got['why']}")
    return RedirectResponse("/feedback-escalation", status_code=303)


@router.post("/feedback-escalation/{wid}/read")
def read_now(wid: int, request: Request, user: User = Depends(manager_up),
             db: Session = Depends(get_db)):
    w = _watch(db, user, wid)
    got = fbwatch.read_watch(db, w)
    flash.set(request, "saved" if got["ok"] else "error",
              f"{w.label}: {w.last_note}" if got["ok"] else f"{w.label}: {got['why']}")
    return RedirectResponse("/feedback-escalation", status_code=303)

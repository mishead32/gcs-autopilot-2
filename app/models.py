"""MIDAP-style data model.

Every row that belongs to a customer carries `org_id` so the same codebase can
run GCS internally today and serve multiple tenants later without a rewrite.
"""
from __future__ import annotations

import enum
import json
import re
from datetime import datetime, date

from sqlalchemy import (
    String, Integer, DateTime, Date, Boolean, ForeignKey, Text, Float, Enum,
    LargeBinary, UniqueConstraint, and_, event, select, func
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.orm import Session as SASession

from . import clock
from .db import Base


# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------
class Role(str, enum.Enum):
    OWNER = "owner"        # CMD level - sees everything across branches
    ADMIN = "admin"        # can configure flows, users, branches
    MANAGER = "manager"    # can delegate and audit within their department
    DOER = "doer"          # executes assigned tasks


class Priority(str, enum.Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


# How much each priority counts for in the score. A HIGH task is worth five
# ordinary tasks, MEDIUM two, LOW one. The doer still sees one task on their
# list — the weight only changes what it is worth, never how many rows appear.
PRIORITY_WEIGHT = {
    Priority.HIGH: 5,
    Priority.MEDIUM: 2,
    Priority.LOW: 1,
}
PRIORITY_ORDER = {Priority.HIGH: 0, Priority.MEDIUM: 1, Priority.LOW: 2}


def weight_of(priority: "Priority") -> int:
    return PRIORITY_WEIGHT.get(priority, 1)


# Stored as plain text rather than a native PostgreSQL enum type. A native
# enum is a schema object in its own right: renaming a level then means
# ALTER TYPE, which cannot be done and used in the same transaction, and a
# live upgrade dies on "invalid input value for enum priority". Text costs
# nothing here and lets the levels change with an ordinary UPDATE.
PriorityCol = Enum(Priority, native_enum=False, length=20,
                   values_callable=lambda e: [m.name for m in e])


class TaskStatus(str, enum.Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"     # doer marked done, waiting on audit
    COMPLETED = "completed"
    REJECTED = "rejected"       # auditor sent it back
    REOPENED = "reopened"       # auditor pulled a closed task back open
    ON_HOLD = "on_hold"         # its FMS run is paused — nobody's problem yet
    CANCELLED = "cancelled"


# Work that is not on anybody's plate right now. A cancelled task was
# un-planned; a held one is frozen while its FMS run is paused. Neither may
# count as "not done" in a score, sit on the follow-up desk, or turn red as
# overdue — in each case it would punish somebody for a decision that was
# taken above them. Everywhere one of those questions is asked, this is the
# set to ask it about.
PARKED_STATES = (TaskStatus.CANCELLED, TaskStatus.ON_HOLD)

# Still owed by the person doing it, in the four states that mean so.
OWED_STATES = (TaskStatus.PENDING, TaskStatus.IN_PROGRESS,
               TaskStatus.REJECTED, TaskStatus.REOPENED)


def overdue_clause():
    """"Late" as a database query — the same rule as Task.is_overdue.

    There were two answers to one question. The property below excludes
    work handed in (the doer has finished; the audit queue is not their
    fault) and an FMS step whose turn has not come (its date is a plan,
    and a slow run leaves that plan weeks in the past before anybody is
    asked for anything). The task list asked the database a cruder
    question — open, and the date has gone — and so counted both.

    The CMD board said 20 FMS overdue; clicking the 20 opened a list of
    41. Neither number was a lie about the data; they were answers to
    two different questions, which is worse, because the page offered
    them as the same one.
    """
    return and_(Task.status.in_(OWED_STATES),
                Task.submitted_at.is_(None),
                Task.flow_waiting.is_(False),
                Task.due_at < clock.now())


def owed_clause():
    """Open and still with the doer, late or not."""
    return Task.status.in_(OWED_STATES)


class AuditState(str, enum.Enum):
    """Where a task stands with the auditor, shown on every task.

    Kept separate from TaskStatus on purpose: a task can be COMPLETED and still
    be waiting for someone to audit it, and the doer's dashboard needs to show
    both facts at once.

    WAITING is the state that was missing. A task flagged for audit used to be
    "Audit pending" from the moment it was created, so the auditor's list was
    full of work nobody had started — and it was possible to audit a job that
    had not been done. Nothing is pending until the doer finishes it.
    """
    NOT_REQUIRED = "not_required"
    WAITING = "waiting"          # needs an audit, but the work is not done yet
    PENDING = "pending"          # finished, and now genuinely waiting on the auditor
    COMPLETED = "completed"


AUDIT_LABELS = {
    AuditState.NOT_REQUIRED: "Not required",
    AuditState.WAITING: "Audit after it's done",
    AuditState.PENDING: "Audit pending",
    AuditState.COMPLETED: "Audit completed",
}

# The states an auditor can actually set by hand. WAITING is not among them:
# it is what the software puts a task in until the doer finishes, and setting
# it from the outside would only be a way to hide finished work.
AUDIT_SETTABLE = [AuditState.PENDING, AuditState.COMPLETED,
                  AuditState.NOT_REQUIRED]


class HelpStatus(str, enum.Enum):
    """A help ticket one employee raises with another."""
    OPEN = "open"           # delegation task created, helper hasn't finished
    DECLINED = "declined"   # helper can't take it; the task is cancelled
    CLOSED = "closed"       # the delegation task was completed


class Right(str, enum.Enum):
    """Fine-grained rights, granted per user when the account is created.

    These sit *on top of* the role. A doer with EDIT_TASK can edit tasks they
    can already see; it never widens which rows they can see.
    """
    CREATE_TASK = "create_task"     # delegate work to others
    EDIT_TASK = "edit_task"         # change title/details/due/priority/doer
    DELETE_TASK = "delete_task"     # remove a task entirely
    AUDIT_TASK = "audit_task"       # approve / send back a submission
    REOPEN_TASK = "reopen_task"     # pull a closed task back open
    FALSE_MARK = "false_mark"       # flag a bogus completion (-10 to the doer)
    MANAGE_FLOW = "manage_flow"     # create / edit FMS templates
    MANAGE_USER = "manage_user"     # create users, set rights
    VIEW_ALL_BRANCHES = "view_all_branches"
    # Who chases the work that has not been done. PC covers Checklist + FMS,
    # EA covers Delegation. Kept as rights rather than a fixed job title so a
    # stand-in can be given it for a week without inventing a new role.
    FOLLOWUP_CHECKLIST_FMS = "followup_checklist_fms"   # the PC
    FOLLOWUP_DELEGATION = "followup_delegation"         # the EA
    # Reports are open to everybody, but without this right they only ever
    # show a person their OWN work. Tick it and the same pages cover the
    # whole company — including other people's EM scores. It is the one
    # right here that widens what someone can SEE rather than what they can
    # do, which is why it is not handed out with any role by default.
    VIEW_ALL_REPORTS = "view_all_reports"
    # Moving a deadline changes whether the work was late, which is half of
    # every EM score. Kept as its own right so it can be held by the few
    # people answerable for the numbers rather than by anyone who may edit
    # a task's wording.
    CHANGE_DUE_DATE = "change_due_date"


RIGHT_LABELS = {
    Right.CREATE_TASK: "Delegate tasks",
    Right.EDIT_TASK: "Edit tasks",
    Right.DELETE_TASK: "Delete tasks",
    Right.AUDIT_TASK: "Audit submissions",
    Right.REOPEN_TASK: "Reopen closed tasks",
    Right.FALSE_MARK: "Flag false marking (−10)",
    Right.MANAGE_FLOW: "Manage FMS flows",
    Right.MANAGE_USER: "Manage users & rights",
    Right.VIEW_ALL_BRANCHES: "See all branches",
    Right.FOLLOWUP_CHECKLIST_FMS: "Follow up Checklist & FMS (PC)",
    Right.FOLLOWUP_DELEGATION: "Follow up Delegation (EA)",
    Right.VIEW_ALL_REPORTS: "See everyone's reports",
    Right.CHANGE_DUE_DATE: "Change a task's planned date",
}

# What each role gets by default when a user is created.
DEFAULT_RIGHTS = {
    Role.OWNER: [r for r in Right],
    Role.ADMIN: [r for r in Right],
    # Deliberately NOT VIEW_ALL_REPORTS: a manager's reports stay inside the
    # branch they run until somebody decides otherwise. Handing it out with
    # the role would quietly widen what every existing manager can see.
    Role.MANAGER: [Right.CREATE_TASK, Right.EDIT_TASK, Right.AUDIT_TASK,
                   Right.REOPEN_TASK, Right.FALSE_MARK],
    Role.DOER: [],
}


class TaskSource(str, enum.Enum):
    DELEGATION = "delegation"   # one-off task assigned by a person
    RECURRING = "recurring"     # spawned by a recurrence rule
    FLOW = "flow"               # a step inside a running flow instance


# The short name a person says out loud: "DEL-14 is still open", "who has
# CL-07". Each kind of work counts on its own, so the numbers stay small and
# the prefix already tells you where to look for it.
REF_PREFIX = {
    TaskSource.DELEGATION: "DEL",
    TaskSource.RECURRING: "CL",
    # An FMS step does NOT get a number of its own. It belongs to a
    # submission, and carries that submission's number with its step
    # position beside it: "FMS-12 · Step 2 of 4". This entry is what such a
    # task's reference is PREFIXED with, because it is the submission's
    # prefix — it is not a separate series, and nothing numbers from it.
    TaskSource.FLOW: "FMS",
}

# The submission's own series. The same string as above on purpose: one run
# of an FMS flow and its steps are one piece of work with one name.
RUN_PREFIX = "FMS"


def ref_text(prefix: str, n: int) -> str:
    """DEL-01 … DEL-99, then DEL-100. Two digits is what people expect to
    read; past ninety-nine it simply grows rather than wrapping."""
    return f"{prefix}-{n:02d}"


class Recurrence(str, enum.Enum):
    DAILY = "daily"
    WEEKLY = "weekly"
    FORTNIGHTLY = "fortnightly"     # every second week, on chosen weekdays
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"         # every third month
    WEEKDAYS = "weekdays"
    # Once a year: domain renewals, licences, subscriptions. day_of holds the
    # month and day together as MMDD — 417 is 17 April, 1231 is 31 December —
    # because a yearly rule needs both and the rule has only one column for it.
    YEARLY = "yearly"


FREQ_LABELS = {
    Recurrence.DAILY: "Daily",
    Recurrence.WEEKLY: "Weekly",
    Recurrence.FORTNIGHTLY: "Fortnightly",
    Recurrence.MONTHLY: "Monthly",
    Recurrence.QUARTERLY: "Quarterly",
    Recurrence.YEARLY: "Yearly",
    Recurrence.WEEKDAYS: "Weekly",     # only ever seen on an older rule
}

# The six offered, most often first.
#
# Weekdays is deliberately not among them. "Monday to Friday" is Weekly with
# five days ticked, and offering it twice made people choose between two
# names for one thing — then wonder why one of them would not let them add
# Saturday. Rules already saved as Weekdays keep working and are converted on
# the next upgrade.
FREQ_ORDER = [Recurrence.DAILY, Recurrence.WEEKLY, Recurrence.FORTNIGHTLY,
              Recurrence.MONTHLY, Recurrence.QUARTERLY, Recurrence.YEARLY]


class MonthMode(str, enum.Enum):
    """The two ways people say when in the month something happens.

    "the 5th of every month" and "the first Saturday of every month" are both
    monthly, and neither can be written as the other: the 5th moves around the
    week, and the first Saturday moves around the dates.
    """
    DATE = "date"           # day_of holds 1-31
    WEEKDAY = "weekday"     # week_of_month + weekdays, e.g. 1 + Sat



# --------------------------------------------------------------------------
# Tenant / org structure
# --------------------------------------------------------------------------
class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(60), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    # ------------------------------------------------------- escalation ----
    # One overdue task, one level a day, up the ladder set per company.
    # Everything here is a group-wide switch; who receives each level is a
    # per-company thing and lives in EscalationRule.
    #
    # Off until somebody turns it on, deliberately. The ladder has to be
    # filled in first, and an escalation sent to nobody — or worse, to the
    # wrong person — is how a system like this loses the room's trust on day
    # one.
    esc_on: Mapped[bool] = mapped_column(Boolean, default=False)
    # Does a day the company is shut count as a day overdue?
    #
    # The offices keep Sunday off and the gym and the spa do not, which is
    # already recorded per company on the Branches page, so "working days"
    # means each company's own closed days are skipped. On calendar days a
    # task due Saturday reaches the CMD on Tuesday having been overdue
    # across a Sunday nobody was in.
    esc_working_days: Mapped[bool] = mapped_column(Boolean, default=True)
    # What happens after the top of the ladder: "stop" or "repeat" daily.
    esc_after_top: Mapped[str] = mapped_column(String(10), default="stop")
    # Which work escalates. "chased" means exactly the work the follow-up
    # desk is expected to chase, which is already one rule in one file —
    # daily checklist jobs escalate only when they are high priority, and a
    # planned FMS step whose turn has not come is never escalated at all.
    # "high" narrows it to high priority only; "all" widens it to
    # everything open and past its date.
    esc_scope: Mapped[str] = mapped_column(String(10), default="chased")
    # The hour of the morning the check runs, 0-23, office time.
    esc_hour: Mapped[int] = mapped_column(Integer, default=9)
    # How many days a task may be overdue before the FIRST level is told.
    # 0 means the day it goes overdue, which is right for a daily checklist
    # and far too quick for anything that takes a week — one late morning
    # would reach a department head. A grace of 3 means the ladder starts
    # on the fourth day, then climbs a level a day as before.
    esc_grace: Mapped[int] = mapped_column(Integer, default=0)
    # A list of their OWN overdue work to every doer who has any, each
    # morning, whether or not it has been escalated. The ladder tells
    # somebody's manager; this tells the person who can actually close it,
    # which is the cheapest way to make the ladder unnecessary.
    esc_doer_daily: Mapped[bool] = mapped_column(Boolean, default=False)
    # Which weekdays the morning check runs on, as 0=Monday … 6=Sunday.
    # The offices keep Sunday off, and an escalation to a head of
    # department on their day off is one read on Monday with the rest —
    # or not at all. Blank means every day, which is what every site did
    # before this existed.
    esc_days: Mapped[str] = mapped_column(String(20), default="")
    # The same morning list, on WhatsApp, as a picture. Separate from the
    # email switch: a doer with no email address may still have a phone,
    # and an office may want one channel and not the other.
    esc_doer_whatsapp: Mapped[bool] = mapped_column(Boolean, default=False)

    # ------------------------------------------- flows nobody is starting --
    # The other kind of failure. Escalation fires when somebody is late
    # with work they were given; this fires when no work was given at all —
    # a flow that has quietly stopped being followed at one company raises
    # no overdue task, because no task was ever created.
    #
    # Off by default. A new system should not start emailing people about
    # processes it has not watched long enough to have an opinion on.
    quiet_on: Mapped[bool] = mapped_column(Boolean, default=False)
    # Working days with no start-form entry before a flow/company is
    # reported. Two is "nothing yesterday and nothing the day before".
    quiet_gap: Mapped[int] = mapped_column(Integer, default=2)
    # Who it goes to, and who is copied — comma separated. Plain addresses
    # rather than people on the system, because the readers of this report
    # are the EA and the CMD, who are not the doers of anything in it.
    quiet_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    quiet_cc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Later than the escalation hour by default, so the two land in order:
    # what is overdue first, then what was never started.
    quiet_hour: Mapped[int] = mapped_column(Integer, default=11)
    # Keyed off the date for the same reason esc_last_run is.
    quiet_last_run: Mapped[date | None] = mapped_column(Date, nullable=True)

    # The Pending Approvals sheet — where it is, and how the last read
    # went. Typed in on the tracker's own page rather than written into
    # the code, so the address of CMD Sir's sheet is not in a public
    # repository.
    appr_sheet_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    appr_tab: Mapped[str | None] = mapped_column(String(120), nullable=True)
    appr_start_row: Mapped[int | None] = mapped_column(Integer, nullable=True)
    appr_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    appr_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Were the sheet's dates found with day and month the wrong way round?
    appr_swapped: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # The Leadership & Self-Initiative form's response sheet, same idea.
    init_sheet_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    init_tab: Mapped[str | None] = mapped_column(String(120), nullable=True)
    init_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    init_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Pending-calls escalation: who hears at which delay, and when.
    crm_on: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    crm_l1_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_l2_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_l1_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_l2_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_from_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_to_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_email_on: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    crm_wa_on: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    crm_l1_every: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crm_l2_every: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # The To Do List sheet: finished tasks get their proof link and a green
    # row written back into it (services/todosync.py).
    todo_on: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    todo_sheet_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    todo_tab: Mapped[str | None] = mapped_column(String(120), nullable=True)
    todo_from_row: Mapped[int | None] = mapped_column(Integer, nullable=True)
    todo_every: Mapped[int | None] = mapped_column(Integer, nullable=True)
    todo_times: Mapped[str | None] = mapped_column(String(60), nullable=True)
    todo_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    todo_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    todo_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def esc_day_list(self) -> list[int]:
        """The weekdays it runs on. Empty setting means all seven."""
        out = [int(p) for p in str(self.esc_days or "").split(",")
               if p.strip().isdigit() and 0 <= int(p) <= 6]
        return sorted(set(out)) if out else list(range(7))
    # The last day the check actually ran. The daily run is keyed off this
    # rather than a timer, so a restart, a second web process or somebody
    # pressing "Run the check now" cannot send the same morning twice.
    esc_last_run: Mapped[date | None] = mapped_column(Date, nullable=True)
    # This site's own web address, for the links inside an escalation email.
    #
    # A web request knows it — it is in the request — but the nine o'clock
    # check is not a web request, and it is the one that sends the emails
    # that matter. Without this the automatic morning emails were the only
    # ones with no "open the task" link in them, which is a hard fault to
    # notice: every email anybody tested by hand had the links.
    #
    # Filled in automatically the first time somebody opens the Escalation
    # page, from the address they opened it at, and editable there after.
    site_url: Mapped[str | None] = mapped_column(String(200), nullable=True)

    branches: Mapped[list["Branch"]] = relationship(back_populates="org")
    users: Mapped[list["User"]] = relationship(back_populates="org")


class Branch(Base):
    """A vertical / location. For GCS: Bodyzone, Spa Kora, BIPS."""
    __tablename__ = "branches"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    name: Mapped[str] = mapped_column(String(120))
    city: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # The day of the week this company is closed, 0=Monday … 6=Sunday, or
    # NULL for a company that never closes.
    #
    # It is per company on purpose. The offices keep Sunday off, but the gym
    # and the spa are at their busiest on a Sunday — a group-wide "Sunday is
    # off" would quietly take every Sunday job off those two rotas.
    weekly_off: Mapped[int | None] = mapped_column(Integer, nullable=True,
                                                   default=6)

    org: Mapped[Organization] = relationship(back_populates="branches")


class Department(Base):
    __tablename__ = "departments"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(120))

    branch: Mapped["Branch | None"] = relationship(lazy="joined")

    @property
    def label(self) -> str:
        """Name plus branch — 'Front Desk' exists at three of them, so the
        name alone is ambiguous in a dropdown."""
        return f"{self.name} — {self.branch.name}" if self.branch else \
               f"{self.name} — all branches"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("org_id", "email", name="uq_user_org_email"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("departments.id"), nullable=True)
    # The other companies this person covers, comma-separated branch ids.
    #
    # One accountant often does two or three of the group's companies. They
    # belong to one of them — that is their desk, their manager, their
    # working days — but a flow step that asks for "Accounts" has to find
    # them for runs of the others too. Without this, the only ways to say it
    # are a second login per company, or a copy of the flow per company, and
    # both are worse than a list of ids on the one record that is true.
    also_branch_ids: Mapped[str | None] = mapped_column(Text, nullable=True)

    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(160), index=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)  # WhatsApp target
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(Enum(Role), default=Role.DOER)
    # comma-separated Right values, e.g. "edit_task,delete_task"
    rights: Mapped[str] = mapped_column(Text, default="")

    # Scoring benchmark: how this person's work is expected to split across the
    # three sources. Must total 100. The weight caps how much each source can
    # cost them, so a delegation-heavy doer isn't punished equally for a
    # checklist slip. Half the weight goes to "not done", half to "not on time".
    bm_delegation: Mapped[int] = mapped_column(Integer, default=60)
    bm_checklist: Mapped[int] = mapped_column(Integer, default=20)
    bm_fms: Mapped[int] = mapped_column(Integer, default=20)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    org: Mapped[Organization] = relationship(back_populates="users")
    branch: Mapped[Branch | None] = relationship()
    department: Mapped[Department | None] = relationship()

    @property
    def extra_branch_ids(self) -> list[int]:
        """The other companies this person covers, without their own."""
        out = []
        for raw in (self.also_branch_ids or "").split(","):
            raw = raw.strip()
            if raw.isdigit() and int(raw) != self.branch_id and int(raw) not in out:
                out.append(int(raw))
        return out

    @property
    def covers_branch_ids(self) -> list[int]:
        """Every company this person can be found for, their own one first.

        Order carries meaning: a company's OWN person is the answer wherever
        they exist, and somebody who merely also covers it is the stand-in.
        """
        out = [self.branch_id] if self.branch_id else []
        return out + self.extra_branch_ids

    def covers(self, branch_id: int | None) -> bool:
        return branch_id is not None and branch_id in self.covers_branch_ids

    def set_extra_branches(self, ids) -> None:
        clean = []
        for raw in ids or []:
            try:
                n = int(raw)
            except (TypeError, ValueError):
                continue
            # Their own company is not an "also" — storing it there would
            # make them look shared when they are not.
            if n != self.branch_id and n not in clean:
                clean.append(n)
        self.also_branch_ids = ",".join(str(n) for n in clean) or None

    @property
    def right_set(self) -> set[str]:
        return {r for r in (self.rights or "").split(",") if r}

    def has(self, right: "Right") -> bool:
        """Owner and admin always hold every right; others need it granted."""
        if self.role in (Role.OWNER, Role.ADMIN):
            return True
        return right.value in self.right_set

    def set_rights(self, rights) -> None:
        self.rights = ",".join(sorted({
            r.value if isinstance(r, Right) else str(r) for r in rights
        }))

    @property
    def benchmarks(self) -> dict[str, int]:
        """TaskSource value -> benchmark percentage for this doer."""
        return {
            TaskSource.DELEGATION.value: self.bm_delegation,
            TaskSource.RECURRING.value: self.bm_checklist,
            TaskSource.FLOW.value: self.bm_fms,
        }

    @property
    def benchmark_total(self) -> int:
        return self.bm_delegation + self.bm_checklist + self.bm_fms

    def set_benchmarks(self, delegation: int, checklist: int, fms: int) -> None:
        """The three shares of this person's job the software scores.

        They no longer have to total 100. Part of an EM score is judged by
        hand — attitude, quality of a conversation, things no task list
        sees — so a split of 40/10/10 is a deliberate statement that the
        software accounts for 60 points and a person decides the other 40.

        What each number still means is unchanged: a benchmark is the most
        that kind of work can cost, so the software can never take away more
        than the three added together. That figure is `scored_by_system`,
        and the pages show it so nobody mistakes "60" for a full mark.
        """
        if min(delegation, checklist, fms) < 0:
            raise ValueError("A benchmark cannot be negative.")
        total = delegation + checklist + fms
        if total > 100:
            raise ValueError(
                f"The three benchmarks add up to {total}%, which is more than "
                "100. Together they are the most the software can deduct, so "
                "they cannot exceed the whole score."
            )
        self.bm_delegation, self.bm_checklist, self.bm_fms = delegation, checklist, fms

    @property
    def scored_by_system(self) -> int:
        """How many of the 100 points the software decides. The rest is manual."""
        return self.benchmark_total

    @property
    def scored_by_hand(self) -> int:
        return max(0, 100 - self.benchmark_total)

    # --- shorthands the templates use, so views stay free of role literals ---
    @property
    def receives_work(self) -> bool:
        """Whether this account is ever on the receiving end of a task.

        There is one assigner in this company and it is the admin account.
        Owner and admin hand work out; nobody hands work to them. Their
        "Assigned to me" list and their own EM score are therefore
        permanently empty, and an empty section at the top of the page is
        the first thing they see every morning.

        Pages that can afford a query check the tasks table as well, so an
        admin who genuinely has been given something still sees it.
        """
        return self.role not in (Role.OWNER, Role.ADMIN)

    @property
    def can_manage(self) -> bool:
        """Sees the Operations / Insight sections of the menu."""
        return self.role in (Role.OWNER, Role.ADMIN, Role.MANAGER)

    @property
    def has_create_task(self) -> bool:
        return self.has(Right.CREATE_TASK)

    @property
    def has_manage_flow(self) -> bool:
        return self.has(Right.MANAGE_FLOW)

    @property
    def has_manage_user(self) -> bool:
        return self.has(Right.MANAGE_USER)

    @property
    def has_edit_task(self) -> bool:
        return self.has(Right.EDIT_TASK)

    @property
    def can_see_all_reports(self) -> bool:
        """May open the company-wide reports (EM score, follow-ups)."""
        return self.can_manage or self.has(Right.VIEW_ALL_REPORTS)

    @property
    def report_scope(self) -> str:
        """How wide the reports actually are for this person.

        'all'    — the whole company
        'branch' — a manager, limited to the branch they run
        'self'   — an ordinary doer: their own work and nothing else

        Kept as one property so the pages can say plainly whose figures are
        on screen. A report that looks company-wide but is not is how people
        end up quoting their own three tasks at a review.
        """
        if (self.role in (Role.OWNER, Role.ADMIN)
                or self.has(Right.VIEW_ALL_REPORTS)
                or self.has(Right.VIEW_ALL_BRANCHES)):
            return "all"
        return "branch" if self.role == Role.MANAGER else "self"

    @property
    def can_follow_up(self) -> bool:
        """PC or EA — shows the Follow-ups menu to a plain doer who chases."""
        return (Right.FOLLOWUP_DELEGATION.value in self.right_set
                or Right.FOLLOWUP_CHECKLIST_FMS.value in self.right_set)


# --------------------------------------------------------------------------
# Flow Management System
# --------------------------------------------------------------------------
# What a start-form question can be. Deliberately short: every one of these
# is obvious to fill in on a phone, and a form nobody can fill in quickly is
# a form people work around.
FIELD_TYPES = {
    "text": "Short text",
    "textarea": "Long text",
    "number": "Number",
    "date": "Date",
    "datetime": "Date and time",
    "select": "Choose from a list",
    "yesno": "Yes / No",
    # A file, picked when the run is started: the bill, the signed offer, the
    # policy copy. It is the one answer that cannot be typed, and without it
    # people were starting a run and then hunting for somewhere to put the
    # document that the whole run is about.
    "file": "File upload",
    # A member of staff. A dropdown of people when a run is started by hand,
    # a name or an email address in a column when runs are uploaded in bulk.
    #
    # This is the answer type that lets one flow serve work that belongs to
    # a different person every time. A renewal flow run for four hundred
    # members has four hundred different PT trainers; before this the only
    # ways to say who does a step were a name fixed in the flow and a
    # position resolved against the company, and neither can vary per
    # member. A step can now be set to "whoever is named in PT trainer" —
    # see FlowStep.doer_field.
    "person": "A person on GCS",
}

# Reserved keys inside a run's context. The ANSWER to a person question is
# stored as the person's name, because that is what belongs in the register
# and in the run's own title; the id is kept beside it under this key so a
# step can find exactly who was meant even if two people share a name or
# somebody is renamed later.
#
# Everything that SHOWS a run's answers has to leave these out, which is
# why there is one helper for it rather than a filter written twice.
CONTEXT_PEOPLE = "__people"


def context_answers(raw: dict | None) -> dict:
    """The answers somebody typed, without the bookkeeping kept beside them."""
    return {k: v for k, v in (raw or {}).items()
            if not str(k).startswith("__")}

# What the builder actually offers. Yes/No is still rendered and still
# answered on any flow already using it — dropping it from FIELD_TYPES
# outright would quietly turn those questions into text boxes on flows
# nobody has touched. It is simply no longer offered for new ones: a list
# of two choices does the same job and reads better on the form.
BUILDER_FIELD_TYPES = {k: v for k, v in FIELD_TYPES.items() if k != "yesno"}


class Flow(Base):
    """A reusable workflow template, e.g. 'New PT Member Onboarding'."""
    __tablename__ = "flows"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    # Comma separated labels asked on the start form, on top of the reference.
    # Every flow needs different things to get going — a bill number here, a
    # member name there — so the flow itself carries its own question list.
    start_fields: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The real start form: a JSON list of fields, each with a label, a type
    # and (for a dropdown) its choices. start_fields above was the first cut
    # — a comma-separated line of labels — and is still read for flows built
    # with it, so nothing made earlier loses its questions.
    start_form: Mapped[str | None] = mapped_column(Text, nullable=True)

    steps: Mapped[list["FlowStep"]] = relationship(
        back_populates="flow", order_by="FlowStep.position", cascade="all, delete-orphan"
    )
    branch: Mapped[Branch | None] = relationship()

    @property
    def start_field_list(self) -> list[str]:
        """Just the labels — what the older code and the tests still use."""
        return [f["label"] for f in self.start_form_fields]

    @property
    def start_form_fields(self) -> list[dict]:
        """The start form, as a list of {label, type, options, required}.

        A flow built before the form builder existed stored a comma-separated
        line instead; that is read as a list of plain text boxes, so those
        flows keep asking exactly what they always asked.
        """
        import json as _json
        if self.start_form:
            try:
                rows = _json.loads(self.start_form)
            except (ValueError, TypeError):
                rows = []
            out = []
            for i, r in enumerate(rows if isinstance(rows, list) else []):
                if not isinstance(r, dict) or not (r.get("label") or "").strip():
                    continue
                out.append({
                    "key": f"sf{i}",
                    "label": r["label"].strip(),
                    "type": r.get("type") if r.get("type") in FIELD_TYPES else "text",
                    "options": [o for o in (r.get("options") or []) if str(o).strip()],
                    "required": bool(r.get("required", True)),
                })
            return out
        return [{"key": f"sf{i}", "label": f.strip(), "type": "text",
                 "options": [], "required": True}
                for i, f in enumerate((self.start_fields or "").split(","))
                if f.strip()]


class FlowStep(Base):
    __tablename__ = "flow_steps"
    id: Mapped[int] = mapped_column(primary_key=True)
    flow_id: Mapped[int] = mapped_column(ForeignKey("flows.id"))
    position: Mapped[int] = mapped_column(Integer, default=1)
    title: Mapped[str] = mapped_column(String(200))
    # Two boxes, on purpose. "Verify the bill against the purchase order"
    # is WHAT the step is; "open the PO folder, match line by line, flag
    # anything over 5%" is HOW it is done. Run together in one box the how
    # swallows the what, and a doer skimming a task on a phone reads the
    # first line and nothing else.
    instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    how_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    # who does it: a fixed user, or left blank to be picked at run time
    default_doer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # More than one person on a step: a comma-separated list of user ids,
    # INCLUDING the one in default_doer_id above. Kept alongside rather than
    # replacing it so every existing flow, every override and every piece of
    # code that reads "the step's doer" carries on working untouched — this
    # column is only consulted to find the OTHERS.
    #
    # When a step with several doers opens, it spawns one task each. They are
    # separate tasks with separate proof, audits and scores, and the flow
    # only moves on once every one of them is closed.
    extra_doer_ids: Mapped[str | None] = mapped_column(Text, nullable=True)

    @property
    def doer_ids(self) -> list[int]:
        """Everyone who does this step, in order, without repeats."""
        out = []
        for raw in (self.extra_doer_ids or "").split(","):
            raw = raw.strip()
            if raw.isdigit() and int(raw) not in out:
                out.append(int(raw))
        if self.default_doer_id and self.default_doer_id not in out:
            out.insert(0, self.default_doer_id)
        return out
    # Who does it, said as a POSITION instead of a name: "Accounts", and
    # the run finds whoever is in Accounts at the company that run is for.
    #
    # This is what stops a flow being copied five times just because five
    # companies have five different accountants. Copies drift: a change made
    # once has to be made five times, and the day somebody forgets, two
    # companies are quietly running different processes.
    #
    # Stored as the department's NAME, not its id, for the same reason an
    # anchor stores a question's label: there is one Accounts row per
    # company, so an id would pin the step back to one company — exactly
    # what this exists to avoid.
    doer_dept: Mapped[str | None] = mapped_column(String(120), nullable=True)

    # Who does it, said as AN ANSWER ON THE START FORM: the label of a
    # person question, and the step goes to whoever that run named.
    #
    # The third and last way to answer "who does this step", and the only
    # one that can differ from run to run. A name fixed in the flow is the
    # same person every time; a position is the same person for every run
    # at one company. A renewal flow run for four hundred members has four
    # hundred different PT trainers, and nothing above can say that.
    #
    # Stored as the question's LABEL rather than an index, so reordering
    # the questions does not silently point the step at a different one.
    doer_field: Mapped[str | None] = mapped_column(String(160), nullable=True)

    # Turnaround time, as a unit and a number: 30 minutes, 2 days, 1 month.
    # tat_hours is the original column and is kept so older rows and the
    # bulk importer keep working; tat_unit/tat_value are what the engine
    # actually reads now.
    tat_hours: Mapped[int] = mapped_column(Integer, default=24)
    tat_unit: Mapped[str] = mapped_column(String(10), default="hours")
    tat_value: Mapped[int] = mapped_column(Integer, default=24)
    # Only read when the TAT is a date off the start form. How the gap is
    # measured — days, working days, weeks, months — and which side of that
    # date it falls. Kept as plain columns with defaults rather than
    # nullable extras: every step posts them, and a step that does not use
    # them is not harmed by carrying "0 days after".
    form_span: Mapped[str] = mapped_column(String(10), default="days")
    form_way: Mapped[str] = mapped_column(String(6), default="after")

    # Whose planned date this step's turnaround is measured from.
    #
    #   NULL     -> from the moment this step opens (the usual case)
    #   a number -> from THAT step's planned date
    #
    # The second one matters when a whole chain hangs off one date: "CMD
    # approval is due 2 days after the bill was due to be verified" should
    # not drift just because the earlier step was closed late.
    due_from_pos: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The fourth anchor, and the one people ask for most: a DATE ANSWERED ON
    # THE START FORM. "The audit is due three days after the bill date" —
    # where the bill date is not when anything happened in the software, but
    # a date somebody typed in when they started the run.
    #
    # Stored as the question's label rather than an index, because questions
    # get reordered and an index would then quietly point at the wrong one.
    # Renaming a question does break the link, which is the honest trade: a
    # label is what the person building the flow actually recognises.
    due_from_field: Mapped[str | None] = mapped_column(String(160), nullable=True)
    priority: Mapped[Priority] = mapped_column(PriorityCol, default=Priority.MEDIUM)
    requires_audit: Mapped[bool] = mapped_column(Boolean, default=False)
    requires_attachment: Mapped[bool] = mapped_column(Boolean, default=True)
    # comma separated field labels the doer must fill in on completion
    capture_fields: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Where the flow goes once this step is closed. Stored as a POSITION
    # within the flow rather than a step id, because a whole flow is built in
    # one form submission and the ids do not exist yet while it is being
    # filled in.
    #
    #   a number  -> jump to that step (which may be earlier: a rework loop)
    #   0         -> the flow is finished here
    #   NULL      -> the old behaviour, "whatever step comes next in order",
    #                so flows built before routing existed keep working
    next_step_pos: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # A decision step ends in one of two outcomes, chosen by the person doing
    # it. Each outcome routes somewhere of its own — that is what lets
    # "rejected" go back to step 1 while "verified" carries on.
    is_decision: Mapped[bool] = mapped_column(Boolean, default=False)
    pass_label: Mapped[str | None] = mapped_column(String(60), nullable=True)
    fail_label: Mapped[str | None] = mapped_column(String(60), nullable=True)
    fail_step_pos: Mapped[int | None] = mapped_column(Integer, nullable=True)

    flow: Mapped[Flow] = relationship(back_populates="steps")
    default_doer: Mapped[User | None] = relationship()

    @property
    def tat_label(self) -> str:
        """How this step's deadline reads on a page. A sentence, not a key.

        A turnaround measured from the start form has no length of its own
        to report — "0 hours" would be a lie on every page that reads this
        back — so it names the question and which side of it instead. All
        four spellings the setting has had are written the same way, so a
        step saved last month reads like one saved today.
        """
        unit = self.tat_unit or ""
        if unit in clock.FORM_ANCHORED:
            when = (f'"{self.due_from_field}"' if self.due_from_field
                    else "a date on the start form")
            if unit == clock.FORMDATE_UNIT:
                n = self.tat_value or 0
                span, way = (clock.form_span(self.form_span),
                             clock.form_way(self.form_way))
            else:
                n, span, way = clock.as_formdate(unit, self.tat_value or 0)
            if n == 0:
                return f"the date answered for {when}"
            word = clock.FORM_SPANS[span]
            if n == 1:
                word = word[:-1] if word.endswith("s") else word
            return f"{n} {word} {way} {when}"
        return clock.span_label(self.tat_unit or "hours",
                                self.tat_value or self.tat_hours or 0)

    @property
    def who_label(self) -> str:
        """Who does this step, in one short phrase.

        There are four answers and they are not interchangeable — a name, a
        position filled per company, an answer somebody typed on the start
        form, or nobody decided yet. Written once here so the board, the
        flow page and the export all say it the same way.
        """
        names = [u.name for u in ([self.default_doer] if self.default_doer else [])]
        if self.doer_dept:
            return f"Whoever is in {self.doer_dept}"
        if self.doer_field:
            return f'Whoever "{self.doer_field}" names'
        extra = len(self.doer_ids) - 1
        if names:
            return names[0] + (f" +{extra} more" if extra > 0 else "")
        return "Picked when the run starts"

    @property
    def yes_label(self) -> str:
        return (self.pass_label or "").strip() or "Approved"

    @property
    def no_label(self) -> str:
        return (self.fail_label or "").strip() or "Rejected"

    def route(self, outcome: str = "pass") -> int | None:
        """Which position to go to next. 0 means the flow ends here."""
        return self.fail_step_pos if (self.is_decision and outcome == "fail") \
            else self.next_step_pos


@event.listens_for(FlowStep, "before_insert")
def _step_tat_defaults(mapper, connection, target: "FlowStep") -> None:
    """Keep the unit and the legacy hour count telling the same story.

    A step can be built by the flow form (which sets unit + value), by the
    bulk importer or the seed (which set only tat_hours), or by a future
    caller that does neither. Rather than trusting every call site to
    remember, the two are reconciled once, here.
    """
    if not target.tat_unit:
        target.tat_unit = "hours"
    if target.tat_unit == "hours":
        # Whichever of the two was actually given wins; if both were, the
        # explicit value does.
        if target.tat_value in (None, 0):
            target.tat_value = target.tat_hours or 24
        elif target.tat_value != target.tat_hours:
            # Only one of them was meant: the form always sends both equal,
            # so a difference means tat_hours was set on its own.
            target.tat_value = target.tat_hours \
                if target.tat_value == 24 else target.tat_value
        target.tat_hours = target.tat_value
    elif target.tat_unit == clock.FORM_UNIT:
        # The older spelling of "the answered date itself". There is no
        # number to keep, and 0 is what "nothing either side of it" looks
        # like — so the floor below must not push it up to 1 and quietly
        # make every such step an hour late.
        target.tat_value = 0
        target.tat_hours = 0
    elif target.tat_unit in clock.FORM_ANCHORED:
        # A gap either side of a date on the form. 0 is a real answer —
        # "on the day it expires", "on the joining day itself" — so the
        # floor below must not push it to 1 and move every such step.
        target.tat_value = max(0, target.tat_value or 0)
        target.tat_hours = target.tat_value
        # Never trusted from whatever set them: a bad span would otherwise
        # be stored and read back as a deadline nobody chose.
        target.form_span = clock.form_span(target.form_span)
        target.form_way = clock.form_way(target.form_way)
    elif target.tat_unit in clock.CALENDAR_UNITS:
        # 0 is a real answer here — Monday, and the fortnight rule's single
        # placeholder — so the "no zero spans" floor below must not touch
        # it. Forcing it to 1 turned "every Monday" into "every Tuesday".
        target.tat_value = target.tat_value or 0
    else:
        # A span of nothing is not a turnaround, so a blank or a zero means
        # the smallest real answer.
        target.tat_value = target.tat_value or 1


class PublicImage(Base):
    """A picture the app serves at a public link, for a few days.

    WhatsApp's provider does not accept a file; it accepts a URL and fetches
    it itself, from its own servers, with none of this office's cookies. So
    the picture has to be reachable without signing in — which is exactly
    the thing the rest of this software refuses to do, and the reason this
    is a table of its own rather than a flag on something else.

    What makes that safe enough is the name. The link carries 32 random
    hex characters and nothing else: no task number, no person's name, no
    date, nothing to count up or guess at. Somebody who has the link sees
    one person's overdue list; somebody who does not cannot find it by
    trying.

    Kept in the database rather than a bucket. It is one small PNG per
    person per morning — forty of them a day is three megabytes a week —
    and a bucket is another account, another key and another thing to be
    expired or misconfigured on the morning it is needed. Old rows are
    deleted, so this does not grow for ever.
    """
    __tablename__ = "public_images"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="image/png")
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(default=clock.now, index=True)
    # Who it is about, so the log can say so without opening the picture.
    about: Mapped[str | None] = mapped_column(String(160), nullable=True)

    @property
    def path(self) -> str:
        return f"/m/{self.token}.png"


class FlowSheet(Base):
    """A Google Sheet wired to a flow: a new row there starts a run here.

    The third way to start an FMS, after the start form and the spreadsheet
    upload. The sheet's headings ARE the flow's questions — the same
    headings the upload template prints — so there is nothing to map by
    hand and nothing to re-map when a question is renamed: rename it on the
    flow, rename the column, and it lines up again.

    Which rows have been done is recorded IN THE SHEET, in columns the app
    adds at the end, rather than in a private marker here. A marker is a
    number that means nothing to the people using the sheet and goes wrong
    the first time somebody sorts, inserts or deletes a row — silently
    skipping or repeating members. Written into the sheet, every row says
    for itself whether it went through, which FMS number it became, and
    what was wrong with it if it did not. It survives a sort, it survives a
    copy of the sheet, and the person who typed the row can see it.
    """
    __tablename__ = "flow_sheets"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    # One sheet per flow. More than one would be two lists of members with
    # no way to say which is the real one.
    flow_id: Mapped[int] = mapped_column(ForeignKey("flows.id"), unique=True)
    sheet_id: Mapped[str] = mapped_column(String(80))
    tab: Mapped[str] = mapped_column(String(120), default="")
    # Off without deleting it: a sheet being reorganised should be paused,
    # not disconnected and set up again from nothing.
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    connected_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=clock.now)
    last_run_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(400), nullable=True)
    started_total: Mapped[int] = mapped_column(Integer, default=0)

    flow: Mapped[Flow] = relationship()
    connected_by: Mapped[User] = relationship()

    @property
    def url(self) -> str:
        return f"https://docs.google.com/spreadsheets/d/{self.sheet_id}/edit"


class FlowInstance(Base):
    """One live run of a flow, e.g. onboarding for member #1042."""
    __tablename__ = "flow_instances"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    flow_id: Mapped[int] = mapped_column(ForeignKey("flows.id"))
    reference: Mapped[str] = mapped_column(String(200))   # member name / lead id / invoice no

    # The submission's own number — FMS-01, FMS-02 — numbered per company,
    # exactly as DEL- and CL- are.
    #
    # The SUBMISSION is the thing people name. "Pay the vendor" is one
    # submission with four steps; nobody says "where is step 3 of the
    # thing", they say "where is FMS-12". So the number belongs here, and
    # the steps inside it are Step 1, Step 2, Step 3 — a position, not a
    # reference of their own.
    #
    # The FMS prefix used to number the step tasks instead, which gave four
    # unrelated-looking numbers to one piece of work and no number at all to
    # the piece of work itself.
    #
    # Nullable only so an existing database can be upgraded in place; the
    # migration gives every run a number, and every new one gets one here.
    ref: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    ref_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Which company this particular run is for.
    #
    # One flow, every company. A step that says "Accounts" rather than a
    # name needs to know WHOSE accounts, and the honest place to ask is when
    # the run is started: the person starting it knows, and taking it from
    # whoever happens to be clicking would be wrong every time somebody at
    # Head Office starts a run for a branch — which is most of this work.
    #
    # Nullable: every run started before this existed has no answer, and
    # inventing one for them would be a lie.
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)
    started_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    current_position: Mapped[int] = mapped_column(Integer, default=1)
    # JSON blob of field values carried across steps (MIDAP "Split FMS" carryover)
    context: Mapped[str] = mapped_column(Text, default="{}")

    # --- paused, and stopped -----------------------------------------------
    # A run gets held when the thing it is about goes quiet: the vendor has
    # not sent the bill, the member is travelling, the school is on holiday.
    # Nobody should be marked late for a wait somebody else decided on, so a
    # held run's open steps step out of the doer's list and out of the score
    # until it is resumed.
    #
    # Stopping is different and final: the run is abandoned, its open steps
    # are cancelled, and it never moves again.
    held_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    held_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    hold_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    held_days: Mapped[int] = mapped_column(Integer, default=0)   # total, across holds
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    flow: Mapped[Flow] = relationship()
    # The files answered on the start form, loaded in one extra query per
    # page rather than one per run. Read-only: files are still added and
    # removed through the task they were uploaded on.
    start_files: Mapped[list["Attachment"]] = relationship(
        primaryjoin="Attachment.flow_instance_id == FlowInstance.id",
        foreign_keys="Attachment.flow_instance_id", viewonly=True,
        order_by="Attachment.id", lazy="selectin")

    @property
    def start_details(self) -> list[dict]:
        """Everything this run was started with, in the order the form asks.

        [{label, value, files}] — one entry per question that has an answer
        or a file. The same list feeds the FMS board, a doer's task rows and
        the task page, so the three can never disagree about what a run was
        started with. Questions nobody answered are left out here (the run
        page lists them as blank, where completeness is the point); on a
        crowded list a row of dashes is noise.
        """
        try:
            answered = context_answers(json.loads(self.context or "{}"))
        except (ValueError, TypeError):
            answered = {}
        if not isinstance(answered, dict):
            answered = {}
        files = list(self.start_files or [])
        out, seen, used = [], set(), set()
        for field in (self.flow.start_form_fields if self.flow else []):
            label = field["label"]
            seen.add(label)
            if field["type"] == "file":
                got = [a for a in files if (a.start_field or "") == label]
                used.update(a.id for a in got)
                if got:
                    out.append({"label": label, "value": "", "files": got})
                continue
            value = " ".join(str(answered.get(label, "") or "").split())
            if field["type"] == "date" and re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}", value):
                y, m, d = value.split("-")
                value = f"{d}/{m}/{y}"
            if value:
                out.append({"label": label, "value": value, "files": []})
        for label, value in answered.items():
            if label not in seen:
                value = " ".join(str(value or "").split())
                if value:
                    out.append({"label": f"{label} (no longer asked)",
                                "value": value, "files": []})
        rest = [a for a in files if a.id not in used]
        if rest:
            out.append({"label": "Attachments", "value": "", "files": rest})
        return out
    branch: Mapped[Branch | None] = relationship()
    started_by: Mapped[User] = relationship(foreign_keys=[started_by_id])
    held_by: Mapped[User | None] = relationship(foreign_keys=[held_by_id])
    cancelled_by: Mapped[User | None] = relationship(foreign_keys=[cancelled_by_id])

    @property
    def label(self) -> str:
        """What to call this submission out loud: 'FMS-12'.

        Falls back to the database id for a run created before numbering
        existed and somehow missed by the backfill — a row with no name at
        all is worse than one named awkwardly.
        """
        return self.ref or f"FMS#{self.id}"

    @property
    def on_hold(self) -> bool:
        return self.held_at is not None and self.completed_at is None \
            and self.cancelled_at is None

    @property
    def state(self) -> str:
        """One word for what this run is doing, used everywhere it is shown."""
        if self.cancelled_at:
            return "stopped"
        if self.completed_at:
            return "completed"
        if self.held_at:
            return "on hold"
        return "running"

    @property
    def is_live(self) -> bool:
        """Still moving — not finished, not stopped, not paused."""
        return (self.completed_at is None and self.cancelled_at is None
                and self.held_at is None)
    # Every task this run has spawned. Read-only: tasks are created by the
    # engine, never by appending here. Progress counts these rather than
    # positions, because a flow that loops back has no "position reached".
    tasks: Mapped[list["Task"]] = relationship(
        primaryjoin="FlowInstance.id == foreign(Task.flow_instance_id)",
        viewonly=True, order_by="Task.created_at")


# --------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------
class Task(Base):
    __tablename__ = "tasks"
    # One checklist rule can only ever owe one task per day it covers.
    #
    # The guard in the spawner checks first and inserts afterwards, which is
    # enough until two of them run at once — the background loop at midnight,
    # the cron ping, and somebody pressing "Run spawner now" are three
    # separate processes that can all look, all see nothing, and all insert.
    # The doer then has the same job twice on the same day with no way to
    # tell which is which. The database is the only place that check can be
    # made to hold, so it is made here.
    #
    # rule_id is NULL for delegation and FMS work, and NULLs do not collide
    # in either SQLite or PostgreSQL, so this constrains checklist tasks and
    # nothing else.
    __table_args__ = (UniqueConstraint("rule_id", "covers_day",
                                       name="uq_task_rule_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)

    # The human reference — DEL-01, CL-01, FMS-01. Numbered per company and
    # per kind of work, so the three series never interleave. Nullable only
    # so an older database can be upgraded in place; every task gets one.
    ref: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    # The same number as an integer. Kept because "DEL-9" and "DEL-10" sort
    # the wrong way round as text, and because finding the next number is a
    # MAX() on this column rather than a string parse.
    ref_n: Mapped[int | None] = mapped_column(Integer, nullable=True)

    title: Mapped[str] = mapped_column(String(250))
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The method, kept apart from the description rather than run together
    # with it. An FMS step carries both; a delegated task usually has only
    # the description, and this stays empty.
    how_to: Mapped[str | None] = mapped_column(Text, nullable=True)

    assigner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    doer_id: Mapped[int] = mapped_column(ForeignKey("users.id"))

    priority: Mapped[Priority] = mapped_column(PriorityCol, default=Priority.MEDIUM)
    status: Mapped[TaskStatus] = mapped_column(Enum(TaskStatus), default=TaskStatus.PENDING, index=True)
    source: Mapped[TaskSource] = mapped_column(Enum(TaskSource), default=TaskSource.DELEGATION)

    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # links back to origin
    flow_instance_id: Mapped[int | None] = mapped_column(ForeignKey("flow_instances.id"), nullable=True)
    flow_step_id: Mapped[int | None] = mapped_column(ForeignKey("flow_steps.id"), nullable=True)
    rule_id: Mapped[int | None] = mapped_column(ForeignKey("recurring_rules.id"), nullable=True)
    # An FMS step whose turn has not come yet.
    #
    # Every step of a run is created the moment the start form is submitted,
    # each with the date it is PLANNED for, so the people on steps 2, 3 and
    # 4 can see what is coming instead of being surprised by it the day it
    # lands. Only the step the run is actually on is live work: the others
    # are visible, and can be got on with early, but the follow-up desk does
    # not chase them and the score does not count them until their turn
    # arrives. Nobody is marked late for work that was not yet theirs to do.
    flow_waiting: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    # audit
    requires_audit: Mapped[bool] = mapped_column(Boolean, default=False)
    # Proof of the work, not just a claim that it was done. On by default
    # everywhere: a task closed with no evidence is the thing false-marking
    # exists to catch, and catching it after the fact is worse than
    # preventing it.
    requires_attachment: Mapped[bool] = mapped_column(Boolean, default=True)
    audit_state: Mapped[AuditState] = mapped_column(
        Enum(AuditState), default=AuditState.NOT_REQUIRED, index=True)
    audit_score: Mapped[float | None] = mapped_column(Float, nullable=True)   # 0-10 quality
    audit_remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    auditor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    audited_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    completion_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # On a decision step: which of the two outcomes the doer chose.
    # "pass" / "fail", or NULL on an ordinary step.
    decision: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # What this task was before its FMS run was put on hold, so resuming
    # puts it back exactly where it was rather than guessing "in progress"
    # and quietly erasing that an auditor had sent it back.
    held_from: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # For a checklist task: the calendar day this one is FOR. Normally the
    # same day it was created, but a job due on a Sunday is created on the
    # Saturday before, and then the two differ. It is also what stops the
    # same day's job being created twice.
    covers_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    captured_data: Mapped[str] = mapped_column(Text, default="{}")

    # false marking: auditor says the doer closed this without really doing it
    false_marked: Mapped[bool] = mapped_column(Boolean, default=False)
    false_marked_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    false_marked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    false_mark_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # reopen tracking
    reopen_count: Mapped[int] = mapped_column(Integer, default=0)
    reopened_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reopened_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    assigner: Mapped[User] = relationship(foreign_keys=[assigner_id])
    doer: Mapped[User] = relationship(foreign_keys=[doer_id])
    auditor: Mapped[User | None] = relationship(foreign_keys=[auditor_id])
    false_marked_by: Mapped[User | None] = relationship(foreign_keys=[false_marked_by_id])
    reopened_by: Mapped[User | None] = relationship(foreign_keys=[reopened_by_id])
    branch: Mapped[Branch | None] = relationship()
    flow_instance: Mapped[FlowInstance | None] = relationship()
    flow_step: Mapped[FlowStep | None] = relationship()
    # The checklist rule this task came from, NULL for everything else. Read
    # by the follow-up desk, which chases a daily job only when it is high
    # priority and needs the frequency to know that.
    rule: Mapped["RecurringRule | None"] = relationship()
    comments: Mapped[list["TaskComment"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="TaskComment.created_at"
    )
    attachments: Mapped[list["Attachment"]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )

    @property
    def proof_files(self) -> list["Attachment"]:
        """The doer's own attachments — their proof that the work happened.

        A file answered on an FMS start form is stored against this task too
        (it has to belong to a task), but somebody else uploaded it before
        the work began. Counting it as proof would let a doer submit a step
        on the strength of the document they were handed. A delegation
        briefing file — and the voice note a task was dictated from — is the
        same thing by another route, and is marked `briefing`.
        """
        return [a for a in self.attachments
                if not a.start_field and not a.briefing]

    @property
    def briefing_files(self) -> list["Attachment"]:
        """What the doer was GIVEN, as opposed to what they produced."""
        return [a for a in self.attachments if a.briefing]

    @property
    def ref_label(self) -> str:
        """The shortest string that says which piece of work this is.

        A delegated or checklist task is named by its reference alone: DEL-14
        is one task. An FMS step is not — it shares its submission's number
        with every other step of that run, so FMS-12 on its own names four
        different tasks. Adding the position says which of them: FMS-12 ·
        Step 2.

        That still is not a unique key, and it is worth being honest about
        why rather than discovering it later. A step can have more than one
        task against it: when two people share the step, and when a rejected
        step is sent back and opened again, so a four-step run that went
        round once has two tasks called Step 2. What tells those apart is
        the doer and the date, which is why every list that shows this also
        shows both.

        Used wherever a task is listed OUTSIDE the app and cannot be clicked
        to find out which it is — an escalation email, above all.
        """
        base = self.ref or f"#{self.id}"
        if self.flow_step is None:
            return base
        return f"{base} · Step {self.flow_step.position}"

    @property
    def source_label(self) -> str:
        """What this task came from, named rather than categorised.

        A list of FMS steps that all say "flow" tells the doer nothing: the
        word is the same on every row, and the one thing they need — which
        process this step belongs to — is the one thing missing. The
        step's title says what to do and "Step 5 of 8" says where it sits,
        but neither says it is the hiring process rather than the purchase
        process. So for an FMS step this is the flow's own name, and for
        everything else it stays the source word it always was.
        """
        if self.flow_instance is not None and self.flow_instance.flow:
            return self.flow_instance.flow.name or self.source.value
        return self.source.value

    @property
    def run_info(self) -> list[dict]:
        """The run's start-form answers and files, for any FMS task row."""
        inst = self.flow_instance
        return inst.start_details if inst is not None else []

    @property
    def run_about(self) -> str:
        """What this FMS run is ABOUT, in the words typed on its start form.

        A run is named from its short answers, so a run whose first answer
        is a full sentence — "BIPS podcast studio: wooden wall panelling
        and backlit shelves, check with Mr. Arun" — was named after the
        answers that came next: "as required · EA". Six purchase runs then
        read identically on the doer's list, and the one line that said
        which purchase each was could only be found by opening the run.

        So the first real answer is read here, whole, for the row to show
        under the title. Read from the run rather than stored on the task:
        runs started before this existed get it too. Files and person
        questions are passed over — neither says what the run is about.
        Empty when the title already says it.
        """
        inst = self.flow_instance
        if inst is None or inst.flow is None:
            return ""
        try:
            data = json.loads(inst.context or "{}")
        except (ValueError, TypeError):
            return ""
        if not isinstance(data, dict):
            return ""
        for field in inst.flow.start_form_fields:
            if field.get("type") in ("file", "person"):
                continue
            value = " ".join(str(data.get(field["label"], "") or "").split())
            if not value:
                continue
            # Already in the title: saying it twice is noise, not detail.
            if value.lower() in (self.title or "").lower():
                return ""
            return value[:400]
        return ""

    @property
    def step_label(self) -> str:
        """'Step 2 of 4' for an FMS step, empty for anything else.

        A step has no reference of its own — it carries its submission's.
        What tells one step from another is its position, so that is what is
        shown beside the number: FMS-12 · Step 2 of 4.
        """
        if self.flow_step is None:
            return ""
        pos = self.flow_step.position
        total = len(self.flow_instance.flow.steps) if self.flow_instance else 0
        return f"Step {pos} of {total}" if total else f"Step {pos}"

    @property
    def waiting_label(self) -> str:
        """'waiting for step 2', or empty when this is live work.

        Named after what the person is actually waiting on rather than the
        step they are on: "step 3 of 4" says where it sits, "waiting for
        step 2" says why they cannot start.
        """
        if not self.flow_waiting or self.status == TaskStatus.COMPLETED:
            return ""
        inst = self.flow_instance
        if inst is None:
            return "planned"
        return f"planned — the run is on step {inst.current_position}"

    @property
    def is_overdue(self) -> bool:
        """Past its date and still owed BY THE DOER.

        A task the doer has handed in is not overdue, even while it waits on
        an auditor. It was marked red on every list for as long as the audit
        queue was behind, which told the doer they were late for work they
        had already finished.
        """
        if self.status in (TaskStatus.COMPLETED,) + PARKED_STATES:
            return False
        if self.submitted_at is not None:
            return False
        if self.flow_waiting:
            # An FMS step whose turn has not come round yet. The date on it
            # is a PLAN, shown so the doer can see the work coming; marking
            # it red would tell somebody they are late for a step the run
            # has not reached. It gets a real deadline when it opens.
            return False
        return clock.now() > self.due_at

    @property
    def brought_forward(self) -> bool:
        """Is this a closed day's job, handed out early?

        Sunday's report is created on Saturday and is due on Saturday, so on
        the list it is the same title, the same doer and the same deadline as
        Saturday's own — two rows a person reads as one task shown twice.
        They are different days' work and the row has to say so.
        """
        return bool(self.covers_day and self.covers_day != self.due_at.date())

    @property
    def covers_label(self) -> str:
        """"Sunday 04 Oct" — the day this one is actually for."""
        return f"{self.covers_day:%A %d/%m/%Y}" if self.covers_day else ""

    @property
    def was_on_time(self) -> bool | None:
        if not self.submitted_at:
            return None
        return self.submitted_at <= self.due_at

    @property
    def timing_label(self) -> str:
        """'3 days early', 'on time', '2 days late'. Empty until handed in.

        "On time" covered everything from finishing a fortnight early to
        finishing with four minutes to spare, which hides the thing worth
        seeing: somebody who gets an FMS step done days before its turn is
        the reason the next step can start early, and that never showed
        anywhere. Early is now said out loud.

        Measured in whole days between the two dates, so "early" means a
        different day rather than a few hours, which is what people mean.
        """
        if not self.submitted_at:
            return ""
        days = (self.due_at.date() - self.submitted_at.date()).days
        if days > 0:
            return f"{days} day{'s' if days > 1 else ''} early"
        if days < 0:
            n = -days
            return f"{n} day{'s' if n > 1 else ''} late"
        # Same day: on time if it beat the clock, late if it did not.
        return "on time" if self.submitted_at <= self.due_at else "late"

    @property
    def weight(self) -> int:
        """What this task is worth in the score — 5, 2 or 1."""
        return weight_of(self.priority)

    @property
    def weight_label(self) -> str:
        return f"{self.weight}\u00d7"

    @property
    def audit_label(self) -> str:
        return AUDIT_LABELS[self.audit_state]

    @property
    def audit_open(self) -> bool:
        """Genuinely on an auditor's desk right now."""
        return self.audit_state == AuditState.PENDING

    @property
    def audit_expected(self) -> bool:
        """Will need an audit, now or once it is finished."""
        return self.audit_state in (AuditState.WAITING, AuditState.PENDING)

    @property
    def doer_finished(self) -> bool:
        """The doer has said they are done — submitted, or closed outright."""
        return self.status in (TaskStatus.SUBMITTED, TaskStatus.COMPLETED)


@event.listens_for(Task, "before_insert")
def _on_task_created(mapper, connection, target: "Task") -> None:
    """Rules that must hold for every new task, whatever created it.

    Done here rather than at each creation site so delegation, checklist, FMS
    and the bulk importer all behave the same without four copies of the rule.
    """
    # Flagged for audit -> it WAITS. Nothing is pending on an auditor until
    # the person doing it says they have finished: an auditor cannot check
    # work that has not happened, and a list full of unstarted jobs is a list
    # nobody reads.
    if target.requires_audit and target.audit_state in (None, AuditState.NOT_REQUIRED):
        target.audit_state = AuditState.WAITING

    # A task is live the moment it is assigned. There is no "accept" step:
    # the deadline was set when the work was handed over, so the clock is
    # already running and asking the doer to press a button first only adds a
    # way to look busy without doing anything.
    if target.status in (None, TaskStatus.PENDING):
        target.status = TaskStatus.IN_PROGRESS
        target.started_at = target.started_at or clock.now()


@event.listens_for(SASession, "before_flush")
def _number_new_work(session: SASession, flush_context, instances) -> None:
    """Give every new submission and task its number.

    Done on the session rather than at each creation site because there are
    five of them — the delegate form, the bulk importer, the checklist
    spawner, the FMS spawner and the seed — and work nobody can quote in a
    WhatsApp message is work nobody can ask about.

    Two series, numbered per company:

        DEL-01, CL-01   a delegated task, a checklist task
        FMS-01          an FMS SUBMISSION — the whole run

    A step inside a submission gets no number of its own. It carries its
    submission's, and says which step it is: "FMS-12 · Step 2 of 4". The FMS
    prefix used to number the steps instead, which gave four unrelated-
    looking numbers to one piece of work and none at all to the work itself.

    The next number is MAX(ref_n) + 1 for that company and that series. A
    batch created together (a 300-row bulk import) is numbered in one pass
    here, in the order the rows were read, so the spreadsheet's order is the
    order of the references.
    """
    # --- submissions first: their steps are about to take their number ----
    runs = [o for o in session.new
            if isinstance(o, FlowInstance) and not o.ref and o.org_id]
    by_org: dict[int, list[FlowInstance]] = {}
    for r in runs:
        by_org.setdefault(r.org_id, []).append(r)
    for org_id, items in by_org.items():
        nxt = (session.execute(
            select(func.max(FlowInstance.ref_n))
            .where(FlowInstance.org_id == org_id)).scalar() or 0) + 1
        for r in items:
            r.ref_n = nxt
            r.ref = ref_text(RUN_PREFIX, nxt)
            nxt += 1

    # --- then the tasks ---------------------------------------------------
    fresh = [o for o in session.new
             if isinstance(o, Task) and not o.ref and o.org_id]
    if not fresh:
        return

    groups: dict[tuple[int, TaskSource], list[Task]] = {}
    for t in fresh:
        groups.setdefault((t.org_id, t.source or TaskSource.DELEGATION), []).append(t)

    for (org_id, src), items in groups.items():
        if src == TaskSource.FLOW:
            # A step is part of a submission, so it answers to the
            # submission's number. Reached through the relationship when it
            # is set (the run is usually being created in this same flush
            # and has no id yet) and through the id when it is not.
            for t in items:
                run = t.flow_instance
                if run is None and t.flow_instance_id:
                    run = session.get(FlowInstance, t.flow_instance_id)
                if run is not None:
                    t.ref_n = run.ref_n
                    t.ref = run.ref
            continue

        nxt = (session.execute(
            select(func.max(Task.ref_n))
            .where(Task.org_id == org_id, Task.source == src)).scalar() or 0) + 1
        prefix = REF_PREFIX.get(src, "TSK")
        for t in items:
            t.ref_n = nxt
            t.ref = ref_text(prefix, nxt)
            nxt += 1


class TaskComment(Base):
    """MIDAP 'Notes' - a chat thread hanging off each task."""
    __tablename__ = "task_comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    task: Mapped[Task] = relationship(back_populates="comments")
    author: Mapped[User] = relationship()


#: The value of Attachment.storage when the row is a LINK rather than a
#: file this system holds: stored_name is the web address. Kept as a value
#: of the existing column rather than a new one, so every rule already
#: written about who may see an attachment covers it unchanged.
LINK_STORAGE = "link"

#: What a link may begin with. Anything else is refused when it is read,
#: because an attachment is something people click: a javascript: or
#: file: address in that position is a way to make somebody's browser do
#: something they did not ask for.
LINK_SCHEMES = ("http://", "https://")

#: stored_name is VARCHAR(512); a link longer than this is refused rather
#: than cut, because half a web address is worse than none.
LINK_MAX = 500


def read_link(value: str) -> tuple[str, str]:
    """A web address out of a spreadsheet cell: (link, problem).

    One of the two is always empty. Written here, beside the column it has
    to fit in, so the upload and the live Google Sheet cannot disagree
    about what a usable link is.
    """
    text = (value or "").strip()
    if not text:
        return "", ""
    if " " in text:
        text = text.split()[0]
    if not text.lower().startswith(LINK_SCHEMES):
        return "", ("That does not look like a web link — it should start "
                    "with http:// or https://. Paste the Drive link to the "
                    "document, or leave the cell empty.")
    if len(text) > LINK_MAX:
        return "", f"That link is longer than {LINK_MAX} characters."
    return text, ""


class Attachment(Base):
    __tablename__ = "attachments"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))
    # Set only on a file answered on an FMS START FORM.
    #
    # It still belongs to a task — the run's first step — because that is
    # where it was uploaded and that keeps every existing rule about who may
    # see and remove it working unchanged. This says it belongs to the whole
    # RUN as well, so the person on step 4 can open the bill the run is
    # about without being given the step-1 task to see it.
    flow_instance_id: Mapped[int | None] = mapped_column(
        ForeignKey("flow_instances.id"), nullable=True, index=True)
    # The start-form question it answers, so the run page can show it beside
    # the question rather than in an unlabelled heap.
    start_field: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # Handed TO the doer with the work, rather than produced BY the doer as
    # evidence that the work happened. The bill to be paid, the letter to be
    # answered, the voice note the task was dictated from.
    #
    # The distinction is the same one start_field already makes for FMS, and
    # it matters for the same reason: counting a briefing file as proof would
    # let somebody close a task on the strength of the document they were
    # handed. Delegation had no such marker, so every file an assigner
    # attached on the new-task form counted as the doer's own evidence.
    briefing: Mapped[bool] = mapped_column(Boolean, default=False)
    uploaded_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    filename: Mapped[str] = mapped_column(String(255))
    # object key in the bucket, or the file name on disk
    stored_name: Mapped[str] = mapped_column(String(512))
    size: Mapped[int] = mapped_column(Integer, default=0)
    content_type: Mapped[str] = mapped_column(String(120), default="")
    storage: Mapped[str] = mapped_column(String(10), default="local")  # s3 | local | db
    # Used only when storage == "db": the file lives in the database itself.
    # That is how a free host with no permanent disk keeps attachments across
    # restarts without a separate storage account.
    # Deferred: a list of FMS tasks now carries each run's start-form files,
    # and loading every file's bytes to print a filename would turn one page
    # into megabytes. The bytes are read only when somebody opens the file.
    data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True,
                                               deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    task: Mapped[Task] = relationship(back_populates="attachments")
    uploaded_by: Mapped[User] = relationship()

    @property
    def is_image(self) -> bool:
        return self.content_type.startswith("image/")

    @property
    def is_audio(self) -> bool:
        """A recording, which a page can offer to play rather than download.

        A voice note the task was dictated from is no use as a file to
        save somewhere — its whole value is being listened to in the two
        seconds before somebody decides what the garbled transcript meant.
        """
        return (self.content_type or "").split(";")[0].startswith("audio/")

    @property
    def is_link(self) -> bool:
        """A document that lives somewhere else, named by a web address.

        A spreadsheet cell cannot hold a file, but it very often holds a
        Google Drive link to one — which is exactly what a Google Form's
        file question writes into its responses sheet. Rather than drop
        that column, the link is kept as an attachment of its own kind:
        same place on the page, same rules about who may see it, and one
        click to the document. Nothing is copied, so if the Drive file is
        moved or un-shared the link stops working — which is the honest
        behaviour, and better than a column silently thrown away.
        """
        return self.storage == LINK_STORAGE

    @property
    def url(self) -> str:
        """Where a linked document actually is. Empty for a real file."""
        return self.stored_name if self.is_link else ""

    @property
    def size_label(self) -> str:
        if self.is_link:
            return "link"
        kb = self.size / 1024
        return f"{kb:.0f} KB" if kb < 1024 else f"{kb / 1024:.1f} MB"


class VoiceNote(Base):
    """A recording dictated into the new-task form, and what it said.

    It exists for the gap between two requests. The recording is uploaded
    and transcribed while the form is still being filled in — there is no
    task yet to hang it on — and the task is created some seconds or
    minutes later, by a second request that must be able to find the same
    audio again without sending it twice.

    So the first request stores it here and hands back a token; the form
    carries the token in a hidden field; and creating the task moves the
    audio onto the task as a briefing attachment and marks this row used.
    Anything still unused after a day was a recording somebody made and
    then abandoned, and is swept.

    The transcript is kept beside the audio deliberately. A voice note is
    only half a record once somebody has edited the text it produced, and
    the question "what did he actually say" is exactly the one that gets
    asked three weeks later.
    """
    __tablename__ = "voice_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    # Random, unguessable, and the only thing the browser is given. The
    # row is also pinned to the person who made it, so a token that leaked
    # is still not usable by anybody else.
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    made_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))

    filename: Mapped[str] = mapped_column(String(255), default="voice-note")
    content_type: Mapped[str] = mapped_column(String(80), default="")
    data: Mapped[bytes] = mapped_column(LargeBinary)
    size: Mapped[int] = mapped_column(Integer, default=0)
    # Roughly how long it runs, as the browser measured it. Nothing here
    # decodes the audio to find out — that is a codec library for a number
    # shown in small grey type.
    seconds: Mapped[int] = mapped_column(Integer, default=0)

    # What came back, exactly as it came back — before anybody edited it.
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str | None] = mapped_column(String(10), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now,
                                                 index=True)
    # Set when a task was actually created from it. An unused row is a
    # recording somebody abandoned.
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    made_by: Mapped[User] = relationship()


class RecurringRule(Base):
    __tablename__ = "recurring_rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)
    title: Mapped[str] = mapped_column(String(250))
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    doer_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    assigner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    priority: Mapped[Priority] = mapped_column(PriorityCol, default=Priority.MEDIUM)
    frequency: Mapped[Recurrence] = mapped_column(Enum(Recurrence), default=Recurrence.DAILY)
    # The original single-value column, kept because every rule ever made
    # uses it and nothing should have to be re-entered:
    #   monthly / quarterly by date -> the day of the month, 1-31
    #   yearly                      -> month and day as MMDD
    #   weekly (rules made before several days were allowed) -> 0=Mon..6=Sun
    day_of: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # --- everything a schedule needs that one number cannot hold -----------
    # Which weekdays, as "0,3" for Monday and Thursday. Used by weekly and
    # fortnightly, and by monthly/quarterly in "first Saturday" mode. A rule
    # can name several: the report that goes out on Monday AND Thursday is one
    # job, not two, and splitting it into two rules splits its score too.
    weekdays: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Several dates in the same month — "the 15th and the 30th", which is how
    # salaries, EMIs and utility bills are actually scheduled. It is NOT
    # every-two-weeks: a fortnightly rule drifts through the month and fires
    # twenty-six times a year, this fires exactly twenty-four.
    month_days: Mapped[str | None] = mapped_column(String(60), nullable=True)

    # Which weeks of the month, for "the first Saturday" — "1", or "1,3" for
    # the first AND third, or "-1" for the last, which is not the same as the
    # fourth in a month with five of them. A list for the same reason as the
    # weekdays: "first and third Saturday" is one job on a rota, and two rules
    # would split its score in two.
    weeks_of_month: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Quarterly: the first month of the cycle, 1-12. January means Jan, Apr,
    # Jul, Oct; February means Feb, May, Aug, Nov. Without it "quarterly"
    # would silently assume the calendar quarter, which is wrong for anyone
    # whose year starts in April.
    start_month: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Fortnightly: a date in a week the job IS due, which is what decides
    # which of the two weeks is the on week. Every-two-weeks means nothing
    # without it.
    anchor_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    due_time: Mapped[str] = mapped_column(String(5), default="23:59")   # HH:MM local
    requires_audit: Mapped[bool] = mapped_column(Boolean, default=False)
    requires_attachment: Mapped[bool] = mapped_column(Boolean, default=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_spawned_on: Mapped[date | None] = mapped_column(Date, nullable=True)

    doer: Mapped[User] = relationship(foreign_keys=[doer_id])
    assigner: Mapped[User] = relationship(foreign_keys=[assigner_id])

    # ---------------------------------------------------------- schedule ---
    WEEK_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                  "Saturday", "Sunday"]
    WEEK_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June",
                   "July", "August", "September", "October", "November",
                   "December"]
    NTH_NAMES = {1: "first", 2: "second", 3: "third", 4: "fourth", -1: "last"}

    @property
    def weekday_list(self) -> list[int]:
        """The weekdays this rule runs on, 0=Monday.

        Reads the newer several-days column, and falls back to the single
        day_of that every rule made before it used — so an old weekly rule
        keeps running on exactly the day it always did.
        """
        if self.weekdays:
            out = []
            for part in str(self.weekdays).split(","):
                part = part.strip()
                if part.isdigit() and 0 <= int(part) <= 6:
                    out.append(int(part))
            if out:
                return sorted(set(out))
        if self.frequency in (Recurrence.WEEKLY, Recurrence.FORTNIGHTLY):
            return [self.day_of if self.day_of is not None else 0]
        if self.month_mode == MonthMode.WEEKDAY:
            return [0]
        return []

    @property
    def month_day_list(self) -> list[int]:
        """The dates in the month this rule runs on — [15, 30], or [10]."""
        out = []
        for part in str(self.month_days or "").split(","):
            part = part.strip()
            if part.isdigit() and 1 <= int(part) <= 31:
                out.append(int(part))
        if out:
            return sorted(set(out))
        return [self.day_of] if self.day_of else []

    @property
    def week_list(self) -> list[int]:
        """Which weeks of the month — [1, 3], or [-1] for the last one."""
        out = []
        for part in str(self.weeks_of_month or "").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit() and int(part) in (1, 2, 3, 4, 5, -1):
                out.append(int(part))
        return sorted(set(out), key=lambda n: (n < 0, n))

    @property
    def month_mode(self) -> "MonthMode":
        """Whether a monthly or quarterly rule counts dates or weekdays."""
        return MonthMode.WEEKDAY if self.week_list else MonthMode.DATE

    @property
    def weekday_words(self) -> str:
        """"Monday", "Monday and Thursday", "Monday to Friday"."""
        days = self.weekday_list
        if not days:
            return ""
        # A run of consecutive days reads as a range. "Mon, Tue, Wed, Thu and
        # Fri" is five words for the thing everybody calls the working week.
        if len(days) >= 3 and days == list(range(days[0], days[-1] + 1)):
            return f"{self.WEEK_NAMES[days[0]]} to {self.WEEK_NAMES[days[-1]]}"
        names = [self.WEEK_NAMES[d] if len(days) <= 2 else self.WEEK_SHORT[d]
                 for d in days]
        if len(names) == 1:
            return names[0]
        return ", ".join(names[:-1]) + " and " + names[-1]

    @property
    def schedule_label(self) -> str:
        """How this rule reads in a sentence — one wording, used everywhere."""
        f = self.frequency
        if f == Recurrence.DAILY:
            return "Every day"
        if f == Recurrence.WEEKDAYS:
            return "Every Monday to Friday"
        if f == Recurrence.WEEKLY:
            return f"Every {self.weekday_words}"
        if f == Recurrence.FORTNIGHTLY:
            every = f"Every second {self.weekday_words}"
            return (f"{every}, counting from {self.anchor_on:%d/%m/%Y}"
                    if self.anchor_on else every)
        if f in (Recurrence.MONTHLY, Recurrence.QUARTERLY):
            if self.month_mode == MonthMode.WEEKDAY:
                names = [self.NTH_NAMES.get(n, str(n)) for n in self.week_list]
                nth = (names[0] if len(names) == 1
                       else ", ".join(names[:-1]) + " and " + names[-1])
                when = f"The {nth} {self.weekday_words}"
            else:
                dates = self.month_day_list or [1]
                if len(dates) == 1:
                    when = f"Day {dates[0]}"
                else:
                    shown = [str(d) for d in dates]
                    when = ("Days " + ", ".join(shown[:-1]) + " and " + shown[-1])
            if f == Recurrence.MONTHLY:
                return f"{when} of every month"
            # Quarterly reads as the four dates themselves. "Every third
            # month" makes people count on their fingers; "5 Feb, May, Aug
            # and Nov" is the answer they were counting towards.
            names = [self.MONTH_NAMES[m][:3] for m in self.quarter_months]
            if self.month_mode == MonthMode.DATE:
                dates = self.month_day_list or [1]
                return (f"{dates[0]} {', '.join(names[:-1])} and {names[-1]}, "
                        "every year")
            return (f"{when} of {', '.join(names[:-1])} and {names[-1]}")
        if f == Recurrence.YEARLY:
            month, dom = divmod(self.day_of or 101, 100)
            if 1 <= month <= 12:
                return f"Every year on {dom} {self.MONTH_NAMES[month][:3]}"
            return "Once a year"
        return f.value.title()

    @property
    def quarter_months(self) -> list[int]:
        """The four months a quarterly rule runs in, from the one chosen.

        In cycle order rather than sorted, so a rule starting in November
        reads "Nov, Feb, May and Aug" — the order it will actually happen in,
        not January first because January sorts first.
        """
        start = self.start_month if self.start_month in range(1, 13) else 1
        return [((start - 1 + n * 3) % 12) + 1 for n in range(4)]


class HelpTicket(Base):
    """One employee asking another for help.

    Raising a ticket creates the Delegation task immediately — the whole point
    is that asking for help *is* delegating, without a manager in the middle.
    The helper can decline, which cancels that task and tells the raiser why.
    """
    __tablename__ = "help_tickets"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    raiser_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    helper_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), nullable=True)

    subject: Mapped[str] = mapped_column(String(250))
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[Priority] = mapped_column(PriorityCol, default=Priority.MEDIUM)
    needed_by: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[HelpStatus] = mapped_column(Enum(HelpStatus), default=HelpStatus.OPEN,
                                               index=True)
    decline_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    raiser: Mapped[User] = relationship(foreign_keys=[raiser_id])
    helper: Mapped[User] = relationship(foreign_keys=[helper_id])
    task: Mapped[Task | None] = relationship()


class AiVerdict(str, enum.Enum):
    """What the AI thought of the proof attached to a finished task."""
    OK = "ok"                 # the proof shows the job described
    WEAK = "weak"             # something was attached, but it proves little
    UNRELATED = "unrelated"   # the proof is of something else entirely
    NO_PROOF = "no_proof"     # nothing attached, or only the word "done"
    ERROR = "error"           # could not be checked — not a judgement


AI_VERDICT_LABELS = {
    AiVerdict.OK: "Proof looks right",
    AiVerdict.WEAK: "Proof is thin",
    AiVerdict.UNRELATED: "Proof does not match",
    AiVerdict.NO_PROOF: "No real proof",
    AiVerdict.ERROR: "Could not check",
}

# The two that deserve a human's attention before the task is signed off.
AI_SUSPECT = (AiVerdict.UNRELATED, AiVerdict.NO_PROOF)


class AiAudit(Base):
    """One AI reading of one finished task.

    Advisory, and only advisory. Nothing here changes a task's state, closes
    it, reopens it or moves anybody's score — it is a second pair of eyes
    that writes down what it saw, and a person still decides. An AI quietly
    costing somebody marks is how a scoring system loses the trust that
    makes it worth having.

    Kept as its own table rather than columns on the task so a task can be
    re-checked later without losing what was said the first time, and so
    turning the whole feature off leaves the tasks table untouched.
    """
    __tablename__ = "ai_audits"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)

    verdict: Mapped[AiVerdict] = mapped_column(
        Enum(AiVerdict), default=AiVerdict.ERROR, index=True)
    # 0-100. The model's own reading of how sure it is, which is worth
    # showing: "does not match, 55% sure" is a different instruction to a
    # human from "does not match, 95% sure".
    confidence: Mapped[int] = mapped_column(Integer, default=0)
    remark: Mapped[str] = mapped_column(Text, default="")
    # What it actually had in front of it, in plain words, so nobody has to
    # wonder whether it saw the screenshot or only its file name.
    looked_at: Mapped[str] = mapped_column(Text, default="")

    files_seen: Mapped[int] = mapped_column(Integer, default=0)
    images_seen: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(60), default="")
    took_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now,
                                                 index=True)

    task: Mapped[Task] = relationship()

    @property
    def label(self) -> str:
        return AI_VERDICT_LABELS.get(self.verdict, "Checked")

    @property
    def is_suspect(self) -> bool:
        return self.verdict in AI_SUSPECT

    @property
    def is_judgement(self) -> bool:
        """False when the check failed — an error is not an accusation."""
        return self.verdict != AiVerdict.ERROR


class Holiday(Base):
    """A day on which no work is expected.

    A holiday with no branch applies to the whole group; one with a branch
    applies only there, so Jharkhand can keep a local festival that Chandigarh
    does not. Stored as a plain date — a holiday is a whole day, never a time
    range.
    """
    __tablename__ = "holidays"
    __table_args__ = (UniqueConstraint("org_id", "branch_id", "day",
                                       name="uq_holiday_org_branch_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    name: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    branch: Mapped[Branch | None] = relationship()

    @property
    def scope(self) -> str:
        return self.branch.name if self.branch else "All branches"


class Followup(Base):
    """Evidence that someone chased an open task on a given day.

    One row per task per day. The day is part of the identity on purpose: a
    task pending for a fortnight needs chasing every day, and a tick from the
    first morning must not make the next thirteen look covered.
    """
    __tablename__ = "followups"
    __table_args__ = (UniqueConstraint("task_id", "day", name="uq_followup_task_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    by_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    task: Mapped["Task"] = relationship()
    by: Mapped[User] = relationship()


class OutboundMessage(Base):
    """Every WhatsApp/SMS message, queued or sent, with what happened to it.

    Most rows are still only queued: the app writes them and a provider
    adapter drains the queue, which keeps the channel swappable. The
    morning overdue list is the first thing that sends for itself, through
    the office's own provider — so this now records the outcome too, and
    `error` is the provider's own words about a message that did not
    arrive. A queue that cannot say why something failed is a queue
    somebody has to guess at.
    """
    __tablename__ = "outbound_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    to_phone: Mapped[str] = mapped_column(String(20))
    template: Mapped[str] = mapped_column(String(60))
    body: Mapped[str] = mapped_column(Text)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    error: Mapped[str | None] = mapped_column(String(400), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# --------------------------------------------------------------------------
# Escalation — who hears about an overdue task, and on which day
# --------------------------------------------------------------------------
#
# A task that passes its date and stays open climbs one rung a day:
#
#     Day 1 overdue   the HOD of that company
#     Day 2 overdue   the EA to the CMD
#     Day 3 overdue   the CMD
#
# The ladder is per company because the HOD is a different person at each
# one — Santosh Ma'am at head office, GM Sir at Bodyzone, Spa Kora and
# Jharkhand — while the EA and the CMD are the same two people above all of
# them. That is the whole reason this is a table rather than a setting: the
# alternative was a copy of the rule per company, and keeping three copies
# of anything in step by hand is how it stops being true.
#
# Three levels is only the default. The ladder is however many rows somebody
# enters, so a company that wants a fourth rung adds one.


class EscalationRule(Base):
    """One rung of one company's ladder.

    `branch_id` NULL is the group-wide ladder: the rung used by any company
    that has not been given its own. BIPS School has no ladder of its own in
    the approved document, so without this it would have escalated to
    nobody and the overdue work there would have been the only work in the
    group no one above the doer ever heard about.
    """
    __tablename__ = "escalation_rules"
    __table_args__ = (UniqueConstraint("org_id", "branch_id", "level",
                                       name="uq_esc_rule_level"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    branch_id: Mapped[int | None] = mapped_column(
        ForeignKey("branches.id"), nullable=True, index=True)
    # 1, 2, 3 … and also the number of days overdue that triggers it.
    level: Mapped[int] = mapped_column(Integer)

    # Who hears about it. A person on the system is the better answer — the
    # address follows them when it changes, and the escalation can be shown
    # on their own screen as well as sent. An address typed in by hand is
    # the fallback, because the CMD and the EA may well not have logins.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True)
    to_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    to_email: Mapped[str | None] = mapped_column(String(160), nullable=True)

    # How the email opens: "Dear Santosh Ma'am", "Respected CMD Sir". Kept
    # as its own field because the approved templates do not greet the three
    # levels the same way, and a system that writes to the CMD in the words
    # used for a department head will be edited by hand every time.
    salutation: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # The sentence between the greeting and the task's details.
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # [URGENT Escalation L3] rather than [Escalation L3].
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)

    # Who else is copied. The doer, so nobody is reported over their head
    # without seeing it; everybody already escalated to, so the CMD's reply
    # reaches the HOD and the EA as well.
    cc_doer: Mapped[bool] = mapped_column(Boolean, default=True)
    cc_earlier: Mapped[bool] = mapped_column(Boolean, default=True)
    cc_assigner: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    branch: Mapped["Branch | None"] = relationship()
    person: Mapped["User | None"] = relationship()

    @property
    def name(self) -> str:
        """Who this rung reaches, however it was filled in."""
        if self.person is not None:
            return self.person.name
        return (self.to_name or "").strip() or "—"

    @property
    def email(self) -> str:
        if self.person is not None and (self.person.email or "").strip():
            return self.person.email.strip()
        return (self.to_email or "").strip()

    @property
    def greeting(self) -> str:
        if (self.salutation or "").strip():
            return self.salutation.strip()
        return f"Dear {self.name}" if self.name != "—" else "Dear Sir / Ma'am"

    @property
    def where(self) -> str:
        return self.branch.name if self.branch else "Every other company"


class EscalationMail(Base):
    """One email, carrying every task escalated to one person that morning.

    The record and the delivery are two different things, and this is the
    line between them. Every task still gets its own Escalation row — that
    is the log the approved document asks for, and the unique index on it is
    what keeps the promise that a task is never escalated twice at the same
    level. But a HOD with twenty-five overdue tasks must not receive
    twenty-five emails. Nobody reads twenty-five emails about twenty-five
    tasks; they filter them, and within a fortnight the escalation system is
    something people delete unread. So the rows are grouped by who they are
    going to and sent as one message with the tasks listed inside it.

    Keeping the message here rather than on each task's row also stops the
    same few kilobytes of email body being stored once per task — which, at
    one morning's worth a day, is most of what this table would otherwise
    have cost.
    """
    __tablename__ = "escalation_mails"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    day: Mapped[date] = mapped_column(Date, index=True)
    level: Mapped[int] = mapped_column(Integer)
    repeat_n: Mapped[int] = mapped_column(Integer, default=0)

    to_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    to_email: Mapped[str | None] = mapped_column(String(160), nullable=True)
    cc_emails: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject: Mapped[str] = mapped_column(Text, default="")
    # Both versions of the message that went out. The email is sent as
    # multipart/alternative, so a client that shows HTML gets the table and
    # one that does not gets the text — and the record keeps whichever the
    # recipient actually saw, because it keeps both.
    body: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    # How many tasks this one email covered. Stored rather than counted so
    # the log reads correctly even after a task has since been deleted.
    task_count: Mapped[int] = mapped_column(Integer, default=0)
    # A copy sent to one doer, listing only their own work, rather than the
    # whole list sent up the ladder. See `cc_doer` on EscalationRule.
    to_doer: Mapped[bool] = mapped_column(Boolean, default=False)

    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    items: Mapped[list["Escalation"]] = relationship(back_populates="mail")

    @property
    def label(self) -> str:
        """What this email was, in the two or three words the log shows.

        The ladder's own levels count up from 1. Two other things are
        written down in the same table because they are the same kind of
        thing — a message sent, recorded, retryable — and neither is a
        rung: a doer's own morning list is level 0, and the quiet-FMS
        report is below that. "L0" and "L-1" told nobody anything.
        """
        if self.level < 0:
            return "FMS entries"
        if self.level == 0:
            return "Doer's list"
        base = f"L{self.level}"
        return base if not self.repeat_n else f"{base} · reminder {self.repeat_n}"

    @property
    def cc_list(self) -> list[str]:
        return [a for a in (self.cc_emails or "").split(",") if a.strip()]


class Escalation(Base):
    """One escalation that was raised, kept whether or not it was emailed.

    The row is the record. It is written before the email is attempted and
    it stays if the attempt fails, with the error on it — so a mail server
    that was down for a morning shows as four escalations that did not
    leave, rather than as a quiet morning.

    Unique on (task, level, repeat): a task is never escalated twice for
    the same level, which is the promise the approved document makes. The
    repeat number is 0 for the ladder itself and counts up only for the
    daily reminders after the top rung, so "never twice at the same level"
    and "keep telling the CMD until it is closed" can both be true.
    """
    __tablename__ = "escalations"
    __table_args__ = (UniqueConstraint("task_id", "level", "repeat_n",
                                       name="uq_escalation_task_level"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"))
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    level: Mapped[int] = mapped_column(Integer)
    repeat_n: Mapped[int] = mapped_column(Integer, default=0)

    day: Mapped[date] = mapped_column(Date, index=True)
    days_overdue: Mapped[int] = mapped_column(Integer, default=0)

    to_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    to_email: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # The email this task rode in. NULL on rows written before escalations
    # were grouped, which carried their own message in the two columns below.
    mail_id: Mapped[int | None] = mapped_column(
        ForeignKey("escalation_mails.id"), nullable=True, index=True)
    cc_emails: Mapped[str | None] = mapped_column(Text, nullable=True)
    subject: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")

    # "sent", "queued" (written, nowhere to send it yet), "failed".
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    task: Mapped["Task"] = relationship()
    mail: Mapped["EscalationMail | None"] = relationship(back_populates="items")

    @property
    def label(self) -> str:
        """'L2', or 'L3 · reminder 2' for a repeat after the top rung."""
        base = f"L{self.level}"
        return base if not self.repeat_n else f"{base} · reminder {self.repeat_n}"

    # The message that carried this task. Read through the email it was
    # grouped into, falling back to the row's own copy so an escalation
    # raised before grouping still reads exactly as it was sent.
    @property
    def message_subject(self) -> str:
        return self.mail.subject if self.mail else (self.subject or "")

    @property
    def message_body(self) -> str:
        return self.mail.body if self.mail else (self.body or "")

    @property
    def delivery(self) -> str:
        return self.mail.status if self.mail else self.status

    @property
    def delivery_error(self) -> str | None:
        return self.mail.error if self.mail else self.error

    @property
    def cc_list(self) -> list[str]:
        if self.mail:
            return self.mail.cc_list
        return [a for a in (self.cc_emails or "").split(",") if a.strip()]


class ApprovalItem(Base):
    """One request on the Pending Approvals sheet, as last read.

    A COPY, replaced whole on every read. The sheet is the record and
    stays the record: nothing here is ever written back to it, and
    nothing typed into this software changes what a row says. It is kept
    at all only so the CMD board can show four numbers without calling
    Google every time somebody opens it.
    """
    __tablename__ = "approval_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    row_no: Mapped[int] = mapped_column(Integer)           # its row on the sheet
    sent_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    sent_text: Mapped[str | None] = mapped_column(String(80), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    task_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    person: Mapped[str | None] = mapped_column(String(160), nullable=True)
    doc_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    approved_text: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # pending / approved / revision / other — read off the row's colour.
    status: Mapped[str] = mapped_column(String(20), index=True)
    colour: Mapped[str | None] = mapped_column(String(9), nullable=True)


class Initiative(Base):
    """One answer on the Self-Initiative form, as last read.

    A COPY, replaced whole on every read; the sheet stays the record.
    `user_id` is NULL while the name on the form has not been matched to
    anybody, and such a row counts for nobody until it is.
    """
    __tablename__ = "initiatives"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    row_no: Mapped[int] = mapped_column(Integer)
    name_raw: Mapped[str | None] = mapped_column(String(160), nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True)
    company_raw: Mapped[str | None] = mapped_column(String(160), nullable=True)
    done_on: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    date_text: Mapped[str | None] = mapped_column(String(80), nullable=True)
    filed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    proof_url: Mapped[str | None] = mapped_column(Text, nullable=True)


class InitiativeAlias(Base):
    """A name as the form spells it -> the person it means. Set by hand."""
    __tablename__ = "initiative_aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    name_key: Mapped[str] = mapped_column(String(160), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))


class CrmWatch(Base):
    """One CRM inquiry sheet that is watched for calls nobody has made."""
    __tablename__ = "crm_watches"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    label: Mapped[str] = mapped_column(String(60))              # Bodyzone, BIPS ...
    sheet_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    tab: Mapped[str | None] = mapped_column(String(120), nullable=True)
    when_col: Mapped[str] = mapped_column(String(3), default="C")
    name_col: Mapped[str] = mapped_column(String(3), default="J")
    stage_col: Mapped[str] = mapped_column(String(3), default="L")
    pending_word: Mapped[str] = mapped_column(String(60), default="Discovery")
    date_order: Mapped[str] = mapped_column(String(3), default="dmy")   # dmy | mdy
    sunday_off: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # "raw value = Name" lines, for a column that holds emails or nicknames.
    aliases: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_note: Mapped[str | None] = mapped_column(String(300), nullable=True)


class CrmSend(Base):
    """Everything the escalation did, one row each. Also what stops it
    doing the same thing twice in the same hour."""
    __tablename__ = "crm_sends"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    watch_id: Mapped[int] = mapped_column(ForeignKey("crm_watches.id"), index=True)
    slot: Mapped[str] = mapped_column(String(16), index=True)   # 2026-11-23 09
    level: Mapped[int] = mapped_column(Integer)                 # 0 = the read itself
    channel: Mapped[str] = mapped_column(String(12))            # read|email|whatsapp
    to_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    to_addr: Mapped[str | None] = mapped_column(String(160), nullable=True)
    pending: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(12), default="sent")  # sent|failed|none
    error: Mapped[str | None] = mapped_column(String(400), nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class ApiKey(Base):
    """A key another program uses to talk to GCS Autopilot.

    Only a SHA-256 of the key is kept, never the key: it is shown once, when
    made, and a lost one is replaced rather than recovered. `acting_user_id`
    is who the key acts AS — tasks it creates are assigned by that person
    and need that person's rights.
    """
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    prefix: Mapped[str] = mapped_column(String(16))             # first characters, to tell keys apart
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scopes: Mapped[str] = mapped_column(String(120), default="")  # scores,tasks_read,tasks_write,flows_write
    acting_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    acting_user: Mapped["User"] = relationship(foreign_keys=[acting_user_id])


class TodoMark(Base):
    """A row of the To Do List sheet that has been turned green.

    Remembered so the same row is not rewritten every few minutes, and keyed
    by what column I said at the time: if somebody changes the ID in that
    row, it is looked at again.
    """
    __tablename__ = "todo_marks"
    __table_args__ = (UniqueConstraint("org_id", "row_no", name="uq_todo_row"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    row_no: Mapped[int] = mapped_column(Integer)
    ids_text: Mapped[str] = mapped_column(String(300), default="")
    refs: Mapped[str] = mapped_column(String(300), default="")
    wrote: Mapped[str] = mapped_column(Text, default="")
    marked_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


# --------------------------------------------------------------------------
# Client feedback escalations (Spa Kora first)
# --------------------------------------------------------------------------
# The feedback system (Google Form -> sheet -> the feedback dashboard on
# Vercel) raises a ticket for every complaint and keeps it on the sheet's
# "FB Tickets" tab. This software only READS that tab. Each ticket it sees
# is written down here once per escalation level, and from the day the
# watch is switched on, a new ticket also becomes a delegation task for the
# person it is escalated to (Santosh Ma'am), due within the feedback
# system's own resolution time. When the dashboard later shows the ticket
# resolved, the task is closed; a ticket re-escalated by an unhappy client
# comes back as a new level and a new task.


class FeedbackWatch(Base):
    """One feedback sheet whose tickets are escalated inside Autopilot."""
    __tablename__ = "feedback_watches"

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    label: Mapped[str] = mapped_column(String(60))             # Spa Kora
    code: Mapped[str] = mapped_column(String(20), default="spakora")   # the dashboard's company id
    sheet_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    tab: Mapped[str] = mapped_column(String(120), default="FB Tickets")
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id"), nullable=True)
    # Who the escalation goes to, and in whose name the task is assigned.
    escalate_to_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    assigner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # Who the feedback system itself emails, for tickets from before the
    # watch was switched on (they are counted in the report, with no task).
    sheet_names: Mapped[str | None] = mapped_column(String(160), nullable=True)
    hours: Mapped[int] = mapped_column(Integer, default=24)
    # Tickets escalated on or after this moment get a task. Older ones are
    # only recorded. Set to the moment the watch is first switched on.
    start_from: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    every_min: Mapped[int] = mapped_column(Integer, default=10)
    # Also email the person when a task is made for a ticket.
    email_on: Mapped[bool] = mapped_column(Boolean, default=True)
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_note: Mapped[str | None] = mapped_column(String(300), nullable=True)

    branch: Mapped["Branch | None"] = relationship()
    escalate_to: Mapped["User | None"] = relationship(foreign_keys=[escalate_to_id])
    assigner: Mapped["User | None"] = relationship(foreign_keys=[assigner_id])


class FeedbackTicket(Base):
    """One feedback ticket at one escalation level, as last read."""
    __tablename__ = "feedback_tickets"
    __table_args__ = (UniqueConstraint("watch_id", "ticket_id", "level",
                                       name="uq_fb_ticket_level"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    watch_id: Mapped[int] = mapped_column(ForeignKey("feedback_watches.id"), index=True)
    ticket_id: Mapped[str] = mapped_column(String(40), index=True)   # SK-FB-2612-002
    level: Mapped[int] = mapped_column(Integer, default=1)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), nullable=True, index=True)

    client: Mapped[str | None] = mapped_column(String(160), nullable=True)
    mobile: Mapped[str | None] = mapped_column(String(40), nullable=True)
    overall: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trigger: Mapped[str | None] = mapped_column(String(160), nullable=True)
    received_on: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    escalated_on: Mapped[datetime] = mapped_column(DateTime, index=True)
    # Who this level went to: the Autopilot person, or the sheet's own
    # email list for a ticket recorded before the watch was on.
    to_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    sheet_status: Mapped[str | None] = mapped_column(String(60), nullable=True)
    # "sent", or why the escalation email did not go.
    mail_status: Mapped[str | None] = mapped_column(String(300), nullable=True)
    resolved_on: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(160), nullable=True)
    closed_on: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    task: Mapped["Task | None"] = relationship()
    watch: Mapped["FeedbackWatch"] = relationship()

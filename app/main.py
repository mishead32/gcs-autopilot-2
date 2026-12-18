import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI, Request, HTTPException, Header
from fastapi.responses import (RedirectResponse, HTMLResponse, JSONResponse,
                               Response)
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import (
    SECRET_KEY, BASE_DIR, APP_NAME, SERVERLESS, CRON_SECRET, DATABASE_URL,
)
from . import clock
from .db import Base, engine, SessionLocal
from .deps import RedirectToLogin
from . import migrate
from .routers import (auth, tasks, flows, dashboard, admin, attachments, bulk,
                      help as help_router, setup as setup_router,
                      followups as followups_router,
                      reports as reports_router,
                      detective as detective_router,
                      escalation as escalation_router,
                      cmd as cmd_router,
                      approvals as approvals_router, initiatives as initiatives_router, crmwatch as crmwatch_router, apikeys as apikeys_router, api_v1 as api_v1_router, todosync as todosync_router,
                      fbwatch as fbwatch_router)
from .services import recurring
from .services import detective
from .services import flowsheet
from .services import approvals as approvals_svc
from .services import initiatives as initiatives_svc
from .services import todosync as todosync_svc
from .services import crmwatch as crmwatch_svc
from .services import fbwatch as fbwatch_svc
from .services import flows as flow_svc
from .services import escalation as escalation_svc
from .services import quietflows
from .services import voice as voice_svc
from .templating import templates
from . import lastview


# How often the loop looks up while it is awake. Ten minutes was chosen so
# the new day's checklist appeared within ten minutes of midnight; the loop
# now guarantees a tick just after midnight in its own right (see below), so
# that precision buys nothing and every extra tick is another database
# wake-up to pay for. Half an hour is plenty for handing a few tasks to the
# detective.
SPAWN_CHECK_SECONDS = int(os.getenv("SPAWN_CHECK_SECONDS", "1800"))

# The hours this loop leaves the database alone entirely.
#
# This is a money setting, not a tidiness one. A managed Postgres that bills
# by the hour sleeps when nothing asks it anything — Neon after five idle
# minutes — and wakes for the next query. A background job poking it every
# ten minutes all night therefore never lets it sleep: 144 wake-ups a day,
# most of them at three in the morning with nobody in the building, billed
# exactly as if the office were open around the clock.
#
# During the working day these ticks cost nothing extra, because staff using
# the site keep the database awake anyway. Overnight they were the whole
# expense, so overnight the loop now stops.
#
# It starts at ten past midnight rather than at midnight on purpose: the
# day's checklist has to be created first. The loop is awake across the
# turn of the day, makes the new day's tasks, and only then goes quiet.
#
# Both ends are "HH:MM" on a 24-hour clock, in the office's own time.
QUIET_FROM = os.getenv("QUIET_FROM", "00:10")
QUIET_UNTIL = os.getenv("QUIET_UNTIL", "07:00")


def _mins(hhmm: str, fallback: int) -> int:
    """'07:30' -> 450. A typo in a setting must not stop the app booting."""
    try:
        h, _, m = hhmm.strip().partition(":")
        total = int(h) * 60 + int(m or 0)
        return total if 0 <= total < 24 * 60 else fallback
    except (ValueError, AttributeError):
        return fallback


_QF = _mins(QUIET_FROM, 10)        # 00:10
_QU = _mins(QUIET_UNTIL, 420)      # 07:00


def _asleep(now) -> bool:
    """True when the loop should leave the database alone."""
    if _QF == _QU:
        return False                              # quiet hours switched off
    m = now.hour * 60 + now.minute
    if _QF > _QU:                                 # the usual 00:10 -> 07:00
        return m >= _QF or m < _QU
    return _QF <= m < _QU                         # a window inside one day


def _seconds_until_wake(now) -> float:
    """Sleep until quiet hours end — but never for more than an hour at once.

    The cap matters: a container paused and resumed, or a clock that jumps,
    must not leave the loop stranded for most of a day.
    """
    wake = now.replace(hour=_QU // 60, minute=_QU % 60, second=0, microsecond=0)
    if wake <= now:
        wake += timedelta(days=1)
    return max(1.0, min((wake - now).total_seconds(), 3600))


def _seconds_to_next_tick(now) -> float:
    """The ordinary wait — shortened when midnight falls inside it.

    Without this the loop could tick at 23:50, sleep its half hour, and open
    its eyes at 00:20 — by then inside quiet hours, so the new day's
    checklist would not be made until seven in the morning. So when the turn
    of the day lands inside the next wait, the loop wakes there instead.
    """
    midnight = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=30, microsecond=0)
    # No floor beyond zero: midnight is always in the future here, so this
    # cannot go negative, and a floor would quietly override a shorter
    # interval set deliberately — which is exactly how the test that drives
    # this loop at speed stopped working.
    return max(0.0, min(SPAWN_CHECK_SECONDS, (midnight - now).total_seconds()))


async def _daily_spawn():
    """Create each day's checklist tasks, once, for as long as we are running.

    Checks the date rather than sleeping 24 hours, so it survives the clock
    moving and starts the new day within ten minutes of midnight. run_spawn
    is blocking, so it goes to a thread — a slow database must not freeze
    every request on the server.
    """
    last_done = None
    while True:
        try:
            now = clock.now()
            # Overnight the loop does nothing at all, so the database can
            # sleep and stop being charged for. The day's checklist is
            # created at the first tick after quiet hours end, which is
            # before anybody starts work.
            if _asleep(now):
                await asyncio.sleep(_seconds_until_wake(now))
                continue
            today = clock.today()
            if today != last_done:
                created = await asyncio.to_thread(_spawn_once)
                last_done = today
                if created:
                    print(f"Checklist for {today}: created {created} task(s)")
            # Any Google Sheet wired to a flow, every tick. A row typed
            # at 11:04 is a run by about 11:14 — close enough that nobody
            # waits for it, and inside working hours only, so a sleeping
            # database is never woken on its account.
            picked = await asyncio.to_thread(_sheets_once)
            if picked:
                print(f"Google Sheets: started {picked} run(s)")

            # The Pending Approvals sheet, read again each tick so the
            # tracker and the CMD board are never more than a few minutes
            # behind a row somebody has just coloured. Reading only — it
            # asks Google for read-only access and could not write if it
            # tried.
            await asyncio.to_thread(_approvals_once)
            await asyncio.to_thread(_initiatives_once)

            # And a few of the oldest unchecked tasks handed to the
            # detective, every tick, within the day's allowance. The free
            # allowance is about twenty a day, so a backlog only ever clears
            # if something spends it without being asked to.
            looked = await asyncio.to_thread(detective.top_up)
            if looked:
                print(f"Task Detective: checked {looked} task(s)")

            # Every FMS run that is still going: give it a plan if it
            # started before plans existed, and unstick it if its last step
            # closed and nothing opened after it. On a timer rather than
            # when somebody opens the run, because a report nobody can
            # trust until somebody has clicked through every run is not a
            # report.
            caught = await asyncio.to_thread(_catch_up_runs)
            if caught:
                print(f"FMS: brought {caught} run(s) up to date")

            # The morning escalation check. It knows for itself whether it
            # is owed — the date it last ran is stored, not a timer — so
            # calling it every tick is how it survives a restart, a host
            # that slept through nine o'clock, and a second web process,
            # without any of them making it send twice.
            raised = await asyncio.to_thread(_escalate)
            if raised:
                print(f"Escalation: {raised}")

            # And the other report, after it: flows nobody has started.
            # Same shape — it knows for itself whether today is owed, from
            # the date it last ran rather than a timer, so calling it every
            # tick survives a restart and a host that slept through eleven
            # without any of that making it send twice.
            quiet = await asyncio.to_thread(_quiet_report)
            if quiet:
                print(f"FMS entry report: {quiet}")

            # Recordings somebody made on the new-task form and then
            # wandered off from. Kept a day so a form left open over lunch
            # still works, then swept — audio is the largest thing this
            # database holds and none of it is worth keeping unattached.
            swept = await asyncio.to_thread(_sweep_voice)
            if swept:
                print(f"Voice notes: dropped {swept} unused recording(s)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A bad day must not kill the loop — tomorrow deserves a try.
            print(f"Checklist spawn failed: {exc!r}")
        await asyncio.sleep(_seconds_to_next_tick(clock.now()))


def _spawn_once() -> int:
    with SessionLocal() as db:
        return recurring.run_spawn(db)


def _sheets_once() -> int:
    """One look at every connected Google Sheet. Never raises.

    On the app's own clock, which is a shared thread: a sheet that has
    been unshared, renamed or deleted must cost this tick and nothing
    else. Each connection records its own failure where the person who
    made it will see it, on that flow's sheet page.
    """
    if not flowsheet.enabled():
        return 0
    try:
        with SessionLocal() as db:
            return flowsheet.run_all(db).get("started", 0)
    except Exception as exc:                          # noqa: BLE001
        print(f"Google Sheets check failed: {exc}")
        return 0


def _approvals_once() -> int:
    """One read of the Pending Approvals sheet. Never raises.

    A sheet that has been unshared or renamed costs this tick and nothing
    else: the reason is written on the tracker's page, where the person
    who can fix it will see it, and the last good copy stays up.
    """
    if not approvals_svc.enabled():
        return 0
    try:
        with SessionLocal() as db:
            return approvals_svc.sync_all(db)
    except Exception as exc:                          # noqa: BLE001
        print(f"Pending Approvals read failed: {exc}")
        return 0


def _initiatives_once() -> int:
    """One read of the Self-Initiative form's sheet. Never raises."""
    if not initiatives_svc.enabled():
        return 0
    try:
        with SessionLocal() as db:
            return initiatives_svc.sync_all(db)
    except Exception as exc:                          # noqa: BLE001
        print(f"Self-Initiative read failed: {exc}")
        return 0


def _crm_once() -> int:
    """One pass over the pending-calls watches. Never raises."""
    hb = crmwatch_svc.HEARTBEAT
    try:
        with SessionLocal() as db:
            sent = crmwatch_svc.run_all(db)
        hb.update(at=clock.now(), error=None, passes=hb["passes"] + 1)
        hb["sent"] += sent
        return sent
    except Exception as exc:                          # noqa: BLE001
        print(f"Pending-calls escalation failed: {exc}")
        hb.update(at=clock.now(), error=f"{type(exc).__name__}: {exc}"[:300],
                  passes=hb["passes"] + 1)
        return 0


def _fb_once() -> dict:
    """One pass over the feedback sheets that are switched on. Never raises."""
    hb = fbwatch_svc.HEARTBEAT
    try:
        with SessionLocal() as db:
            got = fbwatch_svc.run_all(db)
        hb.update(at=clock.now(), error=None, passes=hb["passes"] + 1)
        hb["made"] += got["made"]
        hb["closed"] += got["closed"]
        return got
    except Exception as exc:                          # noqa: BLE001
        print(f"Feedback escalation read failed: {exc}")
        hb.update(at=clock.now(), error=f"{type(exc).__name__}: {exc}"[:300],
                  passes=hb["passes"] + 1)
        return {"made": 0, "closed": 0}


async def _crm_loop():
    """Pending-calls escalation, looked at every five minutes.

    Its own loop rather than a part of the half-hourly tick: the message is
    promised on the hour, and a tick that lands at :30 would send nine
    o'clock's message at half past. Cheap when it is not the time — a
    switched-off or out-of-hours pass touches no sheet.
    """
    while True:
        try:
            now = clock.now()
            if not _asleep(now):
                sent = await asyncio.to_thread(_crm_once)
                if sent:
                    print(f"Pending-calls escalation: {sent} message(s)")
                # Feedback tickets ride the same five-minute wake; each
                # sheet is only read when its own interval has passed.
                fb = await asyncio.to_thread(_fb_once)
                if fb["made"] or fb["closed"]:
                    print(f"Feedback escalation: {fb['made']} task(s) made, "
                          f"{fb['closed']} closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:                      # noqa: BLE001
            print(f"Pending-calls loop: {exc}")
        await asyncio.sleep(300)


def _todo_once() -> int:
    """One look at the To Do List sheet, when it is due. Never raises."""
    try:
        with SessionLocal() as db:
            got = todosync_svc.run_due(db)
        if got and got.get("marked"):
            print(f"To-Do sheet: {got['marked']} row(s) turned green")
        return (got or {}).get("marked", 0)
    except Exception as exc:                          # noqa: BLE001
        print(f"To-Do sheet sync failed: {exc}")
        return 0


async def _todo_loop():
    """Wakes every two minutes; the sheet is only touched when it is due
    (every N minutes, set on the page) and switched on."""
    while True:
        try:
            if not _asleep(clock.now()):
                await asyncio.to_thread(_todo_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                      # noqa: BLE001
            print(f"To-Do sheet loop: {exc}")
        await asyncio.sleep(120)


def _catch_up_runs() -> int:
    with SessionLocal() as db:
        return flow_svc.catch_up_all(db)


def _escalate() -> str:
    """This morning's escalation check, or "" when it was not owed."""
    with SessionLocal() as db:
        result = escalation_svc.run_daily(db, site=os.getenv("SITE_URL", ""))
    if not result or not result["raised"]:
        return ""
    bits = [f"{result['raised']} task(s) in {result['emails']} email(s)"]
    for key, word in (("sent", "emailed"), ("failed", "could not be sent"),
                      ("queued", "recorded only")):
        if result[key]:
            bits.append(f"{result[key]} {word}")
    return ", ".join(bits)


def _sweep_voice() -> int:
    with SessionLocal() as db:
        return voice_svc.sweep(db)


def _quiet_report() -> str:
    """This morning's flows-nobody-is-starting email, or "" when not owed."""
    with SessionLocal() as db:
        got = quietflows.run_daily(db, site=os.getenv("SITE_URL", ""))
    if not got:
        return ""
    if got["sent"]:
        return f"{got['lines']} line(s) to {len(got['to'])} address(es)"
    return f"{got['lines']} line(s), NOT sent: {got['why'] or 'unknown'}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # On serverless this runs on every cold start. Keep it cheap: create_all
    # and the column check are no-ops once the schema is in place.
    Base.metadata.create_all(engine)
    added = migrate.run()
    if added:
        print("Schema updated: " + ", ".join(added))

    # A host with no shell (Render's free plan) cannot run a setup script, so
    # the first admin is created here when the environment supplies one.
    from .routers.setup import needs_setup, create_admin
    admin_email, admin_pw = os.getenv("ADMIN_EMAIL"), os.getenv("ADMIN_PW")
    if admin_email and admin_pw:
        with SessionLocal() as db:
            if needs_setup(db):
                create_admin(db, os.getenv("ADMIN_NAME", "Administrator"),
                             admin_email, admin_pw)
                print(f"Created the first administrator: {admin_email}")

    # Today's checklist tasks. This used to happen only at boot, which was
    # fine while the host slept every night and woke each morning — the wake
    # WAS the daily trigger. Keep such a host awake around the clock and it
    # never boots again, so the checklist silently stops after day one.
    #
    # So the app now carries its own daily clock: it spawns at boot and then
    # once per day for as long as it is running, whatever the host does.
    # /cron/spawn still works and is still safe to call — each rule fires at
    # most once a day either way.
    spawner = crm = todo = None
    if not SERVERLESS:
        spawner = asyncio.create_task(_daily_spawn())
        crm = asyncio.create_task(_crm_loop())
        todo = asyncio.create_task(_todo_loop())
    try:
        yield
    finally:
        for t in (spawner, crm, todo):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass


class HeadAsGet:
    """Answer HEAD anywhere GET is answered.

    A route registered with @app.get only accepts GET, so every page in this
    app refused HEAD with 405 — including /healthz, which is exactly what an
    uptime monitor pings. UptimeRobot, Better Stack and most link checkers
    send HEAD first, so the site looked permanently down while being
    perfectly healthy.

    HTTP says a HEAD response carries the same status and headers as the GET
    would, with no body. So the request is served as a GET and the body is
    dropped on the way out — which keeps Content-Length truthful rather than
    inventing a zero.

    Written as plain ASGI so it sits outside routing and covers every route,
    including ones added later, instead of a per-endpoint patch somebody has
    to remember.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "HEAD":
            return await self.app(scope, receive, send)

        finished = False

        async def send_without_body(message):
            nonlocal finished
            if message["type"] == "http.response.body":
                if finished:
                    return          # a streamed response: swallow the rest
                finished = True
                message = {"type": "http.response.body", "body": b"",
                           "more_body": False}
            await send(message)

        await self.app(dict(scope, method="GET"), receive, send_without_body)



class RememberTheList:
    """Keep hold of whichever filtered list the person is looking at.

    Done here rather than in each list route so it cannot be forgotten when
    the next list page is added, and so it covers every filter on every list
    without a line of code per filter.

    Only a successful GET counts: a failed page is nowhere to go back to,
    and a POST is an action rather than a place.

    This must sit INSIDE SessionMiddleware. The session cookie is written as
    the response travels back out through that middleware, so a change made
    outside it is made after the cookie has already gone and is lost without
    a word. Being inner means this sees http.response.start first, updates
    the session, and only then hands the message on to be serialised.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "GET":
            await self.app(scope, receive, send)
            return

        async def send_remembering(message):
            if message["type"] == "http.response.start" \
                    and message["status"] == 200:
                lastview.remember_scope(scope)
            await send(message)

        await self.app(scope, receive, send_remembering)


app = FastAPI(title=APP_NAME, lifespan=lifespan)
# Added first, so it ends up innermost — see the class docstring.
app.add_middleware(RememberTheList)
# Compression, and it is not a small thing. Nothing was compressing these
# pages: not this app, and not the host, which is a plain proxy in front
# of it. A task list of five hundred rows is three quarters of a megabyte
# of very repetitive HTML, and the same page gzipped is about twenty-seven
# kilobytes — nearly thirty times less to pull down a phone connection.
# Every table in here is the same tag repeated a few hundred times, which
# is the shape gzip is best at, so this helps most exactly where the page
# is heaviest.
#
# Below RememberTheList so that middleware still sees an uncompressed
# body, and above everything else so nothing has to think about it.
app.add_middleware(GZipMiddleware, minimum_size=600)
app.add_middleware(HeadAsGet)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=60 * 60 * 12,
    https_only=SERVERLESS,      # the cookie is HTTPS-only once deployed
    same_site="lax",
)
class CachedStatic(StaticFiles):
    """The stylesheet and the scripts, told to stay in the browser.

    Without a Cache-Control header a browser still re-asks for every one
    of these on every page — an If-None-Match round trip each, answered
    304 with no body but costing the latency all the same. Five files is
    five round trips before a page can finish drawing, on every click,
    for files that have not changed since the last deploy.

    A week, and the address carries a version stamp (see ASSET_V below),
    so a deploy changes the URL and the new file is fetched at once. The
    two together are what make a long cache safe: nothing is ever served
    stale, because nothing is ever asked for under its old name again.
    """

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp


app.mount("/static",
          CachedStatic(directory=str(BASE_DIR / "app" / "static")),
          name="static")



@app.exception_handler(RedirectToLogin)
async def _redirect_login(request: Request, exc: RedirectToLogin):
    return RedirectResponse("/login", status_code=303)


HEADINGS = {
    400: "That didn't work",
    403: "You don't have access to that",
    404: "Page not found",
    500: "Something went wrong",
}


@app.exception_handler(StarletteHTTPException)
async def _friendly_error(request: Request, exc: StarletteHTTPException):
    """Show people a readable page instead of a raw {"detail": ...} blob.

    A browser gets HTML; anything asking for JSON (the uploader, the live
    score refresh) still gets JSON, because those callers parse the message.
    """
    wants_json = "application/json" in (request.headers.get("accept") or "") \
        or request.url.path.startswith(("/api/", "/attach/")) \
        or "/attach/" in request.url.path
    if wants_json:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    ctx = {"user": None, "code": exc.status_code,
           "heading": HEADINGS.get(exc.status_code, "Something went wrong"),
           "detail": exc.detail or "No further detail."}

    # The page must be rendered while the database session is still open —
    # the sidebar reads user.branch, and a closed session cannot load it.
    try:
        uid = request.session.get("uid")
    except Exception:
        uid = None
    if not uid:
        return templates.TemplateResponse(request, "error.html", ctx,
                                          status_code=exc.status_code)
    try:
        with SessionLocal() as db:
            from .models import User
            ctx["user"] = db.get(User, uid)
            return templates.TemplateResponse(request, "error.html", ctx,
                                              status_code=exc.status_code)
    except Exception:
        ctx["user"] = None
        return templates.TemplateResponse(request, "error.html", ctx,
                                          status_code=exc.status_code)


def _what_broke(exc: BaseException) -> str:
    """One line saying what failed, safe to put on a page.

    The first line only, cut short, and with anything shaped like a
    connection string taken out — a database error can quote the address it
    was talking to, and that address carries a password.
    """
    first = (str(exc) or "").strip().splitlines()[0:1]
    said = re.sub(r"\S+://\S+", "[address removed]", first[0] if first else "")
    return f"{type(exc).__name__}: {said}"[:300]


@app.exception_handler(Exception)
async def _crash_page(request: Request, exc: Exception):
    """A crash that says what it was, instead of "Internal Server Error".

    Those three words on a white page told nobody anything: the reason was
    only in the server's log, which the people using this cannot open. So
    the reason is put on the page, one line, where it can be read out or
    screenshotted — and the full trace still goes to the log as before,
    because Starlette re-raises after this handler has answered.
    """
    import traceback
    traceback.print_exception(type(exc), exc, exc.__traceback__)
    detail = ("The software hit an error it did not expect. Before trying "
              "again, look at the page you came from: part of it may have "
              "been saved. Send this line to whoever looks after the software — "
              + _what_broke(exc)
              + f" — at {request.method} {request.url.path}")
    return await _friendly_error(
        request, StarletteHTTPException(status_code=500, detail=detail))


app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(tasks.router)
app.include_router(flows.router)
app.include_router(admin.router)
app.include_router(attachments.router)
app.include_router(bulk.router)
app.include_router(help_router.router)
app.include_router(setup_router.router)
app.include_router(followups_router.router)
app.include_router(reports_router.router)
app.include_router(detective_router.router)
app.include_router(cmd_router.router)
app.include_router(approvals_router.router)
app.include_router(initiatives_router.router)
app.include_router(todosync_router.router)
app.include_router(crmwatch_router.router)
app.include_router(fbwatch_router.router)
app.include_router(apikeys_router.router)
app.include_router(api_v1_router.router)
app.include_router(escalation_router.router)


@app.get("/m/{token}.png")
def public_image(token: str):
    """One published picture, to anybody holding its link.

    Public on purpose and by necessity: WhatsApp's provider fetches the
    picture from its own servers, with none of this office's cookies, so a
    page behind the login is a page it gets a sign-in form from instead of
    an image.

    What stands in for a login is the name. Thirty-two random hex
    characters, nothing else in the path — no task number, no person, no
    date — so there is nothing to guess at or count up. A token that is
    not ours, or has been swept, is a plain 404 that says no more than
    that: a different answer for "expired" than for "never existed" tells
    somebody probing that they got the first half right.
    """
    from .models import PublicImage

    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise HTTPException(404, "No such image.")
    with SessionLocal() as db:
        row = db.scalar(select(PublicImage).where(PublicImage.token == token))
        if row is None:
            raise HTTPException(404, "No such image.")
        return Response(
            content=row.data, media_type=row.kind or "image/png",
            headers={
                # Cached hard: the picture never changes, and the provider
                # may fetch it more than once. no-store on an image nobody
                # can guess buys nothing and costs a wake-up each time.
                "Cache-Control": "public, max-age=86400",
                "Content-Disposition": 'inline; filename="overdue.png"',
            })


@app.get("/healthz")
def healthz():
    from .services import storage
    return {
        "ok": True,
        "serverless": SERVERLESS,
        "database": "postgres" if not DATABASE_URL.startswith("sqlite") else "sqlite",
        "file_storage": storage.mode(),
    }


@app.get("/cron/sync-sheet")
def cron_sync_sheet(authorization: str | None = Header(default=None), key: str = ""):
    """Refresh the Google Sheet mirror. Called on a schedule."""
    if CRON_SECRET:
        supplied = (authorization or "").removeprefix("Bearer ").strip() or key
        if supplied != CRON_SECRET:
            raise HTTPException(401, "Bad or missing cron secret")

    from .services import sheets
    from .models import Organization
    if not sheets.enabled():
        return JSONResponse({"ok": False, "error": "Sheet not configured"})

    with SessionLocal() as db:
        org = db.scalar(select(Organization))
        if org is None:
            return JSONResponse({"ok": False, "error": "No organisation yet"})
        return JSONResponse(sheets.sync(db, org.id))


@app.get("/cron/spawn")
def cron_spawn(authorization: str | None = Header(default=None),
               key: str = ""):
    """Create today's Checklist tasks.

    Serverless has no always-on process, so this must be called once a day by
    a scheduler (Vercel Cron sends `Authorization: Bearer <CRON_SECRET>`).
    It is safe to call repeatedly — each rule fires at most once per day.
    """
    if CRON_SECRET:
        supplied = (authorization or "").removeprefix("Bearer ").strip() or key
        if supplied != CRON_SECRET:
            raise HTTPException(401, "Bad or missing cron secret")

    with SessionLocal() as db:
        created = recurring.run_spawn(db)
    return JSONResponse({"created": created})


@app.get("/cron/escalate")
def cron_escalate(authorization: str | None = Header(default=None),
                  key: str = ""):
    """Run the morning escalation check.

    Here for a host with no always-on process. On Render the background loop
    already does this, and calling both is safe: the check is keyed to the
    date it last ran and to a unique row per task and level, so neither of
    them can send the same escalation twice.
    """
    if CRON_SECRET:
        supplied = (authorization or "").removeprefix("Bearer ").strip() or key
        if supplied != CRON_SECRET:
            raise HTTPException(401, "Bad or missing cron secret")

    with SessionLocal() as db:
        result = escalation_svc.run_daily(db, site=os.getenv("SITE_URL", ""))
    if result is None:
        return JSONResponse({"ran": False,
                             "why": "Not owed yet today, or escalation is off."})
    result["day"] = str(result["day"])
    return JSONResponse(result)

"""The dashboard, its JSON endpoints and the Facebook connection."""
import asyncio
import base64
import binascii
import csv
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config, db, meta, scheduling
from .lease import Lease
from .scheduling import InputError

log = logging.getLogger("scheduler")
STATIC = Path(__file__).parent / "static"
LOCAL_HOSTS = {"localhost", "127.0.0.1"}
PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-forwarded-host", "x-forwarded-proto", "x-real-ip")
STATUSES = ("scheduled", "publishing", "published", "failed", "unknown", "missed", "cancelled")
REEL_SETTLE_SECONDS = 10 * 60  # a reel Meta hasn't begun to publish by then won't appear by itself
STATE_SECONDS = 15 * 60  # how long a started Facebook login stays valid

# uvicorn's access log would write the OAuth code from the callback address to the log.
logging.getLogger("uvicorn.access").disabled = True


class Problem(HTTPException):
    """An error whose text is written for the person using the dashboard."""

    def __init__(self, status: int, text: str, headers: dict | None = None):
        super().__init__(status, text, headers)


def _public_hosts() -> set[str]:
    hosts = {urlsplit(url).hostname for url in (config.REDIRECT_URI, config.PUBLIC_BASE_URL) if url}
    return {h for h in hosts if h}


def check_config() -> None:
    outside = sorted(_public_hosts() - LOCAL_HOSTS)
    if outside and not config.DASHBOARD_PASSWORD:
        raise RuntimeError(f"Set DASHBOARD_PASSWORD in .env first. The app is set up for {', '.join(outside)}, "
                           "so without a password anyone could post to your pages.")


try:
    check_config()  # here as well, because a problem found during startup is printed as a long technical error
except RuntimeError as problem:
    sys.exit(f"Page Scheduler can't start. {problem}")


@asynccontextmanager
async def lifespan(running: FastAPI):
    check_config()
    db.create()
    lease = running.state.lease = Lease()
    await asyncio.to_thread(lease.acquire)
    db.init()
    stop = threading.Event()
    workers = scheduling.start_workers(stop, lease)
    yield
    stop.set()
    until = time.monotonic() + 7  # Docker allows 10 seconds
    for worker in workers:
        worker.join(timeout=max(0, until - time.monotonic()))
    clean = not any(worker.is_alive() for worker in workers)
    if not clean:
        log.warning("Stopped while a post was being sent. It will be marked 'check page' at the next start.")
    lease.release(clean)


app = FastAPI(title="Page Scheduler", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---- who may talk to the dashboard -----------------------------------------

def _hostname(netloc: str) -> str:
    try:
        return urlsplit(f"//{netloc}").hostname or ""
    except ValueError:
        return ""


def _netloc(url: str) -> str:
    try:
        return urlsplit(url).netloc.lower()
    except ValueError:
        return ""


def _same_site(request: Request) -> bool:
    """False when another website is trying to use the dashboard through this browser."""
    origin = request.headers.get("origin")
    if origin is None:
        return request.headers.get("sec-fetch-site", "none") in ("same-origin", "none")
    ours = {request.headers["host"].lower(), _netloc(config.REDIRECT_URI), _netloc(config.PUBLIC_BASE_URL)}
    return _netloc(origin) in ours - {""}


def _password_ok(request: Request) -> bool:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        _, _, password = base64.b64decode(value, validate=True).partition(b":")
    except (binascii.Error, ValueError):
        return False
    return hmac.compare_digest(password, config.DASHBOARD_PASSWORD.encode())


def _refusal(request: Request) -> JSONResponse | None:
    if _hostname(request.headers.get("host", "")) not in LOCAL_HOSTS | _public_hosts():
        return _error(400, "This address is not allowed. Open the dashboard at http://localhost:8000")
    path = request.url.path
    if path == "/health" or path.startswith("/media/"):
        return None
    if not config.DASHBOARD_PASSWORD and any(name in request.headers for name in PROXY_HEADERS):
        return _error(403, "This request came through a proxy, so other people may be able to reach the dashboard. "
                           "Set DASHBOARD_PASSWORD in the .env file and restart the app.")
    if config.DASHBOARD_PASSWORD and not _password_ok(request):
        return _error(401, "Enter the dashboard password. Any username works.",
                      {"WWW-Authenticate": 'Basic realm="Page Scheduler", charset="UTF-8"'})
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_site(request):
        return _error(403, "This request came from another website, so it was refused.")
    return None


@app.middleware("http")
async def guard(request: Request, call_next):
    response = _refusal(request) or await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
    if not request.url.path.startswith("/media/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---- errors ----------------------------------------------------------------

def _error(status: int, text: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": text}, status, headers)


@app.exception_handler(StarletteHTTPException)
async def _http_error(_: Request, exc: StarletteHTTPException):
    text = exc.detail if isinstance(exc, Problem) else {
        404: "There is nothing at this address.", 405: "This address can't be used that way."}.get(
        exc.status_code, "The request could not be read. Reload the page and try again.")
    return _error(exc.status_code, text, exc.headers)


@app.exception_handler(InputError)
async def _input_error(_: Request, exc: InputError):
    return _error(400, str(exc))


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    # The default answer repeats what was sent, which could be a token.
    fields = sorted({str(e["loc"][-1]) for e in exc.errors() if e.get("loc")})
    return _error(422, f"Something is missing or not valid: {', '.join(fields)}")


@app.exception_handler(Exception)
async def _unexpected(_: Request, __: Exception):
    return _error(500, "Something went wrong inside the app. The details are in the app's log.")


# ---- pages of the app ------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/health")
def health():
    return {"ok": True}


@app.api_route("/media/{name}", methods=["GET", "HEAD"])
def media(name: str):
    # listdir, not a path lookup, so only an exact file name can match.
    if not config.PUBLIC_BASE_URL or name.startswith(".") or name not in os.listdir(config.MEDIA):
        raise Problem(404, "There is no such file.")
    return FileResponse(config.MEDIA / name)


# ---- dashboard data --------------------------------------------------------

JOB_QUERY = ("SELECT j.*, p.kind, p.caption, p.files, a.name page_name, a.ig_name, a.removed page_removed FROM jobs j "
             "JOIN posts p ON p.id=j.post_id JOIN accounts a ON a.page_id=j.page_id ")


def _job(row) -> dict:
    return {key: row[key] for key in ("id", "post_id", "page_id", "page_name", "ig_name", "platform", "due_at", "status",
                                      "error", "remote_id", "kind", "caption", "version")} | {
        "page_removed": bool(row["page_removed"]), "file_count": len(json.loads(row["files"]))}


@app.get("/api/status")
def status():
    with db.connect() as con:
        counts = dict(con.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
        upcoming = con.execute(JOB_QUERY + "WHERE j.status='scheduled' ORDER BY j.due_at, j.id LIMIT 1").fetchone()
    return {"configured": bool(config.APP_ID and config.APP_SECRET), "timezone": config.TZ.key,
            "sending": not app.state.lease.lost.is_set(), "counts": {s: counts.get(s, 0) for s in STATUSES}, "next": _job(upcoming) if upcoming else None}


@app.get("/api/pages")
def pages():
    start = datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    with db.connect() as con:
        accounts = con.execute("SELECT page_id,name,ig_id,ig_name,slots FROM accounts WHERE NOT removed ORDER BY name COLLATE NOCASE").fetchall()
        jobs = con.execute("SELECT page_id,due_at,status FROM jobs WHERE due_at>=? AND due_at<? AND status!='cancelled'",
                           (int(start.timestamp()), int(end.timestamp()))).fetchall()
    today: dict[str, list] = {}
    for job in jobs:
        at = datetime.fromtimestamp(job["due_at"], config.TZ).strftime("%H:%M")
        today.setdefault(job["page_id"], []).append({"time": at, "status": job["status"]})
    return [{"page_id": a["page_id"], "name": a["name"], "instagram": a["ig_name"], "has_instagram": bool(a["ig_id"]),
             "times": scheduling.parse_slots(a["slots"]), "today": today.get(a["page_id"], [])} for a in accounts]


class Times(BaseModel):
    times: str


@app.put("/api/pages/{page_id}/times")
def set_times(page_id: str, body: Times):
    times = scheduling.parse_slots(body.times)
    with db.connect() as con:
        if not con.execute("UPDATE accounts SET slots=? WHERE page_id=? AND NOT removed", (",".join(times), page_id)).rowcount:
            raise Problem(404, "This page is not connected.")
    return {"times": times}


@app.delete("/api/pages/{page_id}")
def remove_page(page_id: str):
    """Forgets the page and its token here. Nothing is deleted on Facebook, and the history stays."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM accounts WHERE page_id=? AND NOT removed", (page_id,)).fetchone():
            raise Problem(404, "This page is not connected.")
        if con.execute("SELECT 1 FROM jobs WHERE page_id=? AND status='publishing'", (page_id,)).fetchone():
            raise Problem(409, "A post for this page is being sent right now. Wait until it is done, then try again.")
        cancelled = con.execute("UPDATE jobs SET status='cancelled', updated_at=? WHERE page_id=? AND status='scheduled'",
                                (int(time.time()), page_id)).rowcount
        con.execute("UPDATE accounts SET removed=1, page_token='' WHERE page_id=?", (page_id,))
    return {"cancelled": cancelled}


# ---- posts and jobs --------------------------------------------------------

def _submission(kind: str, given: str) -> str:
    """The random ID the dashboard sends with a form. Empty means the caller doesn't use one."""
    if given and not re.fullmatch(r"[\w-]{8,64}", given):
        raise InputError("The form could not be read. Reload the page and try again")
    return given and f"{kind}:{given}"


@app.post("/api/posts")
def create_post(caption: str = Form(""), pages: list[str] = Form([]), platforms: list[str] = Form([]),
                when: str = Form(""), submission: str = Form(""), files: list[UploadFile] = File([])):
    submission = _submission("post", submission)
    with db.connect() as con:
        if first := db.first_result(con, submission):
            return first
    files = [f for f in files if f.filename]
    scheduling.kind_of([f.filename for f in files])  # refuse a wrong mix before copying anything
    due = scheduling.parse_when(when) if when.strip() else None
    stored: list[str] = []
    try:
        for upload in files:
            stored.append(scheduling.store_media(upload.file, upload.filename))
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            first = db.first_result(con, submission)  # the same form may have come in while we copied
            if not first:
                post_id = scheduling.create_post(con, page_ids=pages, platforms=platforms, caption=caption,
                                                 files=stored, when=due)
                rows = con.execute(JOB_QUERY + "WHERE j.post_id=? ORDER BY j.due_at, j.id", (post_id,)).fetchall()
                result = {"post_id": post_id, "jobs": [_job(row) for row in rows]}
                db.keep_result(con, submission, result)
    except Exception:
        scheduling.delete_media(stored)
        raise
    if first:
        scheduling.delete_media(stored)
    return first or result


@app.post("/api/import")
def import_csv(file: UploadFile = File(...), submission: str = Form("")):
    submission = _submission("import", submission)
    try:
        return {"posts": scheduling.import_csv(file.file.read().decode("utf-8-sig"), submission)}
    except UnicodeDecodeError:
        raise InputError("This file is not plain text in UTF-8. In Excel, save it as 'CSV UTF-8'") from None
    except csv.Error:
        raise InputError("This is not a readable CSV file") from None


@app.get("/api/jobs")
def list_jobs(status: str = "", page: int = 1, per_page: int = 20):
    """status: one or more statuses separated by commas. Empty means all."""
    wanted = [s for s in re.split(r"[,\s]+", status) if s] or list(STATUSES)
    if set(wanted) - set(STATUSES):
        raise InputError(f"Use these statuses: {', '.join(STATUSES)}")
    per_page = min(max(per_page, 1), 100)
    where = f"WHERE j.status IN ({','.join('?' * len(wanted))}) "
    order = "ASC" if set(wanted) <= {"scheduled", "publishing"} else "DESC"  # soonest first, or latest first
    with db.connect() as con:
        total = con.execute(f"SELECT COUNT(*) FROM jobs j {where}", wanted).fetchone()[0]
        last = max(1, -(-total // per_page))
        page = min(max(page, 1), last)
        rows = con.execute(f"{JOB_QUERY}{where}ORDER BY j.due_at {order}, j.id {order} LIMIT ? OFFSET ?",
                           (*wanted, per_page, (page - 1) * per_page)).fetchall()
    return {"jobs": [_job(r) for r in rows], "total": total, "page": page, "pages": last}


def _get_job(con, job_id: int):
    con.execute("BEGIN IMMEDIATE")  # the worker can't pick up the job between our check and our change
    row = con.execute("SELECT j.*, a.slots, a.name, a.page_token, a.removed page_removed FROM jobs j JOIN accounts a ON a.page_id=j.page_id WHERE j.id=?",
                      (job_id,)).fetchone()
    if not row:
        raise Problem(404, "This post is no longer in the list.")
    return row


def _schedule(con, job, due: int) -> dict:
    con.execute("UPDATE jobs SET status='scheduled', due_at=?, error=NULL, updated_at=? WHERE id=?",
                (due, int(time.time()), job["id"]))
    return {"id": job["id"], "status": "scheduled", "due_at": due}


@app.post("/api/jobs/{job_id}/cancel")
def cancel(job_id: int):
    with db.connect() as con:
        job = _get_job(con, job_id)
        if job["status"] != "scheduled":
            raise Problem(409, "Only a scheduled post can be cancelled. This one has already moved on.")
        con.execute("UPDATE jobs SET status='cancelled', updated_at=? WHERE id=?", (int(time.time()), job_id))
    return {"id": job_id, "status": "cancelled"}


class Reschedule(BaseModel):
    when: str = ""  # empty = next free slot


@app.post("/api/jobs/{job_id}/reschedule")
def reschedule(job_id: int, body: Reschedule):
    due = scheduling.parse_when(body.when) if body.when.strip() else None
    with db.connect() as con:
        job = _get_job(con, job_id)
        if job["status"] != "scheduled":
            raise Problem(409, "Only a scheduled post can be moved. This one has already moved on.")
        return _schedule(con, job, due or scheduling.next_free_slot(con, job))


class Retry(BaseModel):
    when: str = ""  # empty = now
    checked_page: bool = False
    version: int | None = None  # the job's version on the screen where the person decided


def _ask_about_reel(job) -> str:
    """Post ID if a reel with an unclear result turns out to be live. Raises Problem while it may still appear."""
    try:
        state, post_id = meta.reel_state(job["video_id"], job["page_token"])
    except meta.MetaError as exc:
        if exc.code == 100:  # Meta doesn't know this video (any more)
            return ""
        raise Problem(502, f"Meta could not say if this reel is live, so it was not sent again. {exc}") from None
    if state == "published":
        return post_id
    if state == "processing" or (state == "waiting" and time.time() - job["updated_at"] < REEL_SETTLE_SECONDS):
        raise Problem(409, "Facebook is still working on this reel and it may still appear, so it was not sent again. "
                           "Try again in ten minutes.")
    return ""


@app.post("/api/jobs/{job_id}/retry")
def retry(job_id: int, body: Retry):
    due = scheduling.parse_when(body.when) if body.when.strip() else int(time.time())
    with db.connect() as con:
        before = _get_job(con, job_id)
    if body.version is not None and body.version != before["version"]:
        raise Problem(409, "This post has changed since you opened this window. Close it and look at the status again.")
    if before["page_removed"]:
        raise Problem(409, "This page was removed. Connect it again first.")
    unclear_reel = before["status"] == "unknown" and before["video_id"]
    live = _ask_about_reel(before) if unclear_reel else ""  # asks Meta, so not inside a transaction
    with db.connect() as con:
        job = _get_job(con, job_id)
        if job["version"] != before["version"]:
            raise Problem(409, "This post has just changed. Look at its status again.")
        if live:
            con.execute("UPDATE jobs SET status='published', remote_id=?, error=NULL, updated_at=? WHERE id=?",
                        (live, int(time.time()), job_id))
            return {"id": job_id, "status": "published", "due_at": job["due_at"]}
        if job["status"] not in ("failed", "missed", "unknown"):
            raise Problem(409, "Only a failed, missed or uncertain post can be sent again.")
        if job["status"] == "unknown" and not body.checked_page:
            raise Problem(409, "This post may already be live. Look at the page first, then confirm that it isn't there.")
        return _schedule(con, job, due)


# ---- connecting to Facebook ------------------------------------------------

_notice: dict = {}  # result of the last login, shown once after the redirect


def _back(kind: str, text: str) -> RedirectResponse:
    _notice.update(kind=kind, text=text)
    return RedirectResponse("/?notice=1", 303)


@app.get("/api/notice")
def notice():
    shown = dict(_notice)
    _notice.clear()
    return shown


def _need_app() -> None:
    if not (config.APP_ID and config.APP_SECRET):
        raise InputError("Add META_APP_ID and META_APP_SECRET to the .env file and restart the app. "
                         "docs/META-SETUP.md shows where to find them")


def _connect(token: str) -> str:
    """Save every page this short-lived user token can reach. Returns a sentence about the result."""
    try:
        found = meta.list_pages(meta.long_lived(token))
    except KeyError:
        raise meta.MetaError("Meta sent an answer without the expected details") from None
    if not found:
        raise InputError("Facebook returned no pages. Connect again and tick your pages in the Facebook window. "
                         "You also need full access to the page")
    now = int(time.time())
    with db.connect() as con:
        for page in found:
            con.execute(
                "INSERT INTO accounts(page_id,name,page_token,ig_id,ig_name,connected_at) "
                "VALUES (:page_id,:name,:page_token,:ig_id,:ig_name,:now) ON CONFLICT(page_id) DO UPDATE SET "
                "name=excluded.name, page_token=excluded.page_token, ig_id=excluded.ig_id, ig_name=excluded.ig_name, "
                "connected_at=excluded.connected_at, removed=0", page | {"now": now})
    linked = sum(1 for page in found if page["ig_id"])
    return f"Connected {len(found)} {'page' if len(found) == 1 else 'pages'}, {linked} with Instagram."


@app.get("/auth/start")
def auth_start():
    try:
        _need_app()
    except InputError as exc:
        return _back("error", str(exc))
    state = secrets.token_urlsafe(32)
    with db.connect() as con:
        db.kv_set(con, "oauth_state", f"{state} {int(time.time()) + STATE_SECONDS}")
    return RedirectResponse(meta.login_url(state), 303)


@app.get("/auth/callback")
def auth_callback(state: str = "", code: str = "", error: str = ""):
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        saved, _, expires = db.kv_get(con, "oauth_state").partition(" ")
        known = bool(saved) and hmac.compare_digest(saved.encode(), state.encode())
        if known:
            con.execute("DELETE FROM kv WHERE key='oauth_state'")  # works once
    if not known or int(expires) < time.time():
        return _back("error", "This Facebook login is too old or was not started here. Press Connect again.")
    if error or not code:
        return _back("error", "The Facebook login was cancelled or refused. Nothing changed.")
    try:
        return _back("ok", _connect(meta.token_from_code(code)))
    except KeyError:
        return _back("error", "Meta sent an answer without the expected details. Press Connect again.")
    except (meta.MetaError, InputError) as exc:
        return _back("error", f"Facebook could not be connected. {exc}")


class Token(BaseModel):
    token: str


@app.post("/auth/token")
def auth_token(body: Token):
    _need_app()
    token = body.token.strip()
    if not token:
        raise InputError("Paste the token first")
    try:
        return {"message": _connect(token)}
    except meta.MetaError as exc:
        raise InputError(f"Meta did not accept this token. {exc}") from None

"""Creating posts, finding free slots and sending what is due."""
import csv
import io
import json
import logging
import re
import shutil
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageOps

from . import config, db, meta

log = logging.getLogger("scheduler")
IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
VIDEOS = {".mp4", ".mov"}
PLATFORMS = ("facebook", "instagram")
SENDERS = 4  # posts sent at the same time, never two for one page


class InputError(ValueError):
    pass


def parse_slots(text: str) -> list[str]:
    slots = set()
    for part in re.split(r"[,\s]+", text.strip()):
        if not part:
            continue
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", part)
        if not match:
            raise InputError(f"'{part}' is not a time. Use 24-hour times like 09:00, 18:30")
        slots.add(f"{int(match[1]):02d}:{match[2]}")
    return sorted(slots)


def parse_when(text: str) -> int:
    try:
        when = datetime.fromisoformat(text.strip())
    except ValueError:
        raise InputError(f"'{text}' is not a date. Use a date and time like 2035-01-15 18:00") from None
    try:
        date.fromisoformat(text.strip())
    except ValueError:
        pass  # good, there is more than a date
    else:
        raise InputError(f"'{text}' has no time. Use a date and time like 2035-01-15 18:00")
    if when.tzinfo is None:
        when = when.replace(tzinfo=config.TZ)
    if when.timestamp() < time.time() - 60:
        raise InputError(f"{text} is in the past")
    return int(when.timestamp())


def next_free_slot(con, account) -> int:
    slots = parse_slots(account["slots"])
    if not slots:
        raise InputError(f"{account['name']} has no daily times yet. Set them, or pick a date")
    taken = {r["due_at"] for r in con.execute(
        "SELECT due_at FROM jobs WHERE page_id=? AND status!='cancelled'", (account["page_id"],))}
    now = datetime.now(config.TZ)
    for day in range(730):
        date = (now + timedelta(days=day)).date()
        for slot in slots:
            hour, minute = map(int, slot.split(":"))
            due = int(datetime(date.year, date.month, date.day, hour, minute, tzinfo=config.TZ).timestamp())
            if due > time.time() and due not in taken:
                return due
    raise InputError(f"{account['name']} has no free slot in the next two years")


def store_media(source, name: str) -> str:
    """Copy one file into the media folder. Images become JPEG, the only format Instagram takes."""
    suffix = Path(name).suffix.lower()
    if suffix in VIDEOS:
        target = config.MEDIA / f"{uuid.uuid4().hex}{suffix}"
        try:
            with target.open("wb") as out:
                shutil.copyfileobj(source, out)
        except OSError:  # for example a full disk
            target.unlink(missing_ok=True)
            raise
    elif suffix in IMAGES:
        target = config.MEDIA / f"{uuid.uuid4().hex}.jpg"
        try:
            with Image.open(source) as image:
                # Keep the colour profile of phone photos. Grey and CMYK profiles don't fit an RGB file.
                profile = image.info.get("icc_profile") if image.mode in ("RGB", "RGBA", "P") else None
                if image.mode.startswith("I;16"):  # convert() alone would turn 16-bit images white
                    image = image.convert("I").point(lambda value: value * (1 / 256)).convert("L")
                image = ImageOps.exif_transpose(image).convert("RGBA")
                flat = Image.new("RGB", image.size, "white")
                flat.paste(image, mask=image.getchannel("A"))
                flat.thumbnail((4096, 4096))
                for quality in (95, 85, 70):  # Instagram takes at most 8 MB
                    flat.save(target, "JPEG", quality=quality, icc_profile=profile)
                    if target.stat().st_size <= 8_000_000:
                        break
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):  # Pillow raises all of these
            target.unlink(missing_ok=True)
            raise InputError(f"{name} is not a readable image") from None
    else:
        raise InputError(f"{name}: use jpg, png, webp, mp4 or mov")
    return target.name


def kind_of(names: list[str]) -> str:
    videos = [n for n in names if Path(n).suffix.lower() in VIDEOS]
    if not names:
        return "text"
    if videos and len(names) > 1:
        raise InputError("A reel is one video on its own")
    if len(names) > 10:
        raise InputError("Use at most 10 images in one post")
    return "reel" if videos else "image"


def create_post(con, *, page_ids: list[str], platforms: list[str], caption: str, files: list[str], when: int | None) -> int:
    kind = kind_of(files)
    caption = caption.replace("\r\n", "\n").replace("\r", "\n").strip()  # browsers send two characters per line break
    if kind == "text" and not caption:
        raise InputError("Write some text or add a file")
    if not page_ids:
        raise InputError("Pick at least one page")
    if not platforms or set(platforms) - set(PLATFORMS):
        raise InputError("Pick Facebook, Instagram or both")
    if kind == "text" and "instagram" in platforms:
        raise InputError("Instagram has no text-only posts. Add an image, or pick only Facebook")
    if "instagram" in platforms and len(caption) > 2200:
        raise InputError("Instagram captions can have at most 2200 characters")
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")  # nobody else can take the same free slot
    targets = []  # check every page before writing anything
    for page_id in dict.fromkeys(page_ids):
        account = con.execute("SELECT * FROM accounts WHERE page_id=? AND NOT removed", (page_id,)).fetchone()
        if not account:
            raise InputError(f"Page {page_id} is not connected")
        if "instagram" in platforms and not account["ig_id"]:
            raise InputError(f"{account['name']} has no linked Instagram account")
        targets.append((account, when or next_free_slot(con, account)))
    now = int(time.time())
    post_id = con.execute("INSERT INTO posts(kind,caption,files,created_at) VALUES (?,?,?,?)",
                          (kind, caption, json.dumps(files), now)).lastrowid
    for account, due in targets:
        for platform in dict.fromkeys(platforms):
            con.execute("INSERT INTO jobs(post_id,page_id,platform,ig_id,due_at,updated_at) VALUES (?,?,?,?,?,?)",
                        (post_id, account["page_id"], platform, account["ig_id"], due, now))
    return post_id


def import_csv(text: str, submission: str = "") -> int:
    """All rows or none, so a typo in row 40 never leaves half a file scheduled.

    The same submission ID a second time imports nothing and returns the first count.
    """
    with db.connect() as con:
        if (count := db.first_result(con, submission)) is not None:
            return count
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), strict=True)
    try:
        rows = list(reader)
    except csv.Error as exc:
        raise InputError(f"The CSV can't be read near line {reader.line_num}: {exc}") from None
    if not rows:
        raise InputError("The CSV has no rows")
    if len(reader.fieldnames) != len(set(reader.fieldnames)):
        raise InputError("The CSV has two columns with the same name")
    missing = {"when", "pages", "platforms", "caption", "files"} - set(rows[0])
    if missing:
        raise InputError(f"The CSV is missing these columns: {', '.join(sorted(missing))}")
    stored: list[str] = []
    number = 0
    try:
        with db.connect() as con:
            accounts = con.execute("SELECT page_id,name FROM accounts WHERE NOT removed").fetchall()
        # Copy all files first. Copying big videos inside the transaction would lock out the worker.
        posts = []
        for number, row in enumerate(rows, start=2):
            posts.append(_read_row(accounts, row, stored))
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            count = db.first_result(con, submission)  # the same form may have come in while we copied
            if count is None:
                for number, post in enumerate(posts, start=2):
                    create_post(con, **post)
                db.keep_result(con, submission, len(rows))
        if count is not None:
            delete_media(stored)
            return count
    except InputError as exc:
        delete_media(stored)
        raise InputError(f"Row {number}: {exc}") from None
    except Exception:
        delete_media(stored)
        raise
    return len(rows)


def delete_media(names: list[str]) -> None:
    for name in names:
        (config.MEDIA / name).unlink(missing_ok=True)


def _read_row(accounts, row: dict, stored: list[str]) -> dict:
    def cell(name: str) -> str:
        return (row.get(name) or "").strip()

    if None in row:  # DictReader puts extra cells here
        raise InputError('there are more cells than columns. Put "quotes" around a caption that has a comma')
    if cell("pages").lower() == "all":
        page_ids = [a["page_id"] for a in accounts]
    else:
        page_ids = []
        for wanted in filter(None, (p.strip() for p in cell("pages").split("|"))):
            hits = [a["page_id"] for a in accounts if wanted.lower() in (a["page_id"], a["name"].lower())]
            if len(hits) != 1:
                raise InputError(f"page '{wanted}' " + ("matches more than one page, use its ID" if hits else "is not connected"))
            page_ids += hits
    files = []
    for name in filter(None, (f.strip() for f in cell("files").split("|"))):
        path = config.INBOX / name
        if Path(name).name != name or not path.is_file():
            raise InputError(f"file '{name}' is not in the inbox folder")
        with path.open("rb") as fh:
            files.append(store_media(fh, name))
        stored.append(files[-1])
    return {"page_ids": page_ids, "platforms": [p for p in re.split(r"[+|\s]+", cell("platforms").lower()) if p],
            "caption": cell("caption"), "files": files, "when": parse_when(cell("when")) if cell("when") else None}


def _finish(job_id: int, status: str, *, remote_id: str | None = None, error: str | None = None) -> None:
    for tries_left in range(29, -1, -1):  # the post may be out, so try hard to write that down
        try:
            with db.connect() as con:
                con.execute("UPDATE jobs SET status=?, remote_id=?, error=?, updated_at=? WHERE id=?",
                            (status, remote_id, error, int(time.time()), job_id))
            return
        except sqlite3.OperationalError:  # locked or disk full
            if not tries_left:
                raise
            threading.Event().wait(1)


def _claim(lease):
    """Take the next due job, or None. Everything that decides about sending is checked here, in one step."""
    now = int(time.time())
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if lease and not lease.held(con):
            return None
        con.execute("UPDATE jobs SET status='missed', error=?, updated_at=? WHERE status='scheduled' AND due_at<?",
                    ("Not sent, it was already too late. The app was off or busy with other posts",
                     now, now - config.MAX_LATE_SECONDS))
        job = con.execute(
            "SELECT j.*, p.kind, p.caption, p.files, a.page_token, a.ig_id page_ig_id, a.name FROM jobs j "
            "JOIN posts p ON p.id=j.post_id JOIN accounts a ON a.page_id=j.page_id "
            "WHERE j.status='scheduled' AND j.due_at<=? AND NOT EXISTS "  # one at a time for each page
            "(SELECT 1 FROM jobs b WHERE b.page_id=j.page_id AND b.status='publishing') "
            "ORDER BY j.due_at, j.id LIMIT 1", (now,)).fetchone()
        if job:
            con.execute("UPDATE jobs SET status='publishing', error=NULL, video_id=NULL, updated_at=? WHERE id=?",
                        (now, job["id"]))
        return job


def _send(job) -> str:
    files = [config.MEDIA / name for name in json.loads(job["files"])]

    def remember_video(video_id: str) -> None:
        with db.connect() as con:
            con.execute("UPDATE jobs SET video_id=? WHERE id=?", (video_id, job["id"]))

    if job["platform"] == "facebook":
        return meta.facebook(job["page_id"], job["page_token"], job["kind"], job["caption"], files,
                             started=remember_video)
    if job["ig_id"] != job["page_ig_id"]:
        raise meta.MetaError("The page is now linked to another Instagram account. Add this post again")
    return meta.instagram(job["ig_id"], job["page_id"], job["page_token"], job["kind"], job["caption"], files)


def run_due(stop: threading.Event | None = None, lease=None) -> int:
    """Send what is due, one after another, until nothing is left. Returns how many jobs were picked up."""
    done = 0
    while not (stop and stop.is_set()) and (job := _claim(lease)):
        done += 1
        try:
            remote = _send(job)
        except meta.MetaError as exc:
            _finish(job["id"], "failed", error=str(exc))
        except FileNotFoundError:
            _finish(job["id"], "failed", error="The media file is gone")
        except Exception as exc:  # includes UncertainError
            text = str(exc) if isinstance(exc, meta.UncertainError) else f"Unexpected error ({type(exc).__name__})"
            _finish(job["id"], "unknown", error=f"{text}. Check the page before retrying.")
        else:
            _finish(job["id"], "published", remote_id=remote)
        log.info("job %s on %s (%s) finished", job["id"], job["name"], job["platform"])
    return done


def start_workers(stop: threading.Event, lease) -> list[threading.Thread]:
    """A few threads, so one slow reel doesn't hold up the other pages."""
    def loop():
        while not stop.is_set() and not lease.lost.is_set():
            try:
                run_due(stop, lease)
            except Exception:
                log.exception("scheduler loop problem, trying again")
            stop.wait(10)

    threads = [threading.Thread(target=loop, daemon=True, name=f"sender-{n}") for n in range(1, SENDERS + 1)]
    for thread in threads:
        thread.start()
    return threads

import json
import os
import sqlite3
import time
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  page_id TEXT PRIMARY KEY, name TEXT NOT NULL, page_token TEXT NOT NULL,
  ig_id TEXT, ig_name TEXT, slots TEXT NOT NULL DEFAULT '', connected_at INTEGER NOT NULL,
  removed INTEGER NOT NULL DEFAULT 0  -- kept for the history, without a token
);
CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, caption TEXT NOT NULL,
  files TEXT NOT NULL, created_at INTEGER NOT NULL
);
-- One row per page and platform, so Facebook can succeed while Instagram fails.
-- status: scheduled, publishing, published, failed, unknown, missed, cancelled
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL REFERENCES posts(id),
  page_id TEXT NOT NULL REFERENCES accounts(page_id), platform TEXT NOT NULL,
  ig_id TEXT,  -- the Instagram account chosen when the post was made
  due_at INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'scheduled',
  video_id TEXT,  -- a Facebook reel that was started, so we can ask Meta about it later
  remote_id TEXT, error TEXT, updated_at INTEGER NOT NULL,
  version INTEGER NOT NULL DEFAULT 0,  -- goes up with every change, see the trigger
  UNIQUE(post_id, page_id, platform)
);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, due_at);
-- The running copy of the app, see lease.py
CREATE TABLE IF NOT EXISTS lease (
  id INTEGER PRIMARY KEY CHECK (id=1), owner TEXT NOT NULL, beat INTEGER NOT NULL, beat_at REAL NOT NULL
);
-- What the app answered to a form, so sending the same form twice makes one post
CREATE TABLE IF NOT EXISTS submissions (id TEXT PRIMARY KEY, result TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
# Columns that the first release didn't have
ADDED = (("accounts", "removed", "INTEGER NOT NULL DEFAULT 0"), ("jobs", "version", "INTEGER NOT NULL DEFAULT 0"))
TRIGGER = """
CREATE TRIGGER IF NOT EXISTS jobs_version
AFTER UPDATE OF due_at, status, video_id, remote_id, error, updated_at ON jobs
BEGIN UPDATE jobs SET version=version+1 WHERE id=NEW.id; END
"""
SUBMISSION_DAYS = 30


def create() -> None:
    for folder in (config.DATA, config.MEDIA, config.INBOX):
        folder.mkdir(parents=True, exist_ok=True)
    with connect() as con:
        con.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        for table, column, kind in ADDED:
            if column not in {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        con.execute(TRIGGER)
    os.chmod(config.DB_PATH, 0o600)  # holds page tokens


def init() -> None:
    """Only for the copy that holds the lease, because it touches posts that are being sent."""
    create()
    with connect() as con:
        # A job left in "publishing" means we stopped mid-post. It may be live already,
        # so a person has to look before it is sent again.
        con.execute(
            "UPDATE jobs SET status='unknown', error=?, updated_at=? WHERE status='publishing'",
            ("The app stopped while posting. Check the page before retrying.", int(time.time())),
        )


@contextmanager
def connect():
    con = sqlite3.connect(config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA secure_delete=ON")  # a removed token is overwritten, not just unlinked
    try:
        with con:
            yield con
    finally:
        con.close()


def first_result(con, submission: str):
    """The answer this form already got, or None."""
    row = con.execute("SELECT result FROM submissions WHERE id=?", (submission,)).fetchone() if submission else None
    return json.loads(row["result"]) if row else None


def keep_result(con, submission: str, result) -> None:
    """Call this in the same transaction as the change itself."""
    if submission:
        now = int(time.time())
        con.execute("DELETE FROM submissions WHERE created_at<?", (now - SUBMISSION_DAYS * 86400,))
        con.execute("INSERT INTO submissions VALUES (?,?,?)", (submission, json.dumps(result), now))


def kv_set(con, key: str, value: str) -> None:
    con.execute("INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def kv_get(con, key: str) -> str:
    row = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else ""

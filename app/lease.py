"""Only one running copy of the app may post from a data folder.

Two copies would post twice. A file lock is not visible between Docker on a Mac and the Mac
itself, so the running copy keeps a row in the database alive instead.
"""
import logging
import sqlite3
import threading
import time
import uuid

from . import db

log = logging.getLogger("scheduler")
BEAT_SECONDS = 3
LEASE_SECONDS = 30


class Lease:
    def __init__(self):
        self.owner = uuid.uuid4().hex
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._keep, daemon=True, name="lease")

    def acquire(self) -> None:
        """Take the lease and keep it alive. Raises RuntimeError if another copy is running.

        We watch the other copy's heartbeat instead of trusting its clock. If it moves, that copy
        is alive. If it stays still until the lease has run out, that copy crashed.
        """
        first, patience, begun = None, 0.0, time.monotonic()
        while True:
            with db.connect() as con:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("SELECT owner, beat, beat_at FROM lease").fetchone()
                seen = (row["owner"], row["beat"]) if row else None
                if first is None and row:
                    first = seen
                    left = LEASE_SECONDS - max(0, time.time() - row["beat_at"])
                    patience = max(left, 2.5 * BEAT_SECONDS)  # always long enough to notice a living copy
                    log.warning("Another copy used this data folder. Waiting up to %d seconds to see if it is "
                                "still running.", patience + 1)
                if not row or (seen == first and time.monotonic() - begun >= patience):
                    con.execute("INSERT OR REPLACE INTO lease(id, owner, beat, beat_at) VALUES (1, ?, 0, ?)",
                                (self.owner, time.time()))
                    break
            if seen != first:
                raise RuntimeError("Page Scheduler is already running with this data folder. Stop the other copy "
                                   "first, for example with 'docker compose down' or by closing its window.")
            time.sleep(0.5)
        self._thread.start()

    def held(self, con) -> bool:
        if con.execute("SELECT 1 FROM lease WHERE owner=?", (self.owner,)).fetchone():
            return True
        if not self.lost.is_set():
            self.lost.set()
            log.error("Another copy of the app took over this data folder. This copy no longer posts. "
                      "Close one of them, then restart the other.")
        return False

    def _keep(self) -> None:
        while not self._stop.wait(BEAT_SECONDS):
            try:
                with db.connect() as con:
                    if not con.execute("UPDATE lease SET beat=beat+1, beat_at=? WHERE owner=?",
                                       (time.time(), self.owner)).rowcount:
                        self.held(con)
                        return
            except sqlite3.Error as exc:
                log.warning("Could not renew the lease, trying again (%s)", type(exc).__name__)

    def release(self, clean: bool = True) -> None:
        """After an unclean stop the lease stays, so the next start waits until it has run out."""
        self._stop.set()
        self._thread.join(timeout=2)
        if clean:
            with db.connect() as con:
                con.execute("DELETE FROM lease WHERE owner=?", (self.owner,))

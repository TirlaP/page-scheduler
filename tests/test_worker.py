import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event, local

from app import config, db, meta, scheduling


TOKEN = "TESTTOKEN-page-1-not-a-real-token-000000"


def expect_text(fake_meta, caption, *, during=None, remote_id="fb-post"):
    fake_meta.expect_graph("POST", "101/feed", TOKEN, fields={"message": caption},
                           body={"id": remote_id}, during=during)


def test_run_due_routes_each_page_and_instagram_to_its_own_token(fake_meta, add_account, make_job, get_job):
    page_1 = add_account()
    page_2 = add_account("102", name="Another Page", token="TESTTOKEN-page-2-not-a-real-token-000000", ig_id="202")
    (config.MEDIA / "one.jpg").write_bytes(b"shared image")
    expected = {}

    for page, ig, token in (
        (page_2, "202", "TESTTOKEN-page-2-not-a-real-token-000000"),
        (page_1, "201", TOKEN),
    ):
        fb_caption = f"Facebook for page {page}"
        ig_caption = f"Instagram for page {page}"
        expected[make_job(page, caption=fb_caption)] = f"fb-{page}"
        expected[make_job(page, platform="instagram", caption=ig_caption, files=["one.jpg"])] = f"ig-{ig}"
        hidden_id = f"photo-{page}"
        container = f"container-{ig}"
        image_url = f"https://images.example.test/{page}.jpg"
        fake_meta.expect_graph("POST", f"{page}/feed", token, fields={"message": fb_caption},
                               body={"id": f"fb-{page}"})
        fake_meta.expect_graph("POST", f"{page}/photos", token, fields={"published": "false"},
                               uploads={"source": b"shared image"}, body={"id": hidden_id})
        fake_meta.expect_graph("GET", hidden_id, token, fields={"fields": "images"},
                               body={"images": [{"width": 1000, "source": image_url}]})
        fake_meta.expect_graph("POST", f"{ig}/media", token,
                               fields={"image_url": image_url, "caption": ig_caption}, body={"id": container})
        fake_meta.expect_graph("GET", container, token, fields={"fields": "status_code,status"},
                               body={"status_code": "FINISHED"})
        fake_meta.expect_graph("POST", f"{ig}/media_publish", token, fields={"creation_id": container},
                               body={"id": f"ig-{ig}"})

    assert scheduling.run_due() == 4
    for job_id, remote_id in expected.items():
        job = get_job(job_id)
        assert (job["status"], job["remote_id"], job["error"]) == ("published", remote_id, None)
    assert scheduling.run_due() == 0


def test_two_workers_claim_one_job(fake_meta, add_account, make_job, get_job, monkeypatch):
    job_id = make_job(add_account(), caption="One delivery")
    expect_text(fake_meta, "One delivery")
    both_scanned = Barrier(2, timeout=10)
    worker = local()
    connect = db.connect

    @contextmanager
    def synchronized_scan():
        with connect() as con:
            yield con
        if not worker.scanned:
            # Release the scan transaction before racing the two independent writers.
            worker.scanned = True
            both_scanned.wait()

    def run_worker():
        worker.scanned = False
        return scheduling.run_due()

    with monkeypatch.context() as race:
        race.setattr(db, "connect", synchronized_scan)
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(run_worker)
            two = pool.submit(run_worker)
            assert sorted([one.result(timeout=15), two.result(timeout=15)]) == [0, 1]

    assert len(fake_meta.calls) == 1
    assert get_job(job_id)["status"] == "published"


def test_second_worker_does_not_send_while_first_is_in_meta(fake_meta, add_account, make_job, get_job):
    job_id = make_job(add_account(), caption="In flight")
    inside_meta = Event()
    release_meta = Event()

    def hold_request():
        inside_meta.set()
        assert release_meta.wait(timeout=10), "First worker was never released"

    expect_text(fake_meta, "In flight", during=hold_request)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(scheduling.run_due)
        try:
            assert inside_meta.wait(timeout=10), "First worker never called Meta"
            assert get_job(job_id)["status"] == "publishing"
            assert scheduling.run_due() == 0
            assert len(fake_meta.calls) == 1
        finally:
            release_meta.set()
        assert first.result(timeout=15) == 1

    assert get_job(job_id)["status"] == "published"


def test_restart_marks_only_interrupted_jobs_unknown(add_account, make_job, get_job, clock):
    page_id = add_account()
    interrupted = make_job(page_id, status="publishing")
    untouched = {
        make_job(page_id, status=status, due_at=clock.time() + 60 if status == "scheduled" else clock.time())
        for status in ("scheduled", "published", "failed", "unknown", "missed", "cancelled")
    }
    before = {job_id: get_job(job_id) for job_id in untouched}

    db.init()

    recovered = get_job(interrupted)
    assert recovered["status"] == "unknown"
    assert "Check the page before retrying" in recovered["error"]
    assert {job_id: get_job(job_id) for job_id in untouched} == before
    assert scheduling.run_due() == 0


def test_late_boundary_and_cancelled_jobs(fake_meta, add_account, make_job, get_job, clock):
    page_id = add_account()
    cutoff = clock.time() - 3600
    missed = make_job(page_id, due_at=cutoff - 1, caption="One second too late")
    boundary = make_job(page_id, due_at=cutoff, caption="Exactly one hour late")
    cancelled = make_job(page_id, due_at=cutoff - 1, status="cancelled", caption="Never send")
    future = make_job(page_id, due_at=clock.time() + 1, caption="Not due yet")
    expect_text(fake_meta, "Exactly one hour late")

    assert scheduling.run_due() == 1
    assert get_job(missed)["status"] == "missed"
    assert get_job(boundary)["status"] == "published"
    assert get_job(cancelled)["status"] == "cancelled"
    assert get_job(future)["status"] == "scheduled"


def test_job_aged_past_late_limit_while_first_job_sends(fake_meta, add_account, make_job, get_job, clock):
    page_id = add_account()
    first = make_job(page_id, caption="Slow API call")
    second = make_job(page_id, caption="Too late by its turn")
    expect_text(fake_meta, "Slow API call", during=lambda: clock.advance(3 * 3600))

    assert scheduling.run_due() == 1
    assert get_job(first)["status"] == "published"
    assert get_job(second)["status"] == "missed"


def test_job_rescheduled_while_first_job_sends(fake_meta, add_account, make_job, get_job, clock):
    page_id = add_account()
    first = make_job(page_id, caption="Send first")
    second = make_job(page_id, caption="Send when rescheduled")
    rescheduled = clock.time() + 600

    def postpone():
        with db.connect() as con:
            con.execute("UPDATE jobs SET due_at=? WHERE id=?", (rescheduled, second))

    expect_text(fake_meta, "Send first", during=postpone)

    assert scheduling.run_due() == 1
    assert get_job(first)["status"] == "published"
    job = get_job(second)
    assert (job["status"], job["due_at"]) == ("scheduled", rescheduled)

    clock.advance(600)
    expect_text(fake_meta, "Send when rescheduled", remote_id="rescheduled-post")
    assert scheduling.run_due() == 1
    assert get_job(second)["remote_id"] == "rescheduled-post"


def test_job_cancelled_while_first_job_sends(fake_meta, add_account, make_job, get_job):
    page_id = add_account()
    first = make_job(page_id, caption="Send first")
    second = make_job(page_id, caption="Cancelled during first send")

    def cancel():
        with db.connect() as con:
            con.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (second,))

    expect_text(fake_meta, "Send first", during=cancel)

    assert scheduling.run_due() == 1
    assert get_job(first)["status"] == "published"
    assert get_job(second)["status"] == "cancelled"
    assert scheduling.run_due() == 0


def test_job_due_during_a_long_run_is_not_blamed_on_the_app_being_off(fake_meta, add_account, make_job, get_job, clock):
    page_id = add_account()
    make_job(page_id, caption="Slow reel")
    waiting = make_job(page_id, caption="Due ten minutes later", due_at=clock.time() + 600)
    expect_text(fake_meta, "Slow reel", during=lambda: clock.advance(2 * 3600))

    scheduling.run_due()
    scheduling.run_due()
    job = get_job(waiting)
    assert job["status"] == "missed"
    assert "not running" not in job["error"]


def test_post_does_not_follow_the_page_to_another_instagram_account(add_account, make_job, get_job, monkeypatch):
    page_id = add_account(ig_id="201")
    job_id = make_job(page_id, platform="instagram", files=["one.jpg"])
    with db.connect() as con:  # the Page gets linked to another Instagram account and is reconnected
        con.execute("UPDATE accounts SET ig_id='999' WHERE page_id=?", (page_id,))
    sent_to = []
    monkeypatch.setattr(meta, "instagram", lambda ig_id, *args: sent_to.append(ig_id) or "ig-post")

    scheduling.run_due()

    # The account chosen when the post was made is the only right one.
    assert sent_to == []
    assert get_job(job_id)["status"] == "failed"


def test_locked_database_after_posting_does_not_leave_job_publishing(fake_meta, add_account, make_job, get_job, monkeypatch):
    job_id = make_job(add_account(), caption="Live post")
    connect = db.connect
    locked = []

    @contextmanager
    def locked_once():
        if locked:
            locked.clear()
            raise sqlite3.OperationalError("database is locked")
        with connect() as con:
            yield con

    monkeypatch.setattr(db, "connect", locked_once)
    expect_text(fake_meta, "Live post", during=lambda: locked.append(True))
    try:
        scheduling.run_due()
    except sqlite3.OperationalError:
        pass  # the worker loop logs this and goes on
    scheduling.run_due()

    # Losing this write loses the post id, and the job says "publishing" until a restart.
    job = get_job(job_id)
    assert (job["status"], job["remote_id"]) == ("published", "fb-post")

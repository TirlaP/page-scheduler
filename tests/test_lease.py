import time
from threading import Event
from types import SimpleNamespace

import pytest

from app import db, lease, scheduling


def lease_row():
    with db.connect() as con:
        row = con.execute("SELECT owner, beat, beat_at FROM lease").fetchone()
    return dict(row) if row else None


def wait_for_beat(previous):
    deadline = time.monotonic() + 0.75
    while time.monotonic() < deadline:
        row = lease_row()
        if row["beat"] > previous:
            return row
        time.sleep(0.005)
    pytest.fail("The active copy stopped refreshing its lease")


@pytest.fixture
def fast_lease(monkeypatch, clock):
    monkeypatch.setattr(lease, "BEAT_SECONDS", 0.025)
    monkeypatch.setattr(lease, "LEASE_SECONDS", 0.2)
    monkeypatch.setattr(lease, "time", SimpleNamespace(
        time=clock.time, monotonic=time.monotonic, sleep=lambda _: time.sleep(0.01),
    ))


@pytest.mark.parametrize("clock_jump", [0, 3600, -3600], ids=["fresh", "forward", "backward"])
def test_active_lease_refuses_second_copy_and_keeps_beating(fast_lease, clock, clock_jump):
    first, second = lease.Lease(), lease.Lease()
    first.acquire()
    try:
        beat = lease_row()["beat"]
        clock.advance(clock_jump)
        with pytest.raises(RuntimeError, match="already running"):
            second.acquire()

        after_refusal = lease_row()
        after_next_beat = wait_for_beat(after_refusal["beat"])
        assert after_refusal["beat"] > beat
        assert after_next_beat["owner"] == first.owner
        assert after_next_beat["beat_at"] == clock.time()
        assert not first.lost.is_set()
    finally:
        if lease_row()["owner"] == second.owner:
            second.release()
        first.release()


def test_crashed_lease_is_taken_over_only_after_expiry(monkeypatch, clock):
    lifetime = 30
    age = 7
    since_start = 0

    with db.connect() as con:
        con.execute("INSERT INTO lease VALUES (1, 'crashed-copy', 4, ?)", (clock.time() - age,))
    before = lease_row()

    def tick(_):
        nonlocal since_start
        assert lease_row() == before
        since_start += 1
        clock.advance(1)
        assert since_start <= lifetime + 1, "Expired lease was never taken over"

    monkeypatch.setattr(lease, "LEASE_SECONDS", lifetime)
    monkeypatch.setattr(lease, "time", SimpleNamespace(
        time=clock.time, monotonic=lambda: since_start, sleep=tick,
    ))
    next_copy = lease.Lease()
    next_copy.acquire()
    try:
        assert since_start == lifetime - age
        assert lease_row()["owner"] == next_copy.owner
        assert lease_row()["beat_at"] == clock.time()
    finally:
        next_copy.release()


def test_clean_release_allows_immediate_start(fast_lease, monkeypatch):
    first, second = lease.Lease(), lease.Lease()
    first.acquire()
    first.release()
    assert lease_row() is None

    def unexpected_wait(_):
        pytest.fail("A clean release should let the next copy start immediately")

    monkeypatch.setattr(lease.time, "sleep", unexpected_wait)
    second.acquire()
    try:
        assert lease_row()["owner"] == second.owner
    finally:
        second.release()


def test_unclean_shutdown_keeps_the_lease(
    web_client, fast_lease, add_account, make_job, get_job, monkeypatch, clock,
):
    from app import main

    send_started, release_send = Event(), Event()
    senders = []
    job_id = make_job(add_account())
    shutdown_times = iter(range(0, 100, 8))
    start_workers = scheduling.start_workers

    def remember_workers(stop, active_lease):
        workers = start_workers(stop, active_lease)
        senders.extend(workers)
        return workers

    def send(job):
        send_started.set()
        assert release_send.wait(1)
        return "post"

    monkeypatch.setattr(scheduling, "_send", send)
    monkeypatch.setattr(scheduling, "start_workers", remember_workers)
    monkeypatch.setattr(main, "time", SimpleNamespace(
        time=clock.time, monotonic=lambda: next(shutdown_times),
    ))
    try:
        with web_client():
            assert send_started.wait(0.75)
            owner = main.app.state.lease
            heartbeat = wait_for_beat(0)

        assert get_job(job_id)["status"] == "publishing"
        row = lease_row()
        assert row["owner"] == owner.owner
        assert row["beat"] >= heartbeat["beat"]
        assert not owner._thread.is_alive()
    finally:
        release_send.set()
        for sender in senders:
            sender.join(timeout=1)


def test_second_lifespan_leaves_in_flight_job_untouched(
    web_client, fast_lease, add_account, make_job, get_job,
):
    with web_client() as first:
        assert first.get("/api/status").json()["sending"] is True
        job_id = make_job(add_account(), status="publishing")
        before = get_job(job_id)
        owner = lease_row()["owner"]

        with pytest.raises(RuntimeError, match="already running"):
            with web_client():
                pytest.fail("A second copy started")

        assert get_job(job_id) == before
        assert lease_row()["owner"] == owner
    assert lease_row() is None


def takeover():
    with db.connect() as con:
        con.execute("UPDATE lease SET owner='replacement' WHERE id=1")


def test_lost_lease_cannot_claim_and_disables_sending(
    client, fast_lease, add_account, make_job, get_job, monkeypatch,
):
    from app import main

    # Leave the heartbeat idle so the claim itself has to check ownership.
    monkeypatch.setattr(lease, "BEAT_SECONDS", 60)
    owner = main.app.state.lease
    owner.acquire()
    try:
        assert client.get("/api/status").json()["sending"] is True
        job_id = make_job(add_account())
        takeover()
        before = get_job(job_id)

        assert not owner.lost.is_set()
        assert scheduling.run_due(lease=owner) == 0
        assert get_job(job_id) == before
        assert owner.lost.is_set()
        assert client.get("/api/status").json()["sending"] is False
    finally:
        owner.release()


def test_workers_exit_when_their_lease_is_lost(
    fast_lease, add_account, make_job, get_job, monkeypatch,
):
    monkeypatch.setattr(lease, "BEAT_SECONDS", 60)
    owner = lease.Lease()
    sending, allow_finish, idle_elapsed = Event(), Event(), Event()
    page = add_account()
    first_job = make_job(page)
    waiting = make_job(page)

    class WorkerStop(Event):
        def wait(self, timeout=None):
            # Advance the worker's idle interval after lease loss without requesting shutdown.
            idle_elapsed.wait(1)
            return self.is_set()

    stop = WorkerStop()

    def send(job):
        assert job["id"] == first_job
        sending.set()
        assert allow_finish.wait(1)
        return "first-post"

    monkeypatch.setattr(scheduling, "_send", send)
    owner.acquire()
    workers = []
    try:
        workers = scheduling.start_workers(stop, owner)
        assert sending.wait(1)
        takeover()
        allow_finish.set()
        assert owner.lost.wait(0.5)
        idle_elapsed.set()

        deadline = time.monotonic() + 0.5
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
        assert not any(worker.is_alive() for worker in workers)
        assert not stop.is_set()
        assert get_job(first_job)["status"] == "published"
        assert get_job(waiting)["status"] == "scheduled"
    finally:
        allow_finish.set()
        stop.set()
        idle_elapsed.set()
        for worker in workers:
            worker.join(timeout=1)
        owner.release()

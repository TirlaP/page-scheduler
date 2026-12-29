from collections import Counter
from threading import Event, Lock, Semaphore

from app import lease, scheduling


def test_four_workers_send_once_without_overlapping_page_platforms(
    add_account, make_job, get_job, monkeypatch,
):
    pages = [add_account(str(page)) for page in range(101, 105)]
    expected = {}
    for page in pages:
        for index in range(8):
            platform = "facebook" if index % 2 == 0 else "instagram"
            job_id = make_job(page, platform=platform, files=["photo.jpg"])
            expected[job_id] = (page, platform)

    slow_page = pages[0]
    active = {}
    overlaps = []
    calls = Counter()
    finished_fast = set()
    lock = Lock()
    all_sending, release_fast, release_slow, fast_done, slow_done = (Event() for _ in range(5))
    finish = scheduling._finish

    def send(job):
        page, platform = job["page_id"], job["platform"]
        job_id = job["id"]
        with lock:
            calls[job_id] += 1
            if page in active:
                overlaps.append((page, active[page], platform))
            active[page] = platform
            if len(active) == len(pages):
                all_sending.set()
        try:
            gate = release_slow if page == slow_page else release_fast
            assert gate.wait(2), f"Test did not release page {page}"
            return f"post-{job_id}"
        finally:
            with lock:
                active.pop(page, None)

    fast_jobs = {job_id for job_id, (page, _) in expected.items() if page != slow_page}
    last_slow_job = next(job_id for job_id in reversed(expected) if job_id not in fast_jobs)

    def record_finish(job_id, status, **result):
        finish(job_id, status, **result)
        if job_id in fast_jobs and status == "published":
            with lock:
                finished_fast.add(job_id)
                if finished_fast == fast_jobs:
                    fast_done.set()
        if job_id == last_slow_job and status == "published":
            slow_done.set()

    monkeypatch.setattr(scheduling, "_send", send)
    monkeypatch.setattr(scheduling, "_finish", record_finish)
    stop = Event()
    owner = lease.Lease()
    owner.acquire()
    workers = []
    try:
        workers = scheduling.start_workers(stop, owner)
        assert len(workers) == 4
        assert all_sending.wait(1), f"Pages did not send concurrently: {active}"
        release_fast.set()
        assert fast_done.wait(1), "Other pages could not finish while the slow page was blocked"
        with lock:
            assert active == {slow_page: "facebook"}
            assert not overlaps
        release_slow.set()
        assert slow_done.wait(1), "The slow page's remaining jobs did not finish"
    finally:
        release_fast.set()
        release_slow.set()
        stop.set()
        for worker in workers:
            worker.join(timeout=1)
        owner.release()

    assert not any(worker.is_alive() for worker in workers)
    assert not overlaps
    assert calls == Counter({job_id: 1 for job_id in expected})
    for job_id, (page, platform) in expected.items():
        job = get_job(job_id)
        assert (job["page_id"], job["platform"], job["status"], job["remote_id"]) == (
            page, platform, "published", f"post-{job_id}",
        )


def test_stop_finishes_in_flight_send_without_taking_another_job(
    add_account, make_job, get_job, monkeypatch,
):
    page = add_account()
    first, waiting = make_job(page), make_job(page)
    sending, allow_finish, idle = Event(), Event(), Semaphore(0)
    calls = []

    class Stop(Event):
        def wait(self, timeout=None):
            idle.release()  # this worker found nothing to do
            return super().wait(timeout)

    stop = Stop()

    def send(job):
        calls.append(job["id"])
        sending.set()
        assert allow_finish.wait(1)
        return "in-flight-post"

    monkeypatch.setattr(scheduling, "_send", send)
    owner = lease.Lease()
    owner.acquire()
    workers = []
    try:
        workers = scheduling.start_workers(stop, owner)
        assert sending.wait(1)
        for _ in range(3):
            assert idle.acquire(timeout=1), "The other workers never became idle"
        stop.set()
    finally:
        stop.set()
        allow_finish.set()
        for worker in workers:
            worker.join(timeout=1)
        owner.release()

    assert not any(worker.is_alive() for worker in workers)
    assert calls == [first]
    assert get_job(first)["status"] == "published"
    assert get_job(waiting)["status"] == "scheduled"

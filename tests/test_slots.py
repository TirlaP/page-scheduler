from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import pytest

from app import db, scheduling


def epoch(iso_time):
    return int(datetime.fromisoformat(iso_time).timestamp())


def next_slot(page_id):
    with db.connect() as con:
        account = con.execute("SELECT * FROM accounts WHERE page_id=?", (page_id,)).fetchone()
        return scheduling.next_free_slot(con, account)


def test_next_slot_orders_times_and_skips_past_and_taken_slots(add_account, make_job):
    page_id = add_account(slots="18:00, 09:00  07:30, 12:00")
    nine = epoch("2027-01-10T09:00:00-05:00")
    assert next_slot(page_id) == nine

    make_job(page_id, due_at=nine, status="published")
    make_job(page_id, due_at=epoch("2027-01-10T12:00:00-05:00"))
    assert next_slot(page_id) == epoch("2027-01-10T18:00:00-05:00")


def test_next_slot_reuses_cancelled_slot(add_account, make_job):
    page_id = add_account(slots="09:00 12:00")
    nine = epoch("2027-01-10T09:00:00-05:00")
    make_job(page_id, due_at=nine, status="cancelled")

    assert next_slot(page_id) == nine


def test_next_slot_requires_daily_times(add_account):
    page_id = add_account(slots="  ")

    with pytest.raises(scheduling.InputError, match="My Page has no daily times"):
        next_slot(page_id)


def test_spring_forward_uses_a_nonexistent_slot_once(add_account, make_job, clock):
    clock.set("2027-03-14T01:00:00-05:00")
    page_id = add_account(slots="02:30, 03:30, 04:00")
    half_past_three = epoch("2027-03-14T03:30:00-04:00")

    # 02:30 does not exist that night. It lands on 03:30, which must not be handed out twice.
    assert next_slot(page_id) == half_past_three
    make_job(page_id, due_at=half_past_three)
    assert next_slot(page_id) == epoch("2027-03-14T04:00:00-04:00")


def test_fall_back_offers_one_slot_for_repeated_wall_time(add_account, make_job, clock):
    clock.set("2027-11-07T00:30:00-04:00")
    page_id = add_account(slots="01:30")
    first_occurrence = epoch("2027-11-07T01:30:00-04:00")

    assert next_slot(page_id) == first_occurrence
    make_job(page_id, due_at=first_occurrence)

    assert next_slot(page_id) == epoch("2027-11-08T01:30:00-05:00")


@pytest.mark.parametrize(("start", "first", "second", "elapsed_hours"), [
    ("2027-03-13T08:00:00-05:00", "2027-03-13T09:00:00-05:00", "2027-03-14T09:00:00-04:00", 23),
    ("2027-11-06T08:00:00-04:00", "2027-11-06T09:00:00-04:00", "2027-11-07T09:00:00-05:00", 25),
], ids=["spring", "fall"])
def test_daily_slot_keeps_wall_time_across_dst(add_account, make_job, clock, start, first, second, elapsed_hours):
    clock.set(start)
    page_id = add_account(slots="09:00")
    before = next_slot(page_id)
    assert before == epoch(first)

    make_job(page_id, due_at=before)
    after = next_slot(page_id)
    assert after == epoch(second)
    assert after - before == elapsed_hours * 3600


def test_platforms_share_one_slot_and_other_page_stays_free(add_account):
    first_page = add_account(slots="09:00 12:00")
    second_page = add_account("102", name="Another Page", slots="09:00 12:00")
    nine = epoch("2027-01-10T09:00:00-05:00")

    with db.connect() as con:
        post_id = scheduling.create_post(
            con, page_ids=[first_page], platforms=["facebook", "instagram"],
            caption="Post to both", files=["photo.jpg"], when=None,
        )
        jobs = con.execute("SELECT page_id, platform, due_at FROM jobs WHERE post_id=?",
                           (post_id,)).fetchall()

    assert {tuple(job) for job in jobs} == {(first_page, "facebook", nine), (first_page, "instagram", nine)}
    assert next_slot(first_page) == epoch("2027-01-10T12:00:00-05:00")
    assert next_slot(second_page) == nine


def test_concurrent_posts_get_distinct_slots(add_account):
    page_id = add_account(slots="09:00 12:00")
    ready = Barrier(2, timeout=10)

    def schedule(caption):
        with db.connect() as con:
            ready.wait()
            return scheduling.create_post(con, page_ids=[page_id], platforms=["facebook"],
                                          caption=caption, files=[], when=None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(schedule, "First concurrent post")
        second = pool.submit(schedule, "Second concurrent post")
        post_ids = {first.result(timeout=15), second.result(timeout=15)}

    with db.connect() as con:
        jobs = con.execute("SELECT post_id, page_id, due_at FROM jobs ORDER BY due_at").fetchall()

    assert len(post_ids) == 2
    assert {job["post_id"] for job in jobs} == post_ids
    assert [job["page_id"] for job in jobs] == [page_id, page_id]
    assert [job["due_at"] for job in jobs] == [
        epoch("2027-01-10T09:00:00-05:00"),
        epoch("2027-01-10T12:00:00-05:00"),
    ]

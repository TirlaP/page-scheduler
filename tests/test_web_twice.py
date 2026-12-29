"""Sending the same form twice, acting on an old screen, and removing a page."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import db
from test_csv_import import WHEN, csv_text, snapshot


def send(client, route, page, submission, caption="Only once"):
    if route == "posts":
        return client.post("/api/posts", data={"pages": [page], "platforms": "facebook", "when": WHEN,
                                               "caption": caption, "submission": submission})
    text = csv_text((WHEN, page, "facebook", caption, ""))
    return client.post("/api/import", data={"submission": submission}, files={"file": ("posts.csv", text, "text/csv")})


@pytest.mark.parametrize("route", ["posts", "import"])
def test_same_form_twice_makes_one_post(client, add_account, route):
    page = add_account()
    first, again = (send(client, route, page, "same-form-1") for _ in range(2))
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert len(snapshot()[0]) == 1

    assert send(client, route, page, "another-form").status_code == 200
    assert len(snapshot()[0]) == 2


@pytest.mark.parametrize("route", ["posts", "import"])
def test_same_form_at_the_same_moment_makes_one_post(web_client, add_account, route):
    page = add_account()
    clients = [web_client() for _ in range(6)]
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda client: send(client, route, page, "same-form-1"), clients))
    assert [answer.status_code for answer in answers] == [200] * 6
    assert len({answer.text for answer in answers}) == 1
    assert len(snapshot()[0]) == 1


@pytest.mark.parametrize("route", ["posts", "import"])
def test_refused_form_can_be_corrected_with_the_same_id(client, add_account, route):
    page = add_account()
    assert send(client, route, "missing-page", "same-form-1").status_code == 400
    assert send(client, route, page, "same-form-1").status_code == 200
    assert len(snapshot()[0]) == 1


def test_old_screen_cannot_retry_a_post_that_changed_since(client, add_account, make_job, get_job):
    job = make_job(add_account(), status="unknown")
    old = get_job(job)["version"]
    body = {"checked_page": True, "version": old}
    assert client.post(f"/api/jobs/{job}/retry", json=body).status_code == 200
    with db.connect() as con:  # sent again and unclear again, within the same second
        con.execute("UPDATE jobs SET status='unknown' WHERE id=?", (job,))

    assert client.post(f"/api/jobs/{job}/retry", json=body).status_code == 409
    assert get_job(job)["status"] == "unknown"


def test_removed_page_loses_its_token_and_its_scheduled_posts(client, add_account, make_job, get_job):
    page, other = add_account(), add_account("102", name="Other Page")
    waiting, done, untouched = make_job(page), make_job(page, status="published"), make_job(other)
    assert client.delete(f"/api/pages/{page}").json() == {"cancelled": 1}

    assert [get_job(job)["status"] for job in (waiting, done, untouched)] == ["cancelled", "published", "scheduled"]
    with db.connect() as con:
        assert con.execute("SELECT page_token FROM accounts WHERE page_id=?", (page,)).fetchone()[0] == ""
    assert send(client, "posts", page, "").status_code == 400
    assert send(client, "import", "all", "").status_code == 200
    assert {job["page_id"] for job in snapshot()[1] if job["status"] == "scheduled"} == {other}


def test_page_cannot_be_removed_while_a_post_is_being_sent(client, add_account, make_job):
    page = add_account()
    make_job(page, status="publishing")
    before = snapshot()
    assert client.delete(f"/api/pages/{page}").status_code == 409
    assert snapshot() == before

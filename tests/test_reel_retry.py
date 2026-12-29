from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
import requests

from app import config, db, scheduling
from conftest import PAGE_TOKEN


VIDEO = "saved-video"
NEW_VIDEO = "new-video"
REEL = "reel.mp4"
CONTENT = b"fake reel bytes"
CAPTION = "A reel to retry"


@pytest.fixture
def saved_reel(client, add_account, make_job):
    from app.main import REEL_SETTLE_SECONDS

    (config.MEDIA / REEL).write_bytes(CONTENT)
    job_id = make_job(add_account(), files=[REEL], caption=CAPTION, status="unknown")
    with db.connect() as con:
        con.execute("UPDATE jobs SET video_id=?, error=? WHERE id=?",
                    (VIDEO, "Check the page before retrying.", job_id))
    return job_id, REEL_SETTLE_SECONDS


def expect_status(fake_meta, *, video=VIDEO, fields="status,published,post_id", **outcome):
    fake_meta.expect_graph("GET", video, PAGE_TOKEN, fields={"fields": fields}, **outcome)


def expect_start(fake_meta, video):
    fake_meta.expect_graph("POST", "101/video_reels", PAGE_TOKEN, fields={"upload_phase": "start"},
                           body={"video_id": video})


def expect_upload(fake_meta, video, **outcome):
    fake_meta.expect("POST", f"https://rupload.facebook.com/video-upload/v27.0/{video}",
                     headers={"Authorization": f"OAuth {PAGE_TOKEN}", "offset": "0",
                              "file_size": str(len(CONTENT))},
                     params=None, data=None, uploads={"body": CONTENT}, **outcome)


def retry(client, job_id):
    return client.post(f"/api/jobs/{job_id}/retry", json={"checked_page": True})


def test_reel_persists_video_id_before_upload(client, add_account, make_job, get_job, fake_meta):
    (config.MEDIA / REEL).write_bytes(CONTENT)
    job_id = make_job(add_account(), files=[REEL])
    during_upload = []
    expect_start(fake_meta, VIDEO)
    expect_upload(fake_meta, VIDEO, during=lambda: during_upload.append(get_job(job_id)),
                  error=requests.ConnectionError("Interrupted upload"))

    assert scheduling.run_due() == 1
    assert [(job["status"], job["video_id"]) for job in during_upload] == [("publishing", VIDEO)]
    assert get_job(job_id)["video_id"] == VIDEO


@pytest.mark.parametrize("fallback", [False, True], ids=["direct", "status-only"])
def test_retry_confirms_a_live_reel_without_sending(
    client, saved_reel, fake_meta, get_job, fallback,
):
    job_id, _ = saved_reel
    before = get_job(job_id)
    if fallback:
        expect_status(fake_meta, status=400, body={"error": {"code": 100, "message": "Unsupported field"}})
        expect_status(fake_meta, fields="status",
                      body={"status": {"publishing_phase": {"publish_status": "published"}}})
    else:
        expect_status(fake_meta, body={"published": True, "post_id": "live-post"})

    response = retry(client, job_id)

    assert response.status_code == 200
    assert response.json() == {"id": job_id, "status": "published", "due_at": before["due_at"]}
    job = get_job(job_id)
    assert (job["status"], job["remote_id"], job["error"]) == (
        "published", VIDEO if fallback else "live-post", None,
    )
    assert scheduling.run_due() == 0


@pytest.mark.parametrize(("state", "elapsed", "expected"), [
    pytest.param("processing", 1, 409, id="still-processing-after-settling"),
    pytest.param("waiting", -1, 409, id="not-started-within-settling"),
    pytest.param("waiting", 1, 200, id="not-started-after-settling"),
    pytest.param("failed", -1, 200, id="failed"),
    pytest.param("unreachable", 1, 502, id="unreachable"),
    pytest.param("expired-token", 1, 502, id="token-error"),
    pytest.param("unknown-video", -1, 200, id="unknown-video-after-status-fallback"),
])
def test_retry_checks_saved_video_before_rescheduling(
    client, saved_reel, fake_meta, get_job, clock, state, elapsed, expected,
):
    job_id, settling = saved_reel
    before = get_job(job_id)
    clock.advance(settling + elapsed)

    if state == "unreachable":
        expect_status(fake_meta, error=requests.ConnectionError(f"Network down for {PAGE_TOKEN}"))
    elif state == "expired-token":
        expect_status(fake_meta, status=400,
                      body={"error": {"code": 190, "message": f"Expired token {PAGE_TOKEN}"}})
    elif state == "unknown-video":
        missing = {"error": {"code": 100, "message": "Unknown video"}}
        expect_status(fake_meta, status=400, body=missing)
        expect_status(fake_meta, fields="status", status=400, body=missing)
    else:
        video_status = {"processing": "processing", "waiting": "ready", "failed": "error"}[state]
        expect_status(fake_meta, body={"status": {"video_status": video_status}})

    response = retry(client, job_id)

    assert response.status_code == expected
    assert PAGE_TOKEN not in response.text
    if expected == 200:
        assert response.json() == {"id": job_id, "status": "scheduled", "due_at": clock.time()}
        job = get_job(job_id)
        assert (job["status"], job["due_at"], job["error"]) == ("scheduled", clock.time(), None)
    else:
        assert get_job(job_id) == before
        assert scheduling.run_due() == 0


@pytest.mark.parametrize("change_status", [True, False], ids=["status", "timestamp"])
def test_retry_preserves_changes_made_while_meta_is_asked(
    client, saved_reel, get_job, fake_meta, change_status,
):
    job_id, _ = saved_reel
    changed = []

    def update_job():
        with db.connect() as con:
            if change_status:
                con.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (job_id,))
            else:
                con.execute("UPDATE jobs SET updated_at=updated_at+1 WHERE id=?", (job_id,))
        changed.append(get_job(job_id))

    expect_status(fake_meta, body={"published": True, "post_id": "late-meta-answer"}, during=update_job)

    response = retry(client, job_id)

    assert response.status_code == 409
    assert changed == [get_job(job_id)]
    assert scheduling.run_due() == 0


def test_two_concurrent_retries_send_one_replacement_reel(
    client, saved_reel, get_job, fake_meta,
):
    job_id, _ = saved_reel
    both_asking = Barrier(2, timeout=1.5)
    for _ in range(2):
        expect_status(fake_meta, body={"status": {"video_status": "error"}}, during=both_asking.wait)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests_in_flight = [pool.submit(retry, client, job_id) for _ in range(2)]
        responses = [future.result(timeout=2) for future in requests_in_flight]

    assert sorted(response.status_code for response in responses) == [200, 409]
    assert get_job(job_id)["status"] == "scheduled"

    expect_start(fake_meta, NEW_VIDEO)
    expect_upload(fake_meta, NEW_VIDEO, body={"success": True})
    fake_meta.expect_graph(
        "POST", "101/video_reels", PAGE_TOKEN,
        fields={"upload_phase": "finish", "video_id": NEW_VIDEO, "video_state": "PUBLISHED",
                "description": CAPTION},
        body={"success": True},
    )
    expect_status(fake_meta, video=NEW_VIDEO, body={"published": True, "post_id": "replacement-post"})
    assert scheduling.run_due() == 1
    assert scheduling.run_due() == 0
    job = get_job(job_id)
    assert (job["status"], job["video_id"], job["remote_id"]) == ("published", NEW_VIDEO, "replacement-post")

from dataclasses import dataclass

import pytest
import requests

from app import config, meta, scheduling


@dataclass(frozen=True)
class Step:
    name: str
    method: str
    path: str
    body: dict


def step(name, path, *, method="POST", **body):
    return Step(name, method, path, body)


@dataclass(frozen=True)
class Flow:
    platform: str
    files: tuple[str, ...]
    steps: tuple[Step, ...]


FB_TEXT = Flow("facebook", (), (step("publish", "101/feed", id="post"),))
FB_PHOTO = Flow("facebook", ("one.jpg",), (step("publish", "101/photos", id="post"),))
FB_MULTI = Flow("facebook", ("one.jpg", "two.jpg"), (
    step("first-photo", "101/photos", id="first-photo"),
    step("second-photo", "101/photos", id="second-photo"),
    step("publish", "101/feed", id="post"),
))
FB_REEL = Flow("facebook", ("one.mp4",), (
    step("start", "101/video_reels", video_id="fb-video"),
    step("upload", "https://rupload.facebook.com/video-upload/v27.0/fb-video", success=True),
    step("finish", "101/video_reels", success=True),
))
IG_PHOTO = Flow("instagram", ("one.jpg",), (
    step("hidden-photo", "101/photos", id="hidden-photo"),
    step("image-url", "hidden-photo", method="GET",
         images=[{"width": 1000, "source": "https://images.example.test/photo.jpg"}]),
    step("container", "201/media", id="ig-container"),
    step("ready", "ig-container", method="GET", status_code="FINISHED"),
    step("publish", "201/media_publish", id="post"),
))
IG_PUBLIC_PHOTO = Flow("instagram", ("one.jpg",), IG_PHOTO.steps[2:])
IG_CAROUSEL = Flow("instagram", ("one.jpg", "two.jpg"), (
    step("first-container", "201/media", id="first-child"),
    step("first-ready", "first-child", method="GET", status_code="FINISHED"),
    step("second-container", "201/media", id="second-child"),
    step("second-ready", "second-child", method="GET", status_code="FINISHED"),
    step("parent-container", "201/media", id="ig-carousel"),
    step("parent-ready", "ig-carousel", method="GET", status_code="FINISHED"),
    step("publish", "201/media_publish", id="post"),
))
IG_REEL = Flow("instagram", ("one.mp4",), (
    step("container", "201/media", id="ig-reel"),
    step("upload", "https://rupload.facebook.com/ig-api-upload/v27.0/ig-reel", success=True),
    step("ready", "ig-reel", method="GET", status_code="FINISHED"),
    step("publish", "201/media_publish", id="post"),
))
FLOWS = {
    "fb-text": FB_TEXT,
    "fb-photo": FB_PHOTO,
    "fb-multi": FB_MULTI,
    "fb-reel": FB_REEL,
    "ig-photo": IG_PHOTO,
    "ig-public-photo": IG_PUBLIC_PHOTO,
    "ig-carousel": IG_CAROUSEL,
    "ig-reel": IG_REEL,
}
NETWORK_AND_SERVER_FAILURES = ("timeout", "connection", "server")


def respond_with(problem):
    if problem == "timeout":
        return {"error": requests.Timeout("simulated timeout")}
    if problem == "connection":
        return {"error": requests.ConnectionError("simulated connection failure")}
    if problem == "server":
        return {"status": 503, "body": {"error": {"message": "Simulated Meta error", "code": 2}}}
    return {"status": 400, "body": {"error": {"message": "Invalid parameter", "code": 100}}}


def expect_steps(fake_meta, steps):
    for call in steps:
        fake_meta.expect(call.method, call.path, body=call.body)


@pytest.fixture
def schedule_flow(make_job, add_account, monkeypatch):
    def schedule(flow):
        if flow is IG_CAROUSEL or flow is IG_PUBLIC_PHOTO:
            monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://scheduler.example.test")
        for filename in flow.files:
            (config.MEDIA / filename).write_bytes(filename.encode())
        return make_job(add_account(), platform=flow.platform, files=flow.files)

    return schedule


@pytest.mark.parametrize("flow", [pytest.param(flow, id=name) for name, flow in FLOWS.items()])
@pytest.mark.parametrize("problem", [*NETWORK_AND_SERVER_FAILURES, "client"])
def test_error_on_publish_sets_retry_safety(fake_meta, schedule_flow, get_job, flow, problem):
    job_id = schedule_flow(flow)
    expect_steps(fake_meta, flow.steps[:-1])
    publish = flow.steps[-1]
    fake_meta.expect(publish.method, publish.path, **respond_with(problem))

    assert scheduling.run_due() == 1
    job = get_job(job_id)
    assert job["status"] == ("failed" if problem == "client" else "unknown")
    assert job["remote_id"] is None
    assert job["error"]
    if problem != "client":
        assert "before retrying" in job["error"]
    assert scheduling.run_due() == 0


@pytest.mark.parametrize("flow", [pytest.param(FB_TEXT, id="fb-text"), pytest.param(IG_REEL, id="ig-reel")])
@pytest.mark.parametrize("error", [
    pytest.param({"code": -1, "error_subcode": 2207001, "message": "Instagram server error"}, id="ig-server-error"),
    pytest.param({"code": 1, "message": "An unknown error occurred"}, id="api-unknown"),
    pytest.param({"code": 2, "message": "Service temporarily unavailable"}, id="api-service"),
])
def test_meta_server_error_sent_as_http_400_on_publish_is_unknown(fake_meta, schedule_flow, get_job, flow, error):
    """Meta documents "Instagram server error" as HTTP 400 with code -1, and codes 1 and 2 as its own faults."""
    job_id = schedule_flow(flow)
    expect_steps(fake_meta, flow.steps[:-1])
    publish = flow.steps[-1]
    fake_meta.expect(publish.method, publish.path, status=400, body={"error": error})

    assert scheduling.run_due() == 1
    # "failed" would mean safe to retry, and a retry could post twice.
    assert get_job(job_id)["status"] == "unknown"


@pytest.mark.parametrize(
    ("flow", "index"),
    [pytest.param(flow, index, id=f"{name}-{call.name}")
     for name, flow in FLOWS.items() for index, call in enumerate(flow.steps[:-1])],
)
@pytest.mark.parametrize("problem", NETWORK_AND_SERVER_FAILURES)
def test_error_before_publish_is_failed_without_sending_publish(
    fake_meta, schedule_flow, get_job, flow, index, problem,
):
    job_id = schedule_flow(flow)
    expect_steps(fake_meta, flow.steps[:index])
    before_publish = flow.steps[index]
    fake_meta.expect(before_publish.method, before_publish.path, **respond_with(problem))

    assert scheduling.run_due() == 1
    job = get_job(job_id)
    assert job["status"] == "failed"
    assert job["remote_id"] is None
    assert job["error"]
    assert len(fake_meta.calls) == index + 1


@pytest.mark.parametrize("flow", [pytest.param(flow, id=name) for name, flow in FLOWS.items()])
@pytest.mark.parametrize("raw", [b"", b"<html>not JSON</html>", b"{}"], ids=["empty", "unreadable", "empty-json"])
def test_unconfirmed_200_publish_is_unknown(fake_meta, schedule_flow, get_job, monkeypatch, flow, raw):
    job_id = schedule_flow(flow)
    expect_steps(fake_meta, flow.steps[:-1])
    publish = flow.steps[-1]
    fake_meta.expect(publish.method, publish.path, raw=raw)
    if flow is FB_REEL:
        monkeypatch.setattr(meta, "POLL_TRIES", 2)
        for _ in range(2):
            fake_meta.expect("GET", "fb-video", body={"published": False})

    assert scheduling.run_due() == 1
    job = get_job(job_id)
    assert job["status"] == "unknown"
    assert job["remote_id"] is None
    assert "before retrying" in job["error"]
    assert scheduling.run_due() == 0


@pytest.mark.parametrize("problem", [*NETWORK_AND_SERVER_FAILURES, "client"])
def test_facebook_reel_recovers_from_status_check_error(
    fake_meta, schedule_flow, get_job, monkeypatch, problem,
):
    monkeypatch.setattr(meta, "POLL_TRIES", 2)
    job_id = schedule_flow(FB_REEL)
    expect_steps(fake_meta, FB_REEL.steps)
    fake_meta.expect("GET", "fb-video", **respond_with(problem))
    fake_meta.expect("GET", "fb-video", body={"published": True, "post_id": "confirmed-reel"})

    assert scheduling.run_due() == 1
    job = get_job(job_id)
    assert job["status"] == "published"
    assert job["remote_id"] == "confirmed-reel"
    assert job["error"] is None


@pytest.mark.parametrize("checks_fail", [False, True], ids=["pending", "checks-fail"])
def test_facebook_reel_poll_exhaustion_is_unknown(fake_meta, schedule_flow, get_job, monkeypatch, checks_fail):
    monkeypatch.setattr(meta, "POLL_TRIES", 3)
    job_id = schedule_flow(FB_REEL)
    expect_steps(fake_meta, FB_REEL.steps)
    for _ in range(3):
        outcome = respond_with("server") if checks_fail else {"body": {"published": False}}
        fake_meta.expect("GET", "fb-video", **outcome)

    assert scheduling.run_due() == 1
    job = get_job(job_id)
    assert job["status"] == "unknown"
    assert job["remote_id"] is None
    assert "before retrying" in job["error"]
    assert scheduling.run_due() == 0


def test_instagram_reel_poll_exhaustion_is_failed_without_publishing(
    fake_meta, schedule_flow, get_job, monkeypatch,
):
    monkeypatch.setattr(meta, "POLL_TRIES", 3)
    job_id = schedule_flow(IG_REEL)
    expect_steps(fake_meta, IG_REEL.steps[:2])
    for _ in range(3):
        fake_meta.expect("GET", "ig-reel", body={"status_code": "IN_PROGRESS"})

    assert scheduling.run_due() == 1
    job = get_job(job_id)
    assert job["status"] == "failed"
    assert job["remote_id"] is None
    assert "too long" in job["error"]

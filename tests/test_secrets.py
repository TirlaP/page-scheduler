import logging

import pytest
import requests

from app import meta, scheduling


TOKEN = "TESTTOKEN-page-1-not-a-real-token-000000"
SECRET = "TESTSECRET-meta-not-a-real-secret-00"
CAPTION = "Secret handling test"
FB_URL = ("https://graph.facebook.com/v27.0/101/feed"
          f"?access_token={TOKEN}&client_secret={SECRET}")


@pytest.fixture(params=["timeout", "connection", "meta-message", "meta-user-message"])
def publish_error(request):
    if request.param == "timeout":
        return {"error": requests.Timeout(f"Timed out requesting {FB_URL}")}, "unknown"
    if request.param == "connection":
        return {"error": requests.ConnectionError(f"Could not connect to {FB_URL}")}, "unknown"
    if request.param == "meta-message":
        return {"status": 400, "body": {"error": {"message": f"Invalid credentials on {FB_URL}"}}}, "failed"
    return {
        "status": 503,
        "body": {"error": {"error_user_msg": f"Temporary error for {TOKEN} using {SECRET}"}},
    }, "unknown"


def assert_no_secrets(**surfaces):
    for surface, value in surfaces.items():
        assert value is not None, f"Missing {surface}"
        assert TOKEN not in value, f"Page token leaked into {surface}"
        assert SECRET not in value, f"App secret leaked into {surface}"


def test_publish_exception_and_logs_redact_secrets(fake_meta, caplog, publish_error):
    outcome, status = publish_error
    fake_meta.expect_graph("POST", "101/feed", TOKEN, fields={"message": CAPTION}, **outcome)
    error_type = meta.UncertainError if status == "unknown" else meta.MetaError

    with caplog.at_level(logging.INFO), pytest.raises(error_type) as caught:
        meta.facebook("101", TOKEN, "text", CAPTION, [])

    assert_no_secrets(exception=str(caught.value), logs=caplog.text)


def test_failed_job_error_and_logs_redact_secrets(fake_meta, caplog, publish_error, add_account, make_job, get_job):
    outcome, status = publish_error
    job_id = make_job(add_account(), caption=CAPTION)
    fake_meta.expect_graph("POST", "101/feed", TOKEN, fields={"message": CAPTION}, **outcome)

    with caplog.at_level(logging.INFO):
        assert scheduling.run_due() == 1

    job = get_job(job_id)
    assert job["status"] == status
    assert_no_secrets(job_error=job["error"], logs=caplog.text)

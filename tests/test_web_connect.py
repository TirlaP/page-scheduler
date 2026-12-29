import logging
from urllib.parse import parse_qs, urlsplit

import pytest

from app import config, db, meta, scheduling
from conftest import APP_SECRET, PAGE_TOKEN


LOGIN_CODE = "TESTCODE-login-not-a-real-code-000000"
USER_TOKEN = "TESTTOKEN-user-not-a-real-token-000000"
LONG_TOKEN = "TESTTOKEN-long-lived-user-not-a-real-token-000000"
NEW_PAGE_TOKEN = "TESTTOKEN-new-page-not-a-real-token-000000"
PASTED_TOKEN = "TESTTOKEN-pasted-not-a-real-token-000000"
SECRETS = (LOGIN_CODE, USER_TOKEN, LONG_TOKEN, PAGE_TOKEN, NEW_PAGE_TOKEN, PASTED_TOKEN, APP_SECRET)


def start_login(client):
    response = client.get("/auth/start")
    assert response.status_code == 303
    login = urlsplit(response.headers["location"])
    assert (login.scheme, login.hostname) == ("https", "www.facebook.com")
    query = parse_qs(login.query)
    assert query["redirect_uri"] == [config.REDIRECT_URI]
    state, = query["state"]
    assert state
    return state, response


def callback(client, state, **params):
    response = client.get("/auth/callback", params={"state": state, **params})
    assert response.status_code == 303
    assert response.headers["location"] == "/?notice=1"
    notice = client.get("/api/notice")
    assert notice.status_code == 200
    assert client.get("/api/notice").json() == {}
    return response, notice


def expect_code_exchange(fake_meta, **outcome):
    fake_meta.expect("GET", "oauth/access_token", params={
        "client_id": config.APP_ID, "client_secret": APP_SECRET, "redirect_uri": config.REDIRECT_URI,
        "code": LOGIN_CODE,
    }, **outcome)


def expect_token_exchange(fake_meta, token, **outcome):
    fake_meta.expect("GET", "oauth/access_token", params={
        "grant_type": "fb_exchange_token", "client_id": config.APP_ID, "client_secret": APP_SECRET,
        "fb_exchange_token": token,
    }, **outcome)


def expect_pages(fake_meta, page_id, source_token):
    expect_token_exchange(fake_meta, source_token, body={"access_token": LONG_TOKEN})
    fake_meta.expect_graph(
        "GET", "me/accounts", LONG_TOKEN,
        fields={"limit": 100, "fields": "id,name,access_token,instagram_business_account{id,username}"},
        body={"data": [{"id": page_id, "name": "Connected Page", "access_token": NEW_PAGE_TOKEN,
                        "instagram_business_account": {"id": "201", "username": "connected"}}]},
    )


def accounts():
    with db.connect() as con:
        return [dict(row) for row in con.execute("SELECT * FROM accounts ORDER BY page_id")]


def assert_secret_free(caplog, *responses):
    with db.connect() as con:
        errors = [row["error"] or "" for row in con.execute("SELECT error FROM jobs")]
    surfaces = {"logs": caplog.text, "stored job errors": "\n".join(errors)}
    for index, response in enumerate(responses, 1):
        surfaces[f"response {index} body"] = response.text
        surfaces[f"response {index} headers"] = str(response.headers.multi_items())
    for where, content in surfaces.items():
        assert all(secret not in content for secret in SECRETS), f"Credential leaked into {where}"


def dashboard(client):
    responses = [client.get(path) for path in ("/", "/api/pages", "/api/jobs", "/api/status")]
    assert all(response.status_code == 200 for response in responses)
    return responses


def test_login_is_single_use_and_reconnect_preserves_times_and_jobs(
    client, fake_meta, add_account, make_job, get_job, caplog,
):
    page = add_account(slots="09:00,18:30")
    job_id = make_job(page)
    before = get_job(job_id)
    expect_code_exchange(fake_meta, body={"access_token": USER_TOKEN})
    expect_pages(fake_meta, page, USER_TOKEN)

    with caplog.at_level(logging.INFO):
        state, start = start_login(client)
        redirect, notice = callback(client, state, code=LOGIN_CODE)
        assert notice.json()["kind"] == "ok"

        saved, = accounts()
        assert saved["page_token"] == NEW_PAGE_TOKEN
        assert saved["slots"] == "09:00,18:30"
        assert client.get("/api/pages").json()[0]["times"] == ["09:00", "18:30"]
        assert get_job(job_id) == before

        replay, rejected = callback(client, state, code=LOGIN_CODE)
        assert rejected.json()["kind"] == "error"
        assert accounts() == [saved]
        assert_secret_free(caplog, start, redirect, notice, replay, rejected, *dashboard(client))


@pytest.mark.parametrize("reason", ["expired", "forged", "empty", "no-login-started"])
def test_login_rejects_bad_state_without_changing_accounts(
    client, add_account, make_job, get_job, clock, reason,
):
    from app.main import STATE_SECONDS

    page = add_account(slots="09:00")
    job_id = make_job(page)
    before = accounts(), get_job(job_id)
    state = ""
    if reason != "no-login-started":
        state, _ = start_login(client)
    if reason == "expired":
        clock.advance(STATE_SECONDS + 1)
    elif reason == "forged":
        state += "-forged"
    elif reason == "empty":
        state = ""

    _, notice = callback(client, state, code=LOGIN_CODE)

    assert notice.json()["kind"] == "error"
    assert "too old or was not started here" in notice.json()["text"]
    assert (accounts(), get_job(job_id)) == before


@pytest.mark.parametrize("refusal", ["denied", "no-code"])
def test_cancelled_login_leaves_accounts_and_jobs_unchanged(
    client, add_account, make_job, get_job, refusal,
):
    page = add_account(slots="17:00")
    job_id = make_job(page)
    before = accounts(), get_job(job_id)
    state, _ = start_login(client)
    params = {"error": "access_denied", "code": LOGIN_CODE} if refusal == "denied" else {}

    _, notice = callback(client, state, **params)
    _, replay = callback(client, state, code=LOGIN_CODE)

    assert notice.json()["kind"] == "error"
    assert "cancelled or refused" in notice.json()["text"]
    assert "too old or was not started here" in replay.json()["text"]
    assert (accounts(), get_job(job_id)) == before


def test_pasted_token_connects_pages_without_exposing_credentials(client, fake_meta, caplog):
    expect_pages(fake_meta, "101", PASTED_TOKEN)

    with caplog.at_level(logging.INFO):
        response = client.post("/auth/token", json={"token": f"  {PASTED_TOKEN}  "})
        pages = client.get("/api/pages")
        assert response.status_code == 200
        assert "Connected 1 page" in response.json()["message"]
        assert pages.json()[0]["page_id"] == "101"
        assert accounts()[0]["page_token"] == NEW_PAGE_TOKEN
        assert_secret_free(caplog, response, pages, *dashboard(client))


@pytest.mark.parametrize("entry", ["login", "pasted"])
def test_meta_errors_do_not_echo_credentials_in_connect_responses_or_logs(
    client, fake_meta, caplog, add_account, entry,
):
    add_account()
    before = accounts()
    failure = {
        "status": 400,
        "body": {"error": {"code": 190, "message": f"Bad credentials: {' '.join(SECRETS)}"}},
    }

    with caplog.at_level(logging.INFO):
        if entry == "login":
            state, start = start_login(client)
            expect_code_exchange(fake_meta, body={"access_token": USER_TOKEN})
            expect_token_exchange(fake_meta, USER_TOKEN, **failure)
            redirect, notice = callback(client, state, code=LOGIN_CODE)
            assert notice.json()["kind"] == "error"
            responses = [start, redirect, notice]
        else:
            expect_token_exchange(fake_meta, PASTED_TOKEN, **failure)
            response = client.post("/auth/token", json={"token": PASTED_TOKEN})
            assert response.status_code == 400
            responses = [response]

        assert accounts() == before
        assert_secret_free(caplog, *responses, *dashboard(client))


def test_publish_error_does_not_expose_credentials_in_dashboard_or_job(
    client, fake_meta, caplog, add_account, make_job, get_job,
):
    job_id = make_job(add_account(), caption="A post with a Meta error")
    fake_meta.expect_graph(
        "POST", "101/feed", PAGE_TOKEN, fields={"message": "A post with a Meta error"},
        status=400, body={"error": {"code": 190, "error_user_msg": f"Expired: {' '.join(SECRETS)}"}},
    )

    with caplog.at_level(logging.INFO):
        assert scheduling.run_due() == 1
        assert get_job(job_id)["status"] == "failed"
        assert get_job(job_id)["error"]
        jobs = client.get("/api/jobs", params={"status": "failed"})
        assert jobs.json()["jobs"][0]["id"] == job_id
        assert_secret_free(caplog, jobs, *dashboard(client))


@pytest.mark.parametrize("entry", ["body", "query"])
def test_request_validation_does_not_echo_credentials(client, caplog, entry):
    with caplog.at_level(logging.INFO):
        if entry == "body":
            response = client.post("/auth/token", json={"token": [PASTED_TOKEN]})
        else:
            response = client.get("/api/jobs", params={"page": USER_TOKEN})

        assert response.status_code == 422
        assert_secret_free(caplog, response, *dashboard(client))


def test_importing_dashboard_disables_uvicorn_access_log(web_client):
    assert logging.getLogger("uvicorn.access").disabled is True


@pytest.fixture
def crashing_login(monkeypatch, client):
    def crash(code):
        raise RuntimeError(f"Unexpected upstream failure for {code}: {' '.join(SECRETS)}")

    monkeypatch.setattr(meta, "token_from_code", crash)
    return start_login(client)


def test_unexpected_error_does_not_expose_credentials_in_response(client, caplog, web_client, crashing_login):
    state, start = crashing_login
    with caplog.at_level(logging.INFO):
        response = web_client(raise_server_exceptions=False).get(
            "/auth/callback", params={"state": state, "code": LOGIN_CODE},
        )

        assert response.status_code == 500
        assert_secret_free(caplog, start, response, *dashboard(client))

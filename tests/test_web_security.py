import base64

import pytest
from starlette.routing import Mount

from app import config


WEB_URL = "http://localhost:8000"
PUBLIC_URL = "https://scheduler.example.test"


def test_every_dashboard_route_requires_password(web_client, monkeypatch):
    from app import main

    monkeypatch.setattr(config, "PUBLIC_BASE_URL", PUBLIC_URL)
    (config.MEDIA / "public.jpg").write_bytes(b"public photo")
    client = web_client(authenticated=False)
    substitutions = {"name": "public.jpg", "job_id": 1, "page_id": "101"}
    seen = set()
    for route in main.app.routes:
        if isinstance(route, Mount):
            assert route.path == "/static", f"Add a real file to check under {route.path}"
            path, methods = "/static/app.js", {"GET", "HEAD"}
        else:
            path, methods = route.path.format(**substitutions), route.methods
        for method in sorted(methods):
            response = client.request(method, path)
            seen.add(path)
            if path in {"/health", "/media/public.jpg"}:
                assert response.status_code == 200, (method, path)
            else:
                assert response.status_code == 401, (method, path)
                assert response.headers["WWW-Authenticate"].startswith("Basic ")
    assert {"/static/app.js", "/health", "/media/public.jpg"} <= seen


@pytest.mark.parametrize("authorization", [
    pytest.param("Bearer fake-credentials", id="wrong-scheme"),
    pytest.param("Basic !!!", id="invalid-base64"),
    pytest.param("Basic ZGFzaGJvYXJk", id="no-colon"),
    pytest.param("Basic", id="no-credentials"),
    pytest.param("wrong-password", id="wrong-password"),
])
def test_bad_password_or_malformed_authorization_is_refused(web_client, authorization):
    if authorization == "wrong-password":
        authorization = "Basic " + base64.b64encode(b"dashboard:wrong-password").decode()
    response = web_client(authenticated=False).get("/api/pages", headers={"Authorization": authorization})

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("Basic ")


@pytest.mark.parametrize("origin_headers", [
    pytest.param({"Origin": "null"}, id="null"),
    pytest.param({"Origin": "https://another.example.test"}, id="different-host"),
    pytest.param({"Origin": "http://localhost:8001"}, id="different-port"),
    pytest.param({"Sec-Fetch-Site": "cross-site"}, id="cross-site-without-origin"),
])
def test_cross_origin_write_is_refused(client, add_account, origin_headers):
    page = add_account(slots="09:00")

    response = client.put(f"/api/pages/{page}/times", json={"times": "18:00"}, headers=origin_headers)

    assert response.status_code == 403
    assert client.get("/api/pages").json()[0]["times"] == ["09:00"]


@pytest.mark.parametrize("origin", [WEB_URL, PUBLIC_URL, None], ids=["local", "public", "same-origin-fetch"])
def test_dashboard_origin_can_write(client, add_account, monkeypatch, origin):
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", PUBLIC_URL)
    page = add_account()
    headers = {"Origin": origin} if origin else {"Sec-Fetch-Site": "same-origin"}

    response = client.put(f"/api/pages/{page}/times", json={"times": "18:00"}, headers=headers)

    assert response.status_code == 200
    assert client.get("/api/pages").json()[0]["times"] == ["18:00"]


@pytest.mark.parametrize("host", ["another.example.test", "localhost.another.example.test", "[broken"])
@pytest.mark.parametrize("path", ["/health", "/api/pages"])
def test_unapproved_host_is_refused_even_on_public_routes(client, host, path):
    assert client.get(path, headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("setting", ["REDIRECT_URI", "PUBLIC_BASE_URL"])
def test_configured_public_host_is_allowed(client, monkeypatch, setting):
    monkeypatch.setattr(config, setting, PUBLIC_URL)

    response = client.get("/api/pages", headers={"Host": "scheduler.example.test"})

    assert response.status_code == 200


@pytest.mark.parametrize("setting", ["REDIRECT_URI", "PUBLIC_BASE_URL"])
def test_public_configuration_requires_a_password_at_startup(web_client, monkeypatch, setting):
    monkeypatch.setattr(config, setting, PUBLIC_URL)
    monkeypatch.setattr(config, "DASHBOARD_PASSWORD", "")

    with pytest.raises(RuntimeError, match="DASHBOARD_PASSWORD"):
        with web_client(authenticated=False):
            pytest.fail("A publicly configured dashboard started without a password")


def test_media_serves_the_exact_public_filename_without_password(web_client, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", PUBLIC_URL)
    payload = b"public reel bytes"
    (config.MEDIA / "Real Name.mp4").write_bytes(payload)
    client = web_client(authenticated=False)

    response = client.get("/media/Real%20Name.mp4")
    assert response.status_code == 200
    assert response.content == payload
    head = client.head("/media/Real%20Name.mp4")
    assert head.status_code == 200
    assert head.headers["content-length"] == str(len(payload))
    assert head.content == b""


@pytest.mark.parametrize("name", [
    "SAMPLE.mp4", "sample", ".hidden.mp4", "%2ehidden.mp4", "%2e%2e",
    "%2e%2e%2fprivate.mp4", "nested%2fsample.mp4", "nested%252fsample.mp4",
])
def test_media_does_not_serve_nonmatching_or_private_names(web_client, monkeypatch, name):
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", PUBLIC_URL)
    (config.MEDIA / "sample.mp4").write_bytes(b"public")
    (config.MEDIA / ".hidden.mp4").write_bytes(b"hidden")
    (config.MEDIA.parent / "private.mp4").write_bytes(b"private")
    (config.MEDIA / "nested").mkdir()
    (config.MEDIA / "nested" / "sample.mp4").write_bytes(b"nested")
    client = web_client(authenticated=False)

    assert client.get(f"/media/{name}").status_code == 404


def test_media_is_off_without_public_base_url(web_client, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "")
    (config.MEDIA / "sample.mp4").write_bytes(b"local only")

    assert web_client(authenticated=False).get("/media/sample.mp4").status_code == 404


def test_request_through_a_proxy_needs_a_password(client, monkeypatch):
    """nginx passes on "Host: 127.0.0.1:8000" by default, so a public dashboard can look local to the app."""
    monkeypatch.setattr(config, "DASHBOARD_PASSWORD", "")

    response = client.get("/api/pages", headers={"Host": "127.0.0.1:8000", "X-Forwarded-For": "203.0.113.9"})

    assert response.status_code in (400, 401, 403)

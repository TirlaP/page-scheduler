import hmac
import json
import logging
import os
import socket
import sys
import threading
import time
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import ANY, patch

import pytest
import requests


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
APP_SECRET = "TESTSECRET-meta-not-a-real-secret-00"
PAGE_TOKEN = "TESTTOKEN-page-1-not-a-real-token-000000"
GRAPH = "https://graph.facebook.com/v27.0"

with TemporaryDirectory(prefix="scheduler-test-import-") as data_dir:
    with patch.dict(os.environ, {
        "META_APP_ID": "TESTAPP-id",
        "META_APP_SECRET": APP_SECRET,
        "META_LOGIN_CONFIG_ID": "",
        "REDIRECT_URI": "",
        "GRAPH_VERSION": "v27.0",
        "TIMEZONE": "America/New_York",
        "MAX_LATE_MINUTES": "60",
        "DASHBOARD_PASSWORD": "TESTPASSWORD-dashboard",
        "PUBLIC_BASE_URL": "",
        "DATA_DIR": data_dir,
    }), patch.object(sys, "dont_write_bytecode", True):
        from app import config, db, lease, meta, scheduling


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = []

    def block(operation):
        def blocked(*args, **kwargs):
            attempts.append(operation)
            raise AssertionError(f"Real network attempt through {operation}")

        return blocked

    for owner, name in (
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
    ):
        monkeypatch.setattr(owner, name, block(name))

    yield
    assert not attempts, f"Real network attempts through {attempts}"


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch, no_network):
    data = tmp_path / "data"
    monkeypatch.setattr(config, "DATA", data)
    monkeypatch.setattr(config, "MEDIA", data / "media")
    monkeypatch.setattr(config, "INBOX", data / "inbox")
    monkeypatch.setattr(config, "DB_PATH", data / "app.db")
    db.init()


class Clock:
    def __init__(self):
        self.set("2027-01-10T08:00:00-05:00")

    def set(self, iso_time):
        when = datetime.fromisoformat(iso_time)
        assert when.tzinfo is not None, "Use an explicit offset"
        self.timestamp = int(when.timestamp())

    def advance(self, seconds):
        self.timestamp += seconds

    def time(self):
        return self.timestamp

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    frozen = Clock()

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(frozen.time(), tz)

    # Replace the module references so unrelated libraries keep real time.
    monkeypatch.setattr(scheduling, "time", frozen)
    monkeypatch.setattr(scheduling, "datetime", FrozenDateTime)
    return frozen


@pytest.fixture(autouse=True)
def no_meta_sleep(monkeypatch):
    class NoWait:
        @staticmethod
        def sleep(seconds):
            pass

        def __getattr__(self, name):
            return getattr(time, name)

    monkeypatch.setattr(meta, "time", NoWait())


@dataclass
class Call:
    method: str
    url: str
    params: object
    data: object
    headers: object
    uploads: dict[str, bytes]


@dataclass
class Script:
    call: Call
    body: object
    status: int
    raw: bytes | None
    error: requests.RequestException | None
    during: object


class FakeMeta:
    def __init__(self):
        self.calls = []
        self.pending = deque()
        self.unexpected = []
        self.lock = threading.Lock()

    def expect(self, method, path, *, body=None, status=200, raw=None,
               error=None, during=None, params=ANY, data=ANY, headers=ANY, uploads=ANY):
        url = path if path.startswith("https://") else f"{GRAPH}/{path}"
        call = Call(method.upper(), url, params, data, headers, uploads)
        with self.lock:
            self.pending.append(Script(call, body, status, raw, error, during))

    def expect_graph(self, method, path, token, *, fields=None, **outcome):
        if fields is not None:
            auth = {
                "access_token": token,
                "appsecret_proof": hmac.digest(APP_SECRET.encode(), token.encode(), "sha256").hex(),
            }
            key = "params" if method == "GET" else "data"
            outcome.update({key: {**fields, **auth}})
            outcome.setdefault("data" if key == "params" else "params", None)
            outcome.setdefault("headers", None)
            outcome.setdefault("uploads", {})
        self.expect(method, path, **outcome)

    def request(self, method, url, *, params=None, data=None, headers=None, files=None, **kwargs):
        uploads = {}
        for name, part in (files or {}).items():
            stream = part[1] if isinstance(part, tuple) else part
            uploads[name] = stream.read() if hasattr(stream, "read") else stream
        if hasattr(data, "read"):
            uploads["body"] = data.read()
            data = None
        call = Call(method.upper(), url, params, data, headers, uploads)

        with self.lock:
            self.calls.append(call)
            call_number = len(self.calls)
            script = self.pending[0] if self.pending else None
            if script is None or call != script.call:
                # The worker may swallow AssertionError. Keep the mismatch for teardown.
                self.unexpected.append((call_number, call, script.call if script else None))
                raise AssertionError(f"Unexpected Meta request #{call_number}")
            self.pending.popleft()

        if script.during is not None:
            script.during()
        if script.error is not None:
            raise script.error
        response = requests.Response()
        response.status_code = script.status
        response.url = url
        response.headers["Content-Type"] = "application/json"
        response.encoding = "utf-8"
        response._content = script.raw if script.raw is not None else json.dumps(
            {} if script.body is None else script.body
        ).encode("utf-8")
        return response

    def verify(self):
        assert not self.unexpected, f"Unexpected Meta calls (number, actual, expected): {self.unexpected!r}"
        assert not self.pending, f"Unmade Meta calls: {[script.call for script in self.pending]!r}"


@pytest.fixture(autouse=True)
def fake_meta(monkeypatch, no_network):
    fake = FakeMeta()

    def intercept(session, method, url, **kwargs):
        return fake.request(method, url, **kwargs)

    monkeypatch.setattr(requests.sessions.Session, "request", intercept)
    yield fake
    fake.verify()


@pytest.fixture
def add_account(clock):
    def add(page_id="101", *, name="My Page", token=PAGE_TOKEN, ig_id="201", slots=""):
        with db.connect() as con:
            con.execute(
                "INSERT INTO accounts(page_id, name, page_token, ig_id, slots, connected_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (page_id, name, token, ig_id, slots, clock.time()),
            )
        return page_id

    return add


@pytest.fixture
def make_job(clock):
    def make(page_id, *, platform="facebook", caption="Test caption", files=(),
             due_at=None, status="scheduled"):
        with db.connect() as con:
            post_id = scheduling.create_post(
                con, page_ids=[page_id], platforms=[platform], caption=caption,
                files=list(files), when=clock.time() if due_at is None else due_at,
            )
            job_id = con.execute("SELECT id FROM jobs WHERE post_id=?", (post_id,)).fetchone()["id"]
            if status != "scheduled":
                con.execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))
        return job_id

    return make


@pytest.fixture
def get_job():
    def get(job_id):
        with db.connect() as con:
            return dict(con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    return get


@pytest.fixture
def web_client(monkeypatch, clock):
    from fastapi.testclient import TestClient

    with patch.object(sys, "dont_write_bytecode", True):
        from app import main

    monkeypatch.setattr(main, "time", clock)
    monkeypatch.setattr(main, "_notice", {})
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)  # the test client logs its own addresses
    monkeypatch.setattr(main.app.state, "lease", lease.Lease(), raising=False)

    with ExitStack() as cleanup:

        def make(*, authenticated=True, raise_server_exceptions=True):
            client = TestClient(main.app, base_url="http://localhost:8000",
                                follow_redirects=False,
                                raise_server_exceptions=raise_server_exceptions)
            cleanup.callback(client.close)
            if authenticated:
                client.auth = ("dashboard", config.DASHBOARD_PASSWORD)
            return client

        yield make


@pytest.fixture
def client(web_client):
    return web_client()

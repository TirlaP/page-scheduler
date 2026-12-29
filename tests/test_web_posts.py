from datetime import datetime
from io import BytesIO

import pytest
from PIL import Image

from app import config, db
from test_csv_import import WHEN, csv_text, snapshot


@pytest.fixture
def good_image():
    image = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(image, "PNG")
    return image.getvalue()


def fail_commit():
    # A deferred constraint lets every insert succeed and makes SQLite reject COMMIT.
    with db.connect() as con:
        con.executescript("""
            CREATE TABLE commit_check (
                account TEXT REFERENCES accounts(page_id) DEFERRABLE INITIALLY DEFERRED
            );
            CREATE TRIGGER reject_post_commit AFTER INSERT ON posts
            BEGIN
                INSERT INTO commit_check VALUES ('missing-account');
            END;
        """)


@pytest.mark.parametrize("route", ["posts", "import"])
@pytest.mark.parametrize("problem", ["bad-second-file", "unknown-page", "no-instagram", "commit"])
def test_failed_submission_leaves_database_and_media_intact(
    web_client, add_account, make_job, good_image, route, problem,
):
    page = add_account()
    unlinked = add_account("102", name="No Instagram", ig_id=None)
    make_job(page, caption="Previously scheduled")
    (config.MEDIA / "existing.jpg").write_bytes(b"existing media")
    before = snapshot()

    targets = [page]
    platform = "facebook"
    uploads = [("first.png", good_image)]
    if problem == "bad-second-file":
        uploads.append(("broken.png", b"not an image"))
    elif problem == "unknown-page":
        targets.append("missing-page")
    elif problem == "no-instagram":
        targets.append(unlinked)
        platform = "instagram"
    else:
        fail_commit()

    client = web_client(raise_server_exceptions=False)
    if route == "posts":
        response = client.post("/api/posts",
                               data={"pages": targets, "platforms": platform, "when": WHEN},
                               files=[("files", (name, data, "image/png")) for name, data in uploads])
    else:
        for name, data in uploads:
            (config.INBOX / name).write_bytes(data)
        text = csv_text(
            (WHEN, page, "facebook", "Good first row", uploads[0][0]),
            (WHEN, "|".join(targets), platform, "Second row", uploads[-1][0]),
        )
        response = client.post("/api/import", files={"file": ("posts.csv", text, "text/csv")})
        assert {file.name: file.read_bytes() for file in config.INBOX.iterdir()} == dict(uploads)

    expected = {"bad-second-file": "readable image", "unknown-page": "not connected",
                "no-instagram": "no linked Instagram", "commit": "Something went wrong"}
    assert response.status_code == (500 if problem == "commit" else 400)
    assert expected[problem] in response.json()["error"]
    assert snapshot() == before
    if problem == "commit":
        with db.connect() as con:
            assert con.execute("SELECT COUNT(*) FROM commit_check").fetchone()[0] == 0


@pytest.mark.parametrize("action", ["cancel", "reschedule", "retry"])
@pytest.mark.parametrize("status", ["scheduled", "publishing", "published", "failed", "unknown", "missed", "cancelled"])
def test_job_actions_enforce_status(
    client, add_account, make_job, get_job, clock, action, status,
):
    job_id = make_job(add_account(), status=status, due_at=clock.time() + 60)
    before = get_job(job_id)
    body = {"checked_page": True} if action == "retry" else {"when": WHEN}
    response = client.post(f"/api/jobs/{job_id}/{action}", json=body)
    allowed = status in ("failed", "unknown", "missed") if action == "retry" else status == "scheduled"

    if not allowed:
        assert response.status_code == 409
        assert get_job(job_id) == before
        return

    assert response.status_code == 200
    job = get_job(job_id)
    assert response.json()["id"] == job_id
    assert job["status"] == response.json()["status"] == ("cancelled" if action == "cancel" else "scheduled")
    if action == "retry":
        assert job["due_at"] == clock.time()
    elif action == "reschedule":
        assert job["due_at"] == int(datetime.fromisoformat(WHEN).replace(tzinfo=config.TZ).timestamp())
    else:
        assert job["due_at"] == before["due_at"]


@pytest.mark.parametrize("body", [{}, {"checked_page": False}], ids=["omitted", "false"])
def test_unknown_job_requires_explicit_page_check(client, add_account, make_job, get_job, body):
    job_id = make_job(add_account(), status="unknown")
    before = get_job(job_id)

    response = client.post(f"/api/jobs/{job_id}/retry", json=body)

    assert response.status_code == 409
    assert "confirm" in response.json()["error"]
    assert get_job(job_id) == before


def test_line_breaks_count_once_in_the_caption_limit(client, add_account):
    page = add_account()
    typed = "a" * 2100 + "\n" * 60 + "b" * 30  # 2190 characters, and the form shows "2190 of 2200"

    response = client.post(
        "/api/posts", data={"pages": page, "platforms": "instagram", "when": WHEN,
                            "caption": typed.replace("\n", "\r\n")},  # browsers send line breaks as CR LF
        files=[("files", ("reel.mp4", b"video", "video/mp4"))])

    assert response.status_code == 200, response.json()

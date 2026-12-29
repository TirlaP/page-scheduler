import csv
import io
import json
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from app import config, db, scheduling


COLUMNS = ("when", "pages", "platforms", "caption", "files")
WHEN = "2027-01-11 18:00"


def csv_text(*rows, columns=COLUMNS):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(columns)
    writer.writerows(rows)
    return stream.getvalue()


def snapshot():
    with db.connect() as con:
        posts = [dict(row) for row in con.execute("SELECT * FROM posts ORDER BY id")]
        jobs = [dict(row) for row in con.execute("SELECT * FROM jobs ORDER BY id")]
    media = {path.name: path.read_bytes() for path in config.MEDIA.iterdir()}
    return posts, jobs, media


def test_bad_last_row_rolls_back_posts_jobs_and_copied_media(add_account, make_job):
    page_id = add_account()
    make_job(page_id, caption="Previously scheduled")
    (config.MEDIA / "existing.mov").write_bytes(b"existing media")
    for name in ("first.mp4", "second.mp4", "bad-row.mp4"):
        (config.INBOX / name).write_bytes(name.encode())
    before = snapshot()

    with pytest.raises(scheduling.InputError, match=r"Row 4:.*Pick Facebook"):
        scheduling.import_csv(csv_text(
            (WHEN, page_id, "facebook", "Valid first row", "first.mp4"),
            (WHEN, page_id, "instagram", "Valid second row", "second.mp4"),
            (WHEN, page_id, "invalid", "Bad last row", "bad-row.mp4"),
        ))

    assert snapshot() == before
    assert {path.name for path in config.INBOX.iterdir()} == {"first.mp4", "second.mp4", "bad-row.mp4"}


def test_missing_columns(add_account):
    add_account()

    with pytest.raises(scheduling.InputError, match=r"missing these columns: files, when"):
        scheduling.import_csv(csv_text(("My Page", "facebook", "Text"),
                                       columns=("pages", "platforms", "caption")))

    assert snapshot() == ([], [], {})


def test_bom_quoted_caption_and_page_selectors(add_account):
    one = add_account(name="Page, One")
    two = add_account("102", name="Page Two")
    caption = 'First line, with "quotes"\nand a second line'
    imported = scheduling.import_csv("\ufeff" + csv_text(
        (WHEN, "pAgE, oNe", "facebook", caption, ""),
        (WHEN, two, "facebook", "By id", ""),
        (WHEN, "ALL", "facebook", "For all pages", ""),
    ))

    assert imported == 3
    posts, jobs, media = snapshot()
    assert [post["caption"] for post in posts] == [caption, "By id", "For all pages"]
    assert {job["page_id"] for job in jobs if job["post_id"] == posts[0]["id"]} == {one}
    assert {job["page_id"] for job in jobs if job["post_id"] == posts[1]["id"]} == {two}
    assert {job["page_id"] for job in jobs if job["post_id"] == posts[2]["id"]} == {one, two}
    assert len(jobs) == 4
    assert media == {}


def test_ambiguous_page_name_requires_id(add_account):
    add_account(name="Duplicate")
    add_account("102", name="duplicate")

    with pytest.raises(scheduling.InputError, match=r"Row 2:.*matches more than one page.*ID"):
        scheduling.import_csv(csv_text((WHEN, "duplicate", "facebook", "Only one page", "")))

    assert snapshot() == ([], [], {})


@pytest.mark.parametrize("filename", ["../x.mp4", "absolute", "sub/x.mp4", ".."])
def test_csv_rejects_non_basename_file_paths(add_account, filename):
    page = add_account()
    outside = config.INBOX.parent / "x.mp4"
    outside.write_bytes(b"outside inbox")
    (config.INBOX / "sub").mkdir()
    (config.INBOX / "sub" / "x.mp4").write_bytes(b"inbox subfolder")
    if filename == "absolute":
        filename = str(outside)

    with pytest.raises(scheduling.InputError, match=r"Row 2:.*inbox"):
        scheduling.import_csv(csv_text((WHEN, page, "facebook", "Invalid path", filename)))

    assert snapshot() == ([], [], {})


def test_empty_file_list_parts_do_not_lose_a_file(add_account):
    page = add_account()
    for name in ("x.jpg", "y.jpg"):
        Image.new("RGB", (16, 16), "blue").save(config.INBOX / name)

    assert scheduling.import_csv(csv_text((WHEN, page, "facebook", "Two photos", "|x.jpg|  |y.jpg|"))) == 1
    posts, _, media = snapshot()
    assert set(json.loads(posts[0]["files"])) == set(media)
    assert len(media) == 2


def test_unquoted_comma_never_schedules_a_post_without_its_photo(add_account):
    page = add_account()
    Image.new("RGB", (16, 16), "blue").save(config.INBOX / "photo1.jpg")

    # An ignored extra cell would send this out as text only.
    with pytest.raises(scheduling.InputError, match=r"Row 2\b"):
        scheduling.import_csv(f"when,pages,platforms,caption,files\n{WHEN},{page},facebook,Sale today,,photo1.jpg\n")

    assert snapshot() == ([], [], {})


def test_repeated_column_is_rejected(add_account):
    add_account(name="Page A")
    add_account("102", name="Page B")

    # DictReader keeps the last "pages" cell, so only Page B would get the post.
    with pytest.raises(scheduling.InputError):
        scheduling.import_csv(csv_text((WHEN, "Page A", "Page B", "facebook", "Text", ""),
                                       columns=("when", "pages", "pages", "platforms", "caption", "files")))

    assert snapshot() == ([], [], {})


def test_unclosed_quote_does_not_swallow_the_next_rows(add_account):
    page = add_account()
    text = ("when,pages,platforms,caption,files\n"
            f'{WHEN},{page},facebook,"First post,\n'
            f"{WHEN},{page},facebook,Second post,\n")

    # A lenient parser makes one post whose caption contains the whole second row.
    with pytest.raises(scheduling.InputError):
        scheduling.import_csv(text)

    assert snapshot() == ([], [], {})


def test_date_without_a_time_is_rejected(add_account):
    page = add_account()

    # Read as midnight, this post would go out at 00:00 without anyone having chosen that.
    with pytest.raises(scheduling.InputError):
        scheduling.import_csv(csv_text(("2027-01-15", page, "facebook", "No time given", "")))


def test_unparseable_csv_is_an_input_error(add_account):
    page = add_account()

    # csv.Error is not something the web app can show as a normal message.
    with pytest.raises(scheduling.InputError):
        scheduling.import_csv(f"when,pages,platforms,caption,files\r{WHEN},{page},facebook,Old Mac line ends,\r")


def test_repository_example_csv(add_account):
    one = add_account(slots="09:00,18:00")
    two = add_account("102", name="Another Page", slots="10:00")
    video = b"example video bytes"
    (config.INBOX / "reel1.mp4").write_bytes(video)
    for name in ("photo1.jpg", "photo2.jpg"):
        Image.new("RGB", (16, 16), "blue").save(config.INBOX / name)
    example = Path(__file__).resolve().parents[1] / "examples" / "posts.csv"

    assert scheduling.import_csv(example.read_text(encoding="utf-8")) == 4

    posts, jobs, media = snapshot()
    assert [post["kind"] for post in posts] == ["reel", "image", "image", "text"]
    assert [post["caption"] for post in posts] == [
        "A reel at a fixed time", "A photo in the next free slot", "A carousel",
        "Just a text post on every page",
    ]
    reel_files, photo_files, carousel_files, text_files = [json.loads(post["files"]) for post in posts]
    assert [len(files) for files in (reel_files, photo_files, carousel_files, text_files)] == [1, 1, 2, 0]
    assert media[reel_files[0]] == video
    assert set(media) == set(reel_files + photo_files + carousel_files)
    assert {(job["post_id"], job["page_id"], job["platform"], job["due_at"]) for job in jobs} == {
        (posts[index]["id"], page, platform, int(datetime.fromisoformat(when).timestamp()))
        for index, page, platform, when in (
            (0, one, "facebook", "2035-01-15T18:00:00-05:00"),
            (0, one, "instagram", "2035-01-15T18:00:00-05:00"),
            (1, one, "facebook", "2027-01-10T09:00:00-05:00"),
            (1, one, "instagram", "2027-01-10T09:00:00-05:00"),
            (2, one, "instagram", "2027-01-10T18:00:00-05:00"),
            (3, one, "facebook", "2027-01-11T09:00:00-05:00"),
            (3, two, "facebook", "2027-01-10T10:00:00-05:00"),
        )
    }

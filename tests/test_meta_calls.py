import json

import pytest

from app import config, meta


PAGE = "101"
IG = "201"
TOKEN = "TESTTOKEN-page-1-not-a-real-token-000000"
CAPTION = "A caption, with punctuation\nand a second line."
PUBLIC_URL = "https://scheduler.example.test"


def write_media(name, content):
    path = config.MEDIA / name
    path.write_bytes(content)
    return path


def test_facebook_text(fake_meta):
    fake_meta.expect_graph("POST", f"{PAGE}/feed", TOKEN, fields={"message": CAPTION},
                           body={"id": "fb-post"})

    assert meta.facebook(PAGE, TOKEN, "text", CAPTION, []) == "fb-post"


def test_facebook_single_image(fake_meta):
    content = b"\x00single-photo\xff"
    photo = write_media("single.jpg", content)
    fake_meta.expect_graph("POST", f"{PAGE}/photos", TOKEN, fields={"caption": CAPTION},
                           uploads={"source": content}, body={"id": "photo", "post_id": "fb-post"})

    assert meta.facebook(PAGE, TOKEN, "image", CAPTION, [photo]) == "fb-post"


def test_facebook_multi_image(fake_meta):
    photos = []
    for name, remote_id, content in (
        ("z-first.jpg", "photo-first", b"first image"),
        ("a-second.jpg", "photo-second", b"second image"),
        ("m-third.jpg", "photo-third", b"third image"),
    ):
        photos.append(write_media(name, content))
        fake_meta.expect_graph("POST", f"{PAGE}/photos", TOKEN, fields={"published": "false"},
                               uploads={"source": content}, body={"id": remote_id})

    fake_meta.expect_graph(
        "POST", f"{PAGE}/feed", TOKEN,
        fields={
            "message": CAPTION,
            "attached_media[0]": json.dumps({"media_fbid": "photo-first"}),
            "attached_media[1]": json.dumps({"media_fbid": "photo-second"}),
            "attached_media[2]": json.dumps({"media_fbid": "photo-third"}),
        },
        body={"id": "fb-album-post"},
    )

    assert meta.facebook(PAGE, TOKEN, "image", CAPTION, photos) == "fb-album-post"


def expect_video_upload(fake_meta, url, content):
    fake_meta.expect(
        "POST", url, params=None, data=None, uploads={"body": content},
        headers={"Authorization": f"OAuth {TOKEN}", "offset": "0", "file_size": str(len(content))},
        body={"success": True},
    )


def test_facebook_reel(fake_meta):
    content = b"\x00facebook reel\xff"
    reel = write_media("video.mp4", content)
    fake_meta.expect_graph("POST", f"{PAGE}/video_reels", TOKEN, fields={"upload_phase": "start"},
                           body={"video_id": "fb-video"})
    expect_video_upload(fake_meta, "https://rupload.facebook.com/video-upload/v27.0/fb-video", content)
    fake_meta.expect_graph(
        "POST", f"{PAGE}/video_reels", TOKEN,
        fields={"upload_phase": "finish", "video_id": "fb-video", "video_state": "PUBLISHED",
                "description": CAPTION},
        body={"success": True},
    )
    for status in (
        {"published": False, "status": {"publishing_phase": {"status": "in_progress"}}},
        {"published": True, "post_id": "fb-reel-post"},
    ):
        fake_meta.expect_graph("GET", "fb-video", TOKEN, fields={"fields": "status,published,post_id"},
                               body=status)

    assert meta.facebook(PAGE, TOKEN, "reel", CAPTION, [reel]) == "fb-reel-post"


def expect_instagram_ready(fake_meta, container, status="FINISHED"):
    fake_meta.expect_graph("GET", container, TOKEN, fields={"fields": "status_code,status"},
                           body={"status_code": status})


def expect_instagram_publish(fake_meta, container, remote_id):
    fake_meta.expect_graph("POST", f"{IG}/media_publish", TOKEN, fields={"creation_id": container},
                           body={"id": remote_id})


def test_instagram_single_image_via_unpublished_photo(fake_meta):
    content = b"image for Instagram"
    photo = write_media("one.jpg", content)
    small_url = "https://images.example.test/small.jpg"
    large_url = "https://images.example.test/large.jpg"
    fake_meta.expect_graph("POST", f"{PAGE}/photos", TOKEN, fields={"published": "false"},
                           uploads={"source": content}, body={"id": "hidden-photo"})
    fake_meta.expect_graph("GET", "hidden-photo", TOKEN, fields={"fields": "images"},
                           body={"images": [{"width": 2000, "source": large_url},
                                            {"width": 200, "source": small_url}]})
    fake_meta.expect_graph("POST", f"{IG}/media", TOKEN,
                           fields={"image_url": large_url, "caption": CAPTION}, body={"id": "container"})
    expect_instagram_ready(fake_meta, "container")
    expect_instagram_publish(fake_meta, "container", "ig-photo")

    assert meta.instagram(IG, PAGE, TOKEN, "image", CAPTION, [photo]) == "ig-photo"


def test_instagram_single_image_via_public_url(fake_meta, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", PUBLIC_URL)
    photo = write_media("one.jpg", b"served at public URL")
    fake_meta.expect_graph("POST", f"{IG}/media", TOKEN,
                           fields={"image_url": f"{PUBLIC_URL}/media/one.jpg", "caption": CAPTION},
                           body={"id": "container"})
    expect_instagram_ready(fake_meta, "container", "IN_PROGRESS")
    expect_instagram_ready(fake_meta, "container")
    expect_instagram_publish(fake_meta, "container", "ig-photo")

    assert meta.instagram(IG, PAGE, TOKEN, "image", CAPTION, [photo]) == "ig-photo"


def test_instagram_carousel(fake_meta, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", PUBLIC_URL)
    photos = []
    for name, child in (("z.jpg", "child-z"), ("a.jpg", "child-a"), ("m.jpg", "child-m")):
        photos.append(write_media(name, name.encode()))
        fake_meta.expect_graph(
            "POST", f"{IG}/media", TOKEN,
            fields={"image_url": f"{PUBLIC_URL}/media/{name}", "is_carousel_item": "true"},
            body={"id": child},
        )
        expect_instagram_ready(fake_meta, child)
    fake_meta.expect_graph("POST", f"{IG}/media", TOKEN,
                           fields={"media_type": "CAROUSEL", "children": "child-z,child-a,child-m",
                                   "caption": CAPTION},
                           body={"id": "carousel"})
    expect_instagram_ready(fake_meta, "carousel")
    expect_instagram_publish(fake_meta, "carousel", "ig-carousel")

    assert meta.instagram(IG, PAGE, TOKEN, "image", CAPTION, photos) == "ig-carousel"


@pytest.mark.parametrize("returned_uri", [True, False], ids=["meta-uri", "fallback-uri"])
def test_instagram_reel_resumable_upload(fake_meta, returned_uri):
    content = b"\x00instagram reel\xff"
    reel = write_media("video.mov", content)
    url = "https://rupload.facebook.com/ig-api-upload/v27.0/ig-container"
    response = {"id": "ig-container"}
    if returned_uri:
        url = "https://rupload.facebook.com/ig-api-upload/v27.0/session-from-meta"
        response["uri"] = url
    fake_meta.expect_graph(
        "POST", f"{IG}/media", TOKEN,
        fields={"media_type": "REELS", "upload_type": "resumable", "caption": CAPTION},
        body=response,
    )
    expect_video_upload(fake_meta, url, content)
    expect_instagram_ready(fake_meta, "ig-container")
    expect_instagram_publish(fake_meta, "ig-container", "ig-reel")

    assert meta.instagram(IG, PAGE, TOKEN, "reel", CAPTION, [reel]) == "ig-reel"

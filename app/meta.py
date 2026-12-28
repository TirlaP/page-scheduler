"""Everything that talks to Meta. There is no delete call in here on purpose."""
import hashlib
import hmac
import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

from . import config

GRAPH = f"https://graph.facebook.com/{config.GRAPH_VERSION}"
SCOPES = [
    "pages_show_list",
    "pages_read_engagement",
    "pages_manage_posts",
    "instagram_basic",
    "instagram_content_publish",
    "business_management",  # pages that sit inside a business portfolio
]
POLL_SECONDS = 10
POLL_TRIES = 60


class MetaError(Exception):
    """Meta said no, or we never got to the publishing step. Safe to retry."""

    def __init__(self, text: str, code: int | None = None):
        super().__init__(text)
        self.code = code


class UncertainError(Exception):
    """The publishing call was sent and we don't know the result. May be live."""


def _proof(token: str) -> dict:
    if not config.APP_SECRET:
        return {}
    digest = hmac.new(config.APP_SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()
    return {"appsecret_proof": digest}


def _call(method: str, path: str, token: str = "", *, publishes: bool = False, files=None, timeout=120, **fields) -> dict:
    fields = {k: v for k, v in fields.items() if v not in (None, "")}
    if token:
        fields |= {"access_token": token, **_proof(token)}
    where = {"params": fields} if method == "GET" else {"data": fields}
    try:
        resp = requests.request(method, f"{GRAPH}/{path}", files=files, timeout=timeout, **where)
    except requests.RequestException as exc:
        # Never include str(exc): it can contain the URL with the token in it.
        message = f"Network problem talking to Meta ({type(exc).__name__})"
        raise (UncertainError if publishes else MetaError)(message) from None
    return _read(resp, publishes)


def _safe(text) -> str:
    """Meta repeats a bad token in its error text. Take out anything that looks like one."""
    return re.sub(r"[\w|-]{30,}", "[hidden]", str(text))


def _read(resp, publishes: bool = False) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if resp.ok and "error" not in body:
        return body
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    text = _safe(error.get("error_user_msg") or error.get("message") or f"HTTP {resp.status_code}")
    code = f" (code {error['code']})" if error.get("code") else ""
    # Meta also sends its own server errors as HTTP 400, with codes -1, 1 and 2.
    if publishes and (resp.status_code >= 500 or resp.status_code == 408 or error.get("code") in (-1, 1, 2)):
        raise UncertainError(f"Meta had a server error while posting: {text}{code}")
    raise MetaError(f"{text}{code}", error.get("code"))


# ---- connecting accounts ---------------------------------------------------

def login_url(state: str) -> str:
    query = {
        "client_id": config.APP_ID,
        "redirect_uri": config.REDIRECT_URI,
        "response_type": "code",
        "state": state,
    }
    if config.LOGIN_CONFIG_ID:
        query["config_id"] = config.LOGIN_CONFIG_ID
    else:
        query["scope"] = ",".join(SCOPES)
    return f"https://www.facebook.com/{config.GRAPH_VERSION}/dialog/oauth?{urlencode(query)}"


def token_from_code(code: str) -> str:
    return _call("GET", "oauth/access_token", client_id=config.APP_ID, client_secret=config.APP_SECRET,
                 redirect_uri=config.REDIRECT_URI, code=code)["access_token"]


def long_lived(token: str) -> str:
    return _call("GET", "oauth/access_token", grant_type="fb_exchange_token", client_id=config.APP_ID,
                 client_secret=config.APP_SECRET, fb_exchange_token=token)["access_token"]


def list_pages(user_token: str) -> list[dict]:
    pages, after = [], ""
    for _ in range(100):
        body = _call("GET", "me/accounts", user_token, limit=100, after=after,
                     fields="id,name,access_token,instagram_business_account{id,username}")
        for page in body.get("data", []):
            if page.get("access_token"):
                ig = page.get("instagram_business_account") or {}
                pages.append({"page_id": page["id"], "name": page["name"], "page_token": page["access_token"],
                              "ig_id": ig.get("id"), "ig_name": ig.get("username")})
        paging = body.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after", "")
        if not paging.get("next") or not after:
            break
    return pages


# ---- Facebook --------------------------------------------------------------

def _upload(url: str, token: str, path: Path) -> None:
    headers = {"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(path.stat().st_size)}
    try:
        with path.open("rb") as fh:
            resp = requests.post(url, headers=headers, data=fh, timeout=900)
    except requests.RequestException as exc:
        raise MetaError(f"Video upload failed ({type(exc).__name__})") from None
    _read(resp)


def _hidden_photo(page_id: str, token: str, path: Path) -> str:
    with path.open("rb") as fh:
        return _call("POST", f"{page_id}/photos", token, files={"source": fh}, published="false")["id"]


def reel_state(video_id: str, token: str) -> tuple[str, str]:
    """What Meta says about a reel, and its post ID.

    published, failed, processing, or waiting (Meta has the video but hasn't begun publishing it).
    """
    try:
        body = _call("GET", video_id, token, fields="status,published,post_id")
    except MetaError as exc:
        if exc.code != 100:  # 100 = Meta doesn't accept the request, for example an unknown field
            raise
        body = _call("GET", video_id, token, fields="status")  # the only field in Meta's reference
    status = body.get("status") if isinstance(body.get("status"), dict) else {}
    phases = [status.get(f"{name}_phase") or {} for name in ("uploading", "processing", "publishing")]
    if body.get("published") or phases[2].get("publish_status") == "published":
        return "published", body.get("post_id") or video_id
    if status.get("video_status") in ("error", "expired") or any(p.get("status") == "error" for p in phases):
        return "failed", ""
    if status.get("video_status") == "processing" or any(p.get("status") == "in_progress" for p in phases[1:]):
        return "processing", ""
    return "waiting", ""


def facebook(page_id: str, token: str, kind: str, caption: str, files: list[Path], started=None) -> str:
    """started is called with the video ID as soon as Meta gives a reel one."""
    if kind == "text":
        return _call("POST", f"{page_id}/feed", token, publishes=True, message=caption)["id"]
    if kind == "image" and len(files) == 1:
        with files[0].open("rb") as fh:
            body = _call("POST", f"{page_id}/photos", token, publishes=True, files={"source": fh}, caption=caption)
        return body.get("post_id") or body["id"]
    if kind == "image":
        photos = [_hidden_photo(page_id, token, f) for f in files]
        media = {f"attached_media[{i}]": json.dumps({"media_fbid": p}) for i, p in enumerate(photos)}
        return _call("POST", f"{page_id}/feed", token, publishes=True, message=caption, **media)["id"]

    video_id = _call("POST", f"{page_id}/video_reels", token, upload_phase="start")["video_id"]
    if started:
        started(video_id)
    _upload(f"https://rupload.facebook.com/video-upload/{config.GRAPH_VERSION}/{video_id}", token, files[0])
    _call("POST", f"{page_id}/video_reels", token, publishes=True, upload_phase="finish",
          video_id=video_id, video_state="PUBLISHED", description=caption)
    for _ in range(POLL_TRIES):
        try:
            state, post_id = reel_state(video_id, token)
        except MetaError:
            state, post_id = "waiting", ""  # already submitted, a failed status check is not a failed post
        if state == "published":
            return post_id
        if state == "failed":
            raise MetaError("Facebook could not process this video")
        time.sleep(POLL_SECONDS)
    raise UncertainError("Facebook has the reel but is still working on it, so it may still appear")


# ---- Instagram -------------------------------------------------------------

def _image_url(page_id: str, token: str, path: Path) -> str:
    """Instagram only takes images from a public link."""
    if config.PUBLIC_BASE_URL:
        return f"{config.PUBLIC_BASE_URL}/media/{path.name}"
    photo = _hidden_photo(page_id, token, path)
    sizes = _call("GET", photo, token, fields="images").get("images") or []
    if not sizes:
        raise MetaError("Facebook returned no link for this image. Set PUBLIC_BASE_URL instead.")
    return max(sizes, key=lambda s: s.get("width", 0))["source"]


def _wait_ready(container: str, token: str) -> None:
    for _ in range(POLL_TRIES):
        body = _call("GET", container, token, fields="status_code,status")
        if body.get("status_code") == "FINISHED":
            return
        if body.get("status_code") in ("ERROR", "EXPIRED"):
            raise MetaError(f"Instagram could not process this file: {_safe(body.get('status', 'no reason given'))}")
        time.sleep(POLL_SECONDS)
    raise MetaError("Instagram took too long to process this file. Nothing was posted.")


def instagram(ig_id: str, page_id: str, token: str, kind: str, caption: str, files: list[Path]) -> str:
    def container(**fields) -> dict:
        return _call("POST", f"{ig_id}/media", token, **fields)

    if kind == "reel":
        made = container(media_type="REELS", upload_type="resumable", caption=caption)
        url = made.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{config.GRAPH_VERSION}/{made['id']}"
        _upload(url, token, files[0])
    elif len(files) == 1:
        made = container(image_url=_image_url(page_id, token, files[0]), caption=caption)
    else:
        children = []
        for path in files:
            child = container(image_url=_image_url(page_id, token, path), is_carousel_item="true")["id"]
            _wait_ready(child, token)
            children.append(child)
        made = container(media_type="CAROUSEL", children=",".join(children), caption=caption)
    _wait_ready(made["id"], token)
    return _call("POST", f"{ig_id}/media_publish", token, publishes=True, creation_id=made["id"])["id"]

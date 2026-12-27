"""Turns Instagram's description of a post into the record that is archived.

Only the fields named here are kept. Instagram's answer also says things about
the person doing the archiving (what they liked, whom they follow, which
friends liked the post). Those must never end up in an archive that may be
shared or published, so nothing is copied over wholesale.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, List, Optional
from urllib.parse import urlsplit, urlunsplit


class Unreadable(Exception):
    """This post cannot be archived; the message says why."""


class Gone(Unreadable):
    """The post was deleted or hidden since it was saved. Nothing is wrong."""


def utc(timestamp: Any) -> Optional[str]:
    try:
        moment = datetime.fromtimestamp(int(timestamp), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def public_url(url: str) -> str:
    """The file's address without its signature, which is tied to a session."""
    s = urlsplit(url)
    return urlunsplit((s.scheme, s.netloc, s.path, "", ""))


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _person(user: Any) -> dict:
    user = _dict(user)
    return {"username": str(user.get("username") or "") or None,
            "name": str(user.get("full_name") or "") or None,
            "id": str(user.get("pk") or user.get("id") or "") or None}


def _best_image(item: dict) -> Optional[dict]:
    options = [c for c in _dict(item.get("image_versions2")).get("candidates") or []
               if isinstance(c, dict) and c.get("url")]
    w, h = item.get("original_width"), item.get("original_height")
    if w and h:
        # Some versions are cropped to a square. Prefer the full frame.
        whole = [c for c in options if c.get("width") and c.get("height")
                 and abs(c["width"] / c["height"] - w / h) < 0.02 * w / h]
        options = whole or options
    return max(options, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0), default=None)


def _best_video(item: dict) -> Optional[dict]:
    options = [v for v in item.get("video_versions") or [] if isinstance(v, dict) and v.get("url")]
    return max(options, key=lambda v: (v.get("width") or 0) * (v.get("height") or 0), default=None)


def _media(item: dict, number: int) -> List[dict]:
    """The files to save for one photo or video."""
    video, image = _best_video(item), _best_image(item)
    # A photo with music added also comes as a video of the still image.
    still = item.get("original_media_type") == 1 and image is not None
    base = {"number": number, "alt": item.get("accessibility_caption") or None}
    files = []
    if video and not still:
        files.append({**base, "role": "video", "url": video["url"], "width": video.get("width"),
                      "height": video.get("height"), "seconds": item.get("video_duration")})
        if image:
            files.append({**base, "role": "cover", "url": image["url"],
                          "width": image.get("width"), "height": image.get("height")})
    elif item.get("media_type") == 2 and not still:
        raise Unreadable("Instagram did not provide the video.")
    elif image:
        files.append({**base, "role": "photo", "url": image["url"],
                      "width": image.get("width"), "height": image.get("height")})
    else:
        raise Unreadable("Instagram did not provide the photo.")
    return files


def _audio(raw: dict) -> Optional[dict]:
    clips = _dict(raw.get("clips_metadata"))
    music = _dict(clips.get("music_info")) or _dict(_dict(raw.get("music_metadata")).get("music_info"))
    song = _dict(music.get("music_asset_info"))
    if song.get("title"):
        return {"title": song["title"], "artist": song.get("display_artist"), "original": False}
    sound = _dict(clips.get("original_sound_info"))
    if sound:
        return {"title": sound.get("original_audio_title"),
                "artist": _dict(sound.get("ig_artist")).get("username"), "original": True}
    return None


def _tagged(raw: dict) -> List[str]:
    names = []
    for item in [raw, *(raw.get("carousel_media") or [])]:
        for tag in _dict(_dict(item).get("usertags")).get("in") or []:
            name = _dict(_dict(tag).get("user")).get("username")
            if isinstance(name, str) and name and name not in names:
                names.append(name)
    return names


def read_post(raw: dict) -> dict:
    """The archive record for one post, with `media` listing what to download."""
    if not any(raw.get(k) for k in ("code", "image_versions2", "carousel_media")):
        raise Gone("Instagram no longer shows this post.")
    code = raw.get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{5,64}", code):
        raise Unreadable("Instagram did not give this post's address.")
    posted = utc(raw.get("taken_at"))
    if not posted:
        raise Unreadable("Instagram did not say when this was posted.")
    reel = raw.get("product_type") == "clips"
    children = raw.get("carousel_media") or [raw]
    location = _dict(raw.get("location"))
    author = _dict(raw.get("user")) or _dict(raw.get("owner"))
    hidden = bool(raw.get("like_and_view_counts_disabled"))
    media = [f for n, item in enumerate(children, 1) for f in _media(item, n)]
    return {
        "shortcode": code,
        "url": f"https://www.instagram.com/{'reel' if reel else 'p'}/{code}/",
        "kind": "reel" if reel else "post",
        "posted_at": posted,
        "author": {**_person(author), "private_account": bool(author.get("is_private")),
                   "verified": bool(author.get("is_verified"))},
        "coauthors": [_person(u) for u in raw.get("coauthor_producers") or []],
        "caption": str(_dict(raw.get("caption")).get("text") or ""),
        "caption_edited": bool(raw.get("caption_is_edited")),
        "tagged": _tagged(raw),
        "location": {"name": location.get("name"), "latitude": location.get("lat"),
                     "longitude": location.get("lng")} if location else None,
        "audio": _audio(raw),
        "paid_partnership": bool(raw.get("is_paid_partnership")),
        "likes": None if hidden else _number(raw.get("like_count")),
        "comments": _number(raw.get("comment_count")),
        "plays": _number(raw.get("play_count") or raw.get("ig_play_count") or raw.get("view_count")),
        "media": media,
    }

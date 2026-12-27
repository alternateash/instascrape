"""Understands what Instagram's page of one account asks for, and is told.

The page asks for the account's posts twelve at a time. InstaScrape reads the
first answer as the page receives it, then repeats the page's own request for
the posts that follow, as the page does when someone scrolls. Nothing is asked
for in any other way, so an account is only ever shown as far as the signed-in
person may see it.
"""

from __future__ import annotations

import heapq
import json
import re
from typing import Any, Iterable, Iterator, List, NamedTuple, Optional
from urllib.parse import parse_qsl, urlencode, urlparse

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
NOT_NAMES = {"accounts", "about", "api", "challenge", "developer", "direct", "explore", "legal",
             "p", "reel", "reels", "share", "stories", "tv", "web"}


class Tab(NamedTuple):
    path: str
    asks: str      # part of the name the page gives its request
    told: str      # part of the name of the list in the answer


POSTS = Tab("", "ProfilePostsTab", "user_timeline")
REELS = Tab("reels/", "ProfileReelsTab", "clips__user")


def read_name(text: str) -> Optional[str]:
    """The account in "@name", "name" or a link to its page."""
    text = text.strip()
    if "/" in text:
        parts = urlparse(text if "://" in text else "https://" + text)
        if (parts.hostname or "").lower() not in ("instagram.com", "www.instagram.com", "m.instagram.com"):
            return None
        text = parts.path.strip("/").split("/")[0]
    name = text.lstrip("@").lower()
    return name if re.fullmatch(r"[a-z0-9._]{1,30}", name) and name not in NOT_NAMES else None


def every_dict(value: Any) -> Iterator[dict]:
    waiting = [value]
    while waiting:
        value = waiting.pop()
        if isinstance(value, dict):
            yield value
            waiting.extend(value.values())
        elif isinstance(value, list):
            waiting.extend(value)


def find_user(name: str, data: Any) -> dict:
    """Everything the data says about one account, in one place."""
    user: dict = {}
    for d in every_dict(data):
        if str(d.get("username") or "").lower() == name and (d.get("pk") or d.get("id")):
            user.update({k: v for k, v in d.items() if v is not None})
    return user


def find_post(code: str, data: Any) -> Optional[dict]:
    """The fullest description of one post in the data."""
    found = [d for d in every_dict(data) if d.get("code") == code and d.get("taken_at")
             and (d.get("video_versions") or d.get("image_versions2") or d.get("carousel_media"))]
    return max(found, key=len, default=None)


def loads(text: str) -> Any:
    """Some answers start with a line that is not part of the data."""
    try:
        return json.loads(text[text.index("{"):] if text.startswith("for (") else text)
    except ValueError:
        return None


class Request:
    """A request the page made itself, which can be repeated for a later part."""

    def __init__(self, sent: dict):
        self.url: str = sent["url"]
        # Browsers add the others themselves, and do not let a page set them.
        self.headers = {k: v for k, v in sent.get("headers", {}).items()
                        if k.lower().startswith("x-") or k.lower() == "content-type"}
        self.form = dict(parse_qsl(sent.get("postData") or "", keep_blank_values=True))
        self.name = self.form.get("fb_api_req_friendly_name", "")
        variables = loads(self.form.get("variables", ""))
        self.variables: dict = variables if isinstance(variables, dict) else {}
        self.after: Optional[str] = self.variables.get("after") or None

    def for_part(self, after: Optional[str]) -> dict:
        variables = json.dumps({**self.variables, "after": after}, separators=(",", ":"))
        return {"url": self.url, "headers": self.headers,
                "body": urlencode({**self.form, "variables": variables})}


class Part(NamedTuple):
    """Up to twelve posts, and where the next ones start."""
    items: List[dict]
    next: Optional[str]


def read_part(data: Any, tab: Tab, asked: str) -> Optional[Part]:
    """The list in an answer, or None if the answer is about something else."""
    data = data.get("data") if isinstance(data, dict) else None
    for key, value in (data.items() if isinstance(data, dict) else ()):
        if not isinstance(value, dict) or not (tab.asks in asked or tab.told in key):
            continue
        for one in (value, *value.values()):
            if isinstance(one, dict) and isinstance(one.get("edges"), list):
                nodes = [e.get("node") for e in one["edges"] if isinstance(e, dict)]
                items = [n.get("media") if isinstance(n.get("media"), dict) else n
                         for n in nodes if isinstance(n, dict)]
                info = one.get("page_info") or {}
                return Part(items, info.get("end_cursor") if info.get("has_next_page") else None)
    return None


def is_reel(post: dict) -> bool:
    return post.get("product_type") == "clips"


def is_brief(post: dict) -> bool:
    """The Reels tab only names its reels. Their own pages say the rest."""
    return bool(post.get("code")) and not (post.get("taken_at") and (post.get("video_versions") or not is_reel(post)))


def made_at(post: dict) -> float:
    """When a post was published or, if that is not said, when it was made.

    Every post's number starts with that moment. It is never later than the
    publication, but can be weeks earlier for a post that was scheduled.
    """
    if post.get("taken_at"):
        return float(post["taken_at"])
    number = str(post.get("pk") or post.get("id") or "").split("_")[0]
    if number.isdigit():
        value = int(number)
    else:
        value = 0
        code = str(post.get("code") or "")
        for letter in code[:-28] if len(code) > 28 else code:  # private posts have a longer code
            value = value * 64 + max(0, ALPHABET.find(letter))
    return (value >> 23) / 1000 + 1314220021.721


def _unpinned(posts: Iterable[dict]) -> Iterator[dict]:
    """Pinned posts come first on Instagram. Put them back where they belong."""
    held: List[dict] = []
    for post in posts:
        if post.get("timeline_pinned_user_ids") or post.get("clips_tab_pinned_user_ids"):
            held.append(post)
            held.sort(key=made_at)
            continue
        while held and made_at(held[-1]) > made_at(post):
            yield held.pop()
        yield post
    yield from reversed(held)


def newest_first(*lists: Iterable[dict]) -> Iterator[dict]:
    """One list out of several that overlap, each post once."""
    seen = set()
    for post in heapq.merge(*map(_unpinned, lists), key=lambda p: -made_at(p)):
        code = post.get("code")
        if not code or code not in seen:
            seen.add(code)
            yield post

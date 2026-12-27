"""One unattended run: from "Begin" until everything chosen has been saved.

Posts are fetched one at a time, with pauses, and never in parallel. The run
waits out a lost connection, and stops at the first sign that Instagram wants
it to. What was saved stays saved: the next run continues from there.
"""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set

from .account import is_brief, made_at
from .archive import Archive, NotMedia
from .browser import BrowserGone, FetchFailed, Stopped
from .instagram import EVERYTHING, Changed, Instagram, InstagramStop, NotFound, Offline, SlowDown
from .posts import Gone, Unreadable, read_post, utc

UNSORTED = "Not in a collection"
TOO_MANY_FAILURES = 8  # in a row: something is wrong, so stop asking
# An account's posts come newest first, but people can move some of them. So the
# rest is only left out after this many in a row from before the chosen dates.
PAST_THE_DATES = 36


@dataclass
class Choice:
    collections: List[dict]        # [{id, name}]; ignored for everything
    everything: bool = False
    account: Optional[dict] = None  # {id, username}, instead of collections
    kind: str = "both"             # of an account: "posts", "reels" or "both"
    only_new: bool = False         # leave out what is anywhere in the archive
    since: str = ""                # YYYY-MM-DD, inclusive, by the date posted (UTC)
    until: str = ""
    first: int = 1                 # 1 is the most recently saved, or posted
    last: Optional[int] = None

    def by_date(self, posted_at: str) -> bool:
        day = posted_at[:10]
        return (not self.since or day >= self.since) and (not self.until or day <= self.until)

    def by_position(self, position: int) -> bool:
        return position >= self.first and (self.last is None or position <= self.last)


@dataclass
class Pace:
    """Seconds. Deliberately unhurried, to be a light guest on Instagram."""
    between_posts: float = 3
    between_pages: float = 5
    rest_after: int = 40           # posts
    rest: float = 45
    reconnect: float = 30
    reconnect_tries: int = 20


@dataclass
class Progress:
    looked: int = 0
    saved: int = 0
    already: int = 0
    missed: List[dict] = field(default_factory=list)
    collection: str = ""
    current: str = ""
    waiting: str = ""              # "", "rest" or "connection"
    ended: str = ""                # "", "finished", "stopped" or an InstagramStop.kind
    detail: str = ""


class Runner:
    def __init__(self, instagram: Instagram, folder: Path, choice: Choice,
                 report: Callable[[Progress], None], pace: Optional[Pace] = None):
        self.ig = instagram
        self.archive = Archive(folder)
        self.choice = choice
        self.pace = pace or Pace()
        self.progress = Progress()
        self._report = report
        self._stop = threading.Event()
        self._last_request = 0.0
        self._fetched = 0          # posts downloaded since the last rest
        self._failures = 0         # in a row
        self._older = 0            # posts in a row from before the chosen dates
        self._since_refresh = 0
        self._seen: Set[str] = set()
        self._saved: Set[str] = set()  # a post in two collections counts once

    def stop(self) -> None:
        self._stop.set()

    # ---- waiting

    def _sleep(self, seconds: float) -> None:
        if self._stop.wait(max(0.0, seconds)):
            raise Stopped

    def _leave_gap(self, seconds: float) -> None:
        self._sleep(self._last_request + seconds - time.monotonic())
        self._last_request = time.monotonic()

    def _wait_as(self, reason: str, seconds: float) -> None:
        self.progress.waiting = reason
        self._report(self.progress)
        try:
            self._sleep(seconds)
        finally:
            self.progress.waiting = ""

    def _reconnect(self, attempt: int) -> bool:
        if attempt > self.pace.reconnect_tries:
            return False
        self._wait_as("connection", self.pace.reconnect)
        return True

    # ---- the run

    def run(self) -> Progress:
        p = self.progress
        self.ig.pause = lambda: self._leave_gap(self.pace.between_pages)
        self.ig.wait_for_connection = self._reconnect
        self.ig.stopped = self._stop.is_set
        try:
            self.archive.open()
            self._run()
            p.ended = "finished"
        except Stopped:
            p.ended = "stopped"
        except InstagramStop as e:
            p.ended, p.detail = e.kind, str(e)
        except BrowserGone:
            p.ended = "stopped"
        except OSError as e:
            p.ended, p.detail = "disk", e.strerror or str(e)
        except Exception as e:  # whatever happened, the archive below is completed
            traceback.print_exc()
            p.ended, p.detail = "error", repr(e)
        finally:
            self.ig.pause = lambda: None
            self.ig.wait_for_connection = lambda attempt: False
            self.ig.stopped = lambda: False
        try:
            self.archive.finish(p.missed)
        except OSError as e:
            p.ended, p.detail = "disk", e.strerror or str(e)
        self._report(p)
        return p

    def _run(self) -> None:
        account = self.choice.account
        if account:
            # It is kept like a collection. The number stays when an account is renamed.
            place = {"id": f"account:{account['id']}", "name": f"@{account['username']}"}
            self._collection(place, self.ig.account_posts(account["username"], self.choice.kind))
            if self.ig.unread:
                self._miss(place, 0, None, self.ig.unread)
            return
        chosen = [c for c in self.choice.collections if c["id"] != EVERYTHING]
        for c in chosen:
            self._collection(c, self.ig.saved(c["id"]))
        if self.choice.everything:
            # Posts saved in a collection are listed under "everything" too.
            self._collection({"id": EVERYTHING, "name": UNSORTED}, self.ig.saved(EVERYTHING),
                             skip=frozenset(self._seen))

    def _collection(self, collection: dict, pages: Iterable[List[dict]], skip: frozenset = frozenset()) -> None:
        p, position = self.progress, 0
        p.collection, p.current = collection["name"], ""
        self._report(p)
        self._leave_gap(self.pace.between_pages)
        try:
            for page in pages:
                for raw in page:
                    position += 1
                    code = raw.get("code")
                    if self.choice.everything:
                        # Collections overlap, so count each post once.
                        p.looked += code not in self._seen
                    else:
                        p.looked += 1
                    if code:
                        self._seen.add(code)
                    if self.choice.by_position(position) and code not in skip:
                        self._post(raw, collection, position)
                    self._report(p)
                    if self._stop.is_set():
                        raise Stopped
                if self.choice.account and self._older >= PAST_THE_DATES:
                    return
                past_the_end = self.choice.last is not None and position >= self.choice.last
                if past_the_end and not self.choice.everything:
                    return
        except NotFound as e:
            self._miss(collection, position, None, str(e) if self.choice.account else
                       "Instagram did not open this collection (HTTP 404). "
                       "Choose Everything to save its posts without it.")

    def _in_dates(self, posted_at: str) -> bool:
        self._older = self._older + 1 if posted_at[:10] < self.choice.since else 0
        return self.choice.by_date(posted_at)

    def _worth_opening(self, raw: dict) -> bool:
        """Whether a brief reel can be from the chosen dates. Opening it costs time."""
        made = (utc(made_at(raw)) or "")[:10]
        if self.choice.until and made > self.choice.until:
            return False  # and it was published even later
        if self._older >= 3 and made < self.choice.since:
            self._older += 1  # among older posts, so it is one of them
            return False
        return True

    def _post(self, raw: dict, collection: dict, position: int) -> None:
        p, code = self.progress, raw.get("code")
        url = f"https://www.instagram.com/p/{code}/" if code else None
        kept = code and self.archive.find(code, None if self.choice.only_new else collection["id"])
        if kept:
            if self._in_dates(kept["posted_at"]):
                p.already += code not in self._saved
            return
        try:
            if self.choice.account and is_brief(raw):
                if not self._worth_opening(raw):
                    return
                self._leave_gap(self.pace.between_posts)
                try:
                    raw = self.ig.details(code)
                except NotFound as e:
                    raise Gone(str(e)) from None
            try:
                post = read_post(raw)
            except (TypeError, ValueError, KeyError, AttributeError) as e:
                raise Unreadable(f"Instagram described this post in an unknown way ({e!r}).") from None
            if not self._in_dates(post["posted_at"]):
                return
            p.current = f"@{post['author']['username']}, {post['posted_at'][:10]}"
            self._report(p)
            fetched = []

            def fetch(address: str, path: Path) -> dict:
                if not fetched:
                    self._rest_if_due()
                    self._leave_gap(self.pace.between_posts)
                fetched.append(address)
                return self._download(address, path)

            self.archive.add(post, collection, position, fetch)
        except (Unreadable, NotMedia, FetchFailed) as e:
            self._miss(collection, position, url, str(e))
            self._failures += not isinstance(e, Gone)
            if self._failures >= TOO_MANY_FAILURES:
                raise Changed(f"{self._failures} posts in a row could not be saved. Last reason: {e}")
            return
        self._failures = 0
        self._fetched += bool(fetched)
        self._saved.add(post["shortcode"])
        p.saved = len(self._saved)
        self._since_refresh += 1
        if self._since_refresh == 25:
            self._since_refresh = 0
            self.archive.refresh()

    def _download(self, address: str, path: Path) -> dict:
        attempt = 0
        while True:
            try:
                got = self.ig.download(address, path, self._stop.is_set)
                self._last_request = time.monotonic()
                return got
            except FetchFailed as e:
                if e.status == 429:
                    raise SlowDown("HTTP 429 from the media servers") from None
                if not e.offline:
                    raise
                attempt += 1
                if not self._reconnect(attempt):
                    raise Offline(f"A photo or video could not be reached ({e}).") from None

    def _rest_if_due(self) -> None:
        if self._fetched >= self.pace.rest_after:
            self._fetched = 0
            self._wait_as("rest", self.pace.rest)

    def _miss(self, collection: dict, position: int, url: Optional[str], reason: str) -> None:
        self.progress.missed.append({"collection": collection["name"], "position": position,
                                     "url": url, "reason": reason})

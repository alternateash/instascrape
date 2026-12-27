"""Reads collections and accounts through the person's own signed-in Instagram page.

Requests are made by that page itself, the way the Instagram website makes
them. The session key stays inside the browser: this module never asks for it.

There are no tricks here to look like something else or to get past a check.
If Instagram asks for a slower pace, a new sign-in or a confirmation, the work
stops and the person is told.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple
from urllib.parse import unquote, urlencode, urlparse

from .account import (POSTS, REELS, Part, Request, Tab, find_post, find_user, is_reel, loads,
                      newest_first, read_part)
from .browser import Browser, CDPError, FetchFailed, Page, Stopped

HOME = "https://www.instagram.com/"
SIGN_IN = "https://www.instagram.com/accounts/login/"
EVERYTHING = "everything"  # our id for "all saved posts"
SIZE = (1280, 1400)  # of a page that lists collections; narrow ones leave them out
MEDIA_HOSTS = (".cdninstagram.com", ".fbcdn.net")


class InstagramStop(Exception):
    """A reason to stop the whole run. `kind` picks the wording in the window."""
    kind = "error"


class SignedOut(InstagramStop):
    kind = "signed_out"


class SlowDown(InstagramStop):
    kind = "slow_down"


class NeedsAttention(InstagramStop):
    kind = "attention"


class Changed(InstagramStop):
    """Instagram answered with something this version does not understand."""
    kind = "changed"


class Offline(InstagramStop):
    kind = "offline"


class NotFound(Exception):
    """A collection or an account is not shown to this person."""


FETCH = """(async (path) => {
  const cookie = n => (document.cookie.match('(?:^|; )' + n + '=([^;]*)') || [])[1] || '';
  try {
    const r = await fetch(path, {credentials: 'include', headers: {
      'X-IG-App-ID': '936619743392459',
      'X-ASBD-ID': '129477',
      'X-IG-WWW-Claim': sessionStorage.getItem('www-claim-v2') || '0',
      'X-CSRFToken': cookie('csrftoken'),
      'X-Requested-With': 'XMLHttpRequest'}});
    return {status: r.status, url: r.url, text: await r.text()};
  } catch (e) { return {offline: String(e)}; }
})(%s)"""

# Repeats a request that the page made before.
REPEAT = """(async ({url, headers, body}) => {
  try {
    const r = await fetch(url, {method: 'POST', credentials: 'include', headers, body});
    return {status: r.status, url: r.url, text: await r.text()};
  } catch (e) { return {offline: String(e)}; }
})(%s)"""

# Asks only whether an account is signed in. The session key itself is not
# readable from a page, and is not requested in any other way.
WHO = """({host: location.host, path: location.pathname,
  id: (document.cookie.match(/(?:^|; )ds_user_id=(\\d+)/) || [])[1] || null})"""

# The person's own user name. Instagram writes it into the pages it serves to
# them, and links it from the menu, so there is no need to look it up.
NAME = r"""(() => {
  for (const s of document.scripts) {
    const at = s.textContent.indexOf('"PolarisViewer"');
    const name = at < 0 ? null : s.textContent.slice(at, at + 8000).match(/"username":"([\w.]+)"/);
    if (name) return name[1];
  }
  const own = [...document.querySelectorAll('a[href^="/"]')].find(a => !a.closest('main')
    && a.querySelector('img') && /^\/[\w.]+\/$/.test(a.getAttribute('href')));
  return own ? own.getAttribute('href').slice(1, -1) : null;
})()"""

# Reads the links on the Saved page, then scrolls down so that it loads more.
SAVED_LINKS = """(() => {
  const links = [...document.querySelectorAll('a[href*="/saved/"]')].map(a =>
    [a.getAttribute('href'), (a.innerText || a.getAttribute('aria-label') || '').trim()]);
  scrollTo(0, document.documentElement.scrollHeight);
  return links;
})()"""

# The data that Instagram writes into a page, where it mentions something.
WRITTEN = """[...document.querySelectorAll('script[type="application/json"]')]
  .map(s => s.textContent).filter(t => t.includes(%s))"""

# How Instagram answered when a page was opened, in the form classify() takes.
ARRIVED = """({url: location.href, text: '{}',
  status: performance.getEntriesByType('navigation')[0]?.responseStatus || 200})"""

CONFIRMING = ("/challenge", "/auth_platform", "/accounts/suspended")
UNFINISHED = ("/accounts/login", "/two_factor", *CONFIRMING)


def _anonymous(path: str) -> str:
    """An address that does not say whose account it is, for error reports."""
    path = re.sub(r"^/[^/]+/saved/", "/you/saved/", path)
    path = re.sub(r"^/reel/[^/]+/", "/reel/x/", path)
    path = re.sub(r"^/(?!you/|api/|graphql/|accounts/)[\w.]+/(reels/)?$", r"/someone/\1", path)
    return re.sub(r"\d{3,}", "0", path)


def classify(reply: dict) -> dict:
    """Turn Instagram's answer into data, or into the right reason to stop."""
    if not reply or reply.get("offline"):
        raise Offline(f"Instagram could not be reached ({(reply or {}).get('offline')}).")
    status, url = reply["status"], urlparse(reply["url"])
    if url.path.startswith("/accounts/login"):
        raise SignedOut("Instagram asked for a new sign-in.")
    if url.path.startswith(CONFIRMING):
        raise NeedsAttention("Instagram wants you to confirm something.")
    try:
        data = loads(reply["text"])
    except TypeError:
        data = None
    info = data if isinstance(data, dict) else {}
    errors = [e for e in info.get("errors") or [] if isinstance(e, dict)]
    message = str(info.get("message") or (errors[0].get("message") if errors and not info.get("data") else "") or "")
    if message in ("checkpoint_required", "challenge_required") or info.get("checkpoint_url"):
        raise NeedsAttention("Instagram wants you to confirm something.")
    # "Please wait a few minutes" also arrives marked as a sign-in problem,
    # so it has to be recognised first.
    if status == 429 or "wait a few minutes" in message.lower() \
            or "rate limit" in message.lower() or message == "feedback_required" or info.get("spam"):
        raise SlowDown(f"HTTP {status} from {_anonymous(url.path)}: {message or 'no message'}")
    if message == "login_required" or info.get("require_login"):
        raise SignedOut("Instagram asked for a new sign-in.")
    if status >= 500:
        raise Offline(f"Instagram had a problem (HTTP {status}).")
    if status == 404:
        raise NotFound("Instagram says this no longer exists.")
    if status in (401, 403):
        raise SignedOut("Instagram asked for a new sign-in.")
    if status != 200 or not isinstance(data, dict):
        raise Changed(f"Unexpected answer from {_anonymous(url.path)} (HTTP {status}).")
    return data


class Opened(NamedTuple):
    """An account's page: who it is, its first posts, and how to ask for more."""
    user: dict
    first: Optional[Part]
    repeat: Optional[Request]


class Instagram:
    look_every = 1.0  # seconds, while a list of collections grows

    def __init__(self, browser: Browser):
        self.browser = browser
        self._page: Optional[Page] = None
        self._reader: Optional[Page] = None
        self._opened: Optional[Tuple[float, str, Opened]] = None  # the account looked up last
        self._about: dict = {}  # the account that is being saved
        self.unread = ""  # what could not be read of it
        self.unlisted = ""  # why the collections could not be listed
        self._draws = True  # whether this browser draws hidden pages
        # Set by the runner. The first waits between two pages of a list; the
        # second waits for the connection and says whether to try again.
        self.pause: Callable[[], None] = lambda: None
        self.wait_for_connection: Callable[[int], bool] = lambda attempt: False
        self.stopped: Callable[[], bool] = lambda: False

    # ---- the page that does the work

    @property
    def page(self) -> Page:
        if self._page is None:
            page = self.browser.open_page("about:blank", visible=False)
            try:
                page.set_size(*SIZE)
                self._arrive(page)
            except (InstagramStop, CDPError):
                page.close()
                raise
            self._page = page
        return self._page

    def _arrive(self, page: Page) -> None:
        """Open the front page. A connection can fail for a moment, as after sleep."""
        for left in (2, 1, 0):
            try:
                return self._go(page, "")
            except Offline:
                if not left or self.browser.gone.wait(2):
                    raise

    @property
    def reader(self) -> Page:
        """A second page, which opens accounts and reels while the first one works."""
        if self._reader is None:
            page = self.browser.open_page("about:blank", visible=False)
            page.set_size(*SIZE)
            page.listen("graphql")
            # Only the text is needed here. Nothing should play, or load twice.
            page.call("Network.setBlockedURLs", {"urls": ["*.mp4*"]})
            self._reader = page
        return self._reader

    def drop_page(self) -> None:
        pages, self._page, self._reader = (self._page, self._reader), None, None
        for page in pages:
            if page:
                page.close()

    def _in_sight(self, page: Callable[[], Page], look: Callable[[Page, bool], Any]):
        """Look at a page that has to be drawn. `look` returns None if it was not."""
        if self._draws:
            found = look(page(), True)
            if found is not None:
                return found
            # This browser does not draw what is out of sight: show it meanwhile.
            self._draws = False
        shown = self.browser.open_page("about:blank", visible=True)
        try:
            shown.set_size(*SIZE)
            return look(shown, False)
        finally:
            shown.close()

    def _patiently(self, work: Callable[[], Any]):
        """Do something that needs a connection, as often as the runner wants."""
        attempt = 0
        while True:
            try:
                return work()
            except CDPError as e:
                self.drop_page()
                problem = Offline(f"Instagram's page stopped responding ({e}).")
            except Offline as e:
                problem = e
            attempt += 1
            if not self.wait_for_connection(attempt):
                raise problem

    def get(self, path: str, **params) -> dict:
        query = urlencode({k: v for k, v in params.items() if v not in (None, "")})
        target = f"/api/v1/{path}" + (f"?{query}" if query else "")
        return self._ask(FETCH % json.dumps(target))

    def _ask(self, script: str) -> dict:
        return self._patiently(lambda: classify(self.page.run(script, timeout=90)))

    # ---- signing in

    @staticmethod
    def signed_in_on(page: Page) -> Optional[str]:
        """The account number, once a sign-in on this page is complete."""
        try:
            who = page.run(WHO, timeout=10)
        except CDPError:
            return None  # between two pages
        if not who or who["host"] != "www.instagram.com" or who["path"].startswith(UNFINISHED):
            return None
        return who["id"]

    def resume(self) -> bool:
        """True if an account is signed in. Asks the page only, not Instagram."""
        if str(self.page.run("location.pathname")).startswith(CONFIRMING):
            self.drop_page()
            raise NeedsAttention("Instagram wants you to confirm something.")
        return bool(self.signed_in_on(self.page))

    def sign_out(self, window: Page) -> None:
        """Forget the login. Asks nothing of Instagram, so it always works."""
        window.call("Network.clearBrowserCookies")
        self.drop_page()
        for origin in ("https://www.instagram.com", "https://instagram.com"):
            window.call("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": "all"})
        window.call("Network.clearBrowserCache")
        window.call("Network.clearBrowserCookies")  # a page may have written some while closing

    # ---- saved posts

    def collections(self) -> List[dict]:
        """[{id, name}], with everything saved as the first entry."""
        self.unlisted = ""
        try:
            found = self._collections()
        except (NotFound, Changed) as e:
            # Everything can still be saved: that list has its own address.
            found, self.unlisted = {}, str(e)
        return [{"id": EVERYTHING, "name": "Everything"},
                *({"id": i, "name": name} for i, name in found.items())]

    def _collections(self) -> Dict[str, str]:
        """The names on the person's own Saved page, by number."""
        name = None
        for _ in range(30):
            name = self._look(self.page, NAME)
            if name or self.browser.gone.wait(0.5):
                break
        if not name:
            raise Changed("Instagram's page does not say who is signed in.")
        return self._in_sight(lambda: self.page, lambda page, hidden: self._names(page, f"{name}/saved/", hidden))

    def _names(self, page: Page, address: str, hidden: bool) -> Optional[Dict[str, str]]:
        self._visit(page, address)
        found: Dict[str, str] = {}
        links, understood, still = [], False, 0
        while still < (5 if understood else 25):
            if hidden and not page.draw():
                return None
            links, before = self._look(page, SAVED_LINKS) or [], len(found)
            for href, text in links:
                path = urlparse(href).path
                understood = understood or path.rstrip("/").endswith("/saved/all-posts")
                m = re.search(r"/saved/([^/]+)/(\d+)/?$", path)
                if m:
                    understood = True
                    found[m[2]] = text.splitlines()[0] if text else unquote(m[1]).replace("-", " ")
            still = 0 if len(found) > before else still + 1
            if self.browser.gone.wait(self.look_every):
                break
        if not understood:
            raise Changed(f"No collections among the {len(links)} saved links on the Saved page.")
        return found

    @staticmethod
    def _look(page: Page, script: str):
        try:
            return page.run(script, timeout=20)
        except CDPError:
            return None  # between two pages

    @staticmethod
    def _go(page: Page, path: str) -> None:
        try:
            page.go(HOME + path)
        except FetchFailed as e:
            if "RESPONSE_CODE" in str(e):  # an error without any explanation
                raise SlowDown(f"No page at {_anonymous('/' + path)}: {e}") from None
            raise Offline(f"Instagram could not be reached ({e}).") from None

    def _visit(self, page: Page, path: str) -> None:
        """Open one of Instagram's pages, and stop if it was refused."""
        self._go(page, path)
        classify(page.run(ARRIVED))

    def saved(self, collection: str) -> Iterator[List[dict]]:
        """Pages of raw posts, the most recently saved first."""
        path = "feed/saved/posts/" if collection == EVERYTHING else f"feed/collection/{collection}/posts/"
        for data in self._pages(path):
            yield [i.get("media") or {} if isinstance(i, dict) else {} for i in data["items"]]

    def _pages(self, path: str, **params) -> Iterator[dict]:
        cursor, seen = None, set()
        while True:
            data = self.get(path, **params, max_id=cursor)
            if not isinstance(data.get("items"), list):
                raise Changed(f"No list of items in the answer from {_anonymous(path)}.")
            yield data
            cursor = data.get("next_max_id")
            if not data.get("more_available") or not cursor or cursor in seen:
                return
            seen.add(cursor)
            self.pause()

    # ---- one account

    def account(self, name: str) -> dict:
        """Who this is. Says why with NotFound if this person cannot see the posts."""
        opened = self._open(name, POSTS)
        self._opened = time.monotonic(), name, opened
        user, count = opened.user, opened.user.get("media_count", opened.user.get("all_media_count"))
        return {"username": name, "id": str(user.get("pk") or user.get("id") or name),
                "name": str(user.get("full_name") or ""), "private": bool(user.get("is_private")),
                "posts": count if isinstance(count, int) else None}

    def account_posts(self, name: str, kind: str) -> Iterator[List[dict]]:
        """Raw posts, newest first. Reels can be brief: see details()."""
        when, looked_up, opened = self._opened or (0.0, "", None)
        self._opened, self.unread = None, ""
        if not opened or looked_up != name or time.monotonic() - when > 600:
            opened = self._open(name, POSTS)
        self._about = {"username": name, **{k: v for k, v in opened.user.items() if k in (
            "full_name", "pk", "id", "is_private", "is_verified")}}
        lists = [self._parts(opened, POSTS)]
        if kind != "posts" and opened.user.get("has_any_clips") is not False:
            # The Reels tab also has the reels that are not among the posts.
            self.pause()
            lists.append(self._parts(self._open(name, REELS), REELS))
        for post in newest_first(*lists):
            if kind == "both" or (kind == "reels") == (is_reel(post) or bool(post.get("from_reels"))):
                yield [self._credited(post)]

    def _credited(self, post: dict) -> dict:
        """Lists do not always repeat whose account it is, or that it is private."""
        by = {k: v for k, v in (post.get("user") or post.get("owner") or {}).items() if v is not None}
        if str(by.get("username") or self._about["username"]).lower() == self._about["username"]:
            by = {**self._about, **by, "is_private": bool(self._about.get("is_private") or by.get("is_private"))}
        return {**post, "user": by}

    def details(self, code: str) -> dict:
        """Everything about one reel, from its own page."""
        def look() -> dict:
            page = self.reader
            page.heard.clear()
            self._visit(page, f"reel/{code}/")
            for _ in range(15):
                found = find_post(code, self._told(page, code))
                if found:
                    return self._credited(found)
                self._wait_a_moment()
            raise NotFound("Instagram no longer shows this reel.")
        return self._patiently(look)

    def _open(self, name: str, tab: Tab) -> Opened:
        return self._patiently(lambda: self._in_sight(
            lambda: self.reader, lambda page, hidden: self._look_at(page, hidden, name, tab)))

    def _look_at(self, page: Page, hidden: bool, name: str, tab: Tab) -> Optional[Opened]:
        """Open a tab of an account, and note what the page asks for."""
        page.listen("graphql")
        page.heard.clear()
        self._visit(page, f"{name}/{tab.path}")
        if str(page.run("location.pathname")).strip("/").split("/")[0].lower() != name:
            raise NotFound(f"Instagram does not show an account named @{name}.")
        user: dict = {}
        first: Optional[Part] = None
        repeat: Optional[Request] = None
        for tries in range(25):
            for heard in list(page.heard):
                asked = Request(heard["sent"])
                if tab.asks not in asked.name and tab.told not in heard["text"][:300]:
                    continue
                part = read_part(classify(heard), tab, asked.name)
                if part and asked.after is None:
                    first = part
                if part and "after" in asked.variables:
                    repeat = asked
            if "is_private" not in user:
                user = find_user(name, self._told(page, name))
            following = (user.get("friendship_status") or {}).get("following", user.get("followed_by_viewer"))
            if user.get("is_private") and not following and not (first and first.items) and (first or tries >= 7):
                raise NotFound(f"@{name} is private, and your account does not follow it.")
            if first and (repeat or not first.next):
                return Opened(user, first, repeat)
            if repeat:  # it started further down; the beginning can be asked for
                return Opened(user, None, repeat)
            if not first and tries >= 9:
                if "is_private" not in user:
                    raise NotFound(f"Instagram does not show an account named @{name}. Check the spelling.")
                if tab is REELS:
                    self.unread = ("Instagram did not show this account's Reels tab. Reels that are not "
                                   "among its posts may be missing.")
                    return Opened(user, Part([], None), None)
                if user.get("media_count", user.get("all_media_count")) == 0:
                    return Opened(user, Part([], None), None)
            page.run("scrollTo(0, document.documentElement.scrollHeight)")
            if hidden and not page.draw():
                return None
            self._wait_a_moment()
        raise Changed(f"Instagram's page did not ask for {'more' if first else 'any'} posts of an account.")

    def _told(self, page: Page, about: str) -> list:
        """The data a page was given, in it and since, where it mentions something."""
        written = self._look(page, WRITTEN % json.dumps(f'"{about}"')) or []
        return [loads(t) for t in [*written, *(h["text"] for h in list(page.heard) if f'"{about}"' in h["text"])]]

    def _parts(self, opened: Opened, tab: Tab) -> Iterator[dict]:
        """All posts of a tab, asking for the next ones only when they are needed."""
        part, seen = opened.first, set()
        while True:
            if part is None:
                part = self._part(opened.repeat, tab, None)
            for post in part.items:
                yield {**post, "from_reels": True} if tab is REELS else post
            if not part.next:
                return
            if part.next in seen:  # better to say so than to leave the rest out quietly
                raise Changed("Instagram repeated a part of an account's posts.")
            seen.add(part.next)
            self.pause()
            part = self._part(opened.repeat, tab, part.next)

    def _part(self, repeat: Request, tab: Tab, after: Optional[str]) -> Part:
        data = self._ask(REPEAT % json.dumps(repeat.for_part(after)))
        part = read_part(data, tab, repeat.name)
        if part is None:
            raise Changed(f"No list of posts in the answer from {_anonymous(urlparse(repeat.url).path)}.")
        return part

    def _wait_a_moment(self) -> None:
        if self.browser.gone.wait(self.look_every) or self.stopped():
            raise Stopped

    def download(self, url: str, path, stopped) -> dict:
        parts = urlparse(url)
        if parts.scheme != "https" or not (parts.hostname or "").endswith(MEDIA_HOSTS):
            raise FetchFailed("The file is not on Instagram's servers.", status=1)
        try:
            return self.page.download(url, path, stopped)
        except Stopped:
            self.drop_page()  # also ends a download that is still going on
            raise
        except CDPError as e:
            self.drop_page()
            raise FetchFailed(str(e), offline=True) from None


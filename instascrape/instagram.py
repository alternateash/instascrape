"""Reads saved collections through the person's own signed-in Instagram page.

Requests are made by that page itself, the way the Instagram website makes
them. The session key stays inside the browser: this module never asks for it.

There are no tricks here to look like something else or to get past a check.
If Instagram asks for a slower pace, a new sign-in or a confirmation, the work
stops and the person is told.
"""

from __future__ import annotations

import json
import re
from typing import Callable, Dict, Iterator, List, Optional
from urllib.parse import unquote, urlencode, urlparse

from .browser import Browser, CDPError, FetchFailed, Page

HOME = "https://www.instagram.com/"
SIGN_IN = "https://www.instagram.com/accounts/login/"
EVERYTHING = "everything"  # our id for "all saved posts"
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
    """One collection is gone. The rest can continue."""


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

# Asks only whether an account is signed in. The session key itself is not
# readable from a page, and is not requested in any other way.
WHO = """({host: location.host, path: location.pathname,
  id: (document.cookie.match(/(?:^|; )ds_user_id=(\\d+)/) || [])[1] || null})"""

SAVED_LINKS = """[...document.querySelectorAll('a[href*="/saved/"]')].map(a =>
  [a.getAttribute('href'), (a.innerText || a.getAttribute('aria-label') || '').trim()])"""

CONFIRMING = ("/challenge", "/auth_platform", "/accounts/suspended")
UNFINISHED = ("/accounts/login", "/two_factor", *CONFIRMING)


def _anonymous(path: str) -> str:
    """An address without account or collection numbers, for error reports."""
    return re.sub(r"\d{3,}", "0", path)


def classify(reply: dict) -> dict:
    """Turn Instagram's answer into data, or into the right reason to stop."""
    if not reply or reply.get("offline"):
        raise Offline("Instagram could not be reached.")
    status, url = reply["status"], urlparse(reply["url"])
    if url.path.startswith("/accounts/login"):
        raise SignedOut("Instagram asked for a new sign-in.")
    if url.path.startswith(CONFIRMING):
        raise NeedsAttention("Instagram wants you to confirm something.")
    try:
        data = json.loads(reply["text"])
    except ValueError:
        data = None
    info = data if isinstance(data, dict) else {}
    message = str(info.get("message") or "")
    if message in ("checkpoint_required", "challenge_required") or info.get("checkpoint_url"):
        raise NeedsAttention("Instagram wants you to confirm something.")
    # "Please wait a few minutes" also arrives marked as a sign-in problem,
    # so it has to be recognised first.
    if status == 429 or "wait a few minutes" in message.lower() \
            or message == "feedback_required" or info.get("spam"):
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


class Instagram:
    def __init__(self, browser: Browser):
        self.browser = browser
        self._page: Optional[Page] = None
        # Set by the runner. The first waits between two pages of a list; the
        # second waits for the connection and says whether to try again.
        self.pause: Callable[[], None] = lambda: None
        self.wait_for_connection: Callable[[int], bool] = lambda attempt: False

    # ---- the page that does the work

    @property
    def page(self) -> Page:
        if self._page is None:
            page = self.browser.open_page(HOME, visible=False)
            try:
                page.wait_loaded()
            except FetchFailed:
                page.close()
                raise Offline("Instagram could not be reached.") from None
            self._page = page
        return self._page

    def drop_page(self) -> None:
        page, self._page = self._page, None
        if page:
            page.close()

    def get(self, path: str, **params) -> dict:
        query = urlencode({k: v for k, v in params.items() if v not in (None, "")})
        target = f"/api/v1/{path}" + (f"?{query}" if query else "")
        attempt = 0
        while True:
            try:
                return classify(self._ask(target))
            except Offline:
                attempt += 1
                if not self.wait_for_connection(attempt):
                    raise

    def _ask(self, target: str) -> dict:
        try:
            return self.page.run(FETCH % json.dumps(target), timeout=90)
        except CDPError as e:
            self.drop_page()
            raise Offline(f"Instagram's page stopped responding ({e}).") from None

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

    def sign_out(self) -> None:
        page = self.page
        for origin in ("https://www.instagram.com", "https://instagram.com"):
            page.call("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": "all"})
        page.call("Network.clearBrowserCookies")
        page.call("Network.clearBrowserCache")
        self.drop_page()

    # ---- saved posts

    def collections(self) -> List[dict]:
        """[{id, name, count}], with everything saved as the first entry."""
        total: Optional[int] = None
        found: Dict[str, dict] = {}
        try:
            for data in self._pages(
                    "collections/list/",
                    collection_types='["ALL_MEDIA_AUTO_COLLECTION","MEDIA"]',
                    include_public_only=0, get_cover_media_lists="false"):
                for c in data["items"]:
                    cid, count = str(c.get("collection_id")), c.get("collection_media_count")
                    if c.get("collection_type") == "ALL_MEDIA_AUTO_COLLECTION" or not cid.isdigit():
                        total = count if c.get("collection_type") == "ALL_MEDIA_AUTO_COLLECTION" else total
                        continue
                    found[cid] = {"id": cid, "count": count,
                                  "name": str(c.get("collection_name") or "Untitled")}
        except (NotFound, Changed):
            found = self._collections_from_page()
        return [{"id": EVERYTHING, "name": "Everything", "count": total}, *found.values()]

    def _collections_from_page(self) -> Dict[str, dict]:
        """Fallback: read the names off the person's own Saved page."""
        account = self.signed_in_on(self.page)
        self.pause()
        user = self.get(f"users/{account}/info/").get("user") or {}
        if not user.get("username"):
            raise Changed("The list of collections could not be read.")
        self.pause()
        try:
            self.page.go(f"{HOME}{user['username']}/saved/")
        except FetchFailed:
            raise Offline("Instagram could not be reached.") from None
        found: Dict[str, dict] = {}
        for _ in range(20):
            for href, text in self.page.run(SAVED_LINKS) or []:
                m = re.search(r"/saved/([^/]+)/(\d+)/?$", urlparse(href).path)
                if m:
                    name = text.splitlines()[0] if text else unquote(m[1]).replace("-", " ")
                    found[m[2]] = {"id": m[2], "name": name, "count": None}
            if found:
                break
            self.browser.gone.wait(0.5)
        return found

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

    def download(self, url: str, path, stopped) -> dict:
        parts = urlparse(url)
        if parts.scheme != "https" or not (parts.hostname or "").endswith(MEDIA_HOSTS):
            raise FetchFailed("The file is not on Instagram's servers.", status=1)
        try:
            return self.page.download(url, path, stopped)
        except CDPError as e:
            self.drop_page()
            raise FetchFailed(str(e), offline=True) from None


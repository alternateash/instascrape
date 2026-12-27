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

# How Instagram answered when a page was opened, in the form classify() takes.
ARRIVED = """({url: location.href, text: '{}',
  status: performance.getEntriesByType('navigation')[0]?.responseStatus || 200})"""

CONFIRMING = ("/challenge", "/auth_platform", "/accounts/suspended")
UNFINISHED = ("/accounts/login", "/two_factor", *CONFIRMING)


def _anonymous(path: str) -> str:
    """An address that does not say whose account it is, for error reports."""
    return re.sub(r"\d{3,}", "0", re.sub(r"^/[^/]+/saved/", "/you/saved/", path))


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
    look_every = 1.0  # seconds, while a list of collections grows

    def __init__(self, browser: Browser):
        self.browser = browser
        self._page: Optional[Page] = None
        self.unlisted = ""  # why the collections could not be listed
        self._draws = True  # whether this browser draws hidden pages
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
            page.set_size(*SIZE)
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
        address = f"{name}/saved/"
        found = self._names(self.page, address, hidden=True) if self._draws else None
        if found is None:
            # This browser does not draw what is out of sight: show it meanwhile.
            self._draws = False
            page = self.browser.open_page("about:blank", visible=True)
            try:
                page.set_size(*SIZE)
                found = self._names(page, address)
            finally:
                page.close()
        return found or {}

    def _names(self, page: Page, address: str, hidden: bool = False) -> Optional[Dict[str, str]]:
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
    def _visit(page: Page, path: str) -> None:
        """Open one of Instagram's pages, and stop if it was refused."""
        try:
            page.go(HOME + path)
        except FetchFailed as e:
            if "RESPONSE_CODE" in str(e):  # an error without any explanation
                raise SlowDown(f"No page at {_anonymous('/' + path)}: {e}") from None
            raise Offline(f"Instagram could not be reached ({e}).") from None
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


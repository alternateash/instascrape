"""Connects the window to the work. The window shows `state`; it holds no logic."""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from . import __version__, system
from .account import read_name
from .archive import Archive, is_archive, resolve_folder, verify
from .browser import Browser, BrowserGone, CDPError, Page
from .instagram import EVERYTHING, HOME, SIGN_IN, Instagram, InstagramStop, NeedsAttention, NotFound, SignedOut
from .runner import Choice, Pace, Progress, Runner

WINDOW = Path(__file__).parent / "ui" / "app.html"


class App:
    def __init__(self, folder: Path, browser_args: Optional[List[str]] = None,
                 pace: Optional[Pace] = None, only_one: Optional[system.OnlyOne] = None):
        self.folder = folder
        self.only_one = only_one
        self.pace = pace
        self.settings = system.load_settings(folder)
        self.runner: Optional[Runner] = None
        self.sign_in_page: Optional[Page] = None
        self.quit = threading.Event()
        self._busy = threading.Lock()
        self._push_lock = threading.Lock()
        self._leaving = threading.Lock()  # held while logging out
        if self.settings.get("forget"):
            self._forget()
        self.state = {"screen": "loading", "version": __version__,
                      "collections": [], "unlisted": "", "error": "", "progress": None, "checked": None,
                      "logged_out": False, "loading": "", "account": None, "account_error": ""}
        self._set_folder(self.settings.get("folder") or str(system.default_archive()), push=False)

        self.browser = Browser(folder / "browser", WINDOW.as_uri(), extra_args=browser_args)
        self.instagram = Instagram(self.browser)
        self.window = self.browser.first_page()
        self.browser.on_event(self._event)
        self.window.call("Runtime.addBinding", {"name": "toApp"})
        self.window.wait_loaded()
        self.push()
        self._work(self._begin)

    # ---- the window

    def push(self, **changes) -> None:
        with self._push_lock:
            if self._leaving.locked() and changes.get("screen") != "welcome":
                changes.pop("screen", None)  # whatever just ended has no say any more
            self.state.update(changes)
            script = f"window.show && window.show({json.dumps(self.state)})"
        try:
            self.window.run(script, timeout=10)
        except (CDPError, BrowserGone):
            pass

    def _event(self, method: str, params: dict, session: Optional[str]) -> None:
        if method == "Runtime.bindingCalled" and session == self.window.session:
            message = json.loads(params["payload"])
            action = getattr(self, "do_" + str(message.pop("do", "")), None)
            if action:
                action(**message)
        elif method == "Target.targetDestroyed" and params.get("targetId") == self.window.target:
            self.quit.set()

    def _work(self, job: Callable[[], None]) -> None:
        """Run one longer job at a time, away from the event thread."""
        def body():
            try:
                job()
            except InstagramStop as e:
                self.push(screen="problem", error=str(e), kind=e.kind)
            except NotFound as e:
                self.push(screen="problem", error=str(e), kind="changed")
            except BrowserGone:
                self.quit.set()
            except (CDPError, OSError) as e:
                self.push(screen="problem", error=str(e), kind="error")
            except Exception as e:  # never leave the window waiting for nothing
                traceback.print_exc()
                self.push(screen="problem", error=repr(e), kind="error")
            finally:
                self._busy.release()

        # Ignored while another job runs, so a double click never starts two.
        if self._busy.acquire(blocking=False):
            threading.Thread(target=body, daemon=True).start()

    def wait(self) -> None:
        """Until the window is closed. A run in progress is ended tidily."""
        while not self.quit.wait(0.5) and not self.browser.gone.is_set():
            if self.only_one and self.only_one.knocked():
                self.window.show()
        if self.runner:
            self.runner.stop()
        if self._busy.acquire(timeout=20):
            self._busy.release()
        self.browser.close()
        if self.settings.get("forget"):
            self._forget()

    # ---- signing in

    def _begin(self) -> None:
        self.push(screen="loading", error="")
        try:
            if self.instagram.resume():
                return self._list()
        except SignedOut:
            pass
        self.push(screen="welcome")

    def _list(self) -> None:
        self.push(screen="loading", loading="", account_error="")
        collections = self.instagram.collections()
        self.push(screen="choose", collections=collections, unlisted=self.instagram.unlisted, progress=None)

    def do_ready(self) -> None:
        self.push()

    def do_sign_in(self) -> None:
        self._work(self._sign_in)

    def _sign_in(self, start: str = SIGN_IN) -> None:
        """Show Instagram in its own window until an account is signed in there."""
        self.push(screen="signing_in", error="", confirming=start == HOME, logged_out=False)
        self.instagram.drop_page()
        page = self.sign_in_page = self.browser.open_page(start, visible=True)
        try:
            while not self.quit.is_set():
                time.sleep(1)
                if not self._is_open(page):
                    self.push(screen="welcome")
                    return
                try:
                    if self.instagram.signed_in_on(page) and self.instagram.resume():
                        break
                except NeedsAttention:
                    self.quit.wait(5)  # the person is confirming something in that window
        finally:
            page.close()
            self.sign_in_page = None
        self.window.show()
        self._remember(forget=False)
        # The Saved page is opened once, after a moment. If Instagram refuses,
        # the person is told; it is never repeated by itself.
        self.push(screen="loading", loading="")
        if self.quit.wait((self.pace or Pace()).between_pages):
            return
        self._list()

    def _is_open(self, page: Page) -> bool:
        targets = self.browser.call("Target.getTargets")["targetInfos"]
        return any(t["targetId"] == page.target for t in targets)

    def do_show_sign_in(self) -> None:
        if self.sign_in_page:
            self.sign_in_page.show()

    def do_log_out(self) -> None:
        """For a hurry: it ends whatever is going on, and needs no connection."""
        if self._leaving.acquire(blocking=False):
            threading.Thread(target=self._log_out, daemon=True).start()

    def _log_out(self) -> None:
        try:
            self._remember(forget=True)
            if self.runner:
                self.runner.stop()
            self.instagram.sign_out(self.window)
            if self._busy.acquire(timeout=30):  # the run completes its archive
                self._busy.release()
            self.push(screen="welcome", collections=[], unlisted="", progress=None, error="",
                      account=None, account_error="", loading="", logged_out=True)
            self.window.call("Page.reload")  # leaves no names behind in the window
        except (CDPError, BrowserGone):
            pass  # closed meanwhile: the profile is deleted next
        finally:
            self._leaving.release()

    def _remember(self, **settings) -> None:
        self.settings = {k: v for k, v in {**self.settings, **settings}.items() if v}
        system.save_settings(self.folder, self.settings)

    def _forget(self) -> None:
        """Delete the browser profile, which knows whose account was used."""
        shutil.rmtree(self.folder / "browser", ignore_errors=True)

    def do_retry(self) -> None:
        self._work(self._begin)

    # ---- choosing

    def _set_folder(self, chosen: str, push: bool = True) -> None:
        try:
            path = resolve_folder(chosen)
            posts = len(Archive(path)) if is_archive(path) else 0
            info = {"path": str(path), "posts": posts, "archive": is_archive(path), "error": ""}
        except (OSError, RuntimeError) as e:
            info = {"path": chosen, "posts": 0, "archive": False,
                    "error": getattr(e, "strerror", None) or str(e)}
        self.state.update(folder=info, checked=None)
        if push:
            self.push()

    def do_folder(self, path: str) -> None:
        if path.strip():
            self._set_folder(path.strip())

    def do_choose_folder(self) -> None:
        def job():
            chosen = system.choose_folder(Path(self.state["folder"]["path"]))
            if chosen:
                self._set_folder(chosen)
        threading.Thread(target=job, daemon=True).start()

    def do_check(self) -> None:
        def job():
            self.push(checked={"running": True})
            self.push(checked=verify(Path(self.state["folder"]["path"])))
        self._work(job)

    def do_look_up(self, name: str) -> None:
        """Open an account's page once, before anything is saved from it."""
        def job():
            self.push(screen="loading", loading=f"@{account}", account_error="")
            try:
                self.push(account=self.instagram.account(account))
            except NotFound as e:
                return self.push(screen="choose", account_error=str(e))
            self.push(screen="range")
        account = read_name(name)
        if account:
            self._work(job)
        else:
            self.push(account_error="Enter the name of an account, such as @instagram, or a link to it.")

    def do_back(self) -> None:
        self.push(screen="choose")

    # ---- running

    def do_begin(self, everything: bool = False, ids: Sequence[str] = (), since: str = "", until: str = "",
                 first: Optional[int] = None, last: Optional[int] = None,
                 account: bool = False, kind: str = "both", only_new: bool = False) -> None:
        listed = self.state["collections"]
        choice = Choice(
            collections=listed if everything else
            [c for c in listed if c["id"] in ids and c["id"] != EVERYTHING],
            everything=bool(everything), only_new=bool(only_new),
            account=self.state["account"] if account else None,
            kind=kind if kind in ("posts", "reels") else "both",
            since=since if re.fullmatch(r"\d{4}-\d\d-\d\d", since or "") else "",
            until=until if re.fullmatch(r"\d{4}-\d\d-\d\d", until or "") else "",
            first=max(1, int(first or 1)), last=int(last) if last else None)
        if choice.account or choice.collections:
            self._work(lambda: self._run(choice))

    def _run(self, choice: Choice) -> None:
        folder = resolve_folder(self.state["folder"]["path"])
        self._remember(folder=str(folder))
        self.runner = Runner(self.instagram, folder, choice, self._progress, self.pace)
        self.push(screen="running", progress=asdict(self.runner.progress), stopping=False)
        try:
            with system.KeepAwake():
                result = self.runner.run()
        finally:
            self.runner = None
        self._set_folder(str(folder), push=False)
        self.push(screen="done", progress=asdict(result))
        self.window.show()

    def _progress(self, progress: Progress) -> None:
        if not progress.ended:
            self.push(progress=asdict(progress))

    def do_stop(self) -> None:
        if self.runner:
            self.runner.stop()
            self.push(stopping=True)

    def do_again(self) -> None:
        ended = (self.state.get("progress") or {}).get("ended")
        if ended == "attention":
            self.do_confirm()
        else:
            self._work(self._sign_in if ended == "signed_out" else self._list)

    def do_confirm(self) -> None:
        # Instagram's own front page leads to whatever it wants confirmed.
        self._work(lambda: self._sign_in(HOME))

    # ---- opening things

    def do_browse(self) -> None:
        system.open_path(Path(self.state["folder"]["path"]) / "index.html")

    def do_show_folder(self) -> None:
        system.open_path(Path(self.state["folder"]["path"]))

    def do_link(self, url: str) -> None:
        system.open_link(url)

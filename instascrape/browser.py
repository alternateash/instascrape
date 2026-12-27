"""Starts the browser that is already installed and talks to it.

The link is a private pipe between this process and the browser
(``--remote-debugging-pipe``). No network port is opened, so nothing else on
the computer or the network can reach the signed-in session.

Everything InstaScrape loads from the internet is loaded by the browser. This
process never opens a network connection of its own.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


class BrowserMissing(Exception):
    """No supported browser is installed."""


class BrowserGone(Exception):
    """The browser was closed or crashed."""


class CDPError(Exception):
    """The browser refused a command."""


class Stopped(Exception):
    """The person pressed Stop."""


class FetchFailed(Exception):
    """A media file could not be loaded."""

    def __init__(self, message: str, status: int = 0, offline: bool = False):
        super().__init__(message)
        self.status = status
        self.offline = offline


# ---------------------------------------------------------------- finding it

MAC_APPS = ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium", "Vivaldi")
WINDOWS_PATHS = (
    r"Google\Chrome\Application\chrome.exe",
    r"Microsoft\Edge\Application\msedge.exe",
    r"BraveSoftware\Brave-Browser\Application\brave.exe",
    r"Chromium\Application\chrome.exe",
    r"Vivaldi\Application\vivaldi.exe",
)
LINUX_NAMES = (
    "google-chrome", "google-chrome-stable", "microsoft-edge", "microsoft-edge-stable",
    "brave-browser", "chromium", "chromium-browser", "vivaldi",
)


def _is_snap(path: str) -> bool:
    """Snap browsers are sandboxed away from the folders InstaScrape needs."""
    real = os.path.realpath(path)
    if real.startswith("/snap/") or os.path.basename(real) == "snap":
        return True
    try:
        with open(real, "rb") as f:
            head = f.read(4096)
        return head.startswith(b"#!") and b"/snap/" in head
    except OSError:
        return False


def find_browser() -> str:
    candidates: List[str] = []
    if sys.platform == "darwin":
        for base in ("/Applications", str(Path.home() / "Applications")):
            candidates += [f"{base}/{n}.app/Contents/MacOS/{n}" for n in MAC_APPS]
    elif sys.platform == "win32":
        bases = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData")]
        for rel in WINDOWS_PATHS:
            candidates += [os.path.join(b, rel) for b in bases if b]
    else:
        found = [shutil.which(n) for n in LINUX_NAMES]
        candidates = [p for p in found if p and not _is_snap(p)]
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise BrowserMissing(
        "InstaScrape needs Google Chrome, Microsoft Edge, Brave, Chromium or Vivaldi. "
        "Install one of them, then open InstaScrape again."
        + (" (The Snap version of Chromium does not work.)" if sys.platform.startswith("linux") else "")
    )


# -------------------------------------------------------------- starting it

def _spawn_posix(argv: List[str]):
    """Start argv with our pipe on file descriptors 3 (in) and 4 (out)."""
    import fcntl

    def high(fd: int) -> int:
        # Keep our ends clear of 3 and 4 so the dup2 calls below cannot clash.
        new = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
        os.close(fd)
        return new

    child_in, ours_out = map(high, os.pipe())
    ours_in, child_out = map(high, os.pipe())
    actions = [
        (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
        (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
        (os.POSIX_SPAWN_DUP2, child_in, 3),
        (os.POSIX_SPAWN_DUP2, child_out, 4),
    ]
    pid = os.posix_spawn(argv[0], argv, os.environ, file_actions=actions)
    os.close(child_in)
    os.close(child_out)

    def wait(timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    return True
            except ChildProcessError:
                return True
            time.sleep(0.05)
        return False

    def kill() -> None:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass

    return ours_in, ours_out, wait, kill


def _spawn_windows(argv: List[str]):
    """Same as above. Windows passes the pipe ends as handle numbers."""
    import msvcrt

    child_in, ours_out = os.pipe()
    ours_in, child_out = os.pipe()
    handles = [msvcrt.get_osfhandle(child_in), msvcrt.get_osfhandle(child_out)]
    for h in handles:
        os.set_handle_inheritable(h, True)
    info = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
    argv = argv[:1] + ["--remote-debugging-io-pipes=%d,%d" % tuple(handles)] + argv[1:]
    proc = subprocess.Popen(argv, startupinfo=info, close_fds=True)
    os.close(child_in)
    os.close(child_out)

    def wait(timeout: float) -> bool:
        try:
            proc.wait(timeout)
            return True
        except subprocess.TimeoutExpired:
            return False

    return ours_in, ours_out, wait, proc.terminate


# ------------------------------------------------------------ talking to it

class Browser:
    """One browser process with its own profile, separate from everyday browsing."""

    def __init__(self, profile: Path, app_url: str, window=(560, 800),
                 extra_args: Optional[List[str]] = None, executable: Optional[str] = None):
        profile = Path(profile)
        if not profile.exists():
            profile.mkdir(parents=True, mode=0o700)
            # Never offer to store the Instagram password in this profile.
            (profile / "Default").mkdir()
            (profile / "Default" / "Preferences").write_text(json.dumps({
                "credentials_enable_service": False,
                "profile": {"password_manager_enabled": False},
            }))
        argv = [
            executable or find_browser(),
            "--remote-debugging-pipe",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            # Keep working at normal speed while the window is covered.
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            f"--window-size={window[0]},{window[1]}",
            *(extra_args or []),
            f"--app={app_url}",
        ]
        spawn = _spawn_windows if sys.platform == "win32" else _spawn_posix
        fd_in, fd_out, self._wait, self._kill = spawn(argv)
        # FileIO also switches the descriptors to binary mode on Windows.
        self._in = open(fd_in, "rb", buffering=0)
        self._out = open(fd_out, "wb", buffering=0)
        self._lock = threading.Lock()        # guards the waiting calls
        self._sending = threading.Lock()     # keeps messages whole
        self._ids = 0
        self._pending: Dict[int, "queue.Queue"] = {}
        self._events: "queue.Queue" = queue.Queue()
        self._handlers: List[Callable[[str, dict, Optional[str]], None]] = []
        self.gone = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._dispatch, daemon=True).start()
        self.call("Target.setDiscoverTargets", {"discover": True})

    def _read(self) -> None:
        parts: List[bytes] = []
        try:
            while True:
                chunk = self._in.read(1 << 20)
                if not chunk:
                    break
                while True:
                    head, sep, chunk = chunk.partition(b"\0")
                    parts.append(head)
                    if not sep:
                        break
                    self._receive(json.loads(b"".join(parts)))
                    parts = []
        except (OSError, ValueError):
            pass
        self.gone.set()
        with self._lock:
            waiting, self._pending = list(self._pending.values()), {}
        for q in waiting:
            q.put(None)
        self._events.put(None)

    def _receive(self, message: dict) -> None:
        if "id" in message:
            with self._lock:
                q = self._pending.pop(message["id"], None)
            if q:
                q.put(message)
        else:
            self._events.put(message)

    def _dispatch(self) -> None:
        # Handlers run on their own thread, so they may call the browser too.
        while True:
            message = self._events.get()
            if message is None:
                return
            for handler in list(self._handlers):
                try:
                    handler(message["method"], message.get("params", {}), message.get("sessionId"))
                except (BrowserGone, CDPError):
                    pass
                except Exception:  # one bad event must not silence the rest
                    traceback.print_exc()

    def on_event(self, handler: Callable[[str, dict, Optional[str]], None]) -> None:
        self._handlers.append(handler)

    def call(self, method: str, params: Optional[dict] = None,
             session: Optional[str] = None, timeout: float = 60,
             stopped: Optional[Callable[[], bool]] = None) -> dict:
        reply: "queue.Queue" = queue.Queue(1)
        with self._lock:
            if self.gone.is_set():
                raise BrowserGone("The browser window was closed.")
            self._ids += 1
            number = self._ids
            self._pending[number] = reply
            message: Dict[str, Any] = {"id": number, "method": method, "params": params or {}}
            if session:
                message["sessionId"] = session
        data = memoryview(json.dumps(message).encode() + b"\0")
        try:
            with self._sending:
                while data:
                    data = data[self._out.write(data):]
        except OSError:
            raise BrowserGone("The browser window was closed.") from None
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            try:
                result = reply.get(timeout=max(0.0, min(left, 0.25) if stopped else left))
                break
            except queue.Empty:
                if left > 0 and not (stopped and stopped()):
                    continue
                with self._lock:
                    self._pending.pop(number, None)
                if left > 0:
                    raise Stopped from None
                raise CDPError(f"{method} took too long") from None
        if result is None:
            raise BrowserGone("The browser window was closed.")
        if "error" in result:
            raise CDPError(f"{method}: {result['error'].get('message')}")
        return result.get("result", {})

    def close(self) -> None:
        try:
            self.call("Browser.close", timeout=5)
        except (BrowserGone, CDPError):
            pass
        if not self._wait(8):
            self._kill()
            self._wait(3)
        self.gone.set()

    # ---- pages

    def first_page(self, timeout: float = 30) -> "Page":
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for t in self.call("Target.getTargets")["targetInfos"]:
                if t["type"] == "page":
                    return Page(self, t["targetId"])
            time.sleep(0.1)
        raise BrowserGone("The browser did not open a window.")

    def open_page(self, url: str, visible: bool) -> "Page":
        if visible:
            params = {"url": url, "newWindow": True, "width": 520, "height": 780}
            return Page(self, self.call("Target.createTarget", params)["targetId"])
        for _ in range(10):  # just after its start, a browser is not ready for this
            try:
                made = self.call("Target.createTarget", {"url": url, "hidden": True, "background": True})
                return Page(self, made["targetId"])
            except CDPError:
                self.gone.wait(0.3)
        # Older browsers cannot keep a page out of sight: use a minimised window.
        page = self.open_page(url, visible=True)
        window = self.call("Browser.getWindowForTarget", {"targetId": page.target})["windowId"]
        self.call("Browser.setWindowBounds",
                  {"windowId": window, "bounds": {"windowState": "minimized"}})
        return page


# Loads one file inside the page. Gives up when nothing arrives for a minute.
LOAD = """async url => {
  const stop = new AbortController();
  let timer;
  const alive = () => { clearTimeout(timer); timer = setTimeout(() => stop.abort(), 60000); };
  try {
    alive();
    const r = await fetch(url, {credentials: 'omit', cache: 'no-store', signal: stop.signal});
    if (r.status !== 200) { stop.abort(); return {status: r.status}; }
    const parts = [], from = r.body.getReader();
    for (let part; !(part = await from.read()).done;) { alive(); parts.push(new Blob([part.value])); }
    return {status: 200, modified: r.headers.get('last-modified'), blob: new Blob(parts)};
  } catch (e) { return {error: String(e)}; } finally { clearTimeout(timer); }
}"""


class Page:
    def __init__(self, browser: Browser, target: str):
        self.browser = browser
        self.target = target
        self._loads: Optional[Dict[str, dict]] = None  # what became of the current download
        self.heard: Optional[List[dict]] = None  # see listen()
        self.session = browser.call(
            "Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        self.call("Page.enable")
        self.call("Runtime.enable")

    def call(self, method: str, params: Optional[dict] = None, timeout: float = 60) -> dict:
        return self.browser.call(method, params, self.session, timeout)

    def run(self, script: str, timeout: float = 60) -> Any:
        """Run JavaScript in the page and return its (awaited) value."""
        out = self.call("Runtime.evaluate", {
            "expression": script, "awaitPromise": True, "returnByValue": True}, timeout)
        if "exceptionDetails" in out:
            detail = out["exceptionDetails"]
            raise CDPError(detail.get("exception", {}).get("description") or detail.get("text", ""))
        return out.get("result", {}).get("value")

    def go(self, url: str, timeout: float = 45) -> None:
        out = self.call("Page.navigate", {"url": url}, timeout)
        if out.get("errorText") and out["errorText"] != "net::ERR_ABORTED":
            raise FetchFailed(out["errorText"], offline=True)
        self.wait_loaded(timeout)

    def wait_loaded(self, timeout: float = 45) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                state = self.run("[document.readyState, location.href]", timeout=10)
                if state[1].startswith("chrome-error:"):
                    raise FetchFailed("The page could not be loaded.", offline=True)
                if state[0] != "loading" and state[1] != "about:blank":
                    return
            except CDPError:
                pass  # the page was between two documents
            time.sleep(0.2)
        raise FetchFailed("The page took too long to load.", offline=True)

    def set_size(self, width: int, height: int) -> None:
        """Lay a hidden page out like a window of this size. It has none itself."""
        self.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 0, "mobile": False})

    def draw(self) -> bool:
        """Draw a hidden page, because lists only grow when they are drawn.

        Browsers do this only for a picture, and some not even then.
        """
        try:
            self.call("Page.captureScreenshot", {"format": "jpeg", "quality": 1}, timeout=5)
            return True
        except CDPError:
            return False

    def listen(self, part: str) -> None:
        """Collect in `heard` what this page asks for itself, and the answers."""
        if self.heard is not None:
            return
        self.heard = []
        asked: Dict[str, dict] = {}

        def on(method: str, params: dict, session: Optional[str]) -> None:
            if session != self.session:
                return
            if method == "Network.requestWillBeSent" and part in params["request"]["url"]:
                asked[params["requestId"]] = params["request"]
            elif method == "Network.responseReceived" and params["requestId"] in asked:
                asked[params["requestId"]]["status"] = params["response"]["status"]
            elif method == "Network.loadingFinished" and params["requestId"] in asked:
                sent = asked.pop(params["requestId"])
                body = self.call("Network.getResponseBody", {"requestId": params["requestId"]}, timeout=20)
                text = base64.b64decode(body["body"]).decode("utf-8", "replace") if body["base64Encoded"] else body["body"]
                self.heard.append({"sent": sent, "status": sent.get("status", 0), "url": sent["url"], "text": text})
        self.browser.on_event(on)
        self.call("Network.enable")

    def show(self) -> None:
        self.browser.call("Target.activateTarget", {"targetId": self.target})

    def close(self) -> None:
        try:
            self.browser.call("Target.closeTarget", {"targetId": self.target}, timeout=10)
        except (BrowserGone, CDPError):
            pass

    def download(self, url: str, path: Path, stopped: Callable[[], bool] = lambda: False) -> dict:
        """Save url to path, hashing it on the way.

        The page loads the file, like the photos and videos it shows itself, but
        without cookies. Browsers refuse some of them when asked any other way.
        """
        if self._loads is None:
            self.browser.on_event(self._watch)
            self.call("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0})
        self._loads = {}
        try:
            out = self.browser.call("Runtime.evaluate", {
                "expression": f"({LOAD})({json.dumps(url)})", "awaitPromise": True,
                "objectGroup": "download"}, self.session, timeout=3600, stopped=stopped)
            loaded = out["result"].get("objectId")
            if not loaded:
                raise CDPError("The page was closed during a download.")
            info = self._inside(loaded, "{status: this.status, error: this.error, modified: this.modified}")["value"]
            if info.get("error"):
                raise self._failure(url, info["error"])
            if info["status"] != 200:
                raise FetchFailed(f"HTTP {info['status']}", info["status"])
            blob = self._inside(loaded, "this.blob", by_value=False)["objectId"]
            handle = "blob:" + self.call("IO.resolveBlob", {"objectId": blob})["uuid"]
            digest, size = hashlib.sha256(), 0
            with open(path, "wb") as f:
                while True:
                    if stopped():
                        raise Stopped
                    part = self.call("IO.read", {"handle": handle, "size": 4 << 20})
                    data = part["data"]
                    raw = base64.b64decode(data) if part.get("base64Encoded") else data.encode()
                    f.write(raw)
                    digest.update(raw)
                    size += len(raw)
                    if part["eof"]:
                        break
            return {"bytes": size, "sha256": digest.hexdigest(), "last_modified": info.get("modified")}
        finally:
            try:
                self.call("Runtime.releaseObjectGroup", {"objectGroup": "download"}, timeout=10)
            except (BrowserGone, CDPError):
                pass

    def _inside(self, thing: str, expression: str, by_value: bool = True) -> dict:
        return self.call("Runtime.callFunctionOn", {
            "objectId": thing, "functionDeclaration": f"function () {{ return ({expression}); }}",
            "returnByValue": by_value, "objectGroup": "download"})["result"]

    def _watch(self, method: str, params: dict, session: Optional[str]) -> None:
        """Note why a file did not load. A page is only told that it did not."""
        if session != self.session or not method.startswith("Network."):
            return
        load = self._loads.setdefault(params.get("requestId"), {})
        if method == "Network.requestWillBeSent":
            load["url"] = params["request"]["url"]
        elif method == "Network.responseReceivedExtraInfo":
            load["status"] = params.get("statusCode") or 0
        elif method == "Network.loadingFailed":
            why = params.get("blockedReason") or (params.get("corsErrorStatus") or {}).get("corsError")
            load["refused"] = bool(why) or "BLOCKED" in params["errorText"]
            load["error"] = params["errorText"] + (f", {why}" if why else "")

    def _failure(self, url: str, told: str) -> FetchFailed:
        load: dict = {}
        for _ in range(20):  # the reason can arrive just after the failure
            load = next((one for one in list(self._loads.values()) if one.get("url") == url), {})
            if load.get("error"):
                break
            time.sleep(0.05)
        if load.get("status", 0) >= 400:
            return FetchFailed(f"HTTP {load['status']}", load["status"])
        reason = load.get("error") or told
        if load.get("refused"):
            return FetchFailed(f"The browser refused to load the file ({reason}).")
        return FetchFailed(reason, offline=True)

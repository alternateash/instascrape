"""A stand-in for instagram.com and its media servers, for the tests.

The browser under test is told to resolve every host name to this server, so
the app runs exactly as it ships, with the real addresses.
"""

from __future__ import annotations

import json
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(range(256)) * 8 + b"\xff\xd9"
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + bytes(range(256)) * 6000
CDN = "https://scontent.cdninstagram.com"
PAGE_SIZE = 3
ROW = 8  # collections the Saved page shows before it is scrolled
ACCOUNT = "4242424242424242"  # long enough never to turn up in a fingerprint by chance


# Every page names the signed-in person in its data, and in the menu.
VIEWER = '<script type="application/json">{"require":[["PolarisViewer",[],{"data":{"id":"178","username":"me"}}]]}</script>'
MENU = '<nav><a href="/explore/">Explore</a><a href="/me/"><img alt="Profilbild von me"></a></nav>'

# Like the real one: no collections on a narrow page, more of them on scrolling.
SAVED = """<title>Saved</title>%s<main><a href="/me/saved/all-posts/">All posts</a></main><script>
const all = %s, main = document.querySelector('main');
function more() {
  if (innerWidth < 1000) return setTimeout(more, 200);
  for (const [id, name] of all.splice(0, %d)) {
    const a = document.createElement('a');
    a.href = `/me/saved/x-${id}/${id}/`; a.textContent = name; a.style = 'display:block;height:400px';
    main.append(a);
  }
  const end = document.createElement('p');
  end.style.height = '1px'; main.append(end);
  new IntersectionObserver((seen, o) => { if (seen[0].isIntersecting) { o.disconnect(); end.remove(); if (all.length) setTimeout(more, 100); } }).observe(end);
}
setTimeout(more, 300);
</script>"""


def image(name, w=1080, h=1350):
    return {"original_width": w, "original_height": h, "image_versions2": {"candidates": [
        {"url": f"{CDN}/v/{name}_small.jpg?sig=x", "width": 320, "height": 400},
        {"url": f"{CDN}/v/{name}.jpg?sig=x", "width": w, "height": h},
        {"url": f"{CDN}/v/{name}_square.jpg?sig=x", "width": 1440, "height": 1440}]}}


def video(name):
    return {**image(name), "media_type": 2, "video_duration": 12.5, "video_versions": [
        {"url": f"{CDN}/v/{name}_low.mp4?sig=x", "width": 360, "height": 640},
        {"url": f"{CDN}/v/{name}.mp4?sig=x", "width": 720, "height": 1280}]}


def post(code, day, user="reporter.one", caption="A caption", **more):
    """A photo, with the private details that must not reach an archive."""
    from datetime import datetime, timezone
    taken = int(datetime.fromisoformat(f"{day}T23:30:00").replace(tzinfo=timezone.utc).timestamp())
    return {
        "pk": "1", "code": code, "taken_at": taken, "media_type": 1, "product_type": "feed",
        "caption": {"text": caption}, "like_count": 12, "comment_count": 3,
        "user": {"pk": "77", "username": user, "full_name": "Reporter", "is_private": False,
                 "friendship_status": {"following": True}},
        "has_liked": True, "has_viewer_saved": True, "saved_collection_ids": ["SECRETID"],
        "facepile_top_likers": [{"username": "SECRETFRIEND"}],
        "social_context": "Liked by SECRETFRIEND", **image(code), **more}


def reel(code, day, **more):
    return post(code, day, **{**video(code), "product_type": "clips", "play_count": 900, **more})


def album(code, day, *children):
    return post(code, day, media_type=8, carousel_media=list(children))


class FakeInstagram:
    def __init__(self, work: Path):
        self.collections = []          # [(id, name, [posts])]
        self.loose = []                # saved, in no collection
        self.fail_feed_after = None    # (number of feed answers, status, body)
        self.media_status = {}         # path fragment -> status
        self.media_body = {}           # path fragment -> bytes
        self.media_open = True         # whether pages may read the files
        self.saved_page = None         # (status, body) instead of the Saved page
        self.home = VIEWER
        self.challenge = False         # Instagram wants something confirmed
        self.log = []                  # (host, path, headers)
        self.feed_answers = 0
        self.lock = threading.Lock()
        cert, key = work / "cert.pem", work / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", "/CN=www.instagram.com", "-keyout", str(key), "-out", str(cert)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.handle(self)

            do_POST = do_GET

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def browser_args(self):
        return [f"--host-resolver-rules=MAP * 127.0.0.1:{self.server.server_address[1]}",
                "--ignore-certificate-errors"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def everything(self):
        found = {p["code"]: p for p in self.loose}
        for _, _, posts in self.collections:
            for p in posts:
                if p.get("code"):
                    found.setdefault(p["code"], p)
        return list(found.values())

    def requests(self, text):
        return [r for r in self.log if text in r[1]]

    # ----

    def handle(self, h):
        host = h.headers.get("Host", "").split(":")[0]
        url = urlparse(h.path)
        with self.lock:
            self.log.append((host, h.path, dict(h.headers)))
        if host == "scontent.cdninstagram.com":
            return self.media(h, url.path)
        if host != "www.instagram.com":
            return self.send(h, 404, b"", "text/plain")
        if h.command == "POST" and url.path == "/signin":
            return self.send(h, 302, b"", "text/html", [
                ("Location", "/"), ("Set-Cookie", "sessionid=SECRETKEY; Path=/; Secure; HttpOnly; Max-Age=9999"),
                ("Set-Cookie", f"ds_user_id={ACCOUNT}; Path=/; Secure; Max-Age=9999"),
                ("Set-Cookie", "csrftoken=tok; Path=/; Secure; Max-Age=9999")])
        signed_in = "sessionid=SECRETKEY" in h.headers.get("Cookie", "")
        if h.command == "POST" and url.path == "/confirm":
            self.challenge = False
            return self.send(h, 302, b"", "text/html", [("Location", "/")])
        if url.path == "/challenge/1/":
            return self.send(h, 200, b"<title>Confirm</title><form method=post action=/confirm></form>", "text/html")
        if signed_in and self.challenge:
            if url.path.startswith("/api/"):
                return self.json(h, 400, {"message": "checkpoint_required", "status": "fail"})
            return self.send(h, 302, b"", "text/html", [("Location", "/challenge/1/")])
        if url.path == "/accounts/login/" and signed_in:
            return self.send(h, 302, b"", "text/html", [("Location", "/")])
        if url.path == "/accounts/login/":
            return self.send(h, 200, b"<title>Login</title><form method=post action=/signin>"
                                     b"<input name=password><button>Log in</button></form>", "text/html")
        if url.path.startswith("/api/v1/"):
            if not signed_in:
                return self.json(h, 401, {"message": "login_required", "status": "fail"})
            return self.api(h, url.path[8:], {k: v[0] for k, v in parse_qs(url.query).items()})
        if url.path.endswith("/saved/"):
            if self.saved_page:
                return self.send(h, self.saved_page[0], self.saved_page[1], "text/html")
            names = json.dumps([[i, n] for i, n, _ in self.collections])
            return self.send(h, 200, (SAVED % (self.home, names, ROW)).encode(), "text/html")
        return self.send(h, 200, f"<title>Instagram</title>{self.home if signed_in else ''}home".encode(), "text/html")

    def api(self, h, path, query):
        # Instagram stopped answering these two in 2026.
        if path == f"users/{ACCOUNT}/info/":
            return self.send(h, 429, b"", "text/html")
        if path == "collections/list/":
            return self.send(h, 200, b"<!DOCTYPE html><html></html>", "text/html")
        self.feed_answers += 1
        if self.fail_feed_after and self.feed_answers > self.fail_feed_after[0]:
            _, status, body = self.fail_feed_after
            return self.json(h, status, body)
        if path == "feed/saved/posts/":
            posts = self.everything()
        else:
            posts = next((p for i, _, p in self.collections if path == f"feed/collection/{i}/posts/"), None)
            if posts is None:
                return self.json(h, 404, {"status": "fail"})
        start = int(query.get("max_id") or 0)
        more = start + PAGE_SIZE < len(posts)
        self.json(h, 200, {"items": [{"media": p} for p in posts[start:start + PAGE_SIZE]],
                           "more_available": more, **({"next_max_id": str(start + PAGE_SIZE)} if more else {})})

    def media(self, h, path):
        # Like the real servers, these let a page of Instagram read their files,
        # and refuse a request that does not say where it comes from.
        origin = h.headers.get("Origin") if self.media_open else None
        allowed = [("Vary", "Origin"), *([("Access-Control-Allow-Origin", origin),
                                          ("Cross-Origin-Resource-Policy", "cross-origin")] if origin
                                         else [("Cross-Origin-Resource-Policy", "same-origin")])]
        for fragment, status in self.media_status.items():
            if fragment in path:
                return self.send(h, status, b"no", "text/plain")
        body = next((b for f, b in self.media_body.items() if f in path), None)
        if body is None:
            body = (MP4 if path.endswith(".mp4") else JPEG) + path.encode()
        self.send(h, 200, body, "video/mp4" if path.endswith(".mp4") else "image/jpeg",
                  [("Last-Modified", "Fri, 14 Mar 2025 10:00:00 GMT"), *allowed])

    def json(self, h, status, data):
        self.send(h, status, json.dumps(data).encode(), "application/json")

    @staticmethod
    def send(h, status, body, kind, headers=()):
        h.send_response(status)
        h.send_header("Content-Type", kind)
        h.send_header("Content-Length", str(len(body)))
        if kind == "text/html":
            h.send_header("Content-Security-Policy",
                          "connect-src *.instagram.com *.fbcdn.net *.cdninstagram.com 'self'")
        for k, v in headers:
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(body)

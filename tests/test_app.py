"""Drives the real window in a real browser, against the stand-in Instagram."""

import csv
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

from instascrape import archive
from instascrape.app import App
from instascrape.browser import Page
from instascrape.instagram import Instagram
from instascrape.runner import Pace
from tests import fake_instagram
from tests.fake_instagram import ACCOUNT, FakeInstagram, album, image, post, reel, video

FAST = dict(between_posts=0, between_pages=0, rest=0, reconnect=0.05, reconnect_tries=3)


class AppTest(unittest.TestCase):
    def setUp(self):
        Instagram.look_every = 0.3
        self.work = Path(tempfile.mkdtemp())
        self.out = self.work / "archive"
        self.ig = FakeInstagram(self.work)
        self.ig.collections = [
            ("101", "Protest: footage", [
                reel("REEL_one", "2025-03-14", caption="=HYPERLINK(\"http://evil\")"),
                album("ALBUM_1", "2025-03-10", {**image("al1"), "media_type": 1}, video("al2")),
                post("PHOTO_1", "2025-02-01", caption="</script><script>alert(1)</script>"),
                post("PHOTO_2", "2024-12-31")]),
            ("102", "Sources", [post("PHOTO_1", "2025-02-01"), post("PHOTO_3", "2023-05-05")])]
        self.ig.loose = [post("LOOSE_1", "2022-01-01")]
        self.app = None

    def tearDown(self):
        if self.app:
            self.app.quit.set()
            self.app.wait()
        self.ig.close()
        shutil.rmtree(self.work, ignore_errors=True)

    # ---- helpers

    def start(self, **pace):
        self.app = App(self.work / "home", ["--headless=new", *self.ig.browser_args],
                       Pace(**{**FAST, **pace}))
        return self.app

    def js(self, script):
        return self.app.window.run(script)

    def click(self, selector):
        self.assertTrue(self.js(f"(e => e && !e.disabled && e.offsetParent && (e.click(), true))"
                                f"(document.querySelector({json.dumps(selector)}))"), selector)

    def until(self, screen, seconds=20):
        """Wait for what the person would see, not for internal state."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            now = self.js("document.querySelector('section:not([hidden])').id")
            if now == screen:
                return
            time.sleep(0.05)
        self.fail(f"window shows {now}, not {screen}: {self.text(now)}")

    def text(self, element):
        return self.js(f"document.getElementById({json.dumps(element)}).innerText")

    def submit_form(self):
        """Press the button in the Instagram window, once it shows a form."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            page = self.app.sign_in_page
            if page and page.run("!!document.forms[0]"):
                return page.run("setTimeout(() => document.forms[0].submit()), 0")
            time.sleep(0.1)
        self.fail("no form in the Instagram window")

    def sign_in(self):
        self.until("welcome")
        self.click("[data-do=sign_in]")
        self.submit_form()
        self.until("choose")

    def ready(self, **pace):
        self.start(**pace)
        self.sign_in()
        self.set("folder", str(self.out), "change")

    def set(self, element, value, event="input"):
        self.js(f"(e => {{ e.value = {json.dumps(value)}; e.dispatchEvent(new Event('{event}', "
                f"{{bubbles: true}})) }})(document.getElementById('{element}'))")

    def begin(self, *names, end="done"):
        wanted = json.dumps(names)
        self.js(f"document.querySelectorAll('#choose input[type=checkbox]').forEach(b => {{"
                f"const want = {wanted}.some(n => b.closest('label').innerText.includes(n));"
                f"if (!b.disabled && b.checked !== want) b.click(); }})")
        deadline = time.monotonic() + 5
        while self.js("document.getElementById('folder').value") != self.app.state["folder"]["path"] \
                and time.monotonic() < deadline:
            time.sleep(0.05)
        self.click("#begin")
        self.until(end)

    def saved(self, folder):
        return sorted(p.name for p in (self.out / "data" / folder).iterdir())

    def codes(self):
        return sorted({json.loads(p.read_text("utf-8"))["shortcode"] for p in self.out.glob("data/*/*.json")})

    # ---- the tests

    def test_everything_from_sign_in_to_finished_archive(self):
        self.ready()
        self.begin("Everything")
        self.assertEqual(self.text("done-title"), "Saved 6 posts")
        progress = self.app.state["progress"]
        self.assertEqual(progress["looked"], 6)
        self.assertEqual(sorted(p.name for p in (self.out / "data").iterdir()),
                         ["Not in a collection", "Protest_ footage", "Sources"])
        self.assertEqual(self.saved("Protest_ footage"), [
            "2024-12-31_reporter.one_PHOTO_2.json", "2024-12-31_reporter.one_PHOTO_2_01.jpg",
            "2025-02-01_reporter.one_PHOTO_1.json", "2025-02-01_reporter.one_PHOTO_1_01.jpg",
            "2025-03-10_reporter.one_ALBUM_1.json", "2025-03-10_reporter.one_ALBUM_1_01.jpg",
            "2025-03-10_reporter.one_ALBUM_1_02.mp4", "2025-03-10_reporter.one_ALBUM_1_02_cover.jpg",
            "2025-03-14_reporter.one_REEL_one.json", "2025-03-14_reporter.one_REEL_one_01.mp4",
            "2025-03-14_reporter.one_REEL_one_01_cover.jpg"])
        self.assertEqual(len(self.saved("Not in a collection")), 2)

        # The best full-frame version was chosen, and loaded once although two collections hold it.
        self.assertEqual(len(self.ig.requests("/v/PHOTO_1.jpg")), 1)
        self.assertFalse(self.ig.requests("_small.jpg") + self.ig.requests("_square.jpg") + self.ig.requests("_low.mp4"))

        # The post's own time, in UTC.
        record = json.loads(next(self.out.glob("data/*/*REEL_one.json")).read_text("utf-8"))
        self.assertEqual(record["posted_at"], "2025-03-14T23:30:00Z")
        self.assertEqual(record["url"], "https://www.instagram.com/reel/REEL_one/")
        self.assertEqual(record["collection"], {"id": "101", "name": "Protest: footage", "position": 1})

        # Nothing about the person who made the archive is in it.
        for path in self.out.rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                for secret in (b"SECRET", ACCOUNT.encode(), b"sig=x", b"has_liked"):
                    self.assertNotIn(secret, raw, path.name)

        # The media servers never saw the session, and settings hold only the folder.
        for host, _path, headers in self.ig.log:
            if host.startswith("scontent"):
                self.assertNotIn("Cookie", headers)
        self.assertEqual(json.loads((self.work / "home" / "settings.json").read_text()),
                         {"folder": str(self.out)})

        # Captions are data everywhere: in the spreadsheet and in the gallery.
        with open(self.out / "posts.csv", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]["caption"], "'=HYPERLINK(\"http://evil\")")
        self.assertEqual((self.out / "index.html").read_text("utf-8").count("alert(1)</script>"), 0)
        result = archive.verify(self.out)
        self.assertEqual((result["changed"], result["missing"], result["extra"]), ([], [], []))
        self.check_gallery()

    def check_gallery(self):
        page = self.app.browser.open_page((self.out / "index.html").as_uri(), visible=True)
        page.wait_loaded()
        self.assertEqual(page.run("document.querySelectorAll('.tile').length"), 6)
        self.assertEqual(page.run("document.getElementById('count').textContent"), "6")
        page.run("document.getElementById('search').value = 'alert'; document.getElementById('search').dispatchEvent(new Event('input'))")
        self.assertEqual(page.run("document.querySelectorAll('.tile').length"), 1)
        page.run("document.querySelector('.tile').click()")
        self.assertIn("</script>", page.run("document.getElementById('caption').textContent"))
        self.assertIn("Protest: footage, Sources", page.run("document.getElementById('facts').innerText"))
        page.close()

    def test_one_collection_with_ranges(self):
        self.ready()
        self.set("last", "3")
        self.set("since", "2025-02-01")
        self.set("until", "2025-03-10")
        self.assertEqual(self.text("limits").splitlines()[0],
                         "Only some of the posts: 2025-02-01 to 2025-03-10, up to number 3")
        self.begin("Protest")
        self.assertEqual(self.codes(), ["ALBUM_1", "PHOTO_1"])
        # Three posts fit on the first page, so the second was never asked for.
        self.assertEqual(len(self.ig.requests("feed/")), 1)

    def test_backwards_range_cannot_begin(self):
        self.ready()
        self.js("document.querySelector('[data-id=\"101\"]').click()")
        self.assertFalse(self.js("document.getElementById('begin').disabled"))
        self.set("first", "9")
        self.set("last", "3")
        self.assertTrue(self.js("document.getElementById('begin').disabled"))

    def test_slow_down_stops_at_once_and_the_next_run_continues(self):
        self.ig.fail_feed_after = (1, 401, {"message": "Please wait a few minutes before you try again.",
                                            "require_login": True, "status": "fail"})
        self.ready()
        self.begin("Protest", "Sources")
        self.assertEqual(self.text("done-title"), "Instagram asked to slow down")
        self.assertEqual(len(self.codes()), 3)
        self.assertEqual(self.ig.feed_answers, 2)  # it did not ask again
        self.assertEqual(archive.verify(self.out)["missing"], [])

        self.ig.fail_feed_after = None
        self.click("#again")
        self.until("choose")
        self.begin("Protest", "Sources")
        self.assertEqual(self.text("done-title"), "Saved 3 posts")
        self.assertIn("3 posts were already in the archive", self.text("done-text"))
        self.assertEqual(len(self.ig.requests("/v/REEL_one.mp4")), 1)
        result = archive.verify(self.out)
        self.assertEqual((result["changed"], result["missing"], result["extra"]), ([], [], []))

    def test_confirmation_request_brings_up_instagram(self):
        self.ready()
        self.ig.challenge = True
        self.begin("Sources")
        self.assertEqual(self.text("done-title"), "Instagram wants you to confirm something")
        self.click("#again")
        self.submit_form()
        self.until("choose")
        self.begin("Sources")
        self.assertEqual(self.text("done-title"), "Saved 2 posts")

    def test_listing_the_collections_opens_one_page_and_asks_nothing_else(self):
        self.ready()
        self.assertEqual(self.ig.requests("/api/"), [])
        # Twice where the browser does not draw hidden pages.
        self.assertIn([p for _, p, _ in self.ig.requests("/saved/")], (["/me/saved/"], ["/me/saved/"] * 2))

    def test_a_refusal_after_signing_in_is_not_repeated(self):
        for status, body, title in [
                (403, b"No", "Instagram asked you to log in again"),
                (429, b"Try later", "Instagram asked to slow down"),
                (429, b"", "Instagram asked to slow down")]:
            with self.subTest((status, body)):
                self.ig.saved_page = status, body
                self.ig.log.clear()
                self.start()
                self.until("welcome")
                self.click("[data-do=sign_in]")
                self.submit_form()
                self.until("problem")
                time.sleep(2.5)
                self.assertEqual(self.text("problem-title"), title)
                self.assertEqual(len(self.ig.requests("/saved/")), 1)
                self.assertEqual(self.ig.requests("/api/"), [])
                self.assertNotIn("/me/", self.app.state["error"])
                if status == 429:
                    self.assertIn("/you/saved/", self.app.state["error"])
                self.app.quit.set()
                self.app.wait()
                shutil.rmtree(self.work / "home")

    def test_a_long_list_of_collections_is_complete(self):
        self.ig.collections += [(str(200 + i), f"Story {i}", []) for i in range(30)]
        self.ready()
        self.assertEqual(self.js("document.querySelectorAll('#collections li').length"), 32)

    def test_the_list_is_complete_where_hidden_pages_are_not_drawn(self):
        self.ig.collections += [(str(200 + i), f"Story {i}", []) for i in range(30)]
        with unittest.mock.patch.object(Page, "draw", return_value=False):
            self.ready()
        self.assertEqual(self.js("document.querySelectorAll('#collections li').length"), 32)
        pages = [t["url"] for t in self.app.browser.call("Target.getTargets")["targetInfos"] if t["type"] == "page"]
        self.assertEqual(len(pages), 1, pages)  # only the window: the other one was closed

    def test_the_name_can_come_from_the_menu(self):
        self.ig.home = fake_instagram.MENU
        self.ready()
        self.assertIn("Protest: footage", self.text("collections"))

    def test_no_collections_is_not_a_problem(self):
        self.ig.collections = []
        self.ready()
        self.assertTrue(self.js("document.getElementById('unlisted').hidden"))
        self.begin("Everything")
        self.assertEqual(self.text("done-title"), "Saved 1 post")

    def test_everything_can_be_saved_when_the_collections_cannot_be_read(self):
        self.ig.saved_page = 200, b"<title>New design</title><a href='/me/saved/'>Saved</a>"
        self.start()
        self.until("welcome")
        self.click("[data-do=sign_in]")
        self.submit_form()
        self.until("choose", 45)
        self.set("folder", str(self.out), "change")
        self.assertIn("could not be read", self.text("unlisted"))
        self.begin("Everything")
        self.assertEqual(self.text("done-title"), "Saved 6 posts")

    def test_a_collection_that_does_not_open_is_reported(self):
        real = self.ig.api
        self.ig.api = lambda h, path, q: self.ig.json(h, 404, {}) if "collection/102" in path else real(h, path, q)
        self.ready()
        self.begin("Protest", "Sources")
        self.assertEqual(self.text("done-title"), "Saved 4 posts")
        self.assertIn("did not open this collection", self.js("document.getElementById('missed-list').textContent"))

    def test_confirmation_request_at_start(self):
        self.ready()
        self.app.quit.set()
        self.app.wait()
        self.ig.challenge = True
        self.start()
        self.until("problem")
        self.click("#problem-confirm")
        self.submit_form()
        self.until("choose")

    def test_posts_that_fail_are_listed_and_retried_next_time(self):
        self.ig.media_status = {"PHOTO_1": 410}
        self.ig.media_body = {"PHOTO_2": b"<html>an error page</html>"}
        self.ig.collections[0][2].insert(0, {"media_type": 1})  # a post that is gone
        self.ready()
        self.begin("Protest")
        self.assertEqual(self.text("done-title"), "Saved 2 posts")
        self.assertIn("3 posts could not be saved", self.text("missed"))
        with open(self.out / "not-saved.csv", encoding="utf-8-sig", newline="") as f:
            self.assertEqual([r["reason"] for r in csv.DictReader(f)], [
                "Instagram no longer shows this post.", "HTTP 410",
                "Instagram sent something that is not a photo or video."])
        self.assertFalse((self.out / ".incoming").exists())

        self.ig.media_status = self.ig.media_body = {}
        self.ig.collections[0][2].pop(0)
        self.click("#again")
        self.until("choose")
        self.begin("Protest")
        self.assertEqual(self.codes(), ["ALBUM_1", "PHOTO_1", "PHOTO_2", "REEL_one"])
        self.assertNotIn("PHOTO", (self.out / "not-saved.csv").read_text("utf-8-sig"))

    def test_deleted_posts_do_not_end_a_run_but_unknown_ones_do(self):
        gone = [{"media_type": 1} for _ in range(12)]
        self.ig.collections[0][2][:0] = gone
        odd = [{**post(f"ODD_{i}", "2025-01-01"), "carousel_media": 7} for i in range(12)]
        self.ig.collections.append(("103000", "Odd", odd))
        self.ready()
        self.begin("Protest")
        self.assertEqual(self.text("done-title"), "Saved 4 posts")
        self.click("#again")
        self.until("choose")
        self.begin("Odd")
        self.assertEqual(self.text("done-title"), "Instagram changed something")
        self.assertIn("8 posts in a row", self.js("document.getElementById('technical-text').textContent"))
        self.assertEqual(archive.verify(self.out)["missing"], [])

    def test_an_answer_that_makes_no_sense_is_explained(self):
        real = self.ig.api
        self.ready()
        self.ig.api = lambda h, path, q: self.ig.json(h, 200, {}) if "collection/" in path else real(h, path, q)
        self.begin("Protest")
        detail = self.js("document.getElementById('technical-text').textContent")
        self.assertIn("feed/collection/0/posts/", detail)

    def test_waits_out_a_lost_connection(self):
        self.ig.media_status = {"al2.mp4": 0}
        real, tries = self.ig.media, []

        def flaky(h, path):
            if "al2.mp4" in path and len(tries) < 2:
                tries.append(path)
                return h.connection.shutdown(2)
            self.ig.media_status = {}
            real(h, path)
        self.ig.media = flaky
        self.ready()
        self.begin("Protest")
        self.assertEqual(self.text("done-title"), "Saved 4 posts")

    def test_a_file_that_arrives_in_part_is_loaded_again(self):
        real, tries = self.ig.media, []

        def cut_short(h, path):
            if "al2.mp4" in path and not tries:
                tries.append(path)
                h.send_response(200)
                h.send_header("Content-Length", "5000")
                h.send_header("Access-Control-Allow-Origin", "https://www.instagram.com")
                h.end_headers()
                h.wfile.write(b"\x00\x00\x00\x18ftypmp42")
                h.wfile.flush()
                return h.connection.shutdown(2)
            real(h, path)
        self.ig.media = cut_short
        self.ready()
        self.begin("Protest")
        self.assertEqual((self.text("done-title"), len(tries)), ("Saved 4 posts", 1))
        self.assertEqual(archive.verify(self.out)["changed"], [])

    def test_a_refused_file_is_not_called_a_lost_connection(self):
        self.ig.media_open = False
        self.ready(reconnect=60)
        self.begin("Sources")
        self.assertIn("refused to load the file", self.js("document.getElementById('missed-list').textContent"))

    def test_a_warning_from_the_media_servers_stops_the_run(self):
        self.ig.media_status = {"PHOTO_1": 429}
        self.ready()
        self.begin("Sources")
        self.assertEqual(self.text("done-title"), "Instagram asked to slow down")
        self.assertEqual(self.codes(), [])

    def test_stop_works_while_a_download_hangs(self):
        waiting = threading.Event()

        def hang(h, path):
            waiting.set()
            time.sleep(30)
        self.ig.media = hang
        self.ready()
        self.begin("Sources", end="running")
        self.assertTrue(waiting.wait(10))
        self.click("#stop")
        self.until("done", 3)

    def test_stop_button(self):
        self.ready(between_posts=0.6)
        self.begin("Protest", end="running")
        self.click("#stop")
        self.until("done")
        self.assertEqual(self.text("done-title"), "Stopped")
        self.assertEqual(archive.verify(self.out)["missing"], [])

    def test_closing_the_sign_in_window_goes_back(self):
        self.start()
        self.until("welcome")
        self.click("[data-do=sign_in]")
        self.until("signing_in")
        while not self.app.sign_in_page:
            time.sleep(0.05)
        self.app.sign_in_page.close()
        self.until("welcome")
        self.sign_in()

    def cookies(self):
        return self.app.browser.call("Storage.getCookies")["cookies"]

    def test_login_is_remembered_until_logging_out(self):
        self.ready()
        self.app.quit.set()
        self.app.wait()
        self.start()
        self.until("choose")
        self.assertNotEqual(self.cookies(), [])
        self.ig.log.clear()
        self.click("[data-do=log_out]")
        self.until("welcome", 5)
        self.assertEqual(self.cookies(), [])
        self.assertEqual(self.ig.log, [])  # it needs no connection
        self.assertIn("logged out", self.text("logged-out"))
        self.assertNotIn("Protest", self.js("document.body.textContent"))
        self.app.quit.set()
        self.app.wait()
        self.assertFalse((self.work / "home" / "browser").exists())
        self.start()
        self.sign_in()

    def test_logging_out_during_a_run(self):
        waiting = threading.Event()

        def hang(h, path):
            waiting.set()
            time.sleep(30)
        self.ready()
        self.begin("Protest")
        self.click("#again")
        self.until("choose")
        self.ig.media = hang
        self.begin("Sources", "Protest", end="running")
        self.assertTrue(waiting.wait(10))
        self.click("[data-do=log_out]")
        self.until("welcome", 5)
        self.assertEqual(self.cookies(), [])
        time.sleep(1)
        self.until("welcome", 1)
        self.assertEqual(len(self.codes()), 4)
        self.assertEqual(archive.verify(self.out), {**archive.verify(self.out), "changed": [], "missing": []})
        self.sign_in()

    def test_a_crash_after_logging_out_leaves_no_profile(self):
        self.ready()
        self.click("[data-do=log_out]")
        self.until("welcome", 5)
        profile = self.work / "home" / "browser"
        with unittest.mock.patch.object(self.app, "_forget"):
            self.app.quit.set()
            self.app.wait()
        (profile / "trace").write_text("x")
        self.start()
        self.until("welcome")
        self.assertFalse((profile / "trace").exists())

    def test_other_folders_are_not_filled_up(self):
        self.out.mkdir()
        (self.out / "thesis.docx").write_text("mine")
        self.ready()
        self.begin("Sources")
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["InstaScrapedMedia", "thesis.docx"])

    def test_closing_the_window_ends_the_run_tidily(self):
        self.ready(between_posts=0.5)
        self.begin("Protest", end="running")
        time.sleep(0.8)
        self.app.browser.call("Target.closeTarget", {"targetId": self.app.window.target})
        self.assertTrue(self.app.quit.wait(5))
        self.app.wait()
        self.assertTrue(self.app.browser.gone.is_set())
        self.assertTrue((self.out / "tagmanifest-sha256.txt").exists())
        self.assertEqual(archive.verify(self.out)["extra"], [])


if __name__ == "__main__":
    sys.exit(unittest.main())

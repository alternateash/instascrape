"""The parts that need no browser."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from instascrape import archive, instagram, posts
from instascrape.archive import Archive
from instascrape.browser import _is_snap
from instascrape.runner import Choice
from tests.fake_instagram import JPEG, MP4, image, post, reel, video


class Classify(unittest.TestCase):
    def answer(self, status=200, body=None, url="https://www.instagram.com/api/v1/x/", text=None):
        return instagram.classify({"status": status, "url": url,
                                   "text": json.dumps(body or {}) if text is None else text})

    def test_reasons_to_stop(self):
        wait = {"message": "Please wait a few minutes before you try again.", "require_login": True}
        for want, args in [
            (instagram.SlowDown, dict(status=401, body=wait)),
            (instagram.SlowDown, dict(status=429)),
            (instagram.SlowDown, dict(status=400, body={"message": "feedback_required", "spam": True})),
            (instagram.SignedOut, dict(status=403, body={"message": "login_required"})),
            (instagram.SignedOut, dict(url="https://www.instagram.com/accounts/login/?next=x", text="<html>")),
            (instagram.NeedsAttention, dict(status=400, body={"message": "checkpoint_required"})),
            (instagram.NeedsAttention, dict(url="https://www.instagram.com/challenge/1/", text="<html>")),
            (instagram.NotFound, dict(status=404, text="<html>")),
            (instagram.Offline, dict(status=502, text="")),
            (instagram.Changed, dict(text="<html>")),
            (instagram.Changed, dict(text="[]")),
        ]:
            with self.subTest(args):
                self.assertRaises(want, self.answer, **args)
        self.assertRaises(instagram.Offline, instagram.classify, {"offline": "TypeError"})
        self.assertEqual(self.answer(body={"items": []}), {"items": []})


class ReadPost(unittest.TestCase):
    def test_photo_with_music_stays_a_photo(self):
        p = posts.read_post(post("ABCDE", "2025-01-01", **video("ABCDE"), original_media_type=1))
        self.assertEqual([m["role"] for m in p["media"]], ["photo"])

    def test_hidden_likes_are_unknown_not_zero(self):
        self.assertIsNone(posts.read_post(post("ABCDE", "2025-01-01", like_and_view_counts_disabled=True))["likes"])

    def test_missing_video_is_an_error_not_a_photo(self):
        raw = reel("ABCDE", "2025-01-01")
        del raw["video_versions"]
        self.assertRaises(posts.Unreadable, posts.read_post, raw)

    def test_unsafe_code_is_refused(self):
        self.assertRaises(posts.Unreadable, posts.read_post, post("../../etc", "2025-01-01"))

    def test_sparse_answers(self):
        p = posts.read_post({"code": "ABCDE", "taken_at": 0, "media_type": 1, "caption": None,
                             "user": None, "location": None, **image("a")})
        self.assertEqual((p["posted_at"], p["caption"]), ("1970-01-01T00:00:00Z", ""))


class Names(unittest.TestCase):
    def test_folder_names(self):
        for given, want in [("Food / drink", "Food _ drink"), ("..", "Collection"), ("con", "Collection con"),
                            ("  a   b. ", "a b"), ("📸 Démo", "📸 Démo"), ("100%", "100_"), ("../../x", "_.._x")]:
            self.assertEqual(archive.folder_name(given), want)

    def test_media_type_by_content(self):
        self.assertEqual(archive.media_type(MP4[:16])[0], ".mp4")
        self.assertEqual(archive.media_type(b"\0\0\0\x18ftypheic\0\0\0\0")[0], ".heic")
        self.assertRaises(archive.NotMedia, archive.media_type, b"<!doctype html>")

    def test_snap_is_recognised(self):
        self.assertFalse(_is_snap("/bin/sh"))


class Choosing(unittest.TestCase):
    def test_dates_include_both_ends(self):
        c = Choice([], since="2025-01-01", until="2025-01-31")
        self.assertEqual([c.by_date(d) for d in ("2024-12-31T23:59:59Z", "2025-01-01T00:00:00Z",
                                                 "2025-01-31T23:59:59Z", "2025-02-01T00:00:00Z")],
                         [False, True, True, False])


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.loads = []

    def tearDown(self):
        shutil.rmtree(self.root)

    def fetch(self, url, path):
        self.loads.append(url)
        body = (MP4 if ".mp4" in url else JPEG) + str(len(self.loads)).encode()
        path.write_bytes(body)
        return {"bytes": len(body), "sha256": archive.sha256(path), "last_modified": None}

    def save(self, *codes, cid="1", name="Food"):
        a = Archive(self.root)
        a.open()
        for i, code in enumerate(codes, 1):
            a.add(posts.read_post(reel(code, "2025-01-01")), {"id": cid, "name": name}, i, self.fetch)
        return a

    def test_reopening_knows_what_is_there(self):
        self.save("AAAAA").finish([])
        a = Archive(self.root)
        self.assertTrue(a.has("1", "AAAAA"))
        self.assertFalse(a.has("2", "AAAAA"))

    def test_same_name_in_other_case_gets_its_own_folder(self):
        self.save("AAAAA").finish([])
        self.save("BBBBB", cid="2", name="food").finish([])
        self.save("CCCCC", cid="1", name="Renamed").finish([])
        self.assertEqual(sorted(p.name for p in (self.root / "data").iterdir()), ["Food", "food (2)"])

    def test_verify_finds_changes_and_a_new_run_does_not_hide_them(self):
        self.save("AAAAA", "BBBBB").finish([])
        video_a = next(self.root.glob("data/Food/*AAAAA_01.mp4"))
        record_b = next(self.root.glob("data/Food/*BBBBB.json"))
        video_a.write_bytes(b"tampered")
        record_b.write_text(record_b.read_text("utf-8").replace("A caption", "Another"), "utf-8")
        (self.root / "data" / "Food" / ".DS_Store").write_text("")
        (self.root / "data" / "Food" / "note.txt").write_text("")
        want = [str(p.relative_to(self.root).as_posix()) for p in (video_a, record_b)]
        for _ in range(2):
            result = archive.verify(self.root)
            self.assertEqual(result["changed"], want)
            self.assertEqual(result["extra"], ["data/Food/note.txt"])
            self.save("CCCCC").finish([])

    def test_missing_file_is_restored_without_touching_the_rest(self):
        self.save("AAAAA").finish([])
        cover, movie = sorted(self.root.glob("data/Food/*AAAAA_01*.*"), key=lambda p: p.suffix)
        before = movie.read_bytes()
        cover.unlink()
        self.assertFalse(Archive(self.root).has("1", "AAAAA"))
        self.loads = ["x", "y"]
        self.save("AAAAA").finish([])
        self.assertEqual(len(self.loads), 3)
        self.assertEqual(movie.read_bytes(), before)
        result = archive.verify(self.root)
        self.assertEqual((result["changed"], result["missing"]), ([], []))

    def test_altered_copy_is_not_spread_to_another_collection(self):
        self.save("AAAAA").finish([])
        next(self.root.glob("data/Food/*.mp4")).write_bytes(b"tampered")
        self.save("AAAAA", cid="2", name="Two").finish([])
        self.assertNotEqual(next(self.root.glob("data/Two/*.mp4")).read_bytes(), b"tampered")

    def test_crash_loses_nothing_that_was_saved(self):
        self.save("AAAAA")  # never finished
        (self.root / ".incoming" / "half").write_bytes(b"x")
        self.save("BBBBB").finish([])
        result = archive.verify(self.root)
        self.assertEqual((result["checked"], result["missing"], result["extra"]), (6, [], []))
        self.assertFalse((self.root / ".incoming").exists())

    def test_folder_choice(self):
        self.assertEqual(archive.resolve_folder(str(self.root)), self.root)
        self.save("AAAAA").finish([])
        self.assertEqual(archive.resolve_folder(str(self.root)), self.root)

    def test_valid_bagit_package(self):
        try:
            import bagit
        except ImportError:
            self.skipTest("bagit is not installed")
        self.save("AAAAA", name="Ünï % code").finish([{"collection": "x", "position": 1, "url": None, "reason": "r"}])
        bagit.Bag(str(self.root)).validate()

    def test_full_disk_is_an_error_not_a_skipped_post(self):
        a = self.save()
        with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
            self.assertRaises(OSError, a.add, posts.read_post(reel("AAAAA", "2025-01-01")),
                              {"id": "1", "name": "Food"}, 1, self.fetch)


if __name__ == "__main__":
    unittest.main()

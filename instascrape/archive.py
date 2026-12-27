"""The archive folder: a BagIt package (RFC 8493) that people can also just open.

    index.html            browse everything offline
    posts.csv             one row per post, for a spreadsheet
    manifest-sha256.txt   a fingerprint of every file under data/
    data/<collection>/    the photos, videos and one .json record per post

The .json records are the source of truth. The other files are rebuilt from them.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import unicodedata
from base64 import b64encode
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import __version__
from .posts import now, public_url

AGENT = "InstaScrape"
FOLDER = "InstaScrapedMedia"  # unless the person chooses another
BAGIT = "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n"
INCOMING = ".incoming"  # unfinished downloads; never part of the archive
JUNK = {".DS_Store", "Thumbs.db", "desktop.ini"}
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{d}{n}" for d in ("COM", "LPT") for n in range(1, 10))}
UI = Path(__file__).parent / "ui"

Fetch = Callable[[str, Path], dict]


class NotMedia(Exception):
    """The downloaded file is not a photo or video."""


def folder_name(name: str) -> str:
    """A collection's name as a folder name that is valid on every system."""
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[<>:"/\\|?*%\x00-\x1f\x7f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")[:60].strip(" .")
    if not name or name.split(".")[0].upper() in RESERVED:
        name = f"Collection {name}".strip()
    return name


def media_type(head: bytes) -> Tuple[str, str]:
    """(extension, MIME type) from the file's first bytes, not from its address."""
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg", "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png", "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return ".heic", "image/heic"
        if brand in (b"avif", b"avis"):
            return ".avif", "image/avif"
        return ".mp4", "video/mp4"
    raise NotMedia("Instagram sent something that is not a photo or video.")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write(path: Path, content: str, bom: bool = False) -> None:
    """Replace a file in one step, so a crash never leaves half of it."""
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8-sig" if bom else "utf-8", newline="") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def read_manifest(path: Path) -> Dict[str, str]:
    entries: Dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            digest, _, name = line.partition("  ")
            if len(digest) == 64 and name:
                entries[name] = digest
    return entries


def is_archive(root: Path) -> bool:
    try:
        return AGENT in (root / "bag-info.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def resolve_folder(chosen: str) -> Path:
    """Use an empty folder or an earlier archive as it is; never fill up any other folder."""
    path = Path(chosen).expanduser()
    if is_archive(path) or not path.exists():
        return path
    if any(p.name not in JUNK for p in path.iterdir()):
        return path / FOLDER
    return path


class Archive:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.data = self.root / "data"
        self.manifest_path = self.root / "manifest-sha256.txt"
        # (collection id, shortcode) -> (record, folder name)
        self.records: Dict[Tuple[str, str], Tuple[dict, str]] = {}
        self.folders: Dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        for path in sorted(self.data.glob("*/*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                key = (record["collection"]["id"], record["shortcode"])
                record["files"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            self.records[key] = (record, path.parent.name)
            self.folders.setdefault(key[0], path.parent.name)

    def open(self) -> None:
        """Get ready to add posts."""
        self.data.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.root / INCOMING, ignore_errors=True)
        (self.root / INCOMING).mkdir()
        # Rewritten by finish(). Out of date from the first new post until then.
        (self.root / "tagmanifest-sha256.txt").unlink(missing_ok=True)
        write(self.root / "bagit.txt", BAGIT)
        if not is_archive(self.root):
            write(self.root / "bag-info.txt", f"Bag-Software-Agent: {AGENT} {__version__}\n")
        self.manifest_path.touch()

    def __len__(self) -> int:
        return len({code for _, code in self.records})

    def _folder(self, collection: dict) -> str:
        cid = collection["id"]
        if cid not in self.folders:
            taken = {n.casefold() for n in self.folders.values()}
            if self.data.exists():
                taken |= {p.name.casefold() for p in self.data.iterdir()}
            base = name = folder_name(collection["name"])
            n = 2
            while name.casefold() in taken:
                name, n = f"{base} ({n})", n + 1
            self.folders[cid] = name
        return self.folders[cid]

    def has(self, cid: str, code: str) -> bool:
        found = self.records.get((cid, code))
        if not found:
            return False
        record, folder = found
        return all((self.data / folder / f["name"]).is_file() for f in record["files"])

    def find(self, code: str, cid: Optional[str] = None) -> Optional[dict]:
        """The record of a post that is saved here, in one collection or in any."""
        if cid is not None:
            return self.records[(cid, code)][0] if self.has(cid, code) else None
        found = self._elsewhere(code)
        return found[0] if found else None

    def _elsewhere(self, code: str) -> Optional[Tuple[dict, str]]:
        """The same post, already saved through another collection."""
        for (cid, c), found in self.records.items():
            if c == code and self.has(cid, code):
                return found
        return None

    def _still_there(self, cid: str, code: str) -> Dict[Tuple[int, str], dict]:
        """Files of an incomplete post that exist already. They are never replaced."""
        record, folder = self.records.get((cid, code), ({"files": []}, ""))
        return {(f["number"], f["role"]): f for f in record["files"]
                if (self.data / folder / f["name"]).is_file()}

    def add(self, post: dict, collection: dict, position: int, fetch: Fetch) -> dict:
        """Save one post: all of its files first, then its record."""
        folder = self.data / self._folder(collection)
        folder.mkdir(parents=True, exist_ok=True)
        incoming = self.root / INCOMING
        author = re.sub(r"[^A-Za-z0-9._]", "_", post["author"]["username"] or "unknown")
        base = f"{post['posted_at'][:10]}_{author}_{post['shortcode']}"

        ready: List[Tuple[Optional[Path], dict]] = []
        twin = self._elsewhere(post["shortcode"])
        if twin:
            record, where = twin
            for f in record["files"]:
                temp = incoming / f["name"]
                shutil.copyfile(self.data / where / f["name"], temp)
                if sha256(temp) == f["sha256"]:
                    ready.append((temp, dict(f)))
            if len(ready) != len(record["files"]):
                ready = []  # the other copy was altered since; download afresh
        if not ready:
            kept = self._still_there(collection["id"], post["shortcode"])
            for m in post["media"]:
                if (m["number"], m["role"]) in kept:
                    ready.append((None, kept[(m["number"], m["role"])]))
                    continue
                temp = incoming / f"{base}_{m['number']:02}_{m['role']}"
                got = fetch(m["url"], temp)
                with open(temp, "rb") as f:
                    ext, mime = media_type(f.read(16))
                cover = "_cover" if m["role"] == "cover" else ""
                info = {"name": f"{base}_{m['number']:02}{cover}{ext}",
                        "number": m["number"], "role": m["role"],
                        "type": mime, "bytes": got["bytes"], "sha256": got["sha256"],
                        "width": m.get("width"), "height": m.get("height")}
                if m.get("seconds"):
                    info["seconds"] = m["seconds"]
                info.update(alt=m.get("alt"), source=public_url(m["url"]),
                            source_modified=got.get("last_modified"), saved_at=now())
                ready.append((temp, info))

        record = {k: v for k, v in post.items() if k != "media"}
        record.update(
            files=[info for _, info in ready],
            collection={"id": collection["id"], "name": collection["name"], "position": position},
            archived_at=now(), archived_with=f"{AGENT} {__version__}")
        for temp, info in ready:
            if temp:
                os.replace(temp, folder / info["name"])
        text = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        write(folder / f"{base}.json", text)

        # One line per file straight away, so a crash loses nothing.
        with open(self.manifest_path, "a", encoding="utf-8", newline="") as f:
            for name, digest in [(i["name"], i["sha256"]) for temp, i in ready if temp] + [
                    (f"{base}.json", hashlib.sha256(text.encode()).hexdigest())]:
                f.write(f"{digest}  data/{folder.name}/{name}\n")
        self.records[(collection["id"], post["shortcode"])] = (record, folder.name)
        return record

    # ---- the files built from the records

    def refresh(self) -> None:
        rows = sorted(self.records.values(), key=lambda r: r[0]["posted_at"], reverse=True)
        write(self.root / "posts.csv", _csv(rows), bom=True)
        write(self.root / "index.html", _gallery(rows))

    def finish(self, missed: List[dict]) -> None:
        shutil.rmtree(self.root / INCOMING, ignore_errors=True)
        self.refresh()
        self._write_missed(missed)
        # Earlier fingerprints are kept as they are, never recalculated: a file
        # that changed since it was saved must show up as changed.
        entries = read_manifest(self.manifest_path)
        for record, folder in self.records.values():
            for f in record["files"]:
                entries.setdefault(f"data/{folder}/{f['name']}", f["sha256"])
        for path in self.data.glob("*/*.json"):
            name = path.relative_to(self.root).as_posix()
            if name not in entries:
                entries[name] = sha256(path)
        write(self.manifest_path, "".join(f"{d}  {n}\n" for n, d in sorted(entries.items())))
        sizes = [p.stat().st_size for p in (self.root / n for n in entries) if p.is_file()]
        write(self.root / "bag-info.txt",
              f"Bag-Software-Agent: {AGENT} {__version__}\n"
              f"Bagging-Date: {date.today().isoformat()}\n"
              f"Payload-Oxum: {sum(sizes)}.{len(sizes)}\n"
              "External-Description: Instagram posts saved by the archive's owner. "
              "Dates are UTC.\n")
        tags = ["bagit.txt", "bag-info.txt", "manifest-sha256.txt", "posts.csv", "index.html",
                "not-saved.csv"]
        write(self.root / "tagmanifest-sha256.txt", "".join(
            f"{sha256(self.root / t)}  {t}\n" for t in tags if (self.root / t).exists()))

    def _write_missed(self, missed: List[dict]) -> None:
        """A record of the gaps, which matter as much as what was saved."""
        path = self.root / "not-saved.csv"
        rows: Dict[Tuple[str, str], dict] = {}
        if path.exists():
            with open(path, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("url"):
                        rows[(row.get("collection", ""), row["url"])] = row
        for m in missed:
            what = m["url"] or (f"position {m['position']}" if m["position"] else "whole collection")
            rows[(_cell(m["collection"]), what)] = {
                "collection": _cell(m["collection"]), "position": m["position"], "url": what,
                "reason": _cell(m["reason"]), "tried_at": now()}
        have = {(_cell(r["collection"]["name"]), code)
                for (_, code), (r, _) in self.records.items()}
        rows = {k: r for k, r in rows.items()
                if (k[0], r["url"].rstrip("/").rsplit("/", 1)[-1]) not in have}
        if not rows:
            path.unlink(missing_ok=True)
            return
        out = io.StringIO()
        sheet = csv.DictWriter(out, ["collection", "position", "url", "reason", "tried_at"],
                               extrasaction="ignore")
        sheet.writeheader()
        sheet.writerows(rows.values())
        write(path, out.getvalue(), bom=True)


def _cell(value) -> str:
    """Text for a spreadsheet. A caption must never run as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _csv(rows: List[Tuple[dict, str]]) -> str:
    out = io.StringIO()
    sheet = csv.writer(out)
    sheet.writerow(["collection", "position", "posted_at_utc", "author", "author_name", "kind",
                    "url", "caption", "location", "tagged", "likes", "comments", "plays",
                    "private_account", "files", "archived_at_utc"])
    for r, folder in rows:
        sheet.writerow([_cell(v) for v in (
            r["collection"]["name"], r["collection"]["position"], r["posted_at"],
            r["author"]["username"], r["author"]["name"], r["kind"], r["url"], r["caption"],
            (r.get("location") or {}).get("name"), " ".join(r.get("tagged") or []),
            r.get("likes"), r.get("comments"), r.get("plays"),
            "yes" if r["author"].get("private_account") else "no",
            " | ".join(f"data/{folder}/{f['name']}" for f in r["files"]), r["archived_at"])])
    return out.getvalue()


def _gallery(rows: List[Tuple[dict, str]]) -> str:
    page = (UI / "gallery.html").read_text(encoding="utf-8")
    data = json.dumps([{**r, "folder": folder} for r, folder in rows], ensure_ascii=False)
    # "<" cannot appear in the data, so a caption can never become part of the page.
    data = data.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    script = re.search(r"<script>(.*?)</script>", page, re.S)[1]
    digest = b64encode(hashlib.sha256(script.encode()).digest()).decode()
    return page.replace("{{SCRIPT_HASH}}", f"'sha256-{digest}'").replace("{{POSTS}}", data)


# ---------------------------------------------------------------- checking it

def verify(root: Path, progress: Callable[[int, int], None] = lambda done, total: None) -> dict:
    """Compare every file with the fingerprint taken when it was saved."""
    root = Path(root)
    entries = read_manifest(root / "manifest-sha256.txt")
    changed, missing = [], []
    for i, (name, digest) in enumerate(sorted(entries.items()), 1):
        path = root / name
        if not name.startswith("data/") or ".." in Path(name).parts:
            continue
        if not path.is_file():
            missing.append(name)
        elif sha256(path) != digest:
            changed.append(name)
        progress(i, len(entries))
    extra = [n for n in (p.relative_to(root).as_posix() for p in (root / "data").rglob("*") if p.is_file())
             if n not in entries and Path(n).name not in JUNK and not Path(n).name.startswith("._")]
    return {"checked": len(entries), "changed": changed, "missing": missing, "extra": sorted(extra)}

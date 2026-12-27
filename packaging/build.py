"""Builds the app for the system this runs on.

    python -m pip install pyinstaller
    python packaging/build.py

The result is a zip file in dist/.
"""

import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from instascrape import __version__  # noqa: E402

DIST, WORK = ROOT / "dist", ROOT / "packaging" / "work"
SYSTEM = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def run(*command) -> None:
    subprocess.run([str(c) for c in command], check=True)


def main() -> None:
    run(sys.executable, "-m", "PyInstaller", ROOT / "packaging" / "launch.py",
        "--name", "InstaScrape", "--windowed", "--onedir", "--noconfirm", "--clean",
        "--paths", ROOT, "--distpath", DIST, "--workpath", WORK, "--specpath", WORK,
        "--osx-bundle-identifier", "io.github.alternateash.instascrape",
        "--add-data", f"{ROOT / 'instascrape' / 'ui'}{';' if SYSTEM == 'windows' else ':'}instascrape/ui")

    name = f"InstaScrape-{__version__}-{SYSTEM}-{platform.machine().lower()}"
    if SYSTEM == "macos":
        app = DIST / "InstaScrape.app"
        plist = app / "Contents" / "Info.plist"
        # The window belongs to the browser, so this process needs no Dock icon.
        run("plutil", "-replace", "LSUIElement", "-bool", "YES", plist)
        run("plutil", "-replace", "CFBundleShortVersionString", "-string", __version__, plist)
        run("codesign", "--force", "--deep", "--sign", "-", app)
        run("ditto", "-c", "-k", "--keepParent", app, DIST / f"{name}.zip")
        program = app / "Contents" / "MacOS" / "InstaScrape"
    else:
        folder = DIST / "InstaScrape"
        shutil.make_archive(str(DIST / name), "zip", DIST, "InstaScrape")
        program = folder / ("InstaScrape.exe" if SYSTEM == "windows" else "InstaScrape")
    run(program, "self-test")
    print(f"Built dist/{name}.zip")


if __name__ == "__main__":
    main()

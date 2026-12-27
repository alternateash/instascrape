"""Command line: `instascrape` opens the window, `instascrape verify` checks an archive."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, system
from .archive import is_archive, verify
from .browser import BrowserGone, BrowserMissing


def _tell(message: str) -> None:
    """Show an error even when the app was started with a double click."""
    print(message, file=sys.stderr)
    if system.MAC:
        import subprocess
        subprocess.run(["osascript", "-e", "on run argv", "-e",
                        'display alert "InstaScrape" message (item 1 of argv)', "-e", "end run",
                        message], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif system.WINDOWS:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, message, "InstaScrape", 0x30)  # type: ignore


def _verify(folder: Path) -> int:
    if not is_archive(folder):
        print(f"{folder} is not an InstaScrape archive.", file=sys.stderr)
        return 2
    result = verify(folder)
    for problem in ("changed", "missing", "extra"):
        for name in result[problem]:
            print(f"{problem}: {name}")
    if result["changed"] or result["missing"]:
        return 1
    print(f"All {result['checked']} files are unchanged since they were saved.")
    return 0


def _self_test() -> int:
    """Used by the release builds: does the packaged app start and draw its window?"""
    import shutil
    import tempfile
    from .app import App
    folder = Path(tempfile.mkdtemp())
    # No name resolves, so nothing is contacted and the window says so.
    app = App(folder / "home", ["--headless=new", "--host-resolver-rules=MAP * ~NOTFOUND"])
    shown = ""
    for _ in range(100):
        shown = app.window.run("document.querySelector('section:not([hidden]) h1')?.textContent || ''")
        if shown:
            break
        app.quit.wait(0.2)
    app.quit.set()
    app.wait()
    shutil.rmtree(folder, ignore_errors=True)
    print(f"InstaScrape {__version__}: {shown}")
    return 0 if shown == "Instagram could not be reached" else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="instascrape", description="Keep your own copy of the "
                                     "Instagram posts you have saved.")
    parser.add_argument("--version", action="version", version=f"InstaScrape {__version__}")
    commands = parser.add_subparsers(dest="command")
    check = commands.add_parser("verify", help="check that an archive is unchanged")
    check.add_argument("folder", type=Path)
    commands.add_parser("self-test", help="check that the app can start on this computer")
    args = parser.parse_args()
    if args.command == "self-test":
        return _self_test()
    if args.command == "verify":
        return _verify(args.folder)

    from .app import App
    folder = system.app_folder()
    only_one = system.OnlyOne(folder)
    if not only_one.first:
        return 0
    try:
        app = App(folder, only_one=only_one)
        app.wait()
    except BrowserMissing as e:
        _tell(str(e))
        return 1
    except BrowserGone:
        _tell("The browser closed before InstaScrape could start. Please try again.")
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

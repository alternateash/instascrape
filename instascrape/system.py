"""The few things that differ between macOS, Windows and Linux."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Optional

from .archive import FOLDER

MAC, WINDOWS = sys.platform == "darwin", sys.platform == "win32"


def app_folder() -> Path:
    """Where the browser profile and the last used folder are kept."""
    home = Path.home()
    if MAC:
        return home / "Library" / "Application Support" / "InstaScrape"
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / "InstaScrape"
    return Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "instascrape"


def default_archive() -> Path:
    # Not Documents or Desktop: many computers copy those to a cloud service.
    return Path.home() / FOLDER


def load_settings(folder: Path) -> dict:
    try:
        data = json.loads((folder / "settings.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(folder: Path, settings: dict) -> None:
    (folder / "settings.json").write_text(json.dumps(settings), encoding="utf-8")


def open_path(path: Path) -> None:
    if MAC:
        subprocess.Popen(["open", str(path)])
    elif WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)], stderr=subprocess.DEVNULL)


def open_link(url: str) -> None:
    if url.startswith(("https://www.instagram.com/", "https://github.com/")):
        webbrowser.open(url)


MAC_PICKER = """on run argv
activate
try
  set chosen to choose folder with prompt "Where should the archive go?" default location (POSIX file (item 1 of argv))
  return POSIX path of chosen
on error number -128
  return ""
end try
end run"""

WINDOWS_PICKER = """Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = 'Where should the archive go?'
$d.SelectedPath = $env:INSTASCRAPE_START
$top = New-Object System.Windows.Forms.Form -Property @{TopMost = $true}
if ($d.ShowDialog($top) -eq 'OK') { [Console]::Write($d.SelectedPath) }"""


def choose_folder(start: Path) -> Optional[str]:
    """The system's own folder dialog. None if cancelled or not available."""
    while not start.is_dir() and start != start.parent:
        start = start.parent
    env = None
    if MAC:
        command = ["osascript", "-e", MAC_PICKER, str(start)]
    elif WINDOWS:
        command = ["powershell", "-NoProfile", "-STA", "-Command", WINDOWS_PICKER]
        env = {**os.environ, "INSTASCRAPE_START": str(start)}
    elif shutil.which("zenity"):
        command = ["zenity", "--file-selection", "--directory", f"--filename={start}/"]
    elif shutil.which("kdialog"):
        command = ["kdialog", "--getexistingdirectory", str(start)]
    else:
        return None
    flags = {"creationflags": 0x08000000} if WINDOWS else {}  # no console window
    out = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, **flags)
    return out.stdout.decode("utf-8", "replace").strip() or None


class KeepAwake:
    """Stops the computer from falling asleep during a run. The screen may turn off."""

    def __enter__(self) -> "KeepAwake":
        self._helper = None
        if MAC:
            self._helper = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif WINDOWS:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # type: ignore[attr-defined]
        elif shutil.which("systemd-inhibit"):
            self._helper = subprocess.Popen(
                ["systemd-inhibit", "--what=idle:sleep", "--who=InstaScrape",
                 "--why=Saving posts", "sleep", "infinity"], stderr=subprocess.DEVNULL)
        return self

    def __exit__(self, *_exc) -> None:
        if self._helper:
            self._helper.terminate()
            self._helper.wait()
        elif WINDOWS:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)  # type: ignore[attr-defined]


class OnlyOne:
    """Makes sure a single copy runs. A second one asks the first to come forward."""

    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self._knock = folder / "show"
        self._file = open(folder / "lock", "a+b")
        try:
            if WINDOWS:
                import msvcrt
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.first = True
            self._knock.unlink(missing_ok=True)
        except OSError:
            self.first = False
            self._knock.touch()

    def knocked(self) -> bool:
        if self._knock.exists():
            self._knock.unlink(missing_ok=True)
            return True
        return False

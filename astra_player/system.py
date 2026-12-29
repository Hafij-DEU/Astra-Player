"""What differs between Linux and Windows, in one place.

`prepare()` runs before any other module of the app is imported (see
packaging/windows/reefora_player.py): it sets the folders, the PATH of the
bundled tools and the way child processes start. On Linux nothing here changes
anything.
"""

import os
import subprocess
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"
EXE = ".exe" if WINDOWS else ""

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002


def prepare(tools=None):
    """Windows only: settings in %APPDATA%, data in %LOCALAPPDATA%, bundled tools on PATH."""
    if not WINDOWS:
        return
    home = Path.home()
    os.environ.setdefault("XDG_CONFIG_HOME", os.environ.get("APPDATA") or str(home / "AppData" / "Roaming"))
    os.environ.setdefault("XDG_DATA_HOME", os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local"))
    if tools and os.path.isdir(tools):
        os.environ["PATH"] = str(tools) + os.pathsep + os.environ.get("PATH", "")
    _hide_consoles()


def _hide_consoles():
    """Start yt-dlp, ffmpeg and whisper without a console window flashing up."""
    original = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        if len(args) < 14:  # creationflags not given by position
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        # A windowed app has no console input to pass on.
        if len(args) < 4 and kwargs.get("stdin") is None:
            kwargs["stdin"] = subprocess.DEVNULL
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = init


def keep_awake(on):
    """GTK cannot keep Windows awake, so ask Windows itself. Call from the main thread."""
    if WINDOWS:
        import ctypes
        flags = _ES_CONTINUOUS | ((_ES_SYSTEM_REQUIRED | _ES_DISPLAY_REQUIRED) if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))


def keep_above(title):
    """Put this app's window with this title above all others. Returns True when it worked."""
    if not WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.SetWindowPos.restype = wintypes.BOOL
    window = user32.FindWindowW(None, title)
    topmost, no_size, no_move, no_activate = wintypes.HWND(-1), 0x1, 0x2, 0x10
    return bool(window and user32.SetWindowPos(window, topmost, 0, 0, 0, 0, no_size | no_move | no_activate))


def language():
    """The display language of Windows, such as "tr_TR"; "" elsewhere or when unknown."""
    if not WINDOWS:
        return ""
    import ctypes
    import locale
    return locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), "")

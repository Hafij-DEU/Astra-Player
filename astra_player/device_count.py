"""Counts this device once a day, so the developer knows how many devices use the app.

It sends the app's name, its version, the system and a code. The code is a hash of the app, the
month and the device's own machine number: the same all month, also after a reinstall, and another
one next month. The machine number never leaves the device. No name, file or account is sent.
The "Count this device" setting turns it off.
"""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

SERVER = "https://app-counter.hafijbd.workers.dev"
FIRST_WAIT = 24 * 3600           # a new device waits, so that it can be turned off before anything is sent
AGAIN = 3600                     # seconds between two looks while the app is open
SETTING = "Count this device"
SETTING_HINT = ("Once a day, tells the developer that one more device uses this app. It sends the version, "
                "the system and a code that changes every month, no name and no files.")
_LOCK = threading.Lock()


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)


def enabled(path):
    return _load(path).get("off") is not True


def set_enabled(path, on):
    with _LOCK:
        data = _load(path)
        data["off"] = not on
        try:
            _save(path, data)
        except OSError:
            pass


def machine():
    """The number the system itself gives this computer, or None."""
    if sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                return winreg.QueryValueEx(key, "MachineGuid")[0]
        except OSError:
            return None
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                 capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        return next((s.split('"')[3] for s in out.splitlines() if "IOPlatformUUID" in s), None)
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path, encoding="ascii") as f:
                number = f.read().strip()
        except (OSError, ValueError):
            continue
        if len(number) == 32:
            return number
    return None


def code(app, day, number):
    return hashlib.sha256(f"{app}|{day[:7]}|{number}".encode()).hexdigest()


def tick(app, version, path, number=None, server=SERVER, now=None):
    """Sends when this device was not counted today. Answers "sent", or why it did not send."""
    with _LOCK:
        data = _load(path)
        if data.get("off") is True:
            return "off"
        now = time.time() if now is None else now
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        since = data.get("since")
        if not isinstance(since, (int, float)):
            data["since"] = int(now)
            _save(path, data)
            return "new"
        if 0 <= now - since < FIRST_WAIT:
            return "new"
        if data.get("day") == day:
            return "today"
    number = number or machine()
    if not number:
        return "no machine number"
    system = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
    body = json.dumps({"app": app, "version": version, "os": system, "code": code(app, day, number)})
    request = urllib.request.Request(server + "/v1/count", body.encode(), {
        "Content-Type": "application/json", "User-Agent": "device-count"})
    with urllib.request.urlopen(request, timeout=20) as answer:
        if answer.status != 204:
            return f"the counter answered {answer.status}"
    with _LOCK:
        data = _load(path)       # the setting may have changed meanwhile
        data["day"] = day
        _save(path, data)
    return "sent"


def start(app, version, path):
    """Looks a few seconds from now and then every hour, in a thread that ends with the app."""
    def work():
        time.sleep(10)
        while True:
            try:
                tick(app, version, path)
            except (OSError, ValueError):
                pass             # offline: the next look tries again
            time.sleep(AGAIN)
    threading.Thread(target=work, name="device-count", daemon=True).start()

"""Check GitHub for a newer Reefora Player release and install it on request.

Linux takes the .deb of a release and Windows its -Setup.exe. A release without
a package for this system is not offered on Windows.

Only the release list is read automatically (once a day, opt-out in
Preferences). The .deb is downloaded and installed only when the user presses
Update; apt then also installs any newly recommended extras.
"""

import hashlib
import http.client
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from gi.repository import GLib

from . import system

PACKAGE = "-Setup.exe" if system.WINDOWS else "_all.deb"
REPO = "Hafij-DEU/Astra-Player"
SOURCES = ("https://app-counter.hafijbd.workers.dev/v1/github", "https://api.github.com")
CHECK_INTERVAL = 24 * 3600


def parse_version(text):
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:3]) if nums else ()


def newer(latest, current):
    return parse_version(latest) > parse_version(current)


def pick(data):
    """The latest release as {version, page, notes, deb, sha256}. The package counts only when it is
    on this app's own release page and GitHub gives its checksum."""
    page = f"https://github.com/{REPO}/releases/"
    deb = sha256 = ""
    for asset in data.get("assets") or []:
        url, digest = asset.get("browser_download_url") or "", asset.get("digest") or ""
        if url.startswith(page + "download/") and url.endswith(PACKAGE) \
                and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
            deb, sha256 = url, digest[7:].lower()
            break
    notes = [re.sub(r"\*\*|`", "", line.strip()[2:]) for line in (data.get("body") or "").splitlines()
             if line.strip().startswith(("- ", "* "))]
    version = str(data.get("tag_name") or "").lstrip("v")
    return {"version": version, "page": f"{page}tag/v{version}", "notes": notes[:8],
            "deb": deb, "sha256": sha256}


def fetch_latest(timeout=15):
    """The latest release (see pick). The developer's server is asked first: it asks GitHub with its
    own key, so GitHub's 60 checks per hour and network do not apply. GitHub is the fallback."""
    error = None
    for source in SOURCES:
        req = urllib.request.Request(f"{source}/repos/{REPO}/releases/latest",
                                     headers={"Accept": "application/vnd.github+json",
                                              "User-Agent": "astra-player"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
            if isinstance(data, dict):
                return pick(data)
            error = ValueError("unexpected answer")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            error = exc
    raise OSError(str(error))


def check_async(current, callback, checked):
    """checked() on the main loop when an answer came; callback(release) when it is newer."""
    def worker():
        try:
            release = fetch_latest()
        except OSError:
            return
        GLib.idle_add(lambda: checked() and False)
        if newer(release["version"], current) and (release["deb"] or not system.WINDOWS):
            GLib.idle_add(lambda: callback(release) and False)

    threading.Thread(target=worker, daemon=True).start()


def due(last_check, now=None):
    now = time.time() if now is None else now
    return not last_check or now - last_check >= CHECK_INTERVAL or last_check > now


def installable(release):
    return bool(release["deb"]) and (system.WINDOWS or os.path.exists("/usr/bin/apt-get"))


def install_async(release, done):
    """Download the .deb, compare its checksum and install it with pkexec apt; done(error_or_None)
    on the main loop."""
    def worker():
        try:
            if system.WINDOWS:
                # The installer outlives this app, so its folder stays.
                folder = Path(tempfile.mkdtemp(prefix="reefora-player-update-"))
                err = _install(release, folder / "Reefora-Player-Setup.exe")
                GLib.idle_add(lambda: done(err) and False)
                return
            with tempfile.TemporaryDirectory(prefix="astra-update-") as folder:
                err = _install(release, Path(folder) / "update.deb")
        except (OSError, http.client.HTTPException) as exc:
            err = str(exc)
        GLib.idle_add(lambda: done(err) and False)

    threading.Thread(target=worker, daemon=True).start()


def _install(release, path):
    req = urllib.request.Request(release["deb"], headers={"User-Agent": "astra-player"})
    digest = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=120) as resp, open(path, "wb") as fh:
        while chunk := resp.read(256 * 1024):
            digest.update(chunk)
            fh.write(chunk)
    if digest.hexdigest() != release["sha256"]:
        return "the download does not match its checksum, so it was not installed"
    if system.WINDOWS:
        # /SILENT shows the progress only; the installer waits for this app to close.
        subprocess.Popen([str(path), "/SILENT", "/CLOSEAPPLICATIONS", "/UPDATE=1"])
        return None
    proc = subprocess.run(["pkexec", "apt-get", "install", "-y", str(path)], capture_output=True, text=True)
    if proc.returncode == 0:
        return None
    if proc.returncode in (126, 127):
        return "cancelled"
    return (proc.stderr.strip().splitlines() or [f"apt exited with {proc.returncode}"])[-1]

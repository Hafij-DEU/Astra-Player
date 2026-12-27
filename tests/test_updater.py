"""The in-app updater: which release and package it takes."""

import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from astra_player import updater  # noqa: E402

OWN = f"https://github.com/{updater.REPO}/releases/download/v1.2.0/astra-player_1.2.0_all.deb"


def release(url=OWN, digest="sha256:" + "A" * 64):
    return {"tag_name": "v1.2.0", "body": "## New\n- **One** `thing`\ntext",
            "assets": [{"browser_download_url": url, "digest": digest}]}


def test_pick():
    got = updater.pick(release())
    assert (got["version"], got["notes"], got["deb"], got["sha256"]) == ("1.2.0", ["One thing"], OWN, "a" * 64)
    assert updater.newer(got["version"], "1.1.9") and not updater.newer(got["version"], "1.2.0")


def test_package_from_elsewhere_or_without_checksum_is_not_used():
    assert not updater.pick(release(url="https://example.com/x_all.deb"))["deb"]
    assert not updater.pick(release(digest=None))["deb"]


def test_github_is_asked_when_the_server_does_not_answer():
    asked = []

    def urlopen(req, timeout):
        asked.append(req.full_url)
        if len(asked) == 1:
            raise OSError("down")
        answer = mock.MagicMock()
        answer.__enter__.return_value.read.return_value = json.dumps(release()).encode()
        return answer

    with mock.patch.object(updater.urllib.request, "urlopen", urlopen):
        assert updater.fetch_latest()["version"] == "1.2.0"
    assert asked[0].startswith(updater.SOURCES[0]) and asked[1].startswith("https://api.github.com/")

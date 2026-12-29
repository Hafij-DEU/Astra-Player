"""Unit tests for the DASH manifest of very long web videos (no display, no network)."""

import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.request import url2pathname

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from astra_player import dash  # noqa: E402

NS = {"m": "urn:mpeg:dash:schema:mpd:2011"}
MB = 1024 * 1024


def server(files):
    """A fetch() over {url: [(atom type, size), …]} that never builds the atoms' bodies."""
    def fetch(url, start, length):
        offset = 0
        for kind, size in files[url]:
            if start == offset:
                if size >= 2 ** 32:
                    return struct.pack(">I4sQ", 1, kind, size)[:length]
                return struct.pack(">I4s", size, kind) + b"\0" * 8
            offset += size
        raise OSError("416")
    return fetch


SPLIT = [(b"ftyp", 40), (b"moov", 778), (b"sidx", 280940), (b"moof", 700), (b"mdat", 9000)]
FILES = {
    "https://x/huge": [(b"ftyp", 32), (b"moov", 110 * MB), (b"mdat", 22 * 1024 * MB)],
    "https://x/v?a=1&b=2": SPLIT,
    "https://x/a": SPLIT,
    "https://x/no-sidx": [(b"ftyp", 40), (b"moov", 778), (b"moof", 700), (b"mdat", 9000)],
}
VIDEO = {"url": "https://x/v?a=1&b=2", "protocol": "https", "ext": "mp4", "vcodec": "vp09.00.31.08",
         "acodec": "none", "width": 960, "height": 720, "tbr": 3236.5}
AUDIO = {"url": "https://x/a", "protocol": "https", "ext": "m4a", "vcodec": "none",
         "acodec": "mp4a.40.5", "tbr": 66}
SINGLE = {"url": "https://x/huge", "protocol": "https", "ext": "mp4", "vcodec": None, "acodec": None}


class DashTest(unittest.TestCase):
    def make(self, url="https://x/huge", duration=117040.746, formats=(AUDIO, SINGLE, VIDEO)):
        return dash.for_long_video(url, duration, list(formats), tempfile.mkdtemp(), server(FILES))

    def test_long_video_gets_a_manifest(self):
        uri = self.make()
        self.assertTrue(uri.startswith("file://") and uri.endswith(".mpd"))
        root = ET.parse(url2pathname(uri[len("file://"):])).getroot()
        self.assertEqual(root.get("mediaPresentationDuration"), "PT117040.746S")
        self.assertEqual([b.text for b in root.iterfind(".//m:BaseURL", NS)],
                         ["https://x/v?a=1&b=2", "https://x/a"])
        self.assertEqual(root.find(".//m:SegmentBase", NS).get("indexRange"), "818-281757")
        self.assertEqual(root.find(".//m:Initialization", NS).get("range"), "0-817")

    def test_short_videos_stay_single_files(self):
        self.assertIsNone(self.make(duration=600))
        self.assertIsNone(self.make(duration=None))

    def test_needs_both_streams_with_an_index(self):
        self.assertIsNone(self.make(formats=[SINGLE, VIDEO]))
        self.assertIsNone(self.make(formats=[SINGLE, VIDEO, {**AUDIO, "url": "https://x/no-sidx"}]))

    def test_picks_best_playable_video(self):
        low = {**VIDEO, "height": 360}
        av1 = {**VIDEO, "height": 1080, "vcodec": "av01.0.08M.08"}
        uhd = {**VIDEO, "height": 2160}
        self.assertEqual(dash.pick_pair([low, av1, uhd, VIDEO, AUDIO]), (VIDEO, AUDIO))


if __name__ == "__main__":
    unittest.main()

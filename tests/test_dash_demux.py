"""Plays a small DASH video from a local server through playbin (no display, no sound)."""

import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from astra_player import dash_demux  # noqa: E402

Gst.init(None)
READY = dash_demux.register()


def serve(folder):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            data = (Path(folder) / self.path.lstrip("/")).read_bytes()
            total, start = len(data), 0
            span = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
            if span:
                start = int(span[1])
                data = data[start:int(span[2]) + 1 if span[2] else None]
            self.send_response(206 if span else 200)
            if span:
                self.send_header("Content-Range", f"bytes {start}-{start + len(data) - 1}/{total}")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@unittest.skipUnless(READY and shutil.which("ffmpeg"), "needs dashdemux2 and ffmpeg")
class DashDemuxTest(unittest.TestCase):
    def test_plays_and_seeks_with_the_new_demuxer(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            made = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=160x90:r=10", "-f", "lavfi", "-i", "sine",
                 "-t", "60", "-c:v", "libx264", "-g", "20", "-pix_fmt", "yuv420p", "-c:a", "aac",
                 "-f", "dash", "-single_file", "1", "-seg_duration", "2", "v.mpd"], cwd=folder)
            self.assertEqual(made.returncode, 0)
            server = serve(folder)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            playbin, used = Gst.ElementFactory.make("playbin", None), []
            playbin.connect("deep-element-added", lambda _p, parent, e: used.append(
                (e.get_factory().get_name() if e.get_factory() else "", parent.get_name())))
            for sink in ("video-sink", "audio-sink"):
                fake = Gst.ElementFactory.make("fakesink", None)
                fake.set_property("sync", True)
                playbin.set_property(sink, fake)
            playbin.set_property("uri", f"http://127.0.0.1:{server.server_port}/v.mpd")
            self.addCleanup(playbin.set_state, Gst.State.NULL)
            playbin.set_state(Gst.State.PLAYING)
            self.assertGreater(self.reach(playbin, 1), 0.9)
            self.assertEqual((playbin.get_property("n-video"), playbin.get_property("n-audio")), (1, 1))
            self.assertTrue(playbin.seek_simple(
                Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, 40 * Gst.SECOND))
            self.assertGreater(self.reach(playbin, 41), 40)
            names = [name for name, _parent in used]
            self.assertEqual(names.count(dash_demux.NAME), 1, "nested in itself")
            self.assertIn("dashdemux2", names)
            self.assertNotIn("dashdemux", names)

    def reach(self, playbin, seconds):
        end, position = time.time() + 20, 0
        while time.time() < end and position < seconds:
            error = playbin.get_bus().timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR)
            self.assertIsNone(error, error and error.parse_error())
            ok, now = playbin.query_position(Gst.Format.TIME)
            position = now / Gst.SECOND if ok else 0
        return position


if __name__ == "__main__":
    unittest.main()

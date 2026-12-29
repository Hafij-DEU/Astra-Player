"""Check the packaged Windows app from the inside: real window, real files, real tools."""

import faulthandler
import os
import shutil
import subprocess
import tempfile
import time
import traceback
from pathlib import Path


def run(folder):
    folder.mkdir(parents=True, exist_ok=True)
    os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="player-config-")
    os.environ["XDG_DATA_HOME"] = tempfile.mkdtemp(prefix="player-data-")
    report = open(folder / "results.txt", "w", encoding="utf-8", buffering=1)
    faulthandler.enable(report)  # where a native crash happened
    failed = []

    def check(name, ok, detail=""):
        report.write(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}\n")
        if not ok:
            failed.append(name)

    try:
        _checks(folder, check, lambda text: report.write(f"[info] {text}\n"))
    except Exception:  # a crash must reach the report, there is no console
        report.write(traceback.format_exc())
        failed.append("crash")
    report.write(f"{len(failed)} failed\n")
    report.close()
    return 1 if failed else 0


def _checks(folder, check, info):
    def tool(name, *args):
        path = shutil.which(name) or shutil.which(name, path=os.environ["ASTRA_WHISPER_DIR"])
        if not path:
            return ""
        out = subprocess.run([path, *args], capture_output=True, text=True, errors="replace", timeout=90)
        return (out.stdout + out.stderr).strip()

    for name, args, want in (("ffmpeg", ["-version"], "ffmpeg version"), ("yt-dlp", ["--version"], "20"),
                             ("deno", ["--version"], "deno"), ("whisper-cli", ["--help"], "usage")):
        out = tool(name, *args)
        check(f"{name} runs", want in out, f"{out[:60]!r}")

    media = Path(tempfile.mkdtemp(prefix="player-media-")) / "Vidéo Şarkı বাংলা #1"
    media.mkdir()
    clip = media / "test clip.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "60",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-c:a", "aac", str(clip)], check=True)
    clip.with_suffix(".srt").write_text("1\n00:00:00,000 --> 00:01:00,000\nSubtitle Şığ\n", encoding="utf-8")
    codecs = {"hevc.mp4": ["-c:v", "libx265", "-c:a", "ac3"], "vp9.webm": ["-c:v", "libvpx-vp9", "-c:a", "libopus"],
              "mpeg2.ts": ["-c:v", "mpeg2video", "-c:a", "mp2"], "divx.avi": ["-c:v", "mpeg4", "-c:a", "libmp3lame"],
              "song.flac": ["-vn", "-c:a", "flac"]}
    for name, args in codecs.items():
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-t", "8", "-map", "0:v?", "-map", "0:a",
                        *args, str(media / name)] if "-vn" not in args else
                       ["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-t", "8", *args, str(media / name)], check=True)

    info("test files made")
    from astra_player.app import AstraApp  # first: it asks for the right GTK version

    from gi.repository import Gio, GLib, Gtk

    from astra_player import __version__, export, system, whisper, youtube
    from astra_player.playlist import path_to_uri, uri_to_path

    check("path and URI round trip", uri_to_path(path_to_uri(clip)) == clip, path_to_uri(clip))
    check("yt-dlp found by the app", youtube.have_ytdlp(), str(youtube.ytdlp_command()))
    check("ffmpeg found by the app", export.available())
    check("speech engine found by the app", whisper.find_backend() is not None, str(whisper.find_backend()))

    info("starting the app")
    app = AstraApp()
    app.set_flags(app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)
    app.register(None)
    app.settings["whats_new_seen"] = __version__
    app.settings["check_updates"] = False
    info("registered")
    app.activate()
    info("activated")
    win, context = app.window, GLib.MainContext.default()
    errors = []
    win.engine.connect("error", lambda _e, message: errors.append(message))

    def wait(test, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            while context.pending():
                context.iteration(False)
            if test():
                return True
            time.sleep(0.01)
        return False

    def picture(name, widget=None):
        widget = widget or win
        paintable, snapshot = Gtk.WidgetPaintable.new(widget), Gtk.Snapshot()
        wait(lambda: False, 0.5)
        paintable.snapshot(snapshot, widget.get_width(), widget.get_height())
        node = snapshot.to_node()
        if node is not None:
            widget.get_native().get_renderer().render_texture(node, None).save_to_png(str(folder / name))

    engine = win.engine
    info(f"GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}, OpenGL video path: {engine.gl}")
    check("window opens", wait(win.get_mapped))
    picture("idle.png")
    win.open_uris([path_to_uri(clip)])
    check("local file plays", wait(lambda: engine.playing and (engine.position() or 0) > 1), f"{engine.position()} {errors}")
    check("subtitle next to the file", bool(win.playlist.current.suburi), str(win.playlist.current.suburi))
    check("has video and audio", engine.has_video() and len(engine.audio_tracks()) == 1, str(engine.video_size()))
    picture("playing.png")
    engine.seek(40)
    check("seeks", wait(lambda: (engine.position() or 0) > 40.3), str(engine.position()))
    engine.pause()
    check("pauses", wait(lambda: not engine.playing))
    engine.play()
    wait(lambda: engine.playing)
    win.toggle_pip()
    wait(lambda: False, 1)
    check("picture in picture stays on top", bool(win.pip) and system.keep_above(win.pip.get_title()))
    win.leave_pip()
    for name in codecs:
        errors.clear()
        engine.load(path_to_uri(media / name))
        check(f"plays {name}", wait(lambda: engine.playing and (engine.position() or 0) > 0.7), f"{engine.position()} {errors}")

    done = []
    out = media / "cut.mkv"
    export.Export(export.build_command(path_to_uri(clip), 5, 10, out, False), 5, lambda _f: None, done.append)
    check("saves a clip", wait(lambda: bool(done)) and done[0] is None and out.stat().st_size > 1000, str(done))

    # The network checks tell, but a site that blocks the build machine must not fail the build.
    errors.clear()
    engine.load("https://raw.githubusercontent.com/mdn/learning-area/main/html/multimedia-and-embedding/"
                "video-and-audio-content/rabbit320.mp4")
    check("plays over HTTPS", wait(lambda: engine.playing and (engine.position() or 0) > 0.7, 40), str(errors))
    errors.clear()
    win.open_uris(["https://www.facebook.com/reel/1188863194061296"])
    if wait(lambda: engine.playing and (engine.duration() or 0) > 100000 and (engine.position() or 0) > 1, 60):
        info(f"32-hour web video plays: {engine.uri} {engine.duration()}")
        engine.seek(72000)
        info(f"and seeks to 20 h: {wait(lambda: (engine.position() or 0) > 72001, 30)}")
        picture("web.png")
    else:
        info(f"32-hour web video did NOT play here: {errors} {engine.uri}")
    engine.stop()

    # Several videos at once: a split view, a tab and a window, with real fullscreen.
    win.settings["resume_playback"] = False
    win.settings["loop_mode"] = "one"
    win.playlist.clear()
    host = win.host
    # A keyframe only every 20 s: a small jump must not snap back to one behind the old place.
    rare = media / "rare.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "60",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "500", "-keyint_min", "500",
                    "-sc_threshold", "0", str(rare)], check=True)

    def shown():
        return -1 if engine._seek_target is not None else engine.position() or -1

    engine.load(path_to_uri(rare), start=26)
    wait(lambda: engine.playing and shown() >= 26)
    win.seek_by(5)
    check("a small jump forward goes there", wait(lambda: 31 <= shown() <= 36))
    engine.rate = 2.0
    for n in range(12):
        engine.load(path_to_uri((clip, r"C:\Windows\Media\Alarm03.wav")[n % 2]))
        wait(lambda: False, 0.4)
    check("files of different formats follow each other at 2x speed", wait(lambda: engine.playing))
    engine.rate = 1.0
    engine.stop()
    win.open_each([path_to_uri(clip)] * 3, "split")
    views = win.page.views
    check("three videos side by side", len(views) == 3 and wait(lambda: all(
        v.engine.playing and (v.engine.position() or 0) > 0.7 for v in views)))
    check("only one is heard", [v.engine.silenced for v in views].count(False) == 1)
    wait(lambda: False, 0.5)
    picture("split.png", host)
    views[1].fullscreen()
    check("fullscreen for one of them", wait(lambda: host.is_fullscreen() and views[1].get_mapped()
                                             and not views[0].get_mapped()))
    views[1].unfullscreen()
    check("and back", wait(lambda: not host.is_fullscreen() and all(v.get_mapped() for v in views)))
    host.activate_action("win.new-tab", None)
    tab = app.window
    tab.open_uris([path_to_uri(clip)], expand_folder=False)
    host.activate_action("win.new-window", None)
    lone = app.window
    lone.open_uris([path_to_uri(clip)], expand_folder=False)
    check("a tab and a window play too", wait(lambda: tab.engine.playing and lone.engine.playing)
          and host.tabs.get_n_pages() == 2 and len(app.windows) == 2 and all(v.engine.playing for v in views))
    wait(lambda: False, 0.5)
    host.tabs.set_selected_page(host.tabs.get_page(tab.page))
    picture("tabs.png", host)
    lone.close()
    check("closing the window leaves the others", wait(lambda: len(app.windows) == 1) and tab.engine.playing)
    host.close()
    wait(lambda: False, 1)

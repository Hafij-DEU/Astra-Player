"""End-to-end smoke test: drives a real Astra Player window.

Run under a private X server, for example:
    Xvfb :77 -screen 0 1280x800x24 &  DISPLAY=:77 GDK_BACKEND=x11 python3 tests/gui_selftest.py
Media files are generated with ffmpeg into a temp folder.
"""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="astra-cfg-"))

from gi.repository import GLib  # noqa: E402

from astra_player import whisper, youtube  # noqa: E402
from astra_player.app import AstraApp  # noqa: E402
from astra_player.dialogs import PreferencesDialog  # noqa: E402
from astra_player.i18n import LANGUAGES  # noqa: E402
from astra_player.playlist import path_to_uri  # noqa: E402
from astra_player.shaders import SHADERS  # noqa: E402

MEDIA = Path(tempfile.mkdtemp(prefix="astra-media-"))
youtube.MANAGED_DIR = MEDIA / "managed-bin"  # never the real ~/.local/share
youtube.remote_size = lambda tag=None: None  # no network
FF = ["ffmpeg", "-v", "error", "-y"]
# Spoken English sample from Ubuntu's whisper.cpp package (or ASTRA_SPEECH_WAV).
SPEECH_WAV = next((p for p in (os.environ.get("ASTRA_SPEECH_WAV", ""),
                               "/usr/share/sounds/debian/samples/en-Wikipedia-Ignore_All_Rules.wav")
                   if p and Path(p).is_file()), None)


def make_media():
    subprocess.run(FF + ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                         "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000",
                         "-t", "90", "-map", "0:v", "-map", "1:a", "-map", "2:a",
                         "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-c:a", "aac",
                         "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=tur",
                         str(MEDIA / "a_clip.mkv")], check=True)
    (MEDIA / "a_clip.srt").write_text(
        "1\n00:00:00,500 --> 00:00:20,000\nHello subtitle\n\n", encoding="utf-8")
    subprocess.run(FF + ["-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30",
                         "-f", "lavfi", "-i", "sine=frequency=300", "-t", "6",
                         "-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1",
                         "-c:a", "ac3", "-x265-params", "log-level=error",
                         str(MEDIA / "b_hevc.mp4")], check=True)
    subprocess.run(FF + ["-f", "lavfi", "-i", "sine=frequency=500:sample_rate=44100", "-t", "5",
                         "-metadata", "title=Test Tone", "-metadata", "artist=Astra",
                         str(MEDIA / "c_song.flac")], check=True)


results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}", flush=True)


def wait_for(win, pred, timeout=10.0):
    end = time.monotonic() + timeout
    ctx = GLib.MainContext.default()
    while time.monotonic() < end:
        while ctx.pending():
            ctx.iteration(False)
        if pred():
            return True
        time.sleep(0.02)
    return False


def pump(seconds):
    wait_for(None, lambda: False, seconds)


def language_checks(win):
    from gi.repository import Adw, Gtk

    def descendants(widget):
        yield widget
        child = widget.get_first_child()
        while child is not None:
            yield from descendants(child)
            child = child.get_next_sibling()

    original_language = win.settings["interface_language"]
    engine, picture = win.engine, win.picture
    pipeline, uri = engine.playbin, engine.uri
    paintable, base_time = picture.get_paintable(), pipeline.get_base_time()
    position = engine.position() or 0
    states = []
    handler = engine.connect("state-changed", lambda _engine, playing: states.append(playing))
    preferences = None
    try:
        button = win._menu_buttons["language_menu"]
        button.popup()
        pump(0.15)
        button.activate_action("win.interface-language", GLib.Variant.new_string("es"))
        button.popdown()
        check("title-bar language changes immediately",
              win._menu_buttons["language_menu"].get_tooltip_text() == "Idioma"
              and win._menu_buttons["main_menu"].get_tooltip_text() == "Menú")
        preferences = PreferencesDialog(win)
        preferences.present()
        picker = next(row for row in descendants(preferences.dialog)
                      if isinstance(row, Adw.ComboRow) and row.get_title() == "Idioma")
        picker.set_selected(list(LANGUAGES).index("ar"))
        def arabic_preferences_visible():
            dialog = win.get_visible_dialog()
            return dialog is not None and any(isinstance(row, Adw.ComboRow) and row.get_title() == "اللغة"
                                              for row in descendants(dialog))

        check("open Preferences refreshes in Arabic", wait_for(win, arabic_preferences_visible)
              and Gtk.Widget.get_default_direction() == Gtk.TextDirection.RTL)
        check("changing language preserves ongoing playback",
              wait_for(win, lambda: (engine.position() or 0) > position + 0.3)
              and engine.playing and False not in states and pipeline.get_base_time() == base_time
              and win.engine is engine and engine.uri == uri and engine.playbin is pipeline
              and win.picture is picture and picture.get_paintable() == paintable)
    finally:
        dialog = win.get_visible_dialog()
        if preferences and isinstance(dialog, Adw.PreferencesDialog):
            dialog.close()
        win.lookup_action("interface-language").activate(GLib.Variant.new_string(original_language))
        engine.disconnect(handler)


def scenario(app):
    win = app.window
    e = win.engine
    win.settings["screenshot_dir"] = str(MEDIA / "shots")
    print(f"GL path: {e.gl}", flush=True)

    win.open_uris([path_to_uri(MEDIA / "a_clip.mkv")])
    check("playlist auto-adds folder", len(win.playlist) == 3, f"({len(win.playlist)} items)")
    check("mkv starts playing", wait_for(win, lambda: e.playing and (e.position() or 0) > 0.3))
    check("video page shown", win.stack.get_visible_child_name() == "video")
    check("two audio tracks", len(e.audio_tracks()) == 2, str(e.audio_tracks()))
    check("external subtitle auto-loaded", len(e.subtitle_tracks()) >= 1, str(e.subtitle_tracks()))
    check("video size 640x360", e.video_size() == (640, 360), str(e.video_size()))
    if e.playing:
        language_checks(win)

    win.seek_by(10)
    check("seek +10 s", wait_for(win, lambda: (e.position() or 0) >= 9.5), f"pos={e.position()}")
    win.set_speed(2.0)
    wait_for(win, lambda: e.position() is not None)
    p0 = e.position()
    pump(1.0)
    check("2x speed", (e.position() - p0) > 1.5, f"advanced {e.position() - p0:.2f}s")
    win.set_speed(1.0)

    win.activate_action("win.audio-track", GLib.Variant.new_int32(1))
    pump(0.3)
    check("switch audio track", e.current_audio == 1)

    win.shift_subs(0.5)
    check("subtitle delay", abs(e.subtitle_delay - 0.5) < 1e-6)
    win.shift_subs(None)

    win.change_volume(0.5)
    check("volume amplify >100%", e.volume > 1.0, f"{e.volume}")
    win.toggle_mute()
    check("mute", e.mute)
    win.toggle_mute()

    win.nudge_color("brightness", 1)
    check("brightness nudge", abs(e.balance.get_property("brightness") - 0.05) < 1e-6)
    win.reset_color()

    if e.gl:
        win.activate_action("win.shader", GLib.Variant.new_string("Grayscale"))
        pump(0.5)
        check("shader applied", e.shader.get_property("fragment") == SHADERS["Grayscale"])
        check("still playing after shader", e.playing and e.uri is not None)
        win.activate_action("win.shader", GLib.Variant.new_string("none"))

    for mode in ("16:9", "crop", "default"):
        win.activate_action("win.aspect", GLib.Variant.new_string(mode))
    check("aspect modes", win.picture.get_parent() is win.video_holder)

    win.activate_action("win.flip", GLib.Variant.new_string("clockwise"))
    pump(0.5)
    check("rotate keeps playing", e.playing)
    win.activate_action("win.flip", GLib.Variant.new_string("automatic"))

    pos = e.position()
    win.set_ab(0)
    pump(1.2)
    win.set_ab(1)
    pump(2.0)
    check("A-B loop", e.position() <= win.ab[1] + 0.4, f"A={win.ab[0]:.1f} B={win.ab[1]:.1f} now={e.position():.1f}")
    win.clear_ab()

    e.pause()
    wait_for(win, lambda: not e.playing)
    before = e.position()
    e.frame_step(True)
    pump(0.4)
    check("frame step", e.position() is not None and e.position() > before - 0.001,
          f"{before:.3f} -> {e.position():.3f}")
    e.play()

    pump(0.5)
    shot = win.screenshot()
    check("screenshot saved", shot is not None and shot.exists() and shot.stat().st_size > 1000, str(shot))

    win.step_playlist(1)
    check("HEVC + AC3 plays", wait_for(win, lambda: e.playing and (e.position() or 0) > 0.3 and e.uri.endswith("b_hevc.mp4")))
    check("HEVC video size", e.video_size() == (320, 240), str(e.video_size()))

    check("EOS advances to FLAC", wait_for(win, lambda: e.uri and e.uri.endswith("c_song.flac") and e.playing, 15))
    check("audio page for music", wait_for(win, lambda: win.stack.get_visible_child_name() == "audio"))
    check("tags read", wait_for(win, lambda: e.tags.get("title") == "Test Tone"), str(e.tags.get("title")))

    win.settings["loop_mode"] = "none"
    check("stops at end of playlist", wait_for(win, lambda: e.uri is None, 12))

    win.open_uris([path_to_uri(MEDIA / "a_clip.mkv")])
    wait_for(win, lambda: e.playing and (e.position() or 0) > 0.2)
    win.seek_by(20)
    wait_for(win, lambda: (e.position() or 0) > 19)
    win.stop()
    check("resume saved", (win.settings.get_resume(path_to_uri(MEDIA / "a_clip.mkv")) or 0) > 15)
    win.open_uris([path_to_uri(MEDIA / "a_clip.mkv")])
    check("resume restores position", wait_for(win, lambda: e.playing and (e.position() or 0) > 15),
          f"pos={e.position()}")

    win.fullscreen()
    pump(0.5)
    win.unfullscreen()
    pump(0.3)

    feature_checks(win)
    v17_checks(win)
    library_checks(win)
    youtube_checks(win)
    whisper_checks(win)
    several_checks(app, win)

    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed", flush=True)
    app.exit_code = 1 if failed else 0
    app._quit()  # as the Quit menu does: stops the player first


def several_checks(app, win):
    """Several videos at once: split view, tabs and windows."""
    from gi.repository import Adw, Gdk, Gtk

    from astra_player.main_window import MAX_PANES

    def shot(name, widget):
        folder = os.environ.get("ASTRA_TEST_SHOTS")
        if not folder:
            return
        paintable, node = Gtk.WidgetPaintable.new(widget), None
        for _ in range(20):
            pump(0.2)
            snapshot = Gtk.Snapshot()
            paintable.snapshot(snapshot, widget.get_width(), widget.get_height())
            node = snapshot.to_node() or node
        if node is not None:
            widget.get_native().get_renderer().render_texture(node, None).save_to_png(f"{folder}/{name}.png")

    def heard():
        return [p for p in app.players if p.engine.playing and not p.engine.silenced]

    clip, hevc = path_to_uri(MEDIA / "a_clip.mkv"), path_to_uri(MEDIA / "b_hevc.mp4")
    win.settings["resume_playback"] = False
    # GStreamer's speed element crashed here in most runs until it was renewed for each format.
    win.engine.rate = 2.0
    for n in range(16):
        win.engine.load((clip, hevc, path_to_uri(MEDIA / "c_song.flac"))[n % 3])
        pump(0.3)
    wait_for(win, lambda: win.engine.position() is not None)
    start = win.engine.position()
    pump(1.0)
    check("files of different formats follow each other at 2x speed",
          1.4 < win.engine.position() - start < 2.8, f"{win.engine.position() - start:.2f} s in 1 s")
    win.engine.rate = 1.0
    win.settings["loop_mode"] = "one"
    host = win.host
    win.stop()
    win.playlist.clear()
    shot("one", host)
    # A keyframe only every 30 s: jumps must not snap back to one behind the old place.
    rare = MEDIA / "rare" / "rare.mp4"
    rare.parent.mkdir(exist_ok=True)
    subprocess.run(FF + ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25", "-f", "lavfi", "-i",
                         "sine=frequency=440:sample_rate=48000", "-t", "95", "-c:v", "libx264", "-preset",
                         "ultrafast", "-g", "750", "-keyint_min", "750", "-sc_threshold", "0",
                         "-c:a", "aac", str(rare)], check=True)

    def shown():
        """The real place, not the one a running jump is heading for."""
        if win.engine._seek_target is not None:
            return -1
        return win.engine.position() or -1

    win.open_uris([path_to_uri(rare)], expand_folder=False)
    wait_for(win, lambda: win.engine.playing and shown() > 0.3)
    win.engine.seek(40)
    wait_for(win, lambda: shown() >= 40)
    for delta, low, high in ((10, 49.5, 54), (5, 54, 60), (-10, 43, 50)):
        win.seek_by(delta)
        check(f"a jump of {delta:+} s goes there", wait_for(win, lambda: low <= shown() <= high), f"{shown():.1f}")
    before = shown()
    for _ in range(3):
        win.seek_by(10)
        pump(0.05)
    check("three quick jumps add up", wait_for(win, lambda: before + 29 <= shown() <= before + 36),
          f"{before:.1f} -> {shown():.1f}")
    for value in (20, 24, 28, 31, 35):
        win.seek.emit("change-value", Gtk.ScrollType.JUMP, value)
        pump(0.03)
    pump(0.6)
    check("the slider stays where it was dragged", wait_for(win, lambda: 35 <= shown() <= 39)
          and 35 <= win.seek.get_value() <= 40, f"{shown():.1f}, slider {win.seek.get_value():.1f}")
    win.engine.pause()
    pump(0.3)
    win.seek_by(10)
    check("and jumps work while paused", wait_for(win, lambda: 44 <= shown() <= 50) and not win.engine.playing,
          f"{shown():.1f}")
    win.stop()
    win.playlist.clear()
    # The box above the seek bar is dark in the light styles too, so its text must be light.
    style = app.look.style
    scheme = style.get_color_scheme()
    style.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    pump(0.3)
    colour = win.thumb_label.get_color()
    style.set_color_scheme(scheme)
    check("seek preview time is readable in a light style", min(colour.red, colour.green, colour.blue) > 0.8,
          colour.to_string())
    check("one video: no tab strip", not host.strip.get_visible() and not win.close_btn.get_visible())

    win.open_each([clip, hevc, clip], "split")
    views = win.page.views
    check("split view plays three videos", len(views) == 3 and wait_for(win, lambda: all(
        v.engine.playing and (v.engine.position() or 0) > 0.3 for v in views)), str([v.engine.playing for v in views]))
    check("only one video is heard", heard() == [app.window], str(len(heard())))
    shot("split3", host)
    views[1]._activated()
    check("the sound follows the chosen video", app.window is views[1] and heard() == [views[1]]
          and views[1].has_css_class("active-pane") and not views[0].has_css_class("active-pane"))
    if app.mpris is not None:
        check("media keys follow the chosen video", app.mpris.win is views[1])
    views[1].activate_action("win.solo-sound", None)
    check("all videos can be heard", len(heard()) == 3)
    views[1].activate_action("win.solo-sound", None)
    check("and one again", heard() == [views[1]])
    before = views[1].engine.playing, views[0].engine.playing
    host.activate_action("win.stop", None)
    check("shortcuts act on the chosen video only", before == (True, True) and views[1].engine.uri is None
          and views[0].engine.playing)
    views[1].open_uris([hevc], expand_folder=False)

    host.split(views[0], Gtk.Orientation.HORIZONTAL)
    check("four panes", len(win.page.views) == MAX_PANES)
    check("not more than four", host.split(views[0], Gtk.Orientation.VERTICAL) is None)
    shot("split4", host)
    app.window.close()
    check("a pane closes alone", win.page.views == views and len(app.players) == 3)

    wait_for(win, lambda: views[1].engine.playing)
    views[1].fullscreen()
    pump(0.6)
    check("fullscreen shows the chosen video only", views[1].get_mapped() and not views[0].get_mapped()
          and views[0].engine.playing)
    views[1].unfullscreen()
    pump(0.6)
    check("the panes come back", all(v.get_mapped() for v in views))
    host.active._on_key(None, Gdk.KEY_F11, 0, Gdk.ModifierType(0))
    pump(0.6)
    check("F11 shows all videos in fullscreen", all(v.get_mapped() for v in views))
    host.leave_fullscreen()
    pump(0.4)

    app.set_active(views[1])
    views[1].toggle_pip()
    pump(0.6)
    check("picture in picture leaves the other videos", host.get_visible() and not views[1].get_mapped()
          and views[0].get_mapped() and views[1].engine.playing)
    views[1].leave_pip()
    pump(0.4)
    check("and returns to its pane", views[1].get_mapped())

    host.activate_action("win.new-tab", None)
    tab = app.window
    check("new tab", tab is host.active and host.tabs.get_n_pages() == 2 and host.strip.get_visible()
          and not tab.header.get_show_end_title_buttons())
    check("videos in the other tab keep playing", all(v.engine.playing for v in views) and len(heard()) == 1)
    tab.open_uris([clip], expand_folder=False)
    wait_for(win, lambda: tab.engine.playing and (tab.engine.position() or 0) > 0.3)
    check("the tab is named after its video", host.tabs.get_selected_page().get_title() == tab.title != "Reefora Player",
          tab.title)
    shot("tabs", host)

    count = len(app.windows)
    host.activate_action("win.new-window", None)
    pump(0.5)
    other = app.window.host
    check("new window", len(app.windows) == count + 1 and other is not host)
    app.window.open_uris([hevc], expand_folder=False)
    lone = app.window
    check("plays in its own window", wait_for(win, lambda: lone.engine.playing) and tab.engine.playing)
    host.tabs.transfer_page(host.tabs.get_page(tab.page), other.tabs, 1)
    pump(0.5)
    check("a tab moves to another window and plays on", tab.host is other and tab.engine.playing
          and host.tabs.get_n_pages() == 1 and not host.strip.get_visible())
    other.close()
    pump(0.4)
    check("closing a window stops its videos only", tab not in app.players and lone not in app.players
          and tab.engine.playbin.get_state(0).state.value_nick == "null" and all(v.engine.playing for v in views), str(len(app.players)))

    app.settings["open_in"] = "tab"
    app.do_open([__import__("gi").repository.Gio.File.new_for_uri(clip)], 1, "")
    pump(0.3)
    check("a file from the file manager opens in a tab", host.tabs.get_n_pages() == 2 and app.window not in views)
    app.settings["open_in"] = "same"
    app.window.close()
    for view in views[1:]:
        view.close()
    pump(0.3)
    check("back to one video", app.players == [win] and win.page.views == [win] and win.engine.playing
          and win.header.get_show_end_title_buttons() and not win.has_css_class("split-pane"))


def _probe_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        return float(out.stdout.strip())
    except ValueError:
        return None


def feature_checks(win):
    """Repeat button, folder play, picture in picture, recording a portion."""
    e = win.engine

    win.settings["loop_mode"] = "none"
    win._update_repeat_ui()
    seen = []
    for _ in range(3):
        win.activate_action("win.repeat-cycle", None)
        seen.append(win.settings["loop_mode"])
    check("repeat button cycles modes", seen == ["one", "playlist", "none"], str(seen))
    win.activate_action("win.repeat-cycle", None)
    check("repeat icon follows mode", win.repeat_btn.get_icon_name() == "media-playlist-repeat-song-symbolic")

    win.open_uris([path_to_uri(MEDIA)], expand_folder=False)
    check("folder play queues all media", wait_for(win, lambda: len(win.playlist) == 3 and e.playing),
          f"({len(win.playlist)} items)")
    win.settings["loop_mode"] = "playlist"

    win.open_uris([path_to_uri(MEDIA / "a_clip.mkv")])
    wait_for(win, lambda: e.playing and e.uri.endswith("a_clip.mkv") and (e.position() or 0) > 0.3)
    win.activate_action("win.pip", None)
    pump(0.6)
    check("PiP window opens", win.pip is not None and win.pip.get_visible())
    check("main window hidden in PiP", not win.get_visible())
    check("video keeps playing in PiP", e.playing)
    win.activate_action("win.pip", None)
    pump(0.4)
    check("PiP returns to main window", win.pip is None and win.get_visible())

    e.seek(5)
    wait_for(win, lambda: 4.9 < (e.position() or 0) < 6)
    win.toggle_record()
    check("record start marks position", win._rec_start is not None and "REC" in win.info_label.get_label())
    win._rec_start = 5.0
    entry = win.playlist.current
    for precise, name in ((False, "fast.mkv"), (True, "precise.mp4")):
        out = MEDIA / name
        win._run_export(entry, 5.0, 9.0, precise, False, out)
        ok = wait_for(win, lambda: win._export is None, 60)
        dur = _probe_duration(out) if out.exists() else None
        check(f"save portion ({'precise' if precise else 'fast'})",
              ok and dur is not None and 3.0 < dur < 5.5, f"duration={dur}")
    win._rec_start = None
    win.record_btn.remove_css_class("recording")
    win._update_info()


def v17_checks(win):
    """1.7: seek preview, fullscreen layout, clock, subtitles, unsupported files."""
    from astra_player.engine import Engine  # noqa: F401  (import check)
    e = win.engine
    win.open_uris([path_to_uri(MEDIA / "a_clip.mkv")], expand_folder=False)
    wait_for(win, lambda: e.playing and (e.position() or 0) > 0.3)

    # Seek preview: a frame from the second pipeline lands in the overlay box.
    win._on_seek_hover(None, win.seek.get_width() * 0.5, 4)
    check("seek preview shows a frame", wait_for(
        win, lambda: win.thumb_box.get_visible() and win.thumb_pic.get_paintable() is not None, 10))
    win._hide_seek_preview()
    check("seek preview hides", not win.thumb_box.get_visible())

    # Fullscreen arrangement (the test X server has no window manager, so drive it directly).
    win._arrange_controls(True)
    check("fullscreen moves options to header", win.extras.get_parent() is win.header_extras
          and win.controls.has_css_class("fs"))
    # A menu opened from the bars must survive the bars' auto-hide.
    win.is_fullscreen = lambda: True
    try:
        win.view.set_reveal_top_bars(True)
        win.view.set_reveal_bottom_bars(True)
        win.subs_btn.popup()
        pump(0.3)
        win._autohide()
        pump(0.3)
        check("fullscreen menu stays open", win.subs_btn.get_popover().get_visible()
              and win.view.get_reveal_top_bars() and win._hide_timeout)
        win.subs_btn.popdown()
        pump(0.3)
        win._autohide()
        check("bars hide once the menu closes", not win.view.get_reveal_top_bars()
              and not win.view.get_reveal_bottom_bars())
    finally:
        del win.is_fullscreen
        if win._hide_timeout:
            GLib.source_remove(win._hide_timeout)
            win._hide_timeout = 0
        win.view.set_reveal_top_bars(True)
        win.view.set_reveal_bottom_bars(True)
        win.set_cursor(None)
    win._arrange_controls(False)
    win._sync_controls_overlay()
    check("window layout restored", win.extras.get_parent() is win.header_extras
          and not win.controls.has_css_class("fs"))

    # Windowed auto-hide overlay controls: on by default for video, can be turned off.
    check("windowed overlay controls active by default",
          win.settings["auto_hide_controls"]
          and win.view.get_extend_content_to_bottom_edge()
          and win.controls.has_css_class("overlay-controls")
          and win.view.has_css_class("overlay-controls"))
    win._controls_hovered = True
    win._autohide()
    check("windowed controls stay shown while hovered",
          win.view.get_reveal_bottom_bars() and win._hide_timeout)
    win._controls_hovered = False
    win._autohide()
    check("windowed bottom bar auto-hides while top bar stays",
          not win.view.get_reveal_bottom_bars() and win.view.get_reveal_top_bars())
    win.activate_action("win.auto-hide-controls", None)
    pump(0.2)
    check("turning off auto-hide restores docked bar",
          not win.settings["auto_hide_controls"]
          and not win.view.get_extend_content_to_bottom_edge()
          and not win.controls.has_css_class("overlay-controls")
          and win.view.get_reveal_bottom_bars())
    win._autohide()
    check("docked bar does not auto-hide when disabled", win.view.get_reveal_bottom_bars())
    win.activate_action("win.auto-hide-controls", None)
    pump(0.2)
    check("turning on auto-hide re-enables overlay bar",
          win.settings["auto_hide_controls"]
          and win.view.get_extend_content_to_bottom_edge()
          and win.controls.has_css_class("overlay-controls"))
    win._cancel_autohide()
    win.view.set_reveal_bottom_bars(True)

    win.activate_action("win.clock", GLib.Variant.new_string("always"))
    pump(1.2)
    check("clock shows the time", win.clock.get_visible() and ":" in win.clock.get_label())
    win.activate_action("win.clock", GLib.Variant.new_string("fullscreen"))
    pump(1.2)
    check("clock hidden outside fullscreen", not win.clock.get_visible())

    # Subtitle look reaches GStreamer's textoverlay.
    check("subtitle overlay styled", wait_for(win, lambda: any(
        ov.get_property("shaded-background") for ov in e._text_overlays), 5))
    win.activate_action("win.sub-style", GLib.Variant.new_string("classic"))
    check("classic style applied", all(not ov.get_property("shaded-background")
                                      and ov.get_property("draw-outline") for ov in e._text_overlays))
    win.activate_action("win.sub-style", GLib.Variant.new_string("modern"))
    before = e.sub_style["ypos"]
    win.activate_action("win.sub-up", None)
    check("subtitle moves up", e.sub_style["ypos"] < before)
    win.activate_action("win.sub-pos-reset", None)

    # A second subtitle at the same time.
    second = MEDIA / "a_clip.tr.srt"
    second.write_text("1\n00:00:00,000 --> 00:01:30,000\nİkinci altyazı\n\n", encoding="utf-8")
    win._refresh_folder_subs()
    check("folder subtitles listed", win.folder_subs.get_n_items() >= 2)
    win.set_second_subtitle(path_to_uri(second))
    check("second subtitle shows", wait_for(
        win, lambda: win.sub2_label.get_visible() and "altyazı" in win.sub2_label.get_label(), 5))
    win.set_second_subtitle(None)
    pump(0.3)
    check("second subtitle off", not win.sub2_label.get_visible())
    second.unlink()

    # Unsupported input says so plainly.
    bad = MEDIA / "broken.mkv"
    bad.write_bytes(os.urandom(4096))
    win.open_uris([path_to_uri(bad)], expand_folder=False)
    check("unsupported file message", wait_for(
        win, lambda: (win.osd.get_label() or "").startswith("Unsupported file"), 10), win.osd.get_label())
    bad.unlink()


def library_checks(win):
    """Saved playlists: create via the picker, play from an item, rename, delete, persist."""
    from astra_player.library import Library, make_item
    from astra_player.library_dialog import LibraryDialog, choose_playlist
    e = win.engine
    lib_path = MEDIA / "library" / "playlists.json"
    win.library = Library(lib_path)

    made = []
    choose_playlist(win, win.library, "Road trip", lambda pl, created: made.append((pl, created)))
    pump(0.3)
    picker = win.get_visible_dialog()
    picker.emit("response", "save")
    picker.close()
    pump(0.2)
    check("picker creates a named playlist", made and made[0][1] and made[0][0].name == "Road trip")
    pl = made[0][0]
    win.library.add_items(pl.id, [make_item(path_to_uri(MEDIA / "a_clip.mkv"), "Clip A"),
                                  make_item(path_to_uri(MEDIA / "b_hevc.mp4"), "Clip B")])

    ui = LibraryDialog(win).present()
    pump(0.4)
    check("library lists saved playlists", ui.index_list.get_row_at_index(0) is not None
          and ui.index_list.get_row_at_index(1) is None)
    ui.open_playlist(pl.id)
    pump(0.4)
    check("playlist page lists items", ui.detail_list.get_row_at_index(1) is not None)
    ui.play(pl.id, 1)
    check("play saved playlist from item 2", wait_for(
        win, lambda: e.playing and e.uri and e.uri.endswith("b_hevc.mp4"), 10)
        and len(win.playlist) == 2 and win.playlist.current.title == "Clip B")

    win.library.rename(pl.id, "Trip")
    check("saved playlist survives restart", [p.name for p in Library(lib_path).playlists] == ["Trip"]
          and len(Library(lib_path).playlists[0].items) == 2)

    ui = LibraryDialog(win).present()
    pump(0.3)
    ui.delete(pl.id)
    pump(0.3)
    confirm = win.get_visible_dialog()
    confirm.emit("response", "ok")
    confirm.close()
    pump(0.2)
    check("delete saved playlist", Library(lib_path).playlists == [])
    ui.dialog.close()
    pump(0.3)


def youtube_checks(win):
    """Search YouTube with a stand-in yt-dlp that prints canned results (no network)."""
    fixture = Path(__file__).resolve().parent / "fixtures" / "ytsearch_lofi.jsonl"
    fake_bin = MEDIA / "fake-bin"
    fake_bin.mkdir()
    fake = fake_bin / "yt-dlp"
    fake.write_text(f"#!/bin/sh\nsleep 1.5\ncat '{fixture}'\n")  # long enough to see the spinner
    fake.chmod(0o755)
    old_path = os.environ["PATH"]
    os.environ["PATH"] = f"{fake_bin}{os.pathsep}{old_path}"
    try:
        check("Ctrl+Y opens YouTube search",
              "<Control>y" in win.app.get_accels_for_action("win.youtube-search"))
        win.open_typed("ytsearch:lofi")
        pump(0.1)
        dlg = win._search_dialog
        check("search dialog shows spinner", dlg.stack.get_visible_child_name() == "searching"
              and dlg.entry.get_text() == "lofi",
              f"{dlg.stack.get_visible_child_name()} {dlg.entry.get_text()!r}")
        check("search results listed", wait_for(
            win, lambda: dlg.stack.get_visible_child_name() == "results", 10)
            and dlg.listbox.get_row_at_index(4) is not None, f"{len(dlg.results)} results")
        before = len(win.playlist)
        dlg.add(1)
        last = win.playlist.entries[-1]
        check("add to playlist keeps title", len(win.playlist) == before + 1
              and last.uri.endswith("_jH2oTNRe7g") and last.title.startswith("cozy autumn"),
              last.title)
        import astra_player.search_dialog as sd
        real_choose = sd.choose_playlist
        sd.choose_playlist = lambda _p, lib, name, cb, **_k: cb(lib.create(name), True)
        try:
            dlg.save_all()
            dlg.save(0)
        finally:
            sd.choose_playlist = real_choose
        saved = [p for p in win.library.playlists if p.name == "lofi"]
        check("save search results as playlist", len(saved) == 1 and len(saved[0].items) == len(dlg.results)
              and saved[0].items[1]["title"].startswith("cozy autumn"),
              f"{len(saved[0].items) if saved else 0} items")
        check("save one video to a playlist", saved and win.library.get(saved[0].id)
              and sum(1 for p in win.library.playlists if p.name.startswith("lofi")) == 2
              and len(win.library.playlists[-1].items) == 1)
        dlg.dialog.close()
        pump(0.3)
        win.playlist.remove(len(win.playlist) - 1)

        signin_checks(win, fake)
        managed_ytdlp_checks(win, fake)
        from astra_player import youtube as yt
        yt.cookie_source = ""
        win.open_uris([path_to_uri(MEDIA / "a_clip.mkv")])
        wait_for(win, lambda: win.engine.playing and (win.engine.position() or 0) > 0.2)
        win._refresh_playlist()
    finally:
        os.environ["PATH"] = old_path


def signin_checks(win, fake):
    """YouTube's bot check: one-time consent, automatic replay, then the next browser.

    The stand-in yt-dlp fails with the bot error unless it gets
    --cookies-from-browser with the browser named in ok_browser.txt. No real
    browser cookies are read: yt-dlp itself is never run here.
    """
    from astra_player import youtube as yt
    args_log, ok_file = MEDIA / "ytdlp-args.txt", MEDIA / "ok_browser.txt"
    video, audio = path_to_uri(MEDIA / "a_clip.mkv"), path_to_uri(MEDIA / "c_song.flac")
    fake.write_text("#!/bin/sh\n"
                    f"echo \"$*\" >> '{args_log}'\n"
                    f"ok=$(cat '{ok_file}')\n"
                    "case \" $* \" in *\" --cookies-from-browser $ok \"*)\n"
                    f"  printf 'Stand-in video\\n%s\\n%s\\n' '{video}' '{audio}'; exit 0;;\n"
                    "esac\n"
                    "echo \"ERROR: [youtube] abcdefghijk: Sign in to confirm you’re not a bot. "
                    "Use --cookies-from-browser or --cookies for the authentication.\" >&2\nexit 1\n")
    ok_file.write_text("firefox")
    saved_detect = yt.detect_browsers
    yt.detect_browsers = lambda home=None: [("Brave", "brave"), ("Firefox", "firefox")]
    osd_log = []
    real_osd = win.show_osd

    def logging_osd(text, ms=1800):
        osd_log.append(text)
        real_osd(text, ms)

    win.show_osd = logging_osd
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    try:
        win.engine.stop()
        win.settings["youtube_cookies"] = ""
        yt.cookie_source = ""
        win.open_uris([url])
        ok = wait_for(win, lambda: win.get_visible_dialog() is not None, 10)
        dlg = win.get_visible_dialog()
        check("bot check asks for sign-in consent", ok and dlg.get_heading() == "Sign in to YouTube?"
              and "Use your YouTube login from Brave?" in dlg.get_body()
              and "sign-in needed" in (win.osd.get_label() or ""), dlg.get_heading() if dlg else "none")
        log = args_log.read_text() if args_log.exists() else ""
        check("no browser cookies before consent", "--cookies" not in log and win.engine.uri is None
              and win.settings["youtube_cookies"] == "")
        check("consent lists detected browsers", dlg is not None
              and dlg.browser_dropdown.get_model().get_n_items() == 2 and dlg.ytdlp_check is not None)
        if dlg is None:
            return
        args_log.write_text("")
        dlg.browser_dropdown.set_selected(0)
        dlg.emit("response", "allow")
        dlg.close()
        played = wait_for(win, lambda: win.engine.uri == video, 15)
        lines = args_log.read_text().splitlines()
        brave = [i for i, ln in enumerate(lines) if "--cookies-from-browser brave" in ln]
        firefox = [i for i, ln in enumerate(lines) if "--cookies-from-browser firefox" in ln]
        check("Allow replays the entry with Brave", bool(brave) and brave[0] == 0, str(lines[:1]))
        check("falls back to the next browser", bool(firefox) and firefox[0] > brave[-1]
              and "Trying Firefox\u2026" in osd_log, str(osd_log[-4:]))
        check("plays once a browser works", played and win.playlist.current.title == "Stand-in video",
              str(win.engine.uri))
        check("working browser is remembered", win.settings["youtube_cookies"] == "firefox"
              and yt.cookie_source == "firefox" and win._yt_attempt is None)

        # Every browser fails: stop with a clear message and keep the user's choice.
        win.engine.stop()
        ok_file.write_text("none")
        win.settings["youtube_cookies"] = yt.cookie_source = "brave"
        osd_log.clear()
        args_log.write_text("")
        win.open_uris([url])
        ok = wait_for(win, lambda: win.get_visible_dialog() is not None, 15)
        dlg = win.get_visible_dialog()
        lines = args_log.read_text().splitlines()
        check("all browsers fail: clear message", ok and dlg.get_heading() == "YouTube still wants a sign-in"
              and "sign in" in dlg.get_body() and "Trying Firefox\u2026" in osd_log
              and sum("--cookies-from-browser" in ln for ln in lines) >= 2
              and win.engine.uri is None, dlg.get_body()[:70] if dlg else str(osd_log))
        check("choice restored after failing", yt.cookie_source == "brave"
              and win.settings["youtube_cookies"] == "brave" and win._yt_attempt is None)
        if dlg:
            dlg.close()
            pump(0.3)
    finally:
        del win.show_osd
        yt.detect_browsers = saved_detect
        win.settings["youtube_cookies"] = yt.cookie_source = ""


def managed_ytdlp_checks(win, fake):
    """Astra Player's own yt-dlp: asked first with the size, then preferred over PATH."""
    from astra_player import youtube as yt
    saved = yt.update_managed, yt.remote_size
    yt.remote_size = lambda tag=None: 3_072_469
    calls = []

    def fake_update(progress=None, cancel=None):
        calls.append(1)
        yt.MANAGED_DIR.mkdir(parents=True, exist_ok=True)
        yt.managed_path().write_text(fake.read_text())
        yt.managed_path().chmod(0o755)
        (yt.MANAGED_DIR / "yt-dlp.version").write_text("2026.10.01\n")
        if progress:
            progress(1.0)
        return "2026.10.01", True

    yt.update_managed = fake_update
    try:
        results_cb = []
        win.get_ytdlp(results_cb.append, reason="Test. ")
        pump(0.5)
        dlg = win.get_visible_dialog()
        check("yt-dlp download asks first with size", dlg is not None and dlg.get_heading() == "Download yt-dlp?"
              and "3.1 MB" in dlg.get_body() and not calls and not yt.managed_path().exists(),
              dlg.get_body()[:80] if dlg else "no dialog")
        if dlg is None:
            return
        dlg.emit("response", "cancel")
        dlg.close()
        pump(0.2)
        check("declined: nothing downloaded", results_cb == [False] and not calls
              and not win.settings["ytdlp_managed"])
        win.get_ytdlp(results_cb.append, reason="Test. ")
        pump(0.3)
        dlg = win.get_visible_dialog()
        dlg.emit("response", "download")
        dlg.close()
        ok = wait_for(win, lambda: len(results_cb) == 2, 10)
        check("managed yt-dlp installed and preferred", ok and results_cb[1] and calls
              and win.settings["ytdlp_managed"] and yt.managed_enabled
              and yt.ytdlp_path("") == str(yt.managed_path()), str(yt.ytdlp_path("")))
        from astra_player import dialogs
        prefs = dialogs.PreferencesDialog(win)
        prefs.present()
        shown = wait_for(win, lambda: "\u00b7" in (prefs._ytdlp_info.get_subtitle() or ""), 10)
        check("Preferences shows yt-dlp in use", shown and prefs._ytdlp_row.get_active()
              and str(yt.managed_path()) in prefs._ytdlp_info.get_subtitle(),
              prefs._ytdlp_info.get_subtitle())
        prefs._ytdlp_row.set_active(False)
        check("switch off stops using it", not win.settings["ytdlp_managed"] and not yt.managed_enabled
              and yt.ytdlp_path("") == str(fake))
        prefs.dialog.close()
        pump(0.3)
    finally:
        yt.update_managed, yt.remote_size = saved
        yt.managed_enabled = False
        win.settings["ytdlp_managed"] = False


def whisper_checks(win):
    e = win.engine
    act = win.lookup_action("whisper-generate")
    check("whisper menu action", act is not None and act.get_enabled()
          and not win.lookup_action("whisper-cancel").get_enabled())

    # A missing model must open a confirmation dialog, never start a download.
    saved = whisper.find_backend, whisper.model_installed
    whisper.find_backend = lambda: ("python", sys.executable)
    whisper.model_installed = lambda _name: False
    try:
        win.generate_subtitles()
        pump(0.3)
        dlg = win.get_visible_dialog()
        check("model download asks first", dlg is not None and win._whisper_thread is None
              and "MB" in dlg.get_body(), dlg.get_body()[:60] if dlg else "no dialog")
        if dlg:
            dlg.close()
            pump(0.3)
    finally:
        whisper.find_backend, whisper.model_installed = saved

    model = next((n for n in whisper.MODELS if whisper.model_installed(n)), None)
    if not (whisper.find_backend() and model and SPEECH_WAV):
        print("[SKIP] whisper transcription (needs whisper-cli or pywhispercpp, "
              "a downloaded model and a speech sample)", flush=True)
        return
    folder = MEDIA / "speech"
    folder.mkdir()
    clip = folder / "talk.mkv"
    subprocess.run(FF + ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-i", SPEECH_WAV,
                         "-t", "20", "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
                         "-c:a", "aac", str(clip)], check=True)
    win.open_uris([path_to_uri(clip)])
    wait_for(win, lambda: e.playing and (e.position() or 0) > 0.2)
    win.settings["whisper_model"] = model
    win.settings["whisper_language"] = "auto"
    win.generate_subtitles()
    check("whisper job starts", win._whisper_thread is not None
          and win.lookup_action("whisper-cancel").get_enabled())
    srt = folder / "talk.whisper.srt"
    ok = wait_for(win, lambda: win._whisper_thread is None, 180)
    check("whisper writes .whisper.srt", ok and srt.is_file() and "rule" in srt.read_text().lower(),
          srt.read_text()[:80].replace("\n", " ") if srt.is_file() else "missing")
    check("whisper subtitle attached", wait_for(win, lambda: (win.playlist.current.suburi or "").endswith(
        "talk.whisper.srt") and e.playing and len(e.subtitle_tracks()) >= 1),
        str(e.subtitle_tracks()))


def main():
    make_media()
    app = AstraApp()
    app.exit_code = 1

    def on_activate(a):
        GLib.timeout_add(500, lambda: scenario(a) and False)

    app.connect("activate", on_activate)
    app.run([sys.argv[0], "--new-instance"][:1])
    sys.exit(app.exit_code)


if __name__ == "__main__":
    main()

"""One player: video, playlist, menus and controls. MainWindow (main_window.py) holds them."""

import hashlib
import json
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gtk

from .i18n import LANGUAGES, tr

from . import dash, dialogs, export, system, whisper, youtube
from .engine import FLIP_METHODS, Engine, discover
from .library import Library, make_item
from .search_dialog import SearchDialog
from .playlist import (MEDIA_EXT, PLAYLIST_EXT, Playlist, display_name, expand, ext_of,
                       find_subtitle, find_subtitles, fmt_time, folder_media, media_filter, path_to_uri,
                       subtitle_filter, to_uri, uri_to_path, write_playlist_file)
from . import subparse
from .shaders import SHADERS

SPEEDS = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 3.0, 4.0]
ASPECTS = [
    ("default", "Original"), ("stretch", "Stretch to window"), ("crop", "Fill window (crop)"),
    ("16:9", "16:9"), ("4:3", "4:3"), ("21:9", "21:9"), ("2.35:1", "2.35:1"),
    ("1:1", "1:1"), ("9:16", "9:16 (vertical)"),
]
COLOR_STEP = {"brightness": 0.05, "contrast": 0.05, "saturation": 0.05, "hue": 0.05}
COLOR_RANGE = {"brightness": (-1, 1), "contrast": (0, 2), "saturation": (0, 2), "hue": (-1, 1)}
COLOR_DEFAULT = {"brightness": 0.0, "contrast": 1.0, "saturation": 1.0, "hue": 0.0}
MANIFEST_TIMEOUT = 20  # seconds a DASH manifest may take to start before the single file is played
# Shortcuts of the active player; MainWindow passes them on.
ACCELS = [
    ("<Ctrl>o", "win.open"),
    ("<Ctrl>f", "win.open-folder"),
    ("<Ctrl>u", "win.open-url"),
    ("<Ctrl>v", "win.paste"),
    ("<Ctrl>y", "win.youtube-search"),
    ("<Ctrl>e", "win.screenshot"),
    ("<Ctrl>F1", "win.media-info"),
    ("F5", "win.preferences"),
    ("F1", "win.shortcuts"),
    ("<Ctrl><Shift>s", "win.load-subtitle"),
    ("<Ctrl>q", "app.quit"),
    ("<Ctrl>w", "win.stop"),
    ("F4", "win.stop"),
    ("<Ctrl>l", "win.repeat-cycle"),
    ("<Ctrl>p", "win.pip"),
    ("<Ctrl>r", "win.record"),
    ("<Ctrl><Shift>r", "win.export-ab"),
    ("<Ctrl>b", "win.library"),
    ("<Ctrl>s", "win.save-video"),
    ("<Ctrl>t", "win.new-tab"),
    ("<Ctrl>n", "win.new-window"),
    ("<Ctrl>d", "win.split-right"),
    ("<Ctrl><Shift>d", "win.split-down"),
    ("<Ctrl><Shift>w", "win.close-player"),
]
STREAM_EXT = MEDIA_EXT | PLAYLIST_EXT | {"mpd", "ism"}


def _needs_ytdlp(uri):
    if not uri.startswith(("http://", "https://")) or not youtube.have_ytdlp():
        return False
    tail = uri.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return ext_of(tail) not in STREAM_EXT


YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
# Separate video (up to 1080p, no AV1: few GPUs decode it) and audio over plain
# HTTPS. YouTube refuses its combined single-file formats (HTTP 403), and its
# HLS ladder mixes VP9 and H.264, which stalls GStreamer when it switches.
YOUTUBE_FORMAT = ("bv*[height<=1080][vcodec!^=av01][protocol=https]+ba[protocol=https]"
                  "/bv*[height<=1080][protocol=https]+ba[protocol=https]")


def _is_youtube(uri):
    host = urllib.parse.urlsplit(uri).hostname or ""
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


def _resolve_ytdlp(uri):
    """Return (title, video_url, audio_url_or_None, fallback_url_or_None) for a web page URL.

    YouTube videos come as separate video and audio streams. Everything else
    (and YouTube live streams) prefers an HLS master playlist, then the best
    single file. A long one plays through a local DASH manifest (dash.py), with the
    single file as the fallback.
    Raises RuntimeError with the end of yt-dlp's error output when it fails.
    """
    ytdlp = youtube.ytdlp_command()
    if _is_youtube(uri):
        proc = subprocess.run(
            [*ytdlp, "--no-playlist", "--no-warnings", *youtube.auth_args(), *youtube.js_args(),
             "-f", YOUTUBE_FORMAT,
             "-O", "title", "-O", "urls", uri],
            capture_output=True, text=True, timeout=120)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        if proc.returncode == 0 and len(lines) >= 3:
            return lines[0], lines[1], lines[2], None
    proc = subprocess.run(
        [*ytdlp, "--no-playlist", "--no-warnings",
         *((youtube.auth_args() + youtube.js_args()) if _is_youtube(uri) else []),
         "-f", "best*[protocol^=m3u8]/bv*[protocol^=m3u8]/best[vcodec!=none][acodec!=none]/best",
         "-O", "title", "-O", "%(manifest_url,url)s",
         "-O", "%(duration)s", "-O", "%(formats)j", uri],
        capture_output=True, text=True, timeout=120)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if proc.returncode != 0 or len(lines) < 2:
        errors = [ln for ln in proc.stderr.strip().splitlines() if ln.strip()]
        raise RuntimeError("\n".join(errors[-6:]) or "yt-dlp failed")
    manifest = _long_video(lines[1:])
    if manifest:
        return lines[0], manifest, None, lines[1]
    return lines[0], _single_codec_master(lines[1]), None, None


def _runtime_folder():
    return Path(GLib.get_user_runtime_dir() or GLib.get_tmp_dir()) / "astra-player"


def _long_video(lines):
    """A DASH manifest URI for [url, duration, formats as JSON] when the file needs one."""
    try:
        url, duration, formats = lines[0], float(lines[1]), json.loads(lines[2])
        return dash.for_long_video(url, duration, formats, _runtime_folder())
    except (IndexError, ValueError, TypeError, AttributeError, OSError):
        return None  # no duration or format list: play the link as it is


def _single_codec_master(url):
    """Keep one video codec in an HLS master playlist; return a URI to play.

    YouTube lists every quality in both VP9 and H.264. GStreamer's HLS demuxer
    switches between them as bandwidth changes, and the decoder cannot change
    codec mid-stream, so playback freezes. Keep the H.264 variants (decoded in
    hardware on most GPUs) or else the codec of the first variant, and write
    the filtered playlist to a local file. Anything else is returned unchanged.
    """
    if not url.startswith("https://") or "m3u8" not in url and "/manifest/hls" not in url:
        return url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read(2_000_000).decode("utf-8", "replace")
    except (OSError, ValueError):
        return url
    lines = text.splitlines()
    variants = [i for i, ln in enumerate(lines) if ln.startswith("#EXT-X-STREAM-INF")]
    families = []
    for i in variants:
        codecs = re.search(r'CODECS="([^"]*)"', lines[i])
        video = [c.split(".")[0] for c in (codecs.group(1) if codecs else "").split(",")
                 if not c.strip().startswith(("mp4a", "opus", "ac-3", "ec-3"))]
        families.append(video[0].strip() if video else "")
    if len(set(families)) < 2:
        return url
    keep = "avc1" if "avc1" in families else families[0]
    out, skip = [], set()
    for i, fam in zip(variants, families):
        if fam != keep:
            skip.update((i, i + 1))  # the tag and the URI line after it
    for i, ln in enumerate(lines):
        if i in skip:
            continue
        if ln and not ln.startswith("#"):
            ln = urllib.parse.urljoin(url, ln)  # local file: make relative URIs absolute
        elif 'URI="' in ln:
            ln = re.sub(r'URI="([^"]*)"', lambda m: f'URI="{urllib.parse.urljoin(url, m.group(1))}"', ln)
        out.append(ln)
    folder = _runtime_folder()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{hashlib.sha1(url.encode()).hexdigest()[:16]}.m3u8"
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path.as_uri()


class PlayerView(Adw.BreakpointBin):
    def __init__(self, app):
        super().__init__(width_request=312, height_request=324, css_classes=["player-view"])
        self.app = app
        self.title = self.window_title = "Reefora Player"
        self._closed = False
        self._resumed_at = 0
        # Menus and buttons in here find "win.…" in this player, not in another one.
        self._actions = Gio.SimpleActionGroup()
        self.insert_action_group("win", self._actions)
        self.settings = app.settings
        self.engine = Engine()
        self.playlist = Playlist()
        self.color = dict(COLOR_DEFAULT)
        self.ab = [None, None]
        self.aspect = "default"
        self.shader_name = "none"
        self._user_seek_until = 0.0
        self._osd_timeout = 0
        self._hide_timeout = 0
        self._controls_hovered = False
        self._click_timeout = 0
        self._inhibit_cookie = 0
        self._last_resume_save = 0.0
        self._loading_index = None
        self._fallback_uri = None  # single file to play when the DASH manifest fails
        self._eq_dialog = None
        self._color_dialog = None
        self.pip = None
        self.library = Library()
        source = youtube.normalize_source(self.settings["youtube_cookies"])
        self.settings["youtube_cookies"] = youtube.cookie_source = source
        youtube.managed_enabled = self.settings["ytdlp_managed"]
        self._yt_attempt = None  # browser fallback in progress: {"uri", "original", "queue"}
        self._ytdlp_job = None
        self._rec_start = None
        self._export = None
        self._whisper_cancel = None
        self._whisper_thread = None

        self.engine.volume = self.settings["volume"]
        self.engine.mute = self.settings["muted"]
        self.engine.set_eq(self.settings["eq_bands"], self.settings["eq_enabled"])
        self.engine.set_subtitle_font(self.settings["subtitle_font"])
        self.engine.set_subtitle_style(style=self.settings["sub_style"], color=self.settings["sub_color"],
                                       ypos=self.settings["sub_pos"])
        self._sub2 = None          # subparse.Cues of the second subtitle
        self._sub2_delay = 0.0
        self._sub_lift = 0.0
        for sig, cb in (("state-changed", self._on_state), ("eos", self._on_eos),
                        ("error", self._on_error), ("loaded", self._on_loaded),
                        ("tags-changed", self._on_tags), ("buffering", self._on_buffering)):
            self.engine.connect(sig, cb)

        self._build_menus()
        self._build_ui()
        self._install_actions()
        self._install_input()
        self._refresh_recent()
        self._set_aspect("default")
        GLib.timeout_add(200, self._tick)
        GLib.timeout_add_seconds(20, self._ytdlp_maintenance)
        app.add_player(self)

    # ============================================================= window

    @property
    def host(self):
        """The MainWindow this player is in, or None while it is moved."""
        root = self.get_root()
        return root if isinstance(root, Adw.ApplicationWindow) else None

    @property
    def page(self):
        from .main_window import Page
        return self.get_ancestor(Page)

    def add_action(self, action):
        self._actions.add_action(action)

    def lookup_action(self, name):
        return self._actions.lookup_action(name)

    def set_title(self, title, tab=None):
        """`title` for the window, `tab` for the tab."""
        self.window_title, self.title = title, tab or title
        page, host = self.page, self.host
        if host is not None and page.active is self:
            host.tabs.get_page(page).set_title(self.title)
            if host.page is page:
                host.set_title(title)

    def is_fullscreen(self):
        return self.host is not None and self.host.is_fullscreen()

    def fullscreen(self):
        if self.host is not None:
            self.host.show_fullscreen(self)

    def unfullscreen(self):
        if self.host is not None:
            self.host.leave_fullscreen()

    def get_visible_dialog(self):
        return self.host.get_visible_dialog() if self.host is not None else None

    def get_focus(self):
        return self.host.get_focus() if self.host is not None else None

    def present(self):
        if self.host is not None:
            self.host.tabs.set_selected_page(self.host.tabs.get_page(self.page))
            self.host.present()

    def close(self):
        """Close this player, and with it an empty tab or window."""
        if self.host is not None:
            self.host.close_view(self)

    def _activated(self, *_args):
        if not self._closed and self.page is not None:
            self.app.set_active(self)

    def mark_pane(self, split, active):
        self.close_btn.set_visible(split)
        for name, on in (("split-pane", split), ("active-pane", split and active)):
            if on:
                self.add_css_class(name)
            else:
                self.remove_css_class(name)

    def refresh_shared(self):
        """Take over settings that another player changed."""
        for name, key in (("loop", "loop_mode"), ("clock", "show_clock"), ("sub-style", "sub_style"),
                          ("sub-color", "sub_color"), ("sub2-pos", "sub2_pos"), ("open-in", "open_in")):
            self.lookup_action(name).set_state(GLib.Variant.new_string(self.settings[key]))
        for name, key in (("shuffle", "shuffle"), ("auto-hide-controls", "auto_hide_controls"),
                          ("solo-sound", "solo_sound")):
            self.lookup_action(name).set_state(GLib.Variant.new_boolean(self.settings[key]))
        self.lookup_action("look").set_state(GLib.Variant.new_string(self.app.look.choice()))
        self._update_repeat_ui()
        self._refresh_recent()
        self._sync_controls_overlay()

    # ================================================= several videos at once

    def _new_tab(self):
        self.host.new_tab()

    def _new_window(self):
        self.app.new_window().present()

    def _split(self, orientation):
        self.host.split(self, orientation)

    def _toggle_fullscreen_all(self):
        if self.is_fullscreen():
            self.unfullscreen()
        elif self.host is not None:
            self.host.show_fullscreen(None)

    def open_each_dialog(self, where):
        """Choose several files and give each its own tab, window or pane."""
        filters, default = media_filter()
        fd = Gtk.FileDialog(title=tr("Choose the videos to play at once"), filters=filters, default_filter=default)
        fd.set_initial_folder(Gio.File.new_for_path(self.settings["last_dir"]))

        def done(d, res):
            try:
                files = d.open_multiple_finish(res)
            except GLib.Error:
                return
            self.open_each([files.get_item(i).get_uri() for i in range(files.get_n_items())], where)

        fd.open_multiple(self.host, None, done)

    def open_each(self, uris, where):
        """Play every one of `uris` in its own "tab", "window" or "split" pane."""
        from .main_window import MAX_PANES
        host = self.host
        if where == "split":
            free = MAX_PANES - len(self.page.views) + (0 if self.engine.uri else 1)
            if len(uris) > free:
                self.toast(tr("A tab can show {0} videos").format(MAX_PANES))
                uris = uris[:free]
        for uri in uris:
            if self.engine.uri is None and not len(self.playlist):
                view = self
            elif where == "tab":
                view = host.new_tab()
            elif where == "window":
                window = self.app.new_window()
                window.present()
                view = window.active
            else:
                view = host.add_beside(self)
            view.open_uris([uri], expand_folder=False)

    def _set_solo_sound(self, on):
        self.settings["solo_sound"] = on
        self.app.sync_sound()

    def _act_open_in(self, action, param):
        action.set_state(param)
        self.settings["open_in"] = param.get_string()

    # =================================================================== UI

    def _build_ui(self):
        self._localized_text = []
        self._menu_buttons = {}

        def localized(widget, **messages):
            for prop, source in messages.items():
                self._localized_text.append((widget, prop, source))
                widget.set_property(prop, tr(source))
            return widget

        def bind_menu(widget, name):
            self._menu_buttons[name] = widget
            widget.set_menu_model(getattr(self, name))
            return widget

        self.title_widget = Adw.WindowTitle(title="Reefora Player", subtitle="")
        header = Adw.HeaderBar(title_widget=self.title_widget)
        open_btn = bind_menu(localized(Adw.SplitButton(icon_name="document-open-symbolic"),
                                      tooltip_text="Open files (Ctrl+O)"), "open_menu")
        open_btn.set_action_name("win.open")
        header.pack_start(open_btn)
        header.pack_start(bind_menu(localized(Gtk.MenuButton(icon_name="tab-new-symbolic"),
                                             tooltip_text="Play several videos"), "several_menu"))
        self.close_btn = localized(Gtk.Button(icon_name="window-close-symbolic", action_name="win.close-player",
                                              css_classes=["flat"], visible=False, focus_on_click=False),
                                   tooltip_text="Close this video (Ctrl+Shift+W)")
        header.pack_start(self.close_btn)  # away from the window's own close button
        menu_btn = bind_menu(localized(Gtk.MenuButton(icon_name="open-menu-symbolic"),
                                      tooltip_text="Menu"), "main_menu")
        header.pack_end(menu_btn)
        language_btn = bind_menu(localized(Gtk.MenuButton(icon_name="preferences-desktop-locale-symbolic"),
                                          tooltip_text="Language"), "language_menu")
        header.pack_end(language_btn)

        # Video area ---------------------------------------------------------
        self.picture = Gtk.Picture(paintable=self.engine.paintable, hexpand=True, vexpand=True,
                                   can_shrink=True)
        self.video_holder = Gtk.Box(hexpand=True, vexpand=True, css_classes=["video-holder"])
        self.aspect_frame = Gtk.AspectFrame(obey_child=False, hexpand=True, vexpand=True)

        idle = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        idle.append(Gtk.Image(icon_name="io.github.hafij.AstraPlayer", pixel_size=128,
                              css_classes=["idle-logo"]))
        idle.append(Gtk.Label(label="Reefora Player", css_classes=["idle-title"]))
        idle.append(localized(Gtk.Label(css_classes=["idle-hint"]),
                              label="Drop media here, or press Ctrl+O to open files"))

        audio = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.art = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN,
                               width_request=260, height_request=260, css_classes=["album-art"])
        self.art_icon = Gtk.Image(icon_name="audio-x-generic-symbolic", pixel_size=160,
                                  css_classes=["idle-logo"])
        self.audio_title = Gtk.Label(css_classes=["idle-title"], wrap=True, justify=Gtk.Justification.CENTER)
        self.audio_sub = Gtk.Label(css_classes=["idle-hint"], wrap=True, justify=Gtk.Justification.CENTER)
        for w in (self.art, self.art_icon, self.audio_title, self.audio_sub):
            audio.append(w)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, hexpand=True, vexpand=True)
        def shrinkable(page):
            """Let a small pane cut the page off instead of growing with it."""
            return Gtk.ScrolledWindow(child=page, hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                                      vscrollbar_policy=Gtk.PolicyType.EXTERNAL)

        self.stack.add_named(shrinkable(idle), "idle")
        self.stack.add_named(self.video_holder, "video")
        self.stack.add_named(shrinkable(audio), "audio")
        # The strip behind the dock is black only under a video (see look.py).
        self.stack.connect("notify::visible-child-name", lambda st, _p: self._mark_stage())

        self.overlay = Gtk.Overlay(css_classes=["video-area"], hexpand=True, vexpand=True)
        self.overlay.set_child(self.stack)
        self.osd = Gtk.Label(css_classes=["osd"], halign=Gtk.Align.START, valign=Gtk.Align.START,
                             margin_start=18, margin_top=18, visible=False, wrap=True, xalign=0)
        self.overlay.add_overlay(self.osd)
        self.overlay.set_measure_overlay(self.osd, False)

        # Playlist panel -------------------------------------------------------
        self.listbox = Gtk.ListBox(css_classes=["playlist"], activate_on_single_click=False)
        self.listbox.connect("row-activated", lambda _lb, row: self.play_index(row.get_index()))
        scroller = Gtk.ScrolledWindow(child=self.listbox, vexpand=True,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.playlist_count = Gtk.Label(css_classes=["dim-label", "caption"], xalign=1, hexpand=True)
        phead = Gtk.Box(spacing=6, margin_start=10, margin_end=10, margin_top=8, margin_bottom=6)
        phead.append(localized(Gtk.Label(css_classes=["heading"], xalign=0), label="Playlist"))
        phead.append(self.playlist_count)
        ptools = Gtk.Box(spacing=2, margin_start=6, margin_end=6, margin_top=4, margin_bottom=6)
        for icon, tip, action in (
                ("list-add-symbolic", "Add files", "win.playlist-add"),
                ("folder-new-symbolic", "Add folder", "win.playlist-add-folder"),
                ("list-remove-symbolic", "Remove selected", "win.playlist-remove"),
                ("edit-clear-all-symbolic", "Clear", "win.playlist-clear"),
                ("view-sort-ascending-symbolic", "Sort by name", "win.playlist-sort"),
                ("document-save-symbolic", "Export as M3U file", "win.playlist-save"),
                ("bookmark-new-symbolic", "Save queue to a saved playlist", "win.save-queue"),
                ("view-list-bullet-symbolic", "Saved playlists (Ctrl+B)", "win.library")):
            button = Gtk.Button(icon_name=icon, action_name=action, css_classes=["flat"],
                                focus_on_click=False)
            ptools.append(localized(button, tooltip_text=tip))
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, width_request=300,
                        css_classes=["playlist-panel"])
        panel.append(phead)
        panel.append(scroller)
        panel.append(ptools)
        # hexpand=False stops the label's hexpand inside the panel from propagating
        # up; otherwise the hidden panel takes half the spare width beside the video.
        self.playlist_revealer = Gtk.Revealer(child=panel, reveal_child=self.settings["show_playlist"],
                                              transition_type=Gtk.RevealerTransitionType.SLIDE_LEFT,
                                              hexpand=False)

        main = Gtk.Box()
        main.append(self.overlay)
        main.append(self.playlist_revealer)

        # Controls -------------------------------------------------------------
        # One set of widgets, arranged two ways: a full bar in a window; in
        # fullscreen a compact see-through panel centred at the bottom with only
        # the transport, while the other options move up into the header.
        self.pos_label = Gtk.Label(label="00:00", css_classes=["time", "numeric"])
        self.dur_label = Gtk.Label(label="00:00", css_classes=["time", "numeric"])
        self.seek = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.seek.set_hexpand(True)
        self.seek.set_draw_value(False)
        self.seek.set_focusable(False)
        self.seek.add_css_class("seekbar")
        self.seek.connect("change-value", self._on_seek_drag)
        seek_motion = Gtk.EventControllerMotion()
        seek_motion.connect("motion", self._on_seek_hover)
        seek_motion.connect("leave", lambda *_: self._hide_seek_preview())
        self.seek.add_controller(seek_motion)
        self._build_seek_preview()
        seek_row = Gtk.Box(spacing=8)
        seek_row.append(self.pos_label)
        seek_row.append(self.seek)
        seek_row.append(self.dur_label)

        def btn(icon, tip, action):
            widget = Gtk.Button(icon_name=icon, action_name=action,
                                css_classes=["flat", "ctl"], focus_on_click=False, focusable=False)
            return localized(widget, tooltip_text=tip)

        def menu_btn(icon, tip, model):
            widget = Gtk.MenuButton(icon_name=icon, css_classes=["flat", "ctl"],
                                    focus_on_click=False, direction=Gtk.ArrowType.UP)
            return bind_menu(localized(widget, tooltip_text=tip), model)

        self.play_btn = btn("media-playback-start-symbolic", "Play / pause (Space)", "win.toggle")
        self.play_btn.add_css_class("play")
        self.transport = Gtk.Box(spacing=4, css_classes=["transport"])
        back_btn = btn("astra-back10-symbolic", "Back 10 s", "win.back10")
        forward_btn = btn("astra-fwd10-symbolic", "Forward 10 s", "win.fwd10")
        for w in (back_btn,
                  btn("media-skip-backward-symbolic", "Previous (Page Up)", "win.previous"),
                  self.play_btn,
                  btn("media-skip-forward-symbolic", "Next (Page Down)", "win.next"),
                  forward_btn):
            self.transport.append(w)

        self.repeat_btn = btn("media-playlist-repeat-symbolic", "Repeat (Ctrl+L)", "win.repeat-cycle")
        self.record_btn = btn("media-record-symbolic", "Record a portion (Ctrl+R)", "win.record")
        # The less used options live in the header (menus open downwards).
        self.extras = Gtk.Box(spacing=2)
        for w in (btn("document-open-symbolic", "Open files (Ctrl+O)", "win.open"),
                  btn("folder-videos-symbolic", "Play a folder (Ctrl+F)", "win.open-folder"),
                  self.record_btn,
                  menu_btn("audio-x-generic-symbolic", "Audio", "audio_menu"),
                  menu_btn("applications-graphics-symbolic", "Video & filters", "video_menu")):
            if isinstance(w, Gtk.MenuButton):
                w.set_direction(Gtk.ArrowType.DOWN)
            self.extras.append(w)

        self.info_label = Gtk.Label(css_classes=["badge-info"], ellipsize=3, max_width_chars=28)
        self.start_box = Gtk.Box(spacing=2)
        self.start_box.append(btn("media-playback-stop-symbolic", "Stop (F4)", "win.stop"))
        # The most used options stay on the dock: subtitles, speed, playlist, repeat, PiP.
        speed_button = Gtk.MenuButton(direction=Gtk.ArrowType.UP, always_show_arrow=False,
                                      css_classes=["flat", "ctl", "speed-chip"], focus_on_click=False)
        self.speed_btn = bind_menu(localized(speed_button, tooltip_text="Speed (C / X / Z)"), "speed_menu")
        self.speed_label = Gtk.Label(label="1×", css_classes=["numeric"])
        self.speed_btn.set_child(self.speed_label)
        self.quick = Gtk.Box(spacing=2, css_classes=["quick"])
        self.quick.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL, css_classes=["quick-sep"],
                                        margin_start=4, margin_end=4, margin_top=8, margin_bottom=8))
        self.subs_btn = menu_btn("media-view-subtitles-symbolic", "Subtitles", "subtitle_menu")
        for w in (self.subs_btn,
                  self.speed_btn,
                  btn("view-list-symbolic", "Playlist (F6)", "win.show-playlist"),
                  self.repeat_btn,
                  btn("astra-pip-symbolic", "Picture in picture (Ctrl+P)", "win.pip")):
            self.quick.append(w)
        self.start_box.append(self.quick)
        self.start_box.append(self.info_label)

        self.mute_btn = btn("audio-volume-high-symbolic", "Mute (M)", "win.mute")
        self.volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 200, 1)
        self.volume.set_draw_value(False)
        self.volume.set_size_request(110, -1)
        self.volume.set_focusable(False)
        self.volume.add_mark(100, Gtk.PositionType.BOTTOM, None)
        self.volume.set_value(self.engine.volume * 100)
        self.volume.connect("value-changed", self._on_volume_scale)
        self.vol_label = Gtk.Label(css_classes=["time", "numeric"], width_chars=4)
        self.fs_btn = btn("view-fullscreen-symbolic", "Fullscreen (Enter)", "win.fullscreen")
        end_box = Gtk.Box(spacing=2)
        for w in (self.mute_btn, self.volume, self.vol_label, self.fs_btn):
            end_box.append(w)

        row = Gtk.CenterBox(start_widget=self.start_box, center_widget=self.transport, end_widget=end_box)
        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, css_classes=["controls"])
        controls.append(seek_row)
        controls.append(row)
        self.controls = controls
        # Every look (Lumina, the other glass presets, normal) uses a centred
        # floating dock; fullscreen widens it (_arrange_controls).
        controls.add_css_class("dock")
        self.controls_clamp = Adw.Clamp(child=controls, maximum_size=self.DOCK_WIDTH,
                                        tightening_threshold=self.DOCK_WIDTH)

        self.header = header
        self.header_extras = Gtk.Box(spacing=2, css_classes=["header-extras"])
        header.pack_end(self.header_extras)
        self.header_extras.append(self.extras)

        self.clock = Gtk.Label(css_classes=["clock", "numeric"], halign=Gtk.Align.END,
                               valign=Gtk.Align.START, margin_end=22, margin_top=64,
                               visible=False, can_target=False)
        self.overlay.add_overlay(self.clock)
        self.overlay.set_measure_overlay(self.clock, False)
        self.sub2_label = Gtk.Label(css_classes=["sub2"], wrap=True, justify=Gtk.Justification.CENTER,
                                    halign=Gtk.Align.CENTER, valign=Gtk.Align.START, margin_start=60,
                                    margin_end=60, visible=False, can_target=False, max_width_chars=60)
        self.overlay.add_overlay(self.sub2_label)
        self.overlay.set_measure_overlay(self.sub2_label, False)
        GLib.timeout_add_seconds(1, self._tick_clock)
        GLib.timeout_add_seconds(8, self._maybe_check_updates)

        self.toasts = Adw.ToastOverlay(child=main)
        self.view = Adw.ToolbarView(content=self.toasts)
        self.view.add_top_bar(header)
        self.view.add_bottom_bar(self.controls_clamp)
        self.view.set_bottom_bar_style(Adw.ToolbarStyle.FLAT)
        self._mark_stage()
        self.set_child(self.view)
        # A narrow pane or window keeps the main controls; the rest stays in the menu.
        for limit, hidden in ((900, (self.info_label, self.volume, self.vol_label, self.extras)),
                              (700, (self.info_label, self.volume, self.vol_label, self.extras, self.quick,
                                     language_btn)),
                              (440, (self.info_label, self.volume, self.vol_label, self.extras, self.start_box,
                                     language_btn, back_btn, forward_btn))):
            point = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(f"max-width: {limit}px"))
            for widget in hidden:
                point.add_setter(widget, "visible", False)
            self.add_breakpoint(point)
        self._update_volume_ui()
        self._refresh_playlist()

    # ================================================================ menus

    def _build_menus(self, folder_subs=None, sub2_files=None):
        def item(label, action, target=None):
            it = Gio.MenuItem.new(label, None)
            it.set_action_and_target_value(action, target)
            return it

        self.language_menu = Gio.Menu()
        for code, name in LANGUAGES.items():
            label = name if code else tr(name)
            self.language_menu.append_item(item(label, "win.interface-language", GLib.Variant.new_string(code)))

        several = self.several_menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append(tr("New tab"), "win.new-tab")
        sec.append(tr("New window"), "win.new-window")
        sec.append(tr("Split right"), "win.split-right")
        sec.append(tr("Split down"), "win.split-down")
        several.append_section(None, sec)
        sec = Gio.Menu()
        for where, label in (("split", tr("Open videos side by side…")), ("tab", tr("Open videos in tabs…")),
                             ("window", tr("Open videos in windows…"))):
            sec.append_item(item(label, "win.open-each", GLib.Variant.new_string(where)))
        several.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Sound only from the active video"), "win.solo-sound")
        opened = Gio.Menu()
        for where, label in (("same", tr("Same player")), ("tab", tr("New tab")), ("window", tr("New window"))):
            opened.append_item(item(label, "win.open-in", GLib.Variant.new_string(where)))
        sec.append_submenu(tr("Files opened from the file manager"), opened)
        sec.append(tr("All videos in fullscreen (F11)"), "win.fullscreen-all")
        sec.append(tr("Close this video"), "win.close-player")
        several.append_section(None, sec)

        self.recent_menu = Gio.Menu()
        self.open_menu = Gio.Menu()
        self.open_menu.append(tr("Open files…"), "win.open")
        self.open_menu.append(tr("Open folder…"), "win.open-folder")
        self.open_menu.append(tr("Open URL…"), "win.open-url")
        self.open_menu.append(tr("Search YouTube…"), "win.youtube-search")
        self.open_menu.append(tr("Play from clipboard"), "win.paste")
        self.open_menu.append(tr("Saved playlists…"), "win.library")
        self.open_menu.append_submenu(tr("Recent"), self.recent_menu)

        speed = self.speed_menu = Gio.Menu()
        for s in SPEEDS:
            speed.append_item(item(f"{s:g}×", "win.speed", GLib.Variant.new_double(s)))
        loop = Gio.Menu()
        for key, label in (("none", tr("Play once")), ("one", tr("Repeat file")), ("playlist", tr("Repeat playlist"))):
            loop.append_item(item(label, "win.loop", GLib.Variant.new_string(key)))
        ab = Gio.Menu()
        ab.append(tr("Set A point"), "win.ab-a")
        ab.append(tr("Set B point"), "win.ab-b")
        ab.append(tr("Clear A-B repeat"), "win.ab-clear")
        frames = Gio.Menu()
        frames.append(tr("Next frame"), "win.frame-next")
        frames.append(tr("Previous frame"), "win.frame-prev")
        self.chapter_menu = Gio.Menu()
        self.playback_menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append(tr("Play / Pause"), "win.toggle")
        sec.append(tr("Stop"), "win.stop")
        sec.append(tr("Previous file"), "win.previous")
        sec.append(tr("Next file"), "win.next")
        self.playback_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append_submenu(tr("Speed"), speed)
        sec.append_submenu(tr("Repeat"), loop)
        sec.append(tr("Shuffle"), "win.shuffle")
        sec.append_submenu(tr("A-B repeat"), ab)
        sec.append_submenu(tr("Frame step"), frames)
        sec.append_submenu(tr("Chapters"), self.chapter_menu)
        self.playback_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Save this video / stream…"), "win.save-video")
        sec.append(tr("Start / stop recording"), "win.record")
        sec.append(tr("Save A-B segment…"), "win.export-ab")
        sec.append(tr("Cancel saving"), "win.export-cancel")
        self.playback_menu.append_section(None, sec)

        self.audio_tracks = Gio.Menu()
        self.audio_menu = Gio.Menu()
        self.audio_menu.append_section(tr("Audio track"), self.audio_tracks)
        sec = Gio.Menu()
        sec.append(tr("Equalizer…"), "win.equalizer")
        sec.append(tr("Visualization for music"), "win.visualization")
        sec.append(tr("Mute"), "win.mute")
        self.audio_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Audio delay +50 ms"), "win.audio-later")
        sec.append(tr("Audio delay −50 ms"), "win.audio-earlier")
        sec.append(tr("Reset audio delay"), "win.audio-reset")
        self.audio_menu.append_section(None, sec)

        self.sub_tracks = Gio.Menu()
        self.subtitle_menu = Gio.Menu()
        self.subtitle_menu.append_section(tr("Subtitle track"), self.sub_tracks)
        self.folder_subs = Gio.Menu() if folder_subs is None else folder_subs
        if self.folder_subs.get_n_items() == 1:
            action = self.folder_subs.get_item_attribute_value(0, Gio.MENU_ATTRIBUTE_ACTION, None)
            if action and action.get_string() == "win.noop":
                self.folder_subs.remove_all()
                self.folder_subs.append(tr("(none found)"), "win.noop")
        self.subtitle_menu.append_section(tr("Subtitle files in this folder"), self.folder_subs)
        sec = Gio.Menu()
        sec.append(tr("Load subtitle file…"), "win.load-subtitle")
        sec.append(tr("Show subtitles"), "win.subs-visible")
        self.sub2_files = Gio.Menu() if sub2_files is None else sub2_files
        sub2 = Gio.Menu()
        sub2.append_section(None, self.sub2_files)
        s2 = Gio.Menu()
        s2.append(tr("Load second subtitle…"), "win.sub2-load")
        s2.append(tr("Turn off second subtitle"), "win.sub2-off")
        sub2.append_section(None, s2)
        s2 = Gio.Menu()
        s2.append_item(item(tr("Show at the top"), "win.sub2-pos", GLib.Variant.new_string("top")))
        s2.append_item(item(tr("Show above the first"), "win.sub2-pos", GLib.Variant.new_string("bottom")))
        s2.append(tr("Delay +0.5 s"), "win.sub2-later")
        s2.append(tr("Delay −0.5 s"), "win.sub2-earlier")
        sub2.append_section(None, s2)
        sec.append_submenu(tr("Second subtitle (two at once)"), sub2)
        style = Gio.Menu()
        s3 = Gio.Menu()
        s3.append_item(item(tr("Modern (box)"), "win.sub-style", GLib.Variant.new_string("modern")))
        s3.append_item(item(tr("Classic (outline)"), "win.sub-style", GLib.Variant.new_string("classic")))
        style.append_section(None, s3)
        s3 = Gio.Menu()
        for label, key in ((tr("White"), "white"), (tr("Yellow"), "yellow"), (tr("Cyan"), "cyan")):
            s3.append_item(item(label, "win.sub-color", GLib.Variant.new_string(key)))
        style.append_section(None, s3)
        s3 = Gio.Menu()
        for label, size in ((tr("Small"), 18), (tr("Medium"), 24), (tr("Large"), 32), (tr("Huge"), 42)):
            s3.append_item(item(label, "win.sub-size", GLib.Variant.new_int32(size)))
        style.append_section(None, s3)
        s3 = Gio.Menu()
        s3.append(tr("Move up (Alt+Up)"), "win.sub-up")
        s3.append(tr("Move down (Alt+Down)"), "win.sub-down")
        s3.append(tr("Reset position"), "win.sub-pos-reset")
        style.append_section(None, s3)
        sec.append_submenu(tr("Style and position"), style)
        self.subtitle_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Generate subtitles (Whisper)…"), "win.whisper-generate")
        sec.append(tr("Cancel subtitle generation"), "win.whisper-cancel")
        self.subtitle_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Delay +0.5 s (later)"), "win.sub-later")
        sec.append(tr("Delay −0.5 s (earlier)"), "win.sub-earlier")
        sec.append(tr("Reset delay"), "win.sub-reset")
        self.subtitle_menu.append_section(None, sec)

        aspect = Gio.Menu()
        for key, label in ASPECTS:
            aspect.append_item(item(label, "win.aspect", GLib.Variant.new_string(key)))
        flip = Gio.Menu()
        for label, key in FLIP_METHODS:
            flip.append_item(item(label, "win.flip", GLib.Variant.new_string(key)))
        shaders = Gio.Menu()
        shaders.append_item(item(tr("None"), "win.shader", GLib.Variant.new_string("none")))
        for name in SHADERS:
            shaders.append_item(item(name, "win.shader", GLib.Variant.new_string(name)))
        self.video_menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append_submenu(tr("Aspect ratio"), aspect)
        sec.append_submenu(tr("Rotate / flip"), flip)
        if not system.WINDOWS:   # no OpenGL video path there
            sec.append_submenu(tr("Pixel shaders"), shaders)
        self.video_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Adjust colors…"), "win.colors")
        sec.append(tr("Reset colors"), "win.colors-reset")
        sec.append(tr("Save screenshot"), "win.screenshot")
        self.video_menu.append_section(None, sec)

        self.main_menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append_submenu(tr("Open"), self.open_menu)
        sec.append_submenu(tr("Several videos"), self.several_menu)
        sec.append_submenu(tr("Playback"), self.playback_menu)
        sec.append_submenu(tr("Video"), self.video_menu)
        sec.append_submenu(tr("Audio"), self.audio_menu)
        sec.append_submenu(tr("Subtitles"), self.subtitle_menu)
        self.main_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Playlist"), "win.show-playlist")
        sec.append(tr("Saved playlists"), "win.library")
        sec.append(tr("Fullscreen"), "win.fullscreen")
        sec.append(tr("Auto-hide controls"), "win.auto-hide-controls")
        sec.append(tr("Picture in picture"), "win.pip")
        clock = Gio.Menu()
        for key, label in (("fullscreen", tr("In fullscreen")), ("always", tr("Always")), ("off", tr("Off"))):
            clock.append_item(item(label, "win.clock", GLib.Variant.new_string(key)))
        sec.append_submenu(tr("Clock"), clock)
        sec.append(tr("Media info"), "win.media-info")
        look = Gio.Menu()
        from .look import AstraLook
        for key, label in AstraLook.CHOICES:
            look.append_item(item(tr(label), "win.look", GLib.Variant.new_string(key)))
        sec.append_submenu(tr("Look"), look)
        self.main_menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(tr("Preferences"), "win.preferences")
        sec.append(tr("Keyboard shortcuts"), "win.shortcuts")
        sec.append(tr("What’s new"), "app.whats-new")
        sec.append(tr("About Reefora Player"), "app.about")
        sec.append(tr("Quit"), "app.quit")
        self.main_menu.append_section(None, sec)

    def _refresh_recent(self):
        self.recent_menu.remove_all()
        for uri in self.settings["recent"][:12]:
            it = Gio.MenuItem.new(display_name(uri), None)
            it.set_action_and_target_value("win.open-recent", GLib.Variant.new_string(uri))
            self.recent_menu.append_item(it)
        if not self.settings["recent"]:
            self.recent_menu.append(tr("(empty)"), "win.noop")
        else:
            self.recent_menu.append(tr("Clear recent"), "win.clear-recent")

    def _refresh_tracks(self):
        self.audio_tracks.remove_all()
        for i, label in enumerate(self.engine.audio_tracks()):
            it = Gio.MenuItem.new(label, None)
            it.set_action_and_target_value("win.audio-track", GLib.Variant.new_int32(i))
            self.audio_tracks.append_item(it)
        self.sub_tracks.remove_all()
        it = Gio.MenuItem.new(tr("Off"), None)
        it.set_action_and_target_value("win.sub-track", GLib.Variant.new_int32(-1))
        self.sub_tracks.append_item(it)
        for i, label in enumerate(self.engine.subtitle_tracks()):
            it = Gio.MenuItem.new(label, None)
            it.set_action_and_target_value("win.sub-track", GLib.Variant.new_int32(i))
            self.sub_tracks.append_item(it)
        self.lookup_action("audio-track").set_state(GLib.Variant.new_int32(self.engine.current_audio))
        cur = self.engine.current_subtitle if self.engine.subtitles_visible else -1
        self.lookup_action("sub-track").set_state(GLib.Variant.new_int32(cur))

        self.chapter_menu.remove_all()
        for start, title in self.engine.chapters:
            it = Gio.MenuItem.new(f"{fmt_time(start)}  {title}", None)
            it.set_action_and_target_value("win.chapter", GLib.Variant.new_double(start))
            self.chapter_menu.append_item(it)
        if not self.engine.chapters:
            self.chapter_menu.append(tr("(none)"), "win.noop")
        self._update_marks()

    # ============================================================== actions

    def _install_actions(self):
        def add(name, cb, param=None, state=None):
            if state is not None:
                act = Gio.SimpleAction.new_stateful(name, GLib.VariantType(param) if param else None, state)
            else:
                act = Gio.SimpleAction.new(name, GLib.VariantType(param) if param else None)
            act.connect("activate" if state is None or param else "change-state", cb)
            self.add_action(act)
            return act

        def simple(fn):
            return lambda _a, _p: fn()

        add("noop", simple(lambda: None)).set_enabled(False)
        add("new-tab", simple(self._new_tab))
        add("new-window", simple(self._new_window))
        add("split-right", simple(lambda: self._split(Gtk.Orientation.HORIZONTAL)))
        add("split-down", simple(lambda: self._split(Gtk.Orientation.VERTICAL)))
        add("open-each", lambda _a, p: self.open_each_dialog(p.get_string()), "s")
        add("solo-sound", self._act_bool("solo-sound", self._set_solo_sound),
            state=GLib.Variant.new_boolean(self.settings["solo_sound"]))
        add("open-in", self._act_open_in, "s", GLib.Variant.new_string(self.settings["open_in"]))
        add("fullscreen-all", simple(self._toggle_fullscreen_all))
        add("close-player", simple(self.close))
        add("open", simple(self.open_files_dialog))
        add("open-folder", simple(self.open_folder_dialog))
        add("open-url", simple(lambda: dialogs.ask_url(self, self.open_typed)))
        add("youtube-search", simple(self.search_youtube))
        add("paste", simple(self.play_clipboard))
        add("open-recent", lambda _a, p: self.open_uris([p.get_string()]), "s")
        add("clear-recent", simple(self._clear_recent))
        add("toggle", simple(self.engine.toggle))
        add("stop", simple(self.stop))
        add("previous", simple(lambda: self.step_playlist(-1)))
        add("next", simple(lambda: self.step_playlist(1)))
        add("speed", self._act_speed, "d", GLib.Variant.new_double(1.0))
        add("loop", self._act_loop, "s", GLib.Variant.new_string(self.settings["loop_mode"]))
        add("shuffle", self._act_bool("shuffle", self._set_shuffle), state=GLib.Variant.new_boolean(self.settings["shuffle"]))
        add("ab-a", simple(lambda: self.set_ab(0)))
        add("ab-b", simple(lambda: self.set_ab(1)))
        add("ab-clear", simple(self.clear_ab))
        add("frame-next", simple(lambda: self.engine.frame_step(True)))
        add("frame-prev", simple(lambda: self.engine.frame_step(False)))
        add("chapter", lambda _a, p: self.engine.seek(p.get_double()), "d")
        add("audio-track", self._act_audio_track, "i", GLib.Variant.new_int32(0))
        add("sub-track", self._act_sub_track, "i", GLib.Variant.new_int32(0))
        add("equalizer", simple(self.show_equalizer))
        add("visualization", self._act_bool("visualization", self._set_visualization), state=GLib.Variant.new_boolean(False))
        add("mute", simple(self.toggle_mute))
        add("audio-later", simple(lambda: self.shift_audio(0.05)))
        add("audio-earlier", simple(lambda: self.shift_audio(-0.05)))
        add("audio-reset", simple(lambda: self.shift_audio(None)))
        add("load-subtitle", simple(self.load_subtitle_dialog))
        add("subs-visible", self._act_bool("subs-visible", self._set_subs_visible), state=GLib.Variant.new_boolean(True))
        add("whisper-generate", simple(self.generate_subtitles))
        add("whisper-cancel", simple(self.cancel_whisper)).set_enabled(False)
        add("sub-later", simple(lambda: self.shift_subs(0.5)))
        add("sub-earlier", simple(lambda: self.shift_subs(-0.5)))
        add("sub-reset", simple(lambda: self.shift_subs(None)))
        add("aspect", lambda a, p: self._set_aspect(p.get_string()), "s", GLib.Variant.new_string("default"))
        add("flip", self._act_flip, "s", GLib.Variant.new_string("automatic"))
        add("shader", self._act_shader, "s", GLib.Variant.new_string("none"))
        add("colors", simple(self.show_colors))
        add("colors-reset", simple(self.reset_color))
        add("screenshot", simple(self.screenshot))
        add("show-playlist", self._act_bool("show-playlist", self._set_playlist_visible),
            state=GLib.Variant.new_boolean(self.settings["show_playlist"]))
        add("auto-hide-controls", self._act_bool("auto-hide-controls", self._set_auto_hide_controls),
            state=GLib.Variant.new_boolean(self.settings["auto_hide_controls"]))
        add("fullscreen", simple(self.toggle_fullscreen))
        add("back10", simple(lambda: self.seek_by(-10)))
        add("save-video", simple(self.save_video))
        add("sub-file", lambda _a, p: self.attach_subtitle(p.get_string()), "s")
        add("sub2-file", lambda _a, p: self.set_second_subtitle(p.get_string()), "s")
        add("sub2-load", simple(lambda: self.load_subtitle_dialog(second=True)))
        add("sub2-off", simple(lambda: self.set_second_subtitle(None)))
        add("sub2-pos", self._act_sub2_pos, "s", GLib.Variant.new_string(self.settings["sub2_pos"]))
        add("sub2-later", simple(lambda: self._shift_sub2(0.5)))
        add("sub2-earlier", simple(lambda: self._shift_sub2(-0.5)))
        add("sub-style", self._act_sub_look, "s", GLib.Variant.new_string(self.settings["sub_style"]))
        add("look", self._act_look, "s", GLib.Variant.new_string(self.app.look.choice()))
        add("sub-color", self._act_sub_look, "s", GLib.Variant.new_string(self.settings["sub_color"]))
        add("sub-size", self._act_sub_size, "i", GLib.Variant.new_int32(self._sub_font_size()))
        add("sub-up", simple(lambda: self.move_subtitle(-0.03)))
        add("sub-down", simple(lambda: self.move_subtitle(0.03)))
        add("sub-pos-reset", simple(lambda: self.move_subtitle(None)))
        add("fwd10", simple(lambda: self.seek_by(10)))
        add("clock", self._act_clock, "s", GLib.Variant.new_string(self.settings["show_clock"]))
        add("media-info", simple(self.show_media_info))
        language = self.settings["interface_language"]
        add("interface-language", self._act_interface_language, "s",
            GLib.Variant.new_string(language if language in LANGUAGES else ""))
        add("preferences", simple(lambda: dialogs.PreferencesDialog(self).present()))
        add("shortcuts", simple(lambda: dialogs.show_shortcuts(self)))
        add("playlist-add", simple(lambda: self.open_files_dialog(append=True)))
        add("playlist-add-folder", simple(lambda: self.open_folder_dialog(append=True)))
        add("playlist-remove", simple(self._playlist_remove_selected))
        add("playlist-clear", simple(self._playlist_clear))
        add("playlist-sort", simple(self._playlist_sort))
        add("playlist-save", simple(self._playlist_save))
        add("repeat-cycle", simple(self.cycle_repeat))
        add("library", simple(self.show_library))
        add("save-queue", simple(self.save_queue_to_library))
        add("pip", simple(self.toggle_pip))
        add("record", simple(self.toggle_record))
        add("export-ab", simple(self.export_ab))
        add("export-cancel", simple(self.cancel_export)).set_enabled(False)
        self._update_repeat_ui()

    def _act_interface_language(self, action, value):
        code = value.get_string()
        if code not in LANGUAGES or code == self.settings["interface_language"]:
            return
        self.settings["interface_language"] = code
        self.settings.save()
        action.set_state(value)
        self.app.set_interface_language(code)
        for player in self.app.players:
            player.lookup_action("interface-language").set_state(value)
            player._refresh_interface_language()
        for window in self.app.windows:
            window.retranslate()

    def _refresh_interface_language(self):
        # Keep the engine, paintable, media widgets, and input controllers intact.
        # Subtitle file menus can be reused without touching the filesystem.
        folder_subs, sub2_files = self.folder_subs, self.sub2_files
        self._build_menus(folder_subs, sub2_files)
        for name, button in self._menu_buttons.items():
            button.set_menu_model(getattr(self, name))
        for widget, prop, source in self._localized_text:
            widget.set_property(prop, tr(source))
        self._refresh_recent()
        self._refresh_tracks()
        self._update_playlist_count()
        self._update_repeat_ui()
        self.fs_btn.set_tooltip_text(tr("Leave fullscreen (Esc)") if self.is_fullscreen()
                                     else tr("Fullscreen (Enter)"))

    def _act_bool(self, name, setter):
        def change(action, value):
            action.set_state(value)
            setter(value.get_boolean())
        return change

    def _act_clock(self, action, param):
        action.set_state(param)
        self.settings["show_clock"] = param.get_string()
        self._tick_clock()

    def _act_speed(self, action, param):
        self.set_speed(param.get_double())

    def _act_loop(self, action, param):
        action.set_state(param)
        self.settings["loop_mode"] = param.get_string()
        labels = {"none": "Play once", "one": "Repeat file", "playlist": "Repeat playlist"}
        self.show_osd(labels[param.get_string()])
        self._update_repeat_ui()

    def _act_audio_track(self, action, param):
        idx = param.get_int32()
        self.engine.current_audio = idx
        action.set_state(param)
        tracks = self.engine.audio_tracks()
        if idx < len(tracks):
            self.show_osd(f"Audio: {tracks[idx]}")

    def _act_sub_track(self, action, param):
        idx = param.get_int32()
        action.set_state(param)
        if idx < 0:
            self._set_subs_visible(False)
            self.lookup_action("subs-visible").set_state(GLib.Variant.new_boolean(False))
            return
        self.engine.current_subtitle = idx
        self._set_subs_visible(True, osd=False)
        self.lookup_action("subs-visible").set_state(GLib.Variant.new_boolean(True))
        tracks = self.engine.subtitle_tracks()
        if idx < len(tracks):
            self.show_osd(f"Subtitle: {tracks[idx]}")

    def _act_flip(self, action, param):
        action.set_state(param)
        self.engine.set_flip(param.get_string())
        self.show_osd(dict((k, label) for label, k in FLIP_METHODS)[param.get_string()])

    def _act_shader(self, action, param):
        name = param.get_string()
        if not self.engine.set_shader(SHADERS.get(name)):
            self.toast(tr("Pixel shaders need OpenGL, which is not available here"))
            return
        action.set_state(param)
        self.shader_name = name
        self.show_osd(f"Shader: {'off' if name == 'none' else name}")

    # ================================================================ input

    def _install_input(self):
        # Any click in a pane, and moving the focus there, makes it the active player.
        chosen = Gtk.GestureClick(button=0, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        chosen.connect("pressed", self._activated)
        self.add_controller(chosen)
        focused = Gtk.EventControllerFocus()
        focused.connect("enter", self._activated)
        self.add_controller(focused)

        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self._on_video_click)
        self.overlay.add_controller(click)

        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self.overlay.add_controller(scroll)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_window_leave)
        self.add_controller(motion)

        ctl_motion = Gtk.EventControllerMotion()
        ctl_motion.connect("enter", self._on_controls_enter)
        ctl_motion.connect("leave", self._on_controls_leave)
        self.controls.add_controller(ctl_motion)

        drop = Gtk.DropTarget(actions=Gdk.DragAction.COPY)
        drop.set_gtypes([Gdk.FileList, str])
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

        self.context_menu = Gtk.PopoverMenu.new_from_model(self.main_menu)
        self.context_menu.set_has_arrow(False)
        self.context_menu.set_halign(Gtk.Align.START)
        self.context_menu.set_parent(self.overlay)


    def _on_key(self, ctrl, keyval, keycode, state):
        if self.get_visible_dialog() is not None:
            return False
        focus = self.get_focus()
        if isinstance(focus, (Gtk.Text, Gtk.Entry, Gtk.TextView)):
            return False
        mods = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.ALT_MASK)
        ctrl_on = bool(mods & Gdk.ModifierType.CONTROL_MASK)
        shift_on = bool(mods & Gdk.ModifierType.SHIFT_MASK)
        alt_on = bool(mods & Gdk.ModifierType.ALT_MASK)
        name = (Gdk.keyval_name(Gdk.keyval_to_lower(keyval)) or "").lower()
        s = self.settings
        e = self.engine

        if alt_on and not ctrl_on:
            table = {"h": self._toggle_subs, "l": lambda: self._cycle("sub"), "a": lambda: self._cycle("audio"),
                     "up": lambda: self.move_subtitle(-0.03), "down": lambda: self.move_subtitle(0.03)}
        elif ctrl_on and not alt_on:
            table = {
                "left": lambda: self.seek_by(-s["seek_long"]), "right": lambda: self.seek_by(s["seek_long"]),
                "page_up": lambda: self.step_chapter(-1), "page_down": lambda: self.step_chapter(1),
                "equal": lambda: self.shift_audio(0.05), "plus": lambda: self.shift_audio(0.05),
                "kp_add": lambda: self.shift_audio(0.05), "minus": lambda: self.shift_audio(-0.05),
                "kp_subtract": lambda: self.shift_audio(-0.05),
            }
        elif shift_on and not alt_on:
            table = {"left": lambda: self.seek_by(-60), "right": lambda: self.seek_by(60),
                     "less": lambda: self.shift_subs(-0.5), "greater": lambda: self.shift_subs(0.5)}
        else:
            table = {
                "space": e.toggle, "return": self.toggle_fullscreen, "kp_enter": self.toggle_fullscreen,
                "escape": self._leave_fullscreen, "f6": self._toggle_playlist,
                "left": lambda: self.seek_by(-s["seek_short"]), "right": lambda: self.seek_by(s["seek_short"]),
                "up": lambda: self.change_volume(0.05), "down": lambda: self.change_volume(-0.05),
                "m": self.toggle_mute, "home": lambda: e.seek(0),
                "page_up": lambda: self.step_playlist(-1), "page_down": lambda: self.step_playlist(1),
                "f": lambda: e.frame_step(True), "d": lambda: e.frame_step(False),
                "c": lambda: self.set_speed(e.rate + 0.1), "x": lambda: self.set_speed(e.rate - 0.1),
                "z": lambda: self.set_speed(1.0),
                "bracketleft": lambda: self.set_ab(0), "bracketright": lambda: self.set_ab(1),
                "backslash": self.clear_ab,
                "comma": lambda: self.shift_subs(-0.5), "period": lambda: self.shift_subs(0.5),
                "slash": lambda: self.shift_subs(None),
                "q": self.reset_color,
                "w": lambda: self.nudge_color("brightness", -1), "e": lambda: self.nudge_color("brightness", 1),
                "r": lambda: self.nudge_color("contrast", -1), "t": lambda: self.nudge_color("contrast", 1),
                "y": lambda: self.nudge_color("saturation", -1), "u": lambda: self.nudge_color("saturation", 1),
                "i": lambda: self.nudge_color("hue", -1), "o": lambda: self.nudge_color("hue", 1),
                "tab": self.show_status, "f11": self._toggle_fullscreen_all,
                "audioplay": e.toggle, "audiopause": e.pause, "audiostop": self.stop,
                "audionext": lambda: self.step_playlist(1), "audioprev": lambda: self.step_playlist(-1),
            }
        fn = table.get(name)
        if fn is None:
            return False
        fn()
        return True

    def _on_video_click(self, gesture, n_press, x, y):
        button = gesture.get_current_button()
        if button == 3:
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
            self.context_menu.set_pointing_to(rect)
            self.context_menu.popup()
        elif button == 2:
            self.engine.toggle()
        elif button == 1:
            if n_press == 2:
                if self._click_timeout:
                    GLib.source_remove(self._click_timeout)
                    self._click_timeout = 0
                self.toggle_fullscreen()
            elif n_press == 1 and self.engine.uri:
                def single():
                    self._click_timeout = 0
                    self.engine.toggle()
                    return False
                if self._click_timeout:
                    GLib.source_remove(self._click_timeout)
                self._click_timeout = GLib.timeout_add(260, single)
            elif n_press == 1:
                self.open_files_dialog()

    def _on_scroll(self, ctrl, dx, dy):
        self.change_volume(-0.05 if dy > 0 else 0.05)
        return True

    def _overlay_controls_active(self):
        """True in windowed video playback when floating/auto-hide controls are enabled."""
        return (not self.is_fullscreen()
                and self.settings["auto_hide_controls"]
                and self.stack.get_visible_child_name() == "video")

    def _bottom_overlays_video(self):
        return self.is_fullscreen() or self._overlay_controls_active()

    def _cancel_autohide(self):
        if self._hide_timeout:
            GLib.source_remove(self._hide_timeout)
            self._hide_timeout = 0

    def _schedule_autohide(self, delay=2500):
        self._cancel_autohide()
        if self._bottom_overlays_video() and self.engine.playing:
            self._hide_timeout = GLib.timeout_add(delay, self._autohide)

    def _on_controls_enter(self, *_args):
        self._controls_hovered = True

    def _on_controls_leave(self, *_args):
        self._controls_hovered = False
        self._schedule_autohide()

    def _on_window_leave(self, *_args):
        self._controls_hovered = False
        if self._overlay_controls_active() and self.engine.playing:
            self._schedule_autohide(800)

    def _on_motion(self, ctrl, x, y):
        if getattr(self, "_last_motion", None) == (int(x), int(y)):
            return
        self._last_motion = (int(x), int(y))
        if not self._bottom_overlays_video():
            return
        if self.is_fullscreen():
            self.view.set_reveal_top_bars(True)
            self.set_cursor(None)
        self.view.set_reveal_bottom_bars(True)
        self._apply_sub_pos()
        self._schedule_autohide()

    def _menu_open(self):
        """True while a menu or other popover of this window is showing."""
        stack = [self]
        while stack:
            widget = stack.pop()
            if isinstance(widget, Gtk.Popover) and widget.get_visible():
                return True
            child = widget.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()
        return False

    def _autohide(self):
        self._hide_timeout = 0
        fs = self.is_fullscreen()
        overlay = self._overlay_controls_active()
        if not (fs or overlay) or not self.engine.playing:
            return False
        if self._menu_open() or self._controls_hovered:
            # Hiding the bars would close a menu opened from them or interrupt pointer hover.
            self._hide_timeout = GLib.timeout_add(2500, self._autohide)
            return False
        if fs:
            self.view.set_reveal_top_bars(False)
            self.set_cursor(Gdk.Cursor.new_from_name("none", None))
        self.view.set_reveal_bottom_bars(False)
        self._hide_seek_preview()
        self._apply_sub_pos()
        return False

    def _on_drop(self, target, value, x, y):
        if isinstance(value, Gdk.FileList):
            uris = [f.get_uri() for f in value.get_files()]
        else:
            uris = [to_uri(line) for line in str(value).splitlines() if line.strip()]
        if not uris:
            return False
        subs = [u for u in uris if ext_of(u) in ("srt", "ass", "ssa", "vtt", "sub", "smi")]
        if subs and len(subs) == len(uris) and self.engine.uri:
            self.attach_subtitle(subs[0])
        else:
            self.open_uris(uris)
        return True

    # ============================================================== opening

    def open_files_dialog(self, append=False):
        filters, default = media_filter()
        fd = Gtk.FileDialog(title=tr("Add to playlist") if append else tr("Open media"), filters=filters,
                            default_filter=default)
        fd.set_initial_folder(Gio.File.new_for_path(self.settings["last_dir"]))

        def done(d, res):
            try:
                files = d.open_multiple_finish(res)
            except GLib.Error:
                return
            uris = [files.get_item(i).get_uri() for i in range(files.get_n_items())]
            if uris:
                parent = Gio.File.new_for_uri(uris[0]).get_parent()
                if parent and parent.get_path():
                    self.settings["last_dir"] = parent.get_path()
                self.open_uris(uris, append=append, expand_folder=len(uris) == 1 and not append)

        fd.open_multiple(self.host, None, done)

    def open_folder_dialog(self, append=False):
        fd = Gtk.FileDialog(title=tr("Open folder"))
        fd.set_initial_folder(Gio.File.new_for_path(self.settings["last_dir"]))

        def done(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            self.settings["last_dir"] = folder.get_path() or self.settings["last_dir"]
            self.open_uris([folder.get_uri()], append=append, expand_folder=False)

        fd.select_folder(self.host, None, done)

    def play_clipboard(self):
        def got(cb, res):
            try:
                text = cb.read_text_finish(res)
            except GLib.Error:
                text = None
            if text and text.strip():
                self.open_uris([to_uri(text.strip().splitlines()[0])])
            else:
                self.toast(tr("Clipboard has no path or URL"))

        self.get_clipboard().read_text_async(None, got)

    def open_typed(self, text):
        """Open what was typed in Open URL: a path, a URL, or "ytsearch:query"."""
        query = youtube.search_query(text)
        if query is not None:
            self.search_youtube(query)
        else:
            self.open_uris([to_uri(text)])

    def search_youtube(self, query=""):
        if not youtube.have_ytdlp():
            self.ytdlp_missing(lambda: self.search_youtube(query))
            return
        self._search_dialog = SearchDialog(self, query).present()

    def open_uris(self, uris, append=False, expand_folder=True, titles=None, start_index=0):
        uris = expand(uris)
        if not uris:
            self.toast(tr("No playable media found"))
            return
        if append:
            first = self.playlist.add(uris, titles)
            self._refresh_playlist()
            if self.playlist.index < 0:
                self.play_index(first)
            return
        self._save_resume()
        self.playlist.clear()
        start_uri = uris[min(max(start_index, 0), len(uris) - 1)]
        path = uri_to_path(start_uri)
        if (expand_folder and len(uris) == 1 and path is not None and self.settings["auto_add_folder"]
                and ext_of(path) in MEDIA_EXT):
            siblings = folder_media(path.parent)
            if start_uri in siblings:
                uris = siblings
        self.playlist.add(uris, titles)
        self._refresh_playlist()
        self.play_index([e.uri for e in self.playlist.entries].index(start_uri))

    def play_index(self, idx, start=None):
        if idx is None or not 0 <= idx < len(self.playlist):
            return
        self._save_resume()
        self.clear_ab(osd=False)
        if self._rec_start is not None:
            self._rec_start = None
            self.record_btn.remove_css_class("recording")
            self.show_osd("Recording discarded: file changed")
        self.playlist.index = idx
        entry = self.playlist.current
        self.settings.add_recent(entry.uri)
        self._refresh_recent()
        self._refresh_playlist()
        self.title_widget.set_title(entry.title)
        self.title_widget.set_subtitle(f"{idx + 1} / {len(self.playlist)}")
        self.set_title(tr('{0} - Reefora Player').format(str(entry.title)), str(entry.title))
        self.audio_title.set_label(entry.title)
        self.audio_sub.set_label("")
        self.engine.subtitle_delay = 0
        if entry.suburi is None and self.settings["auto_load_subtitles"]:
            entry.suburi = find_subtitle(entry.uri)
        if start is None:
            start = 0.0
            if self.settings["resume_playback"]:
                start = self.settings.get_resume(entry.uri) or 0.0
        self._resumed_at = start
        self._fallback_uri = None
        if self._yt_attempt and self._yt_attempt["uri"] != entry.uri:
            self._end_yt_attempt(restore=True)

        if _is_youtube(entry.uri) and not youtube.have_ytdlp():
            self._loading_index = idx
            self.engine.stop()
            self.stack.set_visible_child_name("idle")
            self.ytdlp_missing(lambda: self.play_index(idx, start))
            return
        if _needs_ytdlp(entry.uri):
            self.show_osd("Resolving link…", 30000)
            self._loading_index = idx

            def worker():
                try:
                    title, direct, audio, fallback = _resolve_ytdlp(entry.uri)
                    err = None
                except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                    title, direct, audio, fallback, err = None, entry.uri, None, None, str(exc)
                if err and _is_youtube(entry.uri):
                    youtube.keyring_missing("chrome")  # warm the cache off the main thread
                GLib.idle_add(finish, title, direct, audio, fallback, err)

            def finish(title, direct, audio, fallback, err):
                if self._loading_index != idx:
                    return False
                if err and _is_youtube(entry.uri) and (
                        youtube.is_bot_block(err)
                        or youtube.cookie_source and youtube.is_cookie_error(err)):
                    self.engine.stop()
                    self.stack.set_visible_child_name("idle")
                    self.youtube_signin_failed(idx, start, err)
                    return False
                if not err and self._yt_attempt and self._yt_attempt["uri"] == entry.uri:
                    self._end_yt_attempt(restore=False)
                if title:
                    entry.title = title
                    self.title_widget.set_title(title)
                    self.set_title(tr('{0} - Reefora Player').format(title), title)
                    self._refresh_playlist()
                if err:
                    self.toast(tr('yt-dlp: {0}').format(str(err.splitlines()[-1])))
                self._fallback_uri = fallback
                if fallback:
                    # The DASH demuxer retries a dead link for ever without an error.
                    GLib.timeout_add_seconds(MANIFEST_TIMEOUT, self._play_fallback, fallback, True)
                if audio:
                    self.engine.load(direct, audio, start, external_audio=True)
                else:
                    self.engine.load(direct, entry.suburi, start)
                return False

            threading.Thread(target=worker, daemon=True).start()
        else:
            self._loading_index = idx
            self.engine.load(entry.uri, entry.suburi, start)

    def step_playlist(self, step):
        idx = self.playlist.neighbor(step, "playlist", self.settings["shuffle"])
        if idx is not None:
            self.play_index(idx)

    def stop(self):
        self._save_resume()
        self.engine.stop()
        self.stack.set_visible_child_name("idle")
        self.pos_label.set_label("00:00")
        self.seek.set_value(0)
        self.show_osd("Stopped")

    def attach_subtitle(self, suburi):
        entry = self.playlist.current
        if entry is None:
            return
        if self.engine.external_audio:
            self.toast(tr("Subtitle files cannot be added to this online video"))
            return
        entry.suburi = suburi
        self.engine.reload(suburi)
        self.show_osd(f"Subtitle: {display_name(suburi)}")

    def load_subtitle_dialog(self, second=False):
        if not self.engine.uri:
            self.toast(tr("Open a video first"))
            return
        filters, default = subtitle_filter()
        fd = Gtk.FileDialog(title=tr("Load second subtitle") if second else tr("Load subtitle"),
                            filters=filters, default_filter=default)
        path = uri_to_path(self.engine.uri)
        if path:
            fd.set_initial_folder(Gio.File.new_for_path(str(path.parent)))

        def done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            if second:
                self.set_second_subtitle(f.get_uri())
            else:
                self.attach_subtitle(f.get_uri())

        fd.open(self.host, None, done)

    # ------------------------------------------------- speech to subtitles

    def generate_subtitles(self):
        """Subtitles > Generate subtitles (Whisper): transcribe the current file offline."""
        if self._whisper_thread is not None:
            self.toast(tr("Subtitles are already being generated"))
            return
        uri = self.engine.uri
        path = uri_to_path(uri) if uri else None
        if path is None or not path.is_file():
            self.toast(tr("Open a local video or audio file first"))
            return
        backend = whisper.find_backend()
        if backend is None:
            dialogs.whisper_missing(self)
            return
        name = self.settings["whisper_model"]
        if name not in whisper.MODELS:
            name = self.settings["whisper_model"] = "base"
        if not whisper.model_installed(name):
            # Never fetch anything unasked: the dialog shows what and how big.
            dialogs.confirm_model_download(self, name, lambda: self._download_model(name))
            return
        tracks = len(self.engine.audio_tracks())
        track = min(max(self.engine.current_audio, 0), max(tracks - 1, 0))
        out = whisper.output_path(path)
        opts = dict(model=whisper.model_path(name), language=self.settings["whisper_language"],
                    translate=self.settings["whisper_translate"], gpu=self.settings["whisper_gpu"],
                    track=track, duration=self.engine.duration(), backend=backend)
        stages = {"extract": "Extracting audio", "transcribe": f"Transcribing ({name} model)"}

        def work(progress, cancel):
            whisper.generate(uri, out, progress=lambda st, f: progress(stages[st], f), cancel=cancel, **opts)
            return out

        def finished(result):
            if self.engine.uri == uri:
                self.attach_subtitle(path_to_uri(result))
                self._set_subs_visible(True, osd=False)
                self.lookup_action("subs-visible").set_state(GLib.Variant.new_boolean(True))
            self.toast(tr('Subtitles saved as {0}').format(str(result.name)) if result.parent == path.parent
                       else tr('Subtitles saved to {0}').format(str(result)))

        self._run_whisper_task(work, finished, "Subtitle generation")

    def _download_model(self, name):
        size = whisper.fmt_size(whisper.MODELS[name][0])

        def work(progress, cancel):
            whisper.download_model(name, lambda f: progress(f"Downloading {name} model ({size})", f), cancel)

        def finished(_result):
            self.show_osd(f"Whisper {name} model ready")
            self.generate_subtitles()

        self._run_whisper_task(work, finished, "Model download")

    def _run_whisper_task(self, work, finished, what):
        """Run ``work(progress, cancel)`` in a thread, showing progress in the OSD."""
        cancel = threading.Event()
        self._whisper_cancel = cancel
        self.lookup_action("whisper-cancel").set_enabled(True)
        last = [None]

        def progress(label, fraction):
            text = f"{label}… {int(fraction * 100)}%"
            if text != last[0]:
                last[0] = text
                GLib.idle_add(lambda: self.show_osd(text, 6000) if not cancel.is_set() else None)

        def done(result, error):
            self._whisper_thread = None
            self._whisper_cancel = None
            self.lookup_action("whisper-cancel").set_enabled(False)
            if isinstance(error, whisper.Cancelled) or cancel.is_set():
                self.show_osd(f"{what} cancelled")
            elif error is not None:
                self.show_osd(f"{what} failed", 3000)
                self.toast(tr('{0} failed: {1}').format(str(what), str(error)))
            else:
                finished(result)
            return False

        def run():
            try:
                result, error = work(progress, cancel), None
            except Exception as exc:  # reported to the user, never fatal
                result, error = None, exc
            GLib.idle_add(done, result, error)

        self._whisper_thread = threading.Thread(target=run, daemon=True)
        self._whisper_thread.start()

    def cancel_whisper(self):
        if self._whisper_cancel is not None:
            self._whisper_cancel.set()
            self.show_osd("Cancelling…")

    def _clear_recent(self):
        self.settings["recent"] = []
        self._refresh_recent()

    # ============================================================ playlist UI

    def _refresh_playlist(self):
        self.listbox.remove_all()
        for i, entry in enumerate(self.playlist.entries):
            row = Gtk.Box(spacing=8, margin_start=10, margin_end=10, margin_top=5, margin_bottom=5)
            row.append(Gtk.Label(label=f"{i + 1}.", css_classes=["dim-label", "numeric"], width_chars=3, xalign=1))
            label = Gtk.Label(label=entry.title, xalign=0, hexpand=True, ellipsize=3,
                              tooltip_text=entry.uri)
            row.append(label)
            lbrow = Gtk.ListBoxRow(child=row)
            if i == self.playlist.index:
                lbrow.add_css_class("current")
            self.listbox.append(lbrow)
        self._update_playlist_count()

    def _update_playlist_count(self):
        n = len(self.playlist)
        self.playlist_count.set_label((tr('{0} item') if n == 1 else tr('{0} items')).format(n))

    def _playlist_remove_selected(self):
        row = self.listbox.get_selected_row()
        if row is None:
            return
        idx = row.get_index()
        playing = idx == self.playlist.index
        self.playlist.remove(idx)
        if playing:
            self.stop()
            self.playlist.index = -1
        self._refresh_playlist()

    def _playlist_clear(self):
        self.stop()
        self.playlist.clear()
        self._refresh_playlist()
        self.title_widget.set_title("Reefora Player")
        self.title_widget.set_subtitle("")

    def _playlist_sort(self):
        self.playlist.sort()
        self._refresh_playlist()

    def _playlist_save(self):
        if not len(self.playlist):
            return
        fd = Gtk.FileDialog(title=tr("Save playlist"), initial_name="playlist.m3u8")
        fd.set_initial_folder(Gio.File.new_for_path(self.settings["last_dir"]))

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            write_playlist_file(f.get_path(), self.playlist.entries)
            self.toast(tr('Saved {0}').format(str(f.get_basename())))

        fd.save(self.host, None, done)

    def _set_playlist_visible(self, visible):
        self.playlist_revealer.set_reveal_child(visible)
        self.settings["show_playlist"] = visible

    def _toggle_playlist(self):
        self.activate_action("win.show-playlist", None)

    # ======================================================= engine callbacks

    def _on_state(self, engine, playing):
        system.keep_awake(any(p.engine.playing for p in self.app.players))
        self.play_btn.set_icon_name("media-playback-pause-symbolic" if playing else "media-playback-start-symbolic")
        if playing and not self._inhibit_cookie:
            self._inhibit_cookie = self.app.inhibit(
                self.host, Gtk.ApplicationInhibitFlags.IDLE | Gtk.ApplicationInhibitFlags.SUSPEND, "Playing media")
        elif not playing and self._inhibit_cookie:
            self.app.uninhibit(self._inhibit_cookie)
            self._inhibit_cookie = 0
        if not playing and self._bottom_overlays_video():
            self._cancel_autohide()
            if self.is_fullscreen():
                self.view.set_reveal_top_bars(True)
                self.set_cursor(None)
            self.view.set_reveal_bottom_bars(True)
            self._apply_sub_pos()
        elif playing and self._bottom_overlays_video():
            self._schedule_autohide()
        self.app.emit_player_changed()

    def _on_loaded(self, engine):
        dur = engine.duration()
        self.seek.set_range(0, dur if dur else 1)
        self.dur_label.set_label(fmt_time(dur))
        self._show_media_page()
        self._refresh_tracks()
        self._refresh_folder_subs()
        self._apply_sub_pos()
        if self._resumed_at and self._resumed_at > 1:
            self.show_osd(f"Resumed at {fmt_time(self._resumed_at)}  (Home to restart)")
        self._resumed_at = 0
        self.app.emit_player_changed()

    def _show_media_page(self):
        if self.engine.has_video() or self.lookup_action("visualization").get_state().get_boolean():
            self.stack.set_visible_child_name("video")
        else:
            self.stack.set_visible_child_name("audio")

    def _on_tags(self, engine):
        tags = engine.tags
        title = tags.get("title")
        artist = tags.get("artist")
        if title:
            self.audio_title.set_label(title)
        sub = " — ".join(x for x in (artist, tags.get("album")) if x)
        self.audio_sub.set_label(sub)
        img = tags.get("image")
        if img:
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(img))
                self.art.set_paintable(tex)
                self.art.set_visible(True)
                self.art_icon.set_visible(False)
            except GLib.Error:
                pass
        else:
            self.art.set_visible(False)
            self.art_icon.set_visible(True)
        self.app.emit_player_changed()

    def _on_eos(self, engine):
        entry = self.playlist.current
        if entry:
            self.settings.set_resume(entry.uri, None)
        mode = self.settings["loop_mode"]
        if mode == "one":
            engine.seek(0)
            engine.play()
            return
        idx = self.playlist.neighbor(1, mode, self.settings["shuffle"])
        if idx is None:
            self.stop()
            self.show_osd("End of playlist")
        else:
            self.play_index(idx)

    UNSUPPORTED_HINTS = ("could not determine type", "missing decoder", "missing a plug-in",
                         "no decoder", "not-negotiated", "unhandled", "could not demultiplex",
                         "stream doesn't contain enough data", "no suitable plugins",
                         "invalid data", "not a valid", "unsupported")

    def _play_fallback(self, uri, only_if_stuck=False):
        """Play the single file instead of the DASH manifest, from the same spot."""
        if uri != self._fallback_uri or (only_if_stuck and self.engine.loaded):
            return False  # another entry plays by now, or the manifest works
        self._fallback_uri = None
        if self.engine.uri:  # not stopped by the user meanwhile
            entry = self.playlist.current
            start = self.seek.get_value() if self.engine.loaded else self._resumed_at
            self.engine.load(uri, entry.suburi if entry else None, start)
        return False

    def _on_error(self, engine, message):
        entry = self.playlist.current
        if self._fallback_uri:
            GLib.idle_add(self._play_fallback, self._fallback_uri)
            return
        name = entry.title if entry else ""
        low = (message or "").lower()
        local = bool(entry and uri_to_path(entry.uri))
        # A demuxer fed a damaged local file often stops with only GStreamer's
        # generic flow error; on a stream that error can mean other things.
        if any(h in low for h in self.UNSUPPORTED_HINTS) or \
                (local and "internal data stream error" in low) or \
                (local and ext_of(entry.uri) not in MEDIA_EXT | PLAYLIST_EXT):
            self.show_osd(f"Unsupported file{': ' + name if name else ''}", 4000)
            self.toast(tr('Unsupported file: {0}').format(str(name)) if name else tr("Unsupported file"))
            self.stack.set_visible_child_name("idle")
        else:
            self.toast(message)
            self.show_osd(message, 4000)
        if len(self.playlist) > 1 and self.playlist.index < len(self.playlist) - 1:
            GLib.timeout_add(1500, lambda: self.step_playlist(1) and False)

    def _on_buffering(self, engine, pct):
        if pct < 100:
            self.show_osd(f"Buffering {pct}%", 1500)

    # ================================================================ timer

    def _tick(self):
        if self._closed:
            return False
        e = self.engine
        if e.uri:
            pos = e.position()
            dur = e.duration()
            if dur:
                lo, hi = self.seek.get_adjustment().get_lower(), self.seek.get_adjustment().get_upper()
                if abs(hi - dur) > 0.5:
                    self.seek.set_range(0, dur)
                    self.dur_label.set_label(fmt_time(dur))
            if pos is not None and time.monotonic() > self._user_seek_until:
                self.seek.set_value(pos)
                self.pos_label.set_label(fmt_time(pos))
            a, b = self.ab
            if a is not None and b is not None and pos is not None and pos >= b and e.playing:
                e.seek(a)
            if time.monotonic() - self._last_resume_save > 15:
                self._last_resume_save = time.monotonic()
                self._save_resume(write=True)
        return True

    def _on_seek_drag(self, scale, scroll, value):
        if not self.engine.uri:
            return True
        self._user_seek_until = time.monotonic() + 0.4
        self.pos_label.set_label(fmt_time(value))
        self.engine.seek(value)
        return False

    # ============================================================ operations

    def seek_by(self, delta):
        if not self.engine.uri:
            return
        self.engine.seek_relative(delta)
        pos = self.engine.position() or 0
        sign = "+" if delta > 0 else "−"
        self.show_osd(f"{sign}{abs(delta)} s   {fmt_time(pos)} / {fmt_time(self.engine.duration())}")

    def set_speed(self, rate):
        rate = round(max(0.1, min(rate, 8.0)), 2)
        rate = self.engine.set_rate(rate)
        self.lookup_action("speed").set_state(GLib.Variant.new_double(rate))
        self.speed_label.set_label(f"{rate:g}×")
        self.show_osd(f"Speed {rate:g}×")
        self._update_info()

    def change_volume(self, delta):
        self.engine.volume = round(self.engine.volume + delta, 2)
        if self.engine.mute and delta > 0:
            self.engine.mute = False
        self._update_volume_ui()
        self.show_osd(f"Volume {round(self.engine.volume * 100)}%")

    def toggle_mute(self):
        self.engine.mute = not self.engine.mute
        self._update_volume_ui()
        self.show_osd("Mute on" if self.engine.mute else "Mute off")

    def _on_volume_scale(self, scale):
        v = scale.get_value() / 100
        if abs(v - self.engine.volume) > 0.004:
            self.engine.volume = v
            self._update_volume_ui()

    def _update_volume_ui(self):
        v = self.engine.volume
        muted = self.engine.mute
        if abs(self.volume.get_value() - v * 100) > 0.4:
            self.volume.set_value(v * 100)
        self.vol_label.set_label(f"{round(v * 100)}%")
        if muted or v == 0:
            icon = "audio-volume-muted-symbolic"
        elif v < 0.34:
            icon = "audio-volume-low-symbolic"
        elif v < 0.67:
            icon = "audio-volume-medium-symbolic"
        else:
            icon = "audio-volume-high-symbolic"
        self.mute_btn.set_icon_name(icon)
        self.settings["volume"] = v
        self.settings["muted"] = muted
        self.app.emit_player_changed()

    def set_ab(self, which):
        pos = self.engine.position()
        if pos is None:
            return
        self.ab[which] = pos
        a, b = self.ab
        if a is not None and b is not None and b <= a:
            self.ab = [b, a] if which == 0 else [a, None]
        self.show_osd(f"A-B repeat: A={fmt_time(self.ab[0])}  B={fmt_time(self.ab[1])}")
        self._update_marks()
        self._update_info()

    def clear_ab(self, osd=True):
        self.ab = [None, None]
        self._update_marks()
        self._update_info()
        if osd:
            self.show_osd("A-B repeat cleared")

    def _update_marks(self):
        self.seek.clear_marks()
        for start, _title in self.engine.chapters:
            if start > 0:
                self.seek.add_mark(start, Gtk.PositionType.TOP, None)
        for label, val in zip("AB", self.ab):
            if val is not None:
                self.seek.add_mark(val, Gtk.PositionType.BOTTOM, label)

    def _update_info(self):
        bits = []
        if abs(self.engine.rate - 1.0) > 0.001:
            bits.append(f"{self.engine.rate:g}×")
        if self.ab[0] is not None:
            bits.append("A-B" if self.ab[1] is not None else "A-")
        if self.shader_name != "none":
            bits.append(self.shader_name)
        if self._rec_start is not None:
            bits.insert(0, f"● REC from {fmt_time(self._rec_start)}")
        self.info_label.set_label("   ".join(bits))

    # --------------------------------------------------------- repeat

    REPEAT_ORDER = ["none", "one", "playlist"]
    REPEAT_UI = {
        "none": ("media-playlist-consecutive-symbolic", "Play once"),
        "one": ("media-playlist-repeat-song-symbolic", "Repeat this file"),
        "playlist": ("media-playlist-repeat-symbolic", "Repeat playlist"),
    }

    # ------------------------------------------------- YouTube sign-in

    def youtube_signin_failed(self, idx, start, err):
        """YouTube wants a sign-in: ask once, then try each browser in turn and replay."""
        uri = self.playlist.entries[idx].uri
        source = youtube.cookie_source
        browsers = youtube.detect_browsers()
        if not source:
            if not browsers:
                self.youtube_blocked("none")
                return
            self.show_osd("YouTube: sign-in needed", 6000)
            if self.get_visible_dialog() is None:
                # Without secretstorage, offer browsers that don't need the keyring first.
                order = youtube.fallback_order("", browsers, not youtube.keyring_missing("chrome"))
                labels = dict((spec, label) for label, spec in browsers)
                dialogs.youtube_consent(
                    self, [(labels[spec], spec) for spec in order],
                    offer_ytdlp=not self.settings["ytdlp_managed"],
                    on_allow=lambda spec, get_ytdlp: self._youtube_allowed(idx, start, spec, get_ytdlp))
            return
        if source.startswith("file:"):
            self.youtube_blocked("file")
            return
        attempt = self._yt_attempt
        if attempt is None or attempt["uri"] != uri:
            keyring_ok = not youtube.keyring_missing("chrome")
            attempt = self._yt_attempt = {
                "uri": uri, "original": source, "tried": [source],
                "queue": youtube.fallback_order(source, browsers, keyring_ok)[1:]}
        if attempt["queue"]:
            spec = attempt["queue"].pop(0)
            attempt["tried"].append(spec)
            youtube.cookie_source = spec
            self.show_osd(f"Trying {youtube.browser_label(spec, browsers)}\u2026", 30000)
            self.play_index(idx, start)
            return
        tried = attempt["tried"]
        self._end_yt_attempt(restore=True)
        self.youtube_blocked("keyring" if any(youtube.needs_keyring(t) for t in tried)
                             and youtube.keyring_missing("chrome") else "tried")

    def _youtube_allowed(self, idx, start, spec, get_ytdlp):
        self.settings["youtube_cookies"] = spec
        youtube.cookie_source = spec
        self.settings.save()
        self._yt_attempt = None
        if 0 <= idx < len(self.playlist):
            uri = self.playlist.entries[idx].uri
            keyring_ok = not youtube.keyring_missing("chrome")
            self._yt_attempt = {"uri": uri, "original": spec, "tried": [spec],
                                "queue": youtube.fallback_order(
                                    spec, youtube.detect_browsers(), keyring_ok)[1:]}
        replay = lambda *_a: self.play_index(idx, start) if 0 <= idx < len(self.playlist) else None
        if get_ytdlp:
            self.get_ytdlp(replay)
        else:
            replay()

    def _end_yt_attempt(self, restore):
        """Finish a browser fallback: keep the browser that worked, or go back to the chosen one."""
        attempt, self._yt_attempt = self._yt_attempt, None
        if attempt is None:
            return
        if restore:
            youtube.cookie_source = attempt["original"]
        elif youtube.cookie_source != self.settings["youtube_cookies"]:
            self.settings["youtube_cookies"] = youtube.cookie_source
            self.settings.save()
            self.show_osd(f"Signed in with {youtube.browser_label(youtube.cookie_source)}", 3000)

    def youtube_blocked(self, why):
        """Explain that YouTube still wants a sign-in and nothing more can be tried automatically."""
        signin = ("Open YouTube in Firefox, Chrome, Brave, Edge, Chromium, Vivaldi or Opera, "
                  "sign in, then play the video again. Or wait a few hours: the limit is lifted "
                  "by itself.")
        body = {
            "none": "YouTube is limiting this connection and wants a signed-in session, "
                    "but no supported browser was found on this computer. " + signin,
            "file": "YouTube still asks to confirm you\u2019re not a bot with the chosen cookies.txt "
                    "file. Export a fresh one while signed in, choose a browser in Preferences "
                    "\u203a YouTube, or wait a few hours.",
            "tried": "None of the browsers on this computer has a YouTube sign-in that YouTube "
                     "accepts right now. " + signin,
            "keyring": "None of the browsers on this computer has a YouTube sign-in that worked. "
                       + youtube.SECRETSTORAGE_HINT + ". " + signin,
        }[why]
        self.show_osd("YouTube: sign-in needed", 6000)
        if self.get_visible_dialog() is not None:
            return
        dlg = Adw.AlertDialog(heading=tr("YouTube still wants a sign-in"), body=body)
        dlg.add_response("prefs", tr("Preferences"))
        dlg.add_response("close", tr("Close"))
        dlg.set_default_response("close")
        dlg.set_close_response("close")
        dlg.connect("response", lambda _d, r: dialogs.PreferencesDialog(self).present()
                    if r == "prefs" else None)
        dlg.present(self)

    # -------------------------------------------------- managed yt-dlp

    def ytdlp_missing(self, then):
        """No yt-dlp at all: offer Reefora Player's own copy (asked once, then a toast)."""
        if not self.settings["ytdlp_offered"]:
            self.settings["ytdlp_offered"] = True
            self.get_ytdlp(lambda ok: then() if ok else None,
                           reason="Playing and searching YouTube needs yt-dlp, which is not "
                                  "installed. ")
            return
        toast = Adw.Toast(title=tr("YouTube needs yt-dlp"), timeout=8, button_label=tr("Get yt-dlp"))
        toast.connect("button-clicked", lambda _t: self.get_ytdlp(
            lambda ok: then() if ok else None, reason="Playing and searching YouTube needs yt-dlp. "))
        self.toasts.add_toast(toast)

    def get_ytdlp(self, on_done=None, reason=""):
        """Download Reefora Player's own yt-dlp; asks first unless the caller already asked."""
        on_done = on_done or (lambda _ok: None)
        if reason:
            dialogs.confirm_ytdlp_download(self, reason, lambda: self._download_ytdlp(on_done),
                                           lambda: on_done(False))
        else:
            self._download_ytdlp(on_done)

    def _download_ytdlp(self, on_done, quiet=False):
        if self._ytdlp_job is not None:
            self._ytdlp_job.append(on_done)
            return
        self._ytdlp_job = [on_done]
        if not quiet:
            self.show_osd("Downloading yt-dlp\u2026", 30000)

        def progress(frac):
            if not quiet:
                GLib.idle_add(lambda: self.show_osd(f"Downloading yt-dlp {frac:.0%}", 30000) and False)

        def worker():
            try:
                tag, updated = youtube.update_managed(progress)
                err = None
            except (OSError, RuntimeError, ValueError) as exc:
                tag, updated, err = None, False, str(exc)
            GLib.idle_add(done, tag, updated, err)

        def done(tag, updated, err):
            callbacks, self._ytdlp_job = self._ytdlp_job, None
            if err:
                if not quiet:
                    self.show_osd("yt-dlp download failed", 3000)
                    self.toast(tr('Could not get yt-dlp: {0}').format(str(err)))
            else:
                self.settings["ytdlp_managed"] = True
                self.settings["ytdlp_last_check"] = time.time()
                self.settings.save()
                youtube.managed_enabled = True
                if not quiet or updated:
                    self.show_osd(f"yt-dlp {tag} {'installed' if updated else 'is up to date'}", 3000)
            for cb in callbacks:
                cb(err is None)
            return False

        threading.Thread(target=worker, daemon=True).start()

    def _ytdlp_maintenance(self):
        """Weekly update of the managed yt-dlp while "Keep yt-dlp up to date" is on."""
        if self._closed:
            return False
        if self is self.app.players[0] and self.settings["ytdlp_managed"] and youtube.update_due(self.settings["ytdlp_last_check"]):
            self._download_ytdlp(lambda _ok: None, quiet=True)
        GLib.timeout_add_seconds(6 * 3600, self._ytdlp_maintenance)
        return False

    # -------------------------------------------------- saved playlists

    def show_library(self):
        from .library_dialog import LibraryDialog
        LibraryDialog(self).present()

    def queue_items(self):
        return [make_item(e.uri, e.title) for e in self.playlist.entries]

    def play_saved(self, pl, start=0):
        uris = [i["uri"] for i in pl.items]
        titles = {i["uri"]: i["title"] for i in pl.items}
        self.open_uris(uris, expand_folder=False, titles=titles, start_index=start)
        self.show_osd(f"Playlist: {pl.name}")

    def save_queue_to_library(self):
        items = self.queue_items()
        if not items:
            self.toast(tr("The play queue is empty"))
            return
        from .library_dialog import choose_playlist

        def done(pl, _created):
            added = self.library.add_items(pl.id, items)
            self.toast((tr('Saved {0} item to “{1}”') if added == 1 else tr('Saved {0} items to “{1}”')).format(added, pl.name))

        choose_playlist(self, self.library, "My playlist", done,
                        heading=tr("Save queue to a playlist"), body=tr('{0} items').format(str(len(items))))

    def cycle_repeat(self):
        order = self.REPEAT_ORDER
        nxt = order[(order.index(self.settings["loop_mode"]) + 1) % len(order)]
        self.activate_action("win.loop", GLib.Variant.new_string(nxt))

    def _update_repeat_ui(self):
        mode = self.settings["loop_mode"]
        icon, label = self.REPEAT_UI[mode]
        self.repeat_btn.set_icon_name(icon)
        self.repeat_btn.set_tooltip_text(tr('{0} (Ctrl+L to change)').format(tr(label)))
        if mode == "none":
            self.repeat_btn.remove_css_class("active-toggle")
        else:
            self.repeat_btn.add_css_class("active-toggle")

    # ------------------------------------------------- picture in picture

    def toggle_pip(self):
        if self.pip is not None:
            self.leave_pip()
            return
        if not self.engine.uri or not self.engine.has_video():
            self.toast(tr("Picture in picture needs a playing video"))
            return
        from .pip import PipWindow
        if self.is_fullscreen():
            self.unfullscreen()
        host = self.host
        self.pip = PipWindow(self)
        self.pip.present()
        self.set_visible(False)
        if len(host.views) == 1:
            host.set_visible(False)
        else:
            host.sync()
        if system.WINDOWS:
            # GTK cannot do it; the window has no title in Windows until it is on screen.
            GLib.timeout_add(150, lambda pip=self.pip: system.keep_above(pip.get_title()) and False)
        elif not self.settings["pip_hint_shown"]:
            self.settings["pip_hint_shown"] = True
            self.pip.show_hint("Tip: press Alt+Space and choose \u201cAlways on Top\u201d to keep this above other windows")

    def leave_pip(self, from_close=False):
        pip, self.pip = self.pip, None
        if pip is None:
            return
        pip.dispose_handlers()
        if not from_close:
            pip.destroy()
        self.set_visible(True)
        self.host.set_visible(True)
        self.host.sync()
        self.present()

    # ------------------------------------------------------ recording

    def toggle_record(self):
        if not self.engine.uri:
            self.toast(tr("Nothing is playing"))
            return
        pos = self.engine.position()
        if pos is None:
            return
        if self._rec_start is None:
            self._rec_start = pos
            self.record_btn.add_css_class("recording")
            self.show_osd(f"● Recording from {fmt_time(pos)} — press Ctrl+R again to stop")
        else:
            start, self._rec_start = self._rec_start, None
            self.record_btn.remove_css_class("recording")
            end = pos
            if end - start < 0.3:
                self.toast(tr("Recording too short; play further before stopping"))
            else:
                self.show_osd(f"Recorded {fmt_time(start)} – {fmt_time(end)}")
                self.ask_export(start, end)
        self._update_info()

    def export_ab(self):
        a, b = self.ab
        if a is None or b is None:
            self.toast(tr("Set A ([) and B (]) first, or use Record (Ctrl+R)"))
            return
        self.ask_export(a, b)

    def ask_export(self, start, end):
        entry = self.playlist.current
        if entry is None:
            return
        web = _needs_ytdlp(entry.uri)
        if web and not youtube.have_ytdlp():
            self.toast(tr("Saving web video needs yt-dlp"))
            return
        if not export.available():
            self.toast(tr("Saving clips needs ffmpeg: sudo apt install ffmpeg"))
            return
        if self._export is not None:
            self.toast(tr("A clip is already being saved"))
            return
        dlg = Adw.AlertDialog(heading=tr("Save portion"),
                              body=f"{fmt_time(start)} → {fmt_time(end)}  ({end - start:.1f} s)")
        fast = Gtk.CheckButton(label=tr("Fast: copy streams, lossless (cuts at nearest keyframe)"), active=True)
        precise = Gtk.CheckButton(label=tr("Precise: exact frames, re-encode to MP4"), group=fast)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(fast)
        box.append(precise)
        dlg.set_extra_child(box)
        dlg.add_response("cancel", tr("Cancel"))
        dlg.add_response("save", tr("Choose file…"))
        dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("save")
        dlg.set_close_response("cancel")

        def on_response(_d, response):
            if response == "save":
                self._pick_export_file(entry, start, end, precise.get_active(), web)

        dlg.connect("response", on_response)
        dlg.present(self)

    def _pick_export_file(self, entry, start, end, precise, web):
        name = export.default_name(entry.title, start, end, precise, entry.uri,
                                   self.engine.has_video())
        if web and not precise:
            name = name.rsplit(".", 1)[0] + ".mkv"
        fd = Gtk.FileDialog(title=tr("Save portion as"), initial_name=name)
        folder = uri_to_path(entry.uri)
        start_dir = folder.parent if folder else Path(self.settings["screenshot_dir"]).expanduser().parent
        if start_dir.is_dir():
            fd.set_initial_folder(Gio.File.new_for_path(str(start_dir)))

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            self._run_export(entry, start, end, precise, web, Path(f.get_path()))

        fd.save(self.host, None, done)

    def _run_export(self, entry, start, end, precise, web, out):
        cmd = export.build_command(entry.uri, start, end, out, precise, web_page=web)
        self._start_export(cmd, end - start, out, "Saving clip")

    def _start_export(self, cmd, duration, out, label):
        """Run an ffmpeg / yt-dlp save with progress in the info label.

        With no known duration (a live stream) it records until Playback ›
        Cancel saving, and the part recorded so far is kept.
        """
        live = not duration
        self.lookup_action("export-cancel").set_enabled(True)
        self.show_osd(f"{label}: {out.name}" + ("  (Playback › Cancel saving to stop)" if live else "…"), 4000)

        def progress(frac):
            self.info_label.set_label(f"● {label}" if live else f"{label} {round(frac * 100)}%")
            return False

        def done(error):
            self._export = None
            self.lookup_action("export-cancel").set_enabled(False)
            self._update_info()
            if error == "cancelled" and not (live and out.exists() and out.stat().st_size > 0):
                out.unlink(missing_ok=True)
                self.toast(tr("Saving cancelled"))
            elif error and error != "cancelled":
                self.toast(tr('Could not save: {0}').format(str(error)))
            else:
                toast = Adw.Toast(title=GLib.markup_escape_text(f"Saved {out.name}"), timeout=6,
                                  button_label=tr("Show"))
                toast.connect("button-clicked", lambda _t: Gtk.FileLauncher.new(
                    Gio.File.new_for_path(str(out))).open_containing_folder(self.host, None, None))
                self.toasts.add_toast(toast)
            return False

        self._export = export.Export(cmd, duration or 1, progress, done)
        if live:
            progress(0)

    def save_video(self):
        """Download the whole video, or record a live stream until cancelled."""
        entry = self.playlist.current
        if entry is None or not self.engine.uri:
            self.toast(tr("Nothing is playing"))
            return
        if uri_to_path(entry.uri) is not None:
            self.toast(tr("This video is already a file on this computer"))
            return
        if self._export is not None:
            self.toast(tr("A save is already running (Playback › Cancel saving)"))
            return
        web = _needs_ytdlp(entry.uri)
        if not web and not export.available():
            self.toast(tr("Saving streams needs ffmpeg: sudo apt install ffmpeg"))
            return
        stem = re.sub(r'[\\/:*?"<>|]+', "_", entry.title).strip() or "video"
        name = f"{stem}.mkv"
        fd = Gtk.FileDialog(title=tr("Save video as"), initial_name=name)
        videos = Path(GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS) or Path.home())
        if videos.is_dir():
            fd.set_initial_folder(Gio.File.new_for_path(str(videos)))

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            out = Path(f.get_path())
            source = entry.uri if web else self.engine.uri
            cmd = export.build_download(source, out, web_page=web)
            live = self.engine.duration() is None
            self._start_export(cmd, self.engine.duration() or 0, out,
                               "Recording stream" if live and not web else "Saving video")

        fd.save(self.host, None, done)

    def cancel_export(self):
        if self._export is not None:
            self._export.cancel()

    def step_chapter(self, step):
        chapters = self.engine.chapters
        pos = self.engine.position()
        if not chapters or pos is None:
            self.step_playlist(step)
            return
        if step > 0:
            nxt = [c for c in chapters if c[0] > pos + 1]
        else:
            nxt = [c for c in chapters if c[0] < pos - 3][-1:]
        if nxt:
            start, title = nxt[0]
            self.engine.seek(start)
            self.show_osd(title)
        elif step < 0:
            self.engine.seek(0)

    def _cycle(self, kind):
        if kind == "audio":
            n = len(self.engine.audio_tracks())
            if n > 1:
                self.activate_action("win.audio-track", GLib.Variant.new_int32((self.engine.current_audio + 1) % n))
        else:
            n = len(self.engine.subtitle_tracks())
            if n == 0:
                self.show_osd("No subtitles")
                return
            cur = self.engine.current_subtitle if self.engine.subtitles_visible else -1
            nxt = cur + 1 if cur + 1 < n else -1
            self.activate_action("win.sub-track", GLib.Variant.new_int32(nxt))
            if nxt < 0:
                self.show_osd("Subtitles off")

    def _toggle_subs(self):
        visible = not self.engine.subtitles_visible
        self.lookup_action("subs-visible").set_state(GLib.Variant.new_boolean(visible))
        self._set_subs_visible(visible)

    def _set_subs_visible(self, visible, osd=True):
        self.engine.subtitles_visible = visible
        if osd:
            self.show_osd("Subtitles shown" if visible else "Subtitles hidden")

    def shift_subs(self, delta):
        self.engine.subtitle_delay = 0 if delta is None else self.engine.subtitle_delay + delta
        self.show_osd(f"Subtitle delay {self.engine.subtitle_delay:+.1f} s")

    def shift_audio(self, delta):
        self.engine.audio_delay = 0 if delta is None else self.engine.audio_delay + delta
        self.show_osd(f"Audio delay {self.engine.audio_delay * 1000:+.0f} ms")

    def _set_shuffle(self, on):
        self.settings["shuffle"] = on
        self.show_osd("Shuffle on" if on else "Shuffle off")

    def _set_visualization(self, on):
        self.engine.set_visualization(on)
        if self.engine.uri and not self.engine.has_video() or on is False:
            self.engine.reload(self.playlist.current.suburi if self.playlist.current else None)
        self.show_osd("Visualization on" if on else "Visualization off")

    # ------------------------------------------------------------- video

    def _set_aspect(self, mode):
        self.aspect = mode
        act = self.lookup_action("aspect")
        if act:
            act.set_state(GLib.Variant.new_string(mode))
        parent = self.picture.get_parent()
        if parent is self.aspect_frame:
            self.aspect_frame.set_child(None)
        elif parent is not None:
            parent.remove(self.picture)
        if self.aspect_frame.get_parent() is not None:
            self.video_holder.remove(self.aspect_frame)
        if ":" in mode:
            w, h = mode.split(":")
            self.aspect_frame.set_ratio(float(w) / float(h))
            self.picture.set_content_fit(Gtk.ContentFit.FILL)
            self.aspect_frame.set_child(self.picture)
            self.video_holder.append(self.aspect_frame)
        else:
            fit = {"default": Gtk.ContentFit.CONTAIN, "stretch": Gtk.ContentFit.FILL,
                   "crop": Gtk.ContentFit.COVER}[mode]
            self.picture.set_content_fit(fit)
            self.video_holder.append(self.picture)
        if self.engine.uri:
            self.show_osd(f"Aspect: {dict(ASPECTS)[mode]}")

    def apply_color(self, osd=True, key=None):
        self.engine.set_color(**self.color)
        if osd and key:
            self.show_osd(f"{key.capitalize()} {self.color[key]:+.2f}")

    def nudge_color(self, key, direction):
        lo, hi = COLOR_RANGE[key]
        self.color[key] = round(min(max(self.color[key] + direction * COLOR_STEP[key], lo), hi), 3)
        self.apply_color(key=key)

    def reset_color(self):
        self.color = dict(COLOR_DEFAULT)
        self.apply_color(osd=False)
        if self._color_dialog:
            self._color_dialog.reset()
        self.show_osd("Colors reset")

    def show_colors(self):
        self._color_dialog = dialogs.ColorDialog(self)
        self._color_dialog.present()

    def show_equalizer(self):
        self._eq_dialog = dialogs.EqualizerDialog(self)
        self._eq_dialog.present()

    def show_media_info(self):
        uri = self.engine.uri
        if not uri:
            self.toast(tr("Nothing is playing"))
            return
        discover(uri, lambda text: dialogs.show_media_info(self, text) and False)

    def screenshot(self):
        paintable = self.engine.paintable
        w, h = paintable.get_intrinsic_width(), paintable.get_intrinsic_height()
        if not self.engine.uri or w <= 0 or h <= 0:
            self.toast(tr("No video frame to capture"))
            return None
        snap = Gtk.Snapshot()
        paintable.snapshot(snap, w, h)
        node = snap.to_node()
        if node is None:
            self.toast(tr("No video frame to capture"))
            return None
        renderer = self.get_native().get_renderer()
        texture = renderer.render_texture(node, Graphene.Rect().init(0, 0, w, h))
        folder = Path(self.settings["screenshot_dir"]).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        entry = self.playlist.current
        stem = Path(entry.title).stem if entry else "frame"
        pos = self.engine.position() or 0
        name = f"{stem}_{int(pos // 3600):02}.{int(pos // 60 % 60):02}.{pos % 60:06.3f}.png"
        path = folder / name
        texture.save_to_png(str(path))
        self.show_osd(f"Saved {name}")
        return path

    # -------------------------------------------------------- fullscreen

    def toggle_fullscreen(self):
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def _leave_fullscreen(self):
        if self.is_fullscreen():
            self.unfullscreen()

    def _on_fullscreen_changed(self, *_args):
        fs = self.is_fullscreen()
        self._arrange_controls(fs)
        self._sync_controls_overlay()
        GLib.timeout_add(300, lambda: self._apply_sub_pos() and False)
        self.view.set_reveal_top_bars(True)
        self.view.set_reveal_bottom_bars(True)
        self.set_cursor(None)
        if fs or self._overlay_controls_active():
            self._schedule_autohide()

    def _sync_controls_overlay(self):
        """Extend video under the bottom bar and style it translucent when auto-hide is active."""
        view = getattr(self, "view", None)
        if view is None:
            return
        fs = self.is_fullscreen()
        overlay = self._overlay_controls_active()
        view.set_extend_content_to_top_edge(fs)
        view.set_extend_content_to_bottom_edge(fs or overlay)
        for widget in (self.controls, view):
            if overlay:
                widget.add_css_class("overlay-controls")
            else:
                widget.remove_css_class("overlay-controls")
        if not (fs or overlay):
            self._cancel_autohide()
            view.set_reveal_top_bars(True)
            view.set_reveal_bottom_bars(True)
            self.set_cursor(None)
        elif self.engine.playing:
            self._schedule_autohide()
        else:
            self._cancel_autohide()
            view.set_reveal_bottom_bars(True)
        self._apply_sub_pos()

    def _set_auto_hide_controls(self, enabled):
        self.settings["auto_hide_controls"] = bool(enabled)
        self._sync_controls_overlay()
        if not self.is_fullscreen() and self.stack.get_visible_child_name() == "video":
            GLib.timeout_add(300, lambda: self._apply_sub_pos() and False)

    def _arrange_controls(self, fs):
        """Fullscreen or windowed: dock width, fs classes, clock, button."""
        width = 860 if fs else self.DOCK_WIDTH
        self.controls_clamp.set_maximum_size(width)
        self.controls_clamp.set_tightening_threshold(width)
        for widget in (self.controls, self.header, self.view):
            if fs:
                widget.add_css_class("fs")
            else:
                widget.remove_css_class("fs")
        self.clock.set_margin_top(64 if fs else 14)
        self.fs_btn.set_icon_name("view-restore-symbolic" if fs else "view-fullscreen-symbolic")
        self.fs_btn.set_tooltip_text(tr("Leave fullscreen (Esc)") if fs else tr("Fullscreen (Enter)"))
        self._tick_clock()

    # -------------------------------------------------------- subtitles

    def _sub_font_size(self):
        from gi.repository import Pango
        desc = Pango.FontDescription.from_string(self.settings["subtitle_font"])
        return max(8, round(desc.get_size() / Pango.SCALE)) if desc.get_size() else 24

    def _act_sub_size(self, action, param):
        from gi.repository import Pango
        action.set_state(param)
        desc = Pango.FontDescription.from_string(self.settings["subtitle_font"])
        desc.set_size(param.get_int32() * Pango.SCALE)
        self.settings["subtitle_font"] = desc.to_string()
        self.engine.set_subtitle_font(desc.to_string())
        self.sub2_label.set_attributes(None)
        self._style_sub2()
        self.show_osd(f"Subtitle size {param.get_int32()}")

    def _mark_stage(self):
        view = getattr(self, "view", None)
        if view is None:
            return
        if self.stack.get_visible_child_name() == "video":
            view.add_css_class("stage-video")
        else:
            view.remove_css_class("stage-video")
        self._sync_controls_overlay()

    DOCK_WIDTH = 940

    def _act_look(self, action, param):
        action.set_state(param)
        self.app.look.set_choice(param.get_string())

    def _act_sub_look(self, action, param):
        action.set_state(param)
        key = "sub_style" if action.get_name() == "sub-style" else "sub_color"
        self.settings[key] = param.get_string()
        self.engine.set_subtitle_style(style=self.settings["sub_style"], color=self.settings["sub_color"])
        self._style_sub2()
        self.show_osd(f"Subtitles: {self.settings['sub_style']}, {self.settings['sub_color']}")

    def move_subtitle(self, delta):
        pos = 0.93 if delta is None else self.settings["sub_pos"] + delta
        self.settings["sub_pos"] = round(min(max(pos, 0.1), 1.0), 3)
        self._apply_sub_pos()
        self.show_osd("Subtitle position reset" if delta is None else
                      f"Subtitle position {round((1 - self.settings['sub_pos']) * 100)}% from bottom")

    def _apply_sub_pos(self):
        """Lift the subtitles above the floating controls while they are shown over the video."""
        lift = 0.0
        if self._bottom_overlays_video() and self.view.get_reveal_bottom_bars():
            oh = self.overlay.get_height() or 1
            lift = (self.controls_clamp.get_height() + 30) / oh
        self._sub_lift = lift
        self.engine.set_subtitle_style(ypos=max(0.05, self.settings["sub_pos"] - lift))
        self.sub2_label.set_margin_bottom(int(lift * (self.overlay.get_height() or 0)) + 90)

    def _refresh_folder_subs(self):
        entry = self.playlist.current
        self.folder_subs.remove_all()
        self.sub2_files.remove_all()
        found = find_subtitles(entry.uri) if entry else []
        for _score, sub in found[:30]:
            name = display_name(sub)
            it = Gio.MenuItem.new(name, None)
            it.set_action_and_target_value("win.sub-file", GLib.Variant.new_string(sub))
            self.folder_subs.append_item(it)
            it = Gio.MenuItem.new(name, None)
            it.set_action_and_target_value("win.sub2-file", GLib.Variant.new_string(sub))
            self.sub2_files.append_item(it)
        if not found:
            self.folder_subs.append(tr("(none found)"), "win.noop")

    def set_second_subtitle(self, uri):
        if not uri:
            self._sub2 = None
            self.sub2_label.set_visible(False)
            self.show_osd("Second subtitle off")
            return
        path = uri_to_path(uri)
        try:
            cues = subparse.load(path) if path else None
        except OSError as exc:
            self.toast(tr('Could not read subtitle: {0}').format(str(exc)))
            return
        if not cues:
            self.toast(tr("No text cues found in that subtitle (picture subtitles can't be shown twice)"))
            return
        self._sub2 = cues
        self._sub2_delay = 0.0
        self._style_sub2()
        self.show_osd(f"Second subtitle: {display_name(uri)}")
        if not getattr(self, "_sub2_timer", 0):
            self._sub2_timer = GLib.timeout_add(100, self._tick_sub2)

    def _tick_sub2(self):
        if self._sub2 is None or self._closed:
            self._sub2_timer = 0
            self.sub2_label.set_visible(False)
            return False
        pos = self.engine.position()
        text = self._sub2.at(pos - self._sub2_delay) if pos is not None else ""
        if text != self.sub2_label.get_label():
            self.sub2_label.set_label(text)
        self.sub2_label.set_visible(bool(text) and self.stack.get_visible_child_name() == "video")
        return True

    def _style_sub2(self):
        lbl = self.sub2_label
        for cls in ("modern", "classic", "white", "yellow", "cyan"):
            lbl.remove_css_class(cls)
        lbl.add_css_class(self.settings["sub_style"])
        lbl.add_css_class(self.settings["sub_color"])
        top = self.settings["sub2_pos"] == "top"
        lbl.set_valign(Gtk.Align.START if top else Gtk.Align.END)
        lbl.set_margin_top(70 if top else 0)
        from gi.repository import Pango
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_size_new(int(self._sub_font_size() * 0.9 * Pango.SCALE)))
        lbl.set_attributes(attrs)
        self._apply_sub_pos()

    def _act_sub2_pos(self, action, param):
        action.set_state(param)
        self.settings["sub2_pos"] = param.get_string()
        self._style_sub2()

    def _shift_sub2(self, delta):
        self._sub2_delay += delta
        self.show_osd(f"Second subtitle delay {self._sub2_delay:+.1f} s")

    # ---------------------------------------------------------- updates

    def _maybe_check_updates(self):
        from . import __version__, updater
        if self._closed or self.app.updates_checked:
            return False
        self.app.updates_checked = True
        if self.settings["check_updates"] and updater.due(self.settings["update_last_check"]):
            updater.check_async(__version__, self._offer_update,
                                lambda: self.settings.__setitem__("update_last_check", time.time()))
        return False

    def _offer_update(self, release):
        """A pop-up with the new version and its changes."""
        from . import __version__, updater
        version = release["version"]
        if version == self.settings["update_skipped"]:
            return
        can = updater.installable(release)
        body = "\n\n".join([tr("You have {0}.").format(__version__), *("•  " + n for n in release["notes"])])
        dialog = Adw.AlertDialog(heading=tr("Reefora Player {0} is available").format(version), body=body)
        dialog.add_response("skip", tr("Skip this version"))
        dialog.add_response("later", tr("Later"))
        dialog.add_response("update", tr("Update") if can else tr("Open download page"))
        dialog.set_close_response("later")
        dialog.set_default_response("update")
        dialog.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)

        def done(err):
            if err:
                self.toast(tr('Update failed: {0}').format(str(err)))
            elif system.WINDOWS:
                self.app._quit()  # the installer replaces the files and starts the app again
            else:
                self.toast(tr('Updated to {0}. Restart Reefora Player to use it.').format(version))

        def answer(_dialog, response):
            if response == "skip":
                self.settings["update_skipped"] = version
                self.settings.save()
            elif response == "update" and can:
                self.show_osd("Downloading the update…", 6000)
                updater.install_async(release, done)
            elif response == "update":
                Gtk.UriLauncher(uri=release["page"]).launch(self.host, None, None)

        dialog.connect("response", answer)
        dialog.present(self)

    # ------------------------------------------------------------ clock

    def _tick_clock(self):
        if self._closed:
            return False
        mode = self.settings["show_clock"]
        show = mode == "always" or (mode == "fullscreen" and self.is_fullscreen())
        if show:
            # 12-hour, no AM/PM: "9:05", "11:48"
            self.clock.set_label(time.strftime("%I:%M").lstrip("0"))
        self.clock.set_visible(show)
        return True

    # ------------------------------------------------------- seek preview

    def _build_seek_preview(self):
        from .thumbnailer import Thumbnailer
        self.thumb_pic = Gtk.Picture(width_request=192, height_request=108,
                                     content_fit=Gtk.ContentFit.CONTAIN, css_classes=["thumb"])
        self.thumb_label = Gtk.Label(css_classes=["thumb-time", "numeric"])
        # Drawn inside the video overlay (not a popover) so it also works when the
        # controls float over the video in fullscreen.
        self.thumb_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                                 css_classes=["seek-preview"], halign=Gtk.Align.START,
                                 valign=Gtk.Align.END, visible=False, can_target=False)
        self.thumb_box.append(self.thumb_pic)
        self.thumb_box.append(self.thumb_label)
        self.overlay.add_overlay(self.thumb_box)
        self.overlay.set_measure_overlay(self.thumb_box, False)
        self._thumb_at = None
        self.thumbs = Thumbnailer(self._on_thumb)

    def _preview_uri(self):
        uri = self.engine.uri
        if not uri or not self.engine.has_video():
            return None
        return uri

    def _on_seek_hover(self, _ctrl, x, _y):
        dur = self.engine.duration()
        if not dur or not self.engine.uri:
            return
        width = self.seek.get_width()
        frac = min(max((x - 8) / max(width - 16, 1), 0), 1)
        t = frac * dur
        label = fmt_time(t)
        for start, title in reversed(self.engine.chapters):
            if start <= t:
                label += f"  ·  {title}"
                break
        self.thumb_label.set_label(label)
        uri = self._preview_uri()
        self.thumb_pic.set_visible(uri is not None)
        if uri is not None:
            self._thumb_at = (uri, self.thumbs.bucket(t))
            self.thumbs.request(uri, t)
        ok, pt = self.seek.compute_point(self.overlay, Graphene.Point().init(x, 0))
        if not ok:
            return
        box_w = 200
        ow, oh = self.overlay.get_width(), self.overlay.get_height()
        self.thumb_box.set_margin_start(int(min(max(pt.x - box_w / 2, 6), max(ow - box_w - 6, 6))))
        # In a window the seek bar sits just below the video; in fullscreen it floats over it.
        self.thumb_box.set_margin_bottom(int(oh - pt.y + 12) if 0 < pt.y < oh else 10)
        self.thumb_box.set_visible(True)

    def _hide_seek_preview(self):
        self._thumb_at = None
        self.thumb_box.set_visible(False)

    def _on_thumb(self, uri, seconds, data, w, h):
        if self._thumb_at != (uri, seconds):
            return False
        tex = Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(data), w * 4)
        self.thumb_pic.set_paintable(tex)
        return False

    # --------------------------------------------------------------- OSD

    def show_osd(self, text, ms=1800):
        self.osd.set_label(text)
        self.osd.set_visible(True)
        if self._osd_timeout:
            GLib.source_remove(self._osd_timeout)

        def hide():
            self._osd_timeout = 0
            self.osd.set_visible(False)
            return False

        self._osd_timeout = GLib.timeout_add(ms, hide)

    def show_status(self):
        e = self.engine
        if not e.uri:
            self.show_osd("Idle")
            return
        entry = self.playlist.current
        lines = [entry.title if entry else display_name(e.uri),
                 f"{fmt_time(e.position())} / {fmt_time(e.duration())}   {'playing' if e.playing else 'paused'}"]
        size = e.video_size()
        if size:
            lines.append(tr('{0}×{1}  @ {2} fps').format(str(size[0]), str(size[1]), format(e.framerate(), '.3g')))
        lines.append(tr('Volume {0}%{1}   Speed {2}×').format(str(round(e.volume * 100)), str(' (muted)' if e.mute else ''), format(e.rate, 'g')))
        if e.audio_delay:
            lines.append(tr('Audio delay {0} ms').format(format(e.audio_delay * 1000, '+.0f')))
        if e.subtitle_delay:
            lines.append(tr('Subtitle delay {0} s').format(format(e.subtitle_delay, '+.1f')))
        self.show_osd("\n".join(lines), 4000)

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))

    # ----------------------------------------------------------- lifetime

    def _save_resume(self, write=False):
        entry = self.playlist.current
        if not entry or not self.engine.uri or not self.settings["resume_playback"]:
            return
        pos, dur = self.engine.position(), self.engine.duration()
        if pos is None or dur is None or dur < 60:
            return
        if 10 < pos < dur - 20:
            self.settings.set_resume(entry.uri, pos)
        else:
            self.settings.set_resume(entry.uri, None)
        if write:
            self.settings.save()

    def shutdown(self):
        """Stop for good: this player's pane, tab or window closes."""
        if self._closed:
            return
        self._closed = True
        self._loading_index = self._fallback_uri = None
        if self.pip is not None:
            self.pip.dispose_handlers()
            self.pip.destroy()
            self.pip = None
        self._cancel_autohide()
        if self._whisper_thread is not None:
            self._whisper_cancel.set()
            self._whisper_thread.join(3)
        self._save_resume()
        self.settings.save()
        self.thumbs.shutdown()
        self.engine.shutdown()
        if self._inhibit_cookie:
            self.app.uninhibit(self._inhibit_cookie)
            self._inhibit_cookie = 0
        self.app.remove_player(self)

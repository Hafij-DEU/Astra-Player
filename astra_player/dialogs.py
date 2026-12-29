"""Secondary dialogs: equalizer, color adjust, media info, preferences, shortcuts, URL, Whisper."""

import threading

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .i18n import LANGUAGES, tr

from . import device_count, whisper, youtube
from .engine import EQ_FREQS, EQ_PRESETS
from .settings import COUNT_FILE


def _dialog(title, child, width=480, height=-1):
    dlg = Adw.Dialog(title=title, content_width=width, content_height=height)
    view = Adw.ToolbarView()
    view.add_top_bar(Adw.HeaderBar())
    view.set_content(child)
    dlg.set_child(view)
    return dlg


class EqualizerDialog:
    def __init__(self, win):
        self.win = win
        s = win.settings
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=18, margin_start=18, margin_end=18)

        top = Gtk.Box(spacing=12)
        self.enabled = Gtk.Switch(active=s["eq_enabled"], valign=Gtk.Align.CENTER)
        self.enabled.connect("notify::active", self._apply)
        top.append(Gtk.Label(label=tr("Enable equalizer")))
        top.append(self.enabled)
        top.append(Gtk.Box(hexpand=True))
        names = list(EQ_PRESETS)
        self.preset = Gtk.DropDown.new_from_strings(["Preset…"] + names)
        self.preset.connect("notify::selected", self._on_preset)
        top.append(self.preset)
        box.append(top)

        bands = Gtk.Box(spacing=6, homogeneous=True)
        self.scales = []
        for i, freq in enumerate(EQ_FREQS):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            sc = Gtk.Scale.new_with_range(Gtk.Orientation.VERTICAL, -24, 12, 0.5)
            sc.set_inverted(True)
            sc.set_draw_value(True)
            sc.set_value_pos(Gtk.PositionType.TOP)
            sc.set_size_request(-1, 220)
            sc.add_mark(0, Gtk.PositionType.LEFT, None)
            sc.set_value(s["eq_bands"][i])
            sc.connect("value-changed", self._apply)
            self.scales.append(sc)
            col.append(sc)
            col.append(Gtk.Label(label=freq, css_classes=["caption", "dim-label"]))
            bands.append(col)
        box.append(bands)
        self.dialog = _dialog(tr("Equalizer"), box, width=620)

    def _on_preset(self, dd, _pspec):
        idx = dd.get_selected()
        if idx == 0:
            return
        gains = EQ_PRESETS[list(EQ_PRESETS)[idx - 1]]
        for sc, g in zip(self.scales, gains):
            sc.set_value(g)
        self.enabled.set_active(True)

    def _apply(self, *_args):
        s = self.win.settings
        s["eq_enabled"] = self.enabled.get_active()
        s["eq_bands"] = [round(sc.get_value(), 1) for sc in self.scales]
        self.win.engine.set_eq(s["eq_bands"], s["eq_enabled"])

    def present(self):
        self.dialog.present(self.win)


class ColorDialog:
    ROWS = [
        ("brightness", "Brightness", -1.0, 1.0, 0.0),
        ("contrast", "Contrast", 0.0, 2.0, 1.0),
        ("saturation", "Saturation", 0.0, 2.0, 1.0),
        ("hue", "Hue", -1.0, 1.0, 0.0),
    ]

    def __init__(self, win):
        self.win = win
        grid = Gtk.Grid(column_spacing=12, row_spacing=10,
                        margin_top=12, margin_bottom=18, margin_start=18, margin_end=18)
        self.scales = {}
        for row, (key, label, lo, hi, _default) in enumerate(self.ROWS):
            grid.attach(Gtk.Label(label=label, xalign=0), 0, row, 1, 1)
            sc = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, 0.01)
            sc.set_hexpand(True)
            sc.set_value(win.color[key])
            sc.set_digits(2)
            sc.set_draw_value(True)
            sc.connect("value-changed", self._apply)
            grid.attach(sc, 1, row, 1, 1)
            self.scales[key] = sc
        reset = Gtk.Button(label=tr("Reset"), halign=Gtk.Align.END)
        reset.connect("clicked", lambda _b: self.reset())
        grid.attach(reset, 1, len(self.ROWS), 1, 1)
        self.dialog = _dialog(tr("Video Color"), grid, width=460)

    def reset(self):
        for key, _l, _lo, _hi, default in self.ROWS:
            self.scales[key].set_value(default)

    def _apply(self, *_args):
        for key, sc in self.scales.items():
            self.win.color[key] = sc.get_value()
        self.win.apply_color(osd=False)

    def present(self):
        self.dialog.present(self.win)


def show_media_info(win, text):
    buf = Gtk.TextBuffer(text=text)
    view = Gtk.TextView(buffer=buf, editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                        top_margin=12, bottom_margin=12, left_margin=12, right_margin=12)
    scroll = Gtk.ScrolledWindow(child=view, vexpand=True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.append(scroll)
    copy = Gtk.Button(label=tr("Copy to clipboard"), halign=Gtk.Align.END,
                      margin_top=6, margin_bottom=12, margin_end=12)
    copy.connect("clicked", lambda _b: win.get_clipboard().set(text))
    box.append(copy)
    _dialog(tr("Media Info"), box, width=560, height=520).present(win)


def ask_url(win, callback):
    dlg = Adw.AlertDialog(heading=tr("Open URL"), body=tr("Stream address, YouTube link, file path, or ytsearch:words"))
    entry = Gtk.Entry(placeholder_text="https://…", activates_default=True, width_chars=46)
    clip = win.get_clipboard()

    def on_text(cb, res):
        try:
            text = cb.read_text_finish(res)
        except GLib.Error:
            return
        if text and "://" in text and not entry.get_text():
            entry.set_text(text.strip())
            entry.select_region(0, -1)

    clip.read_text_async(None, on_text)
    dlg.set_extra_child(entry)
    dlg.add_response("cancel", tr("Cancel"))
    dlg.add_response("open", tr("Open"))
    dlg.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("open")
    dlg.set_close_response("cancel")

    def on_response(_d, response):
        if response == "open" and entry.get_text().strip():
            callback(entry.get_text().strip())

    dlg.connect("response", on_response)
    dlg.present(win)


def confirm_model_download(win, name, on_yes):
    """Ask before fetching a Whisper model; nothing is downloaded unless the user agrees."""
    size = whisper.fmt_size(whisper.MODELS[name][0])
    dlg = Adw.AlertDialog(
        heading=tr("Download speech model?"),
        body=(tr('Making subtitles needs the Whisper “{0}” model ({1}). It is downloaded once from huggingface.co and kept in {2}. Speech recognition then runs offline on this computer.\n\nYou can pick a smaller or more accurate model in Preferences.').format(str(name), str(size), str(whisper.MODELS_DIR))))
    dlg.add_response("cancel", tr("Cancel"))
    dlg.add_response("download", tr('Download {0}').format(str(size)))
    dlg.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("download")
    dlg.set_close_response("cancel")
    dlg.connect("response", lambda _d, r: on_yes() if r == "download" else None)
    dlg.present(win)
    return dlg


def _mb(n):
    return f"{n / 1e6:.1f} MB"


def confirm_ytdlp_download(win, reason, on_yes, on_no=None):
    """Ask before fetching yt-dlp; nothing is downloaded unless the user agrees."""
    def body(size, exact):
        return (f"{reason}Reefora Player can download the official yt-dlp "
                f"({'' if exact else 'about '}{_mb(size)}) from github.com/yt-dlp/yt-dlp, check it "
                f"against the release checksums and keep it in {youtube.MANAGED_DIR}. It then "
                f"looks for a new version once a week, because YouTube changes often.\n\n"
                f"You can turn this off in Preferences \u203a YouTube.")

    dlg = Adw.AlertDialog(heading=tr("Download yt-dlp?"), body=body(youtube.MANAGED_SIZE, False))
    dlg.add_response("cancel", tr("Not now"))
    dlg.add_response("download", tr('Download {0}').format(str(_mb(youtube.MANAGED_SIZE))))
    dlg.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("download")
    dlg.set_close_response("cancel")

    answered = []

    def on_response(_d, response):
        if answered:  # closing after a response must not count as a second answer
            return
        answered.append(response)
        if response == "download":
            on_yes()
        elif on_no:
            on_no()

    def show_size(size):
        dlg.set_body(body(size, True))
        dlg.set_response_label("download", f"Download {_mb(size)}")
        return False

    def fetch_size():
        size = youtube.remote_size()  # a HEAD request; the file itself is not fetched
        if size:
            GLib.idle_add(show_size, size)

    dlg.connect("response", on_response)
    threading.Thread(target=fetch_size, daemon=True).start()
    dlg.present(win)
    return dlg


def youtube_consent(win, browsers, offer_ytdlp, on_allow):
    """One-time consent to use a browser's YouTube login; on_allow(spec, get_ytdlp)."""
    labels = [label for label, _spec in browsers]

    def body(i):
        return (f"YouTube needs a sign-in for this connection. Use your YouTube login from "
                f"{labels[i]}?\n\nyt-dlp reads that browser\u2019s cookies on this computer and "
                f"sends them only to YouTube. If that browser isn\u2019t signed in, Reefora Player "
                f"tries your other browsers. You can change this in Preferences \u203a YouTube.")

    dlg = Adw.AlertDialog(heading=tr("Sign in to YouTube?"), body=body(0))
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    dropdown = Gtk.DropDown.new_from_strings(labels)
    dropdown.connect("notify::selected", lambda d, _p: dlg.set_body(body(d.get_selected())))
    box.append(dropdown)
    check = None
    if offer_ytdlp:
        check = Gtk.CheckButton(label=tr('Also download the latest yt-dlp (about {0}) and keep it up to date').format(str(_mb(youtube.MANAGED_SIZE))))
        box.append(check)
    dlg.set_extra_child(box)
    dlg.add_response("later", tr("Not now"))
    dlg.add_response("allow", tr("Allow"))
    dlg.set_response_appearance("allow", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("allow")
    dlg.set_close_response("later")
    dlg.connect("response", lambda _d, r: on_allow(browsers[dropdown.get_selected()][1],
                                                   bool(check and check.get_active()))
                if r == "allow" else None)
    dlg.browser_dropdown, dlg.ytdlp_check = dropdown, check  # for the self-test
    dlg.present(win)
    return dlg


def whisper_missing(win):
    dlg = Adw.AlertDialog(heading=tr("Speech engine not installed"),
                          body=tr("Reefora Player uses whisper.cpp to turn speech into subtitles offline."))
    hint = Gtk.Label(label=whisper.install_hint(), selectable=True, xalign=0, wrap=True,
                     css_classes=["monospace"])
    dlg.set_extra_child(hint)
    dlg.add_response("close", tr("Close"))
    dlg.present(win)
    return dlg


SHORTCUTS = [
    ("Playback", [
        ("Space", "Play / pause"),
        ("Ctrl+L", "Repeat: once / file / playlist"),
        ("Ctrl+R", "Record: start, then stop and save that portion"),
        ("Ctrl+Shift+R", "Save the A-B segment to a file"),
        ("F4  /  Ctrl+W", "Stop"),
        ("Left / Right", "Seek 5 s"),
        ("Ctrl+Left / Ctrl+Right", "Seek 30 s"),
        ("Shift+Left / Shift+Right", "Seek 1 min"),
        ("Home", "Jump to start"),
        ("D / F", "Previous / next frame"),
        ("X / C / Z", "Slower / faster / normal speed"),
        ("[  /  ]  /  \\", "A-B repeat: set A / set B / clear"),
        ("Page Up / Page Down", "Previous / next file"),
        ("Ctrl+Page Up / Ctrl+Page Down", "Previous / next chapter"),
    ]),
    ("Audio", [
        ("Up / Down  ·  mouse wheel", "Volume"),
        ("M", "Mute"),
        ("Alt+A", "Next audio track"),
        ("Ctrl+=  /  Ctrl+-", "Audio delay ±50 ms"),
    ]),
    ("Subtitles", [
        ("Alt+H", "Show / hide subtitles"),
        ("Alt+Up / Alt+Down", "Move subtitles up / down"),
        ("Alt+L", "Next subtitle track"),
        (",  /  .", "Subtitle delay ±0.5 s"),
        ("/", "Reset subtitle delay"),
        ("Ctrl+Shift+S", "Load subtitle file"),
        ("Menu \u203a Subtitles", "Generate subtitles (Whisper)"),
    ]),
    ("Video", [
        ("Enter  ·  double-click", "Fullscreen"),
        ("Esc", "Leave fullscreen"),
        ("Q", "Reset colors"),
        ("W / E", "Brightness − / +"),
        ("R / T", "Contrast − / +"),
        ("Y / U", "Saturation − / +"),
        ("I / O", "Hue − / +"),
        ("Ctrl+E", "Save screenshot"),
    ]),
    ("Several videos", [
        ("Ctrl+T", "New tab"),
        ("Ctrl+N", "New window"),
        ("Ctrl+D  /  Ctrl+Shift+D", "Split right / down"),
        ("Ctrl+Tab", "Next tab"),
        ("F11", "All videos in fullscreen"),
        ("Ctrl+Shift+W", "Close this video"),
    ]),
    ("General", [
        ("Ctrl+O", "Open files"),
        ("Ctrl+F", "Play a folder"),
        ("Ctrl+P", "Picture in picture"),
        ("Ctrl+B", "Saved playlists"),
        ("Ctrl+S", "Save the playing video or stream"),
        ("Ctrl+U", "Open URL"),
        ("Ctrl+Y", "Search YouTube"),
        ("Ctrl+V", "Play path or URL from clipboard"),
        ("F6", "Playlist"),
        ("Tab", "Show status"),
        ("Ctrl+F1", "Media info"),
        ("F5", "Preferences"),
        ("F1", "This list"),
        ("Ctrl+Q", "Quit"),
        ("Right-click", "Full menu"),
    ]),
]


def show_shortcuts(win):
    page = Adw.PreferencesPage()
    for title, rows in SHORTCUTS:
        group = Adw.PreferencesGroup(title=tr(title))
        for keys, desc in rows:
            row = Adw.ActionRow(title=tr(desc))
            row.add_suffix(Gtk.Label(label=keys, css_classes=["dim-label", "monospace"]))
            group.add(row)
        page.add(group)
    _dialog(tr("Keyboard Shortcuts"), page, width=520, height=640).present(win)


class PreferencesDialog:
    def __init__(self, win):
        self.win = win
        s = win.settings
        dlg = Adw.PreferencesDialog(title=tr("Preferences"))
        self._language_change_id = None

        page = Adw.PreferencesPage(title=tr("General"), icon_name="preferences-system-symbolic")
        languages = Adw.PreferencesGroup(title=tr("Language"))
        choices = list(LANGUAGES)
        picker = Adw.ComboRow(
            title=tr("Language"),
            model=Gtk.StringList.new([tr("System default")] + list(LANGUAGES.values())[1:]),
        )
        selected = s["interface_language"]
        picker.set_selected(choices.index(selected) if selected in choices else 0)

        def change_language(row, _property):
            choice = row.get_selected()
            if choice >= len(choices):
                return
            if self._language_change_id is not None:
                GLib.source_remove(self._language_change_id)
                self._language_change_id = None
            if choices[choice] != s["interface_language"]:
                self._language_change_id = GLib.idle_add(self._reopen_in_language, choices[choice])

        picker.connect("notify::selected", change_language)
        languages.add(picker)
        page.add(languages)

        play = Adw.PreferencesGroup(title=tr("Playback"))
        play.add(self._switch(tr("Resume where you left off"), "resume_playback"))
        play.add(self._switch(tr("Auto-hide controls"), "auto_hide_controls",
                              tr("Float a translucent control bar over the video and hide it during playback"),
                              self._auto_hide_changed))
        play.add(self._switch(tr("Add other files from the same folder"), "auto_add_folder"))
        play.add(self._switch(tr("Hardware video decoding (VA-API)"), "hardware_decoding",
                              tr("Takes effect on the next file"), self._hw_changed))
        play.add(self._spin(tr("Short seek (seconds)"), "seek_short", 1, 60))
        play.add(self._switch(tr("Check for new versions daily"), "check_updates",
                              tr("Reads the release list on GitHub; installs only when you press Update")))
        play.add(self._spin(tr("Long seek (seconds)"), "seek_long", 5, 600))
        page.add(play)

        privacy = Adw.PreferencesGroup(title=tr("Privacy"))
        counted = Adw.SwitchRow(title=tr(device_count.SETTING), subtitle=tr(device_count.SETTING_HINT),
                                active=device_count.enabled(COUNT_FILE))
        counted.connect("notify::active", lambda r, _p: device_count.set_enabled(COUNT_FILE, r.get_active()))
        privacy.add(counted)
        page.add(privacy)

        subs = Adw.PreferencesGroup(title=tr("Subtitles"))
        subs.add(self._switch(tr("Load matching subtitle files"), "auto_load_subtitles"))
        font_row = Adw.ActionRow(title=tr("Subtitle font"))
        font_btn = Gtk.FontDialogButton(dialog=Gtk.FontDialog(), valign=Gtk.Align.CENTER)
        font_btn.set_font_desc(Pango.FontDescription.from_string(s["subtitle_font"]))
        font_btn.connect("notify::font-desc", self._font_changed)
        font_row.add_suffix(font_btn)
        subs.add(font_row)
        page.add(subs)
        page.add(self._whisper_group())
        page.add(self._youtube_group())

        shots = Adw.PreferencesGroup(title=tr("Screenshots"))
        self.shot_row = Adw.ActionRow(title=tr("Save folder"), subtitle=s["screenshot_dir"])
        pick = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                          tooltip_text=tr("Choose folder"))
        pick.connect("clicked", self._pick_folder)
        self.shot_row.add_suffix(pick)
        shots.add(self.shot_row)
        page.add(shots)

        dlg.add(page)
        dlg.add(self._look_page())
        self.dialog = dlg
        dlg.connect("closed", lambda _dialog: s.save())

    def _reopen_in_language(self, code):
        # Let the combo row and its popover finish closing before replacing the dialog.
        self._language_change_id = None
        def reopen():
            if not self.win._closed:
                self.win.lookup_action("interface-language").activate(GLib.Variant.new_string(code))
                PreferencesDialog(self.win).present()
            return GLib.SOURCE_REMOVE

        def closed(dialog):
            dialog.disconnect(handler)
            GLib.idle_add(reopen)

        handler = self.dialog.connect("closed", closed)
        self.dialog.close()
        return GLib.SOURCE_REMOVE

    def _look_page(self):
        """Look: the window theme. The Lumina rows (style, colours, the system
        accent or a picked colour, intensity) are the shared per-app glass keys
        Reefora Settings edits too; they show only while Lumina is on."""
        from . import planner_glass as pg
        from .look import MODES, AstraLook
        look = self.win.app.look
        page = Adw.PreferencesPage(title=tr("Look"), icon_name="applications-graphics-symbolic")
        group = Adw.PreferencesGroup(title=tr("Theme"))
        keys = [k for k, _ in AstraLook.CHOICES]
        theme = Adw.ComboRow(title=tr("Look"), model=Gtk.StringList.new([tr(v) for _, v in AstraLook.CHOICES]))
        theme.set_selected(keys.index(look.choice()) if look.choice() in keys else 0)
        group.add(theme)
        page.add(group)

        lum = Adw.PreferencesGroup(title=tr("Lumina Glass options"), description=tr("Shown while the theme is Lumina Glass. "
                                   "Reefora Settings can set the same globally or for Reefora Player."))
        spec = look.spec
        effect_keys = ["STRONG", "SOFT"]
        effect = Adw.ComboRow(title=tr("Glass effect"), model=Gtk.StringList.new([tr("Strong"), tr("Soft")]))
        effect.set_selected(effect_keys.index(spec["effect"]) if spec["effect"] in effect_keys else 0)
        lum.add(effect)
        style_keys = ["CALM", "COLOURFUL"]
        style = Adw.ComboRow(title=tr("Look"), model=Gtk.StringList.new(["Calm glass", "Colourful"]))
        style.set_selected(style_keys.index(spec.get("lumina", "CALM")))
        lum.add(style)
        names = {"AURORA": "Aurora (pink, violet, sky)", "SUNSET": "Sunset (orange, pink, violet)",
                 "OCEAN": "Ocean (cyan, blue, indigo)", "CANDY": "Candy (pink, lilac, mint)",
                 "FOREST": "Forest (green, teal, sky)", "BLUSH": "Blush (pink, rose, peach)", "ACCENT": "System accent colour",
                 "CUSTOM": "Custom colour"}
        col_keys = list(pg.LUMINA_COLOURS)
        colours = Adw.ComboRow(title=tr("Colours"), model=Gtk.StringList.new([names[k] for k in col_keys]))
        colours.set_selected(col_keys.index(spec.get("lumina-colours", "AURORA")))
        lum.add(colours)
        custom = Adw.ActionRow(title=tr("Custom colour"), subtitle=tr("The colours sweep around this one"))
        rgba = Gdk.RGBA()
        rgba.parse(spec.get("lumina-colour", "#8b5cf6"))
        pick = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(with_alpha=False), rgba=rgba,
                                     valign=Gtk.Align.CENTER)
        custom.add_suffix(pick)
        lum.add(custom)
        strength = Adw.ActionRow(title=tr("Colour intensity"))
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 20, 100, 5)
        scale.set_hexpand(True)
        scale.set_size_request(180, -1)
        scale.set_draw_value(False)
        scale.set_value(spec.get("lumina-intensity", 70))
        strength.add_suffix(scale)
        lum.add(strength)
        mode_keys = [k for k, _ in MODES]
        mode = Adw.ComboRow(title=tr("Light or dark"), subtitle=tr("Calm glass keeps Reefora Player dark"),
                            model=Gtk.StringList.new([v for _, v in MODES]))
        mode.set_selected(mode_keys.index(look.mode))
        lum.add(mode)
        page.add(lum)

        def sync():
            lum.set_visible(look.lumina)
            colourful = look.spec.get("lumina") == "COLOURFUL"
            for row in (colours, strength, mode):
                row.set_visible(colourful)
            custom.set_visible(colourful and look.spec.get("lumina-colours") == "CUSTOM")

        def on_theme(row, _p):
            key = keys[row.get_selected()]
            act = self.win.lookup_action("look")
            if act is not None:
                act.activate(GLib.Variant.new_string(key))  # menu radio + look in one place
            else:
                look.set_choice(key)
            sync()

        def tweak(key, value):
            look.tweak(key, value)
            sync()

        def on_pick(btn, _p):
            c = btn.get_rgba()
            tweak("lumina-colour", "#%02x%02x%02x" % (round(c.red * 255), round(c.green * 255),
                                                       round(c.blue * 255)))

        theme.connect("notify::selected", on_theme)
        effect.connect("notify::selected", lambda r, _p: tweak("effect", effect_keys[r.get_selected()]))
        style.connect("notify::selected", lambda r, _p: tweak("lumina", style_keys[r.get_selected()]))
        colours.connect("notify::selected", lambda r, _p: tweak("lumina-colours", col_keys[r.get_selected()]))
        pick.connect("notify::rgba", on_pick)
        scale.connect("value-changed", lambda sc: tweak("lumina-intensity", int(sc.get_value())))
        mode.connect("notify::selected", lambda r, _p: tweak("mode", mode_keys[r.get_selected()]))
        sync()
        return page

    def _whisper_group(self):
        s = self.win.settings
        backend = whisper.find_backend()
        group = Adw.PreferencesGroup(
            title=tr("Speech to text (Whisper)"),
            description=tr("Subtitles \u203a Generate subtitles turns speech into an .srt file offline."))
        engine = Adw.ActionRow(title=tr("Speech engine"), subtitle=whisper.backend_label(backend))
        if backend is None:
            engine.set_subtitle(tr("Not installed: sudo apt install whisper.cpp, "
                                "or pip install --user pywhispercpp"))
        group.add(engine)

        names = list(whisper.MODELS)
        self.model_row = Adw.ComboRow(
            title=tr("Model"), subtitle=tr("Tiny is fastest, small most accurate. "
                                    "Downloaded on first use, after you confirm"))
        self.model_row.set_model(Gtk.StringList.new([self._model_label(n) for n in names]))
        self.model_row.set_selected(names.index(s["whisper_model"]) if s["whisper_model"] in names else 1)
        self.model_row.connect("notify::selected",
                               lambda r, _p: s.__setitem__("whisper_model", names[r.get_selected()]))
        group.add(self.model_row)

        codes = [c for c, _l in whisper.LANGUAGES]
        lang = Adw.ComboRow(title=tr("Spoken language"))
        lang.set_model(Gtk.StringList.new([label for _c, label in whisper.LANGUAGES]))
        lang.set_selected(codes.index(s["whisper_language"]) if s["whisper_language"] in codes else 0)
        lang.connect("notify::selected", lambda r, _p: s.__setitem__("whisper_language", codes[r.get_selected()]))
        group.add(lang)

        group.add(self._switch(tr("Translate to English"), "whisper_translate"))
        gpu = self._switch(tr("Use the GPU (Vulkan)"), "whisper_gpu",
                           tr("whisper-cli with libggml0-backend-vulkan; otherwise the CPU is used"))
        gpu.set_sensitive(backend is not None and backend[0] == "cli")
        group.add(gpu)

        folder = Adw.ActionRow(title=tr("Model folder"), subtitle=str(whisper.MODELS_DIR))
        open_btn = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                              tooltip_text=tr("Open folder"))
        open_btn.connect("clicked", self._open_models)
        folder.add_suffix(open_btn)
        group.add(folder)
        return group

    @staticmethod
    def _model_label(name):
        size = whisper.fmt_size(whisper.MODELS[name][0])
        mark = " \u2713" if whisper.model_installed(name) else ""
        return f"{name} ({size}){mark}"

    def _open_models(self, _btn):
        whisper.MODELS_DIR.mkdir(parents=True, exist_ok=True)
        Gtk.FileLauncher(file=Gio.File.new_for_path(str(whisper.MODELS_DIR))).launch(self.win.host, None, None)

    def _youtube_group(self):
        group = Adw.PreferencesGroup(
            title="YouTube",
            description=tr("If YouTube says “Sign in to confirm you’re not a bot”, let yt-dlp use "
                        "the YouTube login of a browser you are signed in with. The cookies are "
                        "read on this computer only and are never sent anywhere but YouTube."))
        self._yt_sources = [("", "Off")] + [(spec, label) for label, spec in youtube.detect_browsers()]
        current = self.win.settings["youtube_cookies"]
        if current.startswith("file:"):
            self._yt_sources.append((current, tr('File: {0}').format(str(current[5:].rsplit('/', 1)[-1]))))
        elif current and current not in [k for k, _ in self._yt_sources]:
            self._yt_sources.append((current, current))
        labels = [label for _k, label in self._yt_sources]
        row = Adw.ComboRow(title=tr("Use sign-in from"), model=Gtk.StringList.new(labels))
        keys = [k for k, _ in self._yt_sources]
        row.set_selected(keys.index(current) if current in keys else 0)
        row.connect("notify::selected", self._yt_source_changed)
        self._yt_row = row
        group.add(row)

        file_row = Adw.ActionRow(title=tr("Use a cookies.txt file"),
                                 subtitle=tr("Exported from your browser in Netscape format"))
        pick = Gtk.Button(icon_name="document-open-symbolic", valign=Gtk.Align.CENTER,
                          tooltip_text=tr("Choose cookies.txt"))
        pick.connect("clicked", self._pick_cookies_file)
        file_row.add_suffix(pick)
        group.add(file_row)

        self._ytdlp_busy = False
        self._ytdlp_row = Adw.SwitchRow(
            title=tr("Keep yt-dlp up to date"), active=self.win.settings["ytdlp_managed"],
            subtitle=tr('Use Reefora Player’s own copy from github.com/yt-dlp (about {0} MB), checked weekly').format(format(youtube.MANAGED_SIZE / 1e6, '.0f')))
        self._ytdlp_row.connect("notify::active", self._ytdlp_toggled)
        group.add(self._ytdlp_row)
        self._ytdlp_info = Adw.ActionRow(title=tr("yt-dlp in use"), subtitle="\u2026",
                                         subtitle_selectable=True)
        group.add(self._ytdlp_info)
        self._refresh_ytdlp_info()
        return group

    def _refresh_ytdlp_info(self, *_args):
        def work():
            prog = youtube.ytdlp_path()
            version = youtube.ytdlp_version(prog) if prog else None
            hint = youtube.SECRETSTORAGE_HINT if youtube.keyring_missing() else ""
            GLib.idle_add(show, prog, version, hint)

        def show(prog, version, hint):
            text = f"{version or 'unknown version'}  \u00b7  {prog}" if prog else "Not installed"
            self._ytdlp_info.set_subtitle(GLib.markup_escape_text(text + (f"\n{hint}" if hint else "")))
            return False

        threading.Thread(target=work, daemon=True).start()

    def _ytdlp_toggled(self, row, _pspec):
        if self._ytdlp_busy:
            return
        s, win = self.win.settings, self.win
        if not row.get_active():
            s["ytdlp_managed"] = False
            youtube.managed_enabled = False
            self._refresh_ytdlp_info()
            return
        if youtube.managed_version():  # downloaded before: no need to ask again
            s["ytdlp_managed"] = True
            youtube.managed_enabled = True
            self._refresh_ytdlp_info()
            if youtube.update_due(s["ytdlp_last_check"]):
                win._download_ytdlp(self._refresh_ytdlp_info, quiet=True)
            return

        def revert():
            self._ytdlp_busy = True
            row.set_active(False)
            self._ytdlp_busy = False

        win.get_ytdlp(lambda ok: self._refresh_ytdlp_info() if ok else revert(),
                      reason="Reefora Player will use its own yt-dlp instead of the one installed "
                             "on the system. ")

    def _set_yt_source(self, source):
        self.win.settings["youtube_cookies"] = source
        youtube.cookie_source = source
        self.win._yt_attempt = None

    def _yt_source_changed(self, row, _pspec):
        idx = row.get_selected()
        if 0 <= idx < len(self._yt_sources):
            self._set_yt_source(self._yt_sources[idx][0])

    def _pick_cookies_file(self, _btn):
        fd = Gtk.FileDialog(title=tr("Choose cookies.txt"))

        def done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            source = f"file:{f.get_path()}"
            self._yt_sources.append((source, tr('File: {0}').format(str(f.get_basename()))))
            self._yt_row.get_model().append(tr('File: {0}').format(str(f.get_basename())))
            self._yt_row.set_selected(len(self._yt_sources) - 1)

        fd.open(self.win.host, None, done)

    def _switch(self, title, key, subtitle=None, on_change=None):
        row = Adw.SwitchRow(title=title, active=self.win.settings[key])
        if subtitle:
            row.set_subtitle(subtitle)

        def changed(r, _p):
            self.win.settings[key] = r.get_active()
            if on_change:
                on_change(r.get_active())

        row.connect("notify::active", changed)
        return row

    def _spin(self, title, key, lo, hi):
        row = Adw.SpinRow.new_with_range(lo, hi, 1)
        row.set_title(title)
        row.set_value(self.win.settings[key])
        row.connect("notify::value", lambda r, _p: self.win.settings.__setitem__(key, int(r.get_value())))
        return row

    def _hw_changed(self, enabled):
        from .engine import set_hardware_decoding
        set_hardware_decoding(enabled)

    def _auto_hide_changed(self, enabled):
        act = self.win.lookup_action("auto-hide-controls")
        if act is not None:
            act.set_state(GLib.Variant.new_boolean(enabled))
        self.win._set_auto_hide_controls(enabled)

    def _font_changed(self, btn, _p):
        desc = btn.get_font_desc()
        if desc:
            self.win.settings["subtitle_font"] = desc.to_string()
            self.win.engine.set_subtitle_font(desc.to_string())

    def _pick_folder(self, _btn):
        fd = Gtk.FileDialog(title=tr("Screenshot folder"))
        fd.set_initial_folder(Gio.File.new_for_path(self.win.settings["screenshot_dir"]))

        def done(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            self.win.settings["screenshot_dir"] = folder.get_path()
            self.shot_row.set_subtitle(folder.get_path())

        fd.select_folder(self.win.host, None, done)

    def present(self):
        self.dialog.present(self.win)

"""Application entry point."""

import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import device_count, i18n, system
from .i18n import tr

from . import __version__  # noqa: E402
from .engine import set_hardware_decoding  # noqa: E402
from .settings import COUNT_FILE, Settings  # noqa: E402

APP_ID = "io.github.hafij.AstraPlayer"
HERE = Path(__file__).resolve().parent


class AstraApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.HANDLES_OPEN | Gio.ApplicationFlags.NON_UNIQUE
                         if "--new-instance" in sys.argv else Gio.ApplicationFlags.HANDLES_OPEN)
        self.settings = None
        self.players = []  # every PlayerView, the one used last first
        self.updates_checked = False
        self.mpris = None
        GLib.set_application_name("Reefora Player")

    def do_startup(self):
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self.settings = Settings()
        self.set_interface_language(self.settings["interface_language"])
        set_hardware_decoding(self.settings["hardware_decoding"])

        display = Gdk.Display.get_default()
        css = Gtk.CssProvider()
        css.load_from_path(str(HERE / "style.css"))
        Gtk.StyleContext.add_provider_for_display(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        # Planner Glass look (Reefora Settings or Look in the main menu), above style.css
        from .look import AstraLook
        look_css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(display, look_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.look = AstraLook(look_css)
        icons = HERE / "icons"
        if icons.is_dir():
            Gtk.IconTheme.get_for_display(display).add_search_path(str(icons))
        Gtk.Window.set_default_icon_name(APP_ID)

        for name, cb in (("about", self._about), ("whats-new", self._whats_new), ("quit", lambda *_: self._quit())):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)

    def set_interface_language(self, code):
        i18n.configure(code)
        direction = Gtk.TextDirection.RTL if i18n.language == "ar" else Gtk.TextDirection.LTR
        Gtk.Widget.set_default_direction(direction)

    @property
    def window(self):
        """The player used last."""
        return self.players[0] if self.players else None

    @property
    def windows(self):
        from .main_window import MainWindow
        return [w for w in self.get_windows() if isinstance(w, MainWindow)]

    def new_window(self):
        from .main_window import MainWindow
        from .window import PlayerView
        return MainWindow(self, PlayerView(self))

    def add_player(self, player):
        self.players.append(player)

    def remove_player(self, player):
        if player in self.players:
            self.players.remove(player)
        self.emit_player_changed()

    def set_active(self, player):
        """`player` was clicked, or its tab or window chosen: it gets the sound and the media keys."""
        if player not in self.players:
            return
        host, page = player.host, player.page
        if page is not None and page.active is not player:
            page.active = player
        if self.players[0] is not player:
            self.players.remove(player)
            self.players.insert(0, player)
            player.refresh_shared()
        if host is not None:
            player.set_title(player.window_title, player.title)
            host.sync()
        self.emit_player_changed()

    def sync_sound(self):
        """Let only the player used last be heard, unless the user wants them all."""
        heard = next((p for p in self.players if p.engine.playing), None)
        for player in self.players:
            player.engine.silenced = bool(self.settings["solo_sound"] and heard not in (None, player))

    def _ensure_window(self):
        if self.window is None:
            self.new_window()
        if self.mpris is None:
            try:
                if not system.WINDOWS:  # MPRIS is a Linux desktop interface
                    from .mpris import Mpris
                    self.mpris = Mpris(self, self.window)
            except Exception as exc:  # MPRIS is optional; never block playback on it
                print(f"astra-player: MPRIS disabled: {exc}", file=sys.stderr)
        return self.window

    counting = False

    def _count_device(self):
        if not self.counting:
            self.counting = True
            device_count.start("reefora-player", __version__, COUNT_FILE)

    def do_activate(self):
        self._ensure_window().present()
        self._count_device()
        self._maybe_whats_new()

    def do_open(self, files, n_files, hint):
        win = self._ensure_window()
        win.present()
        self._count_device()
        self._maybe_whats_new()
        where = self.settings["open_in"]
        if win.engine.uri is not None and where != "same":
            win = win.host.new_tab() if where == "tab" else self.new_window().active
            win.present()
        win.open_uris([f.get_uri() for f in files])

    def emit_player_changed(self):
        self.sync_sound()
        if self.mpris is not None and self.window is not None:
            self.mpris.win = self.window
            self.mpris.changed()

    def _quit(self):
        for window in self.windows:
            window.close()
        self.quit()

    def _maybe_whats_new(self):
        if self.settings["whats_new_seen"] != __version__:
            import time
            self.settings["whats_new_seen"] = __version__
            self.settings["whats_new_since"] = time.time()
            self.settings.save()
            GLib.idle_add(self._whats_new)

    def _whats_new(self, *_args):
        from .whats_new import show
        show(self.window.host, self.settings["whats_new_since"])
        return False

    def _about(self, *_args):
        about = Adw.AboutDialog(
            application_name="Reefora Player",
            application_icon=APP_ID,
            version=__version__,
            developer_name="Md. Hafijur Rahman",
            developers=["Md. Hafijur Rahman"],
            copyright="\u00a9 2026 Md. Hafijur Rahman",
            license_type=Gtk.License.GPL_3_0,
            comments=tr("A free media player for Windows with every codec built in.\n"
                        "Built on GStreamer and FFmpeg (gst-libav).\n\n"
                        "Users are responsible for complying with the terms of service and "
                        "copyright of the content they play or download.\n\n"
                        "This app was generated with AI. Developer support may not be available.")
            if system.WINDOWS else tr("A free media player for Linux with every codec built in.\n"
                     "Built on GStreamer and FFmpeg (gst-libav).\n\n"
                     "Users are responsible for complying with the terms of service and "
                     "copyright of the content they play or download.\n\n"
                     "This app was generated with AI. Developer support may not be available."),
            issue_url="https://github.com/Hafij-DEU/Astra-Player/issues",
        )
        about.add_link("GitHub", "https://github.com/Hafij-DEU/Astra-Player")
        about.add_acknowledgement_section("Built with", [
            "GStreamer https://gstreamer.freedesktop.org", "FFmpeg https://ffmpeg.org",
            "yt-dlp https://github.com/yt-dlp/yt-dlp", "whisper.cpp https://github.com/ggml-org/whisper.cpp",
            "GTK 4 https://gtk.org", "libadwaita https://gnome.pages.gitlab.gnome.org/libadwaita/"])
        about.present(self.window)


def main():
    argv = [a for a in sys.argv if a != "--new-instance"]
    return AstraApp().run(argv)
